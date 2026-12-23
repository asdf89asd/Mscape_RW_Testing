"""UI theme, dynamic typography manager, telemetry aggregator, and live chart for Thor Disk Bench.

Pure Python standard library + tkinter; zero third-party dependencies so it runs
cleanly on Jetson Thor (Ubuntu ARM64) as well as desktop Linux/Windows previews.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any, Callable

from bench_guide import (
    MEDIA_TIER_ORDER,
    MEDIA_TIERS,
    NVME_VS_EMMC_COMPARISON,
    PARAMETER_GLOSSARY,
    STANDARD_TESTS_EXPLAINED,
)
from bench_profiles import (
    DEFAULT_CUSTOM_OPTIONS,
    analyze_samples,
    build_stage_plan,
    mib_to_mb,
    normalize_custom_options,
)


PALETTE = {
    'bg': '#e9eef5',
    'surface': '#ffffff',
    'surface_alt': '#f5f8fc',
    'surface_tint': '#eef4fb',
    'border': '#cfd9e6',
    'border_strong': '#b4c3d6',
    'header_bg': '#0f1b2d',
    'header_surface': '#1b2c46',
    'header_hover': '#253b5c',
    'header_border': '#2e466b',
    'header_fg': '#f8fafc',
    'header_muted': '#9bb0c9',
    'accent': '#2563eb',
    'accent_hover': '#1d4ed8',
    'accent_soft': '#e8f0fe',
    'accent_text': '#1e40af',
    'write': '#2563eb',
    'write_soft': '#eff6ff',
    'read': '#059669',
    'read_soft': '#ecfdf5',
    'verify': '#7c3aed',
    'verify_soft': '#f5f3ff',
    'pass_fg': '#15803d',
    'pass_bg': '#dcfce7',
    'warn_fg': '#b45309',
    'warn_bg': '#fef3c7',
    'fail_fg': '#dc2626',
    'fail_bg': '#fee2e2',
    'fail_hover': '#b91c1c',
    'text': '#142136',
    'text_secondary': '#475569',
    'text_muted': '#64748b',
    'console_bg': '#0d1626',
    'console_fg': '#d8e5f7',
    'console_ts': '#7dd3fc',
    'console_ok': '#4ade80',
    'console_warn': '#fbbf24',
    'console_err': '#f87171',
    'err_bg': '#fff7ed',
    'err_fg': '#9a3412',
    'grid': '#e2e8f0',
}

DEFAULT_UI_SETTINGS: dict[str, Any] = {
    'ui_font': 'auto',
    'mono_font': 'auto',
    'scale': 100,
    'kpi_boost': 0,
    'density': 'standard',
}

SCALE_MIN = 80
SCALE_MAX = 140
SCALE_PRESETS = (85, 95, 100, 110, 120, 135)

DENSITY_LABELS = {
    'compact': '紧凑',
    'standard': '标准',
    'comfortable': '宽松',
}

KPI_BOOST_OPTIONS = [
    (0, '标准'),
    (2, '醒目 (+2pt)'),
    (4, '大屏 (+4pt)'),
]

BASIC_SPEC_ITEMS = [
    ('I/O 模式', '顺序写→读→校'),
    ('块大小', '1 MiB (1024K)'),
    ('队列/并发', 'QD1 · 单任务'),
    ('引擎/直通', 'psync · O_DIRECT'),
    ('落盘/缓冲', 'end_fsync · 随机'),
    ('校验算法', 'CRC32C (致命)'),
]

PREFERRED_UI_FONTS_LINUX = [
    'Noto Sans CJK SC',
    'Noto Sans CJK',
    'Source Han Sans CN',
    'WenQuanYi Micro Hei',
    'WenQuanYi Zen Hei',
    'Ubuntu',
    'DejaVu Sans',
    'Liberation Sans',
    'Sans',
]

PREFERRED_UI_FONTS_WIN = [
    'Microsoft YaHei UI',
    'Microsoft YaHei',
    'SimHei',
    'Segoe UI',
    'Arial',
]

PREFERRED_MONO_FONTS_LINUX = [
    'JetBrains Mono',
    'Ubuntu Mono',
    'DejaVu Sans Mono',
    'Noto Sans Mono',
    'Liberation Mono',
    'Monospace',
]

PREFERRED_MONO_FONTS_WIN = [
    'Cascadia Mono',
    'Consolas',
    'DejaVu Sans Mono',
    'Courier New',
]


def clamp_scale(value: Any) -> int:
    try:
        num = int(round(float(value)))
    except (ValueError, TypeError):
        return DEFAULT_UI_SETTINGS['scale']
    return max(SCALE_MIN, min(SCALE_MAX, num))


def normalize_ui_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_UI_SETTINGS)
    if isinstance(raw, dict):
        if isinstance(raw.get('ui_font'), str) and raw['ui_font'].strip():
            merged['ui_font'] = raw['ui_font'].strip()
        if isinstance(raw.get('mono_font'), str) and raw['mono_font'].strip():
            merged['mono_font'] = raw['mono_font'].strip()
        merged['scale'] = clamp_scale(raw.get('scale', merged['scale']))
        try:
            boost = int(raw.get('kpi_boost', 0))
            merged['kpi_boost'] = boost if boost in (0, 2, 4) else 0
        except (ValueError, TypeError):
            merged['kpi_boost'] = 0
        density = raw.get('density')
        if density in DENSITY_LABELS:
            merged['density'] = density
    return merged


def load_ui_settings(path: Path) -> dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding='utf-8'))
            return normalize_ui_settings(data)
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return dict(DEFAULT_UI_SETTINGS)


def save_ui_settings(path: Path, settings: dict[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(normalize_ui_settings(settings), ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        return True
    except OSError:
        return False


def format_bytes_iec(num_bytes: float | int | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return '—'
    val = float(num_bytes)
    if val >= 2**40:
        return f'{val / 2**40:.2f} TiB'
    if val >= 2**30:
        return f'{val / 2**30:.2f} GiB'
    if val >= 2**20:
        return f'{val / 2**20:.1f} MiB'
    if val >= 2**10:
        return f'{val / 2**10:.1f} KiB'
    return f'{int(val)} B'


def compute_test_plan(
    size_text: str,
    unit: str,
    rounds_text: str,
    free_bytes: int | None = None,
    profile_id: str = 'seq_verify',
    custom_opts: dict[str, Any] | None = None,
    is_system_disk: bool = False,
) -> dict[str, Any]:
    """Calculate single-round, total I/O volume, and required free space for the chosen profile."""
    try:
        raw_size = float(size_text)
        count = int(rounds_text)
    except (ValueError, TypeError):
        return {
            'valid': False,
            'summary_text': '参数格式待修正（请输入正数大小与整数轮数）',
            'space_text': '—',
            'space_ok': None,
        }
    mult = 2**30 if unit == 'GiB' else 2**20
    single = int(raw_size * mult)
    if single < 2**20 or single % 2**20 != 0 or not (1 <= count <= 10000):
        return {
            'valid': False,
            'summary_text': '大小须为整 MiB（≥ 1 MiB），轮数 1–10000',
            'space_text': '—',
            'space_ok': None,
        }
    stages = build_stage_plan(profile_id, custom_opts=custom_opts, available_engines={'psync', 'io_uring', 'libaio'})
    seq_writes = sum(1 for s in stages if not s['time_based'] and s['direction'] == 'write')
    seq_reads = sum(1 for s in stages if not s['time_based'] and s['direction'] == 'read')
    rand_stages = [s for s in stages if s['time_based']]
    total_write = single * count * max(1, seq_writes)
    total_read = single * count * seq_reads
    if is_system_disk:
        required_free = max(single + 2 * 2**30, single * 2)
    else:
        required_free = single + max(256 * 2**20, single // 20)
    if rand_stages:
        rand_sec = sum(int(s.get('runtime') or 15) for s in rand_stages) * count
        summary_text = (
            f'单轮 {format_bytes_iec(single)} · {len(stages)}段/轮'
            f'（顺序 {format_bytes_iec(total_write + total_read)} + 随机约 {rand_sec}s）'
        )
    else:
        summary_text = (
            f'单轮 {format_bytes_iec(single)} · 写 {format_bytes_iec(total_write)} '
            f'/ 读校 {format_bytes_iec(total_read)}'
        )
    space_ok = None
    if free_bytes is not None and free_bytes >= 0:
        space_ok = free_bytes >= required_free
        tag = ('系统盘安全余量充足' if is_system_disk else '充足') if space_ok else ('超过系统盘安全上限' if is_system_disk else '空间不足')
        space_text = f'需 ≥ {format_bytes_iec(required_free)}（可用 {format_bytes_iec(free_bytes)} · {tag}）'
    else:
        reserve_note = '系统盘预留 ≥2GiB 且 ≤50%' if is_system_disk else '含预留缓冲'
        space_text = f'需 ≥ {format_bytes_iec(required_free)}（{reserve_note}）'
    return {
        'valid': True,
        'single_bytes': single,
        'rounds': count,
        'stage_count': len(stages),
        'total_write_bytes': total_write,
        'total_read_bytes': total_read,
        'required_free_bytes': required_free,
        'summary_text': summary_text,
        'space_text': space_text,
        'space_ok': space_ok,
    }


def detect_available_fonts(available_families: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Select best UI sans & monospace defaults and curated dropdown lists."""
    available_set = {f for f in available_families if f and not f.startswith('@')}
    is_win = sys.platform.startswith('win')
    ui_pref = PREFERRED_UI_FONTS_WIN + PREFERRED_UI_FONTS_LINUX if is_win else PREFERRED_UI_FONTS_LINUX + PREFERRED_UI_FONTS_WIN
    mono_pref = PREFERRED_MONO_FONTS_WIN + PREFERRED_MONO_FONTS_LINUX if is_win else PREFERRED_MONO_FONTS_LINUX + PREFERRED_MONO_FONTS_WIN

    def pick_default(prefs: list[str], fallback: str) -> str:
        for name in prefs:
            if name in available_set:
                return name
        return fallback

    default_ui = pick_default(ui_pref, 'Sans' if not is_win else 'Segoe UI')
    default_mono = pick_default(mono_pref, 'Monospace' if not is_win else 'Consolas')

    ui_choices: list[str] = []
    for name in ui_pref:
        if name in available_set and name not in ui_choices:
            ui_choices.append(name)
    for name in sorted(available_set):
        low = name.lower()
        if name not in ui_choices and any(
            k in low for k in ('noto', 'yahei', 'hei', 'song', 'pingfang', 'source han', 'ubuntu', 'segoe', 'dejavu sans', 'arial', 'inter', 'roboto')
        ) and 'mono' not in low:
            ui_choices.append(name)
    if default_ui not in ui_choices:
        ui_choices.insert(0, default_ui)

    mono_choices: list[str] = []
    for name in mono_pref:
        if name in available_set and name not in mono_choices:
            mono_choices.append(name)
    for name in sorted(available_set):
        low = name.lower()
        if name not in mono_choices and any(k in low for k in ('mono', 'consolas', 'courier', 'code', 'fixed', 'menlo')):
            mono_choices.append(name)
    if default_mono not in mono_choices:
        mono_choices.insert(0, default_mono)

    return {
        'default_ui': default_ui,
        'default_mono': default_mono,
        'ui_choices': ui_choices[:24],
        'mono_choices': mono_choices[:20],
    }


class TelemetryTracker:
    """Tracks live samples and completed round summaries for key-parameter display."""

    def __init__(self) -> None:
        self.reset()

    def reset(self, requested_rounds: int = 0) -> None:
        self.requested_rounds = requested_rounds
        self.samples: dict[str, list[dict[str, Any]]] = {'write': [], 'read': [], 'verify': []}
        self.results: dict[str, list[dict[str, Any]]] = {'write': [], 'read': [], 'verify': []}
        self.seq_results: dict[str, list[dict[str, Any]]] = {'write': [], 'read': []}
        self.rand_results: dict[str, list[dict[str, Any]]] = {'write': [], 'read': []}
        self.live_sample: dict[str, dict[str, Any] | None] = {'write': None, 'read': None, 'verify': None}
        self.verified_rounds = 0
        self.completed_bytes = 0
        self.active_mode: str | None = None
        self.active_bytes = 0

    def record_sample(self, round_num: int, mode: str, sample: dict[str, Any]) -> None:
        if mode not in self.samples:
            return
        item = dict(sample)
        item['round'] = round_num
        self.samples[mode].append(item)
        if len(self.samples[mode]) > 2000:
            self.samples[mode] = self.samples[mode][-2000:]
        self.live_sample[mode] = item
        self.active_mode = mode
        self.active_bytes = int(item.get('bytes', 0))

    def record_result(self, round_num: int, mode: str, data: dict[str, Any], is_random: bool = False) -> None:
        if mode not in self.results:
            return
        entry = dict(data)
        entry['round'] = round_num
        entry['is_random'] = is_random
        self.results[mode].append(entry)
        if mode in ('write', 'read'):
            (self.rand_results if is_random else self.seq_results)[mode].append(entry)
        self.completed_bytes += int(entry.get('bytes', 0))
        if self.active_mode == mode:
            self.active_mode = None
            self.active_bytes = 0
        if mode == 'verify':
            self.verified_rounds += 1

    def _speed_stats(self, mode: str) -> tuple[float | None, float | None, float | None]:
        sample_vals = [float(x['MiB/s']) for x in self.samples[mode] if x.get('MiB/s') is not None]
        seq_res = self.seq_results.get(mode, []) if mode in ('write', 'read') else self.results[mode]
        res_vals = [float(x['MiB/s']) for x in (seq_res or self.results[mode]) if x.get('MiB/s') is not None]
        pool = sample_vals if sample_vals else res_vals
        peak = max(pool) if pool else None
        low = min(pool) if pool else None
        avg = (sum(res_vals) / len(res_vals)) if res_vals else ((sum(sample_vals) / len(sample_vals)) if sample_vals else None)
        return peak, low, avg

    def _latest(self, mode: str) -> dict[str, Any] | None:
        return self.results[mode][-1] if self.results[mode] else None

    @staticmethod
    def _fmt(val: float | None, fmt: str = '{:.1f}') -> str:
        return fmt.format(val) if val is not None else '—'

    @staticmethod
    def _fmt_iops(val: float | None) -> str:
        if val is None:
            return '—'
        if val >= 10000:
            return f'{val / 1000:.1f}k'
        if val >= 1000:
            return f'{val / 1000:.2f}k'
        return f'{val:.0f}'

    def card_subtext(self, mode: str) -> str:
        latest = self._latest(mode)
        if mode == 'verify':
            max_round = max((int(x.get('round', 1)) for x in self.results['write']), default=0)
            total = self.requested_rounds or max(self.verified_rounds, max_round)
            if latest:
                return f"校验 {latest['MiB/s']:.1f} MiB/s · {self.verified_rounds}/{total or self.verified_rounds} 轮"
            if self.rand_results['write'] or self.rand_results['read']:
                rw = max((x.get('IOPS', 0) for x in self.rand_results['write']), default=None)
                rr = max((x.get('IOPS', 0) for x in self.rand_results['read']), default=None)
                return f"4K IOPS 写 {self._fmt_iops(rw)} / 读 {self._fmt_iops(rr)}"
            live = self.live_sample.get('verify')
            if live:
                return f"校验 {live['MiB/s']:.1f} MiB/s · {live.get('bytes', 0)/2**20:.0f} MiB"
            return 'CRC32C · 全文件逐块校验'
        if latest:
            mb_s = mib_to_mb(float(latest.get('MiB/s', 0)))
            iops_s = self._fmt_iops(latest.get('IOPS'))
            return f"{mb_s:.0f} MB/s · IOPS {iops_s} · {latest.get('mean_latency_ms', 0):.2f}ms"
        live = self.live_sample.get(mode)
        if live:
            peak, low, _ = self._speed_stats(mode)
            return f"已传 {live.get('bytes', 0)/2**20:.0f} MiB · 峰/低 {self._fmt(peak)}/{self._fmt(low)}"
        return 'O_DIRECT · 随机不可压缩缓冲'

    def summary_fields(self) -> dict[str, str]:
        w_peak, w_low, w_avg = self._speed_stats('write')
        r_peak, r_low, r_avg = self._speed_stats('read')
        w_res = self._latest('write')
        r_res = self._latest('read')

        def pair(a: float | None, b: float | None, fmt: str = '{:.1f}', unit: str = '') -> str:
            if a is None and b is None:
                return '—'
            suffix = f' {unit}' if unit else ''
            return f'{self._fmt(a, fmt)}/{self._fmt(b, fmt)}{suffix}'

        w_p99 = w_res.get('p99_latency_ms') if w_res else None
        r_p99 = r_res.get('p99_latency_ms') if r_res else None
        w_max = w_res.get('max_latency_ms') if w_res else None
        r_max = r_res.get('max_latency_ms') if r_res else None
        w_lat = w_res.get('mean_latency_ms') if w_res else None
        r_lat = r_res.get('mean_latency_ms') if r_res else None
        w_iops = w_res.get('IOPS') if w_res else None
        r_iops = r_res.get('IOPS') if r_res else None

        stab = analyze_samples(self.samples['write'])
        if stab['cv_pct'] is not None and stab['count'] >= 2:
            stab_str = f"CV {stab['cv_pct']:.1f}% · {stab['verdict']}"
        elif stab['count'] == 1:
            stab_str = '1点 (短测试)'
        else:
            stab_str = '—'

        if self.rand_results['write'] or self.rand_results['read']:
            rw_iops = max((float(x.get('IOPS', 0)) for x in self.rand_results['write']), default=None)
            rr_iops = max((float(x.get('IOPS', 0)) for x in self.rand_results['read']), default=None)
            rand_or_mb = f'4K {self._fmt_iops(rw_iops)}/{self._fmt_iops(rr_iops)} IOPS'
        elif w_avg is not None or r_avg is not None:
            w_mb = mib_to_mb(w_avg) if w_avg is not None else None
            r_mb = mib_to_mb(r_avg) if r_avg is not None else None
            rand_or_mb = pair(w_mb, r_mb, '{:.0f}', 'MB/s')
        else:
            rand_or_mb = '—'

        total_bytes = self.completed_bytes + self.active_bytes
        return {
            'write_peak_low': pair(w_peak, w_low, '{:.1f}', 'MiB/s'),
            'read_peak_low': pair(r_peak, r_low, '{:.1f}', 'MiB/s'),
            'avg_wr': pair(w_avg, r_avg, '{:.1f}', 'MiB/s'),
            'stability_write': stab_str,
            'rand_or_mb': rand_or_mb,
            'iops_wr': pair(w_iops, r_iops, '{:.1f}'),
            'lat_mean_wr': pair(w_lat, r_lat, '{:.2f}', 'ms'),
            'lat_p99_wr': pair(w_p99, r_p99, '{:.2f}', 'ms'),
            'lat_max_wr': pair(w_max, r_max, '{:.2f}', 'ms'),
            'total_io': format_bytes_iec(total_bytes) if total_bytes > 0 else '0 MiB',
        }


class FontManager:
    """Manages named Tk fonts and live-applies family/size/density across the app."""

    BASE_SPECS: dict[str, tuple[str, float, str, bool]] = {
        # key: (kind 'ui'|'mono', base_pt, weight, uses_kpi_boost)
        'title': ('ui', 13.5, 'bold', False),
        'subtitle': ('ui', 8.5, 'normal', False),
        'section': ('ui', 10.0, 'bold', False),
        'badge': ('ui', 8.5, 'bold', False),
        'body': ('ui', 9.5, 'normal', False),
        'body_bold': ('ui', 9.5, 'bold', False),
        'small': ('ui', 8.5, 'normal', False),
        'status': ('ui', 10.0, 'bold', False),
        'mono': ('mono', 9.5, 'normal', False),
        'mono_bold': ('mono', 9.5, 'bold', False),
        'mono_small': ('mono', 8.5, 'normal', False),
        'kpi': ('mono', 15.5, 'bold', True),
        'kpi_title': ('ui', 9.5, 'bold', False),
        'log': ('mono', 9.5, 'normal', False),
        'table': ('ui', 9.5, 'normal', False),
        'table_head': ('ui', 9.5, 'bold', False),
        'progress': ('mono', 10.0, 'bold', False),
    }

    def __init__(self, root: Any, style: Any, settings: dict[str, Any]) -> None:
        import tkinter.font as tkfont

        self.root = root
        self.style = style
        all_families = list(tkfont.families(root))
        self._available_set = set(all_families)
        self.detected = detect_available_fonts(all_families)
        self.settings = normalize_ui_settings(settings)
        self.fonts: dict[str, Any] = {}
        self._listeners: list[Callable[[], None]] = []

        ui_fam, mono_fam = self.resolved_families()
        for key, (kind, base, weight, boost) in self.BASE_SPECS.items():
            fam = ui_fam if kind == 'ui' else mono_fam
            size = self._calc_size(base, boost)
            self.fonts[key] = tkfont.Font(root=root, family=fam, size=size, weight=weight)

    def resolved_families(self) -> tuple[str, str]:
        ui = self.settings['ui_font']
        mono = self.settings['mono_font']
        ui_valid = ui not in ('', 'auto') and (not self._available_set or ui in self._available_set)
        mono_valid = mono not in ('', 'auto') and (not self._available_set or mono in self._available_set)
        ui_fam = ui if ui_valid else self.detected['default_ui']
        mono_fam = mono if mono_valid else self.detected['default_mono']
        return ui_fam, mono_fam

    def _calc_size(self, base: float, uses_boost: bool = False) -> int:
        scale = self.settings['scale'] / 100.0
        extra = self.settings['kpi_boost'] if uses_boost else 0
        return max(7, int(round(base * scale)) + extra)

    def add_listener(self, fn: Callable[[], None]) -> None:
        self._listeners.append(fn)

    def row_height(self) -> int:
        base_size = self.fonts['table'].cget('size')
        density = self.settings.get('density', 'standard')
        factor = {'compact': 2.05, 'standard': 2.3, 'comfortable': 2.8}.get(density, 2.3)
        floor = {'compact': 20, 'standard': 23, 'comfortable': 28}.get(density, 23)
        return max(floor, int(round(base_size * factor)))

    def apply(self, new_settings: dict[str, Any] | None = None) -> dict[str, Any]:
        if new_settings is not None:
            self.settings = normalize_ui_settings(new_settings)
        ui_fam, mono_fam = self.resolved_families()
        for key, (kind, base, weight, boost) in self.BASE_SPECS.items():
            fam = ui_fam if kind == 'ui' else mono_fam
            self.fonts[key].configure(family=fam, size=self._calc_size(base, boost), weight=weight)

        self.apply_ttk_styles()
        for listener in self._listeners:
            try:
                listener()
            except Exception:
                pass
        return dict(self.settings)

    def apply_ttk_styles(self) -> None:
        s = self.style
        p = PALETTE
        f = self.fonts
        pad_y = {'compact': 4, 'standard': 6, 'comfortable': 8}.get(self.settings['density'], 6)
        pad_x = {'compact': 9, 'standard': 12, 'comfortable': 14}.get(self.settings['density'], 12)

        s.configure('.', font=f['body'], background=p['bg'], foreground=p['text'])
        s.configure('TFrame', background=p['bg'])
        s.configure('Card.TFrame', background=p['surface'])
        s.configure('SubCard.TFrame', background=p['surface_alt'])
        s.configure('Header.TFrame', background=p['header_bg'])

        s.configure('TLabel', font=f['body'], background=p['bg'], foreground=p['text'])
        s.configure('Card.TLabel', font=f['body'], background=p['surface'], foreground=p['text'])
        s.configure('CardBold.TLabel', font=f['body_bold'], background=p['surface'], foreground=p['text'])
        s.configure('CardMuted.TLabel', font=f['small'], background=p['surface'], foreground=p['text_muted'])
        s.configure('CardMono.TLabel', font=f['mono'], background=p['surface'], foreground=p['text'])
        s.configure('CardMonoBold.TLabel', font=f['mono_bold'], background=p['surface'], foreground=p['text'])
        s.configure('Sub.TLabel', font=f['small'], background=p['surface_alt'], foreground=p['text_muted'])
        s.configure('SubVal.TLabel', font=f['mono_bold'], background=p['surface_alt'], foreground=p['text'])
        s.configure('Section.TLabel', font=f['section'], background=p['surface'], foreground=p['text'])

        s.configure('TEntry', font=f['mono'], fieldbackground='white', foreground=p['text'], padding=(5, 4))
        s.configure('TCombobox', font=f['body'], fieldbackground='white', foreground=p['text'], padding=(5, 4))
        s.map('TCombobox', fieldbackground=[('readonly', 'white'), ('disabled', '#f1f5f9')])
        s.configure('TRadiobutton', font=f['small'], background=p['surface'], foreground=p['text'])
        s.map('TRadiobutton', background=[('active', p['surface'])])
        s.configure('TCheckbutton', font=f['small'], background=p['surface'], foreground=p['text'])
        s.map('TCheckbutton', background=[('active', p['surface'])])

        s.configure(
            'TButton',
            font=f['body'],
            padding=(pad_x, pad_y),
            background='#f8fafc',
            foreground=p['text'],
            bordercolor=p['border_strong'],
            lightcolor='#ffffff',
            darkcolor=p['border'],
        )
        s.map(
            'TButton',
            background=[('active', '#e8eff8'), ('disabled', '#f1f5f9')],
            foreground=[('disabled', '#94a3b8')],
        )

        s.configure(
            'Compact.TButton',
            font=f['small'],
            padding=(8, max(3, pad_y - 2)),
            background='#f8fafc',
            foreground=p['text'],
            bordercolor=p['border_strong'],
        )
        s.map(
            'Compact.TButton',
            background=[('active', '#e2ebf7'), ('disabled', '#f1f5f9')],
            foreground=[('disabled', '#94a3b8')],
        )

        s.configure(
            'Preset.TButton',
            font=f['mono_small'],
            padding=(5, max(2, pad_y - 3)),
            background=p['surface_alt'],
            foreground=p['accent_text'],
            bordercolor=p['border'],
        )
        s.map(
            'Preset.TButton',
            background=[('active', p['accent_soft']), ('disabled', '#f1f5f9')],
            foreground=[('disabled', '#94a3b8')],
        )

        s.configure(
            'Primary.TButton',
            font=f['body_bold'],
            padding=(pad_x + 2, max(4, pad_y - 1)),
            background=p['accent'],
            foreground='white',
            bordercolor=p['accent_hover'],
            lightcolor=p['accent'],
            darkcolor=p['accent_hover'],
        )
        s.map(
            'Primary.TButton',
            background=[('active', p['accent_hover']), ('disabled', '#94a3b8')],
            bordercolor=[('disabled', '#cbd5e1')],
            foreground=[('disabled', '#e2e8f0')],
        )

        s.configure(
            'Danger.TButton',
            font=f['body_bold'],
            padding=(pad_x, max(4, pad_y - 1)),
            background=p['fail_fg'],
            foreground='white',
            bordercolor=p['fail_hover'],
            lightcolor=p['fail_fg'],
            darkcolor=p['fail_hover'],
        )
        s.map(
            'Danger.TButton',
            background=[('active', p['fail_hover']), ('disabled', '#f1f5f9')],
            bordercolor=[('disabled', '#cbd5e1')],
            lightcolor=[('disabled', '#f1f5f9')],
            darkcolor=[('disabled', '#cbd5e1')],
            foreground=[('disabled', '#94a3b8')],
        )

        s.configure(
            'Header.TButton',
            font=f['small'],
            padding=(8, 4),
            background=p['header_surface'],
            foreground=p['header_fg'],
            bordercolor=p['header_border'],
            lightcolor=p['header_surface'],
            darkcolor=p['header_border'],
        )
        s.map(
            'Header.TButton',
            background=[('active', p['header_hover']), ('disabled', '#162235')],
            foreground=[('disabled', '#64748b')],
        )

        s.configure(
            'Treeview',
            font=f['table'],
            rowheight=self.row_height(),
            background='white',
            fieldbackground='white',
            foreground=p['text'],
            bordercolor=p['border'],
        )
        s.map(
            'Treeview',
            background=[('selected', '#dbeafe')],
            foreground=[('selected', '#0f172a')],
        )
        s.configure(
            'Treeview.Heading',
            font=f['table_head'],
            padding=(6, max(4, pad_y - 1)),
            background='#f1f5f9',
            foreground='#1e293b',
            bordercolor=p['border'],
        )
        s.map('Treeview.Heading', background=[('active', '#e2e8f0')])

        s.configure('TNotebook', background=p['bg'], borderwidth=0, tabmargins=(2, 4, 2, 0))
        s.configure(
            'TNotebook.Tab',
            font=f['body_bold'],
            padding=(12, max(5, pad_y)),
            background='#dde5f0',
            foreground=p['text_secondary'],
        )
        s.map(
            'TNotebook.Tab',
            background=[('selected', p['surface']), ('active', '#e8eff8')],
            foreground=[('selected', p['accent_text'])],
        )


class ThroughputChart:
    """Zero-dependency real-time & historical throughput oscilloscope chart on tk.Canvas."""

    SERIES_META = [
        ('write', '顺序写入', PALETTE['write']),
        ('read', '顺序读取', PALETTE['read']),
        ('verify', '完整性校验', PALETTE['verify']),
    ]

    def __init__(self, parent: Any, font_manager: FontManager) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.fm = font_manager
        self.series: dict[str, list[dict[str, Any]]] = {'write': [], 'read': [], 'verify': []}
        self.filter_var = tk.StringVar(value='all')

        self.frame = tk.Frame(parent, bg=PALETTE['surface'])
        toolbar = tk.Frame(self.frame, bg=PALETTE['surface'])
        toolbar.pack(fill='x', padx=8, pady=(6, 4))

        self.stats_var = tk.StringVar(value='暂无采样数据 · 开始测试或加载历史报告后绘制区间速率趋势')
        tk.Label(
            toolbar,
            textvariable=self.stats_var,
            font=font_manager.fonts['mono_small'],
            bg=PALETTE['surface'],
            fg=PALETTE['text_secondary'],
            anchor='w',
        ).pack(side='left', fill='x', expand=True)

        filt = tk.Frame(toolbar, bg=PALETTE['surface'])
        filt.pack(side='right')
        for code, label in [('all', '全部'), ('write', '写入'), ('read', '读取'), ('verify', '校验')]:
            rb = ttk.Radiobutton(
                filt,
                text=label,
                value=code,
                variable=self.filter_var,
                command=self.redraw,
            )
            rb.pack(side='left', padx=(6, 0))

        self.canvas = tk.Canvas(
            self.frame,
            bg='#fbfdff',
            highlightthickness=1,
            highlightbackground=PALETTE['border'],
            height=170,
        )
        self.canvas.pack(fill='both', expand=True, padx=8, pady=(0, 6))
        self.canvas.bind('<Configure>', lambda _e: self.redraw())
        font_manager.add_listener(self.redraw)

    def clear(self) -> None:
        for k in self.series:
            self.series[k] = []
        self.stats_var.set('暂无采样数据 · 开始测试或加载历史报告后绘制区间速率趋势')
        self.redraw()

    def add_sample(self, round_num: int, mode: str, sample: dict[str, Any]) -> None:
        if mode not in self.series:
            return
        self.series[mode].append(
            {
                'round': round_num,
                'seconds': float(sample.get('seconds', 0.0)),
                'MiB/s': float(sample.get('MiB/s', 0.0)),
            }
        )
        if len(self.series[mode]) > 1500:
            self.series[mode] = self.series[mode][-1500:]
        self.redraw()

    def _active_modes(self) -> list[tuple[str, str, str]]:
        chosen = self.filter_var.get()
        if chosen == 'all':
            return list(self.SERIES_META)
        return [item for item in self.SERIES_META if item[0] == chosen]

    def redraw(self) -> None:
        c = self.canvas
        c.delete('all')
        w = max(320, c.winfo_width())
        h = max(130, c.winfo_height())

        modes = self._active_modes()
        all_pts = [pt for key, _, _ in modes for pt in self.series[key]]

        left = 68
        right = 18
        top = 24
        bottom = 28
        plot_w = max(60, w - left - right)
        plot_h = max(40, h - top - bottom)

        # Plot frame
        c.create_rectangle(left, top, left + plot_w, top + plot_h, fill='#ffffff', outline=PALETTE['border'])

        # Legend at top right
        lx = left + plot_w
        for key, title, color in reversed(modes):
            count = len(self.series[key])
            txt = f'{title} ({count})'
            tid = c.create_text(
                lx,
                11,
                text=txt,
                anchor='e',
                font=self.fm.fonts['small'],
                fill=PALETTE['text_secondary'],
            )
            bbox = c.bbox(tid)
            dot_x = (bbox[0] - 10) if bbox else (lx - 60)
            c.create_line(dot_x - 10, 11, dot_x + 2, 11, fill=color, width=3)
            lx = dot_x - 20

        if not all_pts:
            c.create_text(
                left + plot_w / 2,
                top + plot_h / 2,
                text='暂无吞吐量时间序列采样（测试中约每秒刷新一次，或加载历史报告查看）',
                font=self.fm.fonts['body'],
                fill=PALETTE['text_muted'],
            )
            return

        vals = [p['MiB/s'] for p in all_pts]
        peak = max(vals)
        low = min(vals)
        avg = sum(vals) / len(vals)
        self.stats_var.set(
            f'样本 {len(all_pts)} 点  |  峰值 {peak:.2f} MiB/s  |  均值 {avg:.2f} MiB/s  |  最低 {low:.2f} MiB/s'
        )

        # Compute nice Y max
        raw_max = max(peak * 1.15, 10.0)
        magnitude = 10 ** math.floor(math.log10(raw_max))
        nice_steps = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0)
        y_max = next((s * magnitude for s in nice_steps if s * magnitude >= raw_max), raw_max)

        # Horizontal gridlines & Y ticks
        ticks = 4
        for i in range(ticks + 1):
            frac = i / ticks
            y = top + plot_h - frac * plot_h
            val = y_max * frac
            if 0 < i < ticks:
                c.create_line(left + 1, y, left + plot_w - 1, y, fill=PALETTE['grid'], dash=(3, 3))
            c.create_text(
                left - 8,
                y,
                text=f'{val:.0f}' if y_max >= 20 else f'{val:.1f}',
                anchor='e',
                font=self.fm.fonts['mono_small'],
                fill=PALETTE['text_muted'],
            )
        c.create_text(
            left - 8,
            11,
            text='MiB/s',
            anchor='e',
            font=self.fm.fonts['mono_small'],
            fill=PALETTE['text_secondary'],
        )

        # X range based on sample index (keeps multi-round sequential samples readable without overlap)
        max_len = max((len(self.series[key]) for key, _, _ in modes), default=1)
        max_sec = max((p['seconds'] for p in all_pts), default=1.0)
        if max_len <= 1:
            tick_indices = [0]
        elif max_len <= 10:
            tick_indices = list(range(max_len))
        else:
            steps = 6
            tick_indices = sorted({int(round(i * (max_len - 1) / steps)) for i in range(steps + 1)})
        for idx in tick_indices:
            frac = 0.5 if max_len <= 1 else idx / max(1, max_len - 1)
            x = left + frac * plot_w
            if 0 < frac < 1:
                c.create_line(x, top + 1, x, top + plot_h - 1, fill='#f1f5f9')
            lbl = f'#{idx + 1}' if max_len > 1 else f'{max_sec:.1f}s'
            c.create_text(
                x,
                top + plot_h + 13,
                text=lbl,
                anchor='center',
                font=self.fm.fonts['mono_small'],
                fill=PALETTE['text_muted'],
            )
        if max_len > 1:
            c.create_text(
                left - 8,
                top + plot_h + 13,
                text='采样点',
                anchor='e',
                font=self.fm.fonts['small'],
                fill=PALETTE['text_muted'],
            )

        # Draw each series
        for key, _title, color in modes:
            pts = self.series[key]
            if not pts:
                continue
            coords: list[float] = []
            n = len(pts)
            for idx, pt in enumerate(pts):
                x = left + (plot_w / 2 if n == 1 else (idx / max(1, max_len - 1)) * plot_w)
                y = top + plot_h - max(0.0, min(1.0, pt['MiB/s'] / y_max)) * plot_h
                coords.extend([x, y])
            if n >= 2:
                c.create_line(*coords, fill=color, width=2.2, smooth=False)
            else:
                x0, y0 = coords[0], coords[1]
                c.create_line(left + 4, y0, left + plot_w - 4, y0, fill=color, width=1.5, dash=(4, 4))
            # Markers (thin out when dense)
            step = max(1, n // 45)
            for idx in range(0, n, step):
                px, py = coords[idx * 2], coords[idx * 2 + 1]
                c.create_oval(px - 2.8, py - 2.8, px + 2.8, py + 2.8, fill=color, outline='white', width=1)
            # Always highlight last point
            lx_pt, ly_pt = coords[-2], coords[-1]
            c.create_oval(lx_pt - 3.6, ly_pt - 3.6, lx_pt + 3.6, ly_pt + 3.6, fill=color, outline='white', width=1.5)


def open_font_settings_dialog(
    root: Any,
    font_manager: FontManager,
    on_apply: Callable[[dict[str, Any]], None],
) -> None:
    """Modal dialog for granular font family, scaling, KPI emphasis, and density adjustment."""
    import tkinter as tk
    from tkinter import ttk

    dlg = tk.Toplevel(root)
    dlg.title('字体与界面显示设置')
    dlg.configure(bg=PALETTE['bg'])
    dlg.transient(root)
    dlg.grab_set()
    dlg.resizable(False, False)

    initial = dict(font_manager.settings)
    ui_options = ['auto (推荐: ' + font_manager.detected['default_ui'] + ')'] + font_manager.detected['ui_choices']
    mono_options = ['auto (推荐: ' + font_manager.detected['default_mono'] + ')'] + font_manager.detected['mono_choices']

    def ui_to_display(val: str) -> str:
        return ui_options[0] if val in ('', 'auto') else (val if val in ui_options else ui_options[0])

    def mono_to_display(val: str) -> str:
        return mono_options[0] if val in ('', 'auto') else (val if val in mono_options else mono_options[0])

    def display_to_raw(val: str) -> str:
        return 'auto' if val.startswith('auto ') else val

    ui_var = tk.StringVar(value=ui_to_display(initial['ui_font']))
    mono_var = tk.StringVar(value=mono_to_display(initial['mono_font']))
    scale_var = tk.IntVar(value=initial['scale'])
    boost_var = tk.IntVar(value=initial['kpi_boost'])
    density_var = tk.StringVar(value=initial['density'])

    body = tk.Frame(dlg, bg=PALETTE['surface'], bd=0, highlightthickness=1, highlightbackground=PALETTE['border'])
    body.pack(fill='both', expand=True, padx=14, pady=14)
    inner = tk.Frame(body, bg=PALETTE['surface'], padx=16, pady=14)
    inner.pack(fill='both', expand=True)

    tk.Label(
        inner,
        text='字体格式与显示比例调节',
        font=font_manager.fonts['section'],
        bg=PALETTE['surface'],
        fg=PALETTE['text'],
    ).grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 10))

    def collect() -> dict[str, Any]:
        return normalize_ui_settings(
            {
                'ui_font': display_to_raw(ui_var.get()),
                'mono_font': display_to_raw(mono_var.get()),
                'scale': scale_var.get(),
                'kpi_boost': boost_var.get(),
                'density': density_var.get(),
            }
        )

    # Row 1: UI font
    tk.Label(inner, text='界面正文字体', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(
        row=1, column=0, sticky='w', pady=5, padx=(0, 14)
    )
    ui_combo = ttk.Combobox(inner, textvariable=ui_var, values=ui_options, state='readonly', width=28)
    ui_combo.grid(row=1, column=1, sticky='ew', pady=5)

    # Row 2: Mono font
    tk.Label(inner, text='数值 / 日志等宽字体', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(
        row=2, column=0, sticky='w', pady=5, padx=(0, 14)
    )
    mono_combo = ttk.Combobox(inner, textvariable=mono_var, values=mono_options, state='readonly', width=28)
    mono_combo.grid(row=2, column=1, sticky='ew', pady=5)

    # Row 3: Global scale
    scale_label_var = tk.StringVar(value=f'{scale_var.get()}%')
    tk.Label(inner, text='全局字号缩放', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(
        row=3, column=0, sticky='w', pady=5, padx=(0, 14)
    )
    scale_box = tk.Frame(inner, bg=PALETTE['surface'])
    scale_box.grid(row=3, column=1, sticky='ew', pady=5)

    def on_scale_move(val: str) -> None:
        snapped = int(round(float(val) / 5.0) * 5)
        scale_var.set(snapped)
        scale_label_var.set(f'{snapped}%')
        update_preview()

    tk.Scale(
        scale_box,
        from_=SCALE_MIN,
        to=SCALE_MAX,
        orient='horizontal',
        resolution=5,
        showvalue=False,
        variable=scale_var,
        command=on_scale_move,
        bg=PALETTE['surface'],
        highlightthickness=0,
        length=180,
    ).pack(side='left', fill='x', expand=True)
    tk.Label(
        scale_box,
        textvariable=scale_label_var,
        font=font_manager.fonts['mono_bold'],
        bg=PALETTE['accent_soft'],
        fg=PALETTE['accent_text'],
        padx=8,
        pady=2,
        width=5,
    ).pack(side='right', padx=(8, 0))

    # Row 4: Scale quick presets
    preset_row = tk.Frame(inner, bg=PALETTE['surface'])
    preset_row.grid(row=4, column=1, sticky='w', pady=(0, 6))

    def set_scale(val: int) -> None:
        scale_var.set(val)
        scale_label_var.set(f'{val}%')
        update_preview()

    for pct in (85, 100, 115, 130):
        ttk.Button(preset_row, text=f'{pct}%', style='Preset.TButton', command=lambda v=pct: set_scale(v)).pack(
            side='left', padx=(0, 4)
        )

    # Row 5: KPI emphasis
    tk.Label(inner, text='重要指标字号强调', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(
        row=5, column=0, sticky='w', pady=5, padx=(0, 14)
    )
    boost_row = tk.Frame(inner, bg=PALETTE['surface'])
    boost_row.grid(row=5, column=1, sticky='w', pady=5)
    for bval, blabel in KPI_BOOST_OPTIONS:
        ttk.Radiobutton(boost_row, text=blabel, value=bval, variable=boost_var, command=lambda: update_preview()).pack(
            side='left', padx=(0, 10)
        )

    # Row 6: Density
    tk.Label(inner, text='表格行距密度', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(
        row=6, column=0, sticky='w', pady=5, padx=(0, 14)
    )
    dens_row = tk.Frame(inner, bg=PALETTE['surface'])
    dens_row.grid(row=6, column=1, sticky='w', pady=5)
    for dkey, dlabel in DENSITY_LABELS.items():
        ttk.Radiobutton(dens_row, text=dlabel, value=dkey, variable=density_var).pack(side='left', padx=(0, 12))

    # Live Preview
    preview = tk.Frame(inner, bg=PALETTE['surface_alt'], bd=0, highlightthickness=1, highlightbackground=PALETTE['border'], padx=12, pady=10)
    preview.grid(row=7, column=0, columnspan=2, sticky='ew', pady=(10, 12))
    prev_title = tk.Label(preview, text='实时预览 · 顺序写入速率 (SEQ WRITE)', bg=PALETTE['surface_alt'], fg=PALETTE['text_secondary'], anchor='w')
    prev_title.pack(fill='x')
    prev_kpi = tk.Label(preview, text='680.85 MiB/s', bg=PALETTE['surface_alt'], fg=PALETTE['write'], anchor='w')
    prev_kpi.pack(fill='x', pady=(2, 2))
    prev_sub = tk.Label(preview, text='1 MiB · QD1 · O_DIRECT · IOPS 680.9 · P99 2.45 ms', bg=PALETTE['surface_alt'], fg=PALETTE['text_muted'], anchor='w')
    prev_sub.pack(fill='x')

    def update_preview(*_args: Any) -> None:
        cfg = collect()
        uf = font_manager.detected['default_ui'] if cfg['ui_font'] == 'auto' else cfg['ui_font']
        mf = font_manager.detected['default_mono'] if cfg['mono_font'] == 'auto' else cfg['mono_font']
        sc = cfg['scale'] / 100.0
        prev_title.configure(font=(uf, max(8, int(round(9.5 * sc))), 'bold'))
        prev_kpi.configure(font=(mf, max(11, int(round(15.5 * sc)) + cfg['kpi_boost']), 'bold'))
        prev_sub.configure(font=(mf, max(7, int(round(8.5 * sc)))))

    ui_combo.bind('<<ComboboxSelected>>', update_preview)
    mono_combo.bind('<<ComboboxSelected>>', update_preview)
    update_preview()

    # Buttons
    btn_row = tk.Frame(inner, bg=PALETTE['surface'])
    btn_row.grid(row=8, column=0, columnspan=2, sticky='ew')

    def do_reset() -> None:
        ui_var.set(ui_options[0])
        mono_var.set(mono_options[0])
        scale_var.set(DEFAULT_UI_SETTINGS['scale'])
        scale_label_var.set(f"{DEFAULT_UI_SETTINGS['scale']}%")
        boost_var.set(DEFAULT_UI_SETTINGS['kpi_boost'])
        density_var.set(DEFAULT_UI_SETTINGS['density'])
        update_preview()
        on_apply(collect())

    def do_apply() -> None:
        on_apply(collect())

    def do_ok() -> None:
        on_apply(collect())
        dlg.destroy()

    def do_cancel() -> None:
        on_apply(initial)
        dlg.destroy()

    ttk.Button(btn_row, text='恢复默认', command=do_reset).pack(side='left')
    ttk.Button(btn_row, text='确定', style='Primary.TButton', command=do_ok).pack(side='right', padx=(6, 0))
    ttk.Button(btn_row, text='应用', command=do_apply).pack(side='right', padx=(6, 0))
    ttk.Button(btn_row, text='取消', command=do_cancel).pack(side='right')

    dlg.protocol('WM_DELETE_WINDOW', do_cancel)
    dlg.update_idletasks()
    px = root.winfo_rootx() + max(20, (root.winfo_width() - dlg.winfo_width()) // 2)
    py = root.winfo_rooty() + max(20, (root.winfo_height() - dlg.winfo_height()) // 2)
    dlg.geometry(f'+{px}+{py}')


def open_custom_profile_dialog(
    root: Any,
    font_manager: FontManager,
    current_opts: dict[str, Any],
    available_engines: set[str],
    on_apply: Callable[[dict[str, Any]], None],
) -> None:
    """Modal dialog for configuring custom benchmark parameters (BS, QD, jobs, engine, runtime, verify)."""
    import tkinter as tk
    from tkinter import ttk

    dlg = tk.Toplevel(root)
    dlg.title('自定义测试口径与参数')
    dlg.configure(bg=PALETTE['bg'])
    dlg.transient(root)
    dlg.grab_set()
    dlg.resizable(False, False)

    opts = normalize_custom_options(current_opts)
    body = tk.Frame(dlg, bg=PALETTE['surface'], bd=0, highlightthickness=1, highlightbackground=PALETTE['border'])
    body.pack(fill='both', expand=True, padx=14, pady=14)
    inner = tk.Frame(body, bg=PALETTE['surface'], padx=16, pady=14)
    inner.pack(fill='both', expand=True)

    tk.Label(
        inner,
        text='自定义 fio 测试口径（强制 O_DIRECT + end_fsync）',
        font=font_manager.fonts['section'],
        bg=PALETTE['surface'],
        fg=PALETTE['text'],
    ).grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 10))

    pat_map = [('seq', '顺序读写 (SEQ)'), ('rand', '随机读写 (RND)'), ('randrw70', '70/30 混合随机 (SNIA)')]
    pat_var = tk.StringVar(value=opts['pattern'])
    bs_var = tk.StringVar(value=opts['bs'])
    qd_var = tk.StringVar(value=str(opts['iodepth']))
    jobs_var = tk.StringVar(value=str(opts['numjobs']))
    eng_var = tk.StringVar(value=opts['ioengine'])
    rt_var = tk.StringVar(value=str(opts['runtime']))
    ver_var = tk.BooleanVar(value=bool(opts['do_verify']))

    # Row 1: Pattern
    tk.Label(inner, text='访问模式', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=1, column=0, sticky='w', pady=5, padx=(0, 14))
    pat_row = tk.Frame(inner, bg=PALETTE['surface'])
    pat_row.grid(row=1, column=1, sticky='w', pady=5)
    for pval, plabel in pat_map:
        ttk.Radiobutton(pat_row, text=plabel, value=pval, variable=pat_var).pack(side='left', padx=(0, 8))

    # Row 2: Block size
    tk.Label(inner, text='块大小 (BS)', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=2, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Combobox(inner, textvariable=bs_var, values=['4K', '16K', '64K', '128K', '256K', '512K', '1M', '4M'], state='readonly', width=14).grid(row=2, column=1, sticky='w', pady=5)

    # Row 3: Queue Depth
    tk.Label(inner, text='队列深度 (QD)', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=3, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Combobox(inner, textvariable=qd_var, values=['1', '2', '4', '8', '16', '32', '64'], state='readonly', width=14).grid(row=3, column=1, sticky='w', pady=5)

    # Row 4: Jobs
    tk.Label(inner, text='并发任务 (NumJobs)', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=4, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Combobox(inner, textvariable=jobs_var, values=['1', '2', '4', '8'], state='readonly', width=14).grid(row=4, column=1, sticky='w', pady=5)

    # Row 5: Engine
    eng_choices = ['auto'] + [e for e in ('io_uring', 'libaio', 'psync') if e in available_engines or e == 'psync']
    tk.Label(inner, text='I/O 引擎', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=5, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Combobox(inner, textvariable=eng_var, values=eng_choices, state='readonly', width=14).grid(row=5, column=1, sticky='w', pady=5)

    # Row 6: Random duration
    tk.Label(inner, text='随机阶段时长 (秒)', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=6, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Combobox(inner, textvariable=rt_var, values=['5', '10', '15', '30', '60'], state='readonly', width=14).grid(row=6, column=1, sticky='w', pady=5)

    # Row 7: Verify checkbox
    tk.Label(inner, text='完整性校验', bg=PALETTE['surface'], fg=PALETTE['text_secondary']).grid(row=7, column=0, sticky='w', pady=5, padx=(0, 14))
    ttk.Checkbutton(inner, text='顺序单任务写入后执行 CRC32C 全文件校验', variable=ver_var).grid(row=7, column=1, sticky='w', pady=5)

    tk.Label(
        inner,
        text='提示：随机/混合测试将在预填充的测试文件上限时运行，不改变文件空间占用；\n多任务并发 (NumJobs > 1) 时自动跳过 CRC32C 校验以避免文件偏移冲突。',
        font=font_manager.fonts['small'],
        bg=PALETTE['surface_alt'],
        fg=PALETTE['text_muted'],
        justify='left',
        padx=10,
        pady=6,
    ).grid(row=8, column=0, columnspan=2, sticky='ew', pady=(8, 12))

    btn_row = tk.Frame(inner, bg=PALETTE['surface'])
    btn_row.grid(row=9, column=0, columnspan=2, sticky='ew')

    def collect() -> dict[str, Any]:
        return normalize_custom_options(
            {
                'pattern': pat_var.get(),
                'bs': bs_var.get(),
                'iodepth': qd_var.get(),
                'numjobs': jobs_var.get(),
                'ioengine': eng_var.get(),
                'runtime': rt_var.get(),
                'do_verify': ver_var.get(),
            }
        )

    def do_reset() -> None:
        pat_var.set(DEFAULT_CUSTOM_OPTIONS['pattern'])
        bs_var.set(DEFAULT_CUSTOM_OPTIONS['bs'])
        qd_var.set(str(DEFAULT_CUSTOM_OPTIONS['iodepth']))
        jobs_var.set(str(DEFAULT_CUSTOM_OPTIONS['numjobs']))
        eng_var.set(DEFAULT_CUSTOM_OPTIONS['ioengine'])
        rt_var.set(str(DEFAULT_CUSTOM_OPTIONS['runtime']))
        ver_var.set(bool(DEFAULT_CUSTOM_OPTIONS['do_verify']))

    def do_ok() -> None:
        on_apply(collect())
        dlg.destroy()

    ttk.Button(btn_row, text='恢复默认', command=do_reset).pack(side='left')
    ttk.Button(btn_row, text='确定并切换为自定义口径', style='Primary.TButton', command=do_ok).pack(side='right', padx=(6, 0))
    ttk.Button(btn_row, text='取消', command=dlg.destroy).pack(side='right')


def open_parameter_guide_dialog(root: Any, font_manager: FontManager) -> None:
    """弹出《存储测试参数作用与标准测试权威解释》三标签页窗口。"""
    import tkinter as tk
    from tkinter import ttk

    dlg = tk.Toplevel(root)
    dlg.title('存储测试核心参数作用与标准测试权威指南 (NVMe / eMMC / USB)')
    dlg.configure(bg=PALETTE['bg'])
    dlg.transient(root)
    dlg.geometry('920x640')
    dlg.minsize(760, 480)

    outer = tk.Frame(dlg, bg=PALETTE['bg'], padx=14, pady=12)
    outer.pack(fill='both', expand=True)

    head = tk.Frame(outer, bg=PALETTE['header_bg'], padx=16, pady=10)
    head.pack(fill='x', pady=(0, 8))
    tk.Label(
        head,
        text='存储测试参数作用 · 标准测试解读 · NVMe vs eMMC 分档参考',
        font=font_manager.fonts['section'],
        bg=PALETTE['header_bg'],
        fg=PALETTE['header_fg'],
    ).pack(anchor='w')
    tk.Label(
        head,
        text='依据 Linux fio 官方方法、CrystalDiskMark 8 与 SNIA SSS PTS 企业级规范编制，帮助快速理解每项参数与验收依据。',
        font=font_manager.fonts['small'],
        bg=PALETTE['header_bg'],
        fg=PALETTE['header_muted'],
    ).pack(anchor='w', pady=(2, 0))

    nb = ttk.Notebook(outer)
    nb.pack(fill='both', expand=True)

    def _make_text_tab(tab_title: str) -> tk.Text:
        frame = tk.Frame(nb, bg=PALETTE['surface'])
        nb.add(frame, text=f'  {tab_title}  ')
        sb = ttk.Scrollbar(frame, orient='vertical')
        sb.pack(side='right', fill='y')
        txt = tk.Text(
            frame,
            wrap='word',
            font=font_manager.fonts['body'],
            bg=PALETTE['surface'],
            fg=PALETTE['text'],
            padx=16,
            pady=12,
            spacing1=3,
            spacing2=2,
            spacing3=6,
            relief='flat',
            yscrollcommand=sb.set,
        )
        txt.pack(side='left', fill='both', expand=True)
        sb.configure(command=txt.yview)
        txt.tag_configure('h', font=font_manager.fonts['body_bold'], foreground=PALETTE['accent_text'])
        txt.tag_configure('role', font=font_manager.fonts['body_bold'], foreground=PALETTE['text'])
        txt.tag_configure('muted', foreground=PALETTE['text_secondary'])
        return txt

    # Tab 1: 核心参数与指标作用
    t1 = _make_text_tab('1. 核心参数与指标作用')
    for idx, g in enumerate(PARAMETER_GLOSSARY, 1):
        t1.insert('end', f"{idx}. {g['param']}\n", 'h')
        t1.insert('end', f"   ● 作用：{g['role']}\n", 'role')
        t1.insert('end', f"   ● 详解：{g['detail']}\n\n", 'muted')
    t1.configure(state='disabled')

    # Tab 2: 标准测试方案与五大核心项解读
    t2 = _make_text_tab('2. 标准测试与五项解读')
    t2.insert('end', '为什么不能只用 cp / dd 测速？\n', 'h')
    t2.insert(
        'end',
        '   普通 cp 或不加 direct 的 dd 只是把数据写入板卡 DDR 内存页缓存（Page Cache）就返回，测出的是内存速度而非闪存真实速率；'
        '且全零数据（/dev/zero）会被部分主控透明压缩。本工具全程采用 O_DIRECT 绕过内存缓存 + 高熵不可压缩随机数据 + end_fsync 刷盘 + 独立 CRC32 校验。\n\n',
        'muted',
    )
    for item in STANDARD_TESTS_EXPLAINED:
        t2.insert('end', f"▶ {item['title']}\n", 'h')
        t2.insert('end', f"   ● 模拟业务：{item['meaning']}\n", 'role')
        t2.insert('end', f"   ● 判定标准：{item['criteria']}\n\n", 'muted')
    t2.configure(state='disabled')

    # Tab 3: NVMe vs eMMC 差异与可选档位说明
    t3 = _make_text_tab('3. NVMe vs eMMC 差异与档位')
    t3.insert('end', '可选介质测试档位（面板 02 顶部可自由切换）：\n', 'h')
    for tid in MEDIA_TIER_ORDER:
        mt = MEDIA_TIERS[tid]
        t3.insert('end', f"   ● {mt['short']}（{mt['name']}）\n", 'role')
        t3.insert('end', f"     推荐大小：{mt['rec_size']} ｜ {mt['summary']}\n", 'muted')
    t3.insert('end', '\n板载 eMMC 5.1 (HS400) 与 PCIe NVMe 关键差异与正常量级对照：\n', 'h')
    for dim, emmc_v, nvme_v in NVME_VS_EMMC_COMPARISON:
        t3.insert('end', f"   ◆ {dim}\n", 'role')
        t3.insert('end', f"     - 板载 eMMC 5.1：{emmc_v}\n", 'muted')
        t3.insert('end', f"     - PCIe NVMe SSD：{nvme_v}\n\n", 'muted')
    t3.configure(state='disabled')

    foot = tk.Frame(outer, bg=PALETTE['bg'])
    foot.pack(fill='x', pady=(8, 0))
    ttk.Button(foot, text='关闭指南', style='Primary.TButton', command=dlg.destroy).pack(side='right')


    dlg.update_idletasks()
    px = root.winfo_rootx() + max(20, (root.winfo_width() - dlg.winfo_width()) // 2)
    py = root.winfo_rooty() + max(20, (root.winfo_height() - dlg.winfo_height()) // 2)
    dlg.geometry(f'+{px}+{py}')
