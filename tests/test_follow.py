"""ウィンドウの自動追従(follow.py と、engine の取り込みの取り替え)の単体テスト + 敵対的テスト。実際のウィンドウは使わない(実機は tests/follow_real.py)。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import follow  # noqa: E402


def win(hwnd, title, exe="game.exe", cls="C", w=1280, h=720):
    return {"hwnd": hwnd, "title": title, "exe": exe, "cls": cls, "w": w, "h": h}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


LOL = follow.clean_rules(follow.LOL_RULES)
GAME = win(10, "League of Legends (TM) Client", "league of legends.exe", "RiotWindowClass", 1920, 1080)
CLIENT = win(20, "League of Legends", "leagueclientux.exe", "RCLIENT", 1280, 720)


class RuleTests(unittest.TestCase):
    def test_clean_rules(self):
        r = follow.clean_rules([{"exe": "Game.EXE", "title": " T "}, {"exe": "", "title": ""}, "x", None, 5, {"title": "a"}])
        self.assertEqual([(x["exe"], x["title"]) for x in r], [("game.exe", "T"), ("", "a")])

    def test_limits_and_hostile_values(self):
        many = [{"title": f"t{i}"} for i in range(50)]
        self.assertEqual(len(follow.clean_rules(many)), follow.MAX_RULES)
        self.assertEqual(follow.clean_rules("x"), [])
        self.assertEqual(follow.clean_rules(None), [])
        r = follow.clean_rule({"exe": "a" * 500, "title": "b" * 500, "cls": "c" * 500, "label": "d" * 500})
        self.assertLessEqual(len(r["exe"]), 64)
        self.assertLessEqual(len(r["title"]), 120)
        r2 = follow.clean_rule({"title": "a‮b\x00c\nd"})
        self.assertEqual(r2["title"], "abc d")
        self.assertIsNone(follow.clean_rule({"exe": "​", "title": "\x00"}))
        self.assertIsNone(follow.clean_rule({"exe": 5, "title": ["x"]}))
        dup = follow.clean_rules([{"title": "a"}, {"title": "a"}])
        self.assertEqual(len(dup), 1)

    def test_matching(self):
        r = {"exe": "game.exe", "cls": "", "title": "Client", "label": ""}
        self.assertTrue(follow.matches(r, win(1, "My Client Window", "GAME.EXE")))
        self.assertFalse(follow.matches(r, win(1, "Other", "game.exe")))
        self.assertFalse(follow.matches(r, win(1, "My Client", "other.exe")))
        self.assertTrue(follow.matches({"exe": "", "cls": "rclient", "title": ""}, win(1, "x", cls="RCLIENT")))     # クラスは、大文字小文字を区別しない
        self.assertFalse(follow.matches({"exe": "", "cls": "", "title": ""}, win(1, "x")))                          # 空のルールは、何にも一致しない

    def test_lol_preset_separates_game_and_client(self):
        self.assertTrue(follow.matches(LOL[0], GAME))
        self.assertFalse(follow.matches(LOL[0], CLIENT))
        self.assertTrue(follow.matches(LOL[1], CLIENT))
        self.assertFalse(follow.matches(LOL[1], GAME))       # クライアントのルールが、ゲームに一致してしまわない(exe が違う)
        self.assertEqual(follow.rule_rank(LOL, GAME), 0)
        self.assertEqual(follow.rule_rank(LOL, CLIENT), 1)

    def test_best_window_prefers_the_current_then_the_big_one(self):
        r = {"exe": "a.exe", "cls": "", "title": "", "label": ""}
        small, big = win(1, "s", "a.exe", w=300, h=200), win(2, "b", "a.exe", w=1200, h=800)
        self.assertEqual(follow.best_for_rule(r, [small, big])["hwnd"], 2)
        self.assertEqual(follow.best_for_rule(r, [small, big], prefer_hwnd=1)["hwnd"], 1)
        self.assertEqual(follow.best_for_rule(r, [small, big], prefer_title="s")["hwnd"], 1)
        self.assertIsNone(follow.best_for_rule(r, []))

    def test_auto_rule_from_the_selected_window(self):
        r = follow.auto_rule(win(1, "Some Page - Browser", "brave.exe", "Chrome_WidgetWin_1"))
        self.assertEqual((r["exe"], r["cls"], r["title"]), ("brave.exe", "Chrome_WidgetWin_1", ""))   # タイトルは、変わるので、条件にしない


class FollowerTests(unittest.TestCase):
    def make(self, rules=None, current=None, **kw):
        clk = Clock()
        f = follow.Follower(LOL if rules is None else rules, now=clk, **kw)
        if current is not None:
            f.adopt(current)
        return f, clk

    def test_first_window_is_found_immediately(self):
        f, _ = self.make()
        self.assertEqual(f.update([]), ("wait", None))
        act, w = f.update([CLIENT])
        self.assertEqual((act, w["hwnd"]), ("switch", 20))

    def test_higher_priority_window_takes_over_after_a_short_confirmation(self):
        f, clk = self.make(current=CLIENT)
        self.assertEqual(f.update([CLIENT])[0], "keep")
        self.assertEqual(f.update([CLIENT, GAME])[0], "keep")                     # 現れた直後は、まだ、切り替えない
        clk.t += follow.UP_SEC - 0.1
        self.assertEqual(f.update([CLIENT, GAME])[0], "keep")
        clk.t += 0.2
        act, w = f.update([CLIENT, GAME])
        self.assertEqual((act, w["hwnd"]), ("switch", 10))
        clk.t += 10
        self.assertEqual(f.update([CLIENT, GAME])[0], "keep")                     # ゲームのまま(行ったり来たりしない)

    def test_a_flickering_higher_window_does_not_cause_switching(self):
        f, clk = self.make(current=CLIENT)
        for _ in range(10):
            f.update([CLIENT, GAME])
            clk.t += 0.5
            self.assertEqual(f.update([CLIENT])[0], "keep")                       # 消えたら、確認を、やり直す
            clk.t += 0.5
        self.assertEqual(f.current["hwnd"], 20)

    def test_game_closes_back_to_client_after_a_short_wait(self):
        f, clk = self.make(current=GAME)
        self.assertEqual(f.update([GAME, CLIENT])[0], "keep")
        self.assertEqual(f.update([CLIENT])[0], "keep")                           # 消えた直後は、待つ(作り直しの一瞬)
        clk.t += follow.SWITCH_SEC + 0.1
        act, w = f.update([CLIENT])
        self.assertEqual((act, w["hwnd"]), ("switch", 20))

    def test_both_gone_goes_idle_once_and_recovers(self):
        f, clk = self.make(current=GAME)
        f.update([])
        clk.t += follow.IDLE_SEC + 0.1
        self.assertEqual(f.update([]), ("idle", None))
        self.assertEqual(f.update([])[0], "wait")                                 # 「待機」を、何度も、出さない
        act, w = f.update([GAME])
        self.assertEqual((act, w["hwnd"]), ("switch", 10))

    def test_same_title_recreated_with_a_new_handle_is_found(self):
        f, clk = self.make(rules=[{"exe": "", "cls": "", "title": "Doc", "label": ""}], current=win(1, "Doc"))
        f.update([])
        clk.t += 0.6
        act, w = f.update([win(2, "Doc")])
        self.assertEqual((act, w["hwnd"]), ("switch", 2))

    def test_window_that_stops_matching_is_treated_as_gone(self):
        f, clk = self.make(rules=[{"exe": "", "cls": "", "title": "Doc", "label": ""}], current=win(1, "Doc"))
        f.update([win(1, "Renamed")])                                             # タイトルが変わって、ルールに合わなくなった
        clk.t += follow.IDLE_SEC + 0.1
        self.assertEqual(f.update([win(1, "Renamed")])[0], "idle")

    def test_current_hwnd_reused_by_another_program_is_not_followed(self):
        f, clk = self.make(rules=[{"exe": "a.exe", "cls": "", "title": "", "label": ""}], current=win(1, "A", "a.exe"))
        f.update([win(1, "B", "b.exe")])                                          # ハンドルが、別のプログラムに、使い回された
        clk.t += follow.IDLE_SEC + 0.1
        self.assertEqual(f.update([win(1, "B", "b.exe")])[0], "idle")

    def test_empty_rules_never_match(self):
        f, _ = self.make(rules=[])
        self.assertEqual(f.update([GAME, CLIENT]), ("wait", None))

    def test_hostile_window_lists(self):
        f, clk = self.make()
        weird = [{"hwnd": 1}, {"hwnd": 2, "title": None, "exe": None, "cls": None, "w": None, "h": None}, {}, win(3, "x" * 100000)]
        f.update(weird)
        clk.t += 1
        f.update(weird)

    def test_state_machine_never_returns_a_window_that_is_not_in_the_list(self):
        import random
        rnd = random.Random(7)
        pool = [GAME, CLIENT, win(30, "Other", "other.exe")]
        f, clk = self.make()
        for _ in range(500):
            wins = [w for w in pool if rnd.random() < 0.5]
            clk.t += rnd.choice([0.1, 0.5, 1.0, 2.0])
            act, w = f.update(wins)
            if act == "switch":
                self.assertIn(w["hwnd"], [x["hwnd"] for x in wins])
                self.assertIsNotNone(follow.rule_rank(LOL, w))


class FitTests(unittest.TestCase):
    def test_same_aspect_fills_the_frame(self):
        self.assertEqual(engine.fit_into(1280, 720, 1920, 1080), (1920, 1080, 0, 0))
        self.assertEqual(engine.fit_into(2560, 1392, 1986, 1080), (1986, 1080, 0, 0))       # 誤差 2 ピクセル以内は、引き伸ばし

    def test_different_aspect_is_letterboxed_and_centered(self):
        fw, fh, x, y = engine.fit_into(800, 600, 1920, 1080)
        self.assertEqual((fw, fh), (1440, 1080))
        self.assertEqual((x, y), (240, 0))
        fw, fh, x, y = engine.fit_into(500, 1000, 1920, 1080)
        self.assertEqual((fw, fh, y), (540, 1080, 0))
        self.assertEqual(x, 690)
        fw, fh, x, y = engine.fit_into(1920, 400, 1920, 1080)
        self.assertEqual((fw, fh, x), (1920, 400, 0))
        self.assertEqual(y, 340)

    def test_always_even_and_inside_the_frame(self):
        import itertools
        for (iw, ih), (w, h) in itertools.product([(1, 1), (17, 301), (999, 333), (4000, 100), (123, 4567), (1920, 1080), (0, 5)], [(1920, 1080), (1280, 720), (640, 360)]):
            fw, fh, x, y = engine.fit_into(iw, ih, w, h)
            self.assertTrue(fw % 2 == 0 and fh % 2 == 0 and x % 2 == 0 and y % 2 == 0, (iw, ih, w, h, fw, fh, x, y))
            self.assertTrue(0 <= x and x + fw <= w and 0 <= y and y + fh <= h, (iw, ih, w, h, fw, fh, x, y))

    def test_capture_command_pads_only_when_needed(self):
        wc = engine.WindowCapture.__new__(engine.WindowCapture)
        wc.ffmpeg, wc.hwnd, wc.fps, wc.in_w, wc.in_h, wc.w, wc.h = "ffmpeg", 77, 30, 800, 600, 1920, 1080
        g = wc.capture_args()[wc.capture_args().index("-i") + 1]
        self.assertIn("width=1440:height=1080", g)                 # 枠に収める大きさ(GPU で)
        self.assertIn("pad=1920:1080:240:0:color=black", g)
        wc.in_w, wc.in_h = 1920, 1080
        g = wc.capture_args()[wc.capture_args().index("-i") + 1]
        self.assertNotIn("pad=", g)


class SettingsRuleTests(unittest.TestCase):
    def test_defaults_and_cleaning(self):
        s = engine.Settings()
        self.assertTrue(s.window_follow)
        self.assertEqual(s.window_rules, [])
        s2 = engine.Settings.from_dict({"window_rules": [{"exe": "A.exe", "title": "x"}, "bad"], "window_follow": False})
        self.assertEqual(s2.window_rules[0]["exe"], "a.exe")
        self.assertFalse(s2.window_follow)
        for bad in ("x", 5, {"a": 1}, None):
            self.assertEqual(engine.Settings.from_dict({"window_rules": bad}).window_rules, [])
        self.assertTrue(engine.Settings.from_dict({"window_follow": "no"}).window_follow)       # 真偽以外は、既定値(オン)

    def test_rules_are_not_shared_between_instances(self):
        a, b = engine.Settings(), engine.Settings()
        a.window_rules.append({"exe": "x"})
        self.assertEqual(b.window_rules, [])


class FakeCapture:
    def __init__(self):
        self.hwnd = 0
        self.in_w = self.in_h = 100
        self.w = self.h = 100
        self.calls = []
        self.capturing = True
        self.restarts = 0
        self.follow = True
        self.hold = False
        self.monitor = -1

    def retarget(self, hwnd):
        self.calls.append(("retarget", hwnd))
        self.hwnd = hwnd

    def show_idle(self):
        self.calls.append(("idle",))
        self.hwnd = 0

    @property
    def alive(self):
        return True


def streamer(rules=LOL, current=None):
    s = engine.Streamer()
    s.phase = "live"
    s.settings = engine.Settings(source="window", window_rules=rules)
    clk = Clock()
    s._follower = follow.Follower(rules, now=clk)
    s._follower.adopt(current)
    s._wincap = FakeCapture()
    s._wincap.hwnd = (current or {}).get("hwnd", 0)
    return s, clk


class StreamerFollowTests(unittest.TestCase):
    def tick(self, s, wins):
        with mock.patch.object(engine, "list_window_infos", return_value=wins):
            s._follow_tick()

    def test_switches_logs_and_clears_the_waiting_warning(self):
        s, clk = streamer(current=None)
        s.warnings["follow"] = "x"
        self.tick(s, [CLIENT])
        self.assertEqual(s._wincap.calls, [("retarget", 20)])
        self.assertNotIn("follow", s.warnings)
        self.assertEqual(s.snapshot()["follow"], {"title": "League of Legends", "exe": "leagueclientux.exe", "waiting": False, "pinned": False, "hwnd": 20, "monitor": None, "auto_ok": True})

    def test_idle_when_everything_is_gone_and_warns(self):
        s, clk = streamer(current=GAME)
        self.tick(s, [])
        clk.t += follow.IDLE_SEC + 0.1
        self.tick(s, [])
        self.assertIn(("idle",), s._wincap.calls)
        self.assertIn("待っています", s.warnings["follow"])
        self.assertTrue(s.snapshot()["follow"]["waiting"])

    def test_does_not_restart_the_capture_of_a_window_that_is_gone(self):
        s, clk = streamer(current=GAME)
        s._wincap.capturing = False
        self.tick(s, [])                                               # 消えた直後(待つ間)。取り込みを、やり直さない
        self.assertEqual(s._wincap.calls, [])

    def test_restarts_a_dead_capture_of_a_present_window_and_gives_up_after_repeats(self):
        s, clk = streamer(current=GAME)
        s._wincap.capturing = False
        for _ in range(engine.FOLLOW_MAX_RESTARTS + 2):
            self.tick(s, [GAME])
        kinds = [c[0] for c in s._wincap.calls]
        self.assertIn("idle", kinds)                                    # 取り込めないウィンドウは、あきらめて、待機に戻す
        self.assertIn("取り込めません", s.warnings["follow"])
        self.assertIn(GAME["hwnd"], s._blocked)
        n = len(s._wincap.calls)
        self.tick(s, [GAME])                                            # 候補から、外れている間は、また始めない
        self.assertEqual(len(s._wincap.calls), n)

    def test_retarget_failure_blocks_the_window_briefly(self):
        s, clk = streamer(current=None)

        def boom(hwnd):
            raise RuntimeError("too small")
        s._wincap.retarget = boom
        self.tick(s, [CLIENT])
        self.assertIn(20, s._blocked)

    def test_resize_triggers_a_refit_only_when_large_and_lasting(self):
        s, clk = streamer(current=CLIENT)
        s._wincap.in_w, s._wincap.in_h = 1280, 720
        same = dict(CLIENT, w=1290, h=725)
        self.tick(s, [same])
        self.assertEqual(s._wincap.calls, [])
        big = dict(CLIENT, w=500, h=700)
        self.tick(s, [big])
        self.assertEqual(s._wincap.calls, [])                           # 1 回目は、確認だけ
        import time as _t
        with mock.patch.object(engine.time, "monotonic", return_value=_t.monotonic() + 3):
            self.tick(s, [big])
        self.assertEqual(s._wincap.calls, [("retarget", 20)])

    def test_follow_errors_do_not_stop_the_watch_loop(self):
        src = (Path(engine.__file__)).read_text(encoding="utf-8")
        i = src.index("self._follow_tick()")
        self.assertIn("try:", src[i - 60:i])
        self.assertIn("except Exception", src[i:i + 120])

    def test_follow_without_follower_does_nothing(self):
        s = engine.Streamer()
        s._follow_tick()


class FollowAudioTests(unittest.TestCase):
    def setUp(self):
        self._o = engine.app_audio_supported
        engine.app_audio_supported = lambda: True

    def tearDown(self):
        engine.app_audio_supported = self._o

    def test_audio_follows_the_window_app_and_stays_auto(self):
        s, _ = streamer(current=CLIENT)
        s._follow_audio_auto = True
        s._follow_exe = "leagueclientux.exe"
        s.settings = engine.Settings(source="window", audio_device=engine.AUTO_AUDIO)
        calls = []
        s.change_audio = lambda dev, **kw: (calls.append(dev), s.__setattr__("settings", engine.replace(s.settings, audio_device=dev)), (True, ""))[2]
        s._follow_audio(GAME)
        self.assertEqual(calls, ["app:league of legends.exe"])
        self.assertEqual(s.settings.audio_device, engine.AUTO_AUDIO)           # 「自動」のまま(次に替わったときも、追従する)
        self.assertEqual(s._follow_exe, "league of legends.exe")
        s._follow_audio(GAME)
        self.assertEqual(len(calls), 1)                                        # 同じアプリなら、切り替えない

    def test_no_audio_switch_when_not_auto(self):
        s, _ = streamer(current=CLIENT)
        s._follow_audio_auto = False
        s.change_audio = lambda dev, **kw: (_ for _ in ()).throw(AssertionError("切り替えてはいけない"))
        s._follow_audio(GAME)

    def test_host_processes_are_not_captured(self):
        s, _ = streamer(current=CLIENT)
        s._follow_audio_auto = True
        s.change_audio = lambda dev, **kw: (_ for _ in ()).throw(AssertionError("切り替えてはいけない"))
        s._follow_audio(win(5, "x", "explorer.exe"))

    def test_failed_switch_keeps_the_old_app_and_auto(self):
        s, _ = streamer(current=CLIENT)
        s._follow_audio_auto = True
        s._follow_exe = "a.exe"
        s.settings = engine.Settings(source="window", audio_device=engine.AUTO_AUDIO)
        s.change_audio = lambda dev, **kw: (False, "no")
        s._follow_audio(GAME)
        self.assertEqual(s._follow_exe, "a.exe")
        self.assertEqual(s.settings.audio_device, engine.AUTO_AUDIO)

    def test_start_without_a_window_waits_in_silence_not_pc_audio(self):
        st = engine.Streamer()
        s = engine.Settings(source="window", window_hwnd=0, window_follow=True, window_rules=LOL, audio_device=engine.AUTO_AUDIO)
        s2, info = st._resolve_audio(s, "ffmpeg")
        self.assertEqual(s2.audio_device, engine.SILENCE_AUDIO)
        self.assertTrue(info.get("silence"))
        self.assertTrue(st._follow_audio_auto)


if __name__ == "__main__":
    unittest.main()
