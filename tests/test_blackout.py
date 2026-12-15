"""見せたくないウィンドウの自動ブラックアウト(follow.matches_loose / Settings / Streamer._blackout_tick / POST /api/blackout)の、単体テスト + 敵対的テスト。
実際のウィンドウは使わない(実機は tests/blackout_real.py)。"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import follow  # noqa: E402
from tests.test_follow import CLIENT, GAME, streamer, win  # noqa: E402
from tests.test_live_monitor import make_streamer  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

VAULT = win(50, "1Password - ロック解除", "1password.exe", "Chrome_WidgetWin_1", 800, 600)
MAIL = win(51, "受信トレイ - Gmail - Brave", "brave.exe", "Chrome_WidgetWin_1", 1200, 800)
NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)
RULES = follow.clean_rules([{"exe": "1password.exe", "label": "1Password"}, {"title": "Gmail", "label": "メール"}], 24)


def clocked(s):
    """時刻を、手で進められるようにして、返す。"""
    clk = {"t": 1000.0}
    p = mock.patch.object(engine.time, "monotonic", lambda: clk["t"])
    p.start()
    return clk, p


class MatchTests(unittest.TestCase):
    def test_full_width_and_case_do_not_slip_through(self):
        rule = {"exe": "", "cls": "", "title": "Gmail"}
        self.assertTrue(follow.matches_loose(rule, win(1, "ＧＭＡＩＬ - 受信トレイ")))      # 全角
        self.assertTrue(follow.matches_loose(rule, win(1, "my gmail")))
        self.assertFalse(follow.matches_loose(rule, win(1, "メモ帳")))
        self.assertTrue(follow.matches_loose({"exe": "1PASSWORD.EXE"}, win(1, "x", "1password.exe")))
        self.assertFalse(follow.matches_loose({"exe": "1password.exe", "title": "ロック"}, win(1, "別", "1password.exe")))   # 指定したものは、すべて満たす

    def test_empty_or_hostile_rules_match_nothing(self):
        for rule in ({}, {"exe": "", "cls": "", "title": ""}, {"exe": None}, {"title": 5}, {"exe": []}):
            self.assertFalse(follow.matches_loose(rule, win(1, "なんでも", "any.exe")), rule)
        self.assertFalse(follow.matches_loose({"title": "x"}, {"title": None}))
        self.assertFalse(follow.matches_loose({"title": "x"}, {}))


class SettingsTests(unittest.TestCase):
    def test_defaults_and_types(self):
        s = engine.Settings()
        self.assertFalse(s.blackout)
        self.assertEqual(s.blackout_rules, [])
        self.assertFalse(engine.Settings.from_dict({"blackout": 1}).blackout)
        self.assertFalse(engine.Settings.from_dict({"blackout": "true"}).blackout)
        self.assertTrue(engine.Settings.from_dict({"blackout": True}).blackout)

    def test_rules_are_cleaned_and_limited(self):
        many = [{"title": f"t{i}"} for i in range(100)]
        s = engine.Settings.from_dict({"blackout_rules": many + ["x", None, {}, {"exe": "", "title": ""}]})
        self.assertEqual(len(s.blackout_rules), follow.BLACKOUT_MAX)
        self.assertEqual(engine.Settings.from_dict({"blackout_rules": "x"}).blackout_rules, [])
        self.assertEqual(engine.Settings.from_dict({"blackout_rules": [{"exe": "A.EXE"}]}).blackout_rules[0]["exe"], "a.exe")
        # 追従のルールの上限は、そのまま
        self.assertEqual(len(engine.Settings.from_dict({"window_rules": many}).window_rules), follow.MAX_RULES)

    def test_presets_are_valid_rules(self):
        for p in engine.BLACKOUT_PRESETS:
            cleaned = follow.clean_rules(p["rules"], 99)
            self.assertEqual(len(cleaned), len(p["rules"]))
            for r in cleaned:
                self.assertTrue(r["exe"].endswith(".exe"))


class WindowModeTests(unittest.TestCase):
    def setUp(self):
        self.clk, p = clocked(None)
        self.addCleanup(p.stop)

    def tick(self, s, wins):
        with mock.patch.object(engine, "list_window_infos", return_value=wins):
            s._blackout_tick()

    def stream(self, current, rules=RULES, on=True):
        s, _clk = streamer(current=current)
        s._blackout_on, s._blackout_rules = on, list(rules)
        s._log_fn = lambda m: s.__dict__.setdefault("_lines", []).append(m)
        return s

    def test_hides_when_the_captured_window_is_a_forbidden_one(self):
        s = self.stream(VAULT)
        s._wincap.hwnd = VAULT["hwnd"]
        self.tick(s, [VAULT, NOTE])
        self.assertTrue(s._hidden)
        self.assertTrue(s._auto_hidden)
        self.assertTrue(s._wincap.hold)
        self.assertEqual(s._wincap.calls[-1], ("idle",))
        v = s.snapshot()["blackout"]
        self.assertEqual((v["active"], v["label"]), (True, "1Password"))

    def test_other_windows_do_not_matter_in_window_mode(self):
        s = self.stream(NOTE)
        s._wincap.hwnd = NOTE["hwnd"]
        self.tick(s, [VAULT, MAIL, NOTE])                              # 映していないウィンドウは、映らない
        self.assertFalse(s._hidden)
        self.assertEqual(s._wincap.calls, [])

    def test_browser_tab_title_change_hides_in_time(self):
        s = self.stream(MAIL)
        s._wincap.hwnd = 77
        safe = win(77, "ニュース - Brave", "brave.exe", "Chrome_WidgetWin_1", 1200, 800)
        self.tick(s, [safe])
        self.assertFalse(s._hidden)
        self.tick(s, [win(77, "受信トレイ - Gmail - Brave", "brave.exe", "Chrome_WidgetWin_1", 1200, 800)])   # タブを、切り替えた
        self.assertTrue(s._hidden)

    def test_returns_after_the_clear_delay_only(self):
        s = self.stream(VAULT)
        s._wincap.hwnd = VAULT["hwnd"]
        self.tick(s, [VAULT])
        self.clk["t"] += engine.BLACKOUT_CLEAR_SEC - 0.5
        self.tick(s, [NOTE])                                           # 閉じた直後: まだ、戻さない(一瞬の切り替えで、点滅しない)
        self.assertTrue(s._hidden)
        self.tick(s, [VAULT])                                          # また、開いた: 時計が、やり直し
        self.clk["t"] += engine.BLACKOUT_CLEAR_SEC - 0.5
        self.tick(s, [NOTE])
        self.assertTrue(s._hidden)
        self.clk["t"] += 1.0
        self.tick(s, [NOTE])
        self.assertFalse(s._hidden)
        self.assertFalse(s._auto_hidden)
        self.assertFalse(s._wincap.hold)
        self.assertTrue(any("戻しました" in m for m in s._lines))

    def test_title_is_never_logged_or_shown(self):
        s = self.stream(MAIL)
        secret = win(77, "極秘の件名 - Gmail", "brave.exe", "C", 800, 600)
        s._wincap.hwnd = 77
        self.tick(s, [secret])
        text = " ".join(s._lines) + str(s.snapshot()["blackout"])
        self.assertNotIn("極秘", text)
        self.assertIn("タイトルで指定", text)                          # 一般の名前だけ(タイトルで指定したルールは、名前も、出さない)

    def test_manual_hide_is_left_alone(self):
        s = self.stream(NOTE)
        s._wincap.hwnd = NOTE["hwnd"]
        self.assertTrue(s.toggle_hide()[0])                            # 自分で隠した
        self.tick(s, [NOTE])
        self.clk["t"] += 10
        self.tick(s, [NOTE])
        self.assertTrue(s._hidden)                                     # 自動では、戻さない
        self.assertFalse(s._auto_hidden)

    def test_manual_unhide_refused_while_forbidden_window_is_open(self):
        s = self.stream(VAULT)
        s._wincap.hwnd = VAULT["hwnd"]
        self.tick(s, [VAULT])
        with mock.patch.object(engine, "list_window_infos", return_value=[VAULT]):
            ok, msg = s.toggle_hide()
        self.assertFalse(ok)
        self.assertIn("見せたくない", msg)
        self.assertTrue(s._hidden)
        with mock.patch.object(engine, "list_window_infos", return_value=[NOTE]):       # 閉じたら、手動でも、戻せる
            ok, msg = s.toggle_hide()
        self.assertTrue(ok, msg)

    def test_turning_it_off_returns_the_picture(self):
        s = self.stream(VAULT)
        s._wincap.hwnd = VAULT["hwnd"]
        self.tick(s, [VAULT])
        self.assertTrue(s._hidden)
        with mock.patch.object(engine, "list_window_infos", return_value=[VAULT]):
            s.set_blackout(False, RULES)
        self.assertFalse(s._hidden)
        self.assertFalse(s._auto_hidden)

    def test_adding_a_rule_live_hides_at_once(self):
        s = self.stream(NOTE, rules=[], on=False)
        s._wincap.hwnd = NOTE["hwnd"]
        with mock.patch.object(engine, "list_window_infos", return_value=[NOTE]):
            s.set_blackout(True, follow.clean_rules([{"exe": "notepad.exe", "label": "メモ帳"}], 24))
        self.assertTrue(s._hidden)
        self.assertEqual(s.snapshot()["blackout"]["rules"], 1)

    def test_enabled_without_rules_does_nothing(self):
        s = self.stream(VAULT, rules=[], on=True)
        s.set_blackout(True, [])
        self.assertFalse(s._blackout_on)
        s._wincap.hwnd = VAULT["hwnd"]
        self.tick(s, [VAULT])
        self.assertFalse(s._hidden)

    def test_no_capture_no_crash(self):
        s = engine.Streamer()
        s._blackout_on, s._blackout_rules = True, RULES
        s._blackout_tick()
        self.assertFalse(s._hidden)

    def test_follow_never_switches_to_a_forbidden_window(self):
        s = self.stream(CLIENT, rules=follow.clean_rules([{"title": "League of Legends (TM) Client"}], 24))
        # ゲームが、見せたくないウィンドウに、登録されている: 優先のルールに合っても、切り替えない
        s._follower.rules = follow.clean_rules(follow.LOL_RULES)
        s._wincap.calls.clear()
        with mock.patch.object(engine, "list_window_infos", return_value=[GAME, CLIENT]):
            for _ in range(5):
                s._follow_tick()
        self.assertNotIn(("retarget", GAME["hwnd"]), s._wincap.calls)

    def test_switch_window_refuses_a_forbidden_window(self):
        s = self.stream(CLIENT)
        s._blackout_rules = follow.clean_rules([{"exe": "notepad.exe"}], 24)
        with mock.patch.object(engine.Streamer, "_verify_capturing", return_value=True), \
                mock.patch.object(engine, "list_window_infos", return_value=[CLIENT, NOTE]):
            ok, msg = s.switch_window(NOTE["hwnd"])
        self.assertFalse(ok)
        self.assertIn("見せたくない", msg)
        self.assertEqual(s._wincap.calls, [])


class MonitorModeTests(unittest.TestCase):
    def setUp(self):
        self.clk, p = clocked(None)
        self.addCleanup(p.stop)

    def test_any_visible_forbidden_window_hides_the_screen(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, RULES
        s._live_monitor = 0
        with mock.patch.object(engine, "list_window_infos", return_value=[NOTE, VAULT]):
            s._blackout_tick()
        self.assertTrue(s._hidden)
        self.assertTrue(s._blackout_all)

    def test_unhide_restores_the_monitor_not_idle(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, RULES
        s._live_monitor, s._live_monitor_dim = 0, (2560, 1440)
        with mock.patch.object(engine, "list_window_infos", return_value=[VAULT]):
            s._blackout_tick()
        wc.calls.clear()
        self.clk["t"] += engine.BLACKOUT_CLEAR_SEC + 1
        with mock.patch.object(engine, "list_window_infos", return_value=[NOTE]), \
                mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), \
                mock.patch.object(engine, "find_ffmpeg", return_value="ffmpeg.exe"):
            s._blackout_tick()
        self.assertFalse(s._hidden)
        self.assertEqual(wc.calls[-1], ("monitor", 0, 2560, 1440))


class LoopTests(unittest.TestCase):
    def test_loop_survives_errors_and_stops_with_the_stream(self):
        s, _clk = streamer(current=CLIENT)
        s._gen = 7
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("x")
        s._blackout_on = True
        with mock.patch.object(engine, "BLACKOUT_POLL_SEC", 0.01), mock.patch.object(s, "_blackout_tick", boom):
            t = threading.Thread(target=s._blackout_loop, args=(7,))
            t.start()
            time.sleep(0.15)
            s.phase = "idle"
            t.join(2)
        self.assertFalse(t.is_alive())
        self.assertGreater(len(calls), 2)                              # 例外が出ても、続く

    def test_loop_exits_when_a_new_stream_starts(self):
        s, _clk = streamer(current=CLIENT)
        s._gen = 7
        with mock.patch.object(engine, "BLACKOUT_POLL_SEC", 0.01), mock.patch.object(s, "_blackout_tick", lambda: None):
            t = threading.Thread(target=s._blackout_loop, args=(7,))
            t.start()
            s._gen = 8
            t.join(2)
        self.assertFalse(t.is_alive())


class RouteTests(ServerTestBase):
    def test_validates_cleans_persists_and_forwards(self):
        calls = []
        self.streamer.set_blackout = lambda en, rules: calls.append((en, rules))
        st, obj, _r, _h = self.req("POST", "/api/blackout", {"enabled": True, "rules": [{"exe": "A.EXE", "label": "a"}, "x", {}, None]})
        self.assertEqual(st, 200)
        self.assertEqual(obj["rules"], [{"exe": "a.exe", "cls": "", "title": "", "label": "a"}])
        self.assertEqual(calls, [(True, obj["rules"])])
        self.assertTrue(self.app.settings.blackout)
        self.assertEqual(self.app.settings.blackout_rules, obj["rules"])

    def test_bad_input(self):
        self.streamer.set_blackout = lambda en, rules: self.fail("呼ばれない")
        for bad in ({}, {"enabled": 1, "rules": []}, {"enabled": True, "rules": "x"}, {"enabled": "yes", "rules": []},
                    {"enabled": True, "rules": [{"exe": "a"}] * 201}, {"enabled": True}, {"rules": []}):
            st, _o, _r, _h = self.req("POST", "/api/blackout", bad)
            self.assertEqual(st, 400, bad)

    def test_requires_token(self):
        st, _o, _r, _h = self.req("POST", "/api/blackout", {"enabled": False, "rules": []}, token=False)
        self.assertIn(st, (401, 403))

    def test_devices_lists_the_presets(self):
        st, obj, _r, _h = self.req("GET", "/api/devices")
        self.assertEqual(st, 200)
        self.assertTrue(obj["blackout_presets"])


if __name__ == "__main__":
    unittest.main()
