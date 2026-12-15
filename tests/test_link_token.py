"""視聴リンクの合言葉(HlsProxy の token / Streamer.rotate_link / POST /api/rotate-link)の、単体テスト + 敵対的テスト。
本物の確認(配信サーバー・外部公開を通した確認)は、tests/link_real.py。"""
import http.client
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

PLAYLIST = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmain_stream.m3u8\n"


class Upstream(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Upstream.seen.append(self.path)
        if self.path.startswith("/live/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(PLAYLIST)))
            self.end_headers()
            self.wfile.write(PLAYLIST)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ProxyTokenTests(unittest.TestCase):
    def setUp(self):
        Upstream.seen = []
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.port = free_port()
        self.proxy = engine.HlsProxy("127.0.0.1", self.port, self.up.server_address[1], token="tok-ABC_123")
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.up.server_close)
        self.addCleanup(self.up.shutdown)

    def get(self, path, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path)
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    def test_only_the_token_path_is_served(self):
        self.assertEqual(self.get("/tok-ABC_123/live/index.m3u8"), 200)
        self.assertEqual(self.get("/tok-ABC_123/live/main_stream.m3u8?x=1"), 200)
        self.assertEqual(self.get("/tok-ABC_123/live/index.m3u8", "HEAD"), 200)
        self.assertEqual(self.get("/live/index.m3u8"), 404)                       # 合言葉なし
        self.assertEqual(self.get("/live/index.m3u8", "HEAD"), 404)
        self.assertEqual(self.get("/wrong/live/index.m3u8"), 404)
        self.assertEqual(self.get("/"), 404)
        self.assertEqual(self.get("//live/index.m3u8"), 404)

    def test_near_misses_are_rejected(self):
        for p in ("/tok-ABC_12/live/index.m3u8", "/tok-ABC_1234/live/index.m3u8", "/TOK-ABC_123/live/index.m3u8",
                  "/tok-ABC_123live/index.m3u8", "/tok-ABC_123", "/tok-ABC_123/", "/tok-ABC_123/other/index.m3u8",
                  "/tok-ABC_123/../live/index.m3u8", "/%74ok-ABC_123/live/index.m3u8", "/tok-ABC_123%2Flive/index.m3u8",
                  "/live/tok-ABC_123/index.m3u8"):
            self.assertEqual(self.get(p), 404, p)

    def test_the_token_is_not_forwarded_upstream(self):
        self.get("/tok-ABC_123/live/index.m3u8")
        self.assertTrue(Upstream.seen)
        self.assertTrue(all(p.startswith("/live/") for p in Upstream.seen), Upstream.seen)
        self.assertFalse(any("tok-ABC" in p for p in Upstream.seen))

    def test_rejected_requests_never_reach_upstream(self):
        Upstream.seen.clear()
        self.get("/live/index.m3u8")
        self.get("/wrong/live/index.m3u8")
        self.assertEqual(Upstream.seen, [])

    def test_changing_the_token_takes_effect_at_once(self):
        self.assertEqual(self.get("/tok-ABC_123/live/index.m3u8"), 200)
        self.proxy.token = "new-token"
        self.assertEqual(self.get("/tok-ABC_123/live/index.m3u8"), 404)
        self.assertEqual(self.get("/new-token/live/index.m3u8"), 200)

    def test_empty_token_keeps_the_old_paths(self):
        self.proxy.token = ""
        self.assertEqual(self.get("/live/index.m3u8"), 200)
        self.assertEqual(self.get("/anything/live/index.m3u8"), 404)

    def test_rejected_log_lines_do_not_contain_the_token(self):
        with mock.patch.object(engine.log, "warning") as w:
            self.get("/tok-ABC_123/live/index.m3u8")
        for call in w.call_args_list:
            self.assertNotIn("tok-ABC_123", " ".join(str(a) for a in call.args))


class RotateTests(unittest.TestCase):
    def live(self, token="oldtoken", lan=True, tunnel=True):
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings()
        s._link_token = token
        s._proxy = mock.Mock()
        s._proxy.token = token
        rel = s._hls_rel()
        s.urls = {"local_hls": f"http://127.0.0.1:8888/{rel}", "local_rtsp": "rtspt://127.0.0.1:8554/live"}
        if lan:
            s.urls["lan_hls"] = f"http://192.168.0.5:8888/{rel}"
        if tunnel:
            s._tunnel_base = "https://abc-def.trycloudflare.com"
            s.urls["public_hls"] = f"{s._tunnel_base}/{rel}"
        return s

    def test_rotate_changes_every_link_and_the_proxy(self):
        s = self.live()
        old = dict(s.urls)
        ok, msg = s.rotate_link()
        self.assertTrue(ok, msg)
        tok = s._link_token
        self.assertNotEqual(tok, "oldtoken")
        self.assertEqual(s._proxy.token, tok)
        for k in ("local_hls", "lan_hls", "public_hls"):
            self.assertNotEqual(s.urls[k], old[k])
            self.assertIn(f"/{tok}/live/index.m3u8", s.urls[k])
        self.assertTrue(s.urls["public_hls"].startswith("https://abc-def.trycloudflare.com/"))      # 外部公開の名前は、そのまま
        self.assertTrue(s.urls["lan_hls"].startswith("http://192.168.0.5:8888/"))
        self.assertEqual(s.urls["local_rtsp"], old["local_rtsp"])
        self.assertIn("url_changed", s.warnings)

    def test_each_rotation_is_new_and_long_enough(self):
        s = self.live()
        seen = set()
        for _ in range(20):
            s.rotate_link()
            seen.add(s._link_token)
        self.assertEqual(len(seen), 20)
        self.assertTrue(all(len(t) >= 16 for t in seen))

    def test_rotate_adds_a_token_to_a_stream_started_without_one(self):
        s = self.live(token="")
        self.assertTrue(s.urls["local_hls"].endswith("/live/index.m3u8"))
        self.assertTrue(s.rotate_link()[0])
        self.assertIn(f"/{s._link_token}/live/", s.urls["local_hls"])
        self.assertTrue(s.snapshot()["link_protected"])

    def test_rotate_does_not_invent_a_public_link_before_it_is_published(self):
        s = self.live()
        del s.urls["public_hls"]                                       # まだ、確認中
        s.rotate_link()
        self.assertNotIn("public_hls", s.urls)
        self.assertIn(s._link_token, s._tunnel_candidate)             # 確認が終わったら、新しい方を公開する

    def test_not_live_is_refused(self):
        s = self.live()
        s.phase = "idle"
        old = s._link_token
        self.assertFalse(s.rotate_link()[0])
        self.assertEqual(s._link_token, old)
        s.phase = "live"
        s._proxy = None
        self.assertFalse(s.rotate_link()[0])

    def test_publish_uses_the_current_link(self):
        s = self.live()
        del s.urls["public_hls"]
        s._gen = 1
        old_url = f"{s._tunnel_base}/{s._hls_rel()}"
        s.rotate_link()
        probed = []
        with mock.patch.object(s, "_probe_public", side_effect=lambda u: probed.append(u) or True), mock.patch.object(engine.time, "sleep"):
            s._publish_tunnel(old_url, 1)
        self.assertEqual(probed, [f"{s._tunnel_base}/{s._hls_rel()}"])
        self.assertEqual(s.urls["public_hls"], probed[0])
        self.assertNotIn("oldtoken", s.urls["public_hls"])

    def test_default_setting_is_protected_and_a_token_is_not_logged(self):
        self.assertTrue(engine.Settings().link_token)
        s = self.live()
        with mock.patch.object(engine.log, "info") as info:
            s.rotate_link()
        for call in info.call_args_list:
            self.assertNotIn(s._link_token, " ".join(str(a) for a in call.args))

    def test_teardown_forgets_the_token(self):
        s = self.live()
        s._teardown()
        self.assertEqual((s._link_token, s._tunnel_base), ("", ""))
        self.assertEqual(s.urls, {})


class TunnelReviewTests(unittest.TestCase):
    def test_an_old_publish_check_does_nothing_after_the_tunnel_was_remade(self):
        s = engine.Streamer()
        s.phase, s.settings, s._gen = "live", engine.Settings(), 1
        s._link_token = "tok"
        s._tunnel_seq = 2                                              # 作り直されて、番号が進んだ
        probed = []
        with mock.patch.object(s, "_probe_public", side_effect=lambda u: probed.append(u) or True), mock.patch.object(engine.time, "sleep"):
            s._publish_tunnel("https://old.trycloudflare.com/tok/live/index.m3u8", 1, seq=1)
        self.assertEqual(probed, [])
        self.assertNotIn("public_hls", s.urls)
        self.assertNotEqual(s.tunnel_state, "failed")

    def test_an_old_publish_check_does_not_mark_the_new_tunnel_failed(self):
        s = engine.Streamer()
        s.phase, s.settings, s._gen = "live", engine.Settings(), 1
        s.tunnel_state = "ok"
        s._tunnel_seq = 1
        with mock.patch.object(s, "_probe_public", side_effect=lambda u: (setattr(s, "_tunnel_seq", 2), False)[1]), mock.patch.object(engine.time, "sleep"):
            s._publish_tunnel("https://old.trycloudflare.com/tok/live/index.m3u8", 1, interval=0, timeout=0.2, seq=1)
        self.assertEqual(s.tunnel_state, "ok")
        self.assertNotIn("tunnel", s.warnings)

    def test_restart_drops_the_public_link(self):
        s = engine.Streamer()
        s.phase, s.settings = "live", engine.Settings()
        s.urls = {"public_hls": "https://a.trycloudflare.com/t/live/index.m3u8", "local_hls": "http://127.0.0.1:1/t/live/index.m3u8"}
        s._tunnel_base = "https://a.trycloudflare.com"
        s._tunnel_restarts = engine.MAX_TUNNEL_RESTARTS                  # 再接続は、せずに、外すところまで
        s._restart_tunnel()
        self.assertNotIn("public_hls", s.urls)
        self.assertIn("local_hls", s.urls)
        self.assertEqual(s._tunnel_base, "")


class RouteTests(ServerTestBase):
    def test_route_forwards_and_reports(self):
        self.streamer.rotate_link = lambda: (True, "作り直しました")
        st, obj, _r, _h = self.req("POST", "/api/rotate-link", {})
        self.assertEqual((st, obj["ok"], obj["msg"]), (200, True, "作り直しました"))
        self.streamer.rotate_link = lambda: (False, "配信中だけ、使えます")
        st, obj, _r, _h = self.req("POST", "/api/rotate-link", {})
        self.assertEqual((st, obj["ok"], obj["error"]), (409, False, "配信中だけ、使えます"))

    def test_requires_the_token(self):
        st, _o, _r, _h = self.req("POST", "/api/rotate-link", {}, token=False)
        self.assertIn(st, (401, 403))


if __name__ == "__main__":
    unittest.main()
