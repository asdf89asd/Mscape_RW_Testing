#!/usr/bin/python3
"""Jetson Thor disk benchmark. Compatible with Python 3.10+ (down to 3.8) and Ubuntu 22.04-24.04+."""
from __future__ import annotations

import json
import os
import platform
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

# 兼容 Python 3.11+/Ubuntu 24.04 启用 PYTHONSAFEPATH=1 或 -P 时的本地模块导入
_APP_DIR = str(Path(__file__).resolve().parent)
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

from bench_guide import MEDIA_TIER_ORDER, MEDIA_TIERS, resolve_effective_tier
from bench_profiles import (
    BENCH_PROFILES,
    DEFAULT_CUSTOM_OPTIONS,
    PROFILE_ORDER,
    analyze_samples,
    block_device_meta,
    build_stage_plan,
    detect_fio_engines,
    mib_to_mb,
    normalize_custom_options,
    profile_parameters_text,
    profile_spec_items,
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
from ui_support import (
    BASIC_SPEC_ITEMS,
    DEFAULT_UI_SETTINGS,
    PALETTE,
    FontManager,
    TelemetryTracker,
    ThroughputChart,
    clamp_scale,
    compute_test_plan,
    format_bytes_iec,
    load_ui_settings,
    open_custom_profile_dialog,
    open_font_settings_dialog,
    open_parameter_guide_dialog,
    save_ui_settings,
)

APP_VERSION = '1.8.4'


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'y')
    return False


def _to_int(value, default=0):
    try:
        return int(value) if value is not None else default
    except (ValueError, TypeError):
        return default


def _normalize_mountpoints(node):
    raw = node.get('mountpoints')
    if isinstance(raw, list):
        return [m for m in raw if isinstance(m, str) and m]
    mp = node.get('mountpoint')
    if isinstance(mp, str) and mp:
        return [mp]
    return []


def _helper_cmd(*extra_args):
    py = '/usr/bin/python3' if Path('/usr/bin/python3').exists() else sys.executable
    script = '/opt/thor-disk-bench/app.py' if Path('/opt/thor-disk-bench/app.py').exists() else str(Path(__file__).resolve())
    return [py, script, *extra_args]


def _is_root():
    """判断当前进程是否处于 Linux root (uid=0) 权限。"""
    return hasattr(os, 'geteuid') and os.geteuid() == 0


def _resolve_origin_identity():
    """解析启动提权前的桌面用户信息，返回 (uid, gid, username, home_path)。"""
    def _safe_home():
        try:
            return Path.home()
        except RuntimeError:
            return Path('/')

    raw_uid = os.environ.get('THOR_ORIGIN_UID') or os.environ.get('SUDO_UID') or os.environ.get('PKEXEC_UID') or '0'
    try:
        uid = int(raw_uid)
    except (ValueError, TypeError):
        uid = 0
    if uid > 0:
        gid = 0
        user = os.environ.get('THOR_ORIGIN_USER') or ''
        home_env = os.environ.get('THOR_ORIGIN_HOME') or ''
        try:
            import pwd
            pw = pwd.getpwuid(uid)
            raw_gid = getattr(pw, 'pw_gid', 0)
            if isinstance(raw_gid, int):
                gid = raw_gid
            raw_user = getattr(pw, 'pw_name', '')
            if isinstance(raw_user, str) and raw_user:
                user = raw_user
            if not home_env:
                raw_dir = getattr(pw, 'pw_dir', '')
                if isinstance(raw_dir, str) and raw_dir:
                    home_env = raw_dir
        except Exception:
            pass
        if not gid:
            try:
                gid = int(os.environ.get('THOR_ORIGIN_GID') or '0')
            except (ValueError, TypeError):
                gid = 0
        home_path = Path(home_env) if isinstance(home_env, str) and home_env else _safe_home()
        return uid, gid, (user or str(uid)), home_path
    return 0, 0, 'root', _safe_home()


def _chown_to_origin(path):
    """在 root 下写出的报告或配置，顺便将所有权归还给原始桌面用户以便直接查看或删除。"""
    if not _is_root():
        return
    uid, gid, _, _ = _resolve_origin_identity()
    if uid <= 0 or not hasattr(os, 'chown'):
        return
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass


def _mount_or_unmount_device(device_path, unmount=False):
    """优先调用 udisksctl；在纯 root 或无 udisks2 环境下自动回退到原生 mount/umount。"""
    if shutil.which('udisksctl'):
        try:
            return command(['udisksctl', 'unmount' if unmount else 'mount', '-b', device_path])
        except RuntimeError:
            if not _is_root():
                raise
    elif not _is_root():
        raise RuntimeError('未安装 udisksctl 且当前非 root 权限，无法挂载或卸载分区')

    if unmount:
        current_mps = []
        try:
            node = inventory().get(device_path)
            current_mps = [m for m in (node or {}).get('mountpoints', []) if m and m.startswith('/')]
        except Exception:
            pass
        out = command(['umount', device_path])
        for mp in current_mps:
            p = Path(mp)
            if p.parent == Path('/mnt') and p.name.startswith('thor-disk-'):
                try:
                    p.rmdir()
                except OSError:
                    pass
        return out or f'已卸载 {device_path}'

    dev_tag = Path(device_path).name or 'disk'
    target_mp = Path('/mnt') / f'thor-disk-{dev_tag}'
    target_mp.mkdir(parents=True, exist_ok=True)
    command(['mount', device_path, str(target_mp)])
    return f'已挂载 {device_path} 至 {target_mp}'


def command(args):
    p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip() or str(args))
    return p.stdout


def stop_process(process):
    """Never wait forever for uninterruptible Linux block I/O."""
    if process.poll() is not None:
        return True
    try:
        process.terminate()
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return False
    except ProcessLookupError:
        return True
    return True


def validate_file_size(fs, size):
    if fs in ('vfat', 'fat', 'msdos') and size >= 2**32:
        raise RuntimeError('vfat/FAT32 单文件必须小于 4 GiB；请减小测试文件，或备份后改用 exFAT/ext4。')


def cleanup_test_file(directory):
    """Remove only the test file and its private, known-name directory."""
    if not directory.name.startswith('.thor-bench-'):
        raise RuntimeError('拒绝清理非测试目录')
    (directory / 'test.bin').unlink(missing_ok=True)
    directory.rmdir()


def prepare_test_directory(device, identity, mountpoint):
    """Privileged, narrowly scoped directory creation for ext4 data volumes."""
    if os.geteuid() != 0:
        raise RuntimeError('需要管理员授权')
    uid, gid, _, _ = _resolve_origin_identity()
    rows = inventory()
    n = rows.get(device)
    if not n or n['type'] not in ('part', 'disk') or n['protected'] or n['ro'] or n['maj:min'] != identity:
        raise RuntimeError('设备已变化或受保护，拒绝创建测试目录')
    if mountpoint not in (n.get('mountpoints') or []):
        raise RuntimeError('设备挂载点已变化')
    mount = Path(mountpoint).resolve(strict=True)
    if not mount.is_mount() or mount != Path(mountpoint):
        raise RuntimeError('挂载点校验失败')
    if n.get('fstype') != 'ext4':
        raise RuntimeError('管理员测试目录仅支持 ext4')
    directory = Path(tempfile.mkdtemp(prefix='.thor-bench-', dir=mount))
    try:
        if uid > 0:
            os.chown(directory, uid, gid)
        directory.chmod(0o700)
    except Exception:
        directory.rmdir()
        raise
    print('TEST_DIRECTORY=' + str(directory))


def privileged_cleanup(device, identity, directory_name):
    if os.geteuid() != 0 or not directory_name.startswith('.thor-bench-') or '/' in directory_name:
        raise RuntimeError('拒绝清理非测试目录')
    rows = inventory()
    n = rows.get(device)
    if not n or n['type'] not in ('part', 'disk') or n['protected'] or n['maj:min'] != identity:
        raise RuntimeError('设备已变化，拒绝清理')
    mounts = [Path(m) for m in n.get('mountpoints', []) if m and m.startswith('/')]
    if len(mounts) != 1:
        raise RuntimeError('挂载状态异常，拒绝清理')
    directory = mounts[0] / directory_name
    if directory.is_symlink() or not directory.is_dir() or not (mounts[0] / directory_name / 'test.bin').exists() and list(directory.iterdir()):
        raise RuntimeError('测试目录内容异常，拒绝清理')
    import stat
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise RuntimeError('测试目录类型异常')
    children = list(directory.iterdir())
    if any(p.name != 'test.bin' or p.is_symlink() or not p.is_file() for p in children):
        raise RuntimeError('测试目录内容异常，拒绝清理')
    cleanup_test_file(directory)
    print('CLEANUP_OK')


def authorized_command(args):
    """Execute privileged command directly when running as root, or via cached sudo ticket."""
    cmd = list(args) if _is_root() else ['sudo', '-n', *args]
    result = subprocess.run(cmd, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or '管理员授权失败')
    return result.stdout


def usb_speed_label(speed, lanes=None):
    try:
        rate = float(speed)
    except (ValueError, TypeError):
        return 'USB · 协商速率未知'
    if rate == 5000:
        return 'USB 3 Gen1 · 5 Gbps'
    if rate == 10000:
        return ('USB 3 Gen1×2' if lanes == '2' else 'USB 3 Gen2' if lanes == '1' else 'USB 3.x') + ' · 10 Gbps'
    if rate == 20000:
        return 'USB 3 Gen2×2 · 20 Gbps'
    if rate == 480:
        return 'USB 2.0 · 480 Mbps'
    return f'USB · {rate:g} Mbps'


def interface_info(device, transport):
    info = {'interface_label': (transport or '未知接口').upper(), 'interface_detail': '未读取到协商速率'}
    if transport != 'usb':
        return info
    info['interface_label'] = usb_speed_label(None)
    try:
        path = (Path('/sys/class/block') / Path(device).name).resolve(strict=True)
        for node in (path, *path.parents):
            # Select the nearest USB device, not its upstream hub/controller.
            if not (node / 'idVendor').exists():
                continue

            def read(name):
                try:
                    return (node / name).read_text().strip()
                except OSError:
                    return None

            speed = read('speed')
            lanes = read('rx_lanes')
            version = read('version')
            info.update(
                interface_label=usb_speed_label(speed, lanes),
                usb_speed_mbps=speed,
                usb_version=version,
                usb_rx_lanes=lanes,
                usb_tx_lanes=read('tx_lanes'),
                usb_sysfs=str(node),
            )
            info['interface_detail'] = (
                f"{info['interface_label']}；设备声明 USB {version or '未知'}；来源 {node}/speed。"
                '5 Gbps 对应 USB 3.0 / 3.1 Gen1 / 3.2 Gen1；10 Gbps 单通道对应 3.1 / 3.2 Gen2。协商速率不是文件读写速度。'
            )
            break
    except OSError:
        pass
    return info


def inventory():
    cols_v2 = 'NAME,TYPE,SIZE,FSTYPE,MOUNTPOINTS,MODEL,SERIAL,TRAN,RO,MAJ:MIN'
    cols_v1 = 'NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,TRAN,RO,MAJ:MIN'
    try:
        raw_out = command(['lsblk', '--json', '--bytes', '--paths', '-o', cols_v2])
    except RuntimeError as exc:
        if 'MOUNTPOINTS' in str(exc) or 'unknown column' in str(exc).lower():
            raw_out = command(['lsblk', '--json', '--bytes', '--paths', '-o', cols_v1])
        else:
            raise
    tree = json.loads(raw_out).get('blockdevices') or []
    rows = {}

    def walk(nodes, parents=()):
        for n in nodes or []:
            name = n['name']
            if is_auxiliary_block_device(name):
                continue
            if name not in rows:
                item = dict(n, ancestors=set())
                item['size'] = _to_int(item.get('size'), 0)
                item['ro'] = _to_bool(item.get('ro'))
                item['mountpoints'] = _normalize_mountpoints(item)
                rows[name] = item
            else:
                merged = set(rows[name]['mountpoints']) | set(_normalize_mountpoints(n))
                rows[name]['mountpoints'] = sorted(merged)
            rows[name]['ancestors'].update(parents)
            walk(n.get('children') or [], parents + (name,))

    walk(tree)
    protected = set()
    for n in rows.values():
        mounts = n.get('mountpoints') or []
        if any(
            m and (m in ('/', '/boot', '/boot/efi', '/usr', '/var', '/home', '[SWAP]') or m.startswith('/boot/'))
            for m in mounts
        ):
            protected.update(n['ancestors'])
            protected.add(n['name'])
    # Swap partitions may not be represented by lsblk mountpoints on every distro.
    try:
        swaps_text = Path('/proc/swaps').read_text(encoding='utf-8', errors='replace')
    except OSError:
        swaps_text = ''
    for line in swaps_text.splitlines()[1:]:
        parts = line.split()
        if not parts:
            continue
        name = os.path.realpath(parts[0])
        if name in rows:
            protected.update(rows[name]['ancestors'])
            protected.add(name)
    for n in rows.values():
        n['protected'] = bool(({n['name']} | n['ancestors']) & protected)
        n['ancestors'] = sorted(n['ancestors'])
        for ancestor in n['ancestors']:
            for field in ('model', 'serial', 'tran'):
                if not n.get(field):
                    n[field] = rows.get(ancestor, {}).get(field)
        n.update(interface_info(n['name'], n.get('tran')))
        emmc_meta = read_emmc_sysfs_info(n['name'], n['ancestors'])
        if emmc_meta:
            n.update(emmc_meta)
            if not n.get('model') and emmc_meta.get('emmc_model'):
                n['model'] = emmc_meta['emmc_model']
            if not n.get('serial') and emmc_meta.get('emmc_serial'):
                n['serial'] = emmc_meta['emmc_serial']
            if not n.get('tran'):
                n['tran'] = 'mmc'
        n.update(block_device_meta(n['name'], n['ancestors']))
        n['writable_mount'] = choose_writable_mountpoint(n['name'], n.get('mountpoints'))
    return rows


def _exfat_mkfs_args(device):
    """兼容 Ubuntu 22.04/24.04 的 exfatprogs (-L) 与旧版 exfat-utils (-n)。"""
    try:
        help_res = subprocess.run(['mkfs.exfat', '--help'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
        help_text = (help_res.stdout or '') + (help_res.stderr or '')
        if '-L' not in help_text and '-n' in help_text:
            return ['mkfs.exfat', '-n', 'THOR_TEST', device]
    except OSError:
        pass
    return ['mkfs.exfat', '-L', 'THOR_TEST', device]


def format_partition(device, fs, identity, whole_disk=False):
    if os.geteuid() != 0 or fs not in ('ext4', 'exfat'):
        raise RuntimeError('格式化参数或权限错误')
    rows = inventory()
    n = rows.get(device)
    if not n or n['type'] != ('disk' if whole_disk else 'part') or n['protected'] or n['ro'] or n['maj:min'] != identity:
        raise RuntimeError('拒绝格式化：系统盘、非分区、只读或设备已变化')
    related = [x for x in rows.values() if x['name'] == device or device in x['ancestors']]
    if (not whole_disk and len(related) != 1) or any(any(x.get('mountpoints') or []) for x in related):
        raise RuntimeError('请先卸载分区；不支持有映射设备的分区')
    uid, gid, _, _ = _resolve_origin_identity()
    if whole_disk:
        import subprocess as _sp
        # sfdisk accepts the partition layout on stdin, without shell interpolation.
        layout = 'label: gpt\n, , L\n'
        done = _sp.run(['sfdisk', '--wipe', 'always', device], input=layout, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=120)
        if done.returncode:
            raise RuntimeError(done.stderr or done.stdout)
        if shutil.which('partprobe'):
            command(['partprobe', device])
        elif shutil.which('partx'):
            command(['partx', '-u', device])
        if shutil.which('udevadm'):
            subprocess.run(['udevadm', 'settle'], capture_output=True, timeout=30)
        import time as _time
        candidates = [device + '1', device + 'p1']
        for _ in range(30):
            found = next((x for x in candidates if Path(x).exists()), None)
            if found:
                break
            _time.sleep(0.2)
        else:
            raise RuntimeError('分区表已创建，但新分区未出现；请刷新设备并检查，不要重复格式化。')
        device = found
    args = (
        (['mkfs.ext4', '-E', f'root_owner={uid}:{gid}', '-L', 'THOR_TEST', device] if uid > 0 else ['mkfs.ext4', '-L', 'THOR_TEST', device])
        if fs == 'ext4'
        else _exfat_mkfs_args(device)
    )
    print(command(args))
    print('FORMATTED_DEVICE=' + device)


def fio_args(
    path,
    size,
    mode,
    bs='1M',
    iodepth=1,
    numjobs=1,
    ioengine='psync',
    verify_write=None,
    time_based=False,
    runtime=None,
    rwmixread=None,
):
    """Build authoritative fio arguments (O_DIRECT, incompressible random buffers, end_fsync)."""
    rw_arg = 'write' if mode == 'verify' else mode
    if verify_write is None:
        verify_write = mode == 'write'
    args = [
        'fio',
        '--name=thor-' + (mode if mode != 'verify' else 'sequential'),
        '--filename=' + str(path),
        '--size=' + str(size),
        '--rw=' + rw_arg,
        '--bs=' + str(bs),
        '--ioengine=' + str(ioengine),
        '--iodepth=' + str(iodepth),
        '--numjobs=' + str(numjobs),
        '--direct=1',
        '--invalidate=1',
        '--refill_buffers=1',
        '--scramble_buffers=1',
        '--end_fsync=1',
        '--group_reporting=1',
        '--output-format=json',
    ]
    if mode in ('randwrite', 'randread', 'randrw'):
        args += ['--randrepeat=0', '--norandommap=1']
    if rwmixread is not None and mode == 'randrw':
        args.append('--rwmixread=' + str(int(rwmixread)))
    if time_based and runtime:
        args += ['--time_based=1', '--runtime=' + str(int(runtime))]
    if mode == 'verify':
        args += ['--verify_fatal=1', '--verify_dump=0', '--do_verify=1', '--verify=crc32c', '--verify_only=1']
    elif verify_write and mode == 'write' and int(numjobs) == 1:
        args += ['--verify_fatal=1', '--verify_dump=0', '--do_verify=0', '--verify=crc32c']
    else:
        args += ['--do_verify=0']
    return args


def _extract_clat_stats(clat):
    clat = clat or {}
    pct = clat.get('percentile') or {}
    p50 = pct.get('50.000000')
    p95 = pct.get('95.000000')
    p99 = pct.get('99.000000')
    p999 = pct.get('99.900000')
    max_ns = clat.get('max')
    min_ns = clat.get('min')
    return {
        'mean_latency_ms': clat.get('mean', 0) / 1e6,
        'p50_latency_ms': (p50 / 1e6 if p50 is not None else None),
        'p95_latency_ms': (p95 / 1e6 if p95 is not None else None),
        'p99_latency_ms': (p99 / 1e6 if p99 is not None else None),
        'p999_latency_ms': (p999 / 1e6 if p999 is not None else None),
        'max_latency_ms': (max_ns / 1e6 if max_ns is not None else None),
        'min_latency_ms': (min_ns / 1e6 if min_ns is not None else None),
    }


def summarize(result, mode):
    job = result['jobs'][0]
    if job.get('error', 0):
        raise RuntimeError('fio 错误：' + str(job['error']))
    if mode == 'mixed':
        rdata = job.get('read') or {}
        wdata = job.get('write') or {}
        r_mib = (rdata['bw_bytes'] / 1048576) if 'bw_bytes' in rdata else (rdata.get('bw', 0) / 1024)
        w_mib = (wdata['bw_bytes'] / 1048576) if 'bw_bytes' in wdata else (wdata.get('bw', 0) / 1024)
        total_mib = r_mib + w_mib
        r_iops = float(rdata.get('iops', 0.0))
        w_iops = float(wdata.get('iops', 0.0))
        r_lat = _extract_clat_stats(rdata.get('clat_ns'))
        w_lat = _extract_clat_stats(wdata.get('clat_ns'))
        r_bytes = int(rdata.get('io_bytes', 0))
        w_bytes = int(wdata.get('io_bytes', 0))
        sec = max(rdata.get('runtime', 0), wdata.get('runtime', 0)) / 1000
        def _max_opt(a, b):
            vals = [v for v in (a, b) if v is not None]
            return max(vals) if vals else None
        return {
            'MiB/s': total_mib,
            'MB/s': mib_to_mb(total_mib),
            'IOPS': r_iops + w_iops,
            'read_MiB/s': r_mib,
            'write_MiB/s': w_mib,
            'read_IOPS': r_iops,
            'write_IOPS': w_iops,
            'read_p50_latency_ms': r_lat['p50_latency_ms'],
            'read_p99_latency_ms': r_lat['p99_latency_ms'],
            'write_p50_latency_ms': w_lat['p50_latency_ms'],
            'write_p99_latency_ms': w_lat['p99_latency_ms'],
            'bytes': r_bytes + w_bytes,
            'seconds': sec,
            'mean_latency_ms': (r_lat['mean_latency_ms'] * r_iops + w_lat['mean_latency_ms'] * w_iops) / max(1e-9, r_iops + w_iops),
            'p50_latency_ms': _max_opt(r_lat['p50_latency_ms'], w_lat['p50_latency_ms']),
            'p95_latency_ms': _max_opt(r_lat['p95_latency_ms'], w_lat['p95_latency_ms']),
            'p99_latency_ms': _max_opt(r_lat['p99_latency_ms'], w_lat['p99_latency_ms']),
            'p999_latency_ms': _max_opt(r_lat['p999_latency_ms'], w_lat['p999_latency_ms']),
            'max_latency_ms': _max_opt(r_lat['max_latency_ms'], w_lat['max_latency_ms']),
            'min_latency_ms': min((v for v in (r_lat['min_latency_ms'], w_lat['min_latency_ms']) if v is not None), default=None),
        }
    data = job[mode]
    lat = _extract_clat_stats(data.get('clat_ns'))
    bw_mib = (data['bw_bytes'] / 1048576) if 'bw_bytes' in data else (data.get('bw', 0) / 1024)
    return {
        'MiB/s': bw_mib,
        'MB/s': mib_to_mb(bw_mib),
        'IOPS': data.get('iops', 0.0),
        'bytes': data.get('io_bytes', 0),
        'seconds': data.get('runtime', 0) / 1000,
        **lat,
    }


def decode_fio_updates(buffer):
    """Decode complete concatenated fio JSON snapshots, skipping leading non-JSON notes."""
    snapshots = []
    decoder = json.JSONDecoder()
    while buffer.strip():
        buffer = buffer.lstrip()
        if not buffer.startswith('{'):
            brace = buffer.find('{')
            if brace == -1:
                break
            buffer = buffer[brace:]
        try:
            item, end = decoder.raw_decode(buffer)
        except json.JSONDecodeError:
            break
        snapshots.append(item)
        buffer = buffer[end:]
    return snapshots, buffer


def test_progress(completed_stages, phase_bytes, size, rounds, stages_per_round=3):
    # Reserve 100% for successful verification, cleanup and report persistence.
    total_stages = max(1, stages_per_round * rounds)
    denom = max(1, size)
    fraction = (completed_stages + min(1, max(0, phase_bytes / denom))) / total_stages
    return min(99.9, max(0, fraction * 100))


def error_feedback(error):
    raw = str(error)
    low = raw.lower()
    rules = [
        (('input/output error', 'i/o error', 'errno 5', '设备断开'), 'E_IO', '磁盘读写或连接异常', '停止测试，检查 USB 线、硬盘盒和供电；恢复连接后刷新磁盘。不要直接重复写入。'),
        (('devicebusy', 'target is busy', 'device is busy'), 'E_BUSY', '分区正在被其他程序使用', '关闭此分区内的文件和文件管理器，并让终端退出该目录，再卸载。'),
        (('permission denied', '权限', 'not authorized', 'authentication'), 'E_PERMISSION', '权限不足或授权未完成', '使用桌面登录用户操作，检查挂载目录写权限；格式化需完成管理员认证。'),
        (('no space', '空间不足'), 'E_SPACE', '可用空间不足', '减小测试文件大小或释放空间，保留至少 256 MiB 或测试大小的 5%。'),
        (('read-only', '只读'), 'E_READONLY', '磁盘只读或受保护', '选择可写的数据分区；检查文件系统状态，不要对系统盘测试。'),
        (('verify failed', 'bad magic', 'crc', 'checksum'), 'E_VERIFY', '完整性校验失败', '保留报告，检查连接与磁盘健康；本轮数据不能判为通过。'),
        (('invalid argument', 'direct'), 'E_DIRECT', '文件系统或设备不支持当前直接 I/O', '检查文件系统和挂载方式；建议使用原生 ext4 数据分区后重新测试。'),
        (('系统盘',), 'E_PROTECTED', '系统盘受保护', '请选择独立的数据盘，系统盘上的其他分区也禁止操作。'),
        (('大小', '轮数', 'could not convert', 'invalid literal'), 'E_INPUT', '测试参数无效', '大小填写正数且为整 MiB；轮数为 1–10000 的整数。'),
        (('未挂载', '先挂载', '先选择', '已变化'), 'E_DEVICE', '设备选择或挂载状态无效', '刷新并选择目标分区，挂载后再开始测试。'),
        (('no such file', 'not found'), 'E_MISSING', '设备、文件或依赖不存在', '刷新设备；确认 fio、udisks2 和文件系统工具已正确安装。'),
        (('timed out', 'timeout'), 'E_TIMEOUT', '操作超时', '检查设备连接和系统状态；确认操作结束后再重试。'),
    ]
    for needles, code, title, advice in rules:
        if any(n in low for n in needles):
            return {'code': code, 'title': title, 'advice': advice, 'detail': raw}
    return {'code': 'E_OPERATION', 'title': '操作未完成', 'advice': '查看下方原始错误和日志，修正原因后再重试；可导出日志供排查。', 'detail': raw}


def _enrich_legacy_metrics(row, mode):
    """Fill missing p99/max latency from raw fio data when loading older reports."""
    data = dict(row[mode])
    raw = row.get(mode + '_raw')
    if isinstance(raw, dict) and raw.get('jobs'):
        direction = 'read' if mode == 'verify' else mode
        clat = (raw['jobs'][0].get(direction, {}) or {}).get('clat_ns', {}) or {}
        if data.get('p99_latency_ms') is None:
            p99 = clat.get('percentile', {}).get('99.000000')
            if p99 is not None:
                data['p99_latency_ms'] = p99 / 1e6
        if data.get('max_latency_ms') is None and clat.get('max') is not None:
            data['max_latency_ms'] = clat['max'] / 1e6
    return data


def main():
    if sys.version_info < (3, 8):
        raise SystemExit('需要 Python 3.10 及以上版本（最低 3.8），当前版本：' + platform.python_version())
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    # Linux 桌面下若仍以普通用户启动，先弹窗请求管理员/root密码登录并原地 exec 为 root 进程持续运行
    if os.name == 'posix' and hasattr(os, 'geteuid') and os.geteuid() != 0 and os.environ.get('THOR_SKIP_ROOT_ELEVATE') != '1':
        if shutil.which('sudo'):
            elevate_root = tk.Tk()
            elevate_root.withdraw()
            try:
                while subprocess.run(['sudo', '-n', '-v'], capture_output=True).returncode != 0:
                    pwd_input = simpledialog.askstring(
                        'Root 管理员权限登录',
                        'Thor 磁盘测试需要 root 权限以完成底层设备检测、挂载/卸载、格式化与 O_DIRECT 读写压测。\n\n'
                        '请输入当前用户的 sudo / root 密码（登录后本窗口将全程保持 root 权限）：',
                        show='*',
                        parent=elevate_root,
                    )
                    if pwd_input is None:
                        messagebox.showwarning('需要 root 权限', '未完成管理员密码登录，程序将退出。', parent=elevate_root)
                        elevate_root.destroy()
                        return
                    chk = subprocess.run(
                        ['sudo', '-S', '-p', '', '-v'],
                        input=pwd_input + '\n',
                        text=True,
                        encoding='utf-8',
                        errors='replace',
                        capture_output=True,
                        timeout=30,
                    )
                    del pwd_input
                    if chk.returncode == 0:
                        break
                    messagebox.showerror('密码错误', '管理员密码验证失败，请重试：\n' + (chk.stderr or '').strip(), parent=elevate_root)
            finally:
                try:
                    elevate_root.destroy()
                except Exception:
                    pass
            if os.environ.get('DISPLAY') and shutil.which('xhost'):
                subprocess.run(['xhost', '+si:localuser:root'], capture_output=True, timeout=5)
            orig_uid = str(os.getuid())
            orig_gid = str(os.getgid())
            orig_user = os.environ.get('USER') or os.environ.get('LOGNAME') or ''
            orig_home = str(Path.home())
            os.execvp(
                'sudo',
                [
                    'sudo', '-n', '-E', 'env',
                    f'THOR_ORIGIN_USER={orig_user}',
                    f'THOR_ORIGIN_UID={orig_uid}',
                    f'THOR_ORIGIN_GID={orig_gid}',
                    f'THOR_ORIGIN_HOME={orig_home}',
                    sys.executable,
                    str(Path(__file__).resolve()),
                    *sys.argv[1:],
                ],
            )

    root = tk.Tk()
    root.title(f'Thor 磁盘读写测试上位机 · v{APP_VERSION}')
    try:
        _logo_file = Path(__file__).resolve().parent / 'mscape_logo.png'
        if _logo_file.is_file():
            root._mscape_icon = tk.PhotoImage(file=str(_logo_file))
            root.iconphoto(True, root._mscape_icon)
    except Exception:
        pass
    screen_h = root.winfo_screenheight()
    screen_w = root.winfo_screenwidth()
    init_w = min(1360, max(960, min(screen_w - 40, screen_w - 80 if screen_w > 1200 else screen_w - 20)))
    init_h = min(940, max(680, min(screen_h - 50, screen_h - 80 if screen_h > 840 else screen_h - 40)))
    root.geometry(f'{init_w}x{init_h}')
    root.minsize(min(960, max(800, screen_w - 40)), min(680, max(600, screen_h - 60)))
    root.configure(background=PALETTE['bg'])

    style = ttk.Style(root)
    style.theme_use('clam')

    events = queue.Queue()
    cancel = threading.Event()
    state = {
        'rows': {},
        'busy': False,
        'proc': None,
        'report': None,
        'testing': False,
        'outcome': '就绪',
        'started': None,
        'selected_free': None,
        'selected_dev': None,
        'current_round': 0,
        'total_rounds': 1,
        'link_ref': '—',
    }
    _orig_uid, _orig_gid, _orig_user, _orig_home = _resolve_origin_identity()
    _base_home = _orig_home if (_is_root() and _orig_uid > 0 and _orig_home.exists()) else Path.home()
    reports = _base_home / '.local/share/thor-disk-bench/reports'
    reports.mkdir(parents=True, exist_ok=True)
    _chown_to_origin(reports.parent)
    _chown_to_origin(reports)
    pending_file = reports.parent / 'pending-io.json'
    settings_file = reports.parent / 'ui-settings.json'

    ui_settings = load_ui_settings(settings_file)
    fm = FontManager(root, style, ui_settings)
    fm.apply()
    telemetry = TelemetryTracker()

    is_root_proc = _is_root()
    admin_session = {'authorized': is_root_proc, 'is_root': is_root_proc}
    auth_var = tk.StringVar(value='权限: ROOT (已保持)' if is_root_proc else '权限: 普通用户')

    def sync_auth_badge():
        if admin_session['is_root']:
            auth_var.set('权限: ROOT (已保持)')
            auth_badge.configure(bg='#14532d', fg='#bbf7d0')
        elif admin_session['authorized']:
            auth_var.set('权限: 管理员已授权')
            auth_badge.configure(bg='#14532d', fg='#bbf7d0')
        else:
            auth_var.set('权限: 普通用户')
            auth_badge.configure(bg=PALETTE['header_surface'], fg=PALETTE['header_muted'])

    def ensure_admin():
        if _is_root():
            admin_session['authorized'] = True
            admin_session['is_root'] = True
            sync_auth_badge()
            return
        if subprocess.run(['sudo', '-n', '-v'], capture_output=True).returncode == 0:
            admin_session['authorized'] = True
            sync_auth_badge()
            return
        password = simpledialog.askstring(
            '管理员授权',
            '请输入当前桌面用户的 sudo 密码。本窗口保持授权，后续切换接口无需重复输入。',
            show='*',
        )
        if password is None:
            raise RuntimeError('用户取消管理员授权')
        result = subprocess.run(['sudo', '-S', '-p', '', '-v'], input=password + '\n', text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=30)
        del password
        if result.returncode:
            raise RuntimeError('管理员授权失败：' + result.stderr.strip())
        admin_session['authorized'] = True
        sync_auth_badge()

    def refresh_admin():
        if _is_root():
            return
        if admin_session['authorized']:
            def renew():
                if subprocess.run(['sudo', '-n', '-v'], capture_output=True).returncode:
                    admin_session['authorized'] = False
                    events.put(('auth', False))
            threading.Thread(target=renew, daemon=True).start()
        root.after(60000, refresh_admin)

    def pending_io():
        if not pending_file.exists():
            return None
        try:
            pending = json.loads(pending_file.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError, ValueError):
            pending_file.unlink(missing_ok=True)
            return None
        proc = Path('/proc') / str(pending['pid'])
        try:
            cmd = (proc / 'cmdline').read_bytes()
        except FileNotFoundError:
            pending_file.unlink(missing_ok=True)
            return None
        if b'fio' in cmd and b'.thor-bench-' in cmd:
            return pending
        pending_file.unlink(missing_ok=True)
        return None

    def check_pending():
        pending = pending_io()
        if pending:
            raise RuntimeError(
                f"磁盘 I/O 仍未退出（PID {pending['pid']}）。界面已恢复，但暂时禁止新测试、挂载和格式化。"
                f"请恢复设备连接，必要时重启设备。残留文件：{pending.get('path', '未知')}"
            )

    # ------------------------------------------------------------------
    # Helper: Styled Industrial Panel Card
    # ------------------------------------------------------------------
    def make_panel(parent, badge_text, title_text):
        outer = tk.Frame(
            parent,
            bg=PALETTE['surface'],
            highlightthickness=1,
            highlightbackground=PALETTE['border'],
            bd=0,
        )
        head = tk.Frame(outer, bg=PALETTE['surface_alt'])
        head.pack(fill='x')
        left = tk.Frame(head, bg=PALETTE['surface_alt'])
        left.pack(side='left', padx=(8, 6), pady=3)
        tk.Label(
            left,
            text=badge_text,
            font=fm.fonts['badge'],
            bg=PALETTE['accent_soft'],
            fg=PALETTE['accent_text'],
            padx=5,
            pady=1,
        ).pack(side='left', padx=(0, 6))
        tk.Label(
            left,
            text=title_text,
            font=fm.fonts['section'],
            bg=PALETTE['surface_alt'],
            fg=PALETTE['text'],
        ).pack(side='left')
        right = tk.Frame(head, bg=PALETTE['surface_alt'])
        right.pack(side='right', padx=(6, 8), pady=2)
        tk.Frame(outer, bg=PALETTE['border'], height=1).pack(fill='x')
        body = tk.Frame(outer, bg=PALETTE['surface'])
        body.pack(fill='both', expand=True, padx=9, pady=6)
        return outer, right, body

    # ------------------------------------------------------------------
    # Top Command & Global Status Header Bar
    # ------------------------------------------------------------------
    header_wrap = tk.Frame(root, bg=PALETTE['header_bg'])
    header_wrap.pack(fill='x')
    top = tk.Frame(header_wrap, bg=PALETTE['header_bg'], padx=14, pady=5)
    top.pack(fill='x')
    tk.Frame(header_wrap, bg=PALETTE['accent'], height=2).pack(fill='x')

    brand = tk.Frame(top, bg=PALETTE['header_bg'])
    brand.pack(side='left')
    tk.Frame(brand, bg='#38bdf8', width=4).pack(side='left', fill='y', padx=(0, 10), pady=1)
    title_col = tk.Frame(brand, bg=PALETTE['header_bg'])
    title_col.pack(side='left')
    title_line = tk.Frame(title_col, bg=PALETTE['header_bg'])
    title_line.pack(anchor='w')
    tk.Label(
        title_line,
        text='THOR 磁盘读写测试上位机',
        font=fm.fonts['title'],
        bg=PALETTE['header_bg'],
        fg=PALETTE['header_fg'],
    ).pack(side='left')
    tk.Label(
        title_line,
        text=f'v{APP_VERSION}',
        font=fm.fonts['badge'],
        bg='#1e3a5f',
        fg='#93c5fd',
        padx=6,
        pady=1,
    ).pack(side='left', padx=(8, 0))
    tk.Label(
        title_col,
        text='Jetson Thor 顺序读写性能与 CRC32C 完整性测试平台',
        font=fm.fonts['subtitle'],
        bg=PALETTE['header_bg'],
        fg=PALETTE['header_muted'],
    ).pack(anchor='w')

    # Right header: Status Pill + Auth Pill + Font Quick Adjusters
    top_right = tk.Frame(top, bg=PALETTE['header_bg'])
    top_right.pack(side='right')

    status = tk.StringVar(value='就绪')
    status_pill = tk.Frame(top_right, bg=PALETTE['header_surface'], highlightthickness=1, highlightbackground=PALETTE['header_border'], padx=10, pady=4)
    status_pill.pack(side='right', padx=(8, 0))
    status_dot = tk.Label(status_pill, text='●', font=fm.fonts['status'], bg=PALETTE['header_surface'], fg='#38bdf8')
    status_dot.pack(side='left', padx=(0, 5))
    status_lbl = tk.Label(status_pill, textvariable=status, font=fm.fonts['status'], bg=PALETTE['header_surface'], fg=PALETTE['header_fg'])
    status_lbl.pack(side='left')

    def update_status_style(*_args):
        text = status.get()
        if any(k in text for k in ('通过', 'PASS')):
            bg, fg, dot, bd = PALETTE['pass_bg'], PALETTE['pass_fg'], '#16a34a', '#86efac'
        elif any(k in text for k in ('失败', 'FAIL', '错误', '禁止')):
            bg, fg, dot, bd = PALETTE['fail_bg'], PALETTE['fail_fg'], '#dc2626', '#fca5a5'
        elif any(k in text for k in ('停止', 'CANCELLED', 'WARNING', '清理失败')):
            bg, fg, dot, bd = PALETTE['warn_bg'], PALETTE['warn_fg'], '#d97706', '#fcd34d'
        elif any(k in text for k in ('执行', '进行', '正在', '写入', '读取', '校验')):
            bg, fg, dot, bd = '#dbeafe', '#1d4ed8', '#2563eb', '#93c5fd'
        else:
            bg, fg, dot, bd = PALETTE['header_surface'], PALETTE['header_fg'], '#38bdf8', PALETTE['header_border']
        status_pill.configure(bg=bg, highlightbackground=bd)
        status_dot.configure(bg=bg, fg=dot)
        status_lbl.configure(bg=bg, fg=fg)

    status.trace_add('write', update_status_style)
    update_status_style()

    auth_badge = tk.Label(
        top_right,
        textvariable=auth_var,
        font=fm.fonts['small'],
        bg='#14532d' if is_root_proc else PALETTE['header_surface'],
        fg='#bbf7d0' if is_root_proc else PALETTE['header_muted'],
        padx=8,
        pady=5,
    )
    auth_badge.pack(side='right', padx=(8, 0))

    # Font quick-adjustment capsule in top bar
    font_bar = tk.Frame(
        top_right,
        bg=PALETTE['header_surface'],
        highlightthickness=1,
        highlightbackground=PALETTE['header_border'],
        padx=6,
        pady=3,
    )
    font_bar.pack(side='right')
    tk.Label(font_bar, text='字体', font=fm.fonts['small'], bg=PALETTE['header_surface'], fg=PALETTE['header_muted']).pack(side='left', padx=(2, 4))

    scale_badge_var = tk.StringVar(value=f"{fm.settings['scale']}%")
    footer_font_var = tk.StringVar()

    def sync_font_indicators():
        uf, mf = fm.resolved_families()
        sc = fm.settings['scale']
        scale_badge_var.set(f'{sc}%')
        footer_font_var.set(f'显示 {sc}% · {uf} / {mf}')

    def apply_font_settings(new_cfg):
        applied = fm.apply(new_cfg)
        save_ui_settings(settings_file, applied)
        _chown_to_origin(settings_file)
        sync_font_indicators()
        root.after_idle(draw_progress)

    def nudge_scale(delta):
        cfg = dict(fm.settings)
        cfg['scale'] = clamp_scale(cfg['scale'] + delta)
        apply_font_settings(cfg)

    def reset_scale(_event=None):
        cfg = dict(fm.settings)
        cfg['scale'] = DEFAULT_UI_SETTINGS['scale']
        apply_font_settings(cfg)

    ttk.Button(font_bar, text='A-', style='Header.TButton', width=3, command=lambda: nudge_scale(-10)).pack(side='left', padx=(0, 2))
    scale_lbl = tk.Label(
        font_bar,
        textvariable=scale_badge_var,
        font=fm.fonts['mono_small'],
        bg=PALETTE['header_bg'],
        fg='#e2e8f0',
        padx=6,
        pady=2,
        cursor='hand2',
    )
    scale_lbl.pack(side='left', fill='y', padx=2)
    scale_lbl.bind('<Button-1>', reset_scale)
    ttk.Button(font_bar, text='A+', style='Header.TButton', width=3, command=lambda: nudge_scale(10)).pack(side='left', padx=(2, 4))
    ttk.Button(
        font_bar,
        text='格式设置',
        style='Header.TButton',
        command=lambda: open_font_settings_dialog(root, fm, apply_font_settings),
    ).pack(side='left')
    ttk.Button(
        font_bar,
        text='参数说明',
        style='Header.TButton',
        command=lambda: open_parameter_guide_dialog(root, fm),
    ).pack(side='left', padx=(4, 0))

    root.bind('<Control-plus>', lambda _e: nudge_scale(10))
    root.bind('<Control-equal>', lambda _e: nudge_scale(10))
    root.bind('<Control-KP_Add>', lambda _e: nudge_scale(10))
    root.bind('<Control-minus>', lambda _e: nudge_scale(-10))
    root.bind('<Control-KP_Subtract>', lambda _e: nudge_scale(-10))
    root.bind('<Control-0>', reset_scale)

    # ------------------------------------------------------------------
    # Footer (packed bottom FIRST so it is always visible at any resize)
    # ------------------------------------------------------------------
    footer_wrap = tk.Frame(root, bg=PALETTE['surface'])
    footer_wrap.pack(side='bottom', fill='x')
    tk.Frame(footer_wrap, bg=PALETTE['border'], height=1).pack(fill='x')
    footer = tk.Frame(footer_wrap, bg=PALETTE['surface'], padx=14, pady=4)
    footer.pack(fill='x')
    footer_btns = tk.Frame(footer, bg=PALETTE['surface'])
    footer_btns.pack(side='right', padx=(8, 0))
    reportvar = tk.StringVar(value='报告自动保存在用户目录；支持 JSON 与 HTML 报告导出。')
    footer_left = tk.Frame(footer, bg=PALETTE['surface'])
    footer_left.pack(side='left', fill='x', expand=True)
    tk.Label(
        footer_left,
        text='报告',
        font=fm.fonts['badge'],
        bg=PALETTE['surface_tint'],
        fg=PALETTE['accent_text'],
        padx=6,
        pady=1,
    ).pack(side='left', padx=(0, 6))
    tk.Label(
        footer_left,
        textvariable=footer_font_var,
        font=fm.fonts['mono_small'],
        bg=PALETTE['surface'],
        fg=PALETTE['text_muted'],
        padx=6,
    ).pack(side='right')
    report_lbl = tk.Label(
        footer_left,
        textvariable=reportvar,
        font=fm.fonts['small'],
        bg=PALETTE['surface'],
        fg=PALETTE['text_secondary'],
        anchor='w',
        width=1,
    )
    report_lbl.pack(side='left', fill='x', expand=True)
    sync_font_indicators()

    # ------------------------------------------------------------------
    # Zone 1: Device Selection (Left) + Selected Device Summary (Right)
    # ------------------------------------------------------------------
    zone1 = tk.Frame(root, bg=PALETTE['bg'])
    zone1.pack(fill='x', padx=14, pady=(6, 5))
    zone1.columnconfigure(0, weight=65, uniform='z1')
    zone1.columnconfigure(1, weight=35, uniform='z1')

    disk_panel, disktools, disk_body = make_panel(zone1, '01', '目标磁盘与分区列表')
    disk_panel.grid(row=0, column=0, sticky='nsew', padx=(0, 6))

    columns = ('device', 'size', 'fs', 'mount', 'transport', 'protection')
    diskgrid = tk.Frame(disk_body, bg=PALETTE['surface'])
    diskgrid.pack(fill='both', expand=True)
    diskgrid.columnconfigure(0, weight=1)
    diskgrid.rowconfigure(0, weight=1)

    table = ttk.Treeview(diskgrid, columns=columns, show='headings', height=4, selectmode='browse')
    for col, title, width in zip(
        columns,
        ('设备 / 分区', '容量 GiB', '格式', '挂载点', '接口 / 协商速率', '状态'),
        (140, 82, 65, 220, 170, 90),
    ):
        anchor = 'e' if col == 'size' else ('center' if col in ('fs', 'protection') else 'w')
        table.heading(col, text=title)
        table.column(col, width=width, minwidth=45, anchor=anchor)
    table.grid(row=0, column=0, sticky='nsew')
    dy = ttk.Scrollbar(diskgrid, orient='vertical', command=table.yview)
    dy.grid(row=0, column=1, sticky='ns')
    table.configure(yscrollcommand=dy.set)

    def fit_columns(event):
        weights = (0.19, 0.10, 0.08, 0.27, 0.24, 0.12)
        avail = max(1, event.width - 4)
        for col, weight in zip(columns, weights):
            table.column(col, width=max(38, int(avail * weight)), minwidth=32, stretch=False)

    table.bind('<Configure>', fit_columns)
    table.tag_configure('protected', foreground='#64748b', background='#f8fafc')
    table.tag_configure('data', foreground='#166534')
    table.tag_configure('data_alt', foreground='#166534', background='#f8fbf9')
    table.tag_configure('unmounted', foreground='#9a3412')

    # Right card of Zone 1: Selected Device Parameter Summary
    info = tk.StringVar(value='选择已挂载的数据分区；系统盘自动保护。')
    dev_panel, dev_head_right, dev_body = make_panel(zone1, 'DEV', '选中设备参数')
    dev_panel.grid(row=0, column=1, sticky='nsew')
    ttk.Button(
        dev_head_right,
        text='完整详情',
        style='Compact.TButton',
        command=lambda: messagebox.showinfo('设备详情', info.get()),
    ).pack(side='right')

    dev_vars = {
        'device': tk.StringVar(value='未选择分区'),
        'state': tk.StringVar(value='待选择'),
        'model': tk.StringVar(value='—'),
        'serial': tk.StringVar(value='—'),
        'interface': tk.StringVar(value='—'),
        'fs_cap': tk.StringVar(value='—'),
        'mount': tk.StringVar(value='未挂载'),
        'free': tk.StringVar(value='—'),
    }

    dev_top = tk.Frame(dev_body, bg=PALETTE['surface_alt'], highlightthickness=1, highlightbackground=PALETTE['border'], padx=8, pady=3)
    dev_top.pack(fill='x', pady=(0, 4))
    tk.Label(dev_top, textvariable=dev_vars['device'], font=fm.fonts['mono_bold'], bg=PALETTE['surface_alt'], fg=PALETTE['accent_text']).pack(side='left')
    dev_state_lbl = tk.Label(
        dev_top,
        textvariable=dev_vars['state'],
        font=fm.fonts['badge'],
        bg=PALETTE['surface_tint'],
        fg=PALETTE['text_secondary'],
        padx=7,
        pady=1,
    )
    dev_state_lbl.pack(side='right')

    dev_grid = tk.Frame(dev_body, bg=PALETTE['surface'])
    dev_grid.pack(fill='both', expand=True)
    dev_grid.columnconfigure(1, weight=1)
    dev_grid.columnconfigure(3, weight=1)

    def add_dev_row(row_idx, l1, v1, l2=None, v2=None, mono1=False, mono2=False, highlight1=False):
        tk.Label(dev_grid, text=l1, font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).grid(
            row=row_idx, column=0, sticky='w', pady=1, padx=(0, 6)
        )
        fg1 = PALETTE['accent_text'] if highlight1 else PALETTE['text']
        f1 = fm.fonts['mono_bold'] if highlight1 else (fm.fonts['mono_small'] if mono1 else fm.fonts['small'])
        lbl1 = tk.Label(dev_grid, textvariable=v1, font=f1, bg=PALETTE['surface'], fg=fg1, anchor='w')
        if l2 is None:
            lbl1.grid(row=row_idx, column=1, columnspan=3, sticky='ew', pady=1)
        else:
            lbl1.grid(row=row_idx, column=1, sticky='ew', pady=1, padx=(0, 8))
            tk.Label(dev_grid, text=l2, font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).grid(
                row=row_idx, column=2, sticky='w', pady=1, padx=(0, 6)
            )
            f2 = fm.fonts['mono_small'] if mono2 else fm.fonts['small']
            tk.Label(dev_grid, textvariable=v2, font=f2, bg=PALETTE['surface'], fg=PALETTE['text'], anchor='w').grid(
                row=row_idx, column=3, sticky='ew', pady=1
            )
        return lbl1

    add_dev_row(0, '接口速率', dev_vars['interface'], mono1=True, highlight1=True)
    add_dev_row(1, '格式/容量', dev_vars['fs_cap'], '可用空间', dev_vars['free'], mono1=True, mono2=True)
    add_dev_row(2, '型号', dev_vars['model'], '序列号', dev_vars['serial'], mono2=True)
    dev_mount_lbl = add_dev_row(3, '挂载路径', dev_vars['mount'], mono1=True)

    # ------------------------------------------------------------------
    # Zone 2: Split Operational Band
    #   Left:  02 Test Configuration & Basic Test Parameters
    #   Right: 03 Execution Progress & Important Parameters Dashboard
    # ------------------------------------------------------------------
    zone2 = tk.Frame(root, bg=PALETTE['bg'])
    zone2.pack(fill='x', padx=14, pady=(0, 5))
    zone2.columnconfigure(0, weight=40, uniform='z2')
    zone2.columnconfigure(1, weight=60, uniform='z2')

    # --- Left Panel: 02 测试配置与基本参数 ---
    cfg_panel, cfg_head_right, controls = make_panel(zone2, '02', '测试配置')
    cfg_panel.grid(row=0, column=0, sticky='nsew', padx=(0, 6))

    available_engines = detect_fio_engines() if shutil.which('fio') else {'native-odirect'}
    allow_sys_var = tk.BooleanVar(value=False)
    media_tier_var = tk.StringVar(value='auto')
    tier_name_map = {MEDIA_TIERS[tid]['short']: tid for tid in MEDIA_TIER_ORDER}
    tier_display_var = tk.StringVar(value=MEDIA_TIERS['auto']['short'])
    profile_id_var = tk.StringVar(value='seq_verify')
    profile_name_map = {BENCH_PROFILES[pid]['short']: pid for pid in PROFILE_ORDER}
    profile_display_var = tk.StringVar(value=BENCH_PROFILES['seq_verify']['short'])
    custom_opts = dict(DEFAULT_CUSTOM_OPTIONS)

    tier_combo = ttk.Combobox(
        cfg_head_right,
        textvariable=tier_display_var,
        values=[MEDIA_TIERS[tid]['short'] for tid in MEDIA_TIER_ORDER],
        state='readonly',
        width=11,
    )
    tier_combo.pack(side='left', padx=(0, 4))

    profile_combo = ttk.Combobox(
        cfg_head_right,
        textvariable=profile_display_var,
        values=[BENCH_PROFILES[pid]['short'] for pid in PROFILE_ORDER],
        state='readonly',
        width=12,
    )
    profile_combo.pack(side='left', padx=(0, 4))

    sizevar = tk.StringVar(value='10')
    unit = tk.StringVar(value='GiB')
    rounds = tk.StringVar(value='1')

    configrow = tk.Frame(controls, bg=PALETTE['surface'])
    configrow.pack(fill='x')
    tk.Label(configrow, text='单轮文件', font=fm.fonts['body_bold'], bg=PALETTE['surface'], fg=PALETTE['text']).pack(side='left')
    sizeentry = ttk.Entry(configrow, textvariable=sizevar, width=7, font=fm.fonts['mono'])
    sizeentry.pack(side='left', padx=(6, 4))
    unitentry = ttk.Combobox(configrow, textvariable=unit, values=['GiB', 'MiB'], state='readonly', width=5)
    unitentry.pack(side='left')
    tk.Label(configrow, text='轮数', font=fm.fonts['body_bold'], bg=PALETTE['surface'], fg=PALETTE['text']).pack(side='left', padx=(12, 0))
    roundentry = ttk.Entry(configrow, textvariable=rounds, width=5, font=fm.fonts['mono'])
    roundentry.pack(side='left', padx=(6, 0))

    presetrow = tk.Frame(controls, bg=PALETTE['surface'])
    presetrow.pack(fill='x', pady=(4, 0))
    tk.Label(presetrow, text='预设', font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).pack(side='left', padx=(0, 5))

    actionrow = tk.Frame(controls, bg=PALETTE['surface'])
    actionrow.pack(fill='x', pady=(4, 2))

    sys_opt_row = tk.Frame(controls, bg=PALETTE['surface'])
    sys_opt_row.pack(fill='x', pady=(0, 3))
    sys_bench_chk = ttk.Checkbutton(
        sys_opt_row,
        text='允许 eMMC / 系统盘安全文件测速（禁格式化 · 预留≥2GiB且≤50%空间）',
        variable=allow_sys_var,
        command=lambda: (selection(None) if table.selection() else update_plan()),
    )
    sys_bench_chk.pack(side='left')

    # Basic Test Parameters (测试基本参数) Dynamic Structured Box
    spec_box = tk.Frame(
        controls,
        bg=PALETTE['surface_alt'],
        highlightthickness=1,
        highlightbackground=PALETTE['border'],
        padx=7,
        pady=3,
    )
    spec_box.pack(fill='x')
    spec_box.columnconfigure(1, weight=1)
    spec_box.columnconfigure(3, weight=1)

    spec_k_vars = [tk.StringVar() for _ in range(6)]
    spec_v_vars = [tk.StringVar() for _ in range(6)]
    for idx in range(6):
        r_idx = idx // 2
        c_off = (idx % 2) * 2
        tk.Label(spec_box, textvariable=spec_k_vars[idx], font=fm.fonts['small'], bg=PALETTE['surface_alt'], fg=PALETTE['text_muted']).grid(
            row=r_idx, column=c_off, sticky='w', pady=0, padx=(0, 4)
        )
        tk.Label(spec_box, textvariable=spec_v_vars[idx], font=fm.fonts['mono_small'], bg=PALETTE['surface_alt'], fg=PALETTE['text']).grid(
            row=r_idx, column=c_off + 1, sticky='w', pady=0, padx=(0, 8 if c_off == 0 else 0)
        )

    plan_box = tk.Frame(controls, bg=PALETTE['surface'])
    plan_box.pack(fill='x', pady=(3, 0))
    plan_vol_var = tk.StringVar()
    plan_space_var = tk.StringVar()

    vol_row = tk.Frame(plan_box, bg=PALETTE['surface'])
    vol_row.pack(fill='x')
    tk.Label(vol_row, text='预计总量', font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).pack(side='left', padx=(0, 5))
    plan_vol_lbl = tk.Label(vol_row, textvariable=plan_vol_var, font=fm.fonts['mono_small'], bg=PALETTE['surface'], fg=PALETTE['text'])
    plan_vol_lbl.pack(side='left', fill='x')

    spc_row = tk.Frame(plan_box, bg=PALETTE['surface'])
    spc_row.pack(fill='x')
    tk.Label(spc_row, text='空间门槛', font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).pack(side='left', padx=(0, 5))
    plan_space_lbl = tk.Label(spc_row, textvariable=plan_space_var, font=fm.fonts['mono_small'], bg=PALETTE['surface'], fg=PALETTE['text_secondary'])
    plan_space_lbl.pack(side='left', fill='x')

    def _current_selected_node():
        if table.selection():
            return state['rows'].get(table.selection()[0])
        return None

    def refresh_profile_spec():
        pid = profile_id_var.get()
        items = profile_spec_items(
            pid,
            custom_opts=custom_opts,
            available_engines=available_engines,
            media_tier=media_tier_var.get(),
            device_info=_current_selected_node(),
        )
        for i, (k_t, v_t) in enumerate(items[:6]):
            spec_k_vars[i].set(k_t)
            spec_v_vars[i].set(v_t)
        update_plan()

    def update_plan(*_args):
        sel_is_sys = False
        if table.selection():
            sel_node = state['rows'].get(table.selection()[0])
            sel_is_sys = bool(sel_node and sel_node.get('protected'))
        plan = compute_test_plan(
            sizevar.get(),
            unit.get(),
            rounds.get(),
            state.get('selected_free'),
            profile_id=profile_id_var.get(),
            custom_opts=custom_opts,
            is_system_disk=sel_is_sys,
        )
        plan_vol_var.set(plan['summary_text'])
        plan_space_var.set(plan['space_text'])
        if not plan['valid']:
            plan_vol_lbl.configure(fg=PALETTE['warn_fg'])
            plan_space_lbl.configure(fg=PALETTE['text_muted'])
        else:
            plan_vol_lbl.configure(fg=PALETTE['text'])
            if plan['space_ok'] is True:
                plan_space_lbl.configure(fg=PALETTE['pass_fg'])
            elif plan['space_ok'] is False:
                plan_space_lbl.configure(fg=PALETTE['fail_fg'])
            else:
                plan_space_lbl.configure(fg=PALETTE['text_secondary'])

    def on_tier_selected(_event=None):
        media_tier_var.set(tier_name_map.get(tier_display_var.get(), 'auto'))
        refresh_profile_spec()

    def on_profile_selected(_event=None):
        chosen_pid = profile_name_map.get(profile_display_var.get(), 'seq_verify')
        profile_id_var.set(chosen_pid)
        refresh_profile_spec()

    def open_custom_dialog():
        def apply_custom(new_opts):
            custom_opts.clear()
            custom_opts.update(normalize_custom_options(new_opts))
            profile_id_var.set('custom')
            profile_display_var.set(BENCH_PROFILES['custom']['short'])
            refresh_profile_spec()
        open_custom_profile_dialog(root, fm, custom_opts, available_engines, apply_custom)

    tier_combo.bind('<<ComboboxSelected>>', on_tier_selected)
    profile_combo.bind('<<ComboboxSelected>>', on_profile_selected)
    custom_btn = ttk.Button(cfg_head_right, text='口径…', style='Compact.TButton', width=0, command=open_custom_dialog)
    custom_btn.pack(side='left', padx=(0, 3))
    guide_btn = ttk.Button(cfg_head_right, text='?', style='Compact.TButton', width=2, command=lambda: open_parameter_guide_dialog(root, fm))
    guide_btn.pack(side='left')

    for v in (sizevar, unit, rounds):
        v.trace_add('write', update_plan)
    refresh_profile_spec()

    # --- Right Panel: 03 核心进度与重要参数看板 ---
    prog_panel, prog_head_right, progressbox = make_panel(zone2, '03', '核心进度与重要参数看板')
    prog_panel.grid(row=0, column=1, sticky='nsew')

    round_badge_var = tk.StringVar(value='轮次 0 / 1')
    elapsedvar = tk.StringVar(value='已用时 00:00')
    tk.Label(
        prog_head_right,
        textvariable=elapsedvar,
        font=fm.fonts['mono_bold'],
        bg=PALETTE['surface_alt'],
        fg=PALETTE['text'],
    ).pack(side='right', padx=(10, 0))
    tk.Label(
        prog_head_right,
        textvariable=round_badge_var,
        font=fm.fonts['mono_small'],
        bg=PALETTE['accent_soft'],
        fg=PALETTE['accent_text'],
        padx=7,
        pady=1,
    ).pack(side='right')

    phasevar = tk.StringVar(value='等待开始 · 请选择已挂载的数据分区')
    phasehead = tk.Frame(progressbox, bg=PALETTE['surface'])
    phasehead.pack(fill='x', pady=(0, 3))
    tk.Label(phasehead, textvariable=phasevar, font=fm.fonts['body_bold'], bg=PALETTE['surface'], fg=PALETTE['text'], anchor='w').pack(
        side='left', fill='x', expand=True
    )

    progress = tk.DoubleVar(value=0)
    bar = tk.Canvas(progressbox, height=22, highlightthickness=1, highlightbackground=PALETTE['border'], background='#e2e8f0')
    bar.pack(fill='x')
    fill = bar.create_rectangle(0, 0, 0, 22, fill=PALETTE['accent'], outline='')
    caption = bar.create_text(0, 11, text='0.0%', fill='#0f172a', font=fm.fonts['progress'])

    def draw_progress(event=None):
        width = max(1, bar.winfo_width())
        height = max(18, bar.winfo_height())
        bar.coords(fill, 0, 0, width * progress.get() / 100.0, height)
        bar.coords(caption, width / 2, height / 2)
        bar.itemconfigure(
            caption,
            text=f'{progress.get():.1f}%',
            fill='white' if progress.get() >= 53 else '#0f172a',
            font=fm.fonts['progress'],
        )

    def set_progress(value):
        progress.set(round(max(progress.get(), min(100, value)), 1))
        draw_progress()

    bar.bind('<Configure>', draw_progress)
    fm.add_listener(draw_progress)

    # 3 Hero KPI Cards (重要核心参数主卡片)
    cards = tk.Frame(progressbox, bg=PALETTE['surface'])
    cards.pack(fill='x', pady=(6, 5))
    for i in range(3):
        cards.columnconfigure(i, weight=1, uniform='kpi')

    metrics = {}
    metric_notes = {}
    metric_subs = {}
    card_widgets = {}
    card_accents = {}

    card_specs = [
        ('write', '写入吞吐', 'SEQ / RND W', PALETTE['write'], PALETTE['write_soft']),
        ('read', '读取吞吐', 'SEQ / RND R', PALETTE['read'], PALETTE['read_soft']),
        ('verify', '完整性校验', 'CRC32C', PALETTE['verify'], PALETTE['verify_soft']),
    ]
    for col_idx, (key, title, eng, accent, soft_bg) in enumerate(card_specs):
        card = tk.Frame(
            cards,
            bg=soft_bg,
            highlightthickness=1,
            highlightbackground=PALETTE['border'],
            bd=0,
        )
        padx = (0, 6) if col_idx < 2 else (0, 0)
        card.grid(row=0, column=col_idx, sticky='nsew', padx=padx)

        stripe = tk.Frame(card, bg=accent, height=3)
        stripe.pack(fill='x')
        card_accents[key] = stripe

        hdr = tk.Frame(card, bg=soft_bg)
        hdr.pack(fill='x', padx=8, pady=(4, 0))
        tk.Label(hdr, text=title, font=fm.fonts['kpi_title'], bg=soft_bg, fg=PALETTE['text']).pack(side='left')
        tk.Label(hdr, text=eng, font=fm.fonts['mono_small'], bg=soft_bg, fg=accent).pack(side='right')

        metrics[key] = tk.StringVar(value='—')
        value_label = tk.Label(
            card,
            textvariable=metrics[key],
            font=fm.fonts['kpi'],
            bg=soft_bg,
            fg=accent if key != 'verify' else PALETTE['text'],
            anchor='w',
        )
        value_label.pack(fill='x', padx=8, pady=(1, 0))

        metric_notes[key] = tk.StringVar(value='等待测试')
        note_label = tk.Label(
            card,
            textvariable=metric_notes[key],
            font=fm.fonts['small'],
            bg=soft_bg,
            fg=PALETTE['text_secondary'],
            anchor='w',
        )
        note_label.pack(fill='x', padx=8)

        metric_subs[key] = tk.StringVar(value=telemetry.card_subtext(key))
        sub_label = tk.Label(
            card,
            textvariable=metric_subs[key],
            font=fm.fonts['mono_small'],
            bg=soft_bg,
            fg=PALETTE['text_muted'],
            anchor='w',
        )
        sub_label.pack(fill='x', padx=8, pady=(1, 4))

        card_widgets[key] = (card, value_label, note_label)

    def sync_verify_color(*_args):
        val = metrics['verify'].get()
        _, vlbl, _ = card_widgets['verify']
        stripe = card_accents['verify']
        if val in ('通过', '已完成'):
            vlbl.configure(fg=PALETTE['pass_fg'])
            stripe.configure(bg='#16a34a')
        elif '未' in val or '失败' in val:
            vlbl.configure(fg=PALETTE['fail_fg'])
            stripe.configure(bg=PALETTE['fail_fg'])
        elif val == '—':
            vlbl.configure(fg=PALETTE['text'])
            stripe.configure(bg=PALETTE['verify'])
        else:
            vlbl.configure(fg=PALETTE['verify'])
            stripe.configure(bg=PALETTE['verify'])

    metrics['verify'].trace_add('write', sync_verify_color)

    # Secondary Key Telemetry Matrix (6 Important Parameter Cells: 2 rows x 3 cols)
    tele_frame = tk.Frame(progressbox, bg=PALETTE['surface'])
    tele_frame.pack(fill='x')
    for i in range(3):
        tele_frame.columnconfigure(i, weight=1, uniform='tele')

    telemetry_vars = {
        'write_peak_low': tk.StringVar(value='—'),
        'read_peak_low': tk.StringVar(value='—'),
        'stability_write': tk.StringVar(value='—'),
        'lat_p99_wr': tk.StringVar(value='—'),
        'rand_or_mb': tk.StringVar(value='—'),
        'io_and_link': tk.StringVar(value='0 MiB'),
    }
    tele_cells = [
        ('写峰/低', 'write_peak_low'),
        ('读峰/低', 'read_peak_low'),
        ('写稳态', 'stability_write'),
        ('P99写/读', 'lat_p99_wr'),
        ('MB/4K参', 'rand_or_mb'),
        ('累计读写', 'io_and_link'),
    ]
    for idx, (label_text, var_key) in enumerate(tele_cells):
        r_idx, c_idx = divmod(idx, 3)
        cell = tk.Frame(
            tele_frame,
            bg=PALETTE['surface_alt'],
            highlightthickness=1,
            highlightbackground=PALETTE['border'],
            padx=7,
            pady=3,
        )
        cell.grid(row=r_idx, column=c_idx, sticky='nsew', padx=(0, 5 if c_idx < 2 else 0), pady=(0, 4 if r_idx == 0 else 0))
        tk.Label(cell, text=label_text, font=fm.fonts['small'], bg=PALETTE['surface_alt'], fg=PALETTE['text_muted'], anchor='w').pack(side='left', padx=(0, 4))
        tk.Label(cell, textvariable=telemetry_vars[var_key], font=fm.fonts['mono_small'], bg=PALETTE['surface_alt'], fg=PALETTE['text'], anchor='e').pack(side='right', fill='x', expand=True)

    def refresh_telemetry_ui():
        summary = telemetry.summary_fields()
        for k in ('write_peak_low', 'read_peak_low', 'stability_write', 'lat_p99_wr', 'rand_or_mb'):
            telemetry_vars[k].set(summary[k])
        telemetry_vars['io_and_link'].set(summary['total_io'])
        for mode in ('write', 'read', 'verify'):
            metric_subs[mode].set(telemetry.card_subtext(mode))

    # ------------------------------------------------------------------
    # Zone 3: Analytical Notebook (Results / Live Chart / Samples / Log / Errors)
    # ------------------------------------------------------------------
    notebook = ttk.Notebook(root)
    notebook.pack(fill='both', expand=True, padx=14, pady=(0, 6))

    detailtab = tk.Frame(notebook, bg=PALETTE['surface'], padx=8, pady=6)
    charttab = tk.Frame(notebook, bg=PALETTE['surface'])
    streamtab = tk.Frame(notebook, bg=PALETTE['surface'], padx=8, pady=6)
    logtab = tk.Frame(notebook, bg=PALETTE['surface'], padx=8, pady=6)
    errtab = tk.Frame(notebook, bg=PALETTE['surface'], padx=8, pady=6)

    notebook.add(detailtab, text='每轮结果')
    notebook.add(charttab, text='实时速率曲线')
    notebook.add(streamtab, text='吞吐量采样')
    notebook.add(logtab, text='运行日志')
    notebook.add(errtab, text='错误与处理建议')

    # Tab 1: Per-round results table (with binary MiB/s, decimal MB/s, IOPS, Avg/P99/Max latency!)
    res_cols = ('round', 'stage', 'speed', 'mb_s', 'iops', 'time', 'latency', 'p99', 'max_lat', 'status')
    res_titles = ('轮次', '阶段', 'MiB/s', 'MB/s', 'IOPS', '耗时 s', '均延 ms', 'P99 ms', '最大延迟 ms', '状态')
    resulttable = ttk.Treeview(detailtab, columns=res_cols, show='headings', height=5)
    for col, title in zip(res_cols, res_titles):
        resulttable.heading(col, text=title)
        resulttable.column(col, width=95, minwidth=46, anchor='center')
    resulttable.tag_configure('write', foreground='#1d4ed8')
    resulttable.tag_configure('read', foreground='#047857')
    resulttable.tag_configure('verify', foreground='#6d28d9')

    def fit_result_cols(event):
        weights = (0.05, 0.19, 0.10, 0.10, 0.10, 0.08, 0.09, 0.09, 0.10, 0.10)
        avail = max(1, event.width - 4)
        for col, w in zip(res_cols, weights):
            resulttable.column(col, width=max(38, int(avail * w)), minwidth=34, stretch=False)

    resulttable.bind('<Configure>', fit_result_cols)
    resultscroll = ttk.Scrollbar(detailtab, command=resulttable.yview)
    resultscroll.pack(side='right', fill='y')
    resulttable.configure(yscrollcommand=resultscroll.set)
    resulttable.pack(fill='both', expand=True)

    # Tab 2: Real-time & historical throughput chart
    chart = ThroughputChart(charttab, fm)
    chart.frame.pack(fill='both', expand=True)

    # Tab 3: Raw interval samples
    tk.Label(
        streamtab,
        text='约 1 秒区间平均速率（非瞬时峰值）；短时测试可能仅 1 个点。完整时间序列保存于 JSON 与 HTML 报告中。',
        font=fm.fonts['small'],
        bg=PALETTE['surface'],
        fg=PALETTE['text_muted'],
        anchor='w',
    ).pack(fill='x', pady=(0, 4))
    stream_cols = ('round', 'stage', 'seconds', 'interval', 'speed', 'bytes')
    stream = ttk.Treeview(streamtab, columns=stream_cols, show='headings', height=4)
    for col, label in zip(stream_cols, ('轮次', '阶段', '阶段时间 s', '区间 s', '区间 MiB/s', '累计 MiB')):
        stream.heading(col, text=label)
        stream.column(col, width=120, minwidth=60, anchor='center')

    def fit_stream_cols(event):
        weights = (0.09, 0.18, 0.17, 0.15, 0.21, 0.20)
        avail = max(1, event.width - 4)
        for col, w in zip(stream_cols, weights):
            stream.column(col, width=max(50, int(avail * w)), minwidth=40, stretch=False)

    stream.bind('<Configure>', fit_stream_cols)
    sy = ttk.Scrollbar(streamtab, command=stream.yview)
    sy.pack(side='right', fill='y')
    stream.configure(yscrollcommand=sy.set)
    stream.pack(fill='both', expand=True)

    # Tab 4: Dark Console Log
    log_tools = tk.Frame(logtab, bg=PALETTE['surface'])
    log_tools.pack(fill='x', pady=(0, 4))
    tk.Label(log_tools, text='实时操作与测量日志', font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['text_muted']).pack(side='left')
    log_wrap = tk.Frame(logtab, bg=PALETTE['console_bg'])
    log_wrap.pack(fill='both', expand=True)
    log = tk.Text(
        log_wrap,
        height=6,
        wrap='word',
        state='disabled',
        font=fm.fonts['log'],
        background=PALETTE['console_bg'],
        foreground=PALETTE['console_fg'],
        insertbackground='white',
        padx=10,
        pady=8,
        relief='flat',
    )
    log.tag_configure('ts', foreground=PALETTE['console_ts'])
    log.tag_configure('ok', foreground=PALETTE['console_ok'])
    log.tag_configure('warn', foreground=PALETTE['console_warn'])
    log.tag_configure('err', foreground=PALETTE['console_err'])
    scroll = ttk.Scrollbar(log_wrap, command=log.yview)
    scroll.pack(side='right', fill='y')
    log.configure(yscrollcommand=scroll.set)
    log.pack(fill='both', expand=True)

    def copy_log():
        root.clipboard_clear()
        root.clipboard_append(log.get('1.0', 'end').strip())
        status.set('日志已复制到剪贴板')

    def clear_log():
        log.configure(state='normal')
        log.delete('1.0', 'end')
        log.configure(state='disabled')

    ttk.Button(log_tools, text='清空显示', style='Compact.TButton', command=clear_log).pack(side='right')
    ttk.Button(log_tools, text='复制日志', style='Compact.TButton', command=copy_log).pack(side='right', padx=(0, 4))

    # Tab 5: Error & Handling Advice
    errorview = tk.Text(
        errtab,
        height=6,
        wrap='word',
        state='disabled',
        font=fm.fonts['body'],
        background=PALETTE['err_bg'],
        foreground=PALETTE['err_fg'],
        padx=12,
        pady=10,
        relief='flat',
    )
    errorview.tag_configure('title', font=fm.fonts['section'], foreground=PALETTE['fail_fg'])
    errorview.pack(fill='both', expand=True)

    # ------------------------------------------------------------------
    # Core Logging, Error Handling, Device Selection & Actions
    # ------------------------------------------------------------------
    def write(msg):
        log.configure(state='normal')
        ts = time.strftime('[%H:%M:%S] ')
        log.insert('end', ts, 'ts')
        tag = None
        if any(k in msg for k in ('未通过', '失败', 'E_', '错误')):
            tag = 'err'
        elif any(k in msg for k in ('PASS', '测试通过', '已挂载', '格式化完成')):
            tag = 'ok'
        elif any(k in msg for k in ('停止', '警告', '超时')):
            tag = 'warn'
        if tag:
            log.insert('end', msg + '\n', tag)
        else:
            log.insert('end', msg + '\n')
        log.see('end')
        log.configure(state='disabled')

    def show_error(error):
        feedback = error_feedback(error)
        text = f"{feedback['code']}  {feedback['title']}\n\n处理建议：{feedback['advice']}\n\n原始错误：\n{feedback['detail']}"
        errorview.configure(state='normal')
        errorview.delete('1.0', 'end')
        errorview.insert('end', f"{feedback['code']}  {feedback['title']}\n", 'title')
        errorview.insert('end', f"\n处理建议：{feedback['advice']}\n\n原始错误：\n{feedback['detail']}")
        errorview.configure(state='disabled')
        write(text)
        notebook.select(errtab)
        state['outcome'] = '操作失败'
        status.set('操作失败 · ' + feedback['code'])
        bar.itemconfigure(fill, fill=PALETTE['fail_fg'])

    root.report_callback_exception = lambda kind, value, tb: show_error(value)

    def selected():
        ids = table.selection()
        if not ids:
            raise RuntimeError('请先选择分区')
        old = state['rows'][ids[0]]
        new = state['rows'].get(old['name'])
        if not new or any(new.get(k) != old.get(k) for k in ('maj:min', 'size', 'serial')):
            raise RuntimeError('设备已变化，请刷新')
        return new

    def reset_device_summary(msg='选择已挂载的数据分区；系统盘自动保护。'):
        info.set(msg)
        state['selected_free'] = None
        state['selected_dev'] = None
        state['link_ref'] = '—'
        dev_vars['device'].set('未选择分区')
        dev_vars['state'].set('待选择')
        dev_state_lbl.configure(bg=PALETTE['surface_tint'], fg=PALETTE['text_secondary'])
        for k in ('model', 'serial', 'interface', 'fs_cap', 'free'):
            dev_vars[k].set('—')
        dev_vars['mount'].set('未挂载')
        update_plan()
        refresh_telemetry_ui()

    def apply_inventory(rows):
        old_rows = state['rows']
        previous = table.selection()
        state['rows'] = rows
        visible = {key for key, n in rows.items() if n['type'] in ('disk', 'part')}
        for key in table.get_children():
            if key not in visible:
                table.delete(key)
        ordered = sorted(
            rows.items(),
            key=lambda item: (item[1].get('protected', False), item[1].get('tran') != 'usb', item[1].get('type') != 'disk', item[0]),
        )
        for idx, (key, n) in enumerate(ordered):
            if n['type'] not in ('disk', 'part'):
                continue
            mounts_str = ', '.join(m for m in n.get('mountpoints', []) if m)
            state_str = '系统盘保护' if n['protected'] else ('只读' if n['ro'] else ('可测试' if mounts_str else '未挂载'))
            values = (
                key,
                f"{n['size'] / 2**30:.2f}",
                n.get('fstype') or '—',
                mounts_str or '—',
                n.get('interface_label') or '—',
                state_str,
            )
            if n['protected']:
                tags = ('protected',)
            elif not mounts_str:
                tags = ('unmounted',)
            else:
                tags = ('data_alt',) if idx % 2 else ('data',)
            if table.exists(key):
                if old_rows.get(key) != n:
                    table.item(key, values=values, tags=tags)
            else:
                table.insert('', 'end', iid=key, values=values, tags=tags)
        for key in previous:
            if key not in rows or any(old_rows.get(key, {}).get(k) != rows[key].get(k) for k in ('maj:min', 'size', 'serial')):
                if table.exists(key):
                    table.selection_remove(key)
                reset_device_summary('所选设备已移除或发生变化，请重新选择。')
        if not previous and not visible:
            reset_device_summary('未发现磁盘，正在自动检测…')

    def refresh():
        apply_inventory(inventory())

    scan_state = {'running': False, 'error': None}

    def scan_devices():
        if not scan_state['running']:
            scan_state['running'] = True

            def scan():
                try:
                    events.put(('inventory', inventory()))
                except Exception as e:
                    events.put(('inventory_error', str(e)))

            threading.Thread(target=scan, daemon=True).start()
        root.after(1000, scan_devices)

    def guard(fn):
        def wrapped():
            try:
                if state['busy']:
                    raise RuntimeError('操作进行中，请等待完成或停止测试')
                fn()
            except Exception as e:
                show_error(e)
        return wrapped

    def task(fn, testing=False):
        state.update(busy=True, testing=testing, outcome='操作完成', started=time.monotonic())
        cancel.clear()
        progress.set(0)
        draw_progress()
        status.set('执行中')
        bar.itemconfigure(fill, fill=PALETTE['accent'])
        toggle_controls(True)

        def run():
            try:
                fn()
            except Exception as e:
                events.put(('error', str(e)))
            finally:
                events.put(('done', None))

        threading.Thread(target=run, daemon=True).start()

    def run_fio(args, on_progress, direction, on_sample=None, time_based_seconds=None):
        if cancel.is_set():
            raise RuntimeError('用户停止')
        with tempfile.TemporaryDirectory(prefix='thor-fio-status-') as temp:
            output = Path(temp) / 'status.json'
            with output.open('w', encoding='utf-8', errors='replace') as out, output.open('r', encoding='utf-8', errors='replace') as reader, tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as err:
                p = subprocess.Popen(args + ['--status-interval=1'], stdout=out, stderr=err, start_new_session=True)
                state['proc'] = p
                buffer = ''
                latest = None
                previous_bytes = 0
                previous_ms = 0
                stop_attempted = False
                last_io = time.monotonic()

                def consume():
                    nonlocal buffer, latest, previous_bytes, previous_ms, last_io
                    buffer += reader.read()
                    snapshots, buffer = decode_fio_updates(buffer)
                    for snapshot in snapshots:
                        if snapshot.get('jobs'):
                            latest = snapshot
                            if direction == 'mixed':
                                byte_count = sum(
                                    j.get('read', {}).get('io_bytes', 0) + j.get('write', {}).get('io_bytes', 0)
                                    for j in snapshot['jobs']
                                )
                                runtime = max(
                                    max(j.get('read', {}).get('runtime', 0), j.get('write', {}).get('runtime', 0))
                                    for j in snapshot['jobs']
                                )
                            else:
                                byte_count = sum(j.get(direction, {}).get('io_bytes', 0) for j in snapshot['jobs'])
                                runtime = max(j.get(direction, {}).get('runtime', 0) for j in snapshot['jobs'])
                            if byte_count > previous_bytes:
                                last_io = time.monotonic()
                            if runtime > previous_ms and byte_count >= previous_bytes:
                                sample = {
                                    'seconds': runtime / 1000,
                                    'interval_seconds': (runtime - previous_ms) / 1000,
                                    'bytes': byte_count,
                                    'MiB/s': (byte_count - previous_bytes) / (runtime - previous_ms) * 1000 / 2**20,
                                }
                                if on_sample:
                                    on_sample(sample)
                                previous_bytes = byte_count
                                previous_ms = runtime
                            if time_based_seconds:
                                on_progress(runtime)
                            else:
                                on_progress(byte_count)

                try:
                    while p.poll() is None:
                        consume()
                        if time.monotonic() - last_io > 60:
                            raise RuntimeError('磁盘 I/O 超过 60 秒无进展，请检查设备连接')
                        if cancel.wait(0.2):
                            stop_process(p)
                            stop_attempted = True
                            break
                    consume()
                    err.seek(0)
                    errors = err.read()
                    if cancel.is_set():
                        raise RuntimeError('用户停止，当前轮结果不计入通过')
                    if p.returncode:
                        raise RuntimeError(errors or buffer or 'fio 执行失败')
                    if latest is None or buffer.strip():
                        raise RuntimeError('fio 输出不完整')
                    return latest
                finally:
                    if p.poll() is None and not stop_attempted:
                        stop_process(p)
                    if p.poll() is None:
                        filename = next((x.split('=', 1)[1] for x in args if x.startswith('--filename=')), '')
                        pending_file.write_text(json.dumps({'pid': p.pid, 'path': filename}), encoding='utf-8')
                        state['pending_process'] = p
                        events.put(('error', f'磁盘 I/O 仍未退出（PID {p.pid}），已停止等待；请恢复设备连接或重启。测试文件保留：{filename}'))
                    state['proc'] = None

    def start():
        check_pending()
        n = selected()
        if n['ro']:
            raise RuntimeError('不能在系统盘或只读盘运行测试')
        if n['protected'] and not allow_sys_var.get():
            raise RuntimeError('不能在系统盘或只读盘运行测试（仅板载 eMMC 测试请勾选面板 02“允许 eMMC/系统盘安全文件测速”）')
        chosen_mp = n.get('writable_mount') or next((m for m in n.get('mountpoints', []) if m and m.startswith('/')), None)
        if not chosen_mp:
            raise RuntimeError('请先挂载分区')
        mount = Path(chosen_mp)
        try:
            size = int(float(sizevar.get()) * (2**30 if unit.get() == 'GiB' else 2**20))
            count = int(rounds.get())
        except (ValueError, OverflowError):
            raise RuntimeError('大小或轮数格式无效')
        has_fio = bool(shutil.which('fio'))
        if not shutil.which('lsblk'):
            raise RuntimeError('not found: lsblk')
        if not has_fio and os.name != 'posix':
            raise RuntimeError('not found: fio')
        validate_file_size(n.get('fstype'), size)
        if size < 2**20 or size % 2**20 or not 1 <= count <= 10000:
            raise RuntimeError('大小必须是整 MiB，至少 1 MiB；轮数 1–10000')

        resulttable.delete(*resulttable.get_children())
        stream.delete(*stream.get_children())
        chart.clear()
        telemetry.reset(requested_rounds=count)
        state['report'] = None
        state['current_round'] = 0
        state['total_rounds'] = count
        state['link_ref'] = n.get('interface_label') or '—'
        round_badge_var.set(f'轮次 0 / {count}')
        reportvar.set('测试进行中，报告尚未生成')
        for value in metrics.values():
            value.set('—')
        for value in metric_notes.values():
            value.set('等待测试')
        refresh_telemetry_ui()
        errorview.configure(state='normal')
        errorview.delete('1.0', 'end')
        errorview.configure(state='disabled')

        is_sys_bench = bool(n.get('protected') and allow_sys_var.get())
        bench_parent = resolve_safe_bench_parent(str(mount), is_system_disk=is_sys_bench)
        if not is_sys_bench and not _is_root() and not os.access(mount, os.W_OK) and n.get('fstype') == 'ext4':
            ensure_admin()
        active_profile_id = profile_id_var.get()
        chosen_tier = media_tier_var.get()
        effective_tier = resolve_effective_tier(chosen_tier, n)
        profile_meta = BENCH_PROFILES.get(active_profile_id, BENCH_PROFILES['seq_verify'])
        eff_engines = available_engines if has_fio else {'native-odirect'}
        stage_plan = build_stage_plan(
            active_profile_id,
            custom_opts=custom_opts,
            available_engines=eff_engines,
            media_tier=chosen_tier,
            device_info=n,
        )
        if not has_fio:
            for s in stage_plan:
                s['ioengine'] = 'native-odirect'
                s['iodepth'] = 1
        stages_per_round = len(stage_plan)
        fio_ver_str = command(['fio', '--version']).strip() if has_fio else 'native-odirect-1.0 (Linux mmap + O_DIRECT)'
        report = {
            'started': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            'app_version': APP_VERSION,
            'device': n,
            'media_tier': effective_tier,
            'media_tier_requested': chosen_tier,
            'file_bytes': size,
            'fio_version': fio_ver_str,
            'system': platform.platform(),
            'requested_rounds': count,
            'profile_id': active_profile_id,
            'profile_name': profile_meta['name'],
            'profile_authority': profile_meta['authority'],
            'custom_options': dict(custom_opts) if active_profile_id == 'custom' else None,
            'parameters': profile_parameters_text(
                active_profile_id,
                custom_opts=custom_opts,
                available_engines=eff_engines,
                media_tier=chosen_tier,
                device_info=n,
            ),
            'rounds': [],
            'status': 'RUNNING',
        }

        def work():
            directory = None
            privileged_directory = False
            try:
                current = inventory().get(n['name'])
                if not current or any(current.get(k) != n.get(k) for k in ('maj:min', 'size', 'serial')):
                    raise RuntimeError('设备已变化，请刷新')
                free_now = shutil.disk_usage(bench_parent).free
                ok_sp, _req_sp, sp_msg = check_system_disk_space_guard(free_now, size, is_system_disk=is_sys_bench)
                if not ok_sp:
                    raise RuntimeError('可用空间不足：' + sp_msg)
                if cancel.is_set():
                    raise RuntimeError('用户停止')
                if os.access(bench_parent, os.W_OK):
                    directory = Path(tempfile.mkdtemp(prefix='.thor-bench-', dir=bench_parent))
                elif not is_sys_bench and n.get('fstype') == 'ext4':
                    events.put(('log', '挂载目录不可写，正在请求管理员授权创建专用测试目录'))
                    output = authorized_command(
                        _helper_cmd('--prepare-test', n['name'], n['maj:min'], str(mount))
                    )
                    line = next((x for x in output.splitlines() if x.startswith('TEST_DIRECTORY=')), None)
                    if not line:
                        raise RuntimeError('管理员目录创建成功状态无法确认')
                    directory = Path(line.split('=', 1)[1])
                    privileged_directory = True
                    if directory.parent != mount or not directory.name.startswith('.thor-bench-') or not os.access(directory, os.W_OK):
                        raise RuntimeError('授权目录校验失败')
                else:
                    raise RuntimeError('permission denied: ' + str(mount))
                path = directory / 'test.bin'
                events.put(('log', f"执行方案：{profile_meta['name']}（{profile_meta['authority']}）"))
                for i in range(count):
                    if cancel.is_set():
                        raise RuntimeError('用户停止')
                    current = inventory().get(n['name'])
                    if not current or current['maj:min'] != n['maj:min'] or str(mount) not in (current.get('mountpoints') or []):
                        raise RuntimeError('设备断开或挂载发生变化')
                    entry = {'round': i + 1, 'stage_order': []}
                    report['rounds'].append(entry)
                    events.put(('round', (i + 1, count)))
                    has_verify_stage = False
                    for phase, st in enumerate(stage_plan):
                        skey = st['key']
                        bucket = st['kpi_bucket']
                        label = st['label']
                        entry['stage_order'].append({
                            'key': skey, 'label': label, 'kpi_bucket': bucket,
                            'bs': st['bs'], 'iodepth': st['iodepth'], 'numjobs': st['numjobs'],
                            'ioengine': st['ioengine'], 'time_based': st['time_based'], 'is_random': st['is_random'],
                        })
                        if st['mode'] == 'verify':
                            has_verify_stage = True
                        events.put(('phase', (bucket, f"第 {i + 1}/{count} 轮 · [{phase + 1}/{stages_per_round}] {label}")))
                        spec_hint = f"{st['bs']} QD{st['iodepth']} T{st['numjobs']} {st['ioengine']}"
                        if st['time_based']:
                            events.put(('log', f"第 {i + 1}/{count} 轮：{label}（{spec_hint}，限时 {st['runtime']}s）"))
                        else:
                            events.put(('log', f"第 {i + 1}/{count} 轮：{label}（{spec_hint}，{size / 2**30:.3f} GiB）"))

                        target_denom = int(st['runtime'] * 1000) if (st['time_based'] and st['runtime']) else size

                        def update(prog_val, _phase=phase, _denom=target_denom):
                            events.put(('progress', test_progress(i * stages_per_round + _phase, prog_val, _denom, count, stages_per_round=stages_per_round)))

                        direction = st['direction']
                        entry[skey + '_samples'] = []

                        def sample_received(sample, _skey=skey, _bucket=bucket, _label=label):
                            entry[_skey + '_samples'].append(sample)
                            events.put(('sample', (i + 1, _bucket, _label, sample)))

                        tracker = DiskStatsTracker(n['name'], n.get('ancestors'))
                        tracker.start()
                        if has_fio:
                            fargs = fio_args(
                                path,
                                size,
                                st['mode'],
                                bs=st['bs'],
                                iodepth=st['iodepth'],
                                numjobs=st['numjobs'],
                                ioengine=st['ioengine'],
                                verify_write=st['verify_write'],
                                time_based=st['time_based'],
                                runtime=st['runtime'],
                                rwmixread=st['rwmixread'],
                            )
                            result = run_fio(
                                fargs,
                                update,
                                direction,
                                sample_received,
                                time_based_seconds=(st['runtime'] if st['time_based'] else None),
                            )
                        else:
                            result = run_native_odirect_stage(
                                path,
                                size,
                                st['mode'],
                                bs=st['bs'],
                                verify_write=bool(st['verify_write']),
                                time_based=bool(st['time_based']),
                                runtime=st['runtime'],
                                rwmixread=st['rwmixread'],
                                on_progress=update,
                                on_sample=sample_received,
                                cancel_event=cancel,
                            )
                        dstats = tracker.stop()
                        summary_data = summarize(result, direction)
                        summary_data.update(dstats)
                        summary_data['is_random'] = st['is_random']
                        summary_data['bs'] = st['bs']
                        summary_data['iodepth'] = st['iodepth']
                        summary_data['ioengine'] = st['ioengine']
                        summary_data['direction'] = direction
                        entry[skey] = summary_data
                        entry[skey + '_raw'] = result
                        entry[skey + '_stability'] = analyze_samples(entry[skey + '_samples'])
                        if not st['time_based'] and summary_data['bytes'] != size:
                            raise RuntimeError('完成字节数与请求大小不符')
                        if st['time_based'] and summary_data['bytes'] <= 0:
                            raise RuntimeError('随机测试阶段未产生有效 I/O 数据')
                        events.put(('metric', (i + 1, bucket, label, summary_data)))
                        stab = entry[skey + '_stability']
                        stab_note = f"，稳态 CV {stab['cv_pct']:.1f}% ({stab['verdict']})" if stab.get('cv_pct') is not None and stab['count'] >= 4 else ''
                        util_note = f"，util {summary_data['disk_util_pct']:.1f}%" if summary_data.get('disk_util_pct') is not None else ''
                        if direction == 'mixed':
                            events.put(('log', f"{label}：读 {summary_data['read_IOPS']:.0f} IOPS + 写 {summary_data['write_IOPS']:.0f} IOPS（合计 {summary_data['MiB/s']:.2f} MiB/s）{util_note}"))
                        else:
                            events.put(('log', f"{label}：{summary_data['MiB/s']:.2f} MiB/s ({summary_data['MB/s']:.1f} MB/s)，IOPS {summary_data['IOPS']:.1f}，耗时 {summary_data['seconds']:.2f} s{util_note}{stab_note}"))
                    entry['integrity'] = 'PASS' if has_verify_stage else 'N/A (无校验)'
                    entry['diagnostics'] = evaluate_five_stage_diagnostics(entry, media_tier=chosen_tier, device_info=n)
                report['status'] = 'PASS'
            except Exception as e:
                report['status'] = 'CANCELLED' if cancel.is_set() else 'FAIL'
                report['error'] = str(e)
                report['feedback'] = error_feedback(e)
                events.put(('log', '未通过：' + str(e)))
                if report['status'] == 'FAIL':
                    events.put(('error', str(e)))
            finally:
                if directory and pending_io():
                    report['cleanup'] = 'PENDING_IO'
                    report['residual_path'] = str(directory)
                    report['pending_io'] = pending_io()
                    if report['status'] == 'PASS':
                        report['status'] = 'WARNING'
                    events.put(('error', '磁盘 I/O 未退出，无法安全清理测试文件：' + str(directory)))
                elif directory:
                    try:
                        cleanup_result = queue.Queue()

                        def cleanup():
                            try:
                                if privileged_directory:
                                    authorized_command(
                                        _helper_cmd('--cleanup-test', n['name'], n['maj:min'], directory.name)
                                    )
                                else:
                                    cleanup_test_file(directory)
                                cleanup_result.put(None)
                            except OSError as exc:
                                cleanup_result.put(exc)

                        threading.Thread(target=cleanup, daemon=True).start()
                        try:
                            cleanup_error = cleanup_result.get(timeout=3)
                        except queue.Empty:
                            raise OSError('清理超时，后台仍在等待文件系统；请检查磁盘状态')
                        if cleanup_error:
                            raise cleanup_error
                        report['cleanup'] = 'OK'
                    except OSError as e:
                        report['cleanup'] = str(e)
                        report['residual_path'] = str(directory)
                        if report['status'] == 'PASS':
                            report['status'] = 'WARNING'
                        events.put(('error', '测试文件清理失败：' + str(directory) + '\n' + str(e)))
                report['finished'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
                dest = reports / (time.strftime('%Y%m%d-%H%M%S') + '-' + str(time.time_ns()) + '.json')
                dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                _chown_to_origin(dest)
                if report['status'] == 'PASS' and report.get('cleanup') == 'OK':
                    events.put(('progress', 100))
                events.put(('outcome', report['status']))
                events.put(('report', str(dest)))
                events.put(('log', '最终结果：' + report['status'] + '；报告：' + str(dest)))

        task(work, testing=True)

    def mount_action(unmount=False):
        check_pending()
        n = selected()
        if n['protected'] or (n['type'] != 'part' and not (n['type'] == 'disk' and (n.get('fstype') or n.get('mountpoints')))):
            raise RuntimeError('仅允许操作非系统盘分区或整盘文件系统')

        def work():
            events.put(('log', _mount_or_unmount_device(n['name'], unmount=unmount)))

        task(work)

    def format_action():
        check_pending()
        n = selected()
        if n['protected'] or n['ro'] or n['type'] not in ('disk', 'part'):
            raise RuntimeError('请选择非系统盘的可写磁盘或分区')
        whole = n['type'] == 'disk'
        if whole:
            related = [x for x in state['rows'].values() if x['name'] == n['name'] or n['name'] in x['ancestors']]
            if any(x['protected'] or any(x.get('mountpoints') or []) for x in related):
                raise RuntimeError('整盘格式化前请卸载此磁盘全部分区；系统盘禁止格式化')
        elif any(n.get('mountpoints') or []):
            raise RuntimeError('请先卸载此分区')
        fs = simpledialog.askstring('格式化类型', '输入 ext4（Linux）或 exfat（跨平台）', initialvalue='ext4')
        if fs is None:
            return
        fs = fs.strip().lower()
        if fs not in ('ext4', 'exfat'):
            raise RuntimeError('仅支持 ext4 / exfat')
        token = 'ERASE ' + n['name']
        scope = '整块磁盘：将重建分区表和单个数据分区' if whole else '所选分区：分区内全部文件将删除'
        answer = simpledialog.askstring(
            '永久清除数据',
            f"{scope}\n设备：{n['name']}\n容量：{n['size'] / 2**30:.2f} GiB\n新格式：{fs}\n全部原有数据不可恢复！请输入：{token}",
        )
        if answer != token:
            return
        ensure_admin()

        def work():
            current = inventory().get(n['name'])
            if not current or any(current.get(k) != n.get(k) for k in ('maj:min', 'size', 'serial')):
                raise RuntimeError('设备已变化，格式化已取消')
            argv = _helper_cmd('--format', n['name'], fs, n['maj:min'])
            if whole:
                argv.append('--whole-disk')
            output = authorized_command(argv)
            target = next((line.split('=', 1)[1] for line in output.splitlines() if line.startswith('FORMATTED_DEVICE=')), n['name'])
            events.put(('log', '格式化完成：' + target + '；正在挂载'))
            events.put(('log', _mount_or_unmount_device(target, unmount=False)))
            events.put(('log', '已挂载，可刷新后开始测试。'))
            events.put(('refresh', target))

        task(work)

    def export():
        if not state['report']:
            raise RuntimeError('暂无本次报告；历史报告位于 ' + str(reports))
        dest = filedialog.asksaveasfilename(defaultextension='.json', initialfile=Path(state['report']).name)
        if dest and Path(dest).resolve() != Path(state['report']).resolve():
            shutil.copyfile(state['report'], dest)

    # ------------------------------------------------------------------
    # Buttons wiring
    # ------------------------------------------------------------------
    buttons = []
    for label, fn in [('刷新磁盘', refresh), ('挂载', lambda: mount_action()), ('卸载', lambda: mount_action(True)), ('格式化…', format_action)]:
        button = ttk.Button(disktools, text=label, style='Compact.TButton', command=guard(fn))
        button.pack(side='left', padx=(0, 4))
        buttons.append(button)

    def apply_size_preset(val, u, r=None):
        sizevar.set(val)
        unit.set(u)
        if r is not None:
            rounds.set(r)

    def preset():
        apply_size_preset('64', 'MiB', '1')

    for text_lbl, fn in [
        ('64M', preset),
        ('1G', lambda: apply_size_preset('1', 'GiB')),
        ('10G', lambda: apply_size_preset('10', 'GiB')),
        ('50G', lambda: apply_size_preset('50', 'GiB')),
    ]:
        pb = ttk.Button(presetrow, text=text_lbl, style='Preset.TButton', width=0, command=guard(fn))
        pb.pack(side='left', padx=(0, 3))
        buttons.append(pb)

    tk.Label(presetrow, text='|', font=fm.fonts['small'], bg=PALETTE['surface'], fg=PALETTE['border_strong']).pack(side='left', padx=3)
    for r_cnt in ('1', '3', '10'):
        rb = ttk.Button(presetrow, text=f'{r_cnt}轮', style='Preset.TButton', width=0, command=guard(lambda rc=r_cnt: rounds.set(rc)))
        rb.pack(side='left', padx=(0, 3))
        buttons.append(rb)

    startbutton = ttk.Button(actionrow, text='▶ 开始测试', style='Primary.TButton', command=guard(start))
    startbutton.pack(side='left', fill='x', expand=True, padx=(0, 6))
    buttons.append(startbutton)

    def stop():
        if state['testing'] and state['busy']:
            cancel.set()
            status.set('正在停止，等待 I/O 结束和文件清理')
            stopbutton.configure(state='disabled')

    stopbutton = ttk.Button(actionrow, text='■ 停止测试', style='Danger.TButton', command=stop, state='disabled')
    stopbutton.pack(side='right')

    def toggle_controls(busy):
        for button in buttons:
            button.configure(state='disabled' if busy else 'normal')
        custom_btn.configure(state='disabled' if busy else 'normal')
        tier_combo.configure(state='disabled' if busy else 'readonly')
        profile_combo.configure(state='disabled' if busy else 'readonly')
        for widget in (sizeentry, roundentry):
            widget.configure(state='disabled' if busy else 'normal')
        sys_bench_chk.configure(state='disabled' if busy else 'normal')
        unitentry.configure(state='disabled' if busy else 'readonly')
        stopbutton.configure(state='normal' if busy and state['testing'] else 'disabled')

    def save_log():
        dest = filedialog.asksaveasfilename(defaultextension='.txt', initialfile='thor-disk-log.txt')
        if dest:
            Path(dest).write_text(log.get('1.0', 'end'), encoding='utf-8')
            status.set('日志已导出')

    def presentation():
        if not state['report']:
            raise RuntimeError('请先完成测试或打开历史报告')
        source = Path(state['report'])
        report = json.loads(source.read_text(encoding='utf-8'))
        target = reports / (source.stem + '-展示.html')
        target.write_text(build_html(report), encoding='utf-8')
        _chown_to_origin(target)
        opened = False
        orig_uid, _, orig_user, _ = _resolve_origin_identity()
        if _is_root() and orig_uid > 0 and orig_user != 'root' and shutil.which('xdg-open') and shutil.which('sudo'):
            try:
                env_args = [
                    f"{k}={os.environ[k]}"
                    for k in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')
                    if os.environ.get(k)
                ]
                subprocess.Popen(
                    ['sudo', '-u', orig_user, 'env', *env_args, 'xdg-open', str(target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                opened = True
            except OSError:
                opened = False
        if not opened:
            opened = webbrowser.open(target.as_uri())
        if not opened and shutil.which('xdg-open'):
            try:
                subprocess.Popen(['xdg-open', str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                opened = True
            except OSError:
                opened = False
        if not opened:
            raise RuntimeError('报告已生成，但浏览器未打开：' + str(target))
        status.set('报告展示已打开，可截图或打印 PDF')

    def render_metric(value, integrity_text='完成'):
        number, mode, label, data = value
        is_rand = bool(data.get('is_random', False))
        telemetry.record_result(number, mode, data, is_random=is_rand)
        if mode == 'verify':
            metrics[mode].set('通过')
            metric_notes[mode].set(f'第 {number} 轮 · 校验完成')
        elif is_rand:
            iops_val = float(data.get('IOPS', 0))
            metrics[mode].set(f"{data['MiB/s']:.2f} MiB/s")
            metric_notes[mode].set(f'第 {number} 轮 · {label} ({iops_val:.0f} IOPS)')
        else:
            metrics[mode].set(f"{data['MiB/s']:.2f} MiB/s")
            metric_notes[mode].set(f'第 {number} 轮 · {label} 最终平均' if label not in ('顺序写入', '顺序读取') else f'第 {number} 轮 · 最终平均')
        mb_val = data.get('MB/s', mib_to_mb(float(data.get('MiB/s', 0))))
        p99_s = f"{data['p99_latency_ms']:.2f}" if data.get('p99_latency_ms') is not None else '—'
        max_s = f"{data['max_latency_ms']:.2f}" if data.get('max_latency_ms') is not None else '—'
        row_status = 'PASS' if mode == 'verify' else integrity_text
        resulttable.insert(
            '',
            'end',
            values=(
                number,
                label,
                f"{data['MiB/s']:.2f}",
                f"{mb_val:.1f}",
                f"{data['IOPS']:.1f}",
                f"{data['seconds']:.2f}",
                f"{data.get('mean_latency_ms', 0):.2f}",
                p99_s,
                max_s,
                row_status,
            ),
            tags=(mode,),
        )
        resulttable.yview_moveto(1)
        refresh_telemetry_ui()
        notebook.select(detailtab)

    def history():
        path = filedialog.askopenfilename(initialdir=reports, filetypes=[('测试报告', '*.json')])
        if not path:
            return
        report = json.loads(Path(path).read_text(encoding='utf-8'))
        if not isinstance(report.get('rounds'), list) or 'status' not in report:
            raise RuntimeError('无效的测试报告')
        stream.delete(*stream.get_children())
        resulttable.delete(*resulttable.get_children())
        chart.clear()
        req_rounds = report.get('requested_rounds') or len(report['rounds']) or 1
        telemetry.reset(requested_rounds=req_rounds)
        dev = report.get('device') or {}
        state['link_ref'] = dev.get('interface_label') or (dev.get('tran') or '—').upper()
        for value in metrics.values():
            value.set('—')
        for value in metric_notes.values():
            value.set('未记录')
        has_verify_any = False
        for row in report['rounds']:
            integrity = row.get('integrity', '未完成')
            stage_list = row.get('stage_order')
            if isinstance(stage_list, list) and stage_list:
                iter_stages = [(s['key'], s.get('kpi_bucket', 'read'), s.get('label', s['key']), bool(s.get('is_random', False))) for s in stage_list]
            else:
                iter_stages = [('write', 'write', '顺序写入', False), ('read', 'read', '顺序读取', False), ('verify', 'verify', '完整性校验', False)]
            for skey, bucket, label, is_rand in iter_stages:
                if bucket == 'verify':
                    has_verify_any = True
                for sample in row.get(skey + '_samples', []):
                    telemetry.record_sample(row['round'], bucket, sample)
                    chart.add_sample(row['round'], bucket, sample)
                    stream.insert(
                        '',
                        'end',
                        values=(
                            row['round'],
                            label,
                            f"{sample['seconds']:.3f}",
                            f"{sample['interval_seconds']:.3f}",
                            f"{sample['MiB/s']:.2f}",
                            f"{sample['bytes'] / 2**20:.2f}",
                        ),
                    )
                    if len(stream.get_children()) > 1000:
                        stream.delete(stream.get_children()[0])
                if skey in row:
                    enriched = _enrich_legacy_metrics(row, skey)
                    if is_rand:
                        enriched['is_random'] = True
                    render_metric((row['round'], bucket, label, enriched), integrity_text=integrity)
        state['report'] = path
        reportvar.set(path)
        status.set('历史报告 · ' + report['status'])
        round_badge_var.set(f"轮次 {len(report['rounds'])} / {req_rounds}")
        size_gib = report.get('file_bytes', 0) / 2**30
        pname = report.get('profile_name') or '标准顺序校验'
        phasevar.set(f"历史报告 · {pname} · {dev.get('name', '—')} · {size_gib:.2f} GiB × {req_rounds} 轮")
        progress.set(100 if report['status'] == 'PASS' else 0)
        draw_progress()
        bar.itemconfigure(fill, fill='#16a34a' if report['status'] == 'PASS' else '#d97706')
        if report['status'] != 'PASS':
            metrics['verify'].set('未全部通过')
        elif not has_verify_any:
            metrics['verify'].set('已完成')
            metric_notes['verify'].set('本方案无校验阶段')
        refresh_telemetry_ui()
        notebook.select(detailtab)
        if report.get('error'):
            show_error(report['error'])

    for label, fn in [('报告展示', presentation), ('导出 JSON', export), ('历史报告', history), ('导出日志', save_log)]:
        style_name = 'Primary.TButton' if label == '报告展示' else 'Compact.TButton'
        button = ttk.Button(footer_btns, text=label, style=style_name, command=guard(fn))
        button.pack(side='right', padx=(4, 0))
        buttons.append(button)

    def probe_free_space_async(dev_name, dev_identity, mount_path):
        def probe():
            try:
                usage = shutil.disk_usage(mount_path)
                events.put(('free_space', (dev_name, dev_identity, usage.free, usage.total)))
            except OSError:
                events.put(('free_space', (dev_name, dev_identity, None, None)))

        threading.Thread(target=probe, daemon=True).start()

    def selection(event):
        try:
            n = selected()
            mounts = [m for m in n.get('mountpoints', []) if m and m.startswith('/')]
            free_note = '已挂载，开始前检查可用空间' if mounts else '未挂载'
            detail_lines = (
                f"{n['name']} | {free_note} | 型号：{n.get('model') or '—'} | 序列号：{n.get('serial') or '—'}\n"
                f"挂载：{', '.join(mounts) or '未挂载'} | 接口：{n.get('interface_label', '未知')}（当前协商速率）"
            )
            if n.get('interface_detail'):
                detail_lines += '\n' + n['interface_detail']
            hw_parts = []
            if n.get('media_type'):
                hw_parts.append(n['media_type'])
            if n.get('io_scheduler'):
                hw_parts.append('调度:' + n['io_scheduler'])
            if n.get('block_size_label'):
                hw_parts.append('块:' + n['block_size_label'])
            if n.get('temperature_c') is not None:
                hw_parts.append(f"{n['temperature_c']:.0f}°C")
            if hw_parts:
                detail_lines += '\n硬件与队列：' + ' | '.join(hw_parts)
            info.set(detail_lines)

            state['selected_dev'] = (n['name'], n.get('maj:min'))
            state['selected_free'] = None
            state['link_ref'] = n.get('interface_label') or '—'
            dev_vars['device'].set(n['name'])
            if n['protected']:
                if allow_sys_var.get() and mounts and not n.get('ro'):
                    dev_vars['state'].set('系统盘 · 安全测速')
                    dev_state_lbl.configure(bg=PALETTE['warn_bg'], fg=PALETTE['warn_fg'])
                else:
                    dev_vars['state'].set('系统盘保护')
                    dev_state_lbl.configure(bg='#e2e8f0', fg='#475569')
            elif n.get('ro'):
                dev_vars['state'].set('只读禁止')
                dev_state_lbl.configure(bg=PALETTE['fail_bg'], fg=PALETTE['fail_fg'])
            elif mounts:
                dev_vars['state'].set('已挂载 · 可测试')
                dev_state_lbl.configure(bg=PALETTE['pass_bg'], fg=PALETTE['pass_fg'])
            else:
                dev_vars['state'].set('未挂载')
                dev_state_lbl.configure(bg=PALETTE['warn_bg'], fg=PALETTE['warn_fg'])

            dev_vars['model'].set(n.get('model') or '—')
            dev_vars['serial'].set(n.get('serial') or '—')
            iface_txt = n.get('interface_label') or '未知'
            if hw_parts:
                iface_txt += ' · ' + ' · '.join(hw_parts[:2])
            dev_vars['interface'].set(iface_txt)
            dev_vars['fs_cap'].set(f"{n.get('fstype') or '无格式'} · {n['size'] / 2**30:.2f} GiB")
            dev_vars['mount'].set(', '.join(mounts) if mounts else '未挂载（点击上方“挂载”）')
            dev_vars['free'].set('检测中…' if mounts else '未挂载')
            refresh_profile_spec()
            refresh_telemetry_ui()
            probe_mp = n.get('writable_mount') or (mounts[0] if mounts else None)
            if probe_mp and (not n['protected'] or allow_sys_var.get()):
                probe_free_space_async(n['name'], n.get('maj:min'), probe_mp)
        except Exception as e:
            reset_device_summary(str(e))

    table.bind('<<TreeviewSelect>>', selection)

    def poll():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == 'log':
                    write(value)
                    status.set(value[:65])
                elif kind == 'error':
                    show_error(value)
                elif kind == 'auth':
                    sync_auth_badge()
                elif kind == 'free_space':
                    dev_name, dev_id, free_b, _total_b = value
                    if state.get('selected_dev') == (dev_name, dev_id):
                        state['selected_free'] = free_b
                        dev_vars['free'].set(format_bytes_iec(free_b) if free_b is not None else '待检')
                        update_plan()
                elif kind == 'refresh':
                    refresh()
                    if table.exists(value):
                        table.selection_set(value)
                        selection(None)
                elif kind == 'inventory':
                    scan_state['running'] = False
                    scan_state['error'] = None
                    apply_inventory(value)
                elif kind == 'inventory_error':
                    scan_state['running'] = False
                    if scan_state['error'] != value:
                        write('设备自动检测失败（保留列表并继续重试）：' + value)
                    scan_state['error'] = value
                elif kind == 'round':
                    cur_r, tot_r = value
                    state['current_round'] = cur_r
                    state['total_rounds'] = tot_r
                    round_badge_var.set(f'轮次 {cur_r} / {tot_r}')
                elif kind == 'phase':
                    mode, text = value
                    phasevar.set(text)
                    metrics[mode].set('采样中…')
                    metric_notes[mode].set('等待首个采样（约 1 秒）')
                    state['active_mode'] = mode
                    state['last_sample'] = time.monotonic()
                elif kind == 'sample':
                    number, mode, label, sample = value
                    telemetry.record_sample(number, mode, sample)
                    chart.add_sample(number, mode, sample)
                    metrics[mode].set(f"{sample['MiB/s']:.2f} MiB/s")
                    metric_notes[mode].set(f"第 {number} 轮 · 实时区间 {sample['interval_seconds']:.2f} s")
                    state['last_sample'] = time.monotonic()
                    stream.insert(
                        '',
                        'end',
                        values=(
                            number,
                            label,
                            f"{sample['seconds']:.3f}",
                            f"{sample['interval_seconds']:.3f}",
                            f"{sample['MiB/s']:.2f}",
                            f"{sample['bytes'] / 2**20:.2f}",
                        ),
                    )
                    if len(stream.get_children()) > 1000:
                        stream.delete(stream.get_children()[0])
                    stream.yview_moveto(1)
                    refresh_telemetry_ui()
                elif kind == 'metric':
                    render_metric(value)
                    state['active_mode'] = None
                elif kind == 'outcome':
                    state['outcome'] = {'PASS': '测试通过', 'FAIL': '测试失败', 'CANCELLED': '已停止', 'WARNING': '测试完成 · 清理失败'}.get(value, value)
                    bar.itemconfigure(fill, fill={'PASS': '#16a34a', 'FAIL': PALETTE['fail_fg']}.get(value, '#d97706'))
                    if value != 'PASS':
                        metrics['verify'].set('未全部通过')
                    elif metrics['verify'].get() == '—':
                        metrics['verify'].set('已完成')
                        metric_notes['verify'].set('本方案无校验阶段')
                elif kind == 'report':
                    state['report'] = value
                    reportvar.set(value)
                elif kind == 'progress':
                    set_progress(value)
                elif kind == 'done':
                    active = state.get('active_mode')
                    if active:
                        metric_notes[active].set('阶段未完成 · 最后采样值')
                        state['active_mode'] = None
                    state['busy'] = False
                    status.set(state['outcome'])
                    phasevar.set(state['outcome'])
                    toggle_controls(False)
                    if state['outcome'] == '已停止':
                        progress.set(0)
                        draw_progress()
                        phasevar.set('已停止 · 可重新选择设备和配置')
                        for mode in metrics:
                            metrics[mode].set('—')
                            metric_notes[mode].set('等待测试')
                        telemetry.reset(requested_rounds=state.get('total_rounds', 1))
                        refresh_telemetry_ui()
                    if pending_io():
                        status.set('界面已恢复 · 内核 I/O 未退出，禁止再次操作磁盘')
        except queue.Empty:
            pass
        if state['busy'] and state['started'] is not None:
            elapsed = int(time.monotonic() - state['started'])
            elapsedvar.set(f'已用时 {elapsed // 60:02d}:{elapsed % 60:02d}')
            active = state.get('active_mode')
            if active and time.monotonic() - state.get('last_sample', 0) > 3:
                metric_notes[active].set('等待新采样 · 当前值未更新')
        root.after(150, poll)

    def close():
        if state['busy']:
            messagebox.showinfo('操作尚未结束', '请先停止测试并等待清理完成；格式化请等待完成。')
            return
        root.destroy()

    root.protocol('WM_DELETE_WINDOW', close)
    try:
        refresh()
    except Exception as e:
        show_error('设备识别失败：' + str(e))
    write(
        f'Thor 磁盘读写测试上位机 v{APP_VERSION} 已启动。\n'
        '标准测试基本参数：顺序 IO，1 MiB 块，QD1，单任务，psync，O_DIRECT，end_fsync=1；'
        '顺序写入落盘 → 顺序读取测速 → CRC32C 独立完整性校验。\n'
        '快捷键：Ctrl++ / Ctrl+- / Ctrl+0 调节界面字号；历史报告目录：' + str(reports)
    )
    root.after(1000, scan_devices)
    root.after(60000, refresh_admin)
    poll()
    root.mainloop()


if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == '--cleanup-test':
        try:
            privileged_cleanup(*sys.argv[2:5])
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
    elif len(sys.argv) == 5 and sys.argv[1] == '--prepare-test':
        try:
            prepare_test_directory(*sys.argv[2:5])
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
    elif len(sys.argv) in (5, 6) and sys.argv[1] == '--format':
        try:
            format_partition(*sys.argv[2:5], whole_disk=len(sys.argv) == 6 and sys.argv[5] == '--whole-disk')
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
    elif len(sys.argv) > 1 and sys.argv[1] in ('--cli', '--list', '--explain', '--media-tier', '-h', '--help', '--device', '-d', '--profile', '-p'):
        from emmc_nvme_5stage_bench import build_arg_parser, run_cli_benchmark
        sys.exit(run_cli_benchmark(build_arg_parser().parse_args()))
    else:
        has_display = bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')) or sys.platform.startswith('win')
        has_tk = True
        try:
            import tkinter as _tk_probe  # noqa: F401
        except ImportError:
            has_tk = False
        if not has_display or not has_tk:
            print(
                '[提示] 当前环境无图形桌面或未安装 python3-tk，已自动切换至无头 CLI 五项测试模式。\n'
                '       可使用 `thor-disk-bench --help` 查看完整参数（例如 `--list`、`--size-mib 512`、`--profile five_stage`）。\n',
                flush=True,
            )
            from emmc_nvme_5stage_bench import build_arg_parser, run_cli_benchmark
            sys.exit(run_cli_benchmark(build_arg_parser().parse_args([])))
        main()
