"""Linux native O_DIRECT / fio dual-engine storage benchmark & /proc/diskstats util% sampler.

Designed for eMMC / NVMe / USB storage benchmarking on both desktop GUI boards
and headless/offline embedded boards (without requiring fio or python3-tk installed).

Supports the 5 standard storage acceptance metrics:
  1. Sequential Write (1 MiB, O_DIRECT, end_fsync, bandwidth CV% & disk util%)
  2. Sequential Read  (1 MiB, O_DIRECT, read/write ratio & optional CRC32 verification)
  3. Random 4K Write  (4 KiB, O_DIRECT, IOPS & P50/P95/P99/Max latency)
  4. Random 4K Read   (4 KiB, O_DIRECT, IOPS & microsecond-to-millisecond P50/P99 latency)
  5. Mixed 4K Read/Write 7:3 (70% Read / 30% Write, separate Read/Write IOPS & latency)
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import mmap
import os
import random
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable

from bench_guide import resolve_effective_tier


# eMMC JEDEC Manufacturer ID 对照表
EMMC_MANFID_NAMES: dict[str, str] = {
    '0x000002': 'SanDisk',
    '0x000011': 'Toshiba / Kioxia',
    '0x000013': 'Micron',
    '0x000015': 'Samsung',
    '0x000045': 'SanDisk / WD',
    '0x000070': 'Kingston',
    '0x000088': 'Foresee (江波龙)',
    '0x000090': 'SK Hynix (海力士)',
    '0x00009b': 'YMTC (长江存储)',
    '0x0000d6': 'Foresee (江波龙)',
    '0x0000fe': 'Micron',
}

EMMC_PRE_EOL_LABELS: dict[str, str] = {
    '0x01': '正常 (Normal)',
    '0x02': '预警 (Warning · 已消耗80%预留块)',
    '0x03': '紧急 (Urgent · 寿命临界)',
}


def parse_bs_bytes(bs: str | int) -> int:
    """将 '4K' / '1M' / 整数转换为字节数（512 对齐）。"""
    if isinstance(bs, int):
        return max(512, bs)
    s = str(bs).strip().upper()
    if s.endswith('K') or s.endswith('KB') or s.endswith('KIB'):
        num = int(s.rstrip('KIB'))
        return num * 1024
    if s.endswith('M') or s.endswith('MB') or s.endswith('MIB'):
        num = int(s.rstrip('MIB'))
        return num * 1024 * 1024
    return max(512, int(s))


def is_auxiliary_block_device(dev_path: str) -> bool:
    """识别不应暴露给用户测速的辅助/伪块设备（ram, zram, loop, mmcblk*boot*, mmcblk*rpmb, mtdblock）。"""
    base = Path(dev_path).name
    if base.startswith(('ram', 'zram', 'loop', 'mtdblock')):
        return True
    if base.startswith('mmcblk') and ('boot' in base or 'rpmb' in base):
        return True
    return False


def parse_proc_mounts() -> dict[str, list[dict[str, Any]]]:
    """解析 /proc/mounts，获取每个真实块设备对应的挂载点与 rw/ro 状态。"""
    mounts: dict[str, list[dict[str, Any]]] = {}
    proc_mounts = Path('/proc/mounts')
    if not proc_mounts.exists():
        return mounts
    try:
        lines = proc_mounts.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return mounts
    for line in lines:
        parts = line.split()
        if len(parts) < 4 or not parts[0].startswith('/dev/'):
            continue
        dev = os.path.realpath(parts[0])
        mp = parts[1].replace('\\040', ' ')
        fstype = parts[2]
        opts = parts[3].split(',')
        is_rw = 'rw' in opts and 'ro' not in opts
        mounts.setdefault(dev, []).append({
            'mountpoint': mp,
            'fstype': fstype,
            'rw': is_rw,
            'options': opts,
        })
    return mounts


def choose_writable_mountpoint(dev_path: str, lsblk_mounts: list[str] | None = None) -> str | None:
    """为块设备选择最佳可写挂载点（解决同一分区同时挂载 / (rw) 与 /var/log.hdd (ro) 的问题）。"""
    real_dev = os.path.realpath(dev_path)
    pm = parse_proc_mounts().get(real_dev, [])
    rw_mounts = [m['mountpoint'] for m in pm if m['rw'] and m['mountpoint'].startswith('/')]
    if rw_mounts:
        # 优先选择非绑定子目录或最短标准挂载路径（例如 '/' 优先于其他深层 bind mount，数据盘优先 '/media/...'）
        if '/' in rw_mounts:
            non_root = [m for m in rw_mounts if m != '/']
            return '/' if not non_root else sorted(rw_mounts, key=len)[0]
        return sorted(rw_mounts, key=len)[0]
    # 回退到 lsblk 列表
    candidates = [m for m in (lsblk_mounts or []) if m and m.startswith('/')]
    if '/' in candidates:
        return '/'
    return candidates[0] if candidates else None


def resolve_safe_bench_parent(mountpoint: str, is_system_disk: bool) -> Path:
    """确定安全的临时测试父目录。

    - 对于普通外置数据盘：直接在挂载点根目录下创建 `.thor-bench-*`（若无权限则走管理员授权）。
    - 对于系统盘（如只有 eMMC 且挂载在 `/`）：优先选择同文件系统的 `/var/tmp` 或用户 `~/.cache/thor-disk-bench`，
      无需 root 即可创建 `O_DIRECT` 测试文件，且完全隔离系统关键目录。
    """
    mp = Path(mountpoint).resolve()
    if not is_system_disk:
        return mp
    try:
        mp_dev = os.stat(mp).st_dev
    except OSError:
        return mp

    candidates: list[Path] = []
    origin_home_env = os.environ.get('THOR_ORIGIN_HOME')
    if origin_home_env:
        candidates.append(Path(origin_home_env) / '.cache' / 'thor-disk-bench')
    else:
        candidates.append(Path.home() / '.cache' / 'thor-disk-bench')
    candidates.append(Path('/var/tmp'))
    candidates.append(mp)

    for cand in candidates:
        try:
            probe = cand if cand.exists() else cand.parent
            if not probe.exists():
                continue
            if os.stat(probe).st_dev != mp_dev:
                # 避免落到 tmpfs 内存盘！必须与被测 eMMC 分区同属一个底层 st_dev
                continue
            if not cand.exists():
                cand.mkdir(parents=True, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except OSError:
            continue
    return mp


def check_system_disk_space_guard(free_bytes: int, test_bytes: int, is_system_disk: bool) -> tuple[bool, int, str]:
    """校验可用空间门槛；对系统盘启用更严格的双重空间安全阀（保留 >= 2 GiB 且单文件 <= 可用空间 50%）。"""
    if is_system_disk:
        min_reserve = max(2 * 2**30, free_bytes // 10)  # 至少保留 2 GiB 或 10%
        required = max(test_bytes + 2 * 2**30, test_bytes * 2)
        if free_bytes < required:
            max_allowed = max(0, min(free_bytes - 2 * 2**30, free_bytes // 2))
            return (
                False,
                required,
                f'系统盘安全保护：当前可用 {free_bytes / 2**30:.2f} GiB，测试大小不能超过 {max_allowed / 2**30:.2f} GiB（须预留 ≥ 2 GiB 且不超过可用空间 50%）',
            )
        return True, required, '系统盘安全余量充足'
    required = test_bytes + max(256 * 2**20, test_bytes // 20)
    if free_bytes < required:
        return False, required, f'可用空间不足：需 ≥ {required / 2**30:.2f} GiB，当前可用 {free_bytes / 2**30:.2f} GiB'
    return True, required, '空间充足'


def read_emmc_sysfs_info(device: str, ancestors: list[str] | None = None) -> dict[str, Any]:
    """读取 eMMC / SD (mmcblk*) 专属硬件属性：颗粒型号、厂商、寿命磨损、Pre-EOL 与总线速率模式。"""
    base_dev = ancestors[0] if ancestors else device
    dev_name = Path(base_dev).name
    if not dev_name.startswith('mmcblk'):
        return {}
    # 若是分区 mmcblk0p1 但 ancestors 为空，截取主设备名
    if 'p' in dev_name and not (Path('/sys/block') / dev_name / 'device').exists():
        m_base = dev_name.split('p')[0]
        if (Path('/sys/block') / m_base).exists():
            dev_name = m_base
    sys_block = Path('/sys/block') / dev_name
    dev_dir = sys_block / 'device'
    if not dev_dir.exists():
        return {}

    def _rd(p: Path) -> str | None:
        try:
            return p.read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            return None

    info: dict[str, Any] = {'is_emmc': True}
    mmc_type = _rd(dev_dir / 'type') or 'MMC'
    chip_name = _rd(dev_dir / 'name')
    manfid = (_rd(dev_dir / 'manfid') or '').lower()
    serial = _rd(dev_dir / 'serial')
    date_str = _rd(dev_dir / 'date')
    life_raw = _rd(dev_dir / 'life_time')
    eol_raw = (_rd(dev_dir / 'pre_eol_info') or '').lower()

    vendor = EMMC_MANFID_NAMES.get(manfid, '')
    if chip_name:
        info['emmc_model'] = f'{vendor} {chip_name}'.strip() if vendor else chip_name
    elif vendor:
        info['emmc_model'] = f'{vendor} eMMC'
    if serial:
        info['emmc_serial'] = serial
    if date_str:
        info['emmc_date'] = date_str

    if life_raw:
        parts = life_raw.split()
        labels = []
        for idx, hx in enumerate(parts[:2]):
            try:
                val = int(hx, 16)
                if 1 <= val <= 10:
                    pct = f'{(val - 1) * 10}%~{val * 10}%'
                elif val == 11:
                    pct = '>100% (已超设计寿命)'
                else:
                    pct = '未统计'
                labels.append(f"{'SLC' if idx == 0 else 'TLC/MLC'}:{pct}")
            except ValueError:
                pass
        if labels:
            info['emmc_life_label'] = ' / '.join(labels)
            info['emmc_life_raw'] = life_raw

    if eol_raw:
        info['emmc_pre_eol'] = EMMC_PRE_EOL_LABELS.get(eol_raw, eol_raw)

    # 尝试定位所属 mmc_host (如 mmc0) 并探测 debugfs ios 时序（若有权限）
    timing_label = None
    try:
        real_path = sys_block.resolve()
        host_name = next((p.name for p in real_path.parents if p.name.startswith('mmc') and p.parent.name == 'mmc_host'), None)
        if host_name:
            info['mmc_host'] = host_name
            ios_path = Path('/sys/kernel/debug') / host_name / 'ios'
            ios_txt = _rd(ios_path)
            if ios_txt:
                clk_hz = 0
                width_str = ''
                spec_str = ''
                for line in ios_txt.splitlines():
                    if line.startswith('actual clock:') or (line.startswith('clock:') and not clk_hz):
                        toks = line.split(':')[1].strip().split()
                        if toks and toks[0].isdigit():
                            clk_hz = int(toks[0])
                    elif line.startswith('bus width:'):
                        if '(8 bits)' in line:
                            width_str = '8-bit'
                        elif '(4 bits)' in line:
                            width_str = '4-bit'
                    elif line.startswith('timing spec:'):
                        if '(' in line and ')' in line:
                            spec_str = line.split('(', 1)[1].rsplit(')', 1)[0].replace('mmc ', '').upper()
                if spec_str or clk_hz:
                    mhz = f'{clk_hz // 1_000_000}MHz' if clk_hz >= 1_000_000 else ''
                    # 计算理论峰值带宽：HS400 为 DDR 8-bit @ 200MHz = 400 MB/s；HS200 为 SDR 8-bit @ 200MHz = 200 MB/s
                    peak_mb = ''
                    if 'HS400' in spec_str and clk_hz and '8-bit' in width_str:
                        peak_mb = f' (理论 {clk_hz * 2 // 1_000_000} MB/s)'
                    elif 'HS200' in spec_str and clk_hz and '8-bit' in width_str:
                        peak_mb = f' (理论 {clk_hz // 1_000_000} MB/s)'
                    bits = [x for x in (spec_str, mhz, width_str) if x]
                    timing_label = ' '.join(bits) + peak_mb
    except OSError:
        pass

    base_tag = 'eMMC' if mmc_type == 'MMC' else mmc_type
    info['interface_label'] = f'{base_tag} · {timing_label}' if timing_label else f'{base_tag} 板载闪存'
    detail_parts = [info['interface_label']]
    if info.get('emmc_model'):
        detail_parts.append('颗粒 ' + info['emmc_model'])
    if info.get('emmc_life_label'):
        detail_parts.append('磨损 ' + info['emmc_life_label'])
    if info.get('emmc_pre_eol'):
        detail_parts.append('寿命 ' + info['emmc_pre_eol'])
    if info.get('emmc_date'):
        detail_parts.append('出厂 ' + info['emmc_date'])
    info['interface_detail'] = '；'.join(detail_parts)
    return info


class DiskStatsTracker:
    """读取 Linux /proc/diskstats 计算阶段内块设备真实 I/O 繁忙利用率 (util%) 与平均队列等待。"""

    def __init__(self, device: str, ancestors: list[str] | None = None):
        # 优先监控整盘（如 mmcblk0 / nvme0n1）的 io_ticks，更能真实反映控制器满载度
        target = ancestors[0] if ancestors else device
        self.dev_name = Path(target).name
        self._start_time = 0.0
        self._start_stats: tuple[int, int] | None = None

    def _read_ticks(self) -> tuple[int, int] | None:
        p = Path('/proc/diskstats')
        if not p.exists():
            return None
        try:
            for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
                parts = line.split()
                # 列格式: major minor name rd_ios rd_merges rd_sec rd_ticks wr_ios wr_merges wr_sec wr_ticks ios_pgr tot_ticks rq_ticks
                if len(parts) >= 14 and parts[2] == self.dev_name:
                    tot_ticks_ms = int(parts[12])
                    rq_ticks_ms = int(parts[13])
                    return tot_ticks_ms, rq_ticks_ms
        except (OSError, ValueError):
            pass
        return None

    def start(self) -> None:
        self._start_time = time.monotonic()
        self._start_stats = self._read_ticks()

    def stop(self) -> dict[str, float | None]:
        elapsed = max(1e-6, time.monotonic() - self._start_time)
        end_stats = self._read_ticks()
        if self._start_stats is None or end_stats is None:
            return {'disk_util_pct': None, 'avg_queue_depth': None}
        delta_io_ms = max(0, end_stats[0] - self._start_stats[0])
        delta_rq_ms = max(0, end_stats[1] - self._start_stats[1])
        util_pct = min(100.0, (delta_io_ms / (elapsed * 1000.0)) * 100.0)
        avg_qd = delta_rq_ms / (elapsed * 1000.0)
        return {
            'disk_util_pct': round(util_pct, 1),
            'avg_queue_depth': round(avg_qd, 2),
        }


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _compute_lat_dict_ns(latencies_ns: list[int]) -> dict[str, Any]:
    """生成与 fio JSON clat_ns 完全兼容的纳秒统计结构，确保 summarize() 与 reporting.py 100% 互通。"""
    if not latencies_ns:
        return {'min': 0, 'max': 0, 'mean': 0.0, 'stddev': 0.0, 'percentile': {}}
    s = sorted(latencies_ns)
    n = len(s)
    mean_v = sum(s) / n
    var = sum((x - mean_v) ** 2 for x in s) / n if n > 1 else 0.0
    return {
        'min': s[0],
        'max': s[-1],
        'mean': mean_v,
        'stddev': math.sqrt(var),
        'percentile': {
            '50.000000': int(_percentile(s, 50.0) or 0),
            '95.000000': int(_percentile(s, 95.0) or 0),
            '99.000000': int(_percentile(s, 99.0) or 0),
            '99.900000': int(_percentile(s, 99.9) or 0),
        },
    }


_LIBC = None


def _get_libc():
    global _LIBC
    if _LIBC is None and os.name == 'posix':
        name = ctypes.util.find_library('c') or 'libc.so.6'
        lib = ctypes.CDLL(name, use_errno=True)
        lib.pread.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_longlong]
        lib.pread.restype = ctypes.c_ssize_t
        lib.pwrite.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_longlong]
        lib.pwrite.restype = ctypes.c_ssize_t
        _LIBC = lib
    return _LIBC


def _alloc_aligned_mmap(bs_bytes: int, fill_random: bool = True) -> tuple[mmap.mmap, int]:
    """使用匿名 mmap 分配内核页对齐内存（天然满足 4096 字节 O_DIRECT 内存对齐要求）。"""
    mm = mmap.mmap(-1, bs_bytes, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    if fill_random:
        # 使用不可压缩随机块填充，防止主控透明压缩作弊
        seed_block = os.urandom(min(bs_bytes, 65536))
        pos = 0
        while pos < bs_bytes:
            take = min(len(seed_block), bs_bytes - pos)
            mm[pos:pos + take] = seed_block[:take]
            pos += take
    addr = ctypes.addressof(ctypes.c_char.from_buffer(mm))
    return mm, addr


_NATIVE_CRC_MAGIC = b'THORCRC1'
_RING_SLOTS = 16


def _build_crc_write_ring(bs_bytes: int, verify_write: bool) -> tuple[mmap.mmap, list[int], list[int]]:
    """预分配 16 个不可压缩随机块的页对齐环形缓冲区并预先算好每块 payload CRC32。

    彻底消除顺序写循环内的用户态 CRC32 计算空窗，确保 pwrite 紧贴连续下发，让磁盘 util% 逼近 100%。
    校验时同时校验块内魔数、物理偏移 offset 与对应槽位的预计算 CRC32。
    """
    slots = _RING_SLOTS if bs_bytes <= 4 * 1048576 else 4
    total_len = bs_bytes * slots
    mm = mmap.mmap(-1, total_len, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    base_addr = ctypes.addressof(ctypes.c_char.from_buffer(mm))
    addrs: list[int] = []
    crcs: list[int] = []
    for s in range(slots):
        start = s * bs_bytes
        # 每个槽位使用独立的不可压缩随机种子填充
        seed = os.urandom(min(bs_bytes, 65536))
        pos = 0
        while pos < bs_bytes:
            take = min(len(seed), bs_bytes - pos)
            mm[start + pos:start + pos + take] = seed[:take]
            pos += take
        # 混入槽位特征防止跨槽位相同
        if bs_bytes >= 64:
            struct.pack_into('<QQ', mm, start + 32, s ^ 0xA55A5AA5F00DF00D, (s * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF)
        addrs.append(base_addr + start)
        if verify_write and bs_bytes >= 32:
            c = zlib.crc32(memoryview(mm)[start + 32:start + bs_bytes]) & 0xFFFFFFFF
            crcs.append(c)
        else:
            crcs.append(0)
    return mm, addrs, crcs


def run_native_odirect_stage(
    path: Path,
    size: int,
    mode: str,
    bs: str = '1M',
    verify_write: bool = False,
    time_based: bool = False,
    runtime: int | None = None,
    rwmixread: int | None = None,
    on_progress: Callable[[int], None] | None = None,
    on_sample: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """零第三方依赖的 Linux 原生页对齐 O_DIRECT 测速与 CRC32 校验引擎，返回与 fio JSON 同构的数据。"""
    if os.name != 'posix':
        raise RuntimeError('原生 O_DIRECT 引擎仅在 Linux/POSIX 系统上运行')
    libc = _get_libc()
    bs_bytes = parse_bs_bytes(bs)
    total_blocks = max(1, size // bs_bytes)
    effective_size = total_blocks * bs_bytes
    o_direct = getattr(os, 'O_DIRECT', 0o40000)

    if mode == 'write':
        flags = os.O_CREAT | os.O_WRONLY
        if not path.exists() or path.stat().st_size != effective_size:
            flags |= os.O_TRUNC
    elif mode in ('read', 'verify', 'randread'):
        flags = os.O_RDONLY
    else:  # randwrite, randrw
        flags = os.O_CREAT | os.O_RDWR

    try:
        fd = os.open(str(path), flags | o_direct, 0o600)
    except OSError as exc:
        raise RuntimeError(f'当前文件系统不支持直接 I/O (O_DIRECT): {exc}') from exc

    mm_ring = None
    ring_addrs: list[int] = []
    ring_crcs: list[int] = []
    if mode == 'write':
        mm_ring, ring_addrs, ring_crcs = _build_crc_write_ring(bs_bytes, verify_write)
        mm_w, addr_w = None, 0
    else:
        mm_w, addr_w = _alloc_aligned_mmap(bs_bytes, fill_random=(mode not in ('read', 'verify', 'randread')))
    mm_r, addr_r = _alloc_aligned_mmap(bs_bytes, fill_random=False)

    read_lat_ns: list[int] = []
    write_lat_ns: list[int] = []
    read_bytes = 0
    write_bytes = 0

    rng = random.Random(int(time.time_ns()) ^ os.getpid())
    mix_read_threshold = (int(rwmixread) if rwmixread is not None else 70) / 100.0

    t_start = time.perf_counter()
    last_sample_t = t_start
    last_sample_bytes = 0
    deadline = (t_start + float(runtime)) if (time_based and runtime) else None

    try:
        if mode in ('write', 'read', 'verify'):
            # 顺序 I/O 或逐块 CRC32 校验
            for blk_idx in range(total_blocks):
                if cancel_event and cancel_event.is_set():
                    raise RuntimeError('用户停止，当前轮结果不计入通过')
                offset = blk_idx * bs_bytes

                if mode == 'write':
                    slot = blk_idx % len(ring_addrs)
                    slot_off = slot * bs_bytes
                    if verify_write and bs_bytes >= 32:
                        # 仅写入 24 字节头部（魔数 + 当前文件物理偏移 + 预计算 payload CRC32），零全块 CPU 开销
                        struct.pack_into('<8sQI4x', mm_ring, slot_off, _NATIVE_CRC_MAGIC, offset, ring_crcs[slot])
                    else:
                        struct.pack_into('<Q', mm_ring, slot_off, blk_idx ^ 0x5A5AA5A512345678)

                    t0 = time.perf_counter_ns()
                    ret = libc.pwrite(fd, ring_addrs[slot], bs_bytes, offset)
                    if ret != bs_bytes:
                        err = ctypes.get_errno()
                        raise OSError(err, f'pwrite 失败 (ret={ret}, errno={err})')
                    if blk_idx == total_blocks - 1:
                        os.fsync(fd)
                    t1 = time.perf_counter_ns()
                    write_lat_ns.append(t1 - t0)
                    write_bytes += bs_bytes

                elif mode == 'read':
                    t0 = time.perf_counter_ns()
                    ret = libc.pread(fd, addr_r, bs_bytes, offset)
                    t1 = time.perf_counter_ns()
                    if ret != bs_bytes:
                        err = ctypes.get_errno()
                        raise OSError(err, f'pread 失败 (ret={ret}, errno={err})')
                    read_lat_ns.append(t1 - t0)
                    read_bytes += bs_bytes

                elif mode == 'verify':
                    t0 = time.perf_counter_ns()
                    ret = libc.pread(fd, addr_r, bs_bytes, offset)
                    t1 = time.perf_counter_ns()
                    if ret != bs_bytes:
                        err = ctypes.get_errno()
                        raise OSError(err, f'校验读取失败 (ret={ret}, errno={err})')
                    magic, rec_offset, rec_crc = struct.unpack_from('<8sQI', mm_r, 0)
                    if magic != _NATIVE_CRC_MAGIC or rec_offset != offset:
                        raise RuntimeError(f'CRC32 完整性校验失败：块 {blk_idx} (偏移 {offset}) 头部魔数或偏移损坏 (bad magic)')
                    calc_crc = zlib.crc32(memoryview(mm_r)[32:]) & 0xFFFFFFFF
                    if calc_crc != rec_crc:
                        raise RuntimeError(
                            f'CRC32 完整性校验失败：块 {blk_idx} (偏移 {offset}) 校验和不匹配 '
                            f'(期望 0x{rec_crc:08x}，实际 0x{calc_crc:08x})'
                        )
                    read_lat_ns.append(t1 - t0)
                    read_bytes += bs_bytes

                now = time.perf_counter()
                done_bytes = write_bytes + read_bytes
                if now - last_sample_t >= 1.0 or blk_idx == total_blocks - 1:
                    dt = max(1e-6, now - last_sample_t)
                    if done_bytes > last_sample_bytes:
                        sample = {
                            'seconds': now - t_start,
                            'interval_seconds': dt,
                            'bytes': done_bytes,
                            'MiB/s': ((done_bytes - last_sample_bytes) / dt) / 1048576.0,
                        }
                        if on_sample:
                            on_sample(sample)
                        last_sample_bytes = done_bytes
                        last_sample_t = now
                    if on_progress:
                        on_progress(done_bytes)
        else:
            # 随机 4K 读 / 写 / 70:30 混合随机
            op_idx = 0
            while True:
                if cancel_event and cancel_event.is_set():
                    raise RuntimeError('用户停止，当前轮结果不计入通过')
                now_chk = time.perf_counter()
                if deadline is not None:
                    if now_chk >= deadline:
                        break
                elif op_idx >= total_blocks:
                    break

                blk_idx = rng.randrange(0, total_blocks)
                offset = blk_idx * bs_bytes
                do_read = (
                    True if mode == 'randread'
                    else False if mode == 'randwrite'
                    else (rng.random() < mix_read_threshold)
                )

                if do_read:
                    t0 = time.perf_counter_ns()
                    ret = libc.pread(fd, addr_r, bs_bytes, offset)
                    t1 = time.perf_counter_ns()
                    if ret != bs_bytes:
                        err = ctypes.get_errno()
                        raise OSError(err, f'随机 pread 失败 (ret={ret}, errno={err})')
                    read_lat_ns.append(t1 - t0)
                    read_bytes += bs_bytes
                else:
                    struct.pack_into('<Q', mm_w, 0, op_idx ^ blk_idx ^ 0x9E3779B97F4A7C15)
                    t0 = time.perf_counter_ns()
                    ret = libc.pwrite(fd, addr_w, bs_bytes, offset)
                    t1 = time.perf_counter_ns()
                    if ret != bs_bytes:
                        err = ctypes.get_errno()
                        raise OSError(err, f'随机 pwrite 失败 (ret={ret}, errno={err})')
                    write_lat_ns.append(t1 - t0)
                    write_bytes += bs_bytes

                op_idx += 1
                if (op_idx & 0x3F) == 0:
                    now = time.perf_counter()
                    done_bytes = write_bytes + read_bytes
                    if now - last_sample_t >= 1.0:
                        dt = max(1e-6, now - last_sample_t)
                        sample = {
                            'seconds': now - t_start,
                            'interval_seconds': dt,
                            'bytes': done_bytes,
                            'MiB/s': ((done_bytes - last_sample_bytes) / dt) / 1048576.0,
                        }
                        if on_sample:
                            on_sample(sample)
                        last_sample_bytes = done_bytes
                        last_sample_t = now
                    if on_progress:
                        if deadline is not None:
                            on_progress(int((now - t_start) * 1000))
                        else:
                            on_progress(done_bytes)

            if write_bytes > 0:
                t_fs0 = time.perf_counter_ns()
                os.fsync(fd)
                t_fs1 = time.perf_counter_ns()
                if write_lat_ns:
                    write_lat_ns[-1] += (t_fs1 - t_fs0)

            now = time.perf_counter()
            done_bytes = write_bytes + read_bytes
            if done_bytes > last_sample_bytes:
                dt = max(1e-6, now - last_sample_t)
                if on_sample:
                    on_sample({
                        'seconds': now - t_start,
                        'interval_seconds': dt,
                        'bytes': done_bytes,
                        'MiB/s': ((done_bytes - last_sample_bytes) / dt) / 1048576.0,
                    })
            if on_progress:
                on_progress(int(float(runtime) * 1000) if (deadline is not None and runtime) else done_bytes)

        elapsed_s = max(1e-6, time.perf_counter() - t_start)
        elapsed_ms = int(round(elapsed_s * 1000))
        return {
            'fio version': 'native-odirect-1.0',
            'jobs': [
                {
                    'jobname': f'native-{mode}',
                    'error': 0,
                    'read': {
                        'io_bytes': read_bytes,
                        'bw_bytes': int(read_bytes / elapsed_s) if read_bytes else 0,
                        'iops': (len(read_lat_ns) / elapsed_s) if read_lat_ns else 0.0,
                        'runtime': elapsed_ms if read_bytes else 0,
                        'clat_ns': _compute_lat_dict_ns(read_lat_ns),
                    },
                    'write': {
                        'io_bytes': write_bytes,
                        'bw_bytes': int(write_bytes / elapsed_s) if write_bytes else 0,
                        'iops': (len(write_lat_ns) / elapsed_s) if write_lat_ns else 0.0,
                        'runtime': elapsed_ms if write_bytes else 0,
                        'clat_ns': _compute_lat_dict_ns(write_lat_ns),
                    },
                }
            ],
        }
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        if mm_ring is not None:
            mm_ring.close()
        if mm_w is not None:
            mm_w.close()
        mm_r.close()


def evaluate_five_stage_diagnostics(
    round_entry: dict[str, Any],
    media_tier: str = 'auto',
    device_info: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """对照存储验收五大黄金准则与生效介质档位（NVMe vs eMMC vs USB）生成结构化工程诊断结论。"""
    eff_tier = resolve_effective_tier(media_tier, device_info)
    tier_badge = {'nvme': 'NVMe PCIe 基线', 'emmc': 'eMMC 5.1 基线', 'usb': 'USB/SATA 基线'}.get(eff_tier, '通用存储基线')
    findings: list[dict[str, str]] = []
    seq_w = round_entry.get('write') or round_entry.get('seq_write')
    seq_r = round_entry.get('read') or round_entry.get('seq_read')
    rnd_w = round_entry.get('rnd4k_write') or round_entry.get('rnd4k_q32_write') or round_entry.get('rnd4k_q1_write')
    rnd_r = round_entry.get('rnd4k_read') or round_entry.get('rnd4k_q32_read') or round_entry.get('rnd4k_q1_read')
    mix73 = round_entry.get('rnd4k_mix70') or round_entry.get('rand_mix70')

    def _mbs(d: dict[str, Any]) -> float:
        return float(d['MB/s']) if 'MB/s' in d else float(d.get('MiB/s', 0.0)) * 1.048576

    # 分档量化门槛
    min_seq_w_mb = {'nvme': 400.0, 'emmc': 60.0, 'usb': 30.0}[eff_tier]
    max_w_p99_ms = {'nvme': 15.0, 'emmc': 50.0, 'usb': 60.0}[eff_tier]
    min_rnd_r_iops = {'nvme': 5000.0, 'emmc': 1500.0, 'usb': 500.0}[eff_tier]
    max_r_p50_ms = {'nvme': 1.5, 'emmc': 5.0, 'usb': 10.0}[eff_tier]
    min_mix_iops = {'nvme': 5000.0, 'emmc': 1200.0, 'usb': 400.0}[eff_tier]

    # 1. 顺序写
    if seq_w and 'MiB/s' in seq_w:
        stab = round_entry.get('write_stability') or {}
        cv = stab.get('cv_pct')
        util = seq_w.get('disk_util_pct')
        mbs = _mbs(seq_w)
        util_txt = f'磁盘 util {util:.1f}%' if util is not None else '磁盘 util 未采样'
        cv_txt = f'波动 CV {cv:.1f}% ({stab.get("verdict", "")})' if cv is not None else '样本较少'
        ok = mbs >= min_seq_w_mb and (util is None or util >= 70.0) and (cv is None or cv < 30.0)
        std_1 = (
            f'[{tier_badge}] 带宽稳定 (≥{min_seq_w_mb:.0f} MB/s)，util 接近 100% 表示盘被充分压测'
        )
        findings.append({
            'item': '1. 顺序写 (1M O_DIRECT)',
            'metric': f"{seq_w['MiB/s']:.2f} MiB/s ({mbs:.1f} MB/s) · {util_txt} · {cv_txt}",
            'standard': std_1,
            'status': '正常' if ok else '关注',
            'tier': tier_badge,
        })

    # 2. 顺序读
    if seq_r and 'MiB/s' in seq_r:
        ratio_txt = ''
        ok = True
        mbs_r = _mbs(seq_r)
        if seq_w and seq_w.get('MiB/s', 0) > 0:
            ratio = seq_r['MiB/s'] / seq_w['MiB/s']
            ratio_txt = f' · 读/写带宽比 {ratio:.2f}x'
            ok = ratio >= 0.85
        util = seq_r.get('disk_util_pct')
        util_txt = f' · util {util:.1f}%' if util is not None else ''
        extra_2 = '（eMMC HS400 理论峰值 400 MB/s）' if eff_tier == 'emmc' else ''
        findings.append({
            'item': '2. 顺序读 (1M O_DIRECT)',
            'metric': f"{seq_r['MiB/s']:.2f} MiB/s ({mbs_r:.1f} MB/s){ratio_txt}{util_txt}",
            'standard': f'[{tier_badge}] 带宽应明显高于或接近顺序写{extra_2}',
            'status': '正常' if ok else '关注',
            'tier': tier_badge,
        })

    # 3. 随机 4K 写
    if rnd_w:
        iops = float(rnd_w.get('IOPS', 0))
        p50 = rnd_w.get('p50_latency_ms')
        p99 = rnd_w.get('p99_latency_ms')
        p50_txt = (f'P50 {p50 * 1000:.0f} μs' if p50 < 1.0 else f'P50 {p50:.3f} ms') if p50 is not None else f"均延 {rnd_w.get('mean_latency_ms', 0):.3f} ms"
        p99_txt = f'P99 {p99:.3f} ms' if p99 is not None else 'P99 —'
        ok = iops > 50 and (p99 is None or p99 < max_w_p99_ms)
        findings.append({
            'item': '3. 随机 4K 写',
            'metric': f"{iops:.0f} IOPS ({rnd_w['MiB/s']:.2f} MiB/s) · {p50_txt} · {p99_txt}",
            'standard': f'[{tier_badge}] IOPS 反映小文件写入能力，延迟 P99 不应异常飙高 (<{max_w_p99_ms:.0f}ms)',
            'status': '正常' if ok else '关注',
            'tier': tier_badge,
        })

    # 4. 随机 4K 读
    if rnd_r:
        r_iops = float(rnd_r.get('IOPS', 0))
        p50 = rnd_r.get('p50_latency_ms')
        p99 = rnd_r.get('p99_latency_ms')
        p50_str = (
            f'P50 {p50 * 1000:.0f} μs ({p50:.3f} ms)' if (p50 is not None and p50 < 1.0)
            else (f'P50 {p50:.3f} ms' if p50 is not None else f"均延 {rnd_r.get('mean_latency_ms', 0):.3f} ms")
        )
        p99_str = f'P99 {p99:.3f} ms' if p99 is not None else 'P99 —'
        vs_w = ''
        ok = r_iops >= min_rnd_r_iops and (p50 is None or p50 <= max_r_p50_ms)
        if rnd_w and rnd_w.get('IOPS', 0) > 0:
            ratio_rw = r_iops / rnd_w['IOPS']
            vs_w = f' · 为随机写的 {ratio_rw:.2f}x'
        std_4 = (
            f'[{tier_badge}] 直读 NAND 闪存阵列，P50 读延迟应在微秒级（注：eMMC 主控 SRAM 写缓冲吸收单队列4K写，故随机写>读属正常特征）'
            if eff_tier == 'emmc'
            else f'[{tier_badge}] IOPS 通常高于随机写，读延迟 P50 一般在微秒~毫秒级 (≥{min_rnd_r_iops:.0f} IOPS)'
        )
        findings.append({
            'item': '4. 随机 4K 读',
            'metric': f"{r_iops:.0f} IOPS ({rnd_r['MiB/s']:.2f} MiB/s) · {p50_str} · {p99_str}{vs_w}",
            'standard': std_4,
            'status': '正常' if ok else '关注',
            'tier': tier_badge,
        })

    # 5. 混合随机读写 (7:3)
    if mix73:
        r_iops = float(mix73.get('read_IOPS', 0))
        w_iops = float(mix73.get('write_IOPS', 0))
        tot_iops = float(mix73.get('IOPS', r_iops + w_iops))
        r_p99 = mix73.get('read_p99_latency_ms')
        w_p99 = mix73.get('write_p99_latency_ms')
        lat_tail = ''
        if r_p99 is not None or w_p99 is not None:
            rp = f'{r_p99:.2f}ms' if r_p99 is not None else '—'
            wp = f'{w_p99:.2f}ms' if w_p99 is not None else '—'
            lat_tail = f' · 读P99 {rp} / 写P99 {wp}'
        ok = tot_iops >= min_mix_iops and r_iops > 0 and w_iops > 0
        std_5 = (
            f'[{tier_badge}] 读/写 IOPS 分别输出；eMMC 为半双工总线收发切换，合计 ≥{min_mix_iops:.0f} IOPS 即表现健康'
            if eff_tier == 'emmc'
            else f'[{tier_badge}] 读/写 IOPS 分别输出，全双工综合负载下合计应 ≥{min_mix_iops:.0f} IOPS'
        )
        findings.append({
            'item': '5. 混合随机读写 (7:3)',
            'metric': f"读 {r_iops:.0f} IOPS + 写 {w_iops:.0f} IOPS (合计 {tot_iops:.0f} IOPS){lat_tail}",
            'standard': std_5,
            'status': '正常' if ok else '关注',
            'tier': tier_badge,
        })

    return findings
