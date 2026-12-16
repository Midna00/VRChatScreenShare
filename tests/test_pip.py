"""ピクチャ・イン・ピクチャ(WindowCapture.pip_geometry / capture_args / Streamer.set_pip / _pip_watch / POST /api/pip)の、単体テスト + 敵対的テスト。
実際のウィンドウは使わない(実機は tests/follow_real.py の pip / pip_nofollow)。"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
from tests.test_follow import CLIENT, win  # noqa: E402
from tests.test_live_monitor import make_streamer  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)
CHAT = win(31, "チャット", "discord.exe", "Chrome_WidgetWin_1", 500, 700)
VAULT = win(50, "1Password - ロック解除", "1password.exe", "Chrome_WidgetWin_1", 800, 600)


def real_capture(w=1280, h=720, in_w=800, in_h=450):
    """WindowCapture の、フレームの形を決める部分だけを使う(プロセスは、作らない)。"""
    wc = object.__new__(engine.WindowCapture)
    wc.ffmpeg, wc.fps, wc.w, wc.h = "ffmpeg", 30, w, h
    wc.hwnd, wc.in_w, wc.in_h, wc.monitor = 77, in_w, in_h, -1
    wc.pip_hwnd, wc.pip_dim, wc.pip_corner, wc.pip_scale, wc.pip_protected = 0, (0, 0), "br", 0.25, False
    return wc


class GeometryTests(unittest.TestCase):
    def test_corners(self):
        wc = real_capture()
        wc.pip_dim = (500, 300)
        pw, ph, _x, _y = wc.pip_geometry()
        self.assertEqual((pw, ph), (320, 192))                         # 枠の幅の 25%、窓の縦横比のまま
        pos = {}
        for c in ("tl", "tr", "bl", "br"):
            wc.pip_corner = c
            pos[c] = wc.pip_geometry()[2:]
        self.assertLess(pos["tl"][0], pos["tr"][0])
        self.assertLess(pos["tl"][1], pos["bl"][1])
        self.assertEqual(pos["tl"][0], pos["bl"][0])
        self.assertEqual(pos["tr"][1], pos["tl"][1])
        self.assertEqual(pos["br"], (pos["tr"][0], pos["bl"][1]))

    def test_stays_inside_the_frame_and_even(self):
        for dim in ((500, 300), (300, 900), (1920, 1080), (16, 16), (4000, 100), (100, 4000)):
            for scale in (0.1, 0.25, 0.5):
                for c in ("tl", "tr", "bl", "br"):
                    wc = real_capture()
                    wc.pip_dim, wc.pip_scale, wc.pip_corner = dim, scale, c
                    pw, ph, x, y = wc.pip_geometry()
                    self.assertEqual((pw % 2, ph % 2, x % 2, y % 2), (0, 0, 0, 0), (dim, scale, c))
                    self.assertTrue(x >= 0 and y >= 0 and x + pw <= wc.w and y + ph <= wc.h, (dim, scale, c, pw, ph, x, y))

    def test_tall_window_is_limited_by_height(self):
        wc = real_capture()
        wc.pip_dim, wc.pip_scale = (300, 900), 0.5
        pw, ph, _x, _y = wc.pip_geometry()
        self.assertLessEqual(ph, 360)
        self.assertAlmostEqual(pw / ph, 300 / 900, delta=0.05)


class CaptureArgsTests(unittest.TestCase):
    def graph(self, wc):
        a = wc.capture_args()
        return a[a.index("-i") + 1]

    def test_without_pip_the_graph_is_single_source(self):
        g = self.graph(real_capture())
        self.assertEqual(g.count("gfxcapture"), 1)
        self.assertNotIn("overlay", g)
        self.assertTrue(g.endswith("format=yuv420p"))

    def test_with_pip_the_graph_overlays_the_second_window(self):
        wc = real_capture()
        wc.pip_hwnd, wc.pip_dim = 99, (500, 300)
        g = self.graph(wc)
        self.assertEqual(g.count("gfxcapture"), 2)
        self.assertIn("hwnd=77", g)
        self.assertIn("hwnd=99", g)
        self.assertIn("capture_cursor=0", g)                           # 重ねる窓には、マウスの印を出さない
        self.assertTrue(g.endswith("format=yuv420p"))
        pw, ph, x, y = wc.pip_geometry()
        self.assertIn(f"width={pw}:height={ph}", g)                    # 重ねる大きさに、GPU で縮める
        self.assertIn(f"overlay=x={x}:y={y}", g)

    def test_pip_over_a_monitor_capture(self):
        wc = real_capture()
        wc.hwnd, wc.monitor = 0, 1
        wc.pip_hwnd, wc.pip_dim = 99, (500, 300)
        g = self.graph(wc)
        self.assertIn("ddagrab=output_idx=1", g)
        self.assertEqual(g.count("gfxcapture"), 1)
        self.assertIn("overlay=", g)

    def test_a_tiny_pip_window_is_ignored(self):
        wc = real_capture()
        wc.pip_hwnd, wc.pip_dim = 99, (8, 8)
        self.assertNotIn("overlay", self.graph(wc))


class RetargetTests(unittest.TestCase):
    def capture(self):
        import threading
        wc = real_capture()
        wc._ctl, wc._stop, wc.hold, wc.protected = threading.RLock(), threading.Event(), False, False
        wc.pip_hwnd, wc.pip_dim = 99, (500, 300)
        return wc

    def run_retarget(self, wc, hwnd):
        with mock.patch.object(engine, "window_client_size", return_value=(800, 450)), mock.patch.object(engine, "window_process", return_value=(1, "x.exe")),                 mock.patch.object(wc, "_kill_proc"), mock.patch.object(wc, "_launch") as launch:
            wc.retarget(hwnd)
        return launch

    def test_making_the_pip_window_the_main_one_drops_the_pip(self):
        wc = self.capture()
        self.run_retarget(wc, 99)
        self.assertEqual((wc.hwnd, wc.pip_hwnd), (99, 0))

    def test_another_main_window_keeps_the_pip(self):
        wc = self.capture()
        self.run_retarget(wc, 55)
        self.assertEqual((wc.hwnd, wc.pip_hwnd), (55, 99))


class PipStreamerTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.s, _clk, self.wc = make_streamer()
        self.wc.pip_hwnd, self.wc.pip_corner, self.wc.pip_scale = 0, "br", 0.25
        self.wc.target_frames, self.wc.launched = 5, time.monotonic()

        def set_pip(hwnd, corner, scale):
            self.wc.calls.append(("pip", hwnd, corner, scale))
            self.wc.pip_hwnd, self.wc.pip_corner, self.wc.pip_scale = hwnd, corner, scale
        self.wc.set_pip = set_pip

    def pip_calls(self):
        return [c for c in self.wc.calls if c[0] == "pip"]

    def call(self, hwnd, corner="br", size=25, wins=(CLIENT, NOTE, CHAT, VAULT)):
        with mock.patch.object(engine, "list_window_infos", return_value=list(wins)):
            return self.s.set_pip(hwnd, corner, size)

    def test_overlays_and_reports(self):
        ok, msg = self.call(30, "tl", 33)
        self.assertTrue(ok, msg)
        self.assertEqual(self.wc.calls[-1], ("pip", 30, "tl", 0.33))
        v = self.s.snapshot()["pip"]
        self.assertEqual((v["hwnd"], v["corner"], v["size"], v["title"]), (30, "tl", 33, "メモ帳"))

    def test_removing(self):
        self.call(30)
        ok, _m = self.call(0)
        self.assertTrue(ok)
        self.assertIsNone(self.s.snapshot()["pip"])

    def test_refuses_the_main_window_itself(self):
        ok, _msg = self.call(20)                                       # 主は、CLIENT(20)
        self.assertFalse(ok)
        self.assertEqual(self.pip_calls(), [])

    def test_refuses_missing_and_bad_arguments(self):
        for args in ((999, "br", 25), (30, "xx", 25), (30, "br", 5), (30, "br", 80), (True, "br", 25), ("30", "br", 25), (-1, "br", 25), (30, "br", True), (30, "br", 25.5)):
            ok, _m = self.call(*args)
            self.assertFalse(ok, args)
        self.assertEqual(self.pip_calls(), [])

    def test_refuses_a_blackout_window(self):
        self.s._blackout_on = True
        self.s._blackout_rules = [{"exe": "1password.exe", "label": "1Password"}]
        ok, msg = self.call(50)
        self.assertFalse(ok)
        self.assertIn("見せたくない", msg)
        self.assertEqual(self.pip_calls(), [])

    def test_refuses_when_not_live_or_hidden(self):
        self.s.phase = "idle"
        self.assertFalse(self.call(30)[0])
        self.s.phase = "live"
        self.s._hidden = True
        self.assertFalse(self.call(30)[0])
        self.assertEqual(self.pip_calls(), [])

    def test_failed_capture_rolls_back(self):
        self.call(30)
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, _msg = self.call(31)
        self.assertFalse(ok)
        self.assertEqual(self.wc.pip_hwnd, 30)                         # 元の重ね方に戻る
        self.assertEqual(self.s.snapshot()["pip"]["hwnd"], 30)

    def test_capture_error_is_reported_without_crashing(self):
        def boom(*_a):
            raise RuntimeError("そのウィンドウは、最小化されているか、小さすぎます")
        self.wc.set_pip = boom
        ok, msg = self.call(30)
        self.assertFalse(ok)
        self.assertIn("最小化", msg)

    def test_watch_drops_a_closed_window(self):
        self.call(30)
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT]):
            self.s._pip_watch(self.wc)
        self.assertEqual(self.wc.pip_hwnd, 0)
        self.assertIn("pip", self.s.warnings)
        self.assertIsNone(self.s.snapshot()["pip"])

    def test_watch_drops_a_window_that_became_forbidden(self):
        self.call(30)
        self.s._blackout_on = True
        self.s._blackout_rules = [{"title": "メモ帳", "label": "x"}]
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            self.s._pip_watch(self.wc)
        self.assertEqual(self.wc.pip_hwnd, 0)

    def test_watch_keeps_a_present_window(self):
        self.call(30)
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            self.s._pip_watch(self.wc)
        self.assertEqual(self.wc.pip_hwnd, 30)

    def test_watch_drops_a_pip_that_never_produces_frames(self):
        self.call(30)
        self.wc.target_frames, self.wc.launched = 0, time.monotonic() - 30
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            self.s._pip_watch(self.wc)
        self.assertEqual(self.wc.pip_hwnd, 0)
        self.assertIn("始まりませんでした", self.s.warnings["pip"])

    def test_watch_waits_for_a_fresh_capture(self):
        self.call(30)
        self.wc.target_frames, self.wc.launched = 0, time.monotonic() - 2
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            self.s._pip_watch(self.wc)
        self.assertEqual(self.wc.pip_hwnd, 30)

    def test_dead_capture_with_pip_drops_it_first(self):
        self.call(30)
        self.wc.capturing = False
        with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            self.s._follow_restart(self.wc, CLIENT)
        self.assertEqual(self.wc.pip_hwnd, 0)


class ReviewFixTests(unittest.TestCase):
    """agy のレビュー(2026-11-29)の指摘に対する、テスト。"""

    def setUp(self):
        p = mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.s, _clk, self.wc = make_streamer()
        self.wc.pip_hwnd, self.wc.pip_corner, self.wc.pip_scale = 0, "br", 0.25
        self.wc.target_frames, self.wc.launched = 5, time.monotonic()
        self.wc.clear_pip = lambda: setattr(self.wc, "pip_hwnd", 0)

        def set_pip(hwnd, corner, scale):
            self.wc.calls.append(("pip", hwnd, corner, scale))
            self.wc.pip_hwnd, self.wc.pip_corner, self.wc.pip_scale = hwnd, corner, scale
        self.wc.set_pip = set_pip

    def call(self, hwnd, wins=(CLIENT, NOTE, CHAT)):
        with mock.patch.object(engine, "list_window_infos", return_value=list(wins)):
            return self.s.set_pip(hwnd, "br", 25)

    def test_hiding_removes_the_pip_so_it_cannot_come_back_unchecked(self):
        self.call(30)
        self.assertEqual(self.wc.pip_hwnd, 30)
        self.s._do_hide(self.wc, auto=True)
        self.assertEqual(self.wc.pip_hwnd, 0)
        self.assertIsNone(self.s.snapshot()["pip"])
        self.assertIn("pip", self.s.warnings)

    def test_pip_cannot_be_added_while_there_is_nothing_to_show(self):
        self.wc.hwnd = 0
        ok, msg = self.call(30)
        self.assertFalse(ok)
        self.assertIn("映すウィンドウがない", msg)
        self.assertEqual([c for c in self.wc.calls if c[0] == "pip"], [])

    def test_a_rollback_that_fails_does_not_leave_the_new_window(self):
        self.call(30)
        orig = self.wc.set_pip
        calls = {"n": 0}

        def flaky(hwnd, corner, scale):
            calls["n"] += 1
            if calls["n"] == 2:                                          # 元に戻す呼び出しが、失敗する
                raise RuntimeError("最小化")
            orig(hwnd, corner, scale)
        self.wc.set_pip = flaky
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, _m = self.call(31)
        self.assertFalse(ok)
        self.assertEqual(self.wc.pip_hwnd, 0)

    def test_capture_dead_helper_ignores_a_capture_being_rebuilt(self):
        import threading
        wc = mock.Mock()
        wc._ctl = threading.RLock()
        wc.alive = False
        self.assertTrue(engine.Streamer._capture_dead(wc))
        out = {}
        with wc._ctl:                                                     # 別のスレッドが、作り直している最中
            t = threading.Thread(target=lambda: out.setdefault("v", engine.Streamer._capture_dead(wc)))
            t.start()
            t.join(2)
        self.assertEqual(out["v"], False)

    def test_without_follow_a_dead_capture_with_pip_drops_the_pip(self):
        self.call(30)
        self.s._follower = None
        self.wc.capturing = False
        self.s._drop_pip(self.wc, "x")
        self.assertEqual(self.wc.pip_hwnd, 0)


class PipRouteTests(ServerTestBase):
    def test_validates_and_forwards(self):
        calls = []
        self.streamer.set_pip = lambda h, c, s: (calls.append((h, c, s)), (True, "重ねました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/pip", {"hwnd": 30, "corner": "tl", "size": 33})
        self.assertEqual((st, obj["ok"]), (200, True))
        self.assertEqual(calls, [(30, "tl", 33)])
        self.assertEqual((self.app.settings.pip_corner, self.app.settings.pip_size), ("tl", 33))     # 次の初めの値になる
        st, obj, _r, _h = self.req("POST", "/api/pip", {"hwnd": 0})
        self.assertEqual(st, 200)
        self.assertEqual(calls[-1], (0, "tl", 33))
        for bad in ({"hwnd": True}, {"hwnd": "30"}, {"hwnd": None}, {"hwnd": 1.5}, {}, {"hwnd": -1}, {"hwnd": 2 ** 80},
                    {"hwnd": 30, "corner": "zz"}, {"hwnd": 30, "corner": 5}, {"hwnd": 30, "size": 5}, {"hwnd": 30, "size": 99},
                    {"hwnd": 30, "size": True}, {"hwnd": 30, "size": "25"}):
            st, obj, _r, _h = self.req("POST", "/api/pip", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(len(calls), 2)

    def test_failure_is_409_and_does_not_change_the_saved_corner(self):
        self.streamer.set_pip = lambda h, c, s: (False, "重ねられません")
        before = (self.app.settings.pip_corner, self.app.settings.pip_size)
        st, obj, _r, _h = self.req("POST", "/api/pip", {"hwnd": 5, "corner": "bl", "size": 40})
        self.assertEqual((st, obj["ok"], obj["error"]), (409, False, "重ねられません"))
        self.assertEqual((self.app.settings.pip_corner, self.app.settings.pip_size), before)

    def test_requires_the_token(self):
        st, _o, _r, _h = self.req("POST", "/api/pip", {"hwnd": 5}, token=False)
        self.assertIn(st, (401, 403))


class SettingsTests(unittest.TestCase):
    def test_pip_settings_are_clamped(self):
        s = engine.Settings.from_dict({"pip_corner": "zz", "pip_size": 999})
        self.assertEqual((s.pip_corner, s.pip_size), ("br", 50))
        s = engine.Settings.from_dict({"pip_corner": "tl", "pip_size": 1})
        self.assertEqual((s.pip_corner, s.pip_size), ("tl", 10))


if __name__ == "__main__":
    unittest.main()
