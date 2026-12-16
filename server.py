"""UI 用のローカルサーバー(HTTP API + 静的ファイル)。

- 127.0.0.1 のみで待ち受ける。
- API はトークン必須(別サイトのページからの操作を防ぐ)。Host / Origin / Content-Type も検証する。
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

import app_updater
import engine
import quiet
import follow
import hotkey
import idleimage
import phonecam
import profiles
import recorder
import report
import speedtest
import paths
import selftest
import diagnose
import youtube

VERSION = "1.8.1"
APP_TITLE = "VRChat 画面配信"
CREATE_NO_WINDOW = 0x08000000
MAX_BODY = 64 * 1024
DRAIN_MAX = 1024 * 1024                 # 断るときに、読み捨てる本文の上限
log = logging.getLogger("vrcshare.server")

STATIC_FILES = {
    "/app.css": "text/css; charset=utf-8",
    "/app.js": "text/javascript; charset=utf-8",
    "/icon.svg": "image/svg+xml",
}


# --------------------------------------------------------------------------
# ログ(画面表示用のリングバッファ)
# --------------------------------------------------------------------------
class LogBuffer(logging.Handler):
    def __init__(self, maxlen: int = 400) -> None:
        super().__init__()
        self.lines: deque[str] = deque(maxlen=maxlen)
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass


# --------------------------------------------------------------------------
# 設定の保存
# --------------------------------------------------------------------------
def load_settings() -> engine.Settings:
    f = paths.settings_file()
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
        data = raw.get("settings", {}) if isinstance(raw, dict) else {}
        s = engine.Settings.from_dict(data if isinstance(data, dict) else {})
    except FileNotFoundError:
        return engine.Settings()
    except Exception:  # 壊れたファイルは退避して既定値で続行する
        log.exception("設定ファイルを読めないため、既定値で起動します")
        try:
            f.replace(f.with_suffix(".bak"))
        except OSError:
            pass
        return engine.Settings()
    # 前回の「テスト映像」は引き継がない(うっかり本番で使わないため)
    if s.source == "test":
        s.source = "monitor"
    return s


def save_settings(s: engine.Settings) -> None:
    f = paths.settings_file()
    tmp = f.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"version": 1, "settings": asdict(s)}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        log.exception("設定を保存できませんでした")


def copy_to_clipboard(text: str) -> bool:
    """クリップボードにコピーする。この関数に渡すのは、自分が発行した URL(ASCII)だけ。"""
    if not text.isascii():
        return False
    try:
        clip = str(paths.system32() / "clip.exe")   # L2: アプリのフォルダの同名ファイルを拾わない
        r = subprocess.run([clip], input=text.encode("ascii"), timeout=5, creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        log.exception("クリップボードへのコピーに失敗")
        return False


# --------------------------------------------------------------------------
# デバイス一覧(重いので裏で調べてキャッシュ)
# --------------------------------------------------------------------------
class DeviceCache:
    def __init__(self) -> None:
        self.ready = False
        self.monitors: list[tuple[int, str]] = []
        self.inputs: list[str] = []
        self.cameras: list[str] = []
        self.loopbacks: list[str] = []
        self.encoders: list[str] = []
        self.ffmpeg: Optional[str] = engine.find_ffmpeg()
        self._lock = threading.Lock()

    def refresh(self) -> None:
        ff = self.ffmpeg = engine.find_ffmpeg()
        if not ff:
            self.ready = True
            return
        try:
            monitors = engine.list_monitors(ff)
            inputs = engine.list_audio_devices(ff)
            cameras = engine.list_video_devices(ff)
            loopbacks = engine.list_loopback_devices()
            encoders = engine.usable_encoders(ff)
            with self._lock:
                self.monitors, self.inputs, self.cameras, self.loopbacks, self.encoders = monitors, inputs, cameras, loopbacks, encoders
        except Exception:
            log.exception("デバイスの確認に失敗")
        finally:
            self.ready = True

    def refresh_async(self) -> None:
        self.ready = False
        threading.Thread(target=self.refresh, daemon=True).start()


# --------------------------------------------------------------------------
# サーバー本体
# --------------------------------------------------------------------------
class AppServer:
    def __init__(self, streamer: engine.Streamer, ui_dir: Path, logbuf: LogBuffer,
                 on_quit: Callable[[], None] = lambda: None) -> None:
        self.streamer = streamer
        self.ui_dir = ui_dir
        self.logbuf = logbuf
        self.on_quit = on_quit
        self.updating = False                   # 更新を入れるために終わるところ(終了の処理で、Windows の確認を待たない)
        self.token = secrets.token_urlsafe(24)
        self.settings = load_settings()
        self.devices = DeviceCache()
        self.updater = engine.get_updater()
        self.app_updater = app_updater.AppUpdater(VERSION)
        self._sess: list[dict] = []          # 音を出しているアプリの一覧(1 秒だけ使い回す)
        self._sess_at = 0.0
        self.selftest: dict[str, Any] = {"running": False, "steps": [], "done": False}
        self.diagnosis: dict[str, Any] = {"running": False, "findings": [], "done": False, "at": 0.0}
        self._diag_id = 0                    # 診断の番号(配信を止めた・やり直したとき、古い診断の結果が、新しい配信に混ざらないように)
        self._diag_lock = threading.Lock()
        self.speed: dict[str, Any] = {"running": False, "done": False, "ok": False, "up_mbps": None, "rtt_ms": None, "error": ""}
        self._report_last: tuple[str, str] = ("", "")      # 診断レポート: (全文, GitHub の報告ページのリンク)
        self._speed_cancel = threading.Event()
        self._speed_lock = threading.Lock()          # 回線テストの、開始と、配信の開始を、同時にさせない
        self._thumb_cache: tuple = (None, "")
        self.hk = hotkey.HotkeyService(self._hotkey_fired)
        self._hk_applied: dict = {}
        self._hk_errors: dict = {}
        self._hk_lock = threading.Lock()
        self.last_control: dict = {"seq": 0, "action": "", "ok": True, "msg": ""}
        self._starting = False                       # 配信を始めている最中(streamer.phase が変わるまでの、わずかな間も、回線テストを断る)
        self.profiles = profiles.ProfileStore(paths.settings_file().with_name("profiles.json"))
        self.yt = youtube.Service(paths.data_dir() / "youtube")
        self._yt_stop = threading.Event()
        self._yt_clip_mon = youtube.ClipboardMonitor()
        self._yt_clip_mon.sequence = youtube.clipboard_sequence()
        self._yt_vrc_watcher = youtube.VrcLogWatcher()
        self._yt_vrc_recent: dict[str, float] = {}
        self.last_seen = time.time()
        app = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30

            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                app._dispatch(self, "GET")

            def do_POST(self) -> None:
                app._dispatch(self, "POST")

        self.httpd = engine.QuietHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        threading.Thread(target=self._yt_watch_loop, daemon=True).start()
        self.devices.refresh_async()

    def stop(self) -> None:
        self._yt_stop.set()
        try:
            self.yt.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.hk.stop()
        except Exception:  # noqa: BLE001
            pass
        self._speed_cancel.set()                      # 終了のときは、測定中の回線テストも、止める
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    # -- 共通 --
    def _send(self, h: BaseHTTPRequestHandler, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        try:
            if code >= 400 and code != 413 and getattr(h, "command", "") == "POST":
                # Windows Winsock で未読の POST 本文を残したまま閉じると TCP RST(WinError 10053/10054) が起き、相手は返事を読めない。
                # 大きすぎる本文(MAX_BODY 超え)も、1 MB までは読み捨てる(それ以上は、読まずに閉じる)
                try:
                    clen = int(h.headers.get("Content-Length") or "0")
                    if 0 < clen <= DRAIN_MAX and not getattr(h, "_vrc_body_read", False):
                        left = clen
                        while left > 0:
                            got = h.rfile.read(min(left, 65536))
                            if not got:
                                break
                            left -= len(got)
                        setattr(h, "_vrc_body_read", True)
                except (ValueError, OSError):
                    pass
            h.send_response(code)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Cache-Control", "no-store")
            h.send_header("X-Content-Type-Options", "nosniff")
            h.send_header("Referrer-Policy", "no-referrer")
            if code >= 400:
                # エラーでは本文を読まずに返すことがある。未読の本文が次のリクエストとして解釈されないよう、接続を閉じる
                h.send_header("Connection", "close")
                h.close_connection = True
            for k, v in (extra or {}).items():
                h.send_header(k, v)
            h.end_headers()
            if h.command != "HEAD":
                h.wfile.write(body)
            h.wfile.flush()
        except OSError:
            pass

    def _json(self, h: BaseHTTPRequestHandler, code: int, obj: Any) -> None:
        self._send(h, code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _host_ok(self, h: BaseHTTPRequestHandler) -> bool:
        # DNS リバインディング対策: Host が自分のアドレスのときだけ受け付ける
        return h.headers.get("Host", "") in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def _token_ok(self, supplied: str) -> bool:
        return bool(supplied) and hmac.compare_digest(supplied.encode(), self.token.encode())

    def _origin_ok(self, h: BaseHTTPRequestHandler) -> bool:
        origin = h.headers.get("Origin")
        return origin is None or origin in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}")

    def _read_json(self, h: BaseHTTPRequestHandler) -> Optional[dict]:
        try:
            n = int(h.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n < 0 or n > MAX_BODY:
            return None
        raw = h.rfile.read(n) if n else b"{}"
        setattr(h, "_vrc_body_read", True)
        try:
            d = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return None
        return d if isinstance(d, dict) else None

    # -- ルーティング --
    def _dispatch(self, h: BaseHTTPRequestHandler, method: str) -> None:
        try:
            if not self._host_ok(h):
                self._send(h, 403, b"forbidden", "text/plain")
                return
            u = urlparse(h.path)
            path = u.path
            if path.startswith("/api/"):
                self._api(h, method, path, parse_qs(u.query))
                return
            if method != "GET":
                self._send(h, 405, b"method not allowed", "text/plain")
                return
            if path == "/":
                t = parse_qs(u.query).get("t", [""])[0]
                if not self._token_ok(t):
                    self._send(h, 403, "このウィンドウはアプリから開いてください。".encode("utf-8"),
                               "text/plain; charset=utf-8")
                    return
                html = (self.ui_dir / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", self.token)
                csp = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
                self._send(h, 200, html.encode("utf-8"), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
                return
            if path in STATIC_FILES:
                f = self.ui_dir / path.lstrip("/")
                if f.is_file():
                    self._send(h, 200, f.read_bytes(), STATIC_FILES[path])
                    return
            self._send(h, 404, b"not found", "text/plain")
        except Exception:
            log.exception("リクエストの処理中にエラー")
            try:
                self._send(h, 500, b"internal error", "text/plain")
            except Exception:
                pass

    def _api(self, h: BaseHTTPRequestHandler, method: str, path: str, query: dict) -> None:
        if not self._token_ok(h.headers.get("X-Token", "")):
            self._json(h, 403, {"ok": False, "error": "forbidden"})
            return
        if method == "POST" and path == "/api/idle-image/upload":
            self.last_seen = time.time()
            self._idle_upload(h)
            return
        if method == "POST":
            if not h.headers.get("Content-Type", "").startswith("application/json") or not self._origin_ok(h):
                self._json(h, 403, {"ok": False, "error": "forbidden"})
                return
        self.last_seen = time.time()

        routes_get = {"/api/ping": self._ping, "/api/state": self._state, "/api/devices": self._devices,
                      "/api/sessions": self._sessions, "/api/components": self._components, "/api/profiles": self._profiles,
                      "/api/idle-image": self._idle_image, "/api/app-update": self._app_update,
                      "/api/phonecam/qr": self._phonecam_qr, "/api/yt": self._yt_state,
                      "/api/quiet/devices": self._quiet_devices}
        routes_post = {"/api/start": self._start, "/api/stop": self._stop, "/api/settings": self._save,
                       "/api/copy": self._copy, "/api/dismiss": self._dismiss, "/api/selftest": self._selftest,
                       "/api/refresh": self._refresh, "/api/quit": self._quit,
                       "/api/audio": self._audio, "/api/mixer": self._mixer, "/api/music-look": self._music_look, "/api/quiet": self._quiet,
                       "/api/components/check": self._components_check, "/api/components/auto": self._auto_update,
                       "/api/app-update/check": self._app_update_check, "/api/app-update/apply": self._app_update_apply,
                       "/api/open-sound-settings": self._open_sound_settings, "/api/speedtest": self._speedtest,
                       "/api/profiles/save": self._profile_save, "/api/profiles/apply": self._profile_apply,
                       "/api/profiles/delete": self._profile_delete, "/api/idle-image/clear": self._idle_clear,
                       "/api/control": self._control, "/api/open-videos": self._open_videos,
                       "/api/report": self._report, "/api/report/save": self._report_save, "/api/report/github": self._report_github,
                       "/api/stutter": self._stutter,
                       "/api/window": self._window, "/api/blackout": self._blackout, "/api/diagnose": self._diagnose, "/api/pip": self._pip, "/api/rotate-link": self._rotate_link, "/api/phonecam/rotate": self._phonecam_rotate, "/api/low-priority": self._low_priority, "/api/world": self._world, "/api/browser-draw": self._browser_draw, "/api/resync": self._resync,
                       "/api/yt/resolve": self._yt_resolve, "/api/yt/copy": self._yt_copy,
                       "/api/yt/engine-update": self._yt_engine_update, "/api/yt/settings": self._yt_settings}
        if method == "GET" and path in routes_get:
            self._json(h, 200, routes_get[path](query))
            return
        if method == "POST" and path in routes_post:
            body = self._read_json(h)
            if body is None:
                self._json(h, 400, {"ok": False, "error": "不正なリクエストです"})
                return
            code, obj = routes_post[path](body)
            self._json(h, code, obj)
            return
        self._json(h, 404, {"ok": False, "error": "not found"})

    # -- API 実装 --
    def _ping(self, _q) -> dict:
        return {"ok": True, "version": VERSION}

    def _state(self, _q) -> dict:
        d = self.streamer.snapshot()
        d.update({
            "version": VERSION,
            "settings": asdict(self.settings),
            "logs": list(self.logbuf.lines)[-120:],
            "selftest": self.selftest,
            "diagnosis": self.diagnosis,
            "speedtest": self._speed_view(),
            "idle_image": {"has": engine.idle_image_path().exists()},
            "hotkeys": self._hk_view(),
            "last_control": dict(self.last_control),
            "devices_ready": self.devices.ready,
            "ffmpeg_ok": bool(self.devices.ffmpeg),
            "app_update": self.app_updater.snapshot(),
        })
        # 音楽モードの待機中は、配信前でも、Spotify の曲名を見せる(動作の確認になる)
        if self.settings.source == "music" and d.get("phase") == "idle":
            found, track = engine.current_track()
            d["music"] = {"track": track, "spotify": found}
        d.setdefault("music", {"track": "", "spotify": False})
        return d

    def _devices(self, _q) -> dict:
        d = self.devices
        wins = [{"hwnd": w["hwnd"], "title": w["title"], "exe": w["exe"], "cls": w["cls"]}
                for w in engine.list_window_infos((APP_TITLE,)) if not w["title"].startswith(APP_TITLE)]
        return {
            "ready": d.ready,
            "monitors": [{"index": i, "label": lbl} for i, lbl in d.monitors],
            "windows": wins,
            "cameras": list(d.cameras),
            "loopbacks": [{"id": engine.LOOPBACK_PREFIX + n, "label": n.replace(" [Loopback]", "")} for n in d.loopbacks],
            "inputs": [{"id": n, "label": n} for n in d.inputs],
            "encoders": d.encoders,
            "presets": engine.PRESETS,
            "eq_presets": engine.EQ_PRESETS,
            "eq_bands": [{"freq": f, "label": lbl} for _, f, _, lbl in engine.EQ_BANDS],
            "lol_rules": follow.LOL_RULES,
            "blackout_presets": engine.BLACKOUT_PRESETS,
            "auto_audio": engine.AUTO_AUDIO,
            "apps": ([{"id": i, "label": lbl} for i, lbl in engine.list_audio_apps(self.settings.audio_device)]
                     if engine.app_audio_supported() else []),
        }

    def _start(self, body: dict) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "すでに配信中、または準備中です"}
        if self.app_updater.is_applying():
            return 409, {"ok": False, "error": "アプリの更新を適用中です。終わるまでお待ちください"}
        with self._speed_lock:
            if self.speed.get("running"):
                return 409, {"ok": False, "error": "回線テスト中です。終わるまで、数秒お待ちください"}
            self._starting = True
        s = engine.Settings.from_dict(body.get("settings", {}) if isinstance(body.get("settings"), dict) else {})
        self.settings = s
        if s.source != "test":
            save_settings(s)
        self.selftest = {"running": False, "steps": [], "done": False}
        with self._diag_lock:
            self._diag_id += 1
            self.diagnosis = {"running": False, "findings": [], "done": False, "at": 0.0}

        def run() -> None:
            try:
                self.streamer.start(s)
            except Exception:
                pass  # エラーは streamer.error に入り、画面に表示される
            finally:
                self._starting = False
        threading.Thread(target=run, daemon=True).start()
        return 202, {"ok": True}

    def _stop(self, _b) -> tuple[int, dict]:
        with self._diag_lock:                                                # 配信を止めたら、調べている途中の診断は、そこで終わり(あとから、結果を書き戻さない)
            self._diag_id += 1
            if self.diagnosis.get("running"):
                self.diagnosis = {**self.diagnosis, "running": False, "done": True, "step": "", "error": "配信が止まったので、診断を終えました"}
        threading.Thread(target=self.streamer.stop, daemon=True).start()
        return 202, {"ok": True}

    def _save(self, body: dict) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は設定を変更できません"}
        s = engine.Settings.from_dict(body.get("settings", {}) if isinstance(body.get("settings"), dict) else {})
        self.settings = s
        if s.source != "test":
            save_settings(s)
        return 200, {"ok": True, "settings": asdict(s)}

    def start_update_check(self) -> None:
        """起動のときに、アプリ本体と部品の更新を、裏で確認する(配信中は、しない)。テストでは、呼ばれない(main だけが呼ぶ)。"""
        try:
            # M21: 「自動で更新を確認する」をオフにしたら、起動時に GitHub へ問い合わせない(手動の確認はできる)
            if self.settings.auto_update and self.streamer.phase == "idle":
                self.app_updater.check_in_background(delay=5.0, manual=False)
        except Exception:  # noqa: BLE001 (更新の失敗で、起動を妨げない)
            log.exception("アプリ本体の更新確認を始められません")
        try:
            if self.settings.auto_update and self.streamer.phase == "idle" and self.updater.due():
                self.updater.check_in_background(delay=20.0)
        except Exception:  # noqa: BLE001 (更新の失敗で、起動を妨げない)
            log.exception("部品の更新の確認を始められません")
        try:
            if self.settings.yt_auto_update:
                self.yt.start_engine_update(force=False)
        except Exception:  # noqa: BLE001
            log.exception("YouTube 取得エンジンの更新確認を始められません")

    def _app_update(self, _q) -> dict:
        return self.app_updater.snapshot()

    def _app_update_check(self, _b) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は、確認できません(配信を止めてから確認してください)"}
        if self.app_updater.is_busy():
            return 200, {"ok": True}
        self.app_updater.check_in_background(manual=True)
        return 200, {"ok": True}

    def _app_update_apply(self, _b) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は、更新できません(配信を止めてから更新してください)"}
        ok, msg = self.app_updater.apply_in_background(self._quit_for_update, can_quit=lambda: self.streamer.phase == "idle")
        return (202 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _components(self, _q) -> dict:
        u = self.updater
        return {"auto": self.settings.auto_update, "checking": u.running, "status": u.status,
                "items": u.versions() if not u.running else [], "report": u.report}

    def _components_check(self, _b) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は、確認できません(次の配信の前に、確認してください)"}
        if self.updater.running:
            return 200, {"ok": True}
        self.updater.check_in_background(force=False, manual=True)
        return 200, {"ok": True}

    def _auto_update(self, body: dict) -> tuple[int, dict]:
        on = body.get("auto_update")
        if not isinstance(on, bool):
            return 400, {"ok": False, "error": "不正な指定です"}
        self.settings = replace(self.settings, auto_update=on)
        self._persist()
        return 200, {"ok": True}

    # -- 待機の画像 --
    def _idle_view(self) -> dict:
        p = engine.idle_image_path()
        if not p.exists():
            return {"ok": True, "has": False, "thumb": "", "w": 0, "h": 0}
        ff = self.devices.ffmpeg or engine.find_ffmpeg() or ""
        size = idleimage.png_size(p) or (0, 0)
        try:
            st = p.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is None or self._thumb_cache[0] != key:                      # 画像が変わるまで、サムネイルは、作り直さない
            self._thumb_cache = (key, idleimage.thumbnail_data_url(ff, p) if ff else "")
        return {"ok": True, "has": True, "thumb": self._thumb_cache[1], "w": size[0], "h": size[1]}

    def _idle_image(self, _q) -> dict:
        return self._idle_view()

    def _idle_upload(self, h: BaseHTTPRequestHandler) -> None:
        """待機の画像のアップロード(画像のバイト列そのもの)。トークン・Origin を確かめ、大きさを制限し、画像だと確かめてから、安全な PNG に作り直す。"""
        ctype = h.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if not self._origin_ok(h) or not (ctype.startswith("image/") or ctype == "application/octet-stream"):
            self._json(h, 403, {"ok": False, "error": "forbidden"})
            return
        try:
            n = int(h.headers.get("Content-Length", "-1"))
        except ValueError:
            n = -1
        if n <= 0:
            self._json(h, 400, {"ok": False, "error": "画像が空です。"})
            return
        if n > idleimage.MAX_UPLOAD:
            self._json(h, 413, {"ok": False, "error": f"画像が大きすぎます({idleimage.MAX_UPLOAD // 1_000_000} MB まで)。"})
            h.close_connection = True
            return
        data = h.rfile.read(n)
        setattr(h, "_vrc_body_read", True)  # _send がエラー時に読み直すと、返事を返せずに止まる
        if len(data) != n:
            self._json(h, 400, {"ok": False, "error": "画像を最後まで受け取れませんでした。"})
            return
        ff = self.devices.ffmpeg or engine.find_ffmpeg()
        if not ff:
            self._json(h, 500, {"ok": False, "error": "ffmpeg が見つかりません。"})
            return
        ok, err = idleimage.normalize(ff, data, engine.idle_image_path())
        if not ok:
            self._json(h, 400, {"ok": False, "error": err})
            return
        self.streamer.refresh_idle_image()
        self._json(h, 200, self._idle_view())

    def _idle_clear(self, _b) -> tuple[int, dict]:
        try:
            engine.idle_image_path().unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return 500, {"ok": False, "error": "削除できませんでした。"}
        self.streamer.refresh_idle_image()
        return 200, self._idle_view()

    # -- 回線テスト --
    def _speed_view(self) -> dict:
        v = dict(self.speed)
        if v.get("ok") and isinstance(v.get("up_mbps"), (int, float)):
            s = self.settings
            v["recommendation"] = speedtest.recommend(v["up_mbps"], tunnel=s.tunnel, rtsp_tunnel=s.rtsp_tunnel, topaz=s.topaz,
                                                       rtt_ms=v.get("rtt_ms"))
        return v

    def _speedtest(self, _b) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は、測れません(配信の邪魔になります)。配信の前に、測ってください"}
        with self._speed_lock:
            if self.speed.get("running"):
                return 200, {"ok": True}
            if self.streamer.phase != "idle" or self._starting:
                return 409, {"ok": False, "error": "配信中は、測れません(配信の邪魔になります)。配信の前に、測ってください"}
            self._speed_cancel = threading.Event()
            cancel = self._speed_cancel
            self.speed = {"running": True, "done": False, "ok": False, "up_mbps": None, "rtt_ms": None, "error": ""}

        def run() -> None:
            try:
                r = speedtest.run(cancel=cancel)
            except Exception:  # noqa: BLE001
                log.exception("回線テストで例外")
                r = {"ok": False, "up_mbps": None, "rtt_ms": None, "bytes": 0, "error": "回線テストに失敗しました。"}
            self.speed = {"running": False, "done": True, "ok": bool(r["ok"]), "up_mbps": r["up_mbps"], "rtt_ms": r["rtt_ms"],
                          "error": r["error"]}
            if r["ok"]:                                    # 診断レポートが、アプリを閉じたあとでも使えるように
                log.info("回線テスト: 上り %s Mbps / 往復 %s ms", r["up_mbps"], "-" if r["rtt_ms"] is None else round(r["rtt_ms"]))
        threading.Thread(target=run, daemon=True).start()
        return 202, {"ok": True}

    # -- 設定セット --
    def _profiles(self, _q) -> dict:
        return {"items": self.profiles.list(), "max": profiles.MAX_PROFILES, "max_name": profiles.MAX_NAME}

    def _profile_save(self, body: dict) -> tuple[int, dict]:
        """いまの設定を、名前をつけて保存する(同じ名前は、上書き)。保存するのは、画面に出ている、編集中の設定。"""
        name = body.get("name")
        cur = body.get("settings")
        s = engine.Settings.from_dict(cur if isinstance(cur, dict) else asdict(self.settings))
        ok, err = self.profiles.save(name if isinstance(name, str) else "", profiles.extract(s))
        if not ok:
            return 400, {"ok": False, "error": err}
        return 200, {"ok": True, "items": self.profiles.list()}

    def _profile_apply(self, body: dict) -> tuple[int, dict]:
        if self.streamer.phase != "idle":
            return 409, {"ok": False, "error": "配信中は、切り替えられません"}
        name = body.get("name")
        data = self.profiles.get(name) if isinstance(name, str) else None
        if data is None:
            return 404, {"ok": False, "error": "その設定セットは、ありません"}
        merged = {**asdict(self.settings), **data}
        s = engine.Settings.from_dict(merged)              # 壊れた値は、安全な範囲に直る
        self.settings = s
        self._persist()
        return 200, {"ok": True, "settings": asdict(s)}

    def _profile_delete(self, body: dict) -> tuple[int, dict]:
        name = body.get("name")
        if not isinstance(name, str) or not self.profiles.delete(name):
            return 404, {"ok": False, "error": "その設定セットは、ありません"}
        return 200, {"ok": True, "items": self.profiles.list()}

    # -- ホットキーと、操作(ミュート・隠す・リプレイ保存) --
    def _hk_view(self) -> dict:
        """配信中だけ、設定のホットキーを登録する(配信していないときに、ほかのアプリのキーを、奪わない)。状態を、画面に返す。"""
        want = hotkey.clean_bindings(self.settings.hotkeys) if self.streamer.phase == "live" else {}
        with self._hk_lock:
            if want != self._hk_applied:
                try:
                    self._hk_errors = self.hk.set_bindings(want) if (want or self._hk_applied) else {}
                except Exception:  # noqa: BLE001  (ホットキーの不具合で、画面の状態の取得を、止めない)
                    log.exception("ホットキーの登録に失敗")
                    self._hk_errors = {n: "登録に失敗しました" for n in want}
                self._hk_applied = want
            return {"active": dict(self.hk.active), "errors": dict(self._hk_errors)}

    def _hotkey_fired(self, name: str) -> None:
        ok, msg = self.streamer.control(name)
        self.last_control = {"seq": self.last_control["seq"] + 1, "action": name, "ok": ok, "msg": msg}

    def _control(self, body: dict) -> tuple[int, dict]:
        action = body.get("action")
        if action not in hotkey.ACTIONS:
            return 400, {"ok": False, "error": "不明な操作です"}
        ok, msg = self.streamer.control(action)
        self.last_control = {"seq": self.last_control["seq"] + 1, "action": action, "ok": ok, "msg": msg}
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _resync(self, _body: dict) -> tuple[int, dict]:
        """配信中の映像と音声の同期を合わせ直す(リンクは変わらない)。"""
        ok, msg = self.streamer.resync_av(auto=False)
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _quit_for_update(self) -> None:
        """更新を入れるために終わる(終了の処理で、Windows の確認を待たない)。"""
        self.updating = True
        self.on_quit()

    def _browser_draw(self, body: dict) -> tuple[int, dict]:
        """隠れたブラウザも描き続ける設定を、使うかどうか。配信中でも、使える。"""
        on = body.get("on")
        if not isinstance(on, bool):
            return 400, {"ok": False, "error": "on は、true か false で指定してください"}
        _ok, msg = self.streamer.set_browser_keep_drawing(on)
        self.settings = replace(self.settings, browser_keep_drawing=on)
        self._persist()
        return 200, {"ok": True, "msg": msg, "error": ""}

    def _world(self, body: dict) -> tuple[int, dict]:
        """VRChat のワールド移動の見張り(watch)と、移動したときの、リンクの自動コピー(autocopy)。どちらも、省略できる。配信中でも、使える。"""
        watch, auto = body.get("watch"), body.get("autocopy")
        if (watch is not None and not isinstance(watch, bool)) or (auto is not None and not isinstance(auto, bool)) or (watch is None and auto is None):
            return 400, {"ok": False, "error": "watch / autocopy は、true か false で指定してください"}
        msg = ""
        if watch is not None:
            _ok, msg = self.streamer.set_world_watch(watch)
            self.settings = replace(self.settings, world_watch=watch)
        if auto is not None:
            self.settings = replace(self.settings, world_autocopy=auto)
            msg = msg or ("ワールドが変わったら、リンクを自動でコピーします" if auto else "リンクの自動コピーを、やめました")
        self._persist()
        return 200, {"ok": True, "msg": msg, "error": ""}

    def _low_priority(self, body: dict) -> tuple[int, dict]:
        """配信用のプロセスを、低い優先度にする(ゲームを優先する)/ 通常に戻す。配信中でも、使える。"""
        v = body.get("enabled")
        if not isinstance(v, bool):
            return 400, {"ok": False, "error": "enabled は true か false で指定してください"}
        ok, msg = self.streamer.set_low_priority(v)
        self.settings = replace(self.settings, low_priority=v)
        self._persist()
        return 200, {"ok": ok, "msg": msg, "error": ""}

    def _rotate_link(self, _b: dict) -> tuple[int, dict]:
        """視聴リンクの合言葉を作り直す(古いリンクは、すぐ、見られなくなる)。"""
        ok, msg = self.streamer.rotate_link()
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _phonecam_qr(self, _q) -> dict:
        """スマホカメラ(QR)の現在 URL と QR マトリクスを返す。"""
        view = self.streamer._phonecam_view()
        url = view.get("url") or ""
        matrix: list[list[int]] = []
        if url:
            try:
                matrix = phonecam.qr_matrix(url)
            except ValueError:
                matrix = []
        return {"ok": True, "url": url, "matrix": matrix, "active": bool(view.get("active")),
                "connected": bool(view.get("connected")), "fps": int(view.get("fps") or 0)}

    def _phonecam_rotate(self, _b: dict) -> tuple[int, dict]:
        ok, msg = self.streamer.rotate_phone_token()
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _pip(self, body: dict) -> tuple[int, dict]:
        """ピクチャ・イン・ピクチャ(2 つ目のウィンドウまたは Web カメラ/仮想カメラを隅に小さく重ねる)。hwnd が 0 かつ camera が空なら外す。"""
        hwnd = body.get("hwnd")
        camera = body.get("camera", "")
        corner = body.get("corner", self.settings.pip_corner)
        size = body.get("size", self.settings.pip_size)
        if not isinstance(camera, str) or len(camera) > 160 or any(ord(ch) < 32 or ch == ":" for ch in camera):
            return 400, {"ok": False, "error": "カメラ名が不正です"}
        cam = camera.strip()
        if not cam and (isinstance(hwnd, bool) or not isinstance(hwnd, int) or not 0 <= hwnd < 2 ** 63):
            return 400, {"ok": False, "error": "ウィンドウを指定してください"}
        if corner not in engine.PIP_CORNERS or isinstance(size, bool) or not isinstance(size, int) or not 10 <= size <= 50:
            return 400, {"ok": False, "error": "位置か大きさが、正しくありません"}
        ok, msg = (self.streamer.set_pip(0, corner, size, camera=cam) if cam
                   else self.streamer.set_pip(hwnd, corner, size))
        if ok:
            self.settings = replace(self.settings, pip_corner=corner, pip_size=size)           # 次に重ねるときの、初めの値にする
            self._persist()
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    def _blackout(self, body: dict) -> tuple[int, dict]:
        """見せたくないウィンドウの、自動ブラックアウトの、入・切と、ルール。配信中にも、変えられる(すぐ反映する)。"""
        enabled, rules = body.get("enabled"), body.get("rules")
        if not isinstance(enabled, bool) or not isinstance(rules, list) or len(rules) > 200:
            return 400, {"ok": False, "error": "不正な指定です"}
        s = engine.Settings.from_dict({"blackout": enabled, "blackout_rules": rules})
        self.settings = replace(self.settings, blackout=s.blackout, blackout_rules=s.blackout_rules)
        self._persist()
        usable = self.streamer.set_blackout(s.blackout, s.blackout_rules)
        return 200, {"ok": True, "enabled": s.blackout, "rules": s.blackout_rules, "usable": bool(usable)}

    def _window(self, body: dict) -> tuple[int, dict]:
        """配信中に、映すウィンドウを選び直す(hwnd が 0 なら、自動の追従に戻す)。"""
        if "monitor" in body and "hwnd" in body:
            return 400, {"ok": False, "error": "画面かウィンドウの、どちらか 1 つを指定してください"}
        if "monitor" in body:                                      # 画面(ディスプレイ)に切り替える
            idx = body.get("monitor")
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 15:
                return 400, {"ok": False, "error": "画面を指定してください"}
            ok, msg = self.streamer.switch_monitor(idx)
            return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}
        hwnd = body.get("hwnd")
        if isinstance(hwnd, bool) or not isinstance(hwnd, int) or not 0 <= hwnd < 2 ** 63:
            return 400, {"ok": False, "error": "ウィンドウを指定してください"}            # hwnd がない・負・大きすぎる: 「自動に戻す」と取り違えない
        ok, msg = self.streamer.switch_window(hwnd)
        return (200 if ok else 409), {"ok": ok, "msg": msg, "error": "" if ok else msg}

    # -- 診断レポート(重い・送れないとき。外には、何も送らない) --
    SOURCE_NAMES = {"monitor": "画面", "window": "ウィンドウ", "music": "音楽", "phone": "スマホカメラ", "test": "試験の模様"}
    PRESET_NAMES = {"compat": "互換性優先", "auto": "自動", "recommended": "標準", "quality": "高画質", "custom": "カスタム"}

    def _settings_line(self) -> str:
        s = self.settings
        e = s.effective()
        onoff = lambda v: "オン" if v else "オフ"                    # noqa: E731
        return (f"配信の元: {self.SOURCE_NAMES.get(s.source, s.source)} / 画質: {self.PRESET_NAMES.get(s.preset, s.preset)}"
                f"({e.height or '元の大きさ'}p{e.fps}・{e.bitrate_kbps / 1000:.1f} Mbps) / 圧縮: {s.encoder}"
                f" / 外部公開: {onoff(s.tunnel)} / 低遅延の外部公開: {onoff(s.rtsp_tunnel)} / TopazChat: {onoff(s.topaz)}"
                f" / ゲームを優先: {onoff(s.low_priority)}")

    def _bench(self) -> tuple[Optional[float], str]:
        """いまの画質で、試しの映像を圧縮する速さ(数秒)。配信していないときだけ(配信の邪魔をしない)。"""
        ffmpeg = engine.find_ffmpeg()
        if not ffmpeg:
            return None, ""
        e = self.settings.effective()
        encs = engine.usable_encoders(ffmpeg)
        enc = e.encoder if e.encoder in encs else (encs[0] if encs else "")
        if not enc:
            return None, ""
        h = e.height or 1080
        w = (h * 16 // 9) // 2 * 2
        sp = report.bench(ffmpeg, engine._encoder_args(enc, e.bitrate_kbps, 1.0, e.profile), w, h, e.fps)
        return sp, f"{h}p{e.fps} {enc}"

    def _report(self, body: dict) -> tuple[int, dict]:
        """診断レポートを作る。この PC の名前と数・設定・回線テスト・配信中の記録・主な出来事から、原因の見立てを出す。"""
        lines = report.read_log(paths.log_dir())
        perf = report.last_session([p for ln in lines if "性能:" in ln and (p := report.parse_perf(ln)) is not None])
        since = (perf[0]["t"] - 120) if perf else time.time() - 3 * 3600
        st = {k: self.speed.get(k) for k in ("ok", "up_mbps", "rtt_ms")} if self.speed.get("ok") else report.speedtest_from_log(lines)
        facts: dict[str, Any] = {"created": time.strftime("%Y-%m-%d %H:%M"), "version": VERSION, "system": report.system_info(),
                                 "speedtest": st, "perf": perf, "settings_line": self._settings_line(),
                                 "marks": report.marks_from_log(lines, since=since), "events": report.events_from_log(lines, since=since)}
        if self.streamer.phase == "idle" and body.get("bench", True) is not False:
            facts["bench"], facts["bench_label"] = self._bench()
        findings = report.analyze(facts)
        text = report.render(facts, findings)
        self._report_last = (text, report.issue_url(facts, findings))
        return 200, {"ok": True, "findings": findings, "text": text}

    def _stutter(self, _b) -> tuple[int, dict]:
        """配信中に「カクついた」を押した: 時刻の印と、その時点までの記録を残す(診断レポートが、この前後を調べる)。"""
        if not self.streamer.mark_stutter():
            return 409, {"ok": False, "error": "配信中だけ使えます"}
        return 200, {"ok": True, "msg": "記録しました。配信のあと「診断」の「診断レポート」で、このときの原因を見られます"}

    def _report_save(self, _b) -> tuple[int, dict]:
        """最後に作ったレポートを、ダウンロード フォルダ(なければ、デスクトップ)に保存して、そのフォルダを開く。"""
        text = self._report_last[0]
        if not text:
            return 409, {"ok": False, "error": "先に、レポートを作ってください"}
        home = Path.home()
        d = next((x for x in (home / "Downloads", home / "Desktop") if x.is_dir()), paths.log_dir())
        f = d / f"VRChat画面配信_診断_{time.strftime('%Y%m%d-%H%M%S')}.txt"
        try:
            f.write_text(text, encoding="utf-8-sig")              # メモ帳でも、文字化けしないように
            os.startfile(str(d))                                  # noqa: S606 (保存した場所だけ)
        except OSError:
            return 500, {"ok": False, "error": "保存できませんでした"}
        return 200, {"ok": True, "msg": f"「{d.name}」に保存しました: {f.name}"}

    def _report_github(self, _b) -> tuple[int, dict]:
        """GitHub の報告ページを、要点を書き込んだ状態で、ふだんのブラウザーで開く(送るのは、使う人が自分で行う)。"""
        url = self._report_last[1]
        if not url.startswith(report.ISSUES_URL + "?"):
            return 409, {"ok": False, "error": "先に、レポートを作ってください"}
        try:
            os.startfile(url)                                     # noqa: S606 (決まった報告ページだけ)
        except OSError:
            return 500, {"ok": False, "error": "ブラウザーを開けませんでした"}
        return 200, {"ok": True}

    def _open_videos(self, _b) -> tuple[int, dict]:
        """録画・リプレイの保存先(ビデオフォルダの「VRChat画面配信」)を、エクスプローラーで開く。開くのは、固定の場所だけ。"""
        d = recorder.videos_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.startfile(str(d))                                  # noqa: S606 (固定の保存先だけ)
        except OSError:
            return 500, {"ok": False, "error": "フォルダを開けませんでした"}
        return 200, {"ok": True}

    def autostart(self, set_name: str = "", start: bool = False) -> None:
        """起動のオプション(--set 名前 / --start)。設定セットを適用して、前回の設定で、配信を始める(OBS の起動パラメーターに相当)。"""
        try:
            if set_name and self.streamer.phase != "idle":
                log.warning("配信中なので、設定セット「%s」は、適用しません", set_name)
            elif set_name:
                data = self.profiles.get(set_name)
                if data is None:
                    log.warning("設定セット「%s」がありません", set_name)
                else:
                    self.settings = engine.Settings.from_dict({**asdict(self.settings), **data})
                    self._persist()
                    log.info("設定セット「%s」を適用しました", set_name)
            if start:
                code, obj = self._start({"settings": asdict(self.settings)})
                log.info("起動オプション --start: %s %s", code, obj)
        except Exception:  # noqa: BLE001
            log.exception("起動オプションの実行に失敗")

    def _persist(self) -> None:
        if self.settings.source != "test":
            save_settings(self.settings)

    def _quiet(self, body: dict) -> tuple[int, dict]:
        """「PC では鳴らさない(VRChat の中で聞く)」を変える。配信中でも使え、すぐ見直す。"""
        mode = body.get("mode", self.settings.quiet_local)
        device = body.get("device")
        if mode not in quiet.MODES or (device is not None and (not isinstance(device, str) or len(device) > 200)):
            return 400, {"ok": False, "error": "値が正しくありません"}
        patch = {"quiet_local": mode, **({"quiet_device": device} if device is not None else {})}
        self.settings = replace(self.settings, **patch)
        self._persist()
        self.streamer.set_quiet(mode, device)
        return 200, {"ok": True, "msg": "", "error": "", "settings": asdict(self.settings)}

    def _quiet_devices(self, _q) -> dict:
        """移す先に選べる出力機器(既定の機器以外)。"""
        rc, out = engine.run_proccap(["--route-state"])
        return {"ok": rc == 0, "devices": quiet.candidates(quiet.parse_state(out)[0]) if rc == 0 else []}

    def _music_look(self, body: dict) -> tuple[int, dict]:
        """音楽の画面の見た目(デザイン・演出)を変える。配信中でも使え、配信中の画面に、すぐ映る。"""
        patch: dict = {}
        for k in engine.Streamer.MUSIC_LOOK:
            if k not in body:
                continue
            v = body[k]
            if (k == "lyric_style" and v not in engine.LYRIC_STYLES) or (k != "lyric_style" and not isinstance(v, bool)):
                return 400, {"ok": False, "error": f"{k} の値が正しくありません"}
            patch[k] = v
        if not patch:
            return 400, {"ok": False, "error": "変える項目がありません"}
        self.settings = replace(self.settings, **patch)
        self._persist()
        self.streamer.set_music_look(**patch)
        return 200, {"ok": True, "msg": "", "error": "", "settings": asdict(self.settings)}

    def _audio(self, body: dict) -> tuple[int, dict]:
        """取り込む音を変える。配信中なら、その場で切り替える(同じ形式なら、配信は止まらない)。"""
        dev = body.get("audio_device")
        if not isinstance(dev, str) or len(dev) > 300:
            return 400, {"ok": False, "error": "不正な指定です"}
        self.settings = replace(self.settings, audio_device=dev)
        self._persist()
        if self.streamer.phase == "live":
            ok, err = self.streamer.change_audio(dev)
            return (200, {"ok": True, "settings": asdict(self.settings)}) if ok else (409, {"ok": False, "error": err})
        return 200, {"ok": True, "settings": asdict(self.settings)}

    def _mixer(self, body: dict) -> tuple[int, dict]:
        """アプリごとの音量・ミュート。配信中なら、その場で反映する。"""
        exe = body.get("exe")
        if not isinstance(exe, str) or not exe.strip() or len(exe) > 80:
            return 400, {"ok": False, "error": "不正な指定です"}
        vol, mute = body.get("vol"), body.get("mute")
        if vol is not None:
            if isinstance(vol, bool) or not isinstance(vol, (int, float)):
                return 400, {"ok": False, "error": "音量が不正です"}
            vol = max(0, min(int(vol), 150))
        if mute is not None and not isinstance(mute, bool):
            return 400, {"ok": False, "error": "ミュートの指定が不正です"}
        key = exe.strip().lower()
        m = dict(self.settings.mix)
        cur = dict(m.get(key, {"vol": 100, "mute": key in engine.MIX_DEFAULT_MUTED}))
        if vol is not None:
            cur["vol"] = vol
        if mute is not None:
            cur["mute"] = mute
        m[key] = cur
        self.settings = replace(self.settings, mix=m)
        self._persist()
        self.streamer.set_mix(key, vol, mute)
        return 200, {"ok": True}

    def _sessions(self, _q) -> dict:
        """音を出している(出したことがある)アプリの一覧。待機中のミキサーに出す。"""
        now = time.time()
        if now - self._sess_at > 1.0:
            self._sess = engine.mix_apps(engine.list_audio_sessions())
            self._sess_at = now
        out = []
        for a in self._sess:
            e = self.settings.mix.get(a["key"], {"vol": 100, "mute": a["key"] in engine.MIX_DEFAULT_MUTED})
            out.append({"key": a["key"], "exe": a["exe"], "name": engine.display_name(a["exe"]), "vol": e["vol"],
                        "mute": e["mute"], "active": a["active"], "level_db": engine.to_db(a["peak"]), "peak_db": None})
        return {"supported": engine.app_audio_supported(), "apps": out}

    def _copy(self, body: dict) -> tuple[int, dict]:
        key = body.get("key", "")
        if key == "phonecam":
            url = (self.streamer._phonecam_view() or {}).get("url") or None
        else:
            url = self.streamer.urls.get(key) if isinstance(key, str) else None
        if not url:
            return 404, {"ok": False, "error": "そのリンクはまだありません"}
        return (200, {"ok": True}) if copy_to_clipboard(url) else (500, {"ok": False, "error": "コピーできませんでした"})

    def _dismiss(self, body: dict) -> tuple[int, dict]:
        key = body.get("key", "")
        if isinstance(key, str):
            self.streamer.dismiss(key)
        return 200, {"ok": True}

    def _selftest(self, _b) -> tuple[int, dict]:
        if self.streamer.phase != "live":
            return 409, {"ok": False, "error": "配信中のみ実行できます"}
        if self.selftest.get("running"):
            return 409, {"ok": False, "error": "実行中です"}
        self.selftest = {"running": True, "steps": [], "done": False}
        urls = dict(self.streamer.urls)
        ffmpeg = self.devices.ffmpeg

        def run() -> None:
            try:
                steps = selftest.run_selftest(urls, ffmpeg, lambda s: self.selftest["steps"].append(s))
                self.selftest = {"running": False, "steps": steps, "done": True,
                                 "ok": all(s["ok"] for s in steps)}
            except Exception:
                log.exception("接続テストに失敗")
                self.selftest = {"running": False, "steps": self.selftest.get("steps", []), "done": True, "ok": False}
        threading.Thread(target=run, daemon=True).start()
        return 202, {"ok": True}

    @staticmethod
    def _live_source(snap: dict, s) -> str:
        """いま、実際に映しているもの(配信中に、画面とウィンドウを切り替えたあとは、始めた時の設定と、違う)。"""
        fol = snap.get("follow")
        if fol and s.source in ("monitor", "window"):
            return "monitor" if fol.get("monitor") is not None else "window"
        return s.source

    def _diag_facts(self) -> dict:
        """診断に使う、いまの事実(配信の状態・設定・環境)。"""
        snap = self.streamer.snapshot()
        s = self.settings
        bo = snap.get("blackout") or {}
        fol = snap.get("follow") or {}
        facts: dict[str, Any] = {
            "phase": snap.get("phase"), "source": self._live_source(snap, s), "test": s.source == "test", "elapsed": snap.get("elapsed", 0),
            "hidden": bool(snap.get("hidden")), "auto_hidden": bool(bo.get("active")), "blackout_label": bo.get("label", ""),
            "muted": bool(snap.get("muted")), "follow_waiting": bool(fol.get("waiting")),
            "video": snap.get("video") or {}, "audio": snap.get("audio") or {}, "warnings": dict(snap.get("warnings") or {}),
            "urls": dict(snap.get("urls") or {}),
            "tunnel": bool(s.tunnel), "tunnel_state": snap.get("tunnel"), "lan": bool(s.lan),
            "rtsp_tunnel_want": bool(s.rtsp_tunnel), "rtsp_tunnel_state": (snap.get("rtsp_tunnel") or {}).get("state"),
            "topaz_want": bool(s.topaz), "topaz_state": (snap.get("topaz") or {}).get("state"),
            "encoder_fallback": "encoder" in (snap.get("warnings") or {}), "record_on": bool(s.record or s.replay_seconds),
        }
        p = getattr(self.streamer, "ports", None)
        if p is not None:
            facts["ports"] = {"rtsp": p.rtsp, "hls": p.hls, "internal": p.internal}
        try:
            facts["vrchat_running"] = any(v.lower() == "vrchat.exe" for v in engine.process_exe_map().values())
        except Exception:  # noqa: BLE001
            facts["vrchat_running"] = None
        if facts["record_on"]:
            try:
                facts["disk_free_gb"] = recorder.free_bytes(recorder.videos_dir()) / 1e9
            except Exception:  # noqa: BLE001
                pass
        return facts

    def _diagnose(self, _b) -> tuple[int, dict]:
        """映らない原因を調べる。状態からわかるものは、すぐ出し、実際の映像・接続の確認は、あとから足す。"""
        if self.streamer.phase != "live":
            with self._diag_lock:
                self._diag_id += 1
                self.diagnosis = {"running": False, "findings": diagnose.analyze({"phase": self.streamer.phase}), "done": True, "at": time.time()}
            return 409, {"ok": False, "error": "配信中のみ実行できます"}
        facts = self._diag_facts()
        with self._diag_lock:                                                # 確かめて、「調べている」にするまでを、一度に(連打で、二重に始めない)
            if self.streamer.phase != "live":                                # 事実を集めている間に、止まった
                return 409, {"ok": False, "error": "配信中のみ実行できます"}
            if self.diagnosis.get("running"):
                return 409, {"ok": False, "error": "調べています"}
            self._diag_id += 1
            my = self._diag_id
            self.diagnosis = {"running": True, "findings": diagnose.analyze(facts), "done": False, "at": time.time(), "step": "映像を確かめています…"}
        urls, ffmpeg = dict(self.streamer.urls), self.devices.ffmpeg

        def put(d: dict) -> None:
            with self._diag_lock:
                if self._diag_id == my and self.streamer.phase == "live":       # 配信を止めた・始め直した、あとの、古い結果は、捨てる
                    self.diagnosis = d

        def run() -> None:
            try:
                probe: dict[str, Any] = {}
                local = urls.get("local_hls")
                if local:
                    probe["advancing"] = diagnose.probe_playlist(local, wait=5.0)          # 区間の長さ(最大 2 秒)より、十分に、長く待つ
                    probe["luma"] = diagnose.probe_luma(ffmpeg, local) if ffmpeg else None
                    if probe["advancing"] is None and probe["luma"] is None:
                        probe["error"] = "配信サーバーが、応答しません"
                facts["probe"] = probe
                put({"running": True, "findings": diagnose.analyze(facts), "done": False, "at": time.time(), "step": "リンクを確かめています(最大 1 分)…"})
                steps = selftest.run_selftest(urls, ffmpeg, lambda s: None)
                facts2 = {**self._diag_facts(), "probe": probe, "steps": steps}
                put({"running": False, "findings": diagnose.analyze(facts2), "done": True, "at": time.time()})
            except Exception:  # noqa: BLE001
                log.exception("診断に失敗")
                put({"running": False, "findings": self.diagnosis.get("findings", []), "done": True, "at": time.time(), "error": "診断の途中で、問題が起きました"})
        threading.Thread(target=run, daemon=True).start()
        return 202, {"ok": True}

    def _refresh(self, _b) -> tuple[int, dict]:
        self.devices.refresh_async()
        return 202, {"ok": True}

    def _open_sound_settings(self, _b) -> tuple[int, dict]:
        """Windows の「アプリの音量とデバイスの設定」を開く(アプリごとの出力先を変えるため)。開く先は固定。"""
        try:
            os.startfile("ms-settings:apps-volume")  # type: ignore[attr-defined]
        except OSError:
            log.exception("サウンド設定を開けませんでした")
            return 500, {"ok": False, "error": "開けませんでした"}
        return 200, {"ok": True}

    def _quit(self, _b) -> tuple[int, dict]:
        threading.Thread(target=self.on_quit, daemon=True).start()
        return 202, {"ok": True}

    # -- YouTube (VRCStream) --
    YT_SETTING_KEYS = ("yt_clipboard", "yt_vrclog", "yt_auto_update", "yt_allow720")

    def _yt_watch_loop(self) -> None:
        while not self._yt_stop.wait(0.75):
            try:
                if self.settings.yt_clipboard:
                    seq = youtube.clipboard_sequence()
                    if seq is not None and seq != self._yt_clip_mon.sequence:
                        text = youtube.read_clipboard_text()
                        watch_url = self._yt_clip_mon.feed(text, seq, enabled=True)
                        if watch_url and not self.yt.snapshot()["busy"]:
                            self.yt.submit(
                                watch_url,
                                allow720=self.settings.yt_allow720,
                                on_done=lambda res: copy_to_clipboard(res["url"]),
                                auto_update_on_fail=self.settings.yt_auto_update,
                            )
                if self.settings.yt_vrclog:
                    for watch_url in self._yt_vrc_watcher.poll():
                        vid, _ = youtube.canonical_url(watch_url)
                        now = time.monotonic()
                        if now - self._yt_vrc_recent.get(vid, -999.0) < 20.0:
                            continue
                        self._yt_vrc_recent[vid] = now
                        if not self.yt.snapshot()["busy"]:
                            self.yt.submit(
                                watch_url,
                                allow720=self.settings.yt_allow720,
                                auto_update_on_fail=self.settings.yt_auto_update,
                            )
            except Exception:  # noqa: BLE001
                log.exception("YouTube 自動検知ループでエラー")

    def _yt_state(self, _q) -> dict:
        return self.yt.snapshot()

    def _yt_resolve(self, body: dict) -> tuple[int, dict]:
        url = body.get("url")
        force = body.get("force", False)
        allow720 = body.get("allow720")
        if allow720 is None:
            allow720 = self.settings.yt_allow720
        if not isinstance(url, str) or not isinstance(force, bool) or not isinstance(allow720, bool):
            return 400, {"ok": False, "error": "URL または設定の形式が不正です"}
        try:
            youtube.canonical_url(url)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        if self.yt.snapshot()["busy"]:
            return 409, {"ok": False, "error": "別の動画を変換中です"}
        ok, msg = self.yt.submit(
            url,
            force=force,
            allow720=allow720,
            auto_update_on_fail=self.settings.yt_auto_update,
        )
        if not ok:
            code = 409 if "変換中" in msg else 400
            return code, {"ok": False, "error": msg}
        return 200, {"ok": True}

    def _yt_copy(self, _body: dict) -> tuple[int, dict]:
        res = self.yt.snapshot().get("result")
        url = res.get("url") if isinstance(res, dict) else None
        if not url:
            return 404, {"ok": False, "error": "まだ取得した結果がありません"}
        return (200, {"ok": True}) if copy_to_clipboard(url) else (500, {"ok": False, "error": "コピーできませんでした"})

    def _yt_engine_update(self, _body: dict) -> tuple[int, dict]:
        self.yt.start_engine_update(force=True)
        return 202, {"ok": True}

    def _yt_settings(self, body: dict) -> tuple[int, dict]:
        patch: dict[str, bool] = {}
        for k in self.YT_SETTING_KEYS:
            if k not in body:
                continue
            v = body[k]
            if not isinstance(v, bool):
                return 400, {"ok": False, "error": f"{k} は true か false で指定してください"}
            patch[k] = v
        if not patch:
            return 400, {"ok": False, "error": "変える項目がありません"}
        self.settings = replace(self.settings, **patch)
        self._persist()
        if patch.get("yt_clipboard"):
            self._yt_clip_mon.sequence = youtube.clipboard_sequence()
        return 200, {"ok": True, "settings": asdict(self.settings)}
