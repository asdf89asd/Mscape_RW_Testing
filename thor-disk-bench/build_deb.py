"""Build a cross-platform Debian (.deb) package for Thor Disk Bench (Web :8692 + Desktop + CLI)."""
from __future__ import annotations

import argparse
import io
import json
import re
import tarfile
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
VERSION = "1.8.4"
OUT = ROOT / "dist"


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def add_bytes(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tar.addfile(info, io.BytesIO(data))


def make_tar_gz(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        directories = set()
        for name, _, _ in entries:
            parts = name.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                directories.add("/".join(parts[:i]))
        for directory in sorted(directories, key=lambda p: (p.count("/"), p)):
            info = tarfile.TarInfo(directory + "/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            tar.addfile(info)
        for name, data, mode in entries:
            add_bytes(tar, name, data, mode)
    return buf.getvalue()


def ar_member(name: str, data: bytes) -> bytes:
    header = f"{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8}{len(data):<10}`\n".encode("ascii")
    if len(header) != 60:
        raise RuntimeError("invalid ar header")
    return header + data + (b"\n" if len(data) % 2 else b"")


def _read_version() -> str:
    srv = (ROOT / "server.py").read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']', srv, re.M)
    return m.group(1).strip() if m else VERSION


def build_deb(version: Optional[str] = None) -> Path:
    ver = version or _read_version()
    OUT.mkdir(exist_ok=True)

    launch_root = _lf(
        (
            "#!/bin/sh\n"
            "set -e\n"
            "PY=/usr/bin/python3\n"
            '[ -x "$PY" ] || PY="$(command -v python3)"\n'
            'MODE="$1"\n'
            "shift || true\n"
            'if [ "$MODE" = "cli" ]; then\n'
            '    exec "$PY" /opt/thor-disk-bench/emmc_nvme_5stage_bench.py "$@"\n'
            'elif [ "$MODE" = "server" ]; then\n'
            '    exec "$PY" /opt/thor-disk-bench/server.py "$@"\n'
            "else\n"
            '    exec "$PY" /opt/thor-disk-bench/app.py "$@"\n'
            "fi\n"
        ).encode("utf-8")
    )

    systemd_service = _lf(
        (
            "[Unit]\n"
            "Description=Thor Disk Bench Storage Benchmark Web Service (:8692)\n"
            "After=network.target local-fs.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "User=root\n"
            "WorkingDirectory=/opt/thor-disk-bench\n"
            "ExecStart=/usr/bin/python3 /opt/thor-disk-bench/server.py --host 0.0.0.0 --port 8692\n"
            "Restart=on-failure\n"
            "RestartSec=2\n"
            "Environment=PYTHONUNBUFFERED=1\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ).encode("utf-8")
    )

    plugin_manifest = _lf(
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "thor-disk-bench",
                    "name": "读写测试上位机",
                    "package_name": "thor-disk-bench",
                    "version": ver,
                    "category": "存储测试",
                    "description": "eMMC / NVMe / USB 五阶段读写性能压测、O_DIRECT 绕缓存与 CRC32 完整性校验",
                    "service_name": "thor-disk-bench.service",
                    "web_port": 8692,
                    "web_path": "/",
                    "launch_mode": "web",
                    "remote_install_dir": "/opt/thor-disk-bench",
                    "desktop_cmd": "thor-disk-bench",
                    "window_size": [1460, 920],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
    )

    polkit_policy = _lf(
        (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"\n'
            ' "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">\n'
            "<policyconfig>\n"
            '  <action id="com.thor.diskbench.pkexec.run">\n'
            "    <description>Run Thor Disk Bench with root privileges</description>\n"
            '    <description xml:lang="zh_CN">以 root 管理员权限运行 Thor 磁盘读写测试上位机</description>\n'
            "    <message>Authentication is required to run Thor Disk Bench with root permissions</message>\n"
            '    <message xml:lang="zh_CN">需要输入管理员密码以 root 权限启动 Thor 磁盘读写测试上位机</message>\n'
            "    <defaults>\n"
            "      <allow_any>auth_admin</allow_any>\n"
            "      <allow_inactive>auth_admin</allow_inactive>\n"
            "      <allow_active>auth_admin_keep</allow_active>\n"
            "    </defaults>\n"
            '    <annotate key="org.freedesktop.policykit.exec.path">/opt/thor-disk-bench/launch_root.sh</annotate>\n'
            '    <annotate key="org.freedesktop.policykit.exec.allow_gui">true</annotate>\n'
            "  </action>\n"
            "</policyconfig>\n"
        ).encode("utf-8")
    )

    text_exts = {".py", ".html", ".css", ".js", ".json", ".md", ".txt", ".sh", ".svg"}
    data_entries: list[tuple[str, bytes, int]] = [
        ("opt/thor-disk-bench/app.py", _lf((ROOT / "app.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/server.py", _lf((ROOT / "server.py").read_bytes()), 0o755),
        ("opt/thor-disk-bench/desktop_app.py", _lf((ROOT / "desktop_app.py").read_bytes()), 0o755),
        ("opt/thor-disk-bench/bench_guide.py", _lf((ROOT / "bench_guide.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/bench_profiles.py", _lf((ROOT / "bench_profiles.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/reporting.py", _lf((ROOT / "reporting.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/storage_engine.py", _lf((ROOT / "storage_engine.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/emmc_nvme_5stage_bench.py", _lf((ROOT / "emmc_nvme_5stage_bench.py").read_bytes()), 0o755),
        ("opt/thor-disk-bench/ui_support.py", _lf((ROOT / "ui_support.py").read_bytes()), 0o644),
        ("opt/thor-disk-bench/参数与标准测试指南.md", _lf((ROOT / "参数与标准测试指南.md").read_bytes()), 0o644),
        ("opt/thor-disk-bench/launch_root.sh", launch_root, 0o755),
    ]
    if (ROOT / "mscape_logo.png").is_file():
        data_entries.append(("opt/thor-disk-bench/mscape_logo.png", (ROOT / "mscape_logo.png").read_bytes(), 0o644))

    web_dir = ROOT / "web"
    for fpath in sorted(web_dir.rglob("*")):
        if not fpath.is_file():
            continue
        rel = fpath.relative_to(ROOT).as_posix()
        raw = fpath.read_bytes()
        if fpath.suffix.lower() in text_exts:
            raw = _lf(raw)
        data_entries.append((f"opt/thor-disk-bench/{rel}", raw, 0o644))

    wrapper = _lf(
        (
            "#!/bin/sh\n"
            "PY=/usr/bin/python3\n"
            '[ -x "$PY" ] || PY="$(command -v python3)"\n'
            'case "${1:-}" in\n'
            "    -h|--help|--explain)\n"
            '        exec "$PY" /opt/thor-disk-bench/app.py "$@"\n'
            "        ;;\n"
            "    --server)\n"
            "        shift\n"
            '        exec "$PY" /opt/thor-disk-bench/server.py "$@"\n'
            "        ;;\n"
            "    --tk)\n"
            "        shift\n"
            '        exec "$PY" /opt/thor-disk-bench/app.py "$@"\n'
            "        ;;\n"
            "    --cli|--list|--device|-d|--profile|-p|--media-tier)\n"
            '        if [ "$(id -u)" -eq 0 ]; then\n'
            '            exec /opt/thor-disk-bench/launch_root.sh cli "$@"\n'
            "        fi\n"
            "        if command -v sudo >/dev/null 2>&1; then\n"
            '            exec sudo -E /opt/thor-disk-bench/launch_root.sh cli "$@"\n'
            "        fi\n"
            '        exec "$PY" /opt/thor-disk-bench/emmc_nvme_5stage_bench.py "$@"\n'
            "        ;;\n"
            "esac\n"
            '# 默认桌面模式：优先打开板端 :8692 Web 独立桌面窗口（免密码，复用常驻 root 服务）\n'
            'if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then\n'
            '    exec "$PY" /opt/thor-disk-bench/desktop_app.py "http://127.0.0.1:8692"\n'
            "fi\n"
            'exec "$PY" /opt/thor-disk-bench/emmc_nvme_5stage_bench.py "$@"\n'
        ).encode("utf-8")
    )

    cli_wrapper = _lf(
        (
            "#!/bin/sh\n"
            "PY=/usr/bin/python3\n"
            '[ -x "$PY" ] || PY="$(command -v python3)"\n'
            'case "${1:-}" in\n'
            "    -h|--help|--explain)\n"
            '        exec "$PY" /opt/thor-disk-bench/emmc_nvme_5stage_bench.py "$@"\n'
            "        ;;\n"
            "esac\n"
            'if [ "$(id -u)" -eq 0 ]; then\n'
            '    exec /opt/thor-disk-bench/launch_root.sh cli "$@"\n'
            "fi\n"
            'ORIG_USER="$(id -un 2>/dev/null || echo "")"\n'
            'ORIG_UID="$(id -u 2>/dev/null || echo 0)"\n'
            'ORIG_GID="$(id -g 2>/dev/null || echo 0)"\n'
            'ORIG_HOME="${HOME:-}"\n'
            "if command -v sudo >/dev/null 2>&1; then\n"
            '    exec sudo -E env \\\n'
            '        THOR_ORIGIN_USER="$ORIG_USER" \\\n'
            '        THOR_ORIGIN_UID="$ORIG_UID" \\\n'
            '        THOR_ORIGIN_GID="$ORIG_GID" \\\n'
            '        THOR_ORIGIN_HOME="$ORIG_HOME" \\\n'
            '        /opt/thor-disk-bench/launch_root.sh cli "$@"\n'
            "fi\n"
            'exec "$PY" /opt/thor-disk-bench/emmc_nvme_5stage_bench.py "$@"\n'
        ).encode("utf-8")
    )

    desktop = _lf(
        (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Thor Disk Bench\n"
            "Name[zh_CN]=读写测试上位机\n"
            "Comment=eMMC / NVMe / USB 五阶段读写性能压测与完整性校验\n"
            "Exec=/usr/bin/thor-disk-bench\n"
            "Icon=drive-harddisk\n"
            "Terminal=false\n"
            "Categories=System;Utility;\n"
        ).encode("utf-8")
    )

    data_entries += [
        ("usr/bin/thor-disk-bench", wrapper, 0o755),
        ("usr/bin/thor-disk-bench-cli", cli_wrapper, 0o755),
        ("usr/share/applications/thor-disk-bench.desktop", desktop, 0o644),
        ("usr/share/polkit-1/actions/com.thor.diskbench.policy", polkit_policy, 0o644),
        ("etc/systemd/system/thor-disk-bench.service", systemd_service, 0o644),
        ("etc/mscape-tools.d/thor-disk-bench.json", plugin_manifest, 0o644),
    ]

    installed_kb = max(1, (sum(len(data) for _, data, _ in data_entries) + 1023) // 1024)
    control = _lf(
        (
            f"Package: thor-disk-bench\nVersion: {ver}\nSection: utils\nPriority: optional\nArchitecture: all\n"
            f"Installed-Size: {installed_kb}\n"
            "Maintainer: MSCAPE <support@localhost>\n"
            "Depends: python3 (>= 3.8), util-linux\n"
            "Recommends: fio, udisks2, polkitd | policykit-1, sudo, fdisk, parted, e2fsprogs, exfatprogs | exfat-utils, python3-tk\n"
            "Description: Storage benchmark (eMMC/NVMe/USB) & CRC32 integrity Web/Desktop/CLI suite\n"
            " Zero-dependency Web service (:8692) + Desktop launcher + Headless CLI 5-stage evaluation.\n"
        ).encode("utf-8")
    )

    postinst = _lf(
        (
            "#!/bin/sh\n"
            "set -e\n"
            "mkdir -p /var/lib/thor-disk-bench/reports\n"
            "chmod +x /usr/bin/thor-disk-bench /usr/bin/thor-disk-bench-cli /opt/thor-disk-bench/server.py /opt/thor-disk-bench/desktop_app.py /opt/thor-disk-bench/launch_root.sh /opt/thor-disk-bench/emmc_nvme_5stage_bench.py 2>/dev/null || true\n"
            "if command -v systemctl >/dev/null 2>&1; then\n"
            "    systemctl daemon-reload || true\n"
            "    systemctl enable thor-disk-bench.service || true\n"
            "    systemctl restart thor-disk-bench.service || true\n"
            "fi\n"
            "if command -v update-desktop-database >/dev/null 2>&1; then\n"
            "    update-desktop-database -q /usr/share/applications || true\n"
            "fi\n"
            "for uhome in /home/*; do\n"
            '    [ -d "$uhome/Desktop" ] || continue\n'
            '    uname="$(basename "$uhome")"\n'
            '    id "$uname" >/dev/null 2>&1 || continue\n'
            '    target="$uhome/Desktop/读写测试上位机.desktop"\n'
            '    cp /usr/share/applications/thor-disk-bench.desktop "$target" 2>/dev/null || true\n'
            '    chown "$uname:$uname" "$target" 2>/dev/null || true\n'
            '    chmod +x "$target" 2>/dev/null || true\n'
            '    su - "$uname" -c "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u "$uname")/bus gio set \'$target\' metadata::trusted true" 2>/dev/null || true\n'
            "done\n"
            'echo "============================================================"\n'
            'echo "  [OK] 读写测试上位机 (thor-disk-bench) 安装完成！"\n'
            'echo "  • 后台 Web 服务已开机自启（监听 :8692，零第三方依赖）"\n'
            'echo "  • 支持 Windows 总控台直接弹出独立副窗口"\n'
            'echo "============================================================"\n'
            "exit 0\n"
        ).encode("utf-8")
    )

    prerm = _lf(
        (
            "#!/bin/sh\n"
            "set -e\n"
            'if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then\n'
            "    if command -v systemctl >/dev/null 2>&1; then\n"
            "        systemctl stop thor-disk-bench.service 2>/dev/null || true\n"
            "        systemctl disable thor-disk-bench.service 2>/dev/null || true\n"
            "    fi\n"
            "fi\n"
            "exit 0\n"
        ).encode("utf-8")
    )

    control_tar = make_tar_gz([
        ("control", control, 0o644),
        ("postinst", postinst, 0o755),
        ("prerm", prerm, 0o755),
    ])
    data_tar = make_tar_gz(data_entries)
    deb = (
        b"!<arch>\n"
        + ar_member("debian-binary", b"2.0\n")
        + ar_member("control.tar.gz", control_tar)
        + ar_member("data.tar.gz", data_tar)
    )

    target = OUT / f"thor-disk-bench_{ver}_all.deb"
    target.write_bytes(deb)
    # 清理旧版本 .deb
    for old in OUT.glob("thor-disk-bench_*.deb"):
        if old.resolve() != target.resolve():
            try:
                old.unlink()
            except OSError:
                pass
    print(f"[OK] Built Debian package: {target} ({target.stat().st_size} bytes)")
    return target


def main(argv: Optional[list[str]] = None) -> None:
    if argv is None:
        build_deb()
        return
    parser = argparse.ArgumentParser(description="构建读写测试上位机 .deb 安装包 (Web :8692 + Desktop + CLI)")
    parser.add_argument("--version", default=None, help="覆盖版本号")
    args = parser.parse_args(argv)
    build_deb(version=args.version)


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])
