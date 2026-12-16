"""VRChat 画面配信 — 起動処理。

UI は、Windows に標準で入っている Edge の「アプリ表示」(アドレスバーのない専用ウィンドウ)で開く。
追加のインストールは不要。ウィンドウを閉じると、配信を止めてアプリも終了する。
"""
from __future__ import annotations

import argparse
import faulthandler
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

import app_updater
import engine
import paths
import server

WINDOW_SIZE = (500, 780)
INSTANCE_FILE = "instance.json"
HEARTBEAT_TIMEOUT = 150  # ブラウザの追跡ができないときだけ使う(秒)
HEARTBEAT_TIMEOUT_LIVE = 600  # 配信中は長く待つ(誤って終了すると、視聴者が全員切れる)
HEARTBEAT_CONFIRM_SEC = 10    # M13: スリープ復帰直後は時計が飛ぶので、途絶えた状態が続いたときだけ終了する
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

    enable_crash_dump()

    def hook(exc_type, exc, tb):
        logging.getLogger("vrcshare").critical("未処理の例外", exc_info=(exc_type, exc, tb))
    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)
    return buf


_crash_file = None


def enable_crash_dump() -> None:
    """L5: Python 自体が落ちたとき(ctypes の誤りなど)の、各スレッドの呼び出し履歴を crash.log に残す(ログには残らないため)。"""
    global _crash_file
    try:
        path = paths.log_dir() / "crash.log"
        if path.exists() and path.stat().st_size > 1_000_000:
            path.unlink()                                       # 古い記録を、無限に溜めない
        _crash_file = open(path, "a", encoding="utf-8")         # 開いたままにする(落ちたときに書けるように)
        faulthandler.enable(file=_crash_file, all_threads=True)
    except (OSError, RuntimeError):
        _crash_file = None


class SilenceWatch:
    """画面(ブラウザ)からの応答が途絶えたかを決める。1 回の判定では終了しない(スリープ復帰直後の誤判定を防ぐ)。"""

    def __init__(self) -> None:
        self.since = 0.0

    def expired(self, now: float, last_seen: float, live: bool, mono: float) -> bool:
        limit = HEARTBEAT_TIMEOUT_LIVE if live else HEARTBEAT_TIMEOUT
        if now - last_seen <= limit:
            self.since = 0.0
            return False
        if not self.since:
            self.since = mono
        return mono - self.since >= HEARTBEAT_CONFIRM_SEC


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
    ap.add_argument("--yt-worker", type=Path, help=argparse.SUPPRESS)
    ns = ap.parse_args()
    if ns.yt_worker:
        import youtube
        return youtube.run_worker(ns.yt_worker)

    logbuf = setup_logging()
    log.info("起動 v%s", server.VERSION)

    if not ns.no_window:
        existing = existing_instance_url()
        if existing:
            log.info("すでに起動しているため、そのウィンドウを開きます")
            open_app_window(existing)
            return 0

    try:
        n = engine.clean_stale_run_dirs()
        if n:
            log.info("前回の異常終了で残った一時フォルダを %d 個、削除しました", n)
    except Exception:  # noqa: BLE001  (掃除できなくても、起動は続ける)
        log.exception("一時フォルダを掃除できません")

    quit_event = threading.Event()
    streamer = engine.Streamer()
    app = server.AppServer(streamer, paths.resource_dir() / "ui", logbuf, on_quit=quit_event.set)
    app.start()
    streamer._quiet.recover_until_done()  # 前回落ちて、PC では鳴らさない設定を戻せなかった分を、戻す
    try:
        streamer.tidy_browser_policy()    # 前に閉じたあとで戻し終えていた、ブラウザの設定の控えを片付ける(確認は出さない)
    except Exception:  # noqa: BLE001
        log.exception("ブラウザの設定の控えを確かめられません")
    app.start_update_check()          # 部品の更新を、裏で確認する(24 時間に 1 回まで。配信中は、しない)
    write_instance(app.port, app.token)
    app_updater.mark_started()        # 更新直後なら、適用スクリプトが、この印で起動を確認する(来なければ元の版に戻す)
    log.info("UI: http://127.0.0.1:%d/ (トークン付き URL でのみ開けます)", app.port)

    browser: Optional[subprocess.Popen] = None
    if ns.no_window:
        print(app.url, flush=True)
    else:
        browser = open_app_window(app.url)
    started = time.time()
    tracked = browser is not None
    silence = SilenceWatch()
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
            if not tracked and not ns.no_window and silence.expired(time.time(), app.last_seen, streamer.phase != "idle",
                                                                     time.monotonic()):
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
            if not app.updating:            # 更新のときは戻さない(確認の答えを待つと、更新が失敗する)。新しい版を閉じるときに戻す
                restore_browser_policy(streamer)
    return 0


RESTORE_WAIT_SEC = 90.0


def restore_browser_policy(streamer, wait: float = RESTORE_WAIT_SEC) -> None:
    """隠れたブラウザも描き続ける設定を、元に戻す(Windows の確認が出る)。答えを、wait 秒までしか待たない
    (待ちきれなくても、確認に答えれば戻る。戻らなければ、次に閉じるときに、もう一度戻す)。"""
    def run() -> None:
        try:
            streamer.restore_browser_policy()
        except Exception:  # noqa: BLE001  (戻せなくても、終了は続ける)
            log.exception("ブラウザの設定を元に戻せません")
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(wait)
    if t.is_alive():
        log.info("ブラウザの設定を戻す確認に、答えがないまま終了します(次に閉じるときに、もう一度戻します)")


if __name__ == "__main__":
    sys.exit(main())
