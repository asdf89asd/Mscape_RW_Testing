"""Self-contained, printable benchmark evidence report (no external assets)."""
from __future__ import annotations

import html
import json

from bench_guide import (
    MEDIA_TIERS,
    NVME_VS_EMMC_COMPARISON,
    PARAMETER_GLOSSARY,
    STANDARD_TESTS_EXPLAINED,
    resolve_effective_tier,
)
from bench_profiles import analyze_samples, mib_to_mb
from storage_engine import evaluate_five_stage_diagnostics

METHOD = (
    '支持标准顺序校验（SEQ1M Q1T1 + CRC32C）、NVMe / eMMC 五项综合评估（顺序写/读 + 随机4K写/读 + 7:3混合读写 + util%与P50/P99诊断）、'
    'CrystalDiskMark 综合基准、峰值顺序带宽、SNIA 4K 随机/混合负载与持续稳态压测。'
    '全部阶段强制 O_DIRECT 绕过系统页缓存、不可压缩随机缓冲与 end_fsync=1 落盘。'
)
LIMIT = (
    '测量结果反映当前文件系统、接口协商速率、I/O 调度器与供电温控下的真实表现，并非厂商宣传的理论峰值。'
    'O_DIRECT 绕过系统页缓存，但无法绕过磁盘自身 SLC/DRAM 缓存；大文件持续写入结合稳态 CV% 与掉速比可辅助判断缓外性能。'
    'CRC32C 仅验证本次测试文件数据完整性，不等同于全盘坏块扫描或断电保护测试。'
)


def _extract_metric(entry, skey, direction_hint=None):
    d = dict(entry[skey])
    raw = entry.get(skey + '_raw')
    if isinstance(raw, dict) and raw.get('jobs'):
        direction = direction_hint or ('read' if skey == 'verify' else ('write' if 'write' in skey else 'read'))
        if direction != 'mixed':
            clat = (raw['jobs'][0].get(direction, {}) or {}).get('clat_ns') or {}
            pct = clat.get('percentile') or {}
            if d.get('p50_latency_ms') is None and pct.get('50.000000') is not None:
                d['p50_latency_ms'] = pct['50.000000'] / 1e6
            if d.get('p99_latency_ms') is None and pct.get('99.000000') is not None:
                d['p99_latency_ms'] = pct['99.000000'] / 1e6
            if d.get('p999_latency_ms') is None and pct.get('99.900000') is not None:
                d['p999_latency_ms'] = pct['99.900000'] / 1e6
            if d.get('max_latency_ms') is None and clat.get('max') is not None:
                d['max_latency_ms'] = clat['max'] / 1e6
    if 'MB/s' not in d and 'MiB/s' in d:
        d['MB/s'] = mib_to_mb(float(d['MiB/s']))
    return d


def _round_stage_descriptors(entry):
    stage_order = entry.get('stage_order')
    if isinstance(stage_order, list) and stage_order:
        return stage_order
    # Backward compatibility for v1.0-v1.5 reports
    return [
        {'key': 'write', 'label': '顺序写入', 'kpi_bucket': 'write', 'bs': '1M', 'iodepth': 1, 'numjobs': 1, 'ioengine': 'psync', 'is_random': False},
        {'key': 'read', 'label': '顺序读取', 'kpi_bucket': 'read', 'bs': '1M', 'iodepth': 1, 'numjobs': 1, 'ioengine': 'psync', 'is_random': False},
        {'key': 'verify', 'label': '完整性校验读取', 'kpi_bucket': 'verify', 'bs': '1M', 'iodepth': 1, 'numjobs': 1, 'ioengine': 'psync', 'is_random': False},
    ]


def build_html(report):
    e = lambda v: html.escape(str(v))
    device = report.get('device', {}) or {}
    rounds = report.get('rounds', []) or []
    rows = []
    charts = []

    seq_w, seq_r, verify_speeds = [], [], []
    rand_w_iops, rand_r_iops = [], []
    write_p99, read_p99 = [], []
    write_cv_notes = []
    diag_rows_html = []
    pass_rounds = 0

    for entry in rounds:
        if entry.get('integrity') == 'PASS':
            pass_rounds += 1
        diags = entry.get('diagnostics') or evaluate_five_stage_diagnostics(
            entry,
            media_tier=str(report.get('media_tier') or report.get('media_tier_requested') or 'auto'),
            device_info=device,
        )
        if diags and not diag_rows_html:
            for dg in diags:
                ok_st = dg.get('status') == '正常'
                pill = (
                    '<span style="display:inline-block;padding:2px 8px;border-radius:3px;font-weight:700;'
                    + ('background:#dcfce7;color:#15803d">正常' if ok_st else 'background:#fef3c7;color:#b45309">关注')
                    + '</span>'
                )
                diag_rows_html.append(
                    f"<tr><td><b>{e(dg.get('item', ''))}</b></td>"
                    f"<td style=\"font-family:Consolas,'DejaVu Sans Mono',monospace\">{e(dg.get('metric', ''))}</td>"
                    f"<td>{e(dg.get('standard', ''))}</td>"
                    f"<td>{pill}</td></tr>"
                )
        for st in _round_stage_descriptors(entry):
            skey = st['key']
            label = st.get('label', skey)
            bucket = st.get('kpi_bucket', 'read')
            is_rand = bool(st.get('is_random', False))
            spec_tag = f"{st.get('bs', '1M')} Q{st.get('iodepth', 1)}T{st.get('numjobs', 1)}"
            samples = entry.get(skey + '_samples', []) or []
            stab = entry.get(skey + '_stability') or (analyze_samples(samples) if samples else None)

            if skey in entry:
                d = _extract_metric(entry, skey)
                if bucket == 'write':
                    if is_rand:
                        rand_w_iops.append(float(d.get('IOPS', 0)))
                    else:
                        seq_w.append(float(d['MiB/s']))
                    if d.get('p99_latency_ms') is not None:
                        write_p99.append(float(d['p99_latency_ms']))
                    if stab and stab.get('cv_pct') is not None and not is_rand:
                        write_cv_notes.append(f"CV {stab['cv_pct']:.1f}% ({stab['verdict']})")
                elif bucket == 'read':
                    if is_rand:
                        rand_r_iops.append(float(d.get('IOPS', 0)))
                    else:
                        seq_r.append(float(d['MiB/s']))
                    if d.get('p99_latency_ms') is not None:
                        read_p99.append(float(d['p99_latency_ms']))
                else:
                    verify_speeds.append(float(d['MiB/s']))

                stab_cell = f"{stab['cv_pct']:.1f}% ({stab['verdict']})" if (stab and stab.get('cv_pct') is not None and stab.get('count', 0) >= 2) else '—'
                util_cell = f"{d['disk_util_pct']:.1f}%" if d.get('disk_util_pct') is not None else '—'
                if d.get('read_IOPS') is not None and d.get('write_IOPS') is not None:
                    iops_cell = f"读 {d['read_IOPS']:.0f} / 写 {d['write_IOPS']:.0f}"
                else:
                    iops_cell = f"{d['IOPS']:.1f}"
                p50_v = d.get('p50_latency_ms')
                if p50_v is not None:
                    p50_cell = f"{p50_v * 1000:.0f} μs" if p50_v < 1.0 else f"{p50_v:.3f} ms"
                else:
                    p50_cell = f"{d.get('mean_latency_ms', 0):.3f} ms"
                rows.append(
                    '<tr>'
                    + ''.join(
                        '<td>' + e(v) + '</td>'
                        for v in [
                            entry['round'],
                            label,
                            spec_tag,
                            f"{d['MiB/s']:.2f}",
                            f"{d['MB/s']:.1f}",
                            iops_cell,
                            util_cell,
                            f"{d['seconds']:.2f}",
                            p50_cell,
                            f"{d['p99_latency_ms']:.3f} ms" if d.get('p99_latency_ms') is not None else '未记录',
                            f"{d['max_latency_ms']:.3f} ms" if d.get('max_latency_ms') is not None else '未记录',
                            stab_cell,
                            entry.get('integrity', '未完成'),
                        ]
                    )
                    + '</tr>'
                )

            if samples:
                max_t = max(x['seconds'] for x in samples) or 1
                max_v = max(x['MiB/s'] for x in samples) or 1
                stroke = {'write': '#2563eb', 'read': '#059669', 'verify': '#7c3aed'}.get(bucket, '#2563eb')
                points = ' '.join(f"{60 + x['seconds'] / max_t * 900:.2f},{210 - x['MiB/s'] / max_v * 160:.2f}" for x in samples)
                dots = ''.join(
                    f'<circle cx="{60 + x["seconds"] / max_t * 900:.2f}" cy="{210 - x["MiB/s"] / max_v * 160:.2f}" r="3" fill="{stroke}"/>'
                    for x in samples
                )
                peak_s = max(x['MiB/s'] for x in samples)
                low_s = min(x['MiB/s'] for x in samples)
                stab_extra = ''
                if stab and stab.get('cv_pct') is not None:
                    stab_extra = f" · P10低位 {stab['p10']:.2f} MiB/s · 波动 CV {stab['cv_pct']:.1f}% ({stab['verdict']})"
                    if stab.get('dropoff_pct') is not None:
                        stab_extra += f" · 前后半程变化 {-stab['dropoff_pct']:+.1f}%"
                charts.append(
                    f'<section><h3>第 {entry["round"]} 轮 · {e(label)} ({e(spec_tag)}) · 区间吞吐量</h3>'
                    f'<svg viewBox="0 0 1000 255" role="img"><path d="M60 40 V210 H960" fill="none" stroke="#94a3b8"/>'
                    f'<text x="5" y="35">{max_v:.1f} MiB/s</text><text x="35" y="230">0</text>'
                    f'<text x="855" y="240">{max_t:.3f} 秒</text>'
                    f'<polyline points="{points}" fill="none" stroke="{stroke}" stroke-width="2.2"/>{dots}</svg>'
                    f'<p>样本数 {len(samples)} · 峰值 {peak_s:.2f} MiB/s · 最低 {low_s:.2f} MiB/s{e(stab_extra)}；由 fio 累计字节数差 / 累计运行时间差计算，通常约 1 秒一次；少于 2 个样本不形成趋势。</p>'
                    f'<details><summary>展开原始区间样本</summary><pre>{e(json.dumps(samples, ensure_ascii=False, indent=2))}</pre></details></section>'
                )

    avg = lambda arr: f'{sum(arr) / len(arr):.2f}' if arr else '—'
    avg_mb = lambda arr: f'{mib_to_mb(sum(arr) / len(arr)):.1f} MB/s' if arr else '—'

    w_sub_parts = [f'折算 {avg_mb(seq_w)}'] if seq_w else []
    if write_p99:
        w_sub_parts.append(f'P99 {avg(write_p99)} ms')
    if write_cv_notes:
        w_sub_parts.append(write_cv_notes[-1])

    r_sub_parts = [f'折算 {avg_mb(seq_r)}'] if seq_r else []
    if read_p99:
        r_sub_parts.append(f'P99 {avg(read_p99)} ms')
    if rand_r_iops or rand_w_iops:
        rw_max = f'{max(rand_w_iops):.0f}' if rand_w_iops else '—'
        rr_max = f'{max(rand_r_iops):.0f}' if rand_r_iops else '—'
        r_sub_parts.append(f'4K 峰值 IOPS 写 {rw_max} / 读 {rr_max}')

    status_text = report.get('status', '未知')
    v_sub = (
        f'通过 {pass_rounds}/{report.get("requested_rounds", len(rounds))} 轮 · 校验读速 {avg(verify_speeds)} MiB/s'
        if verify_speeds
        else ('本方案无 CRC32C 阶段' if status_text == 'PASS' else '未完成全部校验')
    )
    kpi_cards = [
        ('顺序写入均速', f'{avg(seq_w)} MiB/s' if seq_w else '—', ' · '.join(w_sub_parts) or '未执行顺序写', '#2563eb'),
        ('顺序读取均速', f'{avg(seq_r)} MiB/s' if seq_r else '—', ' · '.join(r_sub_parts) or '未执行顺序读', '#059669'),
        ('测试结论 / 完整性', status_text, v_sub, '#15803d' if status_text == 'PASS' else '#dc2626'),
    ]

    hw_bits = []
    if device.get('media_type'):
        hw_bits.append(device['media_type'])
    if device.get('io_scheduler'):
        hw_bits.append('调度器 ' + str(device['io_scheduler']))
    if device.get('block_size_label'):
        hw_bits.append('块 ' + str(device['block_size_label']))
    if device.get('temperature_c') is not None:
        hw_bits.append(f"{device['temperature_c']}°C")
    if device.get('emmc_life_label'):
        hw_bits.append('磨损 ' + str(device['emmc_life_label']))
    if device.get('emmc_pre_eol'):
        hw_bits.append('寿命 ' + str(device['emmc_pre_eol']))

    eff_tier_id = resolve_effective_tier(str(report.get('media_tier') or report.get('media_tier_requested') or 'auto'), device)
    tier_label = MEDIA_TIERS.get(eff_tier_id, MEDIA_TIERS['usb'])['name']

    meta = [
        ('测试方案 / 权威口径', str(report.get('profile_name') or '标准顺序校验 (SEQ1M Q1T1)') + (' · ' + str(report['profile_authority']) if report.get('profile_authority') else '')),
        ('生效介质评估档位', tier_label),
        ('开始 / 结束', str(report.get('started', '—')) + ' / ' + str(report.get('finished', '—'))),
        ('设备 / 型号', str(device.get('name', '—')) + ' / ' + str(device.get('model') or '未记录')),
        ('序列号 / 接口', str(device.get('serial') or '未记录') + ' / ' + str(device.get('interface_label') or device.get('tran') or '未记录')),
        ('文件系统 / 挂载点', str(device.get('fstype', '—')) + ' / ' + ', '.join(m for m in device.get('mountpoints', []) if m)),
        ('硬件与 I/O 队列', ' · '.join(hw_bits) if hw_bits else '未记录'),
        ('文件大小 / 计划轮数', f"{report.get('file_bytes', 0) / 2**30:.3f} GiB / {report.get('requested_rounds', '—')}"),
        ('详细测试参数', str(report.get('parameters', '1MiB / QD1 / psync / direct IO / CRC32C'))),
        ('fio / 系统', str(report.get('fio_version', '旧报告未记录')) + ' / ' + str(report.get('system', '旧报告未记录'))),
        ('清理状态', report.get('cleanup', '未记录')),
    ]
    glossary_rows = ''.join(
        f"<tr><td style=\"white-space:nowrap;font-weight:700;color:#1e3a8a\">{e(g['param'])}</td>"
        f"<td><b>{e(g['role'])}</b><br><span style=\"color:#475569\">{e(g['detail'])}</span></td></tr>"
        for g in PARAMETER_GLOSSARY
    )
    std_cards = ''.join(
        f"<div style=\"padding:10px 12px;background:#f8fafc;border:1px solid #dbe3ee;border-left:3px solid #2563eb;margin-bottom:8px\">"
        f"<b>{e(item['title'])}</b><br>"
        f"<span style=\"color:#334155\"><b>实际意义：</b>{e(item['meaning'])}</span><br>"
        f"<span style=\"color:#475569\"><b>判定标准：</b>{e(item['criteria'])}</span></div>"
        for item in STANDARD_TESTS_EXPLAINED
    )
    cmp_rows = ''.join(
        f"<tr><td style=\"font-weight:700\">{e(dim)}</td><td>{e(emmc_v)}</td><td>{e(nvme_v)}</td></tr>"
        for dim, emmc_v, nvme_v in NVME_VS_EMMC_COMPARISON
    )
    guide_section_html = (
        '<section><h2>核心参数作用与标准测试解读（NVMe / eMMC 对照指南）</h2>'
        '<details open style="margin-bottom:12px"><summary style="cursor:pointer;font-weight:700;color:#1e40af;padding:6px 0">'
        '一、五大标准测试项代表什么？如何看懂结果？（点击可折叠）</summary>'
        '<div style="margin-top:8px">' + std_cards + '</div></details>'
        '<details style="margin-bottom:12px"><summary style="cursor:pointer;font-weight:700;color:#1e40af;padding:6px 0">'
        '二、板载 eMMC 5.1 (HS400) 与 PCIe NVMe 关键差异与正常量级速查表（点击展开）</summary>'
        '<table style="margin-top:8px"><thead><tr><th>对比维度</th><th>板载 eMMC 5.1 (HS400)</th><th>PCIe 3.0 / 4.0 NVMe SSD</th></tr></thead>'
        '<tbody>' + cmp_rows + '</tbody></table></details>'
        '<details><summary style="cursor:pointer;font-weight:700;color:#1e40af;padding:6px 0">'
        '三、核心测试参数与报告指标作用详解（O_DIRECT / BS / QD / IOPS / P50&amp;P99 / util% / CV% / CRC32）</summary>'
        '<table style="margin-top:8px"><thead><tr><th>参数 / 指标</th><th>工程作用与解读</th></tr></thead>'
        '<tbody>' + glossary_rows + '</tbody></table></details></section>'
    )

    badge_bg = '#dcfce7' if status_text == 'PASS' else ('#fee2e2' if status_text == 'FAIL' else '#fef3c7')
    badge_fg = '#15803d' if status_text == 'PASS' else ('#dc2626' if status_text == 'FAIL' else '#b45309')

    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Thor 磁盘测试报告</title>'
        '<style>'
        'body{font:15px "Noto Sans CJK SC","Microsoft YaHei UI",Arial,sans-serif;color:#142136;background:#e9eef5;margin:0}'
        'main{max-width:1240px;margin:20px auto;background:#fff;border:1px solid #cfd9e6;box-shadow:0 2px 10px rgba(15,27,45,.06)}'
        'header{display:flex;justify-content:space-between;align-items:center;background:#0f1b2d;color:#f8fafc;padding:20px 28px;border-bottom:3px solid #2563eb}'
        'header h1{margin:0;font-size:22px;letter-spacing:.3px}'
        'header small{display:block;color:#9bb0c9;font-size:12px;margin-top:4px}'
        '.badge{font-size:20px;font-weight:700;padding:6px 16px;border-radius:4px;background:' + badge_bg + ';color:' + badge_fg + '}'
        '.content{padding:24px 28px 32px}'
        '.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:20px}'
        '.kpi{background:#f8fafc;border:1px solid #d6dfeb;border-top:3px solid var(--c);padding:14px 16px}'
        '.kpi .k{font-size:13px;color:#475569;font-weight:700}.kpi .v{font:700 24px Consolas,"DejaVu Sans Mono",monospace;color:var(--c);margin:6px 0 4px}.kpi .s{font:12px Consolas,"DejaVu Sans Mono",monospace;color:#64748b}'
        'section{margin-top:22px;break-inside:avoid}'
        'h2{font-size:16px;border-left:4px solid #2563eb;padding-left:10px;margin:0 0 12px}'
        'table{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}'
        'th,td{border-bottom:1px solid #dbe3ee;padding:8px 8px;text-align:left}'
        'th{background:#f1f5f9;color:#1e293b}'
        'p{line-height:1.65;color:#334155}'
        'pre{white-space:pre-wrap;overflow-wrap:anywhere;font:12px Consolas,"DejaVu Sans Mono",monospace;background:#f8fafc;padding:12px;border:1px solid #e2e8f0}'
        'svg{width:100%;max-height:260px}'
        '.meta{display:grid;grid-template-columns:1fr 1fr;gap:10px}'
        '.meta div{padding:10px 12px;background:#f5f8fc;border:1px solid #e2e8f0;overflow-wrap:anywhere;font-size:13px}'
        '.meta b{color:#475569;font-size:12px}'
        'button{padding:8px 16px;background:#2563eb;color:#fff;border:none;border-radius:4px;cursor:pointer;font-size:13px}'
        '.toolbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}'
        '@media print{body{background:#fff}main{margin:0;border:none;box-shadow:none}button{display:none}}'
        '</style><main><header><div><h1>THOR 磁盘读写测试上位机 · 权威测试报告</h1>'
        '<small>Jetson Thor / Ubuntu Storage Benchmark &amp; CRC32C Integrity Report</small></div>'
        '<span class="badge">' + e(status_text) + '</span></header><div class="content">'
        '<div class="toolbar"><p style="margin:0">可直接截图；浏览器打印可保存 PDF。同时提供二进制 MiB/s 与厂商标称十进制 MB/s 对照。</p>'
        '<button onclick="window.print()">打印 / 保存 PDF</button></div>'
        '<section class="kpis">'
        + ''.join(
            f'<div class="kpi" style="--c:{c}"><div class="k">{e(k)}</div><div class="v">{e(v)}</div><div class="s">{e(s)}</div></div>'
            for k, v, s, c in kpi_cards
        )
        + '</section>'
        '<section class="meta">'
        + ''.join('<div><b>' + e(k) + '</b><br>' + e(v) + '</div>' for k, v in meta)
        + '</section><section><h2>权威测试方法与结论口径</h2><p>'
        + METHOD
        + '</p><p>'
        + LIMIT
        + '</p><p>速度来源：fio JSON <code>bw_bytes ÷ 1048576</code>（MiB/s），并换算十进制 <code>MB/s = MiB/s × 1.048576</code> 便于与 SSD 规格书对照。'
        '延迟为 I/O 完成延迟 clat；P99 表示 99% I/O 不超过该值。稳态波动率 CV% = 标准差 ÷ 均值 × 100%，前后半程掉速 ≥ 25% 标记为明显掉速。</p>'
        + '<p>参考：<a href="https://fio.readthedocs.io/en/master/fio_doc.html">fio 官方文档</a> · SNIA SSS PTS · CrystalDiskMark 8 基准规范</p></section>'
        + (
            '<section><h2>五项核心性能验收诊断</h2><table><thead><tr>'
            '<th>评估项</th><th>实测关键指标</th><th>工程验收参考口径</th><th>诊断</th>'
            '</tr></thead><tbody>' + ''.join(diag_rows_html) + '</tbody></table></section>'
            if diag_rows_html else ''
        )
        + '<section><h2>每轮阶段结果明细</h2><table><thead><tr>'
        + ''.join(
            '<th>' + v + '</th>'
            for v in ['轮次', '阶段', '规格', 'MiB/s', 'MB/s', 'IOPS (混合读/写)', '磁盘 util%', '耗时 s', 'P50 / 均延', 'P99 延迟', '最大延迟', '稳态 CV%', '整轮校验']
        )
        + '</tr></thead><tbody>'
        + ''.join(rows)
        + '</tbody></table></section>'
        + ''.join(charts or ['<section><h2>吞吐量采样</h2><p>本报告未记录时间序列，不能还原数据流曲线。</p></section>'])
        + guide_section_html
        + '<section><h2>异常与清理</h2><pre>'
        + e(report.get('error', '无已记录的测试错误'))
        + '\n'
        + e(report.get('residual_path', ''))
        + '</pre></section><details><summary>原始报告与 fio 数据</summary><pre>'
        + e(json.dumps(report, ensure_ascii=False, indent=2))
        + '</pre></details></div></main></html>'
    )
