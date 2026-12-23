# -*- coding: utf-8 -*-
"""存储读写测试核心参数释义、标准测试方法解读与 NVMe / eMMC / USB 介质自适应分档策略。

供 Tkinter 上位机弹窗、无头 CLI (`--explain` / `--media-tier`) 与 HTML 权威测试报告共同调用。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


# 可选介质测试档位：既支持自动按硬件识别，也允许用户在 GUI / CLI 手工指定覆盖
MEDIA_TIERS: dict[str, dict[str, Any]] = {
    'auto': {
        'id': 'auto',
        'short': '自动匹配介质',
        'name': '自动识别介质档位 (NVMe / eMMC / USB)',
        'seq_qd': 0,       # 0 表示运行期根据实际选中设备动态决定
        'rand_qd': 0,
        'mix_qd': 0,
        'rec_size': '自动 (eMMC 512M~1G / NVMe 4G~10G)',
        'summary': '自动识别被测盘是 NVMe、板载 eMMC 还是 USB/SATA，匹配最优队列深度与对应验收基线。',
    },
    'nvme': {
        'id': 'nvme',
        'short': 'NVMe 高速档',
        'name': 'NVMe PCIe 多队列高速档 (SEQ QD8 / RND QD32)',
        'seq_qd': 8,
        'rand_qd': 32,
        'mix_qd': 16,
        'rec_size': '4 GiB ~ 10 GiB（穿透动态 SLC 缓存）',
        'summary': '面向 PCIe 3.0/4.0 NVMe SSD：启用高队列深度喂饱多通道主控，按高吞吐与微秒级延迟基线判标。',
    },
    'emmc': {
        'id': 'emmc',
        'short': 'eMMC 板载档',
        'name': '板载 eMMC 5.1 适配档 (SEQ QD2 / RND QD4)',
        'seq_qd': 2,
        'rand_qd': 4,
        'mix_qd': 4,
        'rec_size': '512 MiB ~ 2 GiB（兼顾寿命磨损与系统盘余量）',
        'summary': '面向板载 eMMC (半双工 8-bit HS400，浅硬件队列)：控制队列深度防止无效排队毛刺，按 eMMC 基线判标。',
    },
    'usb': {
        'id': 'usb',
        'short': 'USB/SATA 档',
        'name': 'USB 3.x / SATA 外置存储档 (SEQ QD4 / RND QD16)',
        'seq_qd': 4,
        'rand_qd': 16,
        'mix_qd': 8,
        'rec_size': '1 GiB ~ 10 GiB',
        'summary': '面向 USB 3.2 UASP/BOT 移动固态、U 盘及 SATA SSD：兼顾桥接芯片队列深度与传输稳定性。',
    },
}

MEDIA_TIER_ORDER = ('auto', 'nvme', 'emmc', 'usb')


def infer_device_tier(device_info: dict[str, Any] | None) -> str:
    """根据设备元数据自动推断物理介质档位 ('nvme' | 'emmc' | 'usb')。"""
    if not device_info:
        return 'usb'
    name = Path(str(device_info.get('name') or '')).name.lower()
    tran = str(device_info.get('tran') or '').lower()
    if device_info.get('is_emmc') or name.startswith('mmcblk') or tran == 'mmc':
        return 'emmc'
    if name.startswith('nvme') or tran == 'nvme':
        return 'nvme'
    return 'usb'


def resolve_effective_tier(requested_tier: str | None, device_info: dict[str, Any] | None = None) -> str:
    """将用户选择的档位（可能为 'auto'）解析为具体生效的档位 ID ('nvme' | 'emmc' | 'usb')。"""
    req = (requested_tier or 'auto').strip().lower()
    if req in ('nvme', 'emmc', 'usb'):
        return req
    return infer_device_tier(device_info)


# 核心测试参数与指标的权威通俗解释
PARAMETER_GLOSSARY: list[dict[str, str]] = [
    {
        'param': 'O_DIRECT（直接 I/O 绕缓存）',
        'role': '强制绕过 Linux 内核内存页缓存（Page Cache），让每一笔读写直接发往存储硬件。',
        'detail': '如果不加 O_DIRECT，写文件只是写进板卡 DDR 内存就瞬间返回（跑出几千 MB/s 的假速度），读文件也是在读内存。开启后才能测出闪存/磁盘的真实物理速率。',
    },
    {
        'param': '块大小 BS（1 MiB vs 4 KiB）',
        'role': '单次系统调用读写的数据块尺寸，决定测的是“最大带宽”还是“零碎小文件 IOPS”。',
        'detail': '1 MiB（大块）模拟相机视频流、ROS2 bag 录制、大模型文件拷贝，看重每秒传多少 MB/s；4 KiB（闪存页最小粒度）模拟操作系统启动、日志落盘、SQLite 数据库读写，看重每秒能处理多少笔（IOPS）及单笔延迟。',
    },
    {
        'param': '队列深度 QD（iodepth）',
        'role': '同时发给磁盘主控排队未完成的 I/O 请求数量（未完成并发度）。',
        'detail': 'QD1 代表“发一笔、等落盘返回、再发下一笔”，最能反映单线程真实响应延迟；高队列（如 QD8/QD32）需要配合异步引擎同时压入多笔请求，用来榨干 NVMe 多通道闪存的峰值吞吐。但对浅队列半双工的 eMMC 开过高 QD 反而会造成排队延迟飙高。',
    },
    {
        'param': '并发任务数（NumJobs）',
        'role': '同时发起读写的独立进程/线程数量。',
        'detail': '总并发压力 = NumJobs × QD。单任务（T1）便于在同一文件上做严格的偏移 CRC32C 校验；多任务（如 T4）用于模拟多路传感器进程同时写盘的极端争抢负载。',
    },
    {
        'param': 'I/O 引擎（io_uring / libaio / psync / native-odirect）',
        'role': '操作系统向块设备提交 I/O 请求的内核通道。',
        'detail': 'psync 为同步阻塞系统调用（pread/pwrite），队列固定为 QD1；io_uring 与 libaio 为 Linux 原生异步引擎，支持单线程维持 QD8~QD64 高队列；native-odirect 为本软件内置的零依赖页对齐 mmap + O_DIRECT 引擎，供离线未装 fio 的嵌入式板卡直接实测。',
    },
    {
        'param': '落盘同步（end_fsync=1）与不可压缩随机数据',
        'role': '防止“写完没刷入闪存就提前停止计时”以及防止主控压缩全零数据作弊。',
        'detail': 'end_fsync=1 强制在写入阶段结束前把挂起的硬件写缓冲刷入非易失闪存并计入总耗时；不可压缩随机缓冲（refill/scramble）填入高熵随机字节，避免部分主控对全 0 数据做透明压缩得出虚高带宽。',
    },
    {
        'param': 'MiB/s 与 MB/s（二进制 vs 十进制速度）',
        'role': '消除软件工程单位与硬盘厂商规格书之间的 4.86% 换算歧义。',
        'detail': '操作系统与 fio 默认按二进制 1 MiB = 1,048,576 字节（1024²）计算；而 eMMC / NVMe 芯片手册标称的“400 MB/s”、“3500 MB/s”按十进制 1 MB = 1,000,000 字节（1000²）计算。本工具同步输出两者（MB/s = MiB/s × 1.048576），方便直接与规格书比对。',
    },
    {
        'param': 'IOPS 与延迟分位数（P50 / P99 / Max）',
        'role': '衡量随机读写吞吐能力与卡顿毛刺（尾延迟）。',
        'detail': 'IOPS 为每秒完成的读写次数（4K 随机场景下：MB/s ≈ IOPS × 4KB）。P50（中位数延迟）反映常态单次响应快慢（微秒 μs ~ 毫秒 ms）；P99 表示 99% 的请求都在该时间内完成——如果均值很低但 P99 飙到几十毫秒，说明闪存垃圾回收（GC）或温控引发了周期性卡顿掉帧。',
    },
    {
        'param': '磁盘利用率 util%（/proc/diskstats）',
        'role': '采样内核块设备层在测试期间处于“有活跃 I/O 处理中”的时间占比。',
        'detail': '顺序压测时 util% 接近 90%~100% 说明存储控制器已被充分压满，测出的是存储本身的真实瓶颈；若 util% 很低（如 <50%），说明瓶颈卡在 CPU 数据准备、文件系统锁或上层限速，盘还没跑满。',
    },
    {
        'param': '稳态波动系数 CV% 与前后半程掉速比',
        'role': '依据 SNIA 稳态规范识别 SLC 缓存耗尽（缓外掉速）与过热降频。',
        'detail': 'CV% = 区间速率标准差 ÷ 平均速率 × 100%（<5% 极稳，<12% 稳定，≥25% 剧烈波动）。若前半程 2000 MB/s、后半程跌至 300 MB/s（掉速比 >25%），即可精准定位 SLC 缓存写穿或散热不良降频。',
    },
    {
        'param': 'CRC32 / CRC32C 独立完整性校验',
        'role': '验证高负载落盘的数据是否发生比特翻转、丢块或静默损坏（Silent Data Corruption）。',
        'detail': '在写入时为每个数据块嵌入唯一头部与 CRC32 校验码；读取测速阶段先纯粹测读带宽（不混入算校验的 CPU 开销），最后单独重读全文件逐块核对 CRC，有一字节不符即判定 FAIL。',
    },
]


# 标准测试方案与五大核心评估项权威解释
STANDARD_TESTS_EXPLAINED: list[dict[str, str]] = [
    {
        'title': '1. 顺序写（1M O_DIRECT + end_fsync）—— 考察持续录制落盘上限',
        'meaning': '模拟多路高清相机、激光雷达点云（ROS2 bag）、黑匣子日志持续写入磁盘。',
        'criteria': '要求带宽平稳（CV% 低）、磁盘 util% 接近 90%~100%。eMMC 5.1 (HS400) 正常在 100~220 MB/s；PCIe 3.0/4.0 NVMe 正常在 1500~6000+ MB/s。',
    },
    {
        'title': '2. 顺序读（1M O_DIRECT）+ CRC32 校验 —— 考察大模型/地图加载速度与数据零损坏',
        'meaning': '模拟机器人开机加载 AI 模型权重、高精地图以及回放大型数据集，同时检验是否存在信号干扰或坏块导致的数据静默损坏。',
        'criteria': '顺序读带宽通常明显高于或接近顺序写（读/写比 ≥ 0.9x~2.5x）。eMMC HS400 理论总线极限 400 MB/s，实测 220~330 MB/s 即属满血；NVMe 可达 2000~7200+ MB/s。',
    },
    {
        'title': '3. 随机 4K 写（RND4K Write）—— 考察高频零碎小文件与日志刷盘能力',
        'meaning': '模拟系统运行期高频改写状态文件、数据库事务、系统日志（/var/log）及大量零碎图片保存。',
        'criteria': '重点关注 IOPS 与 P99 尾延迟。若 P99 异常飙高（例如 eMMC > 50ms、NVMe > 10ms），会导致业务线程偶发阻塞卡顿。注：在单队列 O_DIRECT（非每次 DSYNC）下，eMMC 主控内部 SRAM 写缓冲会快速吸收 4K 写入（约 70μs），因此出现“随机 4K 写 IOPS 高于随机 4K 读”属于正常硬件缓存特征。',
    },
    {
        'title': '4. 随机 4K 读（RND4K Read）—— 考察系统响应敏捷度与 NAND 真实寻址延迟',
        'meaning': '模拟系统冷启动加载成百上千个动态库（.so / Python 包）及随机查询索引，无法靠写缓存掩盖，直击 NAND 闪存阵列物理读取延迟。',
        'criteria': 'P50 读延迟应落在微秒~亚毫秒级（NVMe QD1 约 40~100 μs；eMMC 5.1 约 120~300 μs，对应 3,000~10,000 IOPS；NVMe 高队列 QD32 可达 150,000~800,000+ IOPS）。',
    },
    {
        'title': '5. 混合随机读写（7:3，70% 读 / 30% 写）—— 考察贴近真实业务的综合并发抗压能力',
        'meaning': '源自 SNIA 企业级存储规范的经典真实负载模型（绝大多数实际运行系统都是“边读配置/模型，边写日志/结果”，读多写少约 7:3）。',
        'criteria': '必须将读 IOPS 与写 IOPS 分别输出。NVMe 因 PCIe 全双工可读写并发，综合 IOPS 极高；而 eMMC 总线为半双工（同一时刻只能读或只能写，收发切换有开销），7:3 混合总 IOPS 落在 2,500~8,000 IOPS 且读写尾延迟平稳即为合格。',
    },
]


# NVMe 与 eMMC 量化对比速查表
NVME_VS_EMMC_COMPARISON: list[tuple[str, str, str]] = [
    ('总线协议与双工模式', '8-bit 并行半双工（eMMC 5.1 HS400 理论 400 MB/s，同一时刻不能同时收发）', 'PCIe 串行全双工多通道（Gen3×4 约 4 GB/s，Gen4×4 约 8 GB/s，读写可同时全速进行）'),
    ('硬件队列与推荐 QD', '浅队列（内核 nr_requests 通常为 31），推荐 SEQ QD1~2 / RND QD4，过高队列只增延迟不增带宽', '深队列（支持 64K 队列），推荐 SEQ QD8 / RND QD32 配合 io_uring/libaio 才能压出峰值'),
    ('推荐测试文件大小', '512 MiB ~ 2 GiB（多与系统根分区合一，兼顾空间安全余量与闪存擦写寿命）', '4 GiB ~ 10 GiB+（需足够容量才能穿透几十 GB 的动态 SLC Cache 测出稳态表现）'),
    ('1M 顺序写 / 顺序读参考', '写 100 ~ 220 MB/s  |  读 220 ~ 330 MB/s', '写 1,500 ~ 6,000+ MB/s  |  读 2,000 ~ 7,200+ MB/s'),
    ('4K 随机写 / 随机读参考', '写 1,500 ~ 12,000 IOPS  |  读 3,000 ~ 10,000 IOPS (P50 120~300 μs)', 'QD32 写 50,000 ~ 500,000+ IOPS  |  读 150,000 ~ 800,000+ IOPS (QD1 P50 40~90 μs)'),
    ('7:3 混合随机读写参考', '合计 2,500 ~ 8,000 IOPS（受半双工方向切换限制）', '合计 80,000 ~ 400,000+ IOPS'),
    ('尾延迟 P99 健康线', '随机读 P99 < 3 ms，随机写 P99 < 50 ms', '随机读 P99 < 1 ms，随机写 P99 < 5~10 ms'),
]


def format_cli_guide_text() -> str:
    """生成供 CLI `--explain` 终端直接打印的结构化中文说明指南。"""
    lines: list[str] = []
    lines.append('=' * 100)
    lines.append('  Thor 存储读写测试 · 核心参数作用与标准测试权威指南 (支持 NVMe / eMMC / USB)')
    lines.append('=' * 100)

    lines.append('\n【一、可选介质测试档位 (--media-tier)】')
    for tid in MEDIA_TIER_ORDER:
        t = MEDIA_TIERS[tid]
        lines.append(f"  • {tid:<6} ({t['name']})")
        lines.append(f"    推荐文件大小: {t['rec_size']} | 作用: {t['summary']}")

    lines.append('\n【二、五大标准测试项代表什么？如何看懂结果？】')
    for item in STANDARD_TESTS_EXPLAINED:
        lines.append(f"\n  ▶ {item['title']}")
        lines.append(f"    实际意义：{item['meaning']}")
        lines.append(f"    判定标准：{item['criteria']}")

    lines.append('\n【三、核心测试参数与报告指标作用详解】')
    for g in PARAMETER_GLOSSARY:
        lines.append(f"\n  ◆ {g['param']}")
        lines.append(f"    核心作用：{g['role']}")
        lines.append(f"    工程解读：{g['detail']}")

    lines.append('\n【四、板载 eMMC 5.1 (HS400) 与 PCIe NVMe 差异及正常量级对照】')
    for dim, emmc_v, nvme_v in NVME_VS_EMMC_COMPARISON:
        lines.append(f"  • {dim}:")
        lines.append(f"      - eMMC 5.1 : {emmc_v}")
        lines.append(f"      - NVMe SSD : {nvme_v}")

    lines.append('\n' + '=' * 100)
    return '\n'.join(lines)
