#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thor Disk Bench 板端原生桌面窗口封装（GTK3 + WebKit2 或独立应用浏览器，默认连接 127.0.0.1:8692）。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8692"


def wait_server_ready(url: str, timeout_s: float = 6.0) -> bool:
    health = url.rstrip("/") + "/api/health"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def launch_gtk_webkit(url: str) -> bool:
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        loaded = False
        for ver in ("4.1", "4.0"):
            try:
                gi.require_version("WebKit2", ver)
                loaded = True
                break
            except ValueError:
                continue
        if not loaded:
            return False

        from gi.repository import Gdk, Gtk, WebKit2  # type: ignore

        win = Gtk.Window(title="读写测试上位机 — Thor Disk Bench")
        win.set_default_size(1440, 900)
        win.set_position(Gtk.WindowPosition.CENTER)

        webview = WebKit2.WebView()
        settings = webview.get_settings()
        settings.set_javascript_can_access_clipboard(True)

        def on_download(_ctx, download):
            saved = {"path": ""}

            def on_dest(dl, suggested):
                dl_dir = os.path.expanduser("~/Downloads")
                os.makedirs(dl_dir, exist_ok=True)
                dest = os.path.join(dl_dir, os.path.basename(suggested or "thor_disk_bench_report.html"))
                saved["path"] = dest
                if hasattr(dl, "set_allow_overwrite"):
                    dl.set_allow_overwrite(True)
                dl.set_destination(Path(dest).as_uri())
                return True

            def on_done(_dl):
                if saved["path"]:
                    md = Gtk.MessageDialog(
                        transient_for=win,
                        flags=0,
                        message_type=Gtk.MessageType.INFO,
                        buttons=Gtk.ButtonsType.OK,
                        text="测试报告已保存到：\n" + saved["path"],
                    )
                    md.run()
                    md.destroy()

            download.connect("decide-destination", on_dest)
            download.connect("finished", on_done)

        webview.get_context().connect("download-started", on_download)

        def on_key(_w, ev):
            if ev.keyval == Gdk.KEY_F5:
                webview.reload_bypass_cache()
                return True
            return False

        win.connect("key-press-event", on_key)
        win.connect("destroy", Gtk.main_quit)
        win.add(webview)
        webview.load_uri(url)
        win.show_all()
        Gtk.main()
        return True
    except Exception as exc:
        print(f"[Thor Disk Bench WebKit2] 回退浏览器: {exc}", file=sys.stderr)
        return False


def launch_browser_fallback(url: str) -> bool:
    for browser, args in [
        ("chromium-browser", ["--app=" + url]),
        ("chromium", ["--app=" + url]),
        ("google-chrome", ["--app=" + url]),
        ("firefox", ["--new-window", url]),
    ]:
        if shutil.which(browser):
            subprocess.Popen([browser] + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def main() -> int:
    wait_server_ready(URL, timeout_s=6.0)
    if launch_gtk_webkit(URL):
        return 0
    if launch_browser_fallback(URL):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
