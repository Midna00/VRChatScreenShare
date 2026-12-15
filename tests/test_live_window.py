"""配信中に、映すウィンドウを自分で選び直す(Follower.pin / Streamer.switch_window / POST /api/window)の、単体テスト + 敵対的テスト。"""
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import follow  # noqa: E402
from tests.test_follow import CLIENT, GAME, LOL, Clock, streamer, win  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)


class PinTests(unittest.TestCase):
    def setUp(self):
        self.clk = Clock()
        self.f = follow.Follower(LOL, now=self.clk)

    def test_pinned_window_beats_the_priority_rules(self):
        self.f.adopt(CLIENT)
        self.f.pin(NOTE)
        for _ in range(5):
            self.clk.t += 1
            act, w = self.f.update([GAME, CLIENT, NOTE])              # ゲームが開いても、選んだ NOTE を映し続ける
            self.assertEqual((act, w["hwnd"]), ("keep", 30))

    def test_pinned_window_closing_returns_to_automatic_after_a_grace_period(self):
        self.f.adopt(CLIENT)
        self.f.pin(NOTE)
        self.assertEqual(self.f.update([NOTE, CLIENT])[0], "keep")
        self.clk.t += 0.1
        act, w = self.f.update([CLIENT])                              # 閉じた直後は、様子を見る(一瞬見えなくなっただけかもしれない)
        self.assertEqual((act, w["hwnd"]), ("keep", 30))
        self.assertEqual(self.f.pinned, 30)
        self.clk.t += follow.PIN_GRACE_SEC + 0.1
        act, w = self.f.update([CLIENT])
        self.assertIsNone(self.f.pinned)
        self.clk.t += follow.SWITCH_SEC + 0.1
        act, w = self.f.update([CLIENT])
        self.assertEqual((act, w["hwnd"]), ("switch", 20))

    def test_a_short_blink_or_minimize_keeps_the_pin(self):
        self.f.adopt(CLIENT)
        self.f.pin(NOTE)
        self.clk.t += 1
        self.assertEqual(self.f.update([CLIENT])[0], "keep")          # 一瞬、見えない
        self.clk.t += 1
        act, w = self.f.update([NOTE, CLIENT, GAME])                  # 戻ってきた
        self.assertEqual((act, w["hwnd"]), ("keep", 30))
        self.assertEqual(self.f.pinned, 30)
        self.assertEqual(self.f._pin_gone, None)

    def test_a_reused_hwnd_of_another_program_is_not_the_pinned_window(self):
        self.f.adopt(CLIENT)
        self.f.pin(NOTE)
        stranger = win(30, "パスワード管理", "vault.exe", "Qt", 600, 400)       # 同じ hwnd を、別のアプリが使い始めた
        for _ in range(8):
            self.clk.t += 1
            act, w = self.f.update([stranger, CLIENT])
            self.assertNotEqual((w or {}).get("exe"), "vault.exe", act)
        self.assertIsNone(self.f.pinned)

    def test_a_just_created_window_without_a_program_name_stays_pinned(self):
        fresh = win(30, "新しい窓", "", "Notepad", 800, 600)         # 作りたてで、プログラム名が、まだ取れていない
        self.f.adopt(CLIENT)
        self.f.pin(fresh)
        for _ in range(6):
            self.clk.t += 1
            act, w = self.f.update([win(30, "新しい窓", "notepad.exe", "Notepad", 800, 600), CLIENT, GAME])    # あとで、名前が、分かった
            self.assertEqual((act, w["hwnd"]), ("keep", 30))
        self.assertEqual(self.f.pinned, 30)
        self.assertEqual(self.f._pin_id[0], "notepad.exe")
        self.clk.t += 1
        self.f.update([win(30, "別のアプリ", "vault.exe", "Notepad", 1, 1)])        # 名前が分かったあとは、取り違えない
        self.clk.t += follow.PIN_GRACE_SEC + 1
        self.f.update([win(30, "別のアプリ", "vault.exe", "Notepad", 1, 1)])
        self.assertIsNone(self.f.pinned)

    def test_adopt_clears_the_pin_and_pin_ignores_bad_hwnd(self):
        self.f.pin(NOTE)
        self.f.adopt(CLIENT)
        self.assertIsNone(self.f.pinned)
        self.f.pin({"hwnd": True, "exe": "x"})
        self.assertIsNone(self.f.pinned)

    def test_unpin_goes_back_to_the_rules(self):
        self.f.adopt(CLIENT)
        self.f.pin(NOTE)
        self.f.unpin()
        self.clk.t += 1
        self.f.update([NOTE, CLIENT])
        self.clk.t += follow.SWITCH_SEC + 0.1
        act, w = self.f.update([NOTE, CLIENT])
        self.assertEqual((act, w["hwnd"]), ("switch", 20))

    def test_pin_without_any_rules(self):
        f = follow.Follower([], now=self.clk)
        f.pin(NOTE)
        self.assertEqual(f.update([NOTE])[0], "keep")
        self.assertEqual(f.update([])[0], "keep")                      # 閉じた直後
        self.assertEqual(f.pinned, 30)
        self.clk.t += follow.PIN_GRACE_SEC + 0.1
        f.update([])
        self.assertIsNone(f.pinned)

    def test_pin_switches_when_the_current_is_a_different_window(self):
        f = follow.Follower(LOL, now=self.clk)
        f.adopt(CLIENT)
        f.pin(NOTE)
        f.current = CLIENT                                             # 取り込みが、まだ前のウィンドウのとき
        act, w = f.update([CLIENT, NOTE])
        self.assertEqual((act, w["hwnd"]), ("switch", 30))


class SwitchWindowTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True)      # 取り込みが始まったかの確認(実際は最大 1.2 秒待つ)は、ここでは、省く
        p.start()
        self.addCleanup(p.stop)

    def call(self, s, hwnd, wins):
        with mock.patch.object(engine, "list_window_infos", return_value=wins):
            return s.switch_window(hwnd)

    def test_switch_retargets_pins_and_logs(self):
        s, clk = streamer(current=CLIENT)
        ok, msg = self.call(s, 30, [GAME, CLIENT, NOTE])
        self.assertTrue(ok, msg)
        self.assertIn(("retarget", 30), s._wincap.calls)
        self.assertEqual(s._follower.pinned, 30)
        snap = s.snapshot()["follow"]
        self.assertEqual((snap["title"], snap["pinned"], snap["hwnd"]), ("メモ帳", True, 30))
        # そのあと、見守りが回っても、優先のゲームに、勝手に戻らない
        s._wincap.calls.clear()
        for _ in range(4):
            clk.t += 1
            with mock.patch.object(engine, "list_window_infos", return_value=[GAME, CLIENT, NOTE]):
                s._follow_tick()
        self.assertEqual(s._wincap.calls, [])
        self.assertEqual(s._wincap.hwnd, 30)

    def test_closing_the_pinned_window_falls_back_to_rules(self):
        s, clk = streamer(current=CLIENT)
        self.call(s, 30, [CLIENT, NOTE])
        s._wincap.calls.clear()
        for _ in range(7):                                             # 猶予(3 秒)+ 切り替えの待ち
            clk.t += 1
            with mock.patch.object(engine, "list_window_infos", return_value=[CLIENT]):
                s._follow_tick()
        self.assertIn(("retarget", 20), s._wincap.calls)
        self.assertFalse(s.snapshot()["follow"]["pinned"])

    def test_unknown_or_closed_window_is_refused(self):
        s, _ = streamer(current=CLIENT)
        ok, msg = self.call(s, 999, [CLIENT])
        self.assertFalse(ok)
        self.assertIn("見つかりません", msg)
        self.assertEqual(s._wincap.calls, [])

    def test_retarget_failure_leaves_everything_as_it_was(self):
        s, _ = streamer(current=CLIENT)

        def boom(hwnd):
            raise RuntimeError("ウィンドウが、最小化されているか、小さすぎます")
        s._wincap.retarget = boom
        ok, msg = self.call(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertIn("最小化", msg)
        self.assertIsNone(s._follower.pinned)

    def test_refused_when_not_live_or_not_window_or_no_follow_or_hidden(self):
        s, _ = streamer(current=CLIENT)
        s.phase = "idle"
        self.assertFalse(self.call(s, 30, [NOTE])[0])
        s, _ = streamer(current=CLIENT)
        s._wincap.follow = False
        ok, msg = self.call(s, 30, [NOTE])
        self.assertFalse(ok)
        self.assertIn("自動で追いかける", msg)
        s, _ = streamer(current=CLIENT)
        s.settings = engine.Settings(source="monitor")
        s._wincap.follow = False                                       # 「画面」で、切り替えの設定がオフ: 説明が出る
        ok, msg = self.call(s, 30, [NOTE])
        self.assertFalse(ok)
        self.assertIn("ウィンドウにも切り替える", msg)
        s, _ = streamer(current=CLIENT)
        s._hidden = True
        ok, msg = self.call(s, 30, [NOTE])
        self.assertFalse(ok)
        self.assertIn("隠している", msg)
        s = engine.Streamer()
        self.assertFalse(self.call(s, 30, [NOTE])[0])

    def test_hostile_hwnd_values(self):
        s, _ = streamer(current=CLIENT)
        for bad in (True, False, -1, 1.5, "30", None, [30], 2 ** 80):
            with self.subTest(bad):
                ok, _msg = self.call(s, bad, [CLIENT, NOTE])
                self.assertFalse(ok)
        self.assertEqual(s._wincap.calls, [])

    def test_back_to_automatic(self):
        s, _ = streamer(current=CLIENT)
        self.call(s, 30, [CLIENT, NOTE])
        ok, msg = self.call(s, 0, [CLIENT, NOTE])
        self.assertTrue(ok, msg)
        self.assertIsNone(s._follower.pinned)
        ok, msg = self.call(s, 0, [CLIENT, NOTE])                      # もう自動
        self.assertTrue(ok)

    def test_back_to_automatic_refused_when_no_rule_window_is_open(self):
        s, _ = streamer(current=CLIENT)
        self.call(s, 30, [CLIENT, NOTE])
        ok, msg = self.call(s, 0, [NOTE])                              # ルールに合うウィンドウが、ない: 戻すと、待機の画像になってしまう
        self.assertFalse(ok)
        self.assertEqual(s._follower.pinned, 30)

    def test_audio_follows_the_new_window_when_automatic(self):
        s, _ = streamer(current=CLIENT)
        s._follow_audio_auto = True
        got = []
        s.change_audio = lambda dev, **kw: (got.append(dev), (True, ""))[1]
        with mock.patch.object(engine, "app_audio_supported", return_value=True):
            self.call(s, 30, [CLIENT, NOTE])
        self.assertEqual(got, [engine.APP_PREFIX + "notepad.exe"])

    def test_concurrent_tick_and_switch_do_not_corrupt_state(self):
        s, clk = streamer(current=CLIENT)
        errs = []
        with mock.patch.object(engine, "list_window_infos", return_value=[GAME, CLIENT, NOTE]):      # 差し替えは、1 回だけ(スレッドごとに、入れ子にしない)
            def tick():
                try:
                    for _ in range(200):
                        clk.t += 0.05
                        s._follow_tick()
                except Exception as e:  # noqa: BLE001
                    errs.append(e)
            t = threading.Thread(target=tick)
            t.start()
            for i in range(50):
                s.switch_window(30 if i % 2 == 0 else 0)
            t.join()
        self.assertEqual(errs, [])
        fol = s.snapshot()["follow"]
        self.assertEqual(fol["hwnd"], s._wincap.hwnd)                  # 表示と、実際の取り込みが、食い違わない
        self.assertEqual(fol["pinned"], s._follower.pinned is not None)

    def test_the_apps_own_window_cannot_be_chosen(self):
        s, _ = streamer(current=CLIENT)
        mine = win(77, "VRChat 画面配信 - Microsoft Edge", "msedge.exe", "Chrome_WidgetWin_1", 500, 780)
        ok, msg = self.call(s, 77, [CLIENT, mine])
        self.assertFalse(ok)
        self.assertEqual(s._wincap.calls, [])

    def test_a_capture_that_dies_at_once_is_reported_and_not_pinned(self):
        s, _ = streamer(current=CLIENT)
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=False):
            ok, msg = self.call(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertIn("取り込めませんでした", msg)
        self.assertIsNone(s._follower.pinned)
        self.assertIn(30, s._blocked)

    def test_back_to_automatic_ignores_blocked_candidates(self):
        import time as _t
        s, _ = streamer(current=CLIENT)
        self.call(s, 30, [CLIENT, NOTE])
        s._blocked[20] = _t.monotonic() + 60                           # CLIENT は、取り込めなくて、外されている
        ok, msg = self.call(s, 0, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertEqual(s._follower.pinned, 30)

    def test_back_to_automatic_switches_at_once(self):
        s, _ = streamer(current=CLIENT)
        self.call(s, 30, [GAME, CLIENT, NOTE])
        s._wincap.calls.clear()
        ok, msg = self.call(s, 0, [GAME, CLIENT, NOTE])
        self.assertTrue(ok, msg)
        self.assertEqual(s._wincap.calls, [("retarget", 10)])          # 次の見守りを待たず、いま、ルールで最優先のウィンドウ(ゲーム)へ
        self.assertEqual(s.snapshot()["follow"]["hwnd"], 10)

    def test_hide_blocks_retargeting_and_unhide_allows_it(self):
        s, _ = streamer(current=CLIENT)
        wc = s._wincap
        wc.hold = False
        self.assertTrue(s.toggle_hide()[0])
        self.assertTrue(wc.hold)                                       # 隠している間は、取り替えを受け付けない(隠す操作と重なっても、映像が漏れない)
        ok, msg = self.call(s, 30, [CLIENT, NOTE])
        self.assertFalse(ok)
        self.assertTrue(s.toggle_hide()[0])
        self.assertFalse(wc.hold)

    def test_real_capture_refuses_retarget_while_held(self):
        wc = engine.WindowCapture("ffmpeg.exe", 0, 30, 720, (640, 360), None)
        wc.hold = True
        with self.assertRaises(RuntimeError):
            wc.retarget(123)
        with self.assertRaises(RuntimeError):
            wc.retarget_monitor(0, 1920, 1080)

    def test_snapshot_survives_a_stop_in_the_middle(self):
        s, _ = streamer(current=CLIENT)
        s._follow_info = {"title": "x", "exe": "y", "waiting": False}
        s._follower = None                                             # 停止の途中(追従だけ消えた)
        s._wincap = None
        snap = s.snapshot()["follow"]
        self.assertFalse(snap["pinned"])
        self.assertEqual(snap["hwnd"], 0)

    def test_title_with_control_characters_is_cleaned_in_messages(self):
        s, _ = streamer(current=CLIENT)
        evil = win(31, "密\n会話\r\n[INFO] 偽のログ" + "x" * 300, "chat.exe", "C", 800, 600)
        ok, msg = self.call(s, 31, [CLIENT, evil])
        self.assertTrue(ok, msg)
        self.assertNotIn("\n", msg)
        self.assertLess(len(msg), 60)

    def test_resolve_audio_uses_the_window_being_captured(self):
        s, _ = streamer(current=CLIENT)
        s.settings = engine.Settings(source="window", window_hwnd=20)
        self.assertEqual(s._cur_hwnd(s.settings), 20)
        s._wincap.hwnd = 30                                            # 切り替えたあと
        self.assertEqual(s._cur_hwnd(s.settings), 30)
        s._wincap = None
        self.assertEqual(s._cur_hwnd(s.settings), 20)


class WindowRouteTests(ServerTestBase):
    def test_route_validates_and_forwards(self):
        calls = []
        self.streamer.switch_window = lambda hwnd: (calls.append(hwnd), (True, "切り替えました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/window", {"hwnd": 30})
        self.assertEqual((st, obj["ok"], obj["msg"]), (200, True, "切り替えました"))
        st, obj, _r, _h = self.req("POST", "/api/window", {"hwnd": 0})
        self.assertEqual(st, 200)
        self.assertEqual(calls, [30, 0])
        for bad in ({"hwnd": True}, {"hwnd": "30"}, {"hwnd": None}, {"hwnd": 1.5}, {"hwnd": [1]}, {}, {"hwnd": -1}, {"hwnd": 2 ** 80}):
            st, obj, _r, _h = self.req("POST", "/api/window", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(calls, [30, 0])

    def test_failure_is_409_with_the_reason(self):
        self.streamer.switch_window = lambda hwnd: (False, "見つかりません")
        st, obj, _r, _h = self.req("POST", "/api/window", {"hwnd": 5})
        self.assertEqual((st, obj["ok"], obj["error"]), (409, False, "見つかりません"))

    def test_requires_the_token(self):
        st, _o, _r, _h = self.req("POST", "/api/window", {"hwnd": 5}, token=False)
        self.assertIn(st, (401, 403))


if __name__ == "__main__":
    unittest.main()
