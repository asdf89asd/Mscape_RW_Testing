#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thor Disk Bench 板端零依赖 Web 诊断与压测服务（默认监听 0.0.0.0:8692）。

特性：
1. 纯 Python 标准库 ThreadingHTTPServer，零第三方 Web 框架依赖；
2. 100% 复用 app.py / storage_engine.py / bench_profiles.py / reporting.py 权威压测引擎与安全保护逻辑；
3. 支持 fio 与内置零依赖 native-odirect 双引擎自动切换、/proc/diskstats util% 采样、实时吞吐波形流；
4. 严格系统盘防误擦与空间安全阀保护、HTML/JSON 权威报告导出与持久化历史记录。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as core_app
from bench_guide import (
    MEDIA_TIER_ORDER,
    MEDIA_TIERS,
    NVME_VS_EMMC_COMPARISON,
    PARAMETER_GLOSSARY,
    STANDARD_TESTS_EXPLAINED,
    resolve_effective_tier,
)
from bench_profiles import (
    BENCH_PROFILES,
    DEFAULT_CUSTOM_OPTIONS,
    PROFILE_ORDER,
    analyze_samples,
    build_stage_plan,
    detect_fio_engines,
    mib_to_mb,
    normalize_custom_options,
    profile_parameters_text,
)
from emmc_nvme_5stage_bench import build_five_stage_plan, extract_stage_summary
from reporting import build_html
from storage_engine import (
    DiskStatsTracker,
    check_system_disk_space_guard,
    evaluate_five_stage_diagnostics,
    resolve_safe_bench_parent,
    run_native_odirect_stage,
)

APP_VERSION = "1.8.4"
WEB_DIR = ROOT / "web"


def _reports_root() -> Path:
    if os.name == "posix":
        cand = Path("/var/lib/thor-disk-bench/reports")
        try:
            cand.mkdir(parents=True, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except OSError:
            pass
    fallback = Path.home() / ".local" / "share" / "thor-disk-bench" / "reports"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _read_os_pretty() -> str:
    p = Path("/etc/os-release")
    if p.is_file():
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return platform.platform()


def _read_board_model() -> str:
    for cand in (
        Path("/proc/device-tree/model"),
        Path("/sys/firmware/devicetree/base/model"),
        Path("/sys/class/dmi/id/product_name"),
    ):
        if cand.is_file():
            try:
                txt = cand.read_bytes().replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
                if txt:
                    return txt
            except OSError:
                pass
    return platform.node() or "Linux Host"


def _detect_engine_info() -> Dict[str, Any]:
    has_fio = bool(shutil.which("fio"))
    fio_ver = ""
    engines: List[str] = ["native-odirect"]
    if has_fio:
        try:
            res = subprocess.run(["fio", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
            fio_ver = (res.stdout or "").strip()
        except OSError:
            fio_ver = "fio"
        engines = sorted(detect_fio_engines()) + ["native-odirect"]
    return {
        "has_fio": has_fio,
        "fio_version": fio_ver or "native-odirect (内置零依赖 O_DIRECT 引擎)",
        "available_engines": engines,
    }


def _build_demo_devices() -> List[Dict[str, Any]]:
    """仅用于 Windows 本地界面预览的模拟设备列表（真 Linux 板端绝不使用）。"""
    return [
        {
            "name": "/dev/nvme0n1p1",
            "type": "part",
            "size": 512 * 2**30,
            "free_bytes": 388 * 2**30,
            "used_bytes": 124 * 2**30,
            "fstype": "ext4",
            "mountpoints": ["/"],
            "writable_mount": "/",
            "protected": True,
            "ro": False,
            "maj:min": "259:1",
            "model": "Samsung PM9A1 NVMe 512GB (演示)",
            "serial": "DEMO-NVME-001",
            "tran": "nvme",
            "interface_label": "NVMe PCIe Gen4 x4",
            "interface_detail": "PCIe Gen4 x4；调度器 none；温度 41°C",
            "io_scheduler": "none",
            "temperature_c": 41,
            "inferred_tier": "nvme",
            "ancestors": ["/dev/nvme0n1"],
        },
        {
            "name": "/dev/mmcblk0p1",
            "type": "part",
            "size": 64 * 2**30,
            "free_bytes": 42 * 2**30,
            "used_bytes": 22 * 2**30,
            "fstype": "ext4",
            "mountpoints": ["/mnt/emmc_data"],
            "writable_mount": "/mnt/emmc_data",
            "protected": False,
            "ro": False,
            "maj:min": "179:1",
            "model": "Foresee eMMC 64GB (演示)",
            "serial": "DEMO-EMMC-001",
            "tran": "mmc",
            "is_emmc": True,
            "interface_label": "eMMC · HS400 200MHz 8-bit (理论 400 MB/s)",
            "interface_detail": "eMMC HS400 200MHz 8-bit；磨损 SLC:10%~20% / TLC:0%~10%；寿命 正常",
            "emmc_life_label": "SLC:10%~20% / TLC:0%~10%",
            "emmc_pre_eol": "正常 (Normal)",
            "io_scheduler": "mq-deadline",
            "inferred_tier": "emmc",
            "ancestors": ["/dev/mmcblk0"],
        },
    ]


def _call_with_timeout(fn, timeout_s: float, desc: str):
    """在后台线程中执行可能因设备掉线而阻塞的 I/O 调用，超时则抛出异常。"""
    box: Dict[str, Any] = {}
    done = threading.Event()

    def _runner() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_runner, daemon=True).start()
    if not done.wait(timeout=timeout_s):
        raise RuntimeError(f"{desc}超时（目标设备可能已离线或无响应）")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class BenchmarkController:
    """线程安全的单实例磁盘读写压测控制器。"""

    def __init__(self, demo_mode: bool = False) -> None:
        self.demo_mode = demo_mode
        self.reports_dir = _reports_root()
        self.lock = threading.RLock()
        self.cancel_ev = threading.Event()
        self.active_proc: Optional[subprocess.Popen] = None
        self.worker_thread: Optional[threading.Thread] = None
        self.run_seq: int = 0

        self.running: bool = False
        self.status: str = "IDLE"  # IDLE | RUNNING | PASS | FAIL | CANCELLED
        self.progress_pct: float = 0.0
        self.current_round: int = 0
        self.total_rounds: int = 1
        self.stage_index: int = 0
        self.total_stages: int = 0
        self.stage_key: str = ""
        self.stage_mode: str = ""
        self.stage_is_random: bool = False
        self.stage_label: str = "就绪"
        self.live_mib_s: float = 0.0
        self.live_mb_s: float = 0.0
        self.live_iops: float = 0.0
        self.started_mono: float = 0.0
        self.elapsed_s: float = 0.0
        self.live_series: List[Dict[str, Any]] = []
        self.logs: List[str] = []
        self.error_info: Optional[Dict[str, Any]] = None
        self.current_report: Optional[Dict[str, Any]] = None
        self.current_report_id: str = ""
        self.kpis: Dict[str, Any] = {
            "seq_write_mib": None,
            "seq_write_mb": None,
            "seq_read_mib": None,
            "seq_read_mb": None,
            "rnd4k_write_iops": None,
            "rnd4k_read_iops": None,
            "rnd4k_read_p50_ms": None,
            "rnd4k_write_p99_ms": None,
            "mix_read_iops": None,
            "mix_write_iops": None,
            "disk_util_pct": None,
            "integrity": "未运行",
        }
        self._load_latest_history_if_any()

    def _log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 2000:
                self.logs = self.logs[-1500:]

    def _load_latest_history_if_any(self) -> None:
        try:
            files = sorted(self.reports_dir.glob("bench_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if files:
                rep = json.loads(files[0].read_text(encoding="utf-8", errors="replace"))
                if isinstance(rep, dict):
                    self.current_report = rep
                    self.current_report_id = files[0].stem
                    self.status = str(rep.get("status") or "IDLE")
                    self._recompute_kpis_from_report(rep)
        except Exception:
            pass

    def device_fingerprint(self) -> str:
        """读取内核块设备与挂载状态快照，生成轻量指纹用于前端热插拔检测。"""
        if self.demo_mode:
            return "demo"
        if not sys.platform.startswith("linux"):
            return "non-linux"
        h = hashlib.sha1()
        for p in ("/proc/partitions", "/proc/mounts"):
            try:
                h.update(Path(p).read_bytes())
            except OSError:
                pass
        try:
            h.update(",".join(sorted(os.listdir("/sys/block"))).encode("utf-8", errors="ignore"))
        except OSError:
            pass
        return h.hexdigest()[:16]

    def list_devices(self) -> List[Dict[str, Any]]:
        if self.demo_mode or not sys.platform.startswith("linux"):
            if self.demo_mode:
                return _build_demo_devices()
            return []
        rows = core_app.inventory()
        items: List[Dict[str, Any]] = []
        for name in sorted(rows.keys()):
            n = dict(rows[name])
            if n.get("type") not in ("disk", "part"):
                continue
            wm = n.get("writable_mount")
            free_b = None
            used_b = None
            total_fs_b = None
            if wm:
                try:
                    du = shutil.disk_usage(wm)
                    free_b = du.free
                    used_b = du.used
                    total_fs_b = du.total
                except OSError:
                    pass
            n["free_bytes"] = free_b
            n["used_bytes"] = used_b
            n["fs_total_bytes"] = total_fs_b
            n["inferred_tier"] = resolve_effective_tier("auto", n)
            # 标记整盘是否有子分区
            has_children = any(name in (x.get("ancestors") or []) for x in rows.values() if x.get("name") != name)
            n["has_children"] = has_children
            items.append(n)
        # 优先显示可测的分区/整盘（有挂载排前面，非系统盘排前面）
        items.sort(
            key=lambda x: (
                0 if x.get("writable_mount") else 1,
                0 if (x.get("type") == "part" or not x.get("has_children")) else 1,
                0 if not x.get("protected") else 1,
                str(x.get("name") or ""),
            )
        )
        return items

    def mount_device(self, device: str) -> str:
        with self.lock:
            if self.running:
                raise RuntimeError("当前正在执行读写测试，请等待结束或停止后再挂载。")
        out = core_app._mount_or_unmount_device(device, unmount=False)
        self._log(f"[挂载] {out}")
        return out

    def unmount_device(self, device: str) -> str:
        with self.lock:
            if self.running:
                raise RuntimeError("当前正在执行读写测试，请等待结束或停止后再卸载。")
        rows = core_app.inventory()
        node = rows.get(device)
        if node and node.get("protected"):
            raise RuntimeError("拒绝卸载：该设备属于系统盘，禁止卸载！")
        out = core_app._mount_or_unmount_device(device, unmount=True)
        self._log(f"[卸载] {out}")
        return out

    def format_device(self, device: str, fstype: str, confirm_device: str, whole_disk: bool = False) -> str:
        with self.lock:
            if self.running:
                raise RuntimeError("当前正在执行读写测试，禁止格式化。")
        if confirm_device.strip() != device.strip():
            raise RuntimeError("安全二次确认不匹配：请输入与目标设备完全一致的路径。")
        if fstype not in ("ext4", "exfat"):
            raise RuntimeError("仅支持格式化为 ext4 或 exfat。")
        rows = core_app.inventory()
        node = rows.get(device)
        if not node:
            raise RuntimeError(f"未找到设备: {device}")
        if node.get("protected"):
            raise RuntimeError("严重安全拦截：系统盘及系统盘所属分区绝对禁止格式化！")
        if node.get("ro"):
            raise RuntimeError("目标设备处于只读状态，无法格式化。")
        identity = str(node.get("maj:min") or "")
        self._log(f"[格式化] 正在将 {device} 格式化为 {fstype} (whole_disk={whole_disk}) ...")
        core_app.format_partition(device, fstype, identity, whole_disk=whole_disk)
        self._log(f"[格式化] {device} ({fstype}) 格式化完成！")
        return f"已成功将 {device} 格式化为 {fstype}"

    def _recompute_kpis_from_report(self, rep: Dict[str, Any]) -> None:
        rounds = rep.get("rounds") or []
        seq_w, seq_r = [], []
        rnd_w_iops, rnd_r_iops = [], []
        rnd_r_p50, rnd_w_p99 = [], []
        mix_r, mix_w, utils = [], [], []
        last_int = "未运行"

        for entry in rounds:
            if entry.get("integrity"):
                last_int = str(entry["integrity"])
            for st in entry.get("stage_order") or []:
                skey = st["key"]
                d = entry.get(skey)
                if not isinstance(d, dict):
                    continue
                if d.get("disk_util_pct") is not None:
                    utils.append(float(d["disk_util_pct"]))
                is_rand = bool(st.get("is_random"))
                mode = st.get("mode", "")
                if not mode:
                    direction = st.get("direction", "")
                    bucket = st.get("kpi_bucket", "")
                    if direction == "mixed" or "mix" in skey:
                        mode = "randrw"
                    elif is_rand and (bucket == "write" or direction == "write" or "write" in skey):
                        mode = "randwrite"
                    elif is_rand and (bucket == "read" or direction == "read" or "read" in skey):
                        mode = "randread"
                    elif not is_rand and (bucket == "write" or skey == "write"):
                        mode = "write"
                    elif not is_rand and (bucket == "read" or skey == "read"):
                        mode = "read"
                if mode == "write" and not is_rand:
                    seq_w.append(float(d.get("MiB/s", 0)))
                elif mode == "read" and not is_rand:
                    seq_r.append(float(d.get("MiB/s", 0)))
                elif mode == "randwrite":
                    rnd_w_iops.append(float(d.get("IOPS", 0)))
                    if d.get("p99_latency_ms") is not None:
                        rnd_w_p99.append(float(d["p99_latency_ms"]))
                elif mode == "randread":
                    rnd_r_iops.append(float(d.get("IOPS", 0)))
                    if d.get("p50_latency_ms") is not None:
                        rnd_r_p50.append(float(d["p50_latency_ms"]))
                elif mode == "randrw":
                    if d.get("read_IOPS") is not None:
                        mix_r.append(float(d["read_IOPS"]))
                    if d.get("write_IOPS") is not None:
                        mix_w.append(float(d["write_IOPS"]))

        avg = lambda arr: round(sum(arr) / len(arr), 2) if arr else None
        sw = avg(seq_w)
        sr = avg(seq_r)
        self.kpis = {
            "seq_write_mib": sw,
            "seq_write_mb": round(mib_to_mb(sw), 1) if sw is not None else None,
            "seq_read_mib": sr,
            "seq_read_mb": round(mib_to_mb(sr), 1) if sr is not None else None,
            "rnd4k_write_iops": round(max(rnd_w_iops), 1) if rnd_w_iops else None,
            "rnd4k_read_iops": round(max(rnd_r_iops), 1) if rnd_r_iops else None,
            "rnd4k_read_p50_ms": round(sum(rnd_r_p50) / len(rnd_r_p50), 3) if rnd_r_p50 else None,
            "rnd4k_write_p99_ms": round(max(rnd_w_p99), 3) if rnd_w_p99 else None,
            "mix_read_iops": round(sum(mix_r) / len(mix_r), 1) if mix_r else None,
            "mix_write_iops": round(sum(mix_w) / len(mix_w), 1) if mix_w else None,
            "disk_util_pct": round(max(utils), 1) if utils else None,
            "integrity": last_int if rounds else str(rep.get("status") or "未运行"),
        }

    def start_benchmark(self, params: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            if self.running:
                raise RuntimeError("当前已有读写测试正在运行中，请先停止或等待完成。")

        device_path = str(params.get("device") or "").strip()
        profile_id = str(params.get("profile_id") or "five_stage").strip()
        media_tier = str(params.get("media_tier") or "auto").strip()
        size_mib = int(float(params.get("size_mib") or 512))
        rounds = int(params.get("rounds") or 1)
        runtime = int(params.get("runtime") or 10)
        force_native = bool(params.get("force_native", False))
        custom_opts = normalize_custom_options(params.get("custom_opts"))
        custom_opts["runtime"] = max(5, min(300, runtime))

        if size_mib < 1 or size_mib > 524288:
            raise RuntimeError("测试文件大小必须在 1 MiB ~ 524288 MiB (512 GiB) 之间。")
        if rounds < 1 or rounds > 1000:
            raise RuntimeError("测试轮数必须是 1 ~ 1000 之间的整数。")

        if self.demo_mode:
            devs = _build_demo_devices()
            target = next((d for d in devs if d["name"] == device_path), devs[0])
        else:
            if not sys.platform.startswith("linux"):
                raise RuntimeError("当前非 Linux 主机，无法直接执行真实磁盘 O_DIRECT 压测。")
            # 在锁外执行可能因掉盘阻塞的设备扫描与空间探测，避免锁死状态查询与停止接口
            rows = _call_with_timeout(core_app.inventory, 6.0, "扫描设备列表")
            if not device_path or device_path not in rows or not os.path.exists(device_path):
                raise RuntimeError(f"未找到目标设备 {device_path}，请先刷新设备列表并选择可写分区。")
            target = dict(rows[device_path])
            if target.get("ro"):
                raise RuntimeError(f"目标设备 {device_path} 处于只读状态，无法测试。")
            mount = target.get("writable_mount")
            if not mount or not os.path.exists(mount):
                raise RuntimeError(f"目标设备 {device_path} 尚未挂载或已离线，请先刷新并挂载后再开始测试。")
            size_bytes = size_mib * 1048576
            core_app.validate_file_size(target.get("fstype") or "", size_bytes)
            is_sys = bool(target.get("protected"))
            bench_parent = resolve_safe_bench_parent(mount, is_system_disk=is_sys)
            free_bytes = _call_with_timeout(
                lambda: shutil.disk_usage(bench_parent).free,
                5.0,
                "检测挂载点可用空间",
            )
            ok_space, _req, space_msg = check_system_disk_space_guard(free_bytes, size_bytes, is_system_disk=is_sys)
            if not ok_space:
                raise RuntimeError(space_msg)

        with self.lock:
            if self.running:
                raise RuntimeError("当前已有读写测试正在运行中，请先停止或等待完成。")

            self.cancel_ev.clear()
            self.run_seq += 1
            run_seq = self.run_seq
            self.running = True
            self.status = "RUNNING"
            self.progress_pct = 0.0
            self.current_round = 1
            self.total_rounds = rounds
            self.stage_index = 0
            self.total_stages = 0
            self.stage_key = ""
            self.stage_mode = ""
            self.stage_is_random = False
            self.stage_label = "正在初始化测试环境..."
            self.live_mib_s = 0.0
            self.live_mb_s = 0.0
            self.live_iops = 0.0
            self.live_series = []
            self.error_info = None
            self.started_mono = time.monotonic()
            self.elapsed_s = 0.0
            self.logs = []
            self.kpis = {k: (None if k != "integrity" else "测试中") for k in self.kpis}

            cfg = {
                "target": target,
                "profile_id": profile_id,
                "media_tier": media_tier,
                "size_mib": size_mib,
                "rounds": rounds,
                "runtime": custom_opts["runtime"],
                "force_native": force_native,
                "custom_opts": custom_opts,
            }
            self.worker_thread = threading.Thread(target=self._run_worker, args=(cfg, run_seq), daemon=True)
            self.worker_thread.start()
            return self.get_status()

    def stop_benchmark(self) -> Dict[str, Any]:
        self.cancel_ev.set()
        with self.lock:
            proc = self.active_proc
            worker = self.worker_thread
            run_seq = self.run_seq
            if self.running:
                self.stage_label = "正在停止测试..."
        if proc is not None:
            core_app.stop_process(proc)
        self._log("[停止] 收到用户停止指令，正在中断 I/O 并安全清理临时测试文件...")
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.5)
        if worker is not None and worker.is_alive():
            with self.lock:
                if self.run_seq == run_seq and self.running:
                    self.running = False
                    self.status = "CANCELLED"
                    self.active_proc = None
                    self.stage_label = "已强制停止（设备可能已离线）"
                    self.elapsed_s = round(time.monotonic() - self.started_mono, 1) if self.started_mono else self.elapsed_s
            self._log("[停止] 底层 I/O 未在 2.5s 内响应，已强制释放控制台状态。")
        return self.get_status()

    def _run_fio_stage(self, stage: Dict[str, Any], path: Path, size: int, on_sample) -> Dict[str, Any]:
        fargs = core_app.fio_args(
            path,
            size,
            stage["mode"],
            bs=stage["bs"],
            iodepth=stage["iodepth"],
            numjobs=stage["numjobs"],
            ioengine=stage["ioengine"],
            verify_write=stage["verify_write"],
            time_based=stage["time_based"],
            runtime=stage["runtime"],
            rwmixread=stage["rwmixread"],
        )
        with tempfile.TemporaryDirectory(prefix="thor-web-fio-") as tmp:
            out_p = Path(tmp) / "out.json"
            with out_p.open("w", encoding="utf-8") as out, out_p.open("r", encoding="utf-8") as rdr:
                proc = subprocess.Popen(
                    fargs + ["--status-interval=1"],
                    stdout=out,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                with self.lock:
                    self.active_proc = proc
                buf = ""
                latest = None
                prev_b = 0
                prev_ms = 0
                direction = stage["direction"]

                def consume() -> None:
                    nonlocal buf, latest, prev_b, prev_ms
                    buf += rdr.read()
                    snaps, buf = core_app.decode_fio_updates(buf)
                    for snap in snaps:
                        if not snap.get("jobs"):
                            continue
                        latest = snap
                        if direction == "mixed":
                            bc = sum(j.get("read", {}).get("io_bytes", 0) + j.get("write", {}).get("io_bytes", 0) for j in snap["jobs"])
                            rt = max(max(j.get("read", {}).get("runtime", 0), j.get("write", {}).get("runtime", 0)) for j in snap["jobs"])
                            iops_now = sum(float(j.get("read", {}).get("iops", 0)) + float(j.get("write", {}).get("iops", 0)) for j in snap["jobs"])
                        else:
                            bc = sum(j.get(direction, {}).get("io_bytes", 0) for j in snap["jobs"])
                            rt = max(j.get(direction, {}).get("runtime", 0) for j in snap["jobs"])
                            iops_now = sum(float(j.get(direction, {}).get("iops", 0)) for j in snap["jobs"])
                        if rt > prev_ms and bc >= prev_b:
                            mib_s = (bc - prev_b) / (rt - prev_ms) * 1000.0 / 1048576.0
                            on_sample({
                                "seconds": round(rt / 1000.0, 2),
                                "interval_seconds": round((rt - prev_ms) / 1000.0, 2),
                                "bytes": bc,
                                "MiB/s": round(mib_s, 2),
                                "IOPS": round(iops_now, 1),
                            })
                            prev_b = bc
                            prev_ms = rt

                try:
                    while proc.poll() is None:
                        if self.cancel_ev.is_set():
                            core_app.stop_process(proc)
                            raise RuntimeError("测试已被用户手动停止")
                        consume()
                        time.sleep(0.25)
                    consume()
                    _, err_txt = proc.communicate(timeout=5)
                finally:
                    with self.lock:
                        self.active_proc = None

                if self.cancel_ev.is_set():
                    raise RuntimeError("测试已被用户手动停止")
                if proc.returncode != 0 or latest is None:
                    raise RuntimeError((err_txt or f"fio 执行失败 (exit={proc.returncode})").strip())
                return latest

    def _run_demo_worker(self, cfg: Dict[str, Any]) -> None:
        """Windows 演示模式：快速模拟完整五阶段流程供前端验收测试。"""
        import random

        target = cfg["target"]
        stages = build_five_stage_plan(runtime_sec=3, use_fio=False, media_tier=cfg["media_tier"], device_info=target)
        report: Dict[str, Any] = {
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "app_version": APP_VERSION,
            "device": target,
            "media_tier": resolve_effective_tier(cfg["media_tier"], target),
            "media_tier_requested": cfg["media_tier"],
            "file_bytes": cfg["size_mib"] * 1048576,
            "fio_version": "demo-simulator",
            "system": platform.platform(),
            "requested_rounds": cfg["rounds"],
            "profile_id": cfg["profile_id"],
            "profile_name": BENCH_PROFILES.get(cfg["profile_id"], BENCH_PROFILES["five_stage"])["name"],
            "profile_authority": "演示模拟模式",
            "parameters": "演示模拟数据（仅用于离线前端预览）",
            "rounds": [],
            "status": "RUNNING",
        }
        with self.lock:
            self.current_report = report
            self.total_stages = len(stages)

        for r_idx in range(cfg["rounds"]):
            entry: Dict[str, Any] = {"round": r_idx + 1, "stage_order": []}
            report["rounds"].append(entry)
            for s_idx, st in enumerate(stages, 1):
                if self.cancel_ev.is_set():
                    raise RuntimeError("测试已被用户手动停止")
                skey = st["key"]
                entry["stage_order"].append({
                    "key": skey, "label": st["label"], "mode": st["mode"], "kpi_bucket": st["kpi_bucket"],
                    "bs": st["bs"], "iodepth": st["iodepth"], "numjobs": 1,
                    "ioengine": "demo", "time_based": st["time_based"], "is_random": st["is_random"], "direction": st["direction"],
                })
                entry[skey + "_samples"] = []
                with self.lock:
                    self.stage_index = s_idx
                    self.stage_key = skey
                    self.stage_mode = st["mode"]
                    self.stage_is_random = bool(st["is_random"])
                    self.stage_label = st["label"]
                    self.live_series = []
                base = 1850.0 if skey == "write" else (2600.0 if skey == "read" else (2400.0 if skey == "verify" else 220.0))
                for t in range(1, 5):
                    if self.cancel_ev.is_set():
                        raise RuntimeError("测试已被用户手动停止")
                    val = round(base * (0.94 + random.random() * 0.12), 2)
                    smp = {"seconds": float(t), "interval_seconds": 1.0, "bytes": int(val * 1048576 * t), "MiB/s": val}
                    entry[skey + "_samples"].append(smp)
                    with self.lock:
                        self.live_mib_s = val
                        self.live_mb_s = round(mib_to_mb(val), 1)
                        self.live_series.append({"t": float(t), "mib": val, "mb": round(mib_to_mb(val), 1)})
                        self.progress_pct = round(min(99.5, ((r_idx * len(stages) + s_idx - 1 + t / 4.0) / (cfg["rounds"] * len(stages))) * 100), 1)
                    time.sleep(0.2)
                is_rand = st["is_random"]
                entry[skey] = {
                    "MiB/s": base,
                    "MB/s": round(mib_to_mb(base), 1),
                    "IOPS": round(base * 256 if is_rand else base, 1),
                    "read_IOPS": round(base * 180, 1) if st["direction"] == "mixed" else None,
                    "write_IOPS": round(base * 76, 1) if st["direction"] == "mixed" else None,
                    "bytes": cfg["size_mib"] * 1048576,
                    "seconds": 4.0,
                    "mean_latency_ms": 0.18 if is_rand else 1.2,
                    "p50_latency_ms": 0.12 if is_rand else 0.9,
                    "p99_latency_ms": 0.65 if is_rand else 3.1,
                    "max_latency_ms": 2.4 if is_rand else 8.5,
                    "disk_util_pct": 96.4,
                }
                entry[skey + "_stability"] = analyze_samples(entry[skey + "_samples"])
                self._recompute_kpis_from_report(report)
            entry["integrity"] = "PASS"
            entry["diagnostics"] = evaluate_five_stage_diagnostics(entry, media_tier=report["media_tier"], device_info=target)

        report["status"] = "PASS"
        report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        report["cleanup"] = "演示模式无需清理"
        self._persist_report(report)

    def _persist_report(self, report: Dict[str, Any]) -> None:
        ts = time.strftime("%Y%m%d_%H%M%S")
        dev_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(str((report.get("device") or {}).get("name") or "disk")).name)
        rep_id = f"bench_{ts}_{dev_tag}"
        json_path = self.reports_dir / f"{rep_id}.json"
        html_path = self.reports_dir / f"{rep_id}.html"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        html_path.write_text(build_html(report), encoding="utf-8")
        with self.lock:
            self.current_report = report
            self.current_report_id = rep_id
        self._log(f"[报告] 已自动保存权威测试报告：{json_path.name} / {html_path.name}")

    def _run_worker(self, cfg: Dict[str, Any], run_seq: int = 0) -> None:
        temp_dir: Optional[Path] = None
        report: Optional[Dict[str, Any]] = None
        try:
            if self.demo_mode:
                self._run_demo_worker(cfg)
                with self.lock:
                    self.status = "PASS"
                    self.progress_pct = 100.0
                    self.stage_label = "演示压测完成"
                return

            target = cfg["target"]
            size_bytes = cfg["size_mib"] * 1048576
            mount = target["writable_mount"]
            is_sys = bool(target.get("protected"))
            bench_parent = resolve_safe_bench_parent(mount, is_system_disk=is_sys)

            has_fio = bool(shutil.which("fio")) and not cfg["force_native"]
            if has_fio:
                fio_ver = core_app.command(["fio", "--version"]).strip()
                avail_eng = detect_fio_engines()
            else:
                fio_ver = "native-odirect-1.0 (Linux mmap + O_DIRECT + fsync)"
                avail_eng = {"native-odirect"}

            eff_tier = resolve_effective_tier(cfg["media_tier"], target)
            tier_meta = MEDIA_TIERS.get(eff_tier, MEDIA_TIERS["usb"])
            pid = cfg["profile_id"] if cfg["profile_id"] in BENCH_PROFILES else "five_stage"

            if pid == "five_stage":
                stages = build_five_stage_plan(
                    runtime_sec=cfg["runtime"],
                    use_fio=has_fio,
                    engines=avail_eng,
                    media_tier=cfg["media_tier"],
                    device_info=target,
                )
                profile_name = f"NVMe / eMMC 五项综合评估 · {tier_meta['short']}"
                profile_auth = "O_DIRECT 绕缓存 + /proc/diskstats util% + P50/P99 延迟 + CRC32 校验"
                param_desc = (
                    f"介质档位: {tier_meta['name']} / 1M 顺序写/读 (+CRC32) + "
                    f"4K 随机写/读 ({cfg['runtime']}s) + 4K 7:3 混合读写 ({cfg['runtime']}s) · O_DIRECT · end_fsync"
                )
            else:
                pmeta = BENCH_PROFILES[pid]
                stages = build_stage_plan(
                    pid,
                    custom_opts=cfg["custom_opts"],
                    available_engines=avail_eng if has_fio else {"psync"},
                    media_tier=cfg["media_tier"],
                    device_info=target,
                )
                if not has_fio:
                    for s in stages:
                        s["ioengine"] = "native-odirect"
                        s["iodepth"] = 1
                profile_name = pmeta["name"]
                profile_auth = pmeta["authority"]
                param_desc = profile_parameters_text(
                    pid,
                    custom_opts=cfg["custom_opts"],
                    available_engines=avail_eng,
                    media_tier=cfg["media_tier"],
                    device_info=target,
                )

            report = {
                "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "app_version": APP_VERSION,
                "device": target,
                "media_tier": eff_tier,
                "media_tier_requested": cfg["media_tier"],
                "file_bytes": size_bytes,
                "fio_version": fio_ver,
                "system": platform.platform(),
                "requested_rounds": cfg["rounds"],
                "profile_id": pid,
                "profile_name": profile_name,
                "profile_authority": profile_auth,
                "parameters": param_desc,
                "rounds": [],
                "status": "RUNNING",
            }
            with self.lock:
                self.current_report = report
                self.total_stages = len(stages)

            self._log(
                f"[开始测试] 目标={target['name']} ({'系统盘安全模式' if is_sys else '数据盘'}) | "
                f"方案={profile_name} | 文件={cfg['size_mib']} MiB × {cfg['rounds']} 轮 | 引擎={fio_ver}"
            )
            temp_dir = Path(tempfile.mkdtemp(prefix=".thor-bench-", dir=bench_parent))
            test_file = temp_dir / "test.bin"
            self._log(f"[测试目录] 已创建隔离临时测试目录：{temp_dir}")

            completed_stages = 0
            for r_idx in range(cfg["rounds"]):
                if self.cancel_ev.is_set():
                    raise RuntimeError("测试已被用户手动停止")
                with self.lock:
                    self.current_round = r_idx + 1
                self._log(f">>> 第 {r_idx + 1} / {cfg['rounds']} 轮开始")
                entry: Dict[str, Any] = {"round": r_idx + 1, "stage_order": []}
                report["rounds"].append(entry)
                has_verify = False

                for s_idx, st in enumerate(stages, 1):
                    if self.cancel_ev.is_set():
                        raise RuntimeError("测试已被用户手动停止")
                    skey = st["key"]
                    label = st["label"]
                    direction = st["direction"]
                    if st["mode"] == "verify":
                        has_verify = True

                    entry["stage_order"].append({
                        "key": skey,
                        "label": label,
                        "mode": st["mode"],
                        "kpi_bucket": st["kpi_bucket"],
                        "bs": st["bs"],
                        "iodepth": st["iodepth"],
                        "numjobs": st["numjobs"],
                        "ioengine": st["ioengine"],
                        "time_based": st["time_based"],
                        "is_random": st["is_random"],
                        "direction": direction,
                    })
                    entry[skey + "_samples"] = []

                    with self.lock:
                        self.stage_index = s_idx
                        self.stage_key = skey
                        self.stage_mode = st["mode"]
                        self.stage_is_random = bool(st["is_random"])
                        self.stage_label = f"第 {r_idx + 1}/{cfg['rounds']} 轮 · {label}"
                        self.live_series = []
                        self.live_mib_s = 0.0
                        self.live_mb_s = 0.0
                        self.live_iops = 0.0

                    self._log(f"  [{s_idx}/{len(stages)}] 执行 {label} ({st['bs']} Q{st['iodepth']}T{st['numjobs']} · {st['ioengine']})")

                    def _on_sample(smp: Dict[str, Any], _sk=skey, _st=st, _comp=completed_stages) -> None:
                        entry[_sk + "_samples"].append(smp)
                        mib = float(smp.get("MiB/s", 0.0))
                        mb = round(mib_to_mb(mib), 1)
                        sec = float(smp.get("seconds", 0.0))
                        if _st["time_based"] and _st.get("runtime"):
                            frac = min(1.0, sec / max(1.0, float(_st["runtime"])))
                            pct = min(99.8, ((_comp + frac) / max(1, len(stages) * cfg["rounds"])) * 100.0)
                        else:
                            pct = core_app.test_progress(_comp, int(smp.get("bytes", 0)), size_bytes, cfg["rounds"], stages_per_round=len(stages))
                        with self.lock:
                            self.live_mib_s = round(mib, 2)
                            self.live_mb_s = mb
                            if smp.get("IOPS") is not None:
                                self.live_iops = float(smp["IOPS"])
                            self.progress_pct = round(pct, 1)
                            self.elapsed_s = round(time.monotonic() - self.started_mono, 1)
                            self.live_series.append({"t": round(sec, 2), "mib": round(mib, 2), "mb": mb})
                            if len(self.live_series) > 600:
                                self.live_series = self.live_series[-600:]

                    tracker = DiskStatsTracker(target["name"], target.get("ancestors"))
                    tracker.start()
                    if has_fio:
                        raw_res = self._run_fio_stage(st, test_file, size_bytes, _on_sample)
                    else:
                        raw_res = run_native_odirect_stage(
                            test_file,
                            size_bytes,
                            st["mode"],
                            bs=st["bs"],
                            verify_write=st["verify_write"],
                            time_based=st["time_based"],
                            runtime=st["runtime"],
                            rwmixread=st["rwmixread"] or 70,
                            cancel_event=self.cancel_ev,
                            on_sample=_on_sample,
                        )
                    util_stats = tracker.stop()
                    summary = extract_stage_summary(raw_res, direction)
                    summary.update(util_stats)
                    entry[skey] = summary
                    entry[skey + "_stability"] = analyze_samples(entry[skey + "_samples"])
                    completed_stages += 1

                    with self.lock:
                        self.progress_pct = round(min(99.5, (completed_stages / max(1, len(stages) * cfg["rounds"])) * 100.0), 1)
                        self._recompute_kpis_from_report(report)

                    util_txt = f" | util {summary['disk_util_pct']:.1f}%" if summary.get("disk_util_pct") is not None else ""
                    p99_txt = f" | P99 {summary['p99_latency_ms']:.2f}ms" if summary.get("p99_latency_ms") is not None else ""
                    self._log(
                        f"    ✓ 完成：{summary['MiB/s']:.2f} MiB/s ({summary['MB/s']:.1f} MB/s) | "
                        f"IOPS {summary['IOPS']:.1f}{util_txt}{p99_txt} ({summary['seconds']:.2f}s)"
                    )

                entry["integrity"] = "PASS" if has_verify else "未启用校验"
                entry["diagnostics"] = evaluate_five_stage_diagnostics(entry, media_tier=eff_tier, device_info=target)
                with self.lock:
                    self._recompute_kpis_from_report(report)

            # 安全清理测试文件
            if temp_dir and temp_dir.exists():
                core_app.cleanup_test_file(temp_dir)
                report["cleanup"] = f"已安全删除临时测试文件及目录 ({temp_dir.name})"
                self._log(f"[清理] {report['cleanup']}")
                temp_dir = None

            report["status"] = "PASS"
            report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            self._persist_report(report)
            with self.lock:
                if self.run_seq == run_seq:
                    self.status = "PASS"
                    self.progress_pct = 100.0
                    self.stage_label = "全部阶段测试完成 (PASS)"
                    self.elapsed_s = round(time.monotonic() - self.started_mono, 1)
            self._log("[完成] 读写测试全部阶段已通过并生成报告！")
        except Exception as exc:
            cancelled = self.cancel_ev.is_set() or "手动停止" in str(exc)
            fb = core_app.error_feedback(exc)
            self._log(f"[{'已停止' if cancelled else '异常'}] {fb['title']}：{fb['detail']}")
            if temp_dir and temp_dir.exists():
                try:
                    core_app.cleanup_test_file(temp_dir)
                    cleanup_msg = f"中断后已清理临时测试目录 ({temp_dir.name})"
                    self._log(f"[清理] {cleanup_msg}")
                except Exception as ce:
                    cleanup_msg = f"临时目录清理异常: {ce} ({temp_dir})"
                    self._log(f"[清理警告] {cleanup_msg}")
            else:
                cleanup_msg = "无残留临时文件"
            if report is not None:
                report["status"] = "CANCELLED" if cancelled else "FAIL"
                report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                report["error"] = str(exc)
                report["cleanup"] = cleanup_msg
                try:
                    self._persist_report(report)
                except Exception:
                    pass
            with self.lock:
                if self.run_seq == run_seq:
                    self.status = "CANCELLED" if cancelled else "FAIL"
                    self.stage_label = "测试已手动停止" if cancelled else f"测试失败: {fb['title']}"
                    self.error_info = None if cancelled else fb
                    self.elapsed_s = round(time.monotonic() - self.started_mono, 1)
        finally:
            with self.lock:
                if self.run_seq == run_seq:
                    self.running = False
                    self.active_proc = None

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            elapsed = round(time.monotonic() - self.started_mono, 1) if self.running and self.started_mono else self.elapsed_s
            return {
                "running": self.running,
                "status": self.status,
                "progress_pct": self.progress_pct,
                "current_round": self.current_round,
                "total_rounds": self.total_rounds,
                "stage_index": self.stage_index,
                "total_stages": self.total_stages,
                "stage_key": self.stage_key,
                "stage_mode": self.stage_mode,
                "stage_is_random": self.stage_is_random,
                "stage_label": self.stage_label,
                "live_mib_s": self.live_mib_s,
                "live_mb_s": self.live_mb_s,
                "live_iops": self.live_iops,
                "elapsed_s": elapsed,
                "live_series": list(self.live_series),
                "kpis": dict(self.kpis),
                "logs": list(self.logs[-300:]),
                "error_info": self.error_info,
                "report_id": self.current_report_id,
                "report": self.current_report,
            }

    def list_history_reports(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for p in sorted(self.reports_dir.glob("bench_*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:40]:
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                dev = data.get("device") or {}
                out.append({
                    "id": p.stem,
                    "started": data.get("started", ""),
                    "finished": data.get("finished", ""),
                    "status": data.get("status", ""),
                    "device_name": dev.get("name", ""),
                    "device_model": dev.get("model", ""),
                    "profile_name": data.get("profile_name", ""),
                    "file_mib": round(float(data.get("file_bytes", 0)) / 1048576.0, 0),
                    "rounds": data.get("requested_rounds", 1),
                })
            except Exception:
                continue
        return out

    def load_report_by_id(self, rep_id: str) -> Dict[str, Any]:
        safe = Path(rep_id).name
        p = self.reports_dir / f"{safe}.json"
        if not p.is_file():
            raise FileNotFoundError(f"找不到历史报告: {safe}")
        return json.loads(p.read_text(encoding="utf-8", errors="replace"))


CTRL: Optional[BenchmarkController] = None


class ThorBenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_bytes(self, payload: bytes, content_type: str, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(raw, "application/json; charset=utf-8", status=status)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def do_GET(self) -> None:  # noqa: N802
        assert CTRL is not None
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)

        try:
            if path == "/api/health":
                eng = _detect_engine_info()
                return self._send_json({
                    "ok": True,
                    "app": "thor-disk-bench",
                    "name": "读写测试上位机",
                    "version": APP_VERSION,
                    "hostname": platform.node(),
                    "board_model": _read_board_model(),
                    "os": _read_os_pretty(),
                    "arch": platform.machine(),
                    "kernel": platform.release(),
                    "is_root": core_app._is_root(),
                    "demo_mode": CTRL.demo_mode,
                    **eng,
                })

            if path == "/api/meta":
                return self._send_json({
                    "ok": True,
                    "profile_order": list(PROFILE_ORDER),
                    "profiles": BENCH_PROFILES,
                    "default_custom": DEFAULT_CUSTOM_OPTIONS,
                    "tier_order": list(MEDIA_TIER_ORDER),
                    "tiers": MEDIA_TIERS,
                    "glossary": PARAMETER_GLOSSARY,
                    "standards": STANDARD_TESTS_EXPLAINED,
                    "comparison": NVME_VS_EMMC_COMPARISON,
                })

            if path == "/api/devices":
                return self._send_json({"ok": True, "fp": CTRL.device_fingerprint(), "devices": CTRL.list_devices()})

            if path == "/api/devices/poll":
                fp = (qs.get("fp") or [""])[0].strip()
                cur_fp = CTRL.device_fingerprint()
                if fp and cur_fp == fp:
                    return self._send_json({"ok": True, "changed": False, "fp": cur_fp})
                devs = _call_with_timeout(CTRL.list_devices, 6.0, "扫描设备列表")
                return self._send_json({"ok": True, "changed": True, "fp": cur_fp, "devices": devs})

            if path == "/api/bench/status":
                return self._send_json({"ok": True, **CTRL.get_status()})

            if path == "/api/reports":
                return self._send_json({"ok": True, "reports": CTRL.list_history_reports()})

            if path.startswith("/api/reports/"):
                rep_id = path.split("/api/reports/", 1)[1].strip("/")
                rep = CTRL.load_report_by_id(rep_id)
                return self._send_json({"ok": True, "id": rep_id, "report": rep})

            if path == "/api/export/html":
                rep_id = (qs.get("id") or [""])[0].strip()
                rep = CTRL.load_report_by_id(rep_id) if rep_id else CTRL.current_report
                if not rep:
                    return self._send_json({"ok": False, "error": "当前尚无可导出的测试报告"}, status=404)
                html_str = build_html(rep)
                fname = f"{rep_id or CTRL.current_report_id or 'thor_disk_bench_report'}.html"
                return self._send_bytes(
                    html_str.encode("utf-8"),
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                )

            if path == "/api/export/json":
                rep_id = (qs.get("id") or [""])[0].strip()
                rep = CTRL.load_report_by_id(rep_id) if rep_id else CTRL.current_report
                if not rep:
                    return self._send_json({"ok": False, "error": "当前尚无可导出的测试报告"}, status=404)
                fname = f"{rep_id or CTRL.current_report_id or 'thor_disk_bench_report'}.json"
                return self._send_bytes(
                    json.dumps(rep, ensure_ascii=False, indent=2).encode("utf-8"),
                    "application/json; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                )

            # 静态前端资源
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            fpath = (WEB_DIR / rel).resolve()
            if not str(fpath).startswith(str(WEB_DIR.resolve())) or not fpath.is_file():
                # 兜底支持根目录 mscape_logo.png
                if rel == "mscape_logo.png" and (ROOT / "mscape_logo.png").is_file():
                    fpath = ROOT / "mscape_logo.png"
                else:
                    return self._send_json({"ok": False, "error": "Not Found"}, status=404)
            ctype, _ = mimetypes.guess_type(str(fpath))
            if not ctype:
                ctype = "application/octet-stream"
            elif ctype.startswith(("text/", "application/javascript")):
                ctype += "; charset=utf-8"
            return self._send_bytes(fpath.read_bytes(), ctype)
        except Exception as exc:
            traceback.print_exc()
            return self._send_json({"ok": False, "error": str(exc)}, status=500)

    def do_POST(self) -> None:  # noqa: N802
        assert CTRL is not None
        path = unquote(urlparse(self.path).path)
        try:
            body = self._read_json()
            if path == "/api/bench/start":
                st = CTRL.start_benchmark(body)
                return self._send_json({"ok": True, **st})
            if path == "/api/bench/stop":
                st = CTRL.stop_benchmark()
                return self._send_json({"ok": True, **st})
            if path == "/api/device/mount":
                msg = CTRL.mount_device(str(body.get("device") or ""))
                return self._send_json({"ok": True, "message": msg, "fp": CTRL.device_fingerprint(), "devices": CTRL.list_devices()})
            if path == "/api/device/unmount":
                msg = CTRL.unmount_device(str(body.get("device") or ""))
                return self._send_json({"ok": True, "message": msg, "fp": CTRL.device_fingerprint(), "devices": CTRL.list_devices()})
            if path == "/api/device/format":
                msg = CTRL.format_device(
                    device=str(body.get("device") or ""),
                    fstype=str(body.get("fstype") or "ext4"),
                    confirm_device=str(body.get("confirm_device") or ""),
                    whole_disk=bool(body.get("whole_disk", False)),
                )
                return self._send_json({"ok": True, "message": msg, "fp": CTRL.device_fingerprint(), "devices": CTRL.list_devices()})
            return self._send_json({"ok": False, "error": f"未知接口: {path}"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            return self._send_json({"ok": False, "error": str(exc), "feedback": core_app.error_feedback(exc)}, status=400)


def main(argv: Optional[List[str]] = None) -> int:
    global CTRL
    parser = argparse.ArgumentParser(description="Thor Disk Bench 读写测试板端 Web 服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址 (默认 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8692, help="监听端口 (默认 8692)")
    parser.add_argument("--demo", action="store_true", help="演示模拟模式（仅用于 Windows 无板卡预览）")
    args = parser.parse_args(argv)

    CTRL = BenchmarkController(demo_mode=args.demo)
    srv = ThreadingHTTPServer((args.host, args.port), ThorBenchHandler)
    print(f"[Thor Disk Bench Web] 读写测试服务已启动: http://{args.host}:{args.port} (v{APP_VERSION})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if CTRL.running:
            CTRL.stop_benchmark()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
