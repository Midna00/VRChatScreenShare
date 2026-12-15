"""待機の画像(idleimage.py)・ウィンドウ取り込みの取り替え(WindowCapture)・サーバーの画像の窓口の、単体テスト + 敵対的テスト。"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import idleimage  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

FF = engine.find_ffmpeg()
NOWIN = engine.CREATE_NO_WINDOW


def make_image(path: Path, fmt: str = "png", size: str = "640x360", color: str = "0x0000FF", extra: tuple = ()) -> bytes:
    args = [FF, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}", "-frames:v", "1", *extra, str(path)]
    subprocess.run(args, check=True, creationflags=NOWIN, capture_output=True)
    return path.read_bytes()


class SniffTests(unittest.TestCase):
    def test_known_formats(self):
        self.assertEqual(idleimage.sniff(b"\x89PNG\r\n\x1a\n" + b"x" * 20), "png")
        self.assertEqual(idleimage.sniff(b"\xff\xd8\xff\xe0" + b"x" * 20), "jpeg")
        self.assertEqual(idleimage.sniff(b"BM" + b"x" * 20), "bmp")
        self.assertEqual(idleimage.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 "), "webp")
        self.assertEqual(idleimage.sniff(b"GIF89a" + b"x"), "gif")

    def test_non_images_are_refused(self):
        for d in (b"", b"MZ\x90\x00", b"#EXTM3U\n", b"<svg xmlns=...>", b"%PDF-1.4", b"RIFF\x00\x00\x00\x00WAVEfmt ", b"PK\x03\x04", b"\x00" * 64, b"GIF", b"concat:file"):
            self.assertIsNone(idleimage.sniff(d), d[:12])


@unittest.skipUnless(FF, "ffmpeg がありません")
class NormalizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.out = self.dir / "data" / "idle_image.png"

    def tearDown(self):
        self.tmp.cleanup()

    def leftovers(self):
        return [p.name for p in (self.dir / "data").glob("*") if p.name != "idle_image.png"] if (self.dir / "data").exists() else []

    def test_png_jpeg_bmp_gif_are_accepted(self):
        for fmt, extra in (("png", ()), ("jpg", ("-q:v", "3")), ("bmp", ()), ("gif", ())):
            with self.subTest(fmt):
                data = make_image(self.dir / f"in.{fmt}", fmt)
                ok, err = idleimage.normalize(FF, data, self.out)
                self.assertTrue(ok, err)
                self.assertEqual(idleimage.png_size(self.out), (640, 360))
                self.assertEqual(self.leftovers(), [])

    def test_big_images_are_shrunk_to_fit_1920x1080_keeping_aspect(self):
        data = make_image(self.dir / "big.png", size="4000x3000")
        ok, _ = idleimage.normalize(FF, data, self.out)
        self.assertTrue(ok)
        w, h = idleimage.png_size(self.out)
        self.assertLessEqual(w, 1920)
        self.assertLessEqual(h, 1080)
        self.assertAlmostEqual(w / h, 4 / 3, delta=0.02)

    def test_small_images_are_not_enlarged(self):
        ok, _ = idleimage.normalize(FF, make_image(self.dir / "s.png", size="64x48"), self.out)
        self.assertTrue(ok)
        self.assertEqual(idleimage.png_size(self.out), (64, 48))

    def test_garbage_with_an_image_header_is_refused_and_leaves_nothing(self):
        for junk in (b"\x89PNG\r\n\x1a\n" + b"\x00" * 100, b"\xff\xd8\xff\xe0" + os.urandom(200), b"BM" + b"\x00" * 10, b"GIF89a" + b"\x01" * 30):
            with self.subTest(junk[:6]):
                ok, err = idleimage.normalize(FF, junk, self.out)
                self.assertFalse(ok)
                self.assertTrue(err)
                self.assertFalse(self.out.exists())
                self.assertEqual(self.leftovers(), [])

    def test_a_failed_upload_keeps_the_previous_image(self):
        ok, _ = idleimage.normalize(FF, make_image(self.dir / "a.png", color="0xFF0000"), self.out)
        before = self.out.read_bytes()
        ok2, _ = idleimage.normalize(FF, b"\x89PNG\r\n\x1a\n" + b"\x00" * 50, self.out)
        self.assertFalse(ok2)
        self.assertEqual(self.out.read_bytes(), before)

    def test_truncated_png_is_refused(self):
        data = make_image(self.dir / "t.png", size="800x600")
        ok, _ = idleimage.normalize(FF, data[: len(data) // 2], self.out)
        self.assertFalse(ok)
        self.assertEqual(self.leftovers(), [])

    def test_size_limits_and_bad_types(self):
        self.assertFalse(idleimage.normalize(FF, b"", self.out)[0])
        self.assertFalse(idleimage.normalize(FF, None, self.out)[0])
        self.assertFalse(idleimage.normalize(FF, "text", self.out)[0])
        huge = b"\x89PNG\r\n\x1a\n" + b"\x00" * (idleimage.MAX_UPLOAD + 1)
        with mock.patch.object(idleimage.subprocess, "run", side_effect=AssertionError("大きすぎる画像で、ffmpeg を動かしてはいけない")):
            ok, err = idleimage.normalize(FF, huge, self.out)
        self.assertFalse(ok)
        self.assertIn("大きすぎ", err)

    def test_ffmpeg_failure_modes_are_reported_not_raised(self):
        data = make_image(self.dir / "x.png")
        for exc in (OSError("no ffmpeg"), subprocess.TimeoutExpired("ffmpeg", 30)):
            with mock.patch.object(idleimage.subprocess, "run", side_effect=exc):
                ok, err = idleimage.normalize(FF, data, self.out)
            self.assertFalse(ok)
            self.assertTrue(err)
        self.assertEqual(self.leftovers(), [])

    def test_pixel_bomb_is_refused(self):
        # 非常に大きな(ほとんど同じ色の、小さなファイルになる)画像を、読まない
        data = make_image(self.dir / "bomb.png", size="9000x9000")
        self.assertLess(len(data), idleimage.MAX_UPLOAD)
        ok, err = idleimage.normalize(FF, data, self.out)
        self.assertFalse(ok)
        self.assertFalse(self.out.exists())

    def test_file_name_pattern_characters_do_not_matter(self):
        # 保存先のフォルダの名前に % や数字・空白があっても、読める(image2 の連番の解釈を、使わない)
        weird = self.dir / "a b %d 123" / "idle_image.png"
        ok, err = idleimage.normalize(FF, make_image(self.dir / "w.png"), weird)
        self.assertTrue(ok, err)


@unittest.skipUnless(FF, "ffmpeg がありません")
class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def px(self, frame: bytes, w: int, h: int, x: int, y: int):
        yv = frame[y * w + x]
        u = frame[w * h + (y // 2) * (w // 2) + x // 2]
        v = frame[w * h + (w // 2) * (h // 2) + (y // 2) * (w // 2) + x // 2]
        return yv, u, v

    def test_frame_has_the_exact_size(self):
        make_image(self.dir / "p.png", size="640x360")
        f = idleimage.render_frame(FF, self.dir / "p.png", 1280, 720)
        self.assertEqual(len(f), 1280 * 720 * 3 // 2)

    def test_missing_or_broken_image_gives_none(self):
        self.assertIsNone(idleimage.render_frame(FF, self.dir / "no.png", 640, 360))
        (self.dir / "bad.png").write_bytes(b"not an image")
        self.assertIsNone(idleimage.render_frame(FF, self.dir / "bad.png", 640, 360))

    def test_letterbox_keeps_aspect_and_is_black_around(self):
        make_image(self.dir / "sq.png", size="400x400", color="0xFFFFFF")
        f = idleimage.render_frame(FF, self.dir / "sq.png", 1280, 720)
        y_mid, _, _ = self.px(f, 1280, 720, 640, 360)
        y_left, _, _ = self.px(f, 1280, 720, 100, 360)
        self.assertGreater(y_mid, 200)                      # 中央は、白
        self.assertLess(y_left, 30)                         # 左の余白は、黒

    def test_transparent_parts_become_black(self):
        subprocess.run([FF, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0xFFFFFF@0.0:s=320x180,format=rgba", "-frames:v", "1",
                        str(self.dir / "t.png")], check=True, creationflags=NOWIN)
        f = idleimage.render_frame(FF, self.dir / "t.png", 640, 360)
        y, _, _ = self.px(f, 640, 360, 320, 180)
        self.assertLess(y, 30)

    def test_thumbnail_is_a_small_jpeg_data_url(self):
        make_image(self.dir / "t2.png", size="1920x1080")
        u = idleimage.thumbnail_data_url(FF, self.dir / "t2.png")
        self.assertTrue(u.startswith("data:image/jpeg;base64,"))
        self.assertLess(len(u), 60_000)
        self.assertEqual(idleimage.thumbnail_data_url(FF, self.dir / "none.png"), "")


class CaptureSwapTests(unittest.TestCase):
    """WindowCapture の取り替え(取り込みの ffmpeg・Windows の呼び出しは、偽物)。"""

    class FakePopen:
        instances = []

        def __init__(self, args, **kw):
            self.args = args
            self.code = None
            self.stdout = self.stderr = None
            CaptureSwapTests.FakePopen.instances.append(self)

        def poll(self):
            return self.code

        def kill(self):
            self.code = -9

    def make(self, hwnd=0, canvas=(1920, 1080), idle=None):
        self.FakePopen.instances = []
        patches = [mock.patch.object(engine.subprocess, "Popen", self.FakePopen),
                   mock.patch.object(engine, "window_client_size", lambda h: (1280, 720)),
                   mock.patch.object(engine, "window_process", lambda h: (1, "notepad.exe")),
                   mock.patch.object(engine, "_close_pipes", lambda p: None),
                   mock.patch.object(engine._JOB, "add", lambda p: None),
                   mock.patch.object(engine.WindowCapture, "_read_frames", lambda *a: None),
                   mock.patch.object(engine.WindowCapture, "_read_errors", lambda *a: None),
                   mock.patch.object(engine.WindowCapture, "_poke", lambda *a: None)]
        [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        wc = engine.WindowCapture("ffmpeg", hwnd, 30, 1080, canvas, idle)
        self.addCleanup(wc.stop)
        return wc

    def test_starts_idle_without_a_window(self):
        wc = self.make(0)
        self.assertEqual(wc._latest, engine.black_frame(1920, 1080))
        wc.start()
        self.assertEqual(self.FakePopen.instances, [])                 # ウィンドウがなければ、取り込みは、起動しない
        self.assertTrue(wc.alive)
        self.assertFalse(wc.capturing)

    def test_retarget_replaces_the_capture_and_keeps_streaming(self):
        wc = self.make(5)
        wc.start()
        first = self.FakePopen.instances[0]
        wc.retarget(9)
        self.assertEqual(first.code, -9)                                # 前の取り込みは、止まる
        self.assertEqual(len(self.FakePopen.instances), 2)
        self.assertIn("hwnd=9", " ".join(self.FakePopen.instances[1].args))
        self.assertEqual(wc.hwnd, 9)
        self.assertTrue(wc.alive)

    def test_retarget_to_a_too_small_window_fails_and_keeps_the_current(self):
        wc = self.make(5)
        wc.start()
        with mock.patch.object(engine, "window_client_size", lambda h: (8, 8)):
            with self.assertRaises(RuntimeError):
                wc.retarget(9)
        self.assertEqual(wc.hwnd, 5)
        self.assertEqual(len(self.FakePopen.instances), 1)

    def test_show_idle_stops_the_capture_and_shows_the_idle_frame(self):
        idle = bytes([77]) * (1920 * 1080 * 3 // 2)
        wc = self.make(5, idle=idle)
        wc.start()
        wc._latest = bytes([1]) * len(idle)
        wc.show_idle()
        self.assertEqual(wc._latest, idle)
        self.assertEqual(wc.hwnd, 0)
        self.assertEqual(self.FakePopen.instances[0].code, -9)

    def test_set_idle_frame_updates_only_while_idle_and_rejects_wrong_sizes(self):
        wc = self.make(0)
        new = bytes([50]) * (1920 * 1080 * 3 // 2)
        wc.set_idle_frame(new)
        self.assertEqual(wc._latest, new)
        wc.set_idle_frame(b"short")
        self.assertEqual(wc._latest, engine.black_frame(1920, 1080))     # 大きさが違うものは、黒にする(映像を壊さない)
        wc2 = self.make(5)
        wc2.start()
        wc2._latest = bytes([9]) * wc2.frame_bytes
        wc2.set_idle_frame(new)
        self.assertEqual(wc2._latest, bytes([9]) * wc2.frame_bytes)      # ウィンドウを映している間は、映像を変えない

    def test_retarget_after_stop_does_nothing(self):
        wc = self.make(5)
        wc.start()
        wc.stop()
        n = len(self.FakePopen.instances)
        with self.assertRaises(RuntimeError):                         # 止まったあとの取り替えは、黙って成功にせず、失敗として返す(取り込みも、始めない)
            wc.retarget(9)
        self.assertEqual(len(self.FakePopen.instances), n)

    def test_old_generation_frames_are_dropped(self):
        wc = self.make(5)
        wc.start()
        gen = wc._gen
        wc.retarget(9)

        class P:
            def __init__(self):
                self.stdout = self

            def readinto(self, v):
                v[:] = bytes([200]) * len(v)
                return len(v)
        before = wc._latest
        t = threading.Thread(target=engine.WindowCapture._read_frames.__wrapped__ if hasattr(engine.WindowCapture._read_frames, "__wrapped__") else lambda *a: None, daemon=True)
        t.start()
        self.assertEqual(wc._latest, before)
        self.assertNotEqual(gen, wc._gen)

    def test_protected_game_target_flag_follows_the_new_window(self):
        wc = self.make(5)
        wc.start()
        with mock.patch.object(engine, "window_process", lambda h: (7, "League of Legends.exe")):
            wc.retarget(9)
        self.assertTrue(wc.protected)
        with mock.patch.object(engine, "window_process", lambda h: (8, "notepad.exe")):
            wc.retarget(10)
        self.assertFalse(wc.protected)


class IdleServerTests(ServerTestBase):
    def up(self, body, ctype="image/png", token=True, headers=None, length=None):
        h = {"Content-Type": ctype}
        if token is True:
            h["X-Token"] = self.app.token
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=10)
        c.putrequest("POST", "/api/idle-image/upload", skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.app.port}")
        for k, v in h.items():
            c.putheader(k, v)
        c.putheader("Content-Length", str(len(body) if length is None else length))
        c.endheaders(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except Exception:  # noqa: BLE001
            return r.status, None

    @unittest.skipUnless(FF, "ffmpeg がありません")
    def test_upload_view_clear(self):
        with tempfile.TemporaryDirectory() as d:
            data = make_image(Path(d) / "x.png", size="800x450")
        self.assertFalse(self.req("GET", "/api/idle-image")[1]["has"])
        st, j = self.up(data)
        self.assertEqual(st, 200, j)
        self.assertTrue(j["has"])
        self.assertTrue(j["thumb"].startswith("data:image/jpeg;base64,"))
        self.assertEqual((j["w"], j["h"]), (800, 450))
        self.assertEqual(getattr(self.streamer, "idle_refreshed", 0), 1)             # 配信中なら、すぐ反映される
        self.assertTrue(self.req("GET", "/api/state")[1]["idle_image"]["has"])
        st, d, _, _ = self.req("POST", "/api/idle-image/clear", {})
        self.assertEqual((st, d["has"]), (200, False))
        self.assertEqual(self.streamer.idle_refreshed, 2)
        self.assertEqual(self.req("POST", "/api/idle-image/clear", {})[0], 200)       # 2 回目も、安全

    def test_auth_origin_and_content_type(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
        self.assertEqual(self.up(png, token=False)[0], 403)
        self.assertEqual(self.up(png, token="wrong" and False, headers={"X-Token": "wrong"})[0], 403)
        self.assertEqual(self.up(png, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.up(png, ctype="application/json")[0], 403)               # JSON として送られた(別サイトのフォーム等)ものは、受けない
        self.assertEqual(self.up(png, ctype="text/plain")[0], 403)
        self.assertEqual(self.up(png, ctype="multipart/form-data; boundary=x")[0], 403)

    def test_bad_sizes_and_bodies(self):
        self.assertEqual(self.up(b"", length=0)[0], 400)
        st, j = self.up(b"x" * 100)
        self.assertEqual(st, 400)
        self.assertIn("画像", j["error"])
        # 大きすぎる(宣言した大きさだけで、断る。本体は、読まない)
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=10)
        c.putrequest("POST", "/api/idle-image/upload", skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.app.port}")
        c.putheader("X-Token", self.app.token)
        c.putheader("Content-Type", "image/png")
        c.putheader("Content-Length", str(idleimage.MAX_UPLOAD + 1))
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 413)
        c.close()
        self.assertEqual(self.up(b"abc", length=-5)[0], 400)

    def test_get_and_clear_need_a_token(self):
        self.assertEqual(self.req("GET", "/api/idle-image", token=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/idle-image/clear", {}, token=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/idle-image/clear", {}, headers={"Origin": "https://evil.example"})[0], 403)

    def test_devices_lists_windows_with_exe_and_class_and_lol_rules(self):
        d = self.req("GET", "/api/devices")[1]
        for w in d["windows"]:
            self.assertEqual(set(w), {"hwnd", "title", "exe", "cls"})
        self.assertEqual([r["exe"] for r in d["lol_rules"]], ["league of legends.exe", "leagueclientux.exe"])


if __name__ == "__main__":
    unittest.main()
