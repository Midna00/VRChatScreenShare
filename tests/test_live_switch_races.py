"""配信中の切り替えの、競合・失敗時の巻き戻し・停止との重なり(レビューで見つかった穴)の、単体テスト。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
from tests.test_follow import CLIENT, streamer, win  # noqa: E402
from tests.test_live_monitor import make_streamer  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)),
                  mock.patch.object(engine, "find_ffmpeg", return_value="ffmpeg.exe"),
                  mock.patch.object(engine, "window_exists", return_value=True),
                  mock.patch.object(engine, "window_process", return_value=(1, "notepad.exe"))):
            p.start()
            self.addCleanup(p.stop)

    def switch(self, s, hwnd, wins):
        with mock.patch.object(engine, "list_window_infos", return_value=wins):
            return s.switch_window(hwnd)


class RollbackTests(Base):
    def test_failed_window_capture_returns_to_the_previous_window(self):
        s, _clk = streamer(current=CLIENT)
        wc = s._wincap
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, _msg = self.switch(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertEqual(wc.hwnd, 20)                                  # 失敗したウィンドウに、取り込みを残さない
        self.assertEqual(wc.calls[-1], ("retarget", 20))
        self.assertIn(30, s._blocked)

    def test_failed_window_capture_from_monitor_returns_to_the_monitor(self):
        s, _clk, wc = make_streamer()
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True):
            s.switch_monitor(0)
        wc.calls.clear()
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, _msg = self.switch(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertEqual(wc.calls[-1], ("monitor", 0, 2560, 1440))
        self.assertEqual(s._live_monitor, 0)

    def test_failed_monitor_capture_returns_to_the_window(self):
        s, _clk, wc = make_streamer()
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, msg = s.switch_monitor(1)
        self.assertFalse(ok)
        self.assertIn("元の映像に戻ります", msg)
        self.assertEqual(wc.calls[-1], ("retarget", 20))
        self.assertIsNone(s._live_monitor)

    def test_failed_auto_return_is_blocked_and_rolled_back(self):
        s, _clk, wc = make_streamer()
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True):
            s.switch_monitor(0)
        wc.calls.clear()
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, _msg = self.switch(s, 0, [CLIENT])
        self.assertFalse(ok)
        self.assertEqual(s._live_monitor, 0)
        self.assertIn(20, s._blocked)
        self.assertEqual(wc.calls[-1], ("monitor", 0, 2560, 1440))


class StopAndHideRaceTests(Base):
    def test_stop_during_the_switch_is_reported_and_state_is_untouched(self):
        s, _ = streamer(current=CLIENT)

        def retarget(hwnd):
            raise RuntimeError("配信は、止まりました")
        s._wincap.retarget = retarget
        ok, _msg = self.switch(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertIsNone(s._follower.pinned)

    def test_stream_stopped_while_verifying_does_not_write_state(self):
        s, _ = streamer(current=CLIENT)

        def verify(self_, wc, secs=1.2):
            s.phase = "idle"                                           # 確認している間に、配信が止まった
            return True
        with mock.patch.object(engine.Streamer, "_verify_capturing", verify):
            ok, msg = self.switch(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertIn("取りやめ", msg)
        self.assertIsNone(s._follower.pinned)
        self.assertIsNone(s._follow_info)

    def test_hide_pressed_while_verifying_cancels_without_blocking_or_pinning(self):
        s, _ = streamer(current=CLIENT)
        wc = s._wincap

        def verify(self_, w, secs=1.2):
            s.toggle_hide()                                            # 確認している間に、緊急の「隠す」が押された(取り込みが止まる)
            w.capturing = False
            return False
        with mock.patch.object(engine.Streamer, "_verify_capturing", verify):
            ok, msg = self.switch(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertIn("取りやめ", msg)
        self.assertNotIn(30, s._blocked)                               # 正常なウィンドウを、取り込めない扱いにしない
        self.assertIsNone(s._follower.pinned)
        self.assertTrue(s._hidden)
        self.assertEqual(wc.calls[-1], ("idle",))                      # 隠したまま(生の映像を、出し直さない)

    def test_unhide_without_follower_keeps_the_flag_until_restored(self):
        s, _ = streamer(current=CLIENT)
        s._follower = None
        wc = s._wincap
        seen = []
        orig = wc.retarget
        wc.retarget = lambda h: (seen.append(s._hidden), orig(h))[1]
        s.toggle_hide()
        s.toggle_hide()
        self.assertEqual(seen, [True])                                 # 戻している最中は、旗が立ったまま(見守りが、「閉じた」と誤って配信を止めない)
        self.assertFalse(s._hidden)

    def test_unhide_failure_stays_hidden_and_held(self):
        s, _ = streamer(current=CLIENT)
        s._follower = None
        wc = s._wincap
        s.toggle_hide()

        def boom(h):
            raise RuntimeError("x")
        wc.retarget = boom
        ok, _msg = s.toggle_hide()
        self.assertFalse(ok)
        self.assertTrue(s._hidden)
        self.assertTrue(wc.hold)

    def test_unhide_with_a_cleared_monitor_does_not_crash(self):
        s, _, wc = make_streamer()
        s.switch_monitor(0)
        s.toggle_hide()
        s._live_monitor = None                                         # 隠している間に、別の経路が、画面でなくした
        ok, _msg = s.toggle_hide()
        self.assertTrue(ok)


class MonitorHealthTests(Base):
    def test_restart_after_a_resolution_change_uses_the_new_size(self):
        s, _clk, wc = make_streamer()
        s.switch_monitor(0)
        wc.capturing = False
        wc.calls.clear()
        with mock.patch.object(engine, "monitor_size", return_value=(1280, 960)):
            with mock.patch.object(engine, "list_window_infos", return_value=[]):
                s._follow_tick()
        self.assertEqual(wc.calls[-1], ("monitor", 0, 1280, 960))
        self.assertEqual(s._live_monitor_dim, (1280, 960))

    def test_returns_to_the_home_monitor_right_after_the_grace_period(self):
        s, clk, wc = make_streamer()
        s._home_monitor, s._home_monitor_dim = 0, (2560, 1440)
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True):
            self.assertTrue(self.switch(s, 30, [NOTE])[0])
        s._follower.rules = []
        wc.calls.clear()
        ticks = 0
        for ticks in range(1, 8):
            clk.t += 1
            with mock.patch.object(engine, "list_window_infos", return_value=[]):
                s._follow_tick()
            if s._live_monitor == 0:
                break
        self.assertEqual(s._live_monitor, 0)
        self.assertLessEqual(ticks, 5)                                 # 猶予(3 秒)のすぐあと。待機の画像を、挟まない
        self.assertNotIn(("idle",), wc.calls)


class StateViewTests(Base):
    def test_auto_ok_follows_the_rules_and_can_hide_follows_the_capture(self):
        s, _clk = streamer(current=CLIENT)
        s._follow_info = {"title": "x", "exe": "y", "waiting": False}
        self.assertTrue(s.snapshot()["follow"]["auto_ok"])
        s._follower.rules = []
        self.assertFalse(s.snapshot()["follow"]["auto_ok"])
        self.assertTrue(s.snapshot()["can_hide"])
        s._wincap = None
        self.assertFalse(s.snapshot()["can_hide"])

    def test_audio_resolution_prefers_the_app_being_followed(self):
        s = engine.Streamer()
        s._follow_exe = "notepad.exe"
        st = engine.Settings(source="window", window_follow=True, window_hwnd=20, audio_device=engine.AUTO_AUDIO)
        with mock.patch.object(engine, "app_audio_supported", return_value=True):
            out, info = s._resolve_audio(st, "ffmpeg.exe")
        self.assertEqual(out.audio_device, engine.APP_PREFIX + "notepad.exe")
        self.assertEqual(info["app"], "notepad.exe")

    def test_pin_gets_the_program_name_even_if_the_list_did_not_have_it_yet(self):
        s, _ = streamer(current=CLIENT)
        fresh = win(30, "作りたて", "", "Notepad", 800, 600)
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True):
            ok, msg = self.switch(s, 30, [CLIENT, fresh])
        self.assertTrue(ok, msg)
        self.assertEqual(s._follower._pin_id[0], "notepad.exe")


class RouteBothKeysTests(ServerTestBase):
    def test_both_keys_are_refused(self):
        calls = []
        self.streamer.switch_monitor = lambda i: (calls.append(i), (True, "x"))[1]
        self.streamer.switch_window = lambda h: (calls.append(h), (True, "x"))[1]
        st, _o, _r, _h = self.req("POST", "/api/window", {"monitor": 0, "hwnd": 30})
        self.assertEqual(st, 400)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
