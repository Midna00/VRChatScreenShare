"""配信中に、映すものを「画面(ディスプレイ)」に切り替える・ウィンドウに戻す(Streamer.switch_monitor / WindowCapture の画面 / POST /api/window {monitor})の単体テスト + 敵対的テスト。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
from tests.test_follow import CLIENT, GAME, streamer, win  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)


def make_streamer():
    """FakeCapture に、画面への取り替えを足したもの。"""
    s, clk = streamer(current=CLIENT)
    wc = s._wincap
    wc.monitor = -1

    def retarget_monitor(idx, w, h):
        wc.calls.append(("monitor", idx, w, h))
        wc.hwnd, wc.monitor = 0, idx
    wc.retarget_monitor = retarget_monitor
    orig_idle = wc.show_idle

    def show_idle():
        orig_idle()
        wc.monitor = -1
    wc.show_idle = show_idle
    return s, clk, wc


class SwitchMonitorTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)),
                  mock.patch.object(engine, "find_ffmpeg", return_value="ffmpeg.exe"),
                  mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def win_call(self, s, hwnd, wins):
        with mock.patch.object(engine, "list_window_infos", return_value=wins):
            return s.switch_window(hwnd)

    def test_window_to_monitor_and_back(self):
        s, clk, wc = make_streamer()
        ok, msg = s.switch_monitor(0)
        self.assertTrue(ok, msg)
        self.assertIn(("monitor", 0, 2560, 1440), wc.calls)
        snap = s.snapshot()["follow"]
        self.assertEqual((snap["monitor"], snap["hwnd"], snap["title"]), (0, 0, "画面(ディスプレイ 1)"))
        wc.calls.clear()
        for _ in range(5):                                             # 画面を映している間は、見守りが、ウィンドウに勝手に戻さない
            clk.t += 1
            with mock.patch.object(engine, "list_window_infos", return_value=[GAME, CLIENT]):
                s._follow_tick()
        self.assertEqual(wc.calls, [])
        ok, msg = self.win_call(s, 30, [GAME, CLIENT, NOTE])           # ウィンドウを選ぶと、画面でなくなる
        self.assertTrue(ok, msg)
        self.assertIsNone(s.snapshot()["follow"]["monitor"])
        self.assertEqual(wc.hwnd, 30)

    def test_back_to_automatic_from_monitor(self):
        s, clk, wc = make_streamer()
        s.switch_monitor(0)
        wc.calls.clear()
        ok, msg = self.win_call(s, 0, [CLIENT])
        self.assertTrue(ok, msg)
        self.assertIsNone(s._live_monitor)
        self.assertIn(("retarget", 20), wc.calls)                      # ルールに合うウィンドウに、すぐ切り替わる

    def test_back_to_automatic_refused_without_candidates_while_on_monitor(self):
        s, _, wc = make_streamer()
        s.switch_monitor(0)
        ok, _msg = self.win_call(s, 0, [NOTE])
        self.assertFalse(ok)
        self.assertEqual(s._live_monitor, 0)

    def test_invalid_monitor_values_and_failures(self):
        s, _, wc = make_streamer()
        for bad in (True, -1, 16, 1.5, "0", None, 2 ** 70):
            with self.subTest(bad):
                self.assertFalse(s.switch_monitor(bad)[0])
        self.assertEqual([c for c in wc.calls if c[0] == "monitor"], [])
        with mock.patch.object(engine, "monitor_size", side_effect=RuntimeError("その画面は、見つかりません")):
            ok, msg = s.switch_monitor(3)
        self.assertFalse(ok)
        self.assertIn("見つかりません", msg)
        self.assertIsNone(s._live_monitor)

        def boom(idx, w, h):
            raise RuntimeError("取り込めません")
        wc.retarget_monitor = boom
        ok, _msg = s.switch_monitor(1)
        self.assertFalse(ok)
        self.assertIsNone(s._live_monitor)

    def test_refused_when_not_live_or_hidden_or_no_follow(self):
        s, _, wc = make_streamer()
        s.phase = "idle"
        self.assertFalse(s.switch_monitor(0)[0])
        s, _, wc = make_streamer()
        s._hidden = True
        self.assertIn("隠している", s.switch_monitor(0)[1])
        s, _, wc = make_streamer()
        wc.follow = False
        self.assertFalse(s.switch_monitor(0)[0])
        self.assertFalse(engine.Streamer().switch_monitor(0)[0])

    def test_hide_and_unhide_on_monitor_restores_the_monitor(self):
        s, _, wc = make_streamer()
        s.switch_monitor(1)
        self.assertTrue(s.toggle_hide()[0])
        self.assertEqual(wc.monitor, -1)
        wc.calls.clear()
        ok, msg = s.toggle_hide()
        self.assertTrue(ok, msg)
        self.assertEqual(wc.calls, [("monitor", 1, 2560, 1440)])

    def test_dead_monitor_capture_is_restarted_then_given_up(self):
        s, clk, wc = make_streamer()
        s.switch_monitor(0)
        wc.capturing = False
        wc.calls.clear()
        for _ in range(engine.FOLLOW_MAX_RESTARTS + 2):
            with mock.patch.object(engine, "list_window_infos", return_value=[]):
                s._follow_tick()
        kinds = [c[0] for c in wc.calls]
        self.assertIn("monitor", kinds)
        self.assertIn("idle", kinds)
        self.assertIn("取り込めません", s.warnings["follow"])

    def test_closing_the_window_returns_to_the_home_monitor(self):
        s, clk, wc = make_streamer()
        s._home_monitor, s._home_monitor_dim = 0, (2560, 1440)
        self.assertTrue(self.win_call(s, 30, [NOTE])[0])
        wc.calls.clear()
        for _ in range(8):                                             # 猶予(3 秒)+ 待機にするまで
            clk.t += 1
            with mock.patch.object(engine, "list_window_infos", return_value=[]):      # 選んだウィンドウが、閉じた
                s._follow_tick()
        self.assertIn(("monitor", 0, 2560, 1440), wc.calls)
        self.assertEqual(s._live_monitor, 0)
        self.assertNotIn("idle", [c[0] for c in wc.calls])


class MonitorCaptureCommandTests(unittest.TestCase):
    def make(self, idx=0, dim=(2560, 1440), canvas=(1280, 720)):
        return engine.WindowCapture("ffmpeg.exe", 0, 30, 720, canvas, None, monitor=idx, monitor_dim=dim)

    def graph(self, wc):
        a = wc.capture_args()
        return a[a.index("-i") + 1]

    def test_command_uses_ddagrab_and_scales_to_the_canvas(self):
        wc = self.make(1)
        g = self.graph(wc)
        self.assertIn("ddagrab=output_idx=1:framerate=30", g)
        self.assertIn("hwdownload,format=bgra,scale=1280:720", g)
        self.assertNotIn("pad=", g)
        self.assertNotIn("gfxcapture", g)
        self.assertEqual((wc.in_w, wc.in_h, wc.w, wc.h), (2560, 1440, 1280, 720))

    def test_other_aspect_is_padded(self):
        self.assertIn("pad=1280:720", self.graph(self.make(0, dim=(1920, 1200))))

    def test_monitor_ignored_without_canvas_or_size(self):
        self.assertEqual(engine.WindowCapture("f", 0, 30, 720, (640, 360), None, monitor=1, monitor_dim=None).monitor, -1)

    def test_main_ffmpeg_reads_the_relay_for_a_switchable_monitor(self):
        s = engine.Settings(source="monitor", live_switch=True, audio_device="").effective()
        a = engine.build_ffmpeg_args("ffmpeg.exe", s, "libx264", engine.Ports(), None, None, {"port": 5555, "w": 1280, "h": 720})
        self.assertIn("tcp://127.0.0.1:5555", a)
        self.assertFalse(any("ddagrab" in x for x in a))
        plain = engine.build_ffmpeg_args("ffmpeg.exe", s, "libx264", engine.Ports(), None, None, None)
        self.assertTrue(any("ddagrab" in x for x in plain))

    def test_live_switch_default_on_and_bool_only(self):
        self.assertTrue(engine.Settings().live_switch)                                  # 画面配信でも「隠す」を使えるように
        self.assertFalse(engine.Settings.from_dict({"live_switch": False}).live_switch)
        self.assertTrue(engine.Settings.from_dict({"live_switch": "no"}).live_switch)   # 真偽値でなければ、既定
        self.assertTrue(engine.Settings.from_dict({"live_switch": 0}).live_switch)


class MonitorSizeTests(unittest.TestCase):
    def test_parses_and_rejects(self):
        ok_out = "Stream #0:0: Video: wrapped_avframe, bgra(pc), 2560x1440 [SAR 1:1 DAR 16:9]\nframe=    1 fps=0.0\nOutput file #0"
        with mock.patch.object(engine, "_run", return_value=ok_out):
            self.assertEqual(engine.monitor_size("f", 0), (2560, 1440))
        with mock.patch.object(engine, "_run", return_value="error: no such output"):
            with self.assertRaises(RuntimeError):
                engine.monitor_size("f", 5)
        for bad in (True, -1, 99, "0", None):
            with self.assertRaises(RuntimeError):
                engine.monitor_size("f", bad)


class MonitorRouteTests(ServerTestBase):
    def test_monitor_route_validates_and_forwards(self):
        calls = []
        self.streamer.switch_monitor = lambda idx: (calls.append(idx), (True, "切り替えました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/window", {"monitor": 1})
        self.assertEqual((st, obj["ok"]), (200, True))
        for bad in ({"monitor": True}, {"monitor": "1"}, {"monitor": -1}, {"monitor": 16}, {"monitor": None}, {"monitor": 1.5}):
            st, obj, _r, _h = self.req("POST", "/api/window", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
