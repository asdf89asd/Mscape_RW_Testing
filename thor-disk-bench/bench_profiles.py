"""Authoritative storage benchmark profiles, engine detection, stability analysis, and block metadata.

Aligned with CrystalDiskMark 8, official Linux fio methodology, and SNIA SSS PTS
principles (O_DIRECT, incompressible random buffers, end_fsync, separated read/verify,
async queue depth probing, time-bounded 4K random IOPS, and sustained CV/drop-off analysis).

Pure Python standard library; compatible with Python 3.8–3.14+ and Ubuntu 22.04–24.04+.
"""
from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path
from typing import Any

from bench_guide import MEDIA_TIERS, resolve_effective_tier


# 权威基准测试方案定义
BENCH_PROFILES: dict[str, dict[str, Any]] = {
    'seq_verify': {
        'id': 'seq_verify',
        'name': '标准顺序校验 (SEQ1M Q1T1)',
        'short': '标准顺序校验',
        'authority': '单流实时落盘 + CRC32C 逐块校验（兼容历史基线）',
        'description': '顺序写入落盘 → 独立顺序读取 → CRC32C 全文件校验，适合数据可靠性验收与采集落盘评估。',
        'has_verify': True,
        'has_random': False,
        'default_bs': '1M',
        'default_qd': 1,
        'default_jobs': 1,
        'default_engine': 'psync',
        'default_runtime': 15,
    },
    'five_stage': {
        'id': 'five_stage',
        'name': 'NVMe / eMMC 五项综合评估',
        'short': '五项综合评估',
        'authority': '顺序写/读 (+CRC32) + 随机4K写/读 + 7:3混合读写 + util%与P50/P99诊断',
        'description': '依次执行 1M 顺序写、1M 顺序读 (+CRC32校验)、随机4K写、随机4K读与 7:3 混合随机读写，输出读写分离 IOPS、磁盘 util% 与五项体检结论。',
        'has_verify': True,
        'has_random': True,
        'default_bs': '1M / 4K',
        'default_qd': 4,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 10,
    },
    'cdm_suite': {
        'id': 'cdm_suite',
        'name': 'CrystalDiskMark 综合基准',
        'short': 'CDM 综合基准',
        'authority': 'CrystalDiskMark 8 标准四项 + CRC32C 校验',
        'description': '依次测试 SEQ1M Q8T1、SEQ1M Q1T1 (+CRC32C)、RND4K Q32T1 与 RND4K Q1T1，全面评估峰值带宽、IOPS 与延迟。',
        'has_verify': True,
        'has_random': True,
        'default_bs': '1M / 4K',
        'default_qd': 8,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 15,
    },
    'seq_peak': {
        'id': 'seq_peak',
        'name': '峰值顺序带宽 (SEQ1M Q8T1)',
        'short': '峰值顺序带宽',
        'authority': '异步高队列顺序读写 + CRC32C 校验',
        'description': '采用异步引擎 (io_uring/libaio) QD8 释放 NVMe / USB 3.2 UASP 峰值带宽，并完成 CRC32C 校验。',
        'has_verify': True,
        'has_random': False,
        'default_bs': '1M',
        'default_qd': 8,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 15,
    },
    'rnd4k_mix': {
        'id': 'rnd4k_mix',
        'name': '4K 随机与混合负载 (SNIA)',
        'short': '4K 随机/混合',
        'authority': 'SNIA / 企业级 4K 随机 IOPS 与 70/30 混合负载',
        'description': '限时测试 RND4K Q32T1 写/读、RND4K Q1T1 低延迟读与 RND4K 70/30 Q16T1 混合随机读写。',
        'has_verify': False,
        'has_random': True,
        'default_bs': '4K',
        'default_qd': 32,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 15,
    },
    'sustained': {
        'id': 'sustained',
        'name': '持续稳态压测 (缓外/掉速)',
        'short': '持续稳态压测',
        'authority': 'SNIA PTS 稳态评估 · 识别 SLC 缓外掉速与热降频',
        'description': '采用 SEQ1M Q4T1 持续大文件写入与读取，重点输出波动系数 CV% 与前半/后半段掉速比。',
        'has_verify': True,
        'has_random': False,
        'default_bs': '1M',
        'default_qd': 4,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 15,
    },
    'custom': {
        'id': 'custom',
        'name': '自定义测试口径',
        'short': '自定义口径',
        'authority': '自定义块大小 / 队列深度 / 引擎 / 校验组合',
        'description': '按工程需求自由设定块大小、队列深度、并发任务、I/O 引擎与是否执行 CRC32C 校验（仍强制 O_DIRECT 与安全保护）。',
        'has_verify': True,
        'has_random': False,
        'default_bs': '1M',
        'default_qd': 1,
        'default_jobs': 1,
        'default_engine': 'auto',
        'default_runtime': 15,
    },
}

PROFILE_ORDER = ('seq_verify', 'five_stage', 'cdm_suite', 'seq_peak', 'rnd4k_mix', 'sustained', 'custom')

DEFAULT_CUSTOM_OPTIONS: dict[str, Any] = {
    'bs': '1M',
    'iodepth': 1,
    'numjobs': 1,
    'ioengine': 'auto',
    'pattern': 'seq',       # 'seq' | 'rand' | 'randrw70'
    'runtime': 15,          # seconds for random patterns
    'do_verify': True,      # only applies to single-job sequential write
}

_CACHED_ENGINES: set[str] | None = None


def mib_to_mb(mib_s: float) -> float:
    """Convert binary MiB/s (1024^2) to decimal MB/s (1000^2) for vendor-spec comparison."""
    return mib_s * 1.048576


def detect_fio_engines(force_refresh: bool = False) -> set[str]:
    """Query supported fio I/O engines safely via `fio --enghelp`."""
    global _CACHED_ENGINES
    if _CACHED_ENGINES is not None and not force_refresh:
        return set(_CACHED_ENGINES)
    engines: set[str] = {'psync', 'sync'}
    try:
        res = subprocess.run(
            ['fio', '--enghelp'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=10,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                token = line.strip().split()[0] if line.strip() else ''
                if token and re.match(r'^[a-z0-9_]+$', token):
                    engines.add(token)
    except OSError:
        pass
    _CACHED_ENGINES = set(engines)
    return engines


def resolve_ioengine(requested: str, iodepth: int, available: set[str] | None = None) -> str:
    """Choose the best safe Linux fio I/O engine for the requested queue depth."""
    avail = available if available is not None else detect_fio_engines()
    req = (requested or 'auto').strip().lower()
    if req != 'auto':
        if req in avail:
            return req
        # Graceful fallback if explicitly requested async engine is absent
        req = 'auto'
    if iodepth <= 1:
        return 'psync' if 'psync' in avail else 'sync'
    for candidate in ('io_uring', 'libaio', 'posixaio', 'psync'):
        if candidate in avail:
            return candidate
    return 'psync'


def normalize_custom_options(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CUSTOM_OPTIONS)
    if not isinstance(raw, dict):
        return cfg
    bs = str(raw.get('bs', cfg['bs'])).upper()
    if bs in ('4K', '16K', '64K', '128K', '256K', '512K', '1M', '4M'):
        cfg['bs'] = bs
    try:
        qd = int(raw.get('iodepth', cfg['iodepth']))
        if qd in (1, 2, 4, 8, 16, 32, 64):
            cfg['iodepth'] = qd
    except (ValueError, TypeError):
        pass
    try:
        jobs = int(raw.get('numjobs', cfg['numjobs']))
        if jobs in (1, 2, 4, 8):
            cfg['numjobs'] = jobs
    except (ValueError, TypeError):
        pass
    eng = str(raw.get('ioengine', cfg['ioengine'])).lower()
    if eng in ('auto', 'psync', 'io_uring', 'libaio'):
        cfg['ioengine'] = eng
    pat = str(raw.get('pattern', cfg['pattern'])).lower()
    if pat in ('seq', 'rand', 'randrw70'):
        cfg['pattern'] = pat
    try:
        rt = int(raw.get('runtime', cfg['runtime']))
        if 5 <= rt <= 300:
            cfg['runtime'] = rt
    except (ValueError, TypeError):
        pass
    cfg['do_verify'] = bool(raw.get('do_verify', cfg['do_verify']))
    return cfg


def build_stage_plan(
    profile_id: str,
    custom_opts: dict[str, Any] | None = None,
    available_engines: set[str] | None = None,
    media_tier: str = 'auto',
    device_info: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered list of benchmark stages for one round.

    Each stage dict defines:
      - key: unique stage key stored in round entry JSON (e.g. 'write', 'read', 'verify', 'seq1m_q8_write', ...)
      - kpi_bucket: 'write' | 'read' | 'verify' (which Hero KPI card receives live/final updates)
      - label: human-readable Chinese stage name
      - mode: 'write' | 'read' | 'verify' | 'randwrite' | 'randread' | 'randrw'
      - direction: 'write' | 'read' | 'mixed' (fio JSON stats bucket)
      - bs, iodepth, numjobs, ioengine
      - time_based: bool (if True, bounded by `runtime` seconds rather than exact `file_bytes`)
      - runtime: int | None
      - rwmixread: int | None
      - verify_write: bool (whether to embed CRC32C verify headers during write)
      - is_random: bool
    """
    pid = profile_id if profile_id in BENCH_PROFILES else 'seq_verify'
    opts = normalize_custom_options(custom_opts)
    rt = opts['runtime']

    def eng(req: str, qd: int) -> str:
        return resolve_ioengine(req, qd, available=available_engines)

    if pid == 'seq_verify':
        return [
            {
                'key': 'write', 'kpi_bucket': 'write', 'label': '顺序写入',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': True, 'is_random': False,
            },
            {
                'key': 'read', 'kpi_bucket': 'read', 'label': '顺序读取',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32C 完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
        ]

    if pid == 'five_stage':
        eff_tier = resolve_effective_tier(media_tier, device_info)
        tier_cfg = MEDIA_TIERS.get(eff_tier, MEDIA_TIERS['usb'])
        want_seq_qd = int(tier_cfg['seq_qd'] or 4)
        want_rnd_qd = int(tier_cfg['rand_qd'] or 16)
        want_mix_qd = int(tier_cfg['mix_qd'] or 8)
        e_seq = eng('auto', want_seq_qd)
        e_rnd = eng('auto', want_rnd_qd)
        e_mix = eng('auto', want_mix_qd)
        qd_seq = want_seq_qd if e_seq not in ('psync', 'sync', 'native-odirect') else 1
        qd_rnd = want_rnd_qd if e_rnd not in ('psync', 'sync', 'native-odirect') else 1
        qd_mix = want_mix_qd if e_mix not in ('psync', 'sync', 'native-odirect') else 1
        rt_5 = int(custom_opts.get('runtime', 10)) if isinstance(custom_opts, dict) and custom_opts.get('runtime') else 10
        return [
            {
                'key': 'write', 'kpi_bucket': 'write', 'label': '1. 顺序写 (1M O_DIRECT)',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': qd_seq, 'numjobs': 1,
                'ioengine': e_seq, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': True, 'is_random': False,
            },
            {
                'key': 'read', 'kpi_bucket': 'read', 'label': '2. 顺序读 (1M O_DIRECT)',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': qd_seq, 'numjobs': 1,
                'ioengine': e_seq, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32 落盘完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync' if 'native-odirect' not in (available_engines or set()) else 'native-odirect',
                'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'rnd4k_write', 'kpi_bucket': 'write', 'label': '3. 随机 4K 写 (RND4K)',
                'mode': 'randwrite', 'direction': 'write', 'bs': '4K', 'iodepth': qd_rnd, 'numjobs': 1,
                'ioengine': e_rnd, 'time_based': True, 'runtime': rt_5, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_read', 'kpi_bucket': 'read', 'label': '4. 随机 4K 读 (RND4K)',
                'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': qd_rnd, 'numjobs': 1,
                'ioengine': e_rnd, 'time_based': True, 'runtime': rt_5, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_mix70', 'kpi_bucket': 'read', 'label': '5. 混合随机读写 (7:3)',
                'mode': 'randrw', 'direction': 'mixed', 'bs': '4K', 'iodepth': qd_mix, 'numjobs': 1,
                'ioengine': e_mix, 'time_based': True, 'runtime': rt_5, 'rwmixread': 70,
                'verify_write': False, 'is_random': True,
            },
        ]

    if pid == 'seq_peak':
        e8 = eng('auto', 8)
        return [
            {
                'key': 'write', 'kpi_bucket': 'write', 'label': 'SEQ1M Q8T1 写入',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 8, 'numjobs': 1,
                'ioengine': e8, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': True, 'is_random': False,
            },
            {
                'key': 'read', 'kpi_bucket': 'read', 'label': 'SEQ1M Q8T1 读取',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': 8, 'numjobs': 1,
                'ioengine': e8, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32C 完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
        ]

    if pid == 'sustained':
        e4 = eng('auto', 4)
        return [
            {
                'key': 'write', 'kpi_bucket': 'write', 'label': 'SEQ1M Q4T1 稳态写',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 4, 'numjobs': 1,
                'ioengine': e4, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': True, 'is_random': False,
            },
            {
                'key': 'read', 'kpi_bucket': 'read', 'label': 'SEQ1M Q4T1 稳态读',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': 4, 'numjobs': 1,
                'ioengine': e4, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32C 完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
        ]

    if pid == 'cdm_suite':
        e8 = eng('auto', 8)
        e32 = eng('auto', 32)
        return [
            {
                'key': 'seq_q8_write', 'kpi_bucket': 'write', 'label': 'SEQ1M Q8T1 顺序写',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 8, 'numjobs': 1,
                'ioengine': e8, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'seq_q8_read', 'kpi_bucket': 'read', 'label': 'SEQ1M Q8T1 顺序读',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': 8, 'numjobs': 1,
                'ioengine': e8, 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'write', 'kpi_bucket': 'write', 'label': 'SEQ1M Q1T1 顺序写',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': True, 'is_random': False,
            },
            {
                'key': 'read', 'kpi_bucket': 'read', 'label': 'SEQ1M Q1T1 顺序读',
                'mode': 'read', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32C 完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'rnd4k_q32_write', 'kpi_bucket': 'write', 'label': 'RND4K Q32T1 随机写',
                'mode': 'randwrite', 'direction': 'write', 'bs': '4K', 'iodepth': 32, 'numjobs': 1,
                'ioengine': e32, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_q32_read', 'kpi_bucket': 'read', 'label': 'RND4K Q32T1 随机读',
                'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': 32, 'numjobs': 1,
                'ioengine': e32, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_q1_write', 'kpi_bucket': 'write', 'label': 'RND4K Q1T1 随机写',
                'mode': 'randwrite', 'direction': 'write', 'bs': '4K', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_q1_read', 'kpi_bucket': 'read', 'label': 'RND4K Q1T1 随机读',
                'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
        ]

    if pid == 'rnd4k_mix':
        e32 = eng('auto', 32)
        e16 = eng('auto', 16)
        return [
            {
                'key': 'precondition', 'kpi_bucket': 'write', 'label': '测试文件预填充 (SEQ1M)',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': eng('auto', 4) and 4, 'numjobs': 1,
                'ioengine': eng('auto', 4), 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'rnd4k_q32_write', 'kpi_bucket': 'write', 'label': 'RND4K Q32T1 随机写',
                'mode': 'randwrite', 'direction': 'write', 'bs': '4K', 'iodepth': 32, 'numjobs': 1,
                'ioengine': e32, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_q32_read', 'kpi_bucket': 'read', 'label': 'RND4K Q32T1 随机读',
                'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': 32, 'numjobs': 1,
                'ioengine': e32, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_q1_read', 'kpi_bucket': 'read', 'label': 'RND4K Q1T1 低延迟读',
                'mode': 'randread', 'direction': 'read', 'bs': '4K', 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rnd4k_mix70', 'kpi_bucket': 'read', 'label': 'RND4K 70/30 混合随机',
                'mode': 'randrw', 'direction': 'mixed', 'bs': '4K', 'iodepth': 16, 'numjobs': 1,
                'ioengine': e16, 'time_based': True, 'runtime': rt, 'rwmixread': 70,
                'verify_write': False, 'is_random': True,
            },
        ]

    # custom profile
    bs = opts['bs']
    qd = opts['iodepth']
    jobs = opts['numjobs']
    chosen_eng = eng(opts['ioengine'], qd)
    pat = opts['pattern']
    tag = f'{bs} Q{qd}T{jobs}'

    if pat == 'rand':
        return [
            {
                'key': 'precondition', 'kpi_bucket': 'write', 'label': '测试文件预填充 (SEQ1M)',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 4, 'numjobs': 1,
                'ioengine': eng('auto', 4), 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'rand_write', 'kpi_bucket': 'write', 'label': f'随机写 {tag}',
                'mode': 'randwrite', 'direction': 'write', 'bs': bs, 'iodepth': qd, 'numjobs': jobs,
                'ioengine': chosen_eng, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
            {
                'key': 'rand_read', 'kpi_bucket': 'read', 'label': f'随机读 {tag}',
                'mode': 'randread', 'direction': 'read', 'bs': bs, 'iodepth': qd, 'numjobs': jobs,
                'ioengine': chosen_eng, 'time_based': True, 'runtime': rt, 'rwmixread': None,
                'verify_write': False, 'is_random': True,
            },
        ]
    if pat == 'randrw70':
        return [
            {
                'key': 'precondition', 'kpi_bucket': 'write', 'label': '测试文件预填充 (SEQ1M)',
                'mode': 'write', 'direction': 'write', 'bs': '1M', 'iodepth': 4, 'numjobs': 1,
                'ioengine': eng('auto', 4), 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            },
            {
                'key': 'rand_mix70', 'kpi_bucket': 'read', 'label': f'70/30 混合 {tag}',
                'mode': 'randrw', 'direction': 'mixed', 'bs': bs, 'iodepth': qd, 'numjobs': jobs,
                'ioengine': chosen_eng, 'time_based': True, 'runtime': rt, 'rwmixread': 70,
                'verify_write': False, 'is_random': True,
            },
        ]

    # Sequential custom
    can_verify = bool(opts['do_verify'] and jobs == 1)
    stages = [
        {
            'key': 'write', 'kpi_bucket': 'write', 'label': f'顺序写 {tag}',
            'mode': 'write', 'direction': 'write', 'bs': bs, 'iodepth': qd, 'numjobs': jobs,
            'ioengine': chosen_eng, 'time_based': False, 'runtime': None, 'rwmixread': None,
            'verify_write': can_verify, 'is_random': False,
        },
        {
            'key': 'read', 'kpi_bucket': 'read', 'label': f'顺序读 {tag}',
            'mode': 'read', 'direction': 'read', 'bs': bs, 'iodepth': qd, 'numjobs': jobs,
            'ioengine': chosen_eng, 'time_based': False, 'runtime': None, 'rwmixread': None,
            'verify_write': False, 'is_random': False,
        },
    ]
    if can_verify:
        stages.append(
            {
                'key': 'verify', 'kpi_bucket': 'verify', 'label': 'CRC32C 完整性校验',
                'mode': 'verify', 'direction': 'read', 'bs': bs, 'iodepth': 1, 'numjobs': 1,
                'ioengine': 'psync', 'time_based': False, 'runtime': None, 'rwmixread': None,
                'verify_write': False, 'is_random': False,
            }
        )
    return stages


def profile_spec_items(
    profile_id: str,
    custom_opts: dict[str, Any] | None = None,
    available_engines: set[str] | None = None,
    media_tier: str = 'auto',
    device_info: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Return 6 concise (key, value) tuples describing the active profile's basic test parameters."""
    pid = profile_id if profile_id in BENCH_PROFILES else 'seq_verify'
    stages = build_stage_plan(pid, custom_opts=custom_opts, available_engines=available_engines, media_tier=media_tier, device_info=device_info)
    opts = normalize_custom_options(custom_opts)
    engines = sorted({s['ioengine'] for s in stages})
    eng_str = '/'.join(engines)
    has_verify = any(s['mode'] == 'verify' for s in stages)
    has_random = any(s['is_random'] for s in stages)
    qds = sorted({s['iodepth'] for s in stages if s['mode'] != 'verify'})
    jobs = sorted({s['numjobs'] for s in stages if s['mode'] != 'verify'})
    bss = list(dict.fromkeys(s['bs'] for s in stages if s['key'] != 'precondition'))

    if pid == 'five_stage':
        mode_str = f'五项综合+校验 ({len(stages)}段)'
    elif pid == 'cdm_suite':
        mode_str = f'CDM 四项+校验 ({len(stages)}段)'
    elif pid == 'rnd4k_mix':
        mode_str = f'4K 随机+70/30 ({len(stages)}段)'
    elif pid == 'seq_peak':
        mode_str = '高队列顺序+校验'
    elif pid == 'sustained':
        mode_str = '稳态压测+掉速诊断'
    elif pid == 'custom':
        pat_name = {'seq': '顺序读写', 'rand': '随机读写', 'randrw70': '70/30 混合'}.get(opts['pattern'], '顺序')
        mode_str = f'{pat_name} ({len(stages)}段)'
    else:
        mode_str = '顺序写→读→校'

    bs_str = ' / '.join(bss) if bss else '1M'
    qd_str = f"QD{'/'.join(str(q) for q in qds)} · T{'/'.join(str(j) for j in jobs)}"
    verify_str = 'CRC32C (致命)' if has_verify else (f'限时 {opts["runtime"]}s/段' if has_random else '无校验阶段')
    flush_str = 'end_fsync · 随机不可压缩' if not has_random else f'end_fsync · 随机 {opts["runtime"]}s'

    return [
        ('测试模式', mode_str),
        ('块大小', bs_str),
        ('队列/并发', qd_str),
        ('引擎/直通', f'{eng_str} · O_DIRECT'),
        ('落盘/数据', flush_str),
        ('校验/时长', verify_str),
    ]


def profile_parameters_text(
    profile_id: str,
    custom_opts: dict[str, Any] | None = None,
    available_engines: set[str] | None = None,
    media_tier: str = 'auto',
    device_info: dict[str, Any] | None = None,
) -> str:
    eff = resolve_effective_tier(media_tier, device_info)
    tier_tag = MEDIA_TIERS.get(eff, MEDIA_TIERS['usb'])['short']
    items = profile_spec_items(profile_id, custom_opts=custom_opts, available_engines=available_engines, media_tier=media_tier, device_info=device_info)
    return f'介质档位: {tier_tag} / ' + ' / '.join(f'{k}: {v}' for k, v in items)


def analyze_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute SNIA-style stability metrics (CV%, P10 sustained low, first-vs-second-half drop-off)."""
    vals = [float(x['MiB/s']) for x in samples if x.get('MiB/s') is not None and float(x['MiB/s']) >= 0]
    n = len(vals)
    if n == 0:
        return {
            'count': 0, 'mean': None, 'peak': None, 'min': None, 'p10': None,
            'stddev': None, 'cv_pct': None, 'dropoff_pct': None, 'verdict': '无采样',
        }
    mean = sum(vals) / n
    peak = max(vals)
    low = min(vals)
    sorted_vals = sorted(vals)
    p10_idx = max(0, min(n - 1, int(math.floor(0.10 * (n - 1)))))
    p10 = sorted_vals[p10_idx]
    var = sum((v - mean) ** 2 for v in vals) / n
    stddev = math.sqrt(var)
    cv_pct = (stddev / mean * 100.0) if mean > 0 else 0.0

    dropoff_pct = None
    if n >= 6:
        mid = n // 2
        first_half = sum(vals[:mid]) / mid
        second_half = sum(vals[mid:]) / (n - mid)
        if first_half > 0:
            dropoff_pct = (first_half - second_half) / first_half * 100.0

    if n < 4:
        verdict = f'样本较少({n}点)'
    elif dropoff_pct is not None and dropoff_pct >= 25.0:
        verdict = f'明显掉速 (-{dropoff_pct:.0f}%)'
    elif cv_pct < 5.0:
        verdict = '极稳'
    elif cv_pct < 15.0:
        verdict = '稳定'
    elif cv_pct < 30.0:
        verdict = '轻度波动'
    else:
        verdict = '波动较大'

    return {
        'count': n,
        'mean': round(mean, 2),
        'peak': round(peak, 2),
        'min': round(low, 2),
        'p10': round(p10, 2),
        'stddev': round(stddev, 2),
        'cv_pct': round(cv_pct, 2),
        'dropoff_pct': (round(dropoff_pct, 2) if dropoff_pct is not None else None),
        'verdict': verdict,
    }


def block_device_meta(device: str, ancestors: list[str] | None = None) -> dict[str, Any]:
    """Read non-blocking sysfs hardware attributes (media type, block size, scheduler, temperature)."""
    meta: dict[str, Any] = {}
    base_dev = ancestors[0] if ancestors else device
    dev_name = Path(base_dev).name
    sys_block = Path('/sys/block') / dev_name
    if not sys_block.exists():
        return meta

    def _read(p: Path) -> str | None:
        try:
            return p.read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            return None

    rot = _read(sys_block / 'queue' / 'rotational')
    if dev_name.startswith('mmcblk'):
        meta['media_type'] = 'eMMC / MMC 闪存'
    elif dev_name.startswith('nvme'):
        meta['media_type'] = 'NVMe SSD'
    elif rot in ('0', '1'):
        meta['media_type'] = 'SSD / 闪存' if rot == '0' else 'HDD 机械盘'

    lbs = _read(sys_block / 'queue' / 'logical_block_size')
    pbs = _read(sys_block / 'queue' / 'physical_block_size')
    if lbs and pbs:
        meta['block_size_label'] = f'{lbs}/{pbs} B'
        meta['logical_block_size'] = int(lbs) if lbs.isdigit() else lbs
        meta['physical_block_size'] = int(pbs) if pbs.isdigit() else pbs

    sched = _read(sys_block / 'queue' / 'scheduler')
    if sched:
        m = re.search(r'\[([^\]]+)\]', sched)
        meta['io_scheduler'] = m.group(1) if m else sched

    # Opportunistic NVMe/SATA sysfs hwmon temperature (millidegrees C)
    try:
        hwmon_root = sys_block / 'device' / 'hwmon'
        if hwmon_root.is_dir():
            for hm in sorted(hwmon_root.iterdir()):
                raw_t = _read(hm / 'temp1_input')
                if raw_t and raw_t.lstrip('-').isdigit():
                    temp_c = int(raw_t) / 1000.0
                    if -20.0 <= temp_c <= 130.0:
                        meta['temperature_c'] = round(temp_c, 1)
                        break
    except OSError:
        pass
    return meta
