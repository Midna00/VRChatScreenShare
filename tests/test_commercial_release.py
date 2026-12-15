"""商用レビュー(段階2: 更新とリリース工程)の修正を確かめるテスト。"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import app_updater

ROOT = Path(__file__).resolve().parent.parent


class ReleaseScriptTests(unittest.TestCase):
    def setUp(self):
        self.ps1 = (ROOT / "release.ps1").read_bytes()

    def test_release_script_stays_ascii_without_bom(self):
        self.assertFalse(self.ps1.startswith(b"\xef\xbb\xbf"))
        self.ps1.decode("ascii")

    def test_release_runs_every_test_module(self):
        txt = self.ps1.decode("ascii")
        self.assertIn("unittest discover -s tests -t .", txt)
        self.assertNotIn("tests.test_app_updater tests.test_v11_features", txt)        # 決め打ちの一覧に戻さない

    def test_release_guards(self):
        txt = self.ps1.decode("ascii")
        for needle in ("release_checks.py lock", "release_checks.py bin", "release_checks.py smoke",
                       "-UNSIGNED", "-UNTESTED", "_new$", "-CertThumbprint", "TimeStamperCertificate"):
            self.assertIn(needle, txt)
        self.assertNotIn("signing without RFC3161 timestamp", txt)                     # タイムスタンプなしの署名に逃げない

    def test_unofficial_zip_names_are_never_picked_by_the_updater(self):
        self.assertTrue(app_updater.ASSET_RE.match("VRChatScreenShare-1.2.3-win64.zip"))
        for name in ("VRChatScreenShare-1.2.3-win64-UNSIGNED.zip", "VRChatScreenShare-1.2.3-win64-UNTESTED.zip",
                     "VRChatScreenShare-1.2.3-win64-UNSIGNED-UNTESTED.zip"):
            self.assertIsNone(app_updater.ASSET_RE.match(name), name)

    def test_thumbprints_come_from_app_updater(self):
        out = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "tools" / "release_checks.py"), "thumbprints"],
                             capture_output=True, text=True, timeout=60, cwd=str(ROOT))
        self.assertEqual(out.returncode, 0)
        self.assertEqual(out.stdout.split(), [t.upper() for t in app_updater.ALLOWED_SIGNER_THUMBPRINTS])

    def test_lock_lists_the_build_tools(self):
        names = {line.split("==")[0].strip().lower() for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
                 if "==" in line and not line.startswith("#")}
        self.assertIn("pyinstaller", names)
        self.assertIn("pyaudiowpatch", names)


class TagValidationTests(unittest.TestCase):
    def test_tag_with_a_path_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / "install"
            install.mkdir()
            (install / app_updater.APP_EXE).write_bytes(b"x")
            u = app_updater.AppUpdater("1.0.0", install_dir=install, frozen=True, temp_root=Path(td) / "t",
                                       state_dir=Path(td) / "s")
            u.fetch_json = lambda _url: {"tag_name": "v1.9.9/../../X", "assets": [
                {"name": "VRChatScreenShare-1.9.9-win64.zip", "browser_download_url": "https://github.com/x", "digest": "sha256:" + "0" * 64}]}
            snap = u.check(manual=True)
            self.assertFalse(snap["available"])
            self.assertIn("タグ名", snap["error"])


class SystemPathTests(unittest.TestCase):
    def test_helpers_use_system32(self):
        for name in ("cmd.exe", "taskkill.exe"):
            p = Path(app_updater._system_exe(name))
            self.assertTrue(p.is_absolute())
            self.assertEqual(p.parent.name.lower(), "system32")

    def test_clipboard_uses_full_path(self):
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn('subprocess.run(["clip"]', src)
        self.assertIn('"clip.exe"', src)


class HlsProxyCacheAndLimitTests(unittest.TestCase):
    """S8: 同じ区間は配信サーバーから 1 回だけ取る。LAN の 1 台からの大量接続は切る。"""

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import engine
        self.engine = engine
        self.hits = {"seg": 0}
        hits = self.hits

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/live/seg1.ts"):
                    hits["seg"] += 1
                    body, ctype = b"\x47" * 188, "video/mp2t"
                elif self.path.startswith("/live/index.m3u8"):
                    body, ctype = b"#EXTM3U\n", "application/vnd.apple.mpegurl"
                else:
                    body, ctype = b"no", "text/plain"
                self.send_response(200 if body != b"no" else 404)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.up = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.up.daemon_threads = True
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.port = engine._free_port()
        self.proxy = engine.HlsProxy("127.0.0.1", self.port, self.up.server_address[1])

    def tearDown(self):
        self.proxy.close()
        self.up.shutdown()
        self.up.server_close()

    def _get(self, path):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_segment_is_fetched_once_for_many_viewers(self):
        for _ in range(5):
            st, body = self._get("/live/seg1.ts")
            self.assertEqual(st, 200)
            self.assertEqual(body, b"\x47" * 188)
        self.assertEqual(self.hits["seg"], 1)

    def test_cache_expires(self):
        self._get("/live/seg1.ts")
        with self.proxy._cache_lock:
            for k, v in list(self.proxy._cache.items()):
                self.proxy._cache[k] = (0.0,) + v[1:]
        self._get("/live/seg1.ts")
        self.assertEqual(self.hits["seg"], 2)

    def test_remote_connection_limit(self):
        srv = self.proxy.httpd
        taken = [srv._conn_take("192.168.1.50") for _ in range(srv.max_per_remote + 5)]
        self.assertEqual(sum(taken), srv.max_per_remote)
        self.assertTrue(srv._conn_take("127.0.0.1"), "トンネル(127.0.0.1)の視聴者は、1 台あたりの上限にかけない")
        srv._conn_give("127.0.0.1")
        for _ in range(srv.max_per_remote):
            srv._conn_give("192.168.1.50")
        self.assertEqual(srv._conn_total, 0)
        self.assertEqual(srv._conn_by_ip, {})

    def test_non_ascii_path_does_not_log_a_traceback(self):
        import socket
        with self.assertNoLogs("vrcshare.engine", level="ERROR"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sk:
                sk.sendall("GET /live/\u3042.ts HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode("utf-8"))
                data = b""
                while True:
                    chunk = sk.recv(4096)
                    if not chunk:
                        break
                    data += chunk
        self.assertTrue(data.startswith(b"HTTP/1."), data[:40])
        self.assertIn(int(data.split()[1]), (404, 502))


class CoverHardeningTests(unittest.TestCase):
    def test_playlist_disguised_as_a_cover_is_refused(self):
        import engine
        with tempfile.TemporaryDirectory() as td:
            evil = Path(td) / "cover_new.png"
            evil.write_text("#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/x.png\n", encoding="ascii")
            self.assertFalse(engine.normalize_cover(evil, Path(td) / "o.png", engine.find_ffmpeg() or "ffmpeg"))
            self.assertFalse((Path(td) / "o.png").exists())

    def test_admin_uses_bundled_parts_only(self):
        import engine
        from unittest import mock
        with mock.patch.object(engine, "running_as_admin", return_value=True):
            self.assertEqual(engine.component_exe("ffmpeg"), engine.BIN / "ffmpeg.exe")


if __name__ == "__main__":
    unittest.main()
