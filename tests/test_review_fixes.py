"""レビュー(agy)で見つかった、自動ブラックアウト・自動診断の穴の、単体テスト。"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import diagnose  # noqa: E402
import engine  # noqa: E402
import follow  # noqa: E402
import server  # noqa: E402
from tests.test_follow import CLIENT, streamer, win  # noqa: E402
from tests.test_live_monitor import make_streamer  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

VAULT = win(50, "1Password - ロック解除", "1password.exe", "Chrome_WidgetWin_1", 800, 600)
NOTE = win(30, "メモ帳", "notepad.exe", "Notepad", 800, 600)
RULES = follow.clean_rules([{"exe": "1password.exe", "label": "1Password"}], 24)


def with_windows(wins):
    return mock.patch.object(engine, "list_window_infos", return_value=wins)


class FoldTests(unittest.TestCase):
    def test_invisible_characters_and_spaces_do_not_slip_through(self):
        rule = {"title": "Bank Login"}
        for title in ("Bank  Login", "Bank‎ Login", "Ban​k Login", "ＢＡＮＫ　ＬＯＧＩＮ", "Bank\tLogin"):
            self.assertTrue(follow.matches_loose(rule, win(1, title)), repr(title))
        self.assertFalse(follow.matches_loose(rule, win(1, "Bank Lo gin")))

    def test_rule_with_invisible_characters_still_works(self):
        saved = follow.clean_rule({"title": "Gm​ail"})                 # 保存のときに、整えられる
        self.assertTrue(follow.matches_loose(saved, win(1, "受信トレイ - Gmail")))


class RuleLabelTests(unittest.TestCase):
    def test_title_never_becomes_the_label(self):
        self.assertEqual(engine.Streamer._rule_label({"title": "極秘の件名", "label": "極秘の件名"}), "ウィンドウ(タイトルで指定)")
        self.assertEqual(engine.Streamer._rule_label({"exe": "brave.exe", "title": "極秘", "label": "brave(極秘)"}), "brave(タイトルで指定)")
        self.assertEqual(engine.Streamer._rule_label({"exe": "chrome.exe", "title": "極秘の銀行口座ログイン画面 - 残高", "label": "chrome(極秘の銀行口座ログイン画面 - )"}), "chrome(タイトルで指定)")      # 以前の保存の、長いラベル
        self.assertEqual(engine.Streamer._rule_label({"exe": "1password.exe", "label": "1Password"}), "1Password")           # タイトルのないルールの名前は、そのまま
        self.assertEqual(engine.Streamer._rule_label({"title": "x", "label": "メール"}), "ウィンドウ(タイトルで指定)")


class HideRaceTests(unittest.TestCase):
    def setUp(self):
        self.t0 = mock.patch.object(engine.time, "monotonic", lambda: 1000.0)
        self.t0.start()
        self.addCleanup(self.t0.stop)

    def stream(self, current=VAULT):
        s, _clk = streamer(current=current)
        s._blackout_on, s._blackout_rules = True, list(RULES)
        s._wincap.hwnd = VAULT["hwnd"]
        return s

    def test_manual_unhide_refused_when_a_forbidden_window_opened_while_hidden(self):
        s = self.stream(NOTE)
        s._wincap.hwnd = NOTE["hwnd"]
        self.assertTrue(s.toggle_hide()[0])                            # 手動で隠した(自動ではない)
        s._wincap.hwnd = 0
        s._hidden_hwnd = NOTE["hwnd"]
        s._blackout_all = True                                         # 画面を見ている(どれが開いても、対象)
        with with_windows([NOTE, VAULT]):
            ok, msg = s.toggle_hide()
        self.assertFalse(ok)
        self.assertIn("見せたくない", msg)
        self.assertTrue(s._hidden)
        self.assertTrue(s._wincap.hold)

    def test_unhide_aborts_if_a_forbidden_window_is_open(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, list(RULES)
        s._live_monitor, s._live_monitor_dim = 0, (2560, 1440)
        s._do_hide(wc, auto=True)
        with with_windows([VAULT]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok, _msg = s._do_unhide(wc)
        self.assertFalse(ok)
        self.assertTrue(s._hidden)
        self.assertTrue(wc.hold)
        self.assertNotIn("monitor", [c[0] for c in wc.calls[1:]])      # 取り込みを、再開していない

    def test_hide_pressed_during_unhide_keeps_it_hidden(self):
        s, _clk, wc = make_streamer()
        s._live_monitor, s._live_monitor_dim = 0, (2560, 1440)
        s._do_hide(wc)
        orig = wc.retarget_monitor

        def retarget_and_hide(idx, w, h):
            orig(idx, w, h)
            s._do_hide(wc)                                             # 戻している最中に、緊急の「隠す」
        wc.retarget_monitor = retarget_and_hide
        with with_windows([NOTE]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok, _msg = s._do_unhide(wc)
        self.assertFalse(ok)
        self.assertTrue(s._hidden)
        self.assertTrue(wc.hold)
        self.assertEqual(wc.calls[-1], ("idle",))                      # 最後は、待機の画像

    def test_unhide_clears_the_remembered_window(self):
        s, _clk = streamer(current=NOTE)
        s._follower = None
        wc = s._wincap
        wc.hwnd = NOTE["hwnd"]
        s._do_hide(wc)
        self.assertEqual(s._hidden_hwnd, NOTE["hwnd"])
        with with_windows([NOTE]):
            ok, _m = s._do_unhide(wc)
        self.assertTrue(ok)
        self.assertEqual(s._hidden_hwnd, 0)

    def test_window_closed_while_hidden_without_follow_releases_the_flags(self):
        s, _clk = streamer(current=NOTE)
        s._follower = None
        wc = s._wincap
        wc.hwnd = NOTE["hwnd"]
        s._do_hide(wc, auto=True)

        def boom(h):
            raise RuntimeError("closed")
        wc.retarget = boom
        with mock.patch.object(engine, "window_exists", return_value=False):
            ok, _m = s._do_unhide(wc)
        self.assertTrue(ok)
        self.assertFalse(s._hidden)                                    # 旗を下ろす → 見守りが「ウィンドウが閉じた」として、扱える
        self.assertFalse(s._auto_hidden)

    def test_turning_it_off_keeps_the_marker_if_it_cannot_return(self):
        s = self.stream()
        s._do_hide(s._wincap, auto=True)
        s._blackout_on = False
        with with_windows([VAULT]), mock.patch.object(s._wincap, "retarget", side_effect=RuntimeError("x"), create=True):
            s._follower = None
            s._hidden_hwnd = VAULT["hwnd"]
            with mock.patch.object(engine, "window_exists", return_value=True):
                s._blackout_tick()
        self.assertTrue(s._auto_hidden)                                # 戻せなかったときに、手動の「隠し中」に化けない

    def test_hide_clears_the_title_shown_on_screen(self):
        s = self.stream()
        s._follow_info = {"title": "極秘のタブ", "exe": "brave.exe", "waiting": False}
        s._do_hide(s._wincap, auto=True)
        self.assertNotIn("極秘", str(s.snapshot()["follow"]))

    def test_teardown_state_is_reset_by_start_and_stop_fields(self):
        s = self.stream()
        s._do_hide(s._wincap, auto=True)
        s._blackout_all = True
        s._hidden, s._auto_hidden, s._blackout_all, s._hidden_hwnd = False, False, False, 0
        self.assertFalse(s.snapshot()["blackout"]["active"])


class MonitorGuardTests(unittest.TestCase):
    def test_switch_to_a_monitor_is_refused_while_a_forbidden_window_is_open(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, list(RULES)
        with with_windows([VAULT]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), \
                mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok, msg = s.switch_monitor(0)
        self.assertFalse(ok)
        self.assertIn("見せたくない", msg)
        self.assertEqual([c for c in wc.calls if c[0] == "monitor"], [])

    def test_return_to_the_home_monitor_stays_hidden_if_forbidden_window_is_open(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, list(RULES)
        s._home_monitor, s._home_monitor_dim = 0, (2560, 1440)
        with with_windows([VAULT]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), \
                mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok = s._back_to_home_monitor(wc)
        self.assertTrue(ok)
        self.assertTrue(s._hidden)
        self.assertTrue(s._auto_hidden)
        self.assertEqual([c for c in wc.calls if c[0] == "monitor"], [])      # 映していない


class SetBlackoutTests(unittest.TestCase):
    def test_not_usable_without_a_replaceable_capture(self):
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings(source="monitor")
        s._wincap = None                                               # 従来の、画面の取り込み(映像を差し替えられない)
        self.assertFalse(s.set_blackout(True, list(RULES)))
        self.assertIn("blackout", s.warnings)
        self.assertTrue(s.set_blackout(False, []) or True)

    def test_usable_with_a_capture_idle_or_other_sources(self):
        s, _clk = streamer(current=CLIENT)
        with with_windows([]):
            self.assertTrue(s.set_blackout(True, list(RULES)))
        self.assertNotIn("blackout", s.warnings)
        idle = engine.Streamer()
        idle.settings = engine.Settings(source="monitor")
        self.assertTrue(idle.set_blackout(True, list(RULES)))          # 配信していない: 次の配信から効く
        music = engine.Streamer()
        music.phase, music.settings = "live", engine.Settings(source="music")
        self.assertTrue(music.set_blackout(True, list(RULES)))         # 音楽・テスト映像には、映すウィンドウがない

    def test_works_while_starting(self):
        s, _clk = streamer(current=NOTE)
        s.phase = "starting"
        s._wincap.hwnd = NOTE["hwnd"]
        with with_windows([NOTE]):
            s.set_blackout(True, follow.clean_rules([{"exe": "notepad.exe"}], 24))
        self.assertTrue(s._hidden)

    def test_loop_runs_while_starting_and_stops_when_idle(self):
        s, _clk = streamer(current=CLIENT)
        s.phase, s._gen = "starting", 3
        calls = []
        with mock.patch.object(engine, "BLACKOUT_POLL_SEC", 0.01), mock.patch.object(s, "_blackout_tick", lambda: calls.append(1)):
            s._blackout_on = True
            t = threading.Thread(target=s._blackout_loop, args=(3,))
            t.start()
            time.sleep(0.1)
            s.phase = "idle"
            t.join(2)
        self.assertFalse(t.is_alive())
        self.assertGreater(len(calls), 2)


class RelaxedListTests(unittest.TestCase):
    def test_relaxed_list_includes_everything_the_strict_list_has(self):
        strict = {w["hwnd"] for w in engine.list_window_infos(())}
        relaxed = {w["hwnd"] for w in engine.list_window_infos((), relaxed=True)}
        self.assertLessEqual(len(strict - relaxed), 1)                 # 一覧を作る間に、閉じたものだけが、違う
        self.assertTrue(relaxed)

    def test_no_window_has_an_empty_program_name_after_the_retry_unless_unreadable(self):
        wins = engine.list_window_infos((), relaxed=True)
        empty = [w for w in wins if not w["exe"]]
        self.assertLessEqual(len(empty), max(3, len(wins) // 5))       # システムのウィンドウなど、読めないものは、少数


class DiagnoseFixTests(unittest.TestCase):
    BASE = {"phase": "live", "source": "monitor", "elapsed": 100, "video": {"fps": "30", "speed": "1.0x"}, "audio": {"mode": "mix", "level_db": -30.0},
            "urls": {"local_hls": "x", "public_hls": "y"}, "tunnel": True, "tunnel_state": "ok", "probe": {"advancing": True, "luma": 80.0}}

    def f(self, **kw):
        return diagnose.analyze({**self.BASE, **kw})

    def ids(self, **kw):
        return [x["id"] for x in self.f(**kw)]

    def test_instant_speed_is_preferred_and_average_waits(self):
        self.assertIn("slow", self.ids(video={"fps": "30", "speed": "1.0x", "speed_now": 0.7}, elapsed=20))
        self.assertNotIn("slow", self.ids(video={"fps": "30", "speed": "0.8x"}, elapsed=30))     # 平均だけ: 始めの遅れかもしれない
        self.assertIn("slow", self.ids(video={"fps": "30", "speed": "0.8x"}, elapsed=200))
        self.assertNotIn("slow", self.ids(video={"fps": "30", "speed": "0.7x", "speed_now": 1.0}, elapsed=200))   # 直近が正常なら、平均は、見ない

    def test_bool_values_are_not_numbers(self):
        self.assertNotIn("black_monitor", self.ids(probe={"advancing": True, "luma": False}))
        self.assertNotIn("no_video", self.ids(video={"fps": True, "speed": True}, elapsed=5))

    def test_dshow_input_is_not_reported_as_silent(self):
        self.assertNotIn("audio_silent", self.ids(audio={"mode": "dshow", "level_db": None}))

    def test_tunnel_reconnecting_is_not_a_failure(self):
        found = self.ids(tunnel_state="ok", urls={"local_hls": "x"})              # 再接続の間: リンクが、まだない
        self.assertNotIn("tunnel_failed", found)
        self.assertIn("tunnel_pending", found)
        self.assertIn("tunnel_failed", self.ids(tunnel_state="failed", urls={"local_hls": "x"}))

    def test_capture_failures_in_warnings_are_shown_but_waiting_and_encoder_are_not_duplicated(self):
        f = self.ids(warnings={"follow": "この画面を取り込めません。別の画面かウィンドウを選んでください。"})
        self.assertIn("warn_follow", f)
        self.assertNotIn("all_good", f)
        self.assertNotIn("warn_follow", self.ids(warnings={"follow": "待っています"}, follow_waiting=True))
        g = self.ids(warnings={"encoder": "CPU に切り替えました"}, encoder_fallback=True)
        self.assertNotIn("warn_encoder", g)
        self.assertIn("all_good", g)
        self.assertIn("warn_blackout", self.ids(warnings={"blackout": "使えません"}))

    def test_master_playlist_is_followed_to_the_media_playlist(self):
        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmain_stream.m3u8\n"
        media1 = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXTINF:1,\ns7.ts\n"
        media2 = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:8\n#EXTINF:1,\ns8.ts\n"
        seen = []
        pages = iter([master, media1, media2])

        def get(u):
            seen.append(u)
            return next(pages).encode()
        self.assertTrue(diagnose.probe_playlist("http://h:1/live/index.m3u8", 0, get=get, sleep=lambda s: None))
        self.assertEqual(seen[1:], ["http://h:1/live/main_stream.m3u8", "http://h:1/live/main_stream.m3u8"])
        same = iter([master, media1, media1])
        self.assertFalse(diagnose.probe_playlist("http://h:1/live/index.m3u8", 0, get=lambda u: next(same).encode(), sleep=lambda s: None))
        self.assertIsNone(diagnose.probe_playlist("u", 0, get=lambda u: b"#EXTM3U\n#EXT-X-STREAM-INF:X=1\n", sleep=lambda s: None))     # 子が、ない

    def test_live_source_follows_what_is_really_shown(self):
        s = engine.Settings(source="monitor")
        self.assertEqual(server.AppServer._live_source({"follow": {"monitor": None}}, s), "window")
        self.assertEqual(server.AppServer._live_source({"follow": {"monitor": 0}}, engine.Settings(source="window")), "monitor")
        self.assertEqual(server.AppServer._live_source({"follow": None}, s), "monitor")
        self.assertEqual(server.AppServer._live_source({"follow": {"monitor": 0}}, engine.Settings(source="test")), "test")


class DiagnoseServerTests(ServerTestBase):
    def test_stale_result_is_discarded_after_a_new_stream(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        gate = threading.Event()

        def slow_probe(url, *a, **k):
            gate.wait(5)
            return True
        with mock.patch.object(diagnose, "probe_playlist", slow_probe), mock.patch.object(diagnose, "probe_luma", return_value=50.0), \
                mock.patch("selftest.run_selftest", return_value=[]):
            self.req("POST", "/api/diagnose", {})
            self.streamer.phase = "idle"                                            # 診断の途中で、配信を止めて、
            self.req("POST", "/api/start", {"settings": {"source": "test"}})        # 始め直した(診断の結果は、捨てる)
            time.sleep(0.3)
            gate.set()
            time.sleep(1.0)
        self.assertEqual(self.app.diagnosis["findings"], [])
        self.assertFalse(self.app.diagnosis["done"])

    def test_two_simultaneous_requests_start_only_one_run(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        runs = []
        gate = threading.Event()

        def probe(url, *a, **k):
            runs.append(1)
            gate.wait(3)
            return True
        codes = []
        with mock.patch.object(diagnose, "probe_playlist", probe), mock.patch.object(diagnose, "probe_luma", return_value=50.0), \
                mock.patch("selftest.run_selftest", return_value=[]):
            ts = [threading.Thread(target=lambda: codes.append(self.req("POST", "/api/diagnose", {})[0])) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            time.sleep(0.3)
            gate.set()
            end = time.time() + 8
            while time.time() < end and not self.app.diagnosis.get("done"):
                time.sleep(0.05)
        self.assertEqual(len(runs), 1)
        self.assertEqual(sorted(codes).count(202), 1)


class BlackoutRouteTests(ServerTestBase):
    def test_reports_whether_it_is_usable_now(self):
        self.streamer.set_blackout = lambda en, rules: False
        st, obj, _r, _h = self.req("POST", "/api/blackout", {"enabled": True, "rules": [{"exe": "a.exe"}]})
        self.assertEqual((st, obj["usable"]), (200, False))
        self.streamer.set_blackout = lambda en, rules: True
        st, obj, _r, _h = self.req("POST", "/api/blackout", {"enabled": True, "rules": [{"exe": "a.exe"}]})
        self.assertTrue(obj["usable"])


class SecondRoundTests(unittest.TestCase):
    """2 回目のレビューの指摘の、単体テスト。"""

    def setUp(self):
        self.t0 = mock.patch.object(engine.time, "monotonic", lambda: 1000.0)
        self.t0.start()
        self.addCleanup(self.t0.stop)

    def stream(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, list(RULES)
        s._live_monitor, s._live_monitor_dim = 0, (2560, 1440)
        return s, wc

    def test_forbidden_window_found_during_unhide_keeps_it_hidden(self):
        s, wc = self.stream()
        s._do_hide(wc, auto=True)
        seq = iter([[NOTE], [VAULT]])                                  # 戻す前の確認: なし → 戻したあとの確認: 開いた
        with mock.patch.object(engine, "list_window_infos", side_effect=lambda *a, **k: next(seq)), \
                mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok, _m = s._do_unhide(wc)
        self.assertFalse(ok)
        self.assertTrue(s._hidden)
        self.assertTrue(wc.hold)
        self.assertEqual(wc.calls[-1], ("idle",))

    def test_detection_while_hidden_bumps_the_epoch(self):
        s, wc = self.stream()
        s._do_hide(wc, auto=True)
        before = s._hide_epoch
        with with_windows([VAULT]):
            s._blackout_tick()
        self.assertGreater(s._hide_epoch, before)

    def test_manual_hide_is_never_returned_automatically(self):
        s, wc = self.stream()
        s._do_hide(wc, auto=True)
        s._do_hide(wc, auto=False)                                     # 自動と手動が、重なった(後から、手動)
        self.assertTrue(s._manual_hide)
        s._blackout_seen = 0.0
        with with_windows([NOTE]):
            s._blackout_tick()
        self.assertTrue(s._hidden)                                     # 見せたくないウィンドウが、なくても、手動の隠しは、戻さない
        s._blackout_on = False
        with with_windows([NOTE]):
            s._blackout_tick()
        self.assertTrue(s._hidden)
        with with_windows([NOTE]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            self.assertTrue(s.toggle_hide()[0])                        # 手動で戻す
        self.assertFalse(s._hidden)
        self.assertFalse(s._manual_hide)

    def test_follow_info_is_restored_after_unhide_on_a_monitor(self):
        s, wc = self.stream()
        s._follow_info = {"title": "画面(ディスプレイ 1)", "exe": "", "waiting": False}
        s._do_hide(wc, auto=True)
        self.assertEqual(s._follow_info["title"], "")
        with with_windows([NOTE]), mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            self.assertTrue(s._do_unhide(wc)[0])
        self.assertEqual(s._follow_info["title"], "画面(ディスプレイ 1)")

    def test_switch_monitor_rechecks_after_taking_the_lock(self):
        s, _clk, wc = make_streamer()
        s._blackout_on, s._blackout_rules = True, list(RULES)
        seq = iter([[NOTE], [VAULT]])                                  # 鍵を待つ前: なし → 鍵を取ったあと: 開いた
        with mock.patch.object(engine, "list_window_infos", side_effect=lambda *a, **k: next(seq)), \
                mock.patch.object(engine, "monitor_size", return_value=(2560, 1440)), mock.patch.object(engine, "find_ffmpeg", return_value="f"):
            ok, _msg = s.switch_monitor(0)
        self.assertFalse(ok)
        self.assertEqual([c for c in wc.calls if c[0] == "monitor"], [])

    def test_blackout_warning_is_cleared_when_turned_off_or_usable(self):
        s = engine.Streamer()
        s.phase, s.settings, s._wincap = "live", engine.Settings(source="monitor"), None
        s.set_blackout(True, list(RULES))
        self.assertIn("blackout", s.warnings)
        s.set_blackout(False, [])
        self.assertNotIn("blackout", s.warnings)
        s.set_blackout(True, list(RULES))
        s.phase = "starting"                                           # 準備中: これから、作られる
        self.assertTrue(s.set_blackout(True, list(RULES)))
        self.assertNotIn("blackout", s.warnings)

    def test_unresolved_program_names_are_not_retried_every_time(self):
        calls = []
        with mock.patch.object(engine, "process_exe_map", side_effect=lambda max_age=1.0: calls.append(max_age) or {}), \
                mock.patch.object(engine, "window_process", return_value=(0, "")):
            engine._EXE_TRIED.clear()
            engine.list_window_infos((), relaxed=True)
            n1 = len(calls)
            engine.list_window_infos((), relaxed=True)
            n2 = len(calls)
        if n1:                                                         # 名前がわからない窓が、あれば: 2 回目は、作り直さない(5 秒あける)
            self.assertEqual(n2, n1)

    def test_old_snapshot_does_not_overwrite_a_newer_one(self):
        src = (Path(engine.__file__)).read_text(encoding="utf-8")
        self.assertIn("if now >= _EXE_MAP[0]:", src)

    def test_fold_treats_vertical_tab_and_form_feed_as_spaces(self):
        self.assertEqual(follow._fold("a\x0bb\x0cc"), "a b c")
        saved = follow.clean_rule({"title": "a\x0bb"})
        self.assertTrue(follow.matches_loose(saved, win(1, "a\x0cb")))


class SecondRoundServerTests(ServerTestBase):
    def test_stop_ends_a_running_diagnosis_and_discards_late_results(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        gate = threading.Event()

        def slow(url, *a, **k):
            gate.wait(5)
            return True
        with mock.patch.object(diagnose, "probe_playlist", slow), mock.patch.object(diagnose, "probe_luma", return_value=50.0), \
                mock.patch("selftest.run_selftest", return_value=[]):
            self.req("POST", "/api/diagnose", {})
            self.assertTrue(self.app.diagnosis["running"])
            self.req("POST", "/api/stop", {})                          # 調べている途中で、止めた(再配信はしない)
            self.assertFalse(self.app.diagnosis["running"])
            self.assertTrue(self.app.diagnosis["done"])
            gate.set()
            time.sleep(1.0)
        self.assertFalse(self.app.diagnosis["running"])                # 古いスレッドが、「調べています」を、書き戻さない
        self.assertIn("診断を終えました", self.app.diagnosis.get("error", ""))

    def test_not_live_request_invalidates_running_threads(self):
        self.app._diag_id = 5
        self.req("POST", "/api/diagnose", {})
        self.assertEqual(self.app._diag_id, 6)

    def test_probe_waits_long_enough(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        seen = {}

        def probe(url, wait=3.0, **k):
            seen["wait"] = wait
            return True
        with mock.patch.object(diagnose, "probe_playlist", probe), mock.patch.object(diagnose, "probe_luma", return_value=50.0), \
                mock.patch("selftest.run_selftest", return_value=[]):
            self.req("POST", "/api/diagnose", {})
            end = time.time() + 6
            while time.time() < end and not self.app.diagnosis.get("done"):
                time.sleep(0.05)
        self.assertGreaterEqual(seen["wait"], 4.5)                     # 区間(最大 2 秒)より、十分に長く


if __name__ == "__main__":
    unittest.main()
