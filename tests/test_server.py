"""UI サーバーのテスト。特に、別サイトのページなどから勝手に操作されないこと(認証・Host/Origin 検証)を確かめる。"""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import paths  # noqa: E402
import server  # noqa: E402


class FakeStreamer:
    def mark_stutter(self):
        return self.phase == "live"

    def __init__(self):
        self.phase = "idle"
        self.urls = {}
        self.warnings = {}
        self.started_with = None
        self.stopped = 0
        self.dismissed = []

    def snapshot(self):
        return {"phase": self.phase, "error": "", "warnings": self.warnings, "urls": self.urls, "elapsed": 0,
                "fps": "", "speed": "", "tunnel": "off", "audio": {"mode": "none", "device": "", "level_db": None}}

    def start(self, s):
        self.started_with = s
        self.phase = "live"

    def stop(self):
        self.stopped += 1
        self.phase = "idle"

    def set_music_look(self, **look):
        self.music_look = look

    def set_quiet(self, mode, device=None):
        self.quiet = (mode, device)

    def dismiss(self, k):
        self.dismissed.append(k)

    def refresh_idle_image(self):
        self.idle_refreshed = getattr(self, 'idle_refreshed', 0) + 1


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = self.tmp.name
        self.streamer = FakeStreamer()
        self.quit_called = threading.Event()
        self.app = server.AppServer(self.streamer, ROOT / "ui", server.LogBuffer(), on_quit=self.quit_called.set)
        threading.Thread(target=self.app.httpd.serve_forever, daemon=True).start()
        self.copied = []
        self._orig_copy = server.copy_to_clipboard
        server.copy_to_clipboard = lambda t: (self.copied.append(t), True)[1]

    def tearDown(self):
        server.copy_to_clipboard = self._orig_copy
        self.app.stop()
        if self._env is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._env
        self.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, host="default", token=True, ctype=True):
        h = {}
        if token is True:
            h["X-Token"] = self.app.token
        elif token:
            h["X-Token"] = token
        payload = None
        if body is not None:
            payload = body if isinstance(body, (bytes, str)) else json.dumps(body)
            if isinstance(payload, str):
                payload = payload.encode()
            if ctype:
                h["Content-Type"] = "application/json"
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.app.port}" if host == "default" else host)
        for k, v in h.items():
            c.putheader(k, v)
        if payload is not None:
            c.putheader("Content-Length", str(len(payload)))
        c.endheaders(payload)
        r = c.getresponse()
        data = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = None
        return r.status, parsed, data, hdrs


class AuthTests(ServerTestBase):
    def test_page_requires_token(self):
        self.assertEqual(self.req("GET", "/", token=False)[0], 403)
        self.assertEqual(self.req("GET", "/?t=wrong", token=False)[0], 403)

    def test_page_with_token_is_served_with_csp(self):
        st, _, data, hdrs = self.req("GET", f"/?t={self.app.token}", token=False)
        self.assertEqual(st, 200)
        self.assertIn(self.app.token.encode(), data)
        self.assertNotIn(b"__TOKEN__", data)
        self.assertIn("script-src 'self'", hdrs.get("Content-Security-Policy", ""))
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")

    def test_api_requires_token(self):
        for tok in (False, "wrong", ""):
            self.assertEqual(self.req("GET", "/api/state", token=tok)[0], 403, tok)
        self.assertEqual(self.req("GET", "/api/state")[0], 200)

    def test_wrong_host_rejected_everywhere(self):
        # DNS リバインディング対策
        for path in (f"/?t={self.app.token}", "/api/state", "/app.js"):
            self.assertEqual(self.req("GET", path, host="evil.example.com")[0], 403, path)
        self.assertEqual(self.req("GET", "/api/state", host=f"localhost:{self.app.port}")[0], 200)

    def test_post_requires_json_content_type(self):
        self.assertEqual(self.req("POST", "/api/stop", body={}, ctype=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/stop", body="x=1", headers={"Content-Type": "text/plain"}, ctype=False)[0], 403)

    def test_cross_origin_post_rejected(self):
        st = self.req("POST", "/api/stop", body={}, headers={"Origin": "https://evil.example.com"})[0]
        self.assertEqual(st, 403)
        self.assertEqual(self.streamer.stopped, 0)

    def test_same_origin_post_allowed(self):
        st = self.req("POST", "/api/stop", body={}, headers={"Origin": f"http://127.0.0.1:{self.app.port}"})[0]
        self.assertEqual(st, 202)

    def test_bad_json_and_oversized_body(self):
        self.assertEqual(self.req("POST", "/api/start", body="{not json")[0], 400)
        self.assertEqual(self.req("POST", "/api/start", body="[1,2]")[0], 400)
        big = '{"x":"' + "a" * (server.MAX_BODY + 10) + '"}'
        self.assertEqual(self.req("POST", "/api/start", body=big)[0], 400)

    def test_static_whitelist_and_traversal(self):
        self.assertEqual(self.req("GET", "/app.css", token=False)[0], 200)
        self.assertEqual(self.req("GET", "/app.js", token=False)[0], 200)
        for p in ("/../engine.py", "/engine.py", "/ui/app.js", "/..%2fengine.py", "/index.html", "/settings.json"):
            self.assertEqual(self.req("GET", p, token=False)[0], 404, p)

    def test_unknown_route_and_method(self):
        self.assertEqual(self.req("GET", "/api/nope")[0], 404)
        self.assertEqual(self.req("POST", "/nope", body={})[0], 405)


class ApiTests(ServerTestBase):
    def test_state_shape(self):
        st, d, _, _ = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        for k in ("phase", "settings", "logs", "selftest", "version", "urls", "audio"):
            self.assertIn(k, d)

    def test_start_normalizes_settings_and_goes_live(self):
        st, d, _, _ = self.req("POST", "/api/start", body={"settings": {"fps": 9999, "source": "test", "evil": 1}})
        self.assertEqual(st, 202)
        for _ in range(50):
            if self.streamer.started_with:
                break
            time.sleep(0.05)
        self.assertEqual(self.streamer.started_with.fps, 60)
        self.assertEqual(self.streamer.started_with.source, "test")

    def test_start_rejected_when_busy(self):
        self.streamer.phase = "live"
        self.assertEqual(self.req("POST", "/api/start", body={"settings": {}})[0], 409)

    def test_settings_saved_and_reloaded(self):
        st, d, _, _ = self.req("POST", "/api/settings", body={"settings": {"preset": "compat", "lan": True}})
        self.assertEqual(st, 200)
        self.assertEqual(server.load_settings().preset, "compat")
        self.assertTrue(server.load_settings().lan)

    def test_test_source_is_not_persisted(self):
        self.req("POST", "/api/settings", body={"settings": {"source": "test", "preset": "quality"}})
        self.assertEqual(server.load_settings().source, "monitor")

    def test_settings_locked_while_live(self):
        self.streamer.phase = "live"
        self.assertEqual(self.req("POST", "/api/settings", body={"settings": {"lan": True}})[0], 409)

    def test_music_look_changes_while_live(self):
        self.streamer.phase = "live"
        st, d, _, _ = self.req("POST", "/api/music-look", body={"lyric_style": "karaoke", "music_visualizer": False})
        self.assertEqual(st, 200)
        self.assertEqual(self.streamer.music_look, {"lyric_style": "karaoke", "music_visualizer": False})
        self.assertEqual(server.load_settings().lyric_style, "karaoke")        # 次の配信にも残る
        self.assertFalse(server.load_settings().music_visualizer)
        # 決まった値だけを受け付ける(ほかの設定は、配信中は変えられないまま)
        for bad in ({"lyric_style": "evil"}, {"music_visualizer": "yes"}, {"source": "monitor"}, {}):
            self.assertEqual(self.req("POST", "/api/music-look", body=bad)[0], 400)
        self.assertEqual(server.load_settings().source, "monitor")

    def test_copy_only_known_urls(self):
        self.streamer.urls = {"public_hls": "https://a.trycloudflare.com/live/index.m3u8"}
        self.assertEqual(self.req("POST", "/api/copy", body={"key": "public_hls"})[0], 200)
        self.assertEqual(self.copied, ["https://a.trycloudflare.com/live/index.m3u8"])
        # 任意のテキストはコピーできない(URL のキーしか受け付けない)
        self.assertEqual(self.req("POST", "/api/copy", body={"key": "calc.exe"})[0], 404)
        self.assertEqual(self.req("POST", "/api/copy", body={"key": 5})[0], 404)
        self.assertEqual(self.req("POST", "/api/copy", body={"text": "anything"})[0], 404)
        self.assertEqual(len(self.copied), 1)

    def test_dismiss(self):
        self.assertEqual(self.req("POST", "/api/dismiss", body={"key": "url_changed"})[0], 200)
        self.assertEqual(self.streamer.dismissed, ["url_changed"])

    def test_selftest_requires_live(self):
        self.assertEqual(self.req("POST", "/api/selftest", body={})[0], 409)

    def test_state_includes_music_info(self):
        d = self.req("GET", "/api/state")[1]
        self.assertTrue({"track", "spotify"} <= set(d["music"]))

    def test_idle_music_mode_shows_track_before_streaming(self):
        orig = engine.current_track
        engine.current_track = lambda: (True, "YOASOBI - アイドル")
        try:
            self.req("POST", "/api/settings", body={"settings": {"source": "music"}})
            d = self.req("GET", "/api/state")[1]
            self.assertEqual(d["music"], {"track": "YOASOBI - アイドル", "spotify": True})
        finally:
            engine.current_track = orig

    def test_music_source_is_saved_and_reloaded(self):
        self.req("POST", "/api/settings", body={"settings": {"source": "music"}})
        self.assertEqual(server.load_settings().source, "music")

    def test_open_sound_settings_opens_only_the_fixed_target(self):
        opened = []
        orig = os.startfile
        os.startfile = lambda target: opened.append(target)
        try:
            # リクエストで開く先を指定することはできない(固定の設定ページだけ)
            self.assertEqual(self.req("POST", "/api/open-sound-settings", body={"target": "calc.exe"})[0], 200)
        finally:
            os.startfile = orig
        self.assertEqual(opened, ["ms-settings:apps-volume"])
        self.assertEqual(self.req("POST", "/api/open-sound-settings", body={}, token=False)[0], 403)

    def test_quit_triggers_callback(self):
        self.assertEqual(self.req("POST", "/api/quit", body={})[0], 202)
        self.assertTrue(self.quit_called.wait(2))

    def test_devices_endpoint_excludes_own_window_and_is_json(self):
        self.app.devices.ready = True
        st, d, _, _ = self.req("GET", "/api/devices")
        self.assertEqual(st, 200)
        self.assertTrue(all(not w["title"].startswith(server.APP_TITLE) for w in d["windows"]))
        self.assertIn("presets", d)


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = self.tmp.name

    def tearDown(self):
        if self._env is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._env
        self.tmp.cleanup()

    def test_missing_file_gives_defaults(self):
        self.assertEqual(server.load_settings(), engine.Settings())

    def test_corrupt_file_gives_defaults_and_is_backed_up(self):
        f = paths.settings_file()
        f.write_text("{ this is not json", encoding="utf-8")
        self.assertEqual(server.load_settings(), engine.Settings())
        self.assertTrue(f.with_suffix(".bak").exists())

    def test_wrong_shape_gives_defaults(self):
        paths.settings_file().write_text('["a"]', encoding="utf-8")
        self.assertEqual(server.load_settings(), engine.Settings())
        paths.settings_file().write_text('{"settings": "x"}', encoding="utf-8")
        self.assertEqual(server.load_settings(), engine.Settings())

    def test_roundtrip(self):
        s = engine.Settings.from_dict({"preset": "quality", "tunnel": False, "monitor_index": 2})
        server.save_settings(s)
        self.assertEqual(server.load_settings(), s)


class LogBufferTests(unittest.TestCase):
    def test_ring_buffer(self):
        import logging
        buf = server.LogBuffer(maxlen=3)
        lg = logging.getLogger("t.logbuf")
        lg.propagate = False
        lg.setLevel(logging.INFO)
        lg.addHandler(buf)
        for i in range(5):
            lg.info("line %d", i)
        self.assertEqual(len(buf.lines), 3)
        self.assertIn("line 4", buf.lines[-1])


if __name__ == "__main__":
    unittest.main()
