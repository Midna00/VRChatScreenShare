"""スマホカメラ(QR コード接続)の単体・結合・実 ffmpeg・敵対的セキュリティテスト。"""
from __future__ import annotations

import http.client
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

import engine
import phonecam
import server

ROOT = Path(__file__).resolve().parent.parent


def _make_real_jpeg(ff: str, w: int, h: int, color: str = "0x3366cc") -> bytes:
    r = subprocess.run(
        [ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:d=0.1",
         "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        capture_output=True, timeout=10, creationflags=engine.CREATE_NO_WINDOW,
    )
    assert r.returncode == 0 and r.stdout.startswith(b"\xff\xd8\xff"), f"jpeg gen failed: {r.stderr}"
    return r.stdout


class PhoneCamTests(unittest.TestCase):
    def test_qr_encoder_versions_and_structure(self) -> None:
        # Version 1 (short), Version 5 (typical trycloudflare URL), Version 8 (long URL with version info bits)
        for txt, min_ver in (
            ("https://a.co", 1),
            ("https://alpha-bravo-charlie-delta.trycloudflare.com/AbCdEfGhIjKlMnOpQrStUv/phonecam", 5),
            ("https://example.trycloudflare.com/" + ("x" * 105) + "/phonecam", 8),
        ):
            m = phonecam.qr_matrix(txt)
            n = len(m)
            self.assertEqual((n - 17) % 4, 0)
            ver = (n - 17) // 4
            self.assertGreaterEqual(ver, min_ver)
            for row in m:
                self.assertEqual(len(row), n)
                self.assertTrue(all(v in (0, 1) for v in row))
            # 左上ファインダパターンの 7x7 外枠と 3x3 中心を検証
            self.assertEqual(m[0][:7], [1, 1, 1, 1, 1, 1, 1])
            self.assertEqual(m[1][:7], [1, 0, 0, 0, 0, 0, 1])
            self.assertEqual(m[3][:7], [1, 0, 1, 1, 1, 0, 1])
            # ダークモジュール (4*ver+9, 8) は必ず 1
            self.assertEqual(m[4 * ver + 9][8], 1)

        with self.assertRaises(ValueError):
            phonecam.qr_matrix("a" * 300)

    def test_hls_proxy_phonecam_routes_isolation_and_adversarial_guards(self) -> None:
        port = engine._free_port()
        proxy = engine.HlsProxy("127.0.0.1", port, upstream_port=engine._free_port(), token="viewer_secret_tok")
        received: list[bytes] = []
        stopped: list[bool] = []
        proxy.phone_token = "phone_secret_tok"
        proxy.on_phone_frame = lambda b: (received.append(b), True)[1]
        proxy.on_phone_stop = lambda: stopped.append(True)
        try:
            def req(method: str, path: str, body: bytes = b""):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    hdrs = {"Content-Length": str(len(body))} if body else {}
                    c.request(method, path, body=body, headers=hdrs)
                    r = c.getresponse()
                    data = r.read()
                    return r.status, data, dict(r.getheaders())
                finally:
                    c.close()

            # 1) 視聴者トークンではスマホカメラページにアクセスできないこと(権限分離)
            st, _, _ = req("GET", "/viewer_secret_tok/phonecam")
            self.assertEqual(st, 404)
            st, _, _ = req("POST", "/viewer_secret_tok/frame", b"\xff\xd8\xff\xe0test")
            self.assertEqual(st, 404)

            # 2) 正規スマホトークンで HTML ページが返ること(既定外カメラ + 内カメラ切替確認あり)
            st, body, hdrs = req("GET", "/phone_secret_tok/phonecam")
            self.assertEqual(st, 200)
            self.assertIn(b"getUserMedia", body)
            self.assertIn(b"phone_secret_tok", body)
            self.assertIn(b"let facing = 'environment';", body)
            self.assertIn(b"let mirror = false;", body)
            self.assertIn(b"window.confirm(", body)
            self.assertIn("Content-Security-Policy", hdrs)

            # 3) A4: 固定前でも cid なし・短すぎる cid の送信/停止は 400 + Connection: close で拒否
            fake_jpg = b"\xff\xd8\xff\xe0" + (b"\x00" * 64)
            st, _, h400_nocid = req("POST", "/phone_secret_tok/frame?seq=1", fake_jpg)
            self.assertEqual(st, 400)
            self.assertEqual(h400_nocid.get("Connection"), "close")
            st, _, h400_short = req("POST", "/phone_secret_tok/frame?seq=1&cid=abc", fake_jpg)
            self.assertEqual(st, 400)
            self.assertEqual(h400_short.get("Connection"), "close")
            st, _, _ = req("POST", "/phone_secret_tok/stop", b"")
            self.assertEqual(st, 400)
            self.assertEqual(received, [])
            self.assertEqual(stopped, [])

            # 3a) 正規端末の初回 JPEG フレーム送信 → 204 & コールバック受信 & cid 固定
            st, _, _ = req("POST", "/phone_secret_tok/frame?seq=1&cid=device_alpha_01", fake_jpg)
            self.assertEqual(st, 204)
            self.assertEqual(received, [fake_jpg])

            # 3b) H2 + A1: 別端末(別 cid)および cid なしの /frame・/stop はすべて拒否
            st, _, h403 = req("POST", "/phone_secret_tok/frame?seq=2&cid=device_bravo_02", fake_jpg)
            self.assertEqual(st, 403)
            self.assertEqual(h403.get("Connection"), "close")
            st_nocid, _, h400_nocid2 = req("POST", "/phone_secret_tok/frame?seq=2", fake_jpg)
            self.assertEqual(st_nocid, 400)
            self.assertEqual(h400_nocid2.get("Connection"), "close")
            st_stop_nocid, _, _ = req("POST", "/phone_secret_tok/stop", b"")
            self.assertEqual(st_stop_nocid, 400)
            st_stop_other, _, _ = req("POST", "/phone_secret_tok/stop?cid=device_bravo_02", b"")
            self.assertEqual(st_stop_other, 403)
            self.assertEqual(stopped, [])
            self.assertEqual(len(received), 1)

            # 3c) A2: 攻撃者が別 cid で 60 回連打しても正規端末のレート枠を消費しないこと
            for i in range(60):
                st_flood, _, _ = req("POST", f"/phone_secret_tok/frame?seq={10 + i}&cid=device_bravo_02", fake_jpg)
                self.assertEqual(st_flood, 403)
            st_owner_ok, _, _ = req("POST", "/phone_secret_tok/frame?seq=2&cid=device_alpha_01", fake_jpg)
            self.assertEqual(st_owner_ok, 204)
            self.assertEqual(len(received), 2)

            # 3d) A3: 隠す/ブラックアウト相当(phone_paused=True)でも固定 cid は外れず、別端末は 403・正規端末のフレームは一時停止
            proxy.phone_paused = True
            st_paused_atk, _, _ = req("POST", "/phone_secret_tok/frame?seq=99&cid=device_bravo_02", fake_jpg)
            self.assertEqual(st_paused_atk, 403)
            st_paused_own, _, _ = req("POST", "/phone_secret_tok/frame?seq=3&cid=device_alpha_01", fake_jpg)
            self.assertEqual(st_paused_own, 204)
            self.assertEqual(len(received), 2)  # 一時停止中はフレームを流さない
            proxy.phone_paused = False
            st_resumed_atk, _, _ = req("POST", "/phone_secret_tok/frame?seq=100&cid=device_bravo_02", fake_jpg)
            self.assertEqual(st_resumed_atk, 403)
            st_resumed_own, _, _ = req("POST", "/phone_secret_tok/frame?seq=4&cid=device_alpha_01", fake_jpg)
            self.assertEqual(st_resumed_own, 204)
            self.assertEqual(len(received), 3)

            # 3e) トークン更新相当(reset_phone_client)後は新 cid を受理
            proxy.reset_phone_client()
            st, _, _ = req("POST", "/phone_secret_tok/frame?seq=3&cid=device_bravo_02", fake_jpg)
            self.assertEqual(st, 204)
            self.assertEqual(len(received), 4)

            # 4) 敵対的ケース: JPEG でないデータ → 400 + Connection: close
            st, _, h400 = req("POST", "/phone_secret_tok/frame?seq=4&cid=device_bravo_02", b"<html>evil</html>")
            self.assertEqual(st, 400)
            self.assertEqual(h400.get("Connection"), "close")

            # 5) 敵対的ケース: 上限超え(300KB 超)フレーム → 413 + Connection: close
            # 本文は送らず、ヘッダーで大きさだけを伝える(本文を送り切ると、サーバーが読まずに閉じたとき
            # Windows では RST になり、413 の返事より先に接続エラーになって、テストが断続的に落ちる)
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                c.putrequest("POST", "/phone_secret_tok/frame?seq=5&cid=device_bravo_02")
                c.putheader("Content-Length", str(phonecam.MAX_FRAME_BYTES + 4))
                c.endheaders()
                r413 = c.getresponse()
                st, h413 = r413.status, dict(r413.getheaders())
                r413.read()
            finally:
                c.close()
            self.assertEqual(st, 413)
            self.assertEqual(h413.get("Connection"), "close")

            # 6) 停止通知 → 204 & コールバック発火
            st, _, _ = req("POST", "/phone_secret_tok/stop?cid=device_bravo_02", b"")
            self.assertEqual(st, 204)
            self.assertEqual(stopped, [True])

            # 7) トークン無効化(PiP 解除 / 映像隠し後) → 410 Gone + Connection: close
            proxy.phone_token = ""
            st, _, h410 = req("POST", "/phone_secret_tok/frame?seq=6&cid=device_bravo_02", fake_jpg)
            self.assertEqual(st, 410)
            self.assertEqual(h410.get("Connection"), "close")

            # 8) A3: Streamer._sync_proxy_phone は phone_main 隠す/戻すで固定 cid を外さないこと
            st_obj = engine.Streamer()
            st_obj.phase = "live"
            st_obj._proxy = proxy
            st_obj._phone_token = "tok_keep_lock_01"
            fake_wc = mock.MagicMock()
            fake_wc.phone_main = True
            fake_wc.pip_camera = ""
            st_obj._wincap = fake_wc
            st_obj._hidden = False
            st_obj._sync_proxy_phone()
            proxy._phone_cid = "OWNERcid01"
            st_obj._hidden = True
            st_obj._sync_proxy_phone()
            self.assertEqual(proxy._phone_cid, "OWNERcid01")
            self.assertTrue(proxy.phone_paused)
            st_obj._hidden = False
            st_obj._sync_proxy_phone()
            self.assertEqual(proxy._phone_cid, "OWNERcid01")
            self.assertFalse(proxy.phone_paused)
        finally:
            proxy.close()

    def test_real_ffmpeg_phonecam_mjpeg_pip_landscape_and_portrait(self) -> None:
        """実 ffmpeg でスマホカメラ MJPEG パイプに横向き・縦向き JPEG を流し、PiP の YUV420p フレームが生成されること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg not found")

        jpg_land = _make_real_jpeg(ff, 1280, 720, "0x22aa55")
        jpg_port = _make_real_jpeg(ff, 540, 960, "0xcc4488")

        wc = engine.WindowCapture(ff, 0, 30, 720, canvas=(1280, 720), monitor=0, monitor_dim=(1920, 1080))
        wc.pip_camera = phonecam.PHONE_CAMERA_ID
        wc.pip_dim = (16, 9)
        wc.pip_corner = "br"
        wc.pip_scale = 0.25
        wc._launch_pip()
        try:
            for i in range(1, 4):
                self.assertTrue(wc.push_phone_frame(jpg_land, seq=i))
                time.sleep(0.06)
            # 逆順フレーム(seq=2)はエラーにせず破棄し、最新 seq=3 を維持すること
            self.assertTrue(wc.push_phone_frame(jpg_land, seq=2))
            self.assertEqual(wc._phone_last_seq, 3)
            for i in range(4, 7):
                self.assertTrue(wc.push_phone_frame(jpg_port, seq=i))
                time.sleep(0.06)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and wc._pip_frames < 2:
                time.sleep(0.05)
            self.assertGreaterEqual(wc._pip_frames, 2)
            self.assertIsNotNone(wc._pip_state)
            buf, pw, ph, _x, _y = wc._pip_state
            self.assertEqual(len(buf), pw * ph * 3 // 2)
            # 停止クリアで静止画が残らないこと
            wc.clear_phone_frame()
            self.assertIsNone(wc._pip_state)
        finally:
            wc._kill_pip_proc()

    def test_real_ffmpeg_phonecam_standalone_main_source(self) -> None:
        """source='phone' の単体フル画面スマホカメラモードで、実 ffmpeg が横向き/縦向き JPEG を全画面 YUV420p に変換できること。"""
        ff = str(ROOT / "bin" / "ffmpeg.exe")
        if not Path(ff).is_file():
            self.skipTest("bundled ffmpeg not found")

        s = engine.Settings.from_dict({"source": "phone"})
        self.assertEqual(s.source, "phone")
        ports = engine.Ports(rtsp=8554, hls=8888, internal=8889, rtmp=1935)
        ff_args = engine.build_ffmpeg_args(ff, s.effective(), "h264_nvenc", ports, capture={"port": 55555, "w": 1280, "h": 720})
        self.assertIn("tcp://127.0.0.1:55555", ff_args)

        jpg_land = _make_real_jpeg(ff, 1280, 720, "0x3377ee")
        jpg_port = _make_real_jpeg(ff, 540, 960, "0xee7733")
        wc = engine.WindowCapture(ff, 0, 30, 720, canvas=(1280, 720), phone_main=True)
        wc.start()
        try:
            for i in range(1, 4):
                self.assertTrue(wc.push_phone_frame(jpg_land, seq=i))
                time.sleep(0.06)
            for i in range(4, 7):
                self.assertTrue(wc.push_phone_frame(jpg_port, seq=i))
                time.sleep(0.06)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and wc.frames < 2:
                time.sleep(0.05)
            self.assertGreaterEqual(wc.frames, 2)
            self.assertEqual(len(wc._latest), 1280 * 720 * 3 // 2)
            wc.clear_phone_frame()
            self.assertEqual(wc._latest, wc._idle)
        finally:
            wc.stop()

    def test_server_phonecam_qr_and_rotate_endpoints(self) -> None:
        streamer = mock.MagicMock(spec=engine.Streamer)
        streamer.phase = "live"
        streamer.urls = {}
        streamer._phonecam_view.return_value = {
            "active": True,
            "url": "https://test-host.trycloudflare.com/tok1234567890/phonecam",
            "tunnel_on": True,
            "tunnel_ok": True,
            "connected": False,
            "fps": 0,
        }
        streamer.rotate_phone_token.return_value = (True, "スマホカメラの QR コードを作り直しました")
        app = server.AppServer(streamer, ROOT / "ui", server.LogBuffer())
        app.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=5)
            hdrs = {
                "Host": f"127.0.0.1:{app.port}",
                "X-Token": app.token,
                "Origin": f"http://127.0.0.1:{app.port}",
                "Content-Type": "application/json",
            }
            conn.request("GET", "/api/phonecam/qr", headers=hdrs)
            r = conn.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertTrue(data["ok"])
            self.assertGreaterEqual(len(data["matrix"]), 21)

            conn.request("POST", "/api/phonecam/rotate", body="{}", headers=hdrs)
            r2 = conn.getresponse()
            data2 = json.loads(r2.read().decode("utf-8"))
            conn.close()
            self.assertEqual(r2.status, 200)
            self.assertTrue(data2["ok"])
            streamer.rotate_phone_token.assert_called_once()
        finally:
            app.stop()


if __name__ == "__main__":
    unittest.main()
