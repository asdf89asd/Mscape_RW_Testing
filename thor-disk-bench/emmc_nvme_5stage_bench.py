#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eMMC / NVMe / USB 五项综合读写性能与完整性无头测试脚本 (CLI Runner)。

适用场景：
  - 无 GUI 桌面环境的纯 SSH 嵌入式板卡（如仅板载 eMMC 的 RK3588 / Jetson 核心板）
  - 自动化产线 / DVT 回归测试脚本调用
  - 与 Thor 磁盘读写测试上位机 (.deb) 100% 共用同一套设备识别、安全边界与 JSON/HTML 报告格式

五项核心压测内容（全程 O_DIRECT 绕过系统页缓存 + end_fsync + /proc/diskstats util% 采样）：
  1. 顺序写 (1M O_DIRECT)：监测带宽稳定性 (CV%) 与磁盘 util% 是否逼近 100%
  2. 顺序读 (1M O_DIRECT) + CRC32 校验：对比顺序读与顺序写带宽，校验落盘数据零损坏
  3. 随机 4K 写 (4K O_DIRECT)：输出小文件写入 IOPS 与 P50 / P99 / Max 延迟
  4. 随机 4K 读 (4K O_DIRECT)：输出随机读 IOPS 与微秒~毫秒级 P50 / P99 读延迟
  5. 混合随机读写 (7:3，70%读/30%写)：分别输出读/写 IOPS、读/写带宽及延迟分布
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench_guide import MEDIA_TIERS, format_cli_guide_text, resolve_effective_tier
from bench_profiles import (
    BENCH_PROFILES,
    analyze_samples,
    block_device_meta,
    build_stage_plan,
    detect_fio_engines,
    mib_to_mb,
    profile_parameters_text,
)
from reporting import build_html
from storage_engine import (
    DiskStatsTracker,
    check_system_disk_space_guard,
    choose_writable_mountpoint,
    evaluate_five_stage_diagnostics,
    is_auxiliary_block_device,
    read_emmc_sysfs_info,
    resolve_safe_bench_parent,
    run_native_odirect_stage,
)


def _run_cmd(args: list[str], timeout: int = 30) -> str:
    res = subprocess.run(args, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f'command failed: {args[0]}').strip())
    return res.stdout


def discover_testable_devices() -> dict[str, dict[str, Any]]:
    """扫描所有可测块设备（含 eMMC 系统盘分区、NVMe、USB 等），过滤 boot0/1、ram、loop 等伪设备。"""
    cols_v2 = 'NAME,TYPE,SIZE,FSTYPE,MOUNTPOINTS,MODEL,SERIAL,TRAN,RO,MAJ:MIN'
    cols_v1 = 'NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,TRAN,RO,MAJ:MIN'
    try:
        raw = _run_cmd(['lsblk', '--json', '--bytes', '--paths', '-o', cols_v2])
    except RuntimeError:
        raw = _run_cmd(['lsblk', '--json', '--bytes', '--paths', '-o', cols_v1])

    tree = json.loads(raw).get('blockdevices') or []
    rows: dict[str, dict[str, Any]] = {}

    def _norm_mps(item: dict[str, Any]) -> list[str]:
        mps = item.get('mountpoints')
        if mps is None:
            mp = item.get('mountpoint')
            mps = [mp] if mp else []
        return [str(m) for m in mps if m]

    def walk(nodes: list[dict[str, Any]], parents: tuple[str, ...] = ()) -> None:
        for n in nodes or []:
            name = n['name']
            if is_auxiliary_block_device(name):
                continue
            size_v = int(n.get('size') or 0)
            ro_raw = n.get('ro')
            ro_v = ro_raw in (True, 1, '1', 'true')
            if name not in rows:
                rows[name] = {
                    **n,
                    'size': size_v,
                    'ro': ro_v,
                    'mountpoints': _norm_mps(n),
                    'ancestors': set(parents),
                }
            else:
                rows[name]['mountpoints'] = sorted(set(rows[name]['mountpoints']) | set(_norm_mps(n)))
                rows[name]['ancestors'].update(parents)
            walk(n.get('children') or [], parents + (name,))

    walk(tree)

    sys_protected: set[str] = set()
    for n in rows.values():
        mps = n.get('mountpoints') or []
        if any(m in ('/', '/boot', '/boot/efi', '/usr', '/var', '/home', '[SWAP]') or m.startswith('/boot/') for m in mps):
            sys_protected.update(n['ancestors'])
            sys_protected.add(n['name'])

    for n in rows.values():
        n['protected'] = bool(({n['name']} | n['ancestors']) & sys_protected)
        n['ancestors'] = sorted(n['ancestors'])
        for anc in n['ancestors']:
            for field in ('model', 'serial', 'tran'):
                if not n.get(field):
                    n[field] = rows.get(anc, {}).get(field)
        emmc_info = read_emmc_sysfs_info(n['name'], n['ancestors'])
        if emmc_info:
            n.update(emmc_info)
            if not n.get('model') and emmc_info.get('emmc_model'):
                n['model'] = emmc_info['emmc_model']
            if not n.get('serial') and emmc_info.get('emmc_serial'):
                n['serial'] = emmc_info['emmc_serial']
            if not n.get('tran'):
                n['tran'] = 'mmc'
        else:
            n['interface_label'] = (n.get('tran') or '未知接口').upper()
        n.update(block_device_meta(n['name'], n['ancestors']))
        n['writable_mount'] = choose_writable_mountpoint(n['name'], n.get('mountpoints'))
    return rows


def auto_pick_device(rows: dict[str, dict[str, Any]], requested: str | None = None) -> dict[str, Any]:
    """选择目标测试分区：支持显式指定 `/dev/mmcblk0p1` 或 `/dev/mmcblk0`，未指定时优先选外置盘，无外置盘自动选 eMMC/NVMe 根分区。"""
    if requested:
        req = os.path.realpath(requested) if Path(requested).exists() else requested
        if req in rows:
            node = rows[req]
            # 若用户传入整盘 /dev/mmcblk0，自动向下匹配其已挂载的可写子分区 /dev/mmcblk0p1
            if not node.get('writable_mount'):
                children = [x for x in rows.values() if req in x.get('ancestors', []) and x.get('writable_mount') and not x.get('ro')]
                if children:
                    return sorted(children, key=lambda c: c['size'], reverse=True)[0]
            return node
        raise RuntimeError(f'未找到指定设备: {requested}')

    mounted = [x for x in rows.values() if x.get('writable_mount') and not x.get('ro') and x['type'] in ('part', 'disk')]
    if not mounted:
        raise RuntimeError('未发现任何已挂载且可写的存储分区')
    # 优先非系统盘；若整板只有 eMMC/NVMe 系统盘，则自动选中最大容量可写分区
    non_sys = [x for x in mounted if not x.get('protected')]
    pool = non_sys if non_sys else mounted
    return sorted(pool, key=lambda c: c['size'], reverse=True)[0]


def extract_stage_summary(result: dict[str, Any], direction: str) -> dict[str, Any]:
    """从 fio 或 native-odirect 同构结果中提取完整吞吐量、IOPS 与 P50/P95/P99/Max 延迟（含 7:3 混合读写分离指标）。"""
    job = result['jobs'][0]
    if job.get('error', 0):
        raise RuntimeError('I/O 引擎错误：' + str(job['error']))

    def _lat(clat: dict[str, Any] | None) -> dict[str, float | None]:
        clat = clat or {}
        pct = clat.get('percentile') or {}
        conv = lambda k: (pct[k] / 1e6) if pct.get(k) is not None else None
        return {
            'mean_latency_ms': (clat.get('mean', 0) or 0) / 1e6,
            'p50_latency_ms': conv('50.000000'),
            'p95_latency_ms': conv('95.000000'),
            'p99_latency_ms': conv('99.000000'),
            'p999_latency_ms': conv('99.900000'),
            'max_latency_ms': (clat['max'] / 1e6) if clat.get('max') is not None else None,
            'min_latency_ms': (clat['min'] / 1e6) if clat.get('min') is not None else None,
        }

    if direction == 'mixed':
        rdata = job.get('read') or {}
        wdata = job.get('write') or {}
        r_mib = (rdata['bw_bytes'] / 1048576.0) if 'bw_bytes' in rdata else (rdata.get('bw', 0) / 1024.0)
        w_mib = (wdata['bw_bytes'] / 1048576.0) if 'bw_bytes' in wdata else (wdata.get('bw', 0) / 1024.0)
        tot_mib = r_mib + w_mib
        r_iops = float(rdata.get('iops', 0.0))
        w_iops = float(wdata.get('iops', 0.0))
        rl = _lat(rdata.get('clat_ns'))
        wl = _lat(wdata.get('clat_ns'))
        sec = max(rdata.get('runtime', 0), wdata.get('runtime', 0)) / 1000.0
        max_opt = lambda a, b: max([v for v in (a, b) if v is not None], default=None)
        return {
            'MiB/s': tot_mib,
            'MB/s': mib_to_mb(tot_mib),
            'IOPS': r_iops + w_iops,
            'read_MiB/s': r_mib,
            'read_MB/s': mib_to_mb(r_mib),
            'write_MiB/s': w_mib,
            'write_MB/s': mib_to_mb(w_mib),
            'read_IOPS': r_iops,
            'write_IOPS': w_iops,
            'read_p50_latency_ms': rl['p50_latency_ms'],
            'read_p99_latency_ms': rl['p99_latency_ms'],
            'write_p50_latency_ms': wl['p50_latency_ms'],
            'write_p99_latency_ms': wl['p99_latency_ms'],
            'bytes': int(rdata.get('io_bytes', 0)) + int(wdata.get('io_bytes', 0)),
            'seconds': sec,
            'mean_latency_ms': (rl['mean_latency_ms'] * r_iops + wl['mean_latency_ms'] * w_iops) / max(1e-9, r_iops + w_iops),
            'p50_latency_ms': max_opt(rl['p50_latency_ms'], wl['p50_latency_ms']),
            'p95_latency_ms': max_opt(rl['p95_latency_ms'], wl['p95_latency_ms']),
            'p99_latency_ms': max_opt(rl['p99_latency_ms'], wl['p99_latency_ms']),
            'p999_latency_ms': max_opt(rl['p999_latency_ms'], wl['p999_latency_ms']),
            'max_latency_ms': max_opt(rl['max_latency_ms'], wl['max_latency_ms']),
            'min_latency_ms': min([v for v in (rl['min_latency_ms'], wl['min_latency_ms']) if v is not None], default=None),
        }

    data = job[direction]
    lat = _lat(data.get('clat_ns'))
    bw_mib = (data['bw_bytes'] / 1048576.0) if 'bw_bytes' in data else (data.get('bw', 0) / 1024.0)
    return {
        'MiB/s': bw_mib,
        'MB/s': mib_to_mb(bw_mib),
        'IOPS': float(data.get('iops', 0.0)),
        'bytes': int(data.get('io_bytes', 0)),
        'seconds': data.get('runtime', 0) / 1000.0,
        **lat,
    }


def build_five_stage_plan(
    runtime_sec: int = 8,
    use_fio: bool = False,
    engines: set[str] | None = None,
    media_tier: str = 'auto',
    device_info: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """根据所选介质档位（auto/nvme/emmc/usb）构建标准五项评估阶段。"""
    eff_tier = resolve_effective_tier(media_tier, device_info)
    tier_cfg = MEDIA_TIERS.get(eff_tier, MEDIA_TIERS['usb'])
    if use_fio:
        avail = engines or detect_fio_engines()
        async_eng = next((e for e in ('io_uring', 'libaio', 'psync') if e in avail), 'psync')
        want_seq = int(tier_cfg['seq_qd'] or 4)
        want_rnd = int(tier_cfg['rand_qd'] or 16)
        want_mix = int(tier_cfg['mix_qd'] or 8)
        qd_seq = want_seq if async_eng != 'psync' else 1
        qd_rnd = want_rnd if async_eng != 'psync' else 1
        qd_mix = want_mix if async_eng != 'psync' else 1
        seq_eng = async_eng if qd_seq > 1 else 'psync'
        rnd_eng = async_eng if qd_rnd > 1 else 'psync'
        mix_eng = async_eng if qd_mix > 1 else 'psync'
    else:
        seq_eng = rnd_eng = mix_eng = 'native-odirect'
        qd_seq = qd_rnd = qd_mix = 1

    return [
        {
            'key': 'write', 'kpi_bucket': 'write', 'label': '1. 顺序写 (1M O_DIRECT)',
            'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': qd_seq, 'numjobs': 1,
            'ioengine': seq_eng, 'time_based': False, 'runtime': None, 'rwmixread': None,
            'verify_write': True, 'is_random': False,
        },
        {
            'key': 'read', 'kpi_bucket': 'read', 'label': '2. 顺序读 (1M O_DIRECT)',
            'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': qd_seq, 'numjobs': 1,
            'ioengine': seq_eng, 'time_based': False, 'runtime': None, 'rwmixread': None,
            'verify_write': False, 'is_random': False,
        },
        {
            'key': 'verify', 'kpi_bucket': 'verify', 'label': '   ↳ CRC32 落盘数据完整性校验',
            'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
            'ioengine': 'psync' if use_fio else 'native-odirect', 'time_based': False, 'runtime': None, 'rwmixread': None,
            'verify_write': False, 'is_random': False,
        },
        {
            'key': 'rnd4k_write', 'kpi_bucket': 'write', 'label': '3. 随机 4K 写 (RND4K)',
            'mode': 'randwrite', 'direction': 'write', 'bs': '4K', 'iodepth': qd_rnd, 'numjobs': 1,
            'ioengine': rnd_eng, 'time_based': True, 'runtime': runtime_sec, 'rwmixread': None,
            'verify_write': False, 'is_random': True,
        },
        {
            'key': 'rnd4k_read', 'kpi_bucket': 'read', 'label': '4. 随机 4K 读 (RND4K)',
            'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': qd_rnd, 'numjobs': 1,
            'ioengine': rnd_eng, 'time_based': True, 'runtime': runtime_sec, 'rwmixread': None,
            'verify_write': False, 'is_random': True,
        },
        {
            'key': 'rnd4k_mix70', 'kpi_bucket': 'read', 'label': '5. 混合随机读写 (7:3 读70%/写30%)',
            'mode': 'randrw', 'direction': 'mixed', 'bs': '4K', 'iodepth': qd_mix, 'numjobs': 1,
            'ioengine': mix_eng, 'time_based': True, 'runtime': runtime_sec, 'rwmixread': 70,
            'verify_write': False, 'is_random': True,
        },
    ]


def _run_fio_cli_stage(stage: dict[str, Any], path: Path, size: int, on_sample) -> dict[str, Any]:
    """在系统已安装 fio 时调用 fio 执行单个阶段。"""
    from app import decode_fio_updates, fio_args
    fargs = fio_args(
        path,
        size,
        stage['mode'],
        bs=stage['bs'],
        iodepth=stage['iodepth'],
        numjobs=stage['numjobs'],
        ioengine=stage['ioengine'],
        verify_write=stage['verify_write'],
        time_based=stage['time_based'],
        runtime=stage['runtime'],
        rwmixread=stage['rwmixread'],
    )
    with tempfile.TemporaryDirectory(prefix='thor-cli-fio-') as tmp:
        out_p = Path(tmp) / 'out.json'
        with out_p.open('w', encoding='utf-8') as out, out_p.open('r', encoding='utf-8') as rdr:
            proc = subprocess.Popen(fargs + ['--status-interval=1'], stdout=out, stderr=subprocess.PIPE, text=True)
            buf = ''
            latest = None
            prev_b = 0
            prev_ms = 0
            direction = stage['direction']

            def consume():
                nonlocal buf, latest, prev_b, prev_ms
                buf += rdr.read()
                snaps, buf = decode_fio_updates(buf)
                for snap in snaps:
                    if not snap.get('jobs'):
                        continue
                    latest = snap
                    if direction == 'mixed':
                        bc = sum(j.get('read', {}).get('io_bytes', 0) + j.get('write', {}).get('io_bytes', 0) for j in snap['jobs'])
                        rt = max(max(j.get('read', {}).get('runtime', 0), j.get('write', {}).get('runtime', 0)) for j in snap['jobs'])
                    else:
                        bc = sum(j.get(direction, {}).get('io_bytes', 0) for j in snap['jobs'])
                        rt = max(j.get(direction, {}).get('runtime', 0) for j in snap['jobs'])
                    if rt > prev_ms and bc >= prev_b:
                        on_sample({
                            'seconds': rt / 1000.0,
                            'interval_seconds': (rt - prev_ms) / 1000.0,
                            'bytes': bc,
                            'MiB/s': (bc - prev_b) / (rt - prev_ms) * 1000.0 / 1048576.0,
                        })
                        prev_b = bc
                        prev_ms = rt

            while proc.poll() is None:
                consume()
                time.sleep(0.2)
            consume()
            _, err_txt = proc.communicate()
            if proc.returncode != 0 or latest is None:
                raise RuntimeError((err_txt or 'fio 执行失败').strip())
            return latest


def print_device_table(rows: dict[str, dict[str, Any]]) -> None:
    print('=' * 108)
    print(f"{'设备路径':<18} {'类型':<6} {'容量(GiB)':>9} {'格式':<7} {'可写挂载点':<14} {'角色':<12} {'接口 / 硬件详情'}")
    print('-' * 108)
    for key in sorted(rows):
        n = rows[key]
        if n['type'] not in ('disk', 'part'):
            continue
        role = '系统盘(安全测速)' if n.get('protected') else ('只读' if n.get('ro') else '数据盘')
        mp = n.get('writable_mount') or '—'
        iface = n.get('interface_detail') or n.get('interface_label') or '—'
        print(f"{key:<18} {n['type']:<6} {n['size'] / 2**30:>9.2f} {(n.get('fstype') or '—'):<7} {mp:<14} {role:<12} {iface}")
    print('=' * 108)


def run_cli_benchmark(args: argparse.Namespace) -> int:
    if getattr(args, 'explain', False):
        print(format_cli_guide_text())
        return 0
    rows = discover_testable_devices()
    if args.list:
        print_device_table(rows)
        return 0

    target = auto_pick_device(rows, args.device)
    mount = target.get('writable_mount')
    if not mount:
        raise RuntimeError(f"目标设备 {target['name']} 未挂载或无可写挂载点")

    size_bytes = int(round(args.size_mib * 1048576))
    if size_bytes < 1048576 or size_bytes % 1048576 != 0:
        raise RuntimeError('--size-mib 必须是 >= 1 的整 MiB')

    is_sys = bool(target.get('protected'))
    bench_parent = resolve_safe_bench_parent(mount, is_system_disk=is_sys)
    free_bytes = shutil.disk_usage(bench_parent).free
    ok_space, req_bytes, space_msg = check_system_disk_space_guard(free_bytes, size_bytes, is_system_disk=is_sys)
    if not ok_space:
        raise RuntimeError(space_msg)

    has_fio = bool(shutil.which('fio')) and not args.force_native
    engine_banner = ''
    if has_fio:
        fio_ver = _run_cmd(['fio', '--version']).strip()
        avail_eng = detect_fio_engines()
        engine_banner = f'{fio_ver} (可用引擎: {", ".join(sorted(avail_eng))})'
    else:
        fio_ver = 'native-odirect-1.0 (Linux mmap + O_DIRECT + fsync)'
        avail_eng = {'native-odirect'}
        engine_banner = fio_ver

    eff_tier = resolve_effective_tier(args.media_tier, target)
    tier_meta = MEDIA_TIERS.get(eff_tier, MEDIA_TIERS['usb'])

    if args.profile == 'five_stage':
        stages = build_five_stage_plan(
            runtime_sec=args.runtime,
            use_fio=has_fio,
            engines=avail_eng,
            media_tier=args.media_tier,
            device_info=target,
        )
        profile_name = f"NVMe / eMMC 五项综合评估 · {tier_meta['short']}"
        profile_auth = 'O_DIRECT 绕缓存 + /proc/diskstats util% + P50/P99 延迟 + CRC32 校验'
        param_desc = f"介质档位: {tier_meta['name']} / 1M 顺序写/读 (+CRC32) + 4K 随机写/读 ({args.runtime}s) + 4K 7:3 混合读写 ({args.runtime}s) · O_DIRECT · end_fsync"
    else:
        pid = args.profile if args.profile in BENCH_PROFILES else 'seq_verify'
        pmeta = BENCH_PROFILES[pid]
        stages = build_stage_plan(
            pid,
            custom_opts={'runtime': args.runtime},
            available_engines=avail_eng if has_fio else {'psync'},
            media_tier=args.media_tier,
            device_info=target,
        )
        if not has_fio:
            for s in stages:
                s['ioengine'] = 'native-odirect'
                s['iodepth'] = 1
        profile_name = pmeta['name']
        profile_auth = pmeta['authority']
        param_desc = profile_parameters_text(pid, custom_opts={'runtime': args.runtime}, available_engines=avail_eng, media_tier=args.media_tier, device_info=target)

    is_root = hasattr(os, 'geteuid') and os.geteuid() == 0
    perm_str = 'root (uid=0，已保持完整硬件与 debugfs 访问权限)' if is_root else '普通用户 (建议通过 thor-disk-bench-cli 自动提权运行)'
    print('=' * 100)
    print('  Thor 存储读写速率与完整性测试 (Headless CLI · 支持 eMMC / NVMe / USB)')
    print('=' * 100)
    print(f"  运行权限   : {perm_str}")
    print(f"  目标设备   : {target['name']} ({'系统盘 · 安全临时文件模式' if is_sys else '数据盘'})")
    print(f"  硬件型号   : {target.get('model') or '—'} | 序列号: {target.get('serial') or '—'}")
    print(f"  接口与健康 : {target.get('interface_detail') or target.get('interface_label') or '—'}")
    print(f"  文件系统   : {target.get('fstype') or '—'} | 挂载点: {mount} | 测试落点: {bench_parent}")
    print(f"  介质档位   : {tier_meta['name']} (请求: {args.media_tier} -> 生效: {eff_tier})")
    print(f"  空间安全阀 : 可用 {free_bytes / 2**30:.2f} GiB | 测试文件 {size_bytes / 2**20:.0f} MiB ({space_msg})")
    print(f"  I/O 引擎   : {engine_banner}")
    print(f"  测试方案   : {profile_name} × {args.rounds} 轮")
    print('=' * 100)

    origin_home_env = os.environ.get('THOR_ORIGIN_HOME')
    default_home = Path(origin_home_env) if (is_root and origin_home_env and Path(origin_home_env).exists()) else Path.home()
    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else (default_home / '.local' / 'share' / 'thor-disk-bench' / 'reports')
    out_dir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        'started': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'app_version': '1.7.2',
        'device': target,
        'media_tier': eff_tier,
        'media_tier_requested': args.media_tier,
        'file_bytes': size_bytes,
        'fio_version': fio_ver,
        'system': platform.platform(),
        'requested_rounds': args.rounds,
        'profile_id': args.profile,
        'profile_name': profile_name,
        'profile_authority': profile_auth,
        'parameters': param_desc,
        'rounds': [],
        'status': 'RUNNING',
    }

    temp_dir = Path(tempfile.mkdtemp(prefix='.thor-bench-', dir=bench_parent))
    test_file = temp_dir / 'test.bin'
    cancel_ev = threading.Event()

    try:
        for r_idx in range(args.rounds):
            print(f"\n>>> 第 {r_idx + 1} / {args.rounds} 轮开始 (临时测试文件: {test_file})")
            entry: dict[str, Any] = {'round': r_idx + 1, 'stage_order': []}
            report['rounds'].append(entry)
            has_verify = False

            for s_idx, st in enumerate(stages, 1):
                skey = st['key']
                label = st['label']
                direction = st['direction']
                if st['mode'] == 'verify':
                    has_verify = True

                entry['stage_order'].append({
                    'key': skey,
                    'label': label,
                    'kpi_bucket': st['kpi_bucket'],
                    'bs': st['bs'],
                    'iodepth': st['iodepth'],
                    'numjobs': st['numjobs'],
                    'ioengine': st['ioengine'],
                    'time_based': st['time_based'],
                    'is_random': st['is_random'],
                    'direction': direction,
                })
                entry[skey + '_samples'] = []

                def _on_sample(smp: dict[str, Any], _sk=skey, _lbl=label):
                    entry[_sk + '_samples'].append(smp)
                    sys.stdout.write(
                        f"\r    [{s_idx}/{len(stages)}] {_lbl:<32} 实时: {smp['MiB/s']:>7.2f} MiB/s ({smp['seconds']:>5.1f}s)   "
                    )
                    sys.stdout.flush()

                tracker = DiskStatsTracker(target['name'], target.get('ancestors'))
                tracker.start()
                if has_fio:
                    raw_res = _run_fio_cli_stage(st, test_file, size_bytes, _on_sample)
                else:
                    raw_res = run_native_odirect_stage(
                        test_file,
                        size_bytes,
                        st['mode'],
                        bs=st['bs'],
                        verify_write=bool(st['verify_write']),
                        time_based=bool(st['time_based']),
                        runtime=st['runtime'],
                        rwmixread=st['rwmixread'],
                        on_sample=_on_sample,
                        cancel_event=cancel_ev,
                    )
                dstats = tracker.stop()

                summary = extract_stage_summary(raw_res, direction)
                summary.update(dstats)
                summary['is_random'] = st['is_random']
                summary['bs'] = st['bs']
                summary['iodepth'] = st['iodepth']
                summary['ioengine'] = st['ioengine']
                summary['direction'] = direction

                stab = analyze_samples(entry[skey + '_samples'])
                entry[skey] = summary
                entry[skey + '_raw'] = raw_res
                entry[skey + '_stability'] = stab

                sys.stdout.write('\r' + ' ' * 102 + '\r')
                util_s = f"util {summary['disk_util_pct']:>5.1f}%" if summary.get('disk_util_pct') is not None else 'util —'
                p50_v = summary.get('p50_latency_ms')
                p99_v = summary.get('p99_latency_ms')
                p50_s = (f"{p50_v * 1000:.0f}μs" if p50_v < 1.0 else f"{p50_v:.2f}ms") if p50_v is not None else '—'
                p99_s = f"{p99_v:.2f}ms" if p99_v is not None else '—'

                if direction == 'mixed':
                    print(
                        f"  ✔ [{s_idx}/{len(stages)}] {label:<30} | "
                        f"读 {summary['read_IOPS']:>7.0f} IOPS ({summary['read_MiB/s']:>5.2f} MiB/s) + "
                        f"写 {summary['write_IOPS']:>7.0f} IOPS ({summary['write_MiB/s']:>5.2f} MiB/s) | "
                        f"P50 {p50_s} / P99 {p99_s} | {util_s}"
                    )
                elif st['mode'] == 'verify':
                    print(
                        f"  ✔ [{s_idx}/{len(stages)}] {label:<30} | "
                        f"PASS 零损坏 | 校验读速 {summary['MiB/s']:>7.2f} MiB/s ({summary['MB/s']:>7.1f} MB/s) | {util_s}"
                    )
                elif st['is_random']:
                    print(
                        f"  ✔ [{s_idx}/{len(stages)}] {label:<30} | "
                        f"{summary['IOPS']:>8.0f} IOPS ({summary['MiB/s']:>6.2f} MiB/s) | "
                        f"延迟 P50 {p50_s} / P99 {p99_s} / Max {summary.get('max_latency_ms') or 0:.2f}ms | {util_s}"
                    )
                else:
                    cv_s = f"CV {stab['cv_pct']:.1f}%({stab['verdict']})" if stab.get('cv_pct') is not None and stab.get('count', 0) >= 2 else 'CV —'
                    print(
                        f"  ✔ [{s_idx}/{len(stages)}] {label:<30} | "
                        f"{summary['MiB/s']:>7.2f} MiB/s ({summary['MB/s']:>7.1f} MB/s) | "
                        f"P50 {p50_s} / P99 {p99_s} | {util_s} | {cv_s}"
                    )

            entry['integrity'] = 'PASS' if has_verify else 'N/A (无校验)'
            entry['diagnostics'] = evaluate_five_stage_diagnostics(entry, media_tier=args.media_tier, device_info=target)

            if entry['diagnostics']:
                print('\n  --- 五项基准验收对照结论 ---')
                for d in entry['diagnostics']:
                    tag = '✅' if d['status'] == '正常' else '⚠️'
                    print(f"  {tag} [{d['status']}] {d['item']:<22} : {d['metric']}")
                    print(f"         ↳ 判定参考：{d['standard']}")

        report['status'] = 'PASS'
    except KeyboardInterrupt:
        cancel_ev.set()
        report['status'] = 'CANCELLED'
        report['error'] = '用户通过 Ctrl+C 中断测试'
        print('\n[!] 用户中断测试，正在安全清理临时文件...')
    except Exception as exc:
        report['status'] = 'FAIL'
        report['error'] = str(exc)
        print(f'\n[✘] 测试失败: {exc}', file=sys.stderr)
    finally:
        try:
            (temp_dir / 'test.bin').unlink(missing_ok=True)
            temp_dir.rmdir()
            report['cleanup'] = 'OK'
        except OSError as exc:
            report['cleanup'] = str(exc)
            report['residual_path'] = str(temp_dir)

    report['finished'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    stamp = time.strftime('%Y%m%d-%H%M%S')
    json_path = out_dir / f'bench-{stamp}.json'
    html_path = out_dir / f'bench-{stamp}.html'
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    html_path.write_text(build_html(report), encoding='utf-8')
    if is_root and hasattr(os, 'chown'):
        try:
            o_uid = int(os.environ.get('THOR_ORIGIN_UID') or os.environ.get('SUDO_UID') or '0')
            o_gid = int(os.environ.get('THOR_ORIGIN_GID') or os.environ.get('SUDO_GID') or '0')
            if o_uid > 0:
                os.chown(json_path, o_uid, o_gid)
                os.chown(html_path, o_uid, o_gid)
        except (ValueError, OSError):
            pass

    print('\n' + '=' * 100)
    print(f"  最终状态 : {report['status']}  |  临时文件清理 : {report['cleanup']}")
    print(f"  JSON报告 : {json_path}")
    print(f"  HTML报告 : {html_path}")
    print('=' * 100)
    return 0 if report['status'] == 'PASS' else 1


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Thor 磁盘/eMMC/NVMe 读写性能与五项评估命令行工具')
    p.add_argument('--cli', action='store_true', help='以无头命令行模式运行（在无 GUI 板卡上默认启用）')
    p.add_argument('--list', action='store_true', help='仅列出板卡上的可测存储设备与 eMMC/NVMe 硬件信息')
    p.add_argument('--explain', action='store_true', help='打印完整的核心测试参数作用、五项标准测试解读与 NVMe vs eMMC 对比指南')
    p.add_argument(
        '--media-tier', '-m',
        default='auto',
        choices=['auto', 'nvme', 'emmc', 'usb'],
        help='介质测试与判定档位可选项：auto(自动识别，默认) / nvme(高队列高速档) / emmc(板载半双工适配档) / usb(外置档)',
    )
    p.add_argument('--device', '-d', default=None, help='目标设备或分区路径（如 /dev/mmcblk0p1；省略时自动选择）')
    p.add_argument(
        '--profile', '-p',
        default='five_stage',
        choices=['five_stage', 'seq_verify', 'cdm_suite', 'seq_peak', 'rnd4k_mix', 'sustained'],
        help='测试方案（默认 five_stage：顺序写/顺序读+CRC32/4K随机写/4K随机读/7:3混合读写）',
    )
    p.add_argument('--size-mib', '-s', type=float, default=512.0, help='单轮测试文件大小 MiB（默认 512 MiB）')
    p.add_argument('--runtime', '-t', type=int, default=8, help='每个 4K 随机/混合阶段压测秒数（默认 8 秒）')
    p.add_argument('--rounds', '-r', type=int, default=1, help='测试轮数（默认 1 轮）')
    p.add_argument('--output-dir', '-o', default=None, help='JSON 与 HTML 报告输出目录')
    p.add_argument('--force-native', action='store_true', help='强制使用内置 Linux 原生 O_DIRECT 引擎（即使系统装了 fio）')
    return p


if __name__ == '__main__':
    parser = build_arg_parser()
    sys.exit(run_cli_benchmark(parser.parse_args()))
