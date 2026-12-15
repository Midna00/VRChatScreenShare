"""YouTube の HD リンク(VRCStream の組み込み)の約束。TEST_SPEC.md を参照。このファイルは変えない。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import youtube  # noqa: E402

VID = "dQw4w9WgXcQ"


def _direct(expire: int) -> str:
    return f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{expire}/ei/x/id/abc/file/index.m3u8"


def _summary(expire: int, now: float, h: int = 1080) -> dict:
    return {"id": VID, "width": h * 16 // 9, "height": h, "vcodec": "avc1.640028", "acodec": "mp4a.40.2",
            "expires_unix": expire, "resolved_at_unix": now, "title": "テストの動画"}


def _wait_idle(svc, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if not svc.snapshot()["busy"]:
            return svc.snapshot()
        time.sleep(0.02)
    raise AssertionError("変換が終わらない")


class UrlTests(unittest.TestCase):
    def test_canonical_url_accepts_youtube_forms(self):
        for u in (f"https://www.youtube.com/watch?v={VID}&t=10", f"https://youtu.be/{VID}", f"https://m.youtube.com/shorts/{VID}",
                  f"https://youtube.com/live/{VID}", f"https://music.youtube.com/watch?v={VID}", f"  https://www.youtube.com/embed/{VID}  "):
            self.assertEqual(youtube.canonical_url(u), (VID, f"https://www.youtube.com/watch?v={VID}"), u)

    def test_canonical_url_rejects_others(self):
        for u in ("", "abc", f"https://evil.com/watch?v={VID}", f"https://www.youtube.com.evil.com/watch?v={VID}",
                  f"https://user:pw@www.youtube.com/watch?v={VID}", "https://www.youtube.com/watch?v=short",
                  f"file:///C:/watch?v={VID}", f"https://www.youtube.com/playlist?list={VID}", None, 5):
            with self.assertRaises(ValueError, msg=repr(u)):
                youtube.canonical_url(u)

    def test_direct_expiry_only_for_googlevideo_hls(self):
        self.assertEqual(youtube.direct_expiry(_direct(2000000000)), 2000000000)
        self.assertEqual(youtube.direct_expiry("https://evil.com/api/manifest/hls_variant/expire/2000000000/"), 0)
        self.assertEqual(youtube.direct_expiry("http://manifest.googlevideo.com/api/manifest/hls_variant/expire/2000000000/"), 0)
        self.assertEqual(youtube.direct_expiry("https://rr1.googlevideo.com/videoplayback?expire=2000000000"), 0)


class FormatTests(unittest.TestCase):
    def test_choose_hls_prefers_1080_with_audio_and_japanese(self):
        exp = int(time.time()) + 6 * 3600
        fmts = [
            {"width": 1920, "height": 1080, "vcodec": "avc1.640028", "acodec": "mp4a.40.2", "url": _direct(exp), "language": "en"},
            {"width": 1920, "height": 1080, "vcodec": "avc1.640028", "acodec": "mp4a.40.2", "url": _direct(exp), "language": "ja", "format_id": "ja"},
            {"width": 1920, "height": 1080, "vcodec": "vp09", "acodec": "mp4a.40.2", "url": _direct(exp)},
            {"width": 1920, "height": 1080, "vcodec": "avc1", "acodec": "none", "url": _direct(exp)},
            {"width": 2560, "height": 1440, "vcodec": "avc1", "acodec": "mp4a", "url": _direct(exp)},
            {"width": 1280, "height": 720, "vcodec": "avc1", "acodec": "mp4a", "url": _direct(exp)},
        ]
        self.assertEqual(youtube.choose_hls({"formats": fmts}, False)["format_id"], "ja")

    def test_choose_hls_720_only_when_allowed(self):
        exp = int(time.time()) + 6 * 3600
        info = {"formats": [{"width": 1280, "height": 720, "vcodec": "avc1", "acodec": "mp4a", "url": _direct(exp)}]}
        self.assertIsNone(youtube.choose_hls(info, False))
        self.assertEqual(youtube.choose_hls(info, True)["height"], 720)

    def test_choose_hls_skips_links_about_to_expire(self):
        exp = int(time.time()) + youtube.EXPIRY_MARGIN - 5
        info = {"formats": [{"width": 1920, "height": 1080, "vcodec": "avc1", "acodec": "mp4a", "url": _direct(exp)}]}
        self.assertIsNone(youtube.choose_hls(info, False))

    def test_valid_record(self):
        now = time.time()
        exp = int(now) + 6 * 3600
        self.assertTrue(youtube.valid_record(_direct(exp), _summary(exp, now), VID, False, now=now))
        self.assertFalse(youtube.valid_record(_direct(exp), _summary(exp, now), "xxxxxxxxxxx", False, now=now))
        self.assertFalse(youtube.valid_record(_direct(exp + 1), _summary(exp, now), VID, False, now=now))      # 対になっていない
        self.assertFalse(youtube.valid_record(_direct(exp), _summary(exp, now - youtube.CACHE_TTL - 1), VID, False, now=now))
        self.assertFalse(youtube.valid_record(_direct(exp), _summary(exp, now, 720), VID, False, now=now))
        self.assertTrue(youtube.valid_record(_direct(exp), _summary(exp, now, 720), VID, True, now=now))
        self.assertFalse(youtube.valid_record(_direct(exp), "x", VID, False, now=now))


def _wheel(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return b.getvalue()


class EngineUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_extract_wheel_safe_blocks_zip_slip(self):
        dest = self.data / "out"
        dest.mkdir()
        youtube.extract_wheel_safe(_wheel({"yt_dlp/__init__.py": "x", "../evil.py": "x", "/abs.py": "x", "a/../../evil2.py": "x"}), dest)
        self.assertTrue((dest / "yt_dlp" / "__init__.py").is_file())
        self.assertFalse((self.data / "evil.py").exists())
        self.assertFalse((self.data / "evil2.py").exists())

    def _fake(self, whls: dict, bad_hash=False):
        def fetch_latest(dist):
            data = whls[dist]
            sha = hashlib.sha256(data).hexdigest()
            return "2099.1.1", f"https://files.pythonhosted.org/{dist}.whl", ("0" * 64 if bad_hash else sha)

        def download(url):
            return whls[url.rsplit("/", 1)[1][:-4]]
        return fetch_latest, download

    def _ok_whls(self):
        return {"yt-dlp": _wheel({"yt_dlp/__init__.py": "V = 1\n"}), "yt-dlp-ejs": _wheel({"yt_dlp_ejs/__init__.py": "V = 1\n"})}

    def test_update_installs_verified_wheels(self):
        f, d = self._fake(self._ok_whls())
        r = youtube.update_engine(self.data, force=True, fetch_latest=f, download=d)
        self.assertTrue(r["updated"])
        ov = self.data / "yt-dlp-overlay"
        self.assertTrue((ov / "yt_dlp" / "__init__.py").is_file())
        self.assertTrue((ov / "yt_dlp_ejs" / "__init__.py").is_file())
        # 24 時間以内なら、問い合わせない
        called = []
        r2 = youtube.update_engine(self.data, force=False, fetch_latest=lambda n: called.append(n), download=d)
        self.assertEqual(called, [])
        self.assertFalse(r2["updated"])

    def test_bad_hash_keeps_the_current_overlay(self):
        f, d = self._fake(self._ok_whls())
        youtube.update_engine(self.data, force=True, fetch_latest=f, download=d)
        before = (self.data / "yt-dlp-overlay" / "yt_dlp" / "__init__.py").read_text()
        whls = {"yt-dlp": _wheel({"yt_dlp/__init__.py": "V = 2\n"}), "yt-dlp-ejs": _wheel({"yt_dlp_ejs/__init__.py": "V = 2\n"})}
        f2, d2 = self._fake(whls, bad_hash=True)

        def newer(dist):
            v, u, s = f2(dist)
            return "2100.1.1", u, s
        with self.assertRaises(Exception):
            youtube.update_engine(self.data, force=True, fetch_latest=newer, download=d2)
        self.assertEqual((self.data / "yt-dlp-overlay" / "yt_dlp" / "__init__.py").read_text(), before)
        self.assertEqual([p.name for p in self.data.iterdir() if "tmp" in p.name or "old" in p.name], [])

    def test_wheel_without_the_package_is_rejected(self):
        whls = {"yt-dlp": _wheel({"other/__init__.py": "x"}), "yt-dlp-ejs": _wheel({"yt_dlp_ejs/__init__.py": "x"})}
        f, d = self._fake(whls)
        with self.assertRaises(Exception):
            youtube.update_engine(self.data, force=True, fetch_latest=f, download=d)
        self.assertFalse((self.data / "yt-dlp-overlay" / "other").exists())


class WatcherTests(unittest.TestCase):
    def test_clipboard_monitor(self):
        m = youtube.ClipboardMonitor()
        self.assertEqual(m.feed(f"https://youtu.be/{VID}", 1), f"https://www.youtube.com/watch?v={VID}")
        self.assertIsNone(m.feed(f"https://youtu.be/{VID}", 1))           # 同じ番号は読まない
        self.assertIsNone(m.feed(f"https://youtu.be/{VID}", 2))           # 同じ動画は 2 度変換しない
        self.assertIsNone(m.feed("ただの文字", 3))
        self.assertIsNone(m.feed("https://youtu.be/aaaaaaaaaaa", 4, enabled=False))
        self.assertEqual(m.feed("https://youtu.be/aaaaaaaaaaa", 5), "https://www.youtube.com/watch?v=aaaaaaaaaaa")

    def test_vrc_log_watcher_reads_only_new_youtube_lines(self):
        with tempfile.TemporaryDirectory() as t:
            log = Path(t) / "output_log_2026-12-15_10-00-00.txt"
            log.write_text(f"[Video Playback] Attempting to resolve URL 'https://youtu.be/{VID}'\n", encoding="utf-8")
            w = youtube.VrcLogWatcher(t)
            self.assertEqual(w.poll(), [])                                   # 起動前の行は読まない
            with open(log, "a", encoding="utf-8") as f:
                f.write("2026.12.15 10:00:01 Log - [Video Playback] Attempting to resolve URL 'https://youtu.be/bbbbbbbbbbb'\n")
                f.write("[Video Playback] Attempting to resolve URL 'https://manifest.googlevideo.com/x'\n")
                f.write("[Video Playback] Attempting to resolve URL 'https://youtu.be/ccccccccccc'")   # 書きかけ
            self.assertEqual(w.poll(), ["https://www.youtube.com/watch?v=bbbbbbbbbbb"])
            with open(log, "a", encoding="utf-8") as f:
                f.write("\n")
            self.assertEqual(w.poll(), ["https://www.youtube.com/watch?v=ccccccccccc"])

    def test_vrc_log_watcher_without_vrchat(self):
        self.assertEqual(youtube.VrcLogWatcher(Path(tempfile.gettempdir()) / "no-such-vrchat-dir").poll(), [])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "youtube"
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, url, force, allow720):
        self.calls.append((url, force, allow720))
        now = time.time()
        exp = int(now) + 6 * 3600
        return _direct(exp), _summary(exp, now)

    def test_resolve_then_cache_and_history(self):
        svc = youtube.Service(self.data, runner=self.runner)
        ok, _ = svc.submit(f"https://youtu.be/{VID}")
        self.assertTrue(ok)
        snap = _wait_idle(svc)
        self.assertEqual(snap["error"], "")
        self.assertTrue(snap["result"]["url"].startswith("https://manifest.googlevideo.com/"))
        self.assertEqual((snap["result"]["video_id"], snap["result"]["height"]), (VID, 1080))
        self.assertGreater(snap["result"]["expires_unix"], time.time())
        self.assertEqual(self.calls, [(f"https://www.youtube.com/watch?v={VID}", False, False)])
        # 期限内なら、もう一度は取りに行かない(force なら取りに行く)
        svc.submit(f"https://www.youtube.com/watch?v={VID}")
        _wait_idle(svc)
        self.assertEqual(len(self.calls), 1)
        svc.submit(f"https://www.youtube.com/watch?v={VID}", force=True)
        _wait_idle(svc)
        self.assertEqual(len(self.calls), 2)
        # 履歴は残る。期限つきのリンクは書かない
        h = youtube.Service(self.data, runner=self.runner).snapshot()["history"]
        self.assertEqual(len(h), 1)
        self.assertEqual(h[0]["video_id"], VID)
        self.assertEqual(h[0]["title"], "テストの動画")
        raw = "".join(p.read_text(encoding="utf-8") for p in self.data.rglob("*hist*"))
        self.assertNotIn("googlevideo", raw)

    def test_bad_url_and_failure(self):
        svc = youtube.Service(self.data, runner=lambda *a: (_ for _ in ()).throw(RuntimeError("だめ https://secret.example/x")))
        self.assertFalse(svc.submit("https://evil.com/")[0])
        self.assertTrue(svc.submit(f"https://youtu.be/{VID}")[0])
        snap = _wait_idle(svc)
        self.assertIsNone(snap["result"])
        self.assertTrue(snap["error"])
        self.assertNotIn("secret.example", snap["error"])                 # URL は伏せる

    def test_one_job_at_a_time(self):
        gate = threading.Event()

        def slow(url, force, allow720):
            gate.wait(5)
            return self.runner(url, force, allow720)
        svc = youtube.Service(self.data, runner=slow)
        self.assertTrue(svc.submit(f"https://youtu.be/{VID}")[0])
        self.assertTrue(svc.snapshot()["busy"])
        self.assertFalse(svc.submit("https://youtu.be/aaaaaaaaaaa")[0])
        gate.set()
        _wait_idle(svc)

    def test_history_is_capped(self):
        svc = youtube.Service(self.data, runner=self.runner)
        for i in range(25):
            vid = f"{i:011d}"

            def r(url, force, allow720, vid=vid):
                now = time.time()
                exp = int(now) + 6 * 3600
                return _direct(exp), dict(_summary(exp, now), id=vid)
            svc._runner = r
            svc.submit(f"https://youtu.be/{vid}")
            _wait_idle(svc)
        h = svc.snapshot()["history"]
        self.assertEqual(len(h), 20)
        self.assertEqual(h[0]["video_id"], f"{24:011d}")                     # 新しい順


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        s = engine.Settings()
        self.assertEqual((s.yt_clipboard, s.yt_vrclog, s.yt_auto_update, s.yt_allow720), (False, False, True, False))


class PrivacyTests(unittest.TestCase):
    def test_no_cookies_or_browser_sessions(self):
        text = (ROOT / "youtube.py").read_text(encoding="utf-8")
        for bad in ("cookiesfrombrowser", "cookiefile", "EdgeSession", "cookiejar", "dpapi"):
            self.assertNotIn(bad, text)

    def test_no_gpl_dependencies(self):
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8").lower()
        self.assertIn("yt-dlp==", lock.replace("yt_dlp==", "yt-dlp=="))
        for bad in ("mutagen", "pycryptodome"):
            self.assertNotIn(bad, lock)

    def test_node_is_bundled_and_pinned(self):
        self.assertTrue((ROOT / "bin" / "node.exe").is_file())
        self.assertIn("node.exe", (ROOT / "bin" / "SHA256.txt").read_text(encoding="utf-8"))


class ServerTests(unittest.TestCase):
    def setUp(self):
        from tests.test_server import ServerTestBase
        self.base = ServerTestBase()
        self.base.setUp()
        self.calls = []
        self.base.app.yt = youtube.Service(Path(self.base.tmp.name) / "youtube", runner=self._runner)

    def tearDown(self):
        self.base.tearDown()

    def _runner(self, url, force, allow720):
        self.calls.append(url)
        now = time.time()
        exp = int(now) + 6 * 3600
        return _direct(exp), _summary(exp, now)

    def test_resolve_and_copy(self):
        import server
        req = self.base.req
        self.assertEqual(req("POST", "/api/yt/copy", body={})[0], 404)
        self.assertEqual(req("POST", "/api/yt/resolve", body={"url": "https://evil.com/"})[0], 400)
        self.assertEqual(req("POST", "/api/yt/resolve", body={"url": f"https://youtu.be/{VID}"}, token=False)[0], 403)
        self.assertEqual(req("POST", "/api/yt/resolve", body={"url": f"https://youtu.be/{VID}"})[0], 200)
        _wait_idle(self.base.app.yt)
        st, d, _, _ = req("GET", "/api/yt")
        self.assertEqual(st, 200)
        self.assertEqual(d["result"]["video_id"], VID)
        self.assertEqual(req("POST", "/api/yt/copy", body={"text": "calc.exe"})[0], 200)
        self.assertEqual(len(self.base.copied), 1)
        self.assertTrue(self.base.copied[0].startswith("https://manifest.googlevideo.com/"))

    def test_settings_while_live(self):
        import server
        self.base.streamer.phase = "live"
        req = self.base.req
        self.assertEqual(req("POST", "/api/yt/settings", body={"yt_clipboard": True})[0], 200)
        self.assertTrue(server.load_settings().yt_clipboard)
        for bad in ({"yt_clipboard": "yes"}, {"source": "monitor"}, {}):
            self.assertEqual(req("POST", "/api/yt/settings", body=bad)[0], 400)


if __name__ == "__main__":
    unittest.main()
