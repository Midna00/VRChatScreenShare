"""VRChat 画面配信 — 起動処理。

UI は、Windows に標準で入っている Edge の「アプリ表示」(アドレスバーのない専用ウィンドウ)で開く。
追加のインストールは不要。ウィンドウを閉じると、配信を止めてアプリも終了する。
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

import engine
import paths
import server

WINDOW_SIZE = (500, 780)
INSTANCE_FILE = "instance.json"
HEARTBEAT_TIMEOUT = 150  # ブラウザの追跡ができないときだけ使う(秒)
log = logging.getLogger("vrcshare.main")


# --------------------------------------------------------------------------
# ログ
# --------------------------------------------------------------------------
def setup_logging() -> server.LogBuffer:
    root = logging.getLogger("vrcshare")
    root.setLevel(logging.INFO)
    root.propagate = False
    try:
        fh = logging.handlers.RotatingFileHandler(
            paths.log_dir() / "app.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(fh)
    except OSError:
        pass
    buf = server.LogBuffer()
    root.addHandler(buf)
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(sh)

    def hook(exc_type, exc, tb):
        logging.getLogger("vrcshare").critical("未処理の例外", exc_info=(exc_type, exc, tb))
    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)
    return buf


# --------------------------------------------------------------------------
# 二重起動の防止(2つ目は、動いている方のウィンドウを開き直すだけ)
# --------------------------------------------------------------------------
def _instance_path() -> Path:
    return paths.runtime_dir() / INSTANCE_FILE


def existing_instance_url() -> Optional[str]:
    try:
        info = json.loads(_instance_path().read_text(encoding="utf-8"))
        port, token = int(info["port"]), str(info["token"])
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping", headers={"X-Token": token})
        with urllib.request.urlopen(req, timeout=2) as r:  # noqa: S310
            if r.status == 200:
                return f"http://127.0.0.1:{port}/?t={token}"
    except Exception:
        pass
    return None


def write_instance(port: int, token: str) -> None:
    try:
        _instance_path().write_text(json.dumps({"pid": os.getpid(), "port": port, "token": token}), encoding="utf-8")
    except OSError:
        log.exception("インスタンス情報を書けませんでした")


def remove_instance() -> None:
    """終了時に、自分の接続情報だけを消す。別の起動(動いているアプリ)の接続情報は、消さない。"""
    f = _instance_path()
    try:
        info = json.loads(f.read_text(encoding="utf-8"))
        if int(info.get("pid", -1)) == os.getpid():
            f.unlink()
    except (OSError, ValueError, TypeError):
        pass


# --------------------------------------------------------------------------
# ブラウザ(アプリ表示)
# --------------------------------------------------------------------------
def find_browser() -> Optional[str]:
    cands: list[str] = []
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for exe in ("msedge.exe", "chrome.exe"):
                try:
                    with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                        cands.append(winreg.QueryValue(k, None))
                except OSError:
                    pass
    except ImportError:
        pass
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    cands += [
        rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
        rf"{pf}\Microsoft\Edge\Application\msedge.exe",
        rf"{pf}\Google\Chrome\Application\chrome.exe",
        rf"{pf86}\Google\Chrome\Application\chrome.exe",
    ]
    cands += [shutil.which("msedge") or "", shutil.which("chrome") or ""]
    # Edge を優先(標準搭載のため)
    for c in sorted((c for c in cands if c and Path(c).exists()), key=lambda p: 0 if "msedge" in p.lower() else 1):
        return c
    return None


def open_app_window(url: str) -> Optional[subprocess.Popen]:
    exe = find_browser()
    if not exe:
        log.warning("Edge / Chrome が見つからないため、既定のブラウザで開きます")
        webbrowser.open(url)
        return None
    profile = paths.data_dir() / "browser"
    args = [
        exe, f"--app={url}", f"--user-data-dir={profile}",
        f"--window-size={WINDOW_SIZE[0]},{WINDOW_SIZE[1]}",
        "--no-first-run", "--no-default-browser-check", "--lang=ja",
        # 最小化中も画面の更新(状態の取得)が間引かれないようにする
        "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
    ]
    try:
        return subprocess.Popen(args)
    except OSError:
        log.exception("ブラウザを起動できませんでした")
        webbrowser.open(url)
        return None


# --------------------------------------------------------------------------
# メイン
# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="VRChat 画面配信")
    ap.add_argument("--no-window", action="store_true", help="ウィンドウを開かずサーバーだけ起動(テスト用)")
    ap.add_argument("--start", action="store_true", help="起動したら、前回の設定で、すぐ、配信を始める")
    ap.add_argument("--set", metavar="名前", default="", help="起動したら、この名前の設定セットを適用する(--start と、いっしょに使える)")
    ns = ap.parse_args()

    logbuf = setup_logging()
    log.info("起動 v%s", server.VERSION)

    if not ns.no_window:
        existing = existing_instance_url()
        if existing:
            log.info("すでに起動しているため、そのウィンドウを開きます")
            open_app_window(existing)
            return 0

    quit_event = threading.Event()
    streamer = engine.Streamer()
    app = server.AppServer(streamer, paths.resource_dir() / "ui", logbuf, on_quit=quit_event.set)
    app.start()
    app.start_update_check()          # 部品の更新を、裏で確認する(24 時間に 1 回まで。配信中は、しない)
    write_instance(app.port, app.token)
    log.info("UI: http://127.0.0.1:%d/ (トークン付き URL でのみ開けます)", app.port)

    browser: Optional[subprocess.Popen] = None
    if ns.no_window:
        print(app.url, flush=True)
    else:
        browser = open_app_window(app.url)
    started = time.time()
    tracked = browser is not None
    if ns.start or ns.set:
        threading.Thread(target=lambda: (time.sleep(1.5), app.autostart(ns.set, ns.start)), daemon=True).start()

    try:
        while not quit_event.is_set():
            time.sleep(0.5)
            if browser is not None:
                code = browser.poll()
                if code is not None:
                    if time.time() - started < 5:
                        # 既存の Edge に引き継がれて、起動したプロセスがすぐ終了した → 画面の状態取得で生存を判断する
                        log.info("ブラウザのプロセスを追跡できないため、画面からの応答で終了を判断します")
                        browser, tracked = None, False
                    else:
                        log.info("ウィンドウが閉じられたため終了します")
                        break
            if not tracked and not ns.no_window and time.time() - app.last_seen > HEARTBEAT_TIMEOUT:
                log.info("画面からの応答が途絶えたため終了します")
                break
    except KeyboardInterrupt:
        pass
    finally:
        log.info("終了処理")
        try:
            streamer.stop()
        finally:
            app.stop()
            remove_instance()
    return 0


if __name__ == "__main__":
    sys.exit(main())
