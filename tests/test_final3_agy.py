"""ウィンドウの自動追従と待機の画像の、敵対的テスト(新規・既存テストと非重複の観点)。"""
from __future__ import annotations

import http.client
import io
import json
import math
import re
import socket
import struct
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
import follow  # noqa: E402
import idleimage  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402


def mk_win(hwnd, title="Win", exe="app.exe", cls="Cls", w=1280, h=720):
    return {"hwnd": hwnd, "title": title, "exe": exe, "cls": cls, "w": w, "h": h}


class Clock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t


class FakeCapture:
    def __init__(self, hwnd=0, w=1920, h=1080, in_w=1280, in_h=720, follow_mode=True):
        self.hwnd = hwnd
        self.w, self.h = w, h
        self.in_w, self.in_h = in_w, in_h
        self.follow = follow_mode
        self.capturing = True
        self.restarts = 0
        self.calls: list[tuple] = []
        self.idle_frames: list = []

    def retarget(self, hwnd: int) -> None:
        self.calls.append(("retarget", hwnd))
        self.hwnd = hwnd

    def show_idle(self) -> None:
        self.calls.append(("idle",))
        self.hwnd = 0

    def stop(self) -> None:
        self.calls.append(("stop",))

    def set_idle_frame(self, frame) -> None:
        self.calls.append(("set_idle_frame", frame))
        self.idle_frames.append(frame)

    @property
    def alive(self) -> bool:
        return True


def make_streamer(rules=None, current=None, cap=None):
    rules = follow.clean_rules(follow.LOL_RULES) if rules is None else rules
    s = engine.Streamer()
    s.phase = "live"
    s.settings = engine.Settings(source="window", window_follow=True, window_rules=rules)
    clk = Clock()
    s._follower = follow.Follower(rules, now=clk)
    s._follower.adopt(current)
    s._wincap = cap if cap is not None else FakeCapture(hwnd=(current or {}).get("hwnd", 0))
    return s, clk


# ==========================================================================
# 1. follow.py: Unicode 偽装・極端な入力・境界・時計逆戻り・adopt・タイトル変化
# ==========================================================================
class FollowAdversarialTests(unittest.TestCase):
    def test_clean_rule_unicode_nfkc_and_kelvin_fullwidth(self):
        # Kelvin sign U+212A -> K -> k, fullwidth -> ASCII
        r = follow.clean_rule({"exe": "\u212a\uff21\uff22.EXE", "cls": "\uff23\uff2c\uff33", "title": "\uff34\uff45\uff53\uff54"})
        self.assertIsNotNone(r)
        self.assertEqual(r["exe"], "kab.exe")
        self.assertEqual(r["cls"], "CLS")
        self.assertEqual(r["title"], "Test")

    def test_clean_rule_turkish_dotted_i_length_limit(self):
        # U+0130 ('İ') expands to 2 code points ('i\u0307') on .lower() after [:64] slicing!
        r = follow.clean_rule({"exe": "\u0130" * 64})
        self.assertIsNotNone(r)
        self.assertLessEqual(len(r["exe"]), 64)

    def test_clean_rule_dotless_i_and_eszett_matching(self):
        # ß vs ss in casefold (title/cls) and Turkish dotless ı
        r_title = follow.clean_rule({"title": "stra\u00dfe"})
        self.assertTrue(follow.matches(r_title, mk_win(1, "STRASSE")))
        r_dotless = follow.clean_rule({"title": "\u0131stanbul"})
        self.assertFalse(follow.matches(r_dotless, mk_win(1, "Istanbul")))

    def test_clean_rule_controls_surrogates_and_line_separators(self):
        # U+2028 (Zl), U+2029 (Zp), U+200B (Cf), U+0000 (Cc), private use U+E000 (Co)
        raw = "a\u2028b\u2029c\u200bd\x00e\ue000f\t\r\n g"
        r = follow.clean_rule({"title": raw})
        self.assertEqual(r["title"], "abcdef g")

    def test_clean_rules_dedup_ignores_label_only_difference(self):
        # 同じ条件(exe/cls/title)で label だけ違う重複ルール
        rules = follow.clean_rules([
            {"exe": "a.exe", "title": "T", "label": "one"},
            {"exe": "a.exe", "title": "T", "label": "two"},
        ])
        self.assertEqual(len(rules), 2)  # 現状は dict 全体比較で 2 件残ることを確認(重複除去の挙動検証)

    def test_matches_uncleaned_uppercase_exe_rule(self):
        # docstring: "exe は、完全一致(大文字小文字は区別しない)"
        raw_rule = {"exe": "Game.EXE", "cls": "", "title": ""}
        self.assertTrue(follow.matches(raw_rule, mk_win(1, "x", exe="game.exe")))

    def test_matches_non_string_fields_in_window_do_not_crash(self):
        r = {"exe": "a.exe", "cls": "C", "title": "T"}
        bad_wins = [
            {"hwnd": 1, "exe": 123, "cls": "C", "title": "T"},
            {"hwnd": 2, "exe": "a.exe", "cls": ["C"], "title": "T"},
            {"hwnd": 3, "exe": "a.exe", "cls": "C", "title": {"x": 1}},
        ]
        for w in bad_wins:
            with self.subTest(w=w):
                self.assertFalse(follow.matches(r, w))

    def test_best_for_rule_hostile_dimensions_and_hwnd(self):
        r = {"exe": "a.exe", "cls": "", "title": ""}
        # 負の幅・高さの積が正になって大きいウィンドウ扱いされないこと、非数値 hwnd/w/h で落ちないこと
        neg = mk_win(1, "neg", "a.exe", w=-2000, h=-2000)
        normal = mk_win(2, "ok", "a.exe", w=800, h=600)
        picked = follow.best_for_rule(r, [neg, normal])
        self.assertEqual(picked["hwnd"], 2)

    def test_best_for_rule_tie_breaker_smaller_hwnd_and_prefer_title(self):
        r = {"exe": "a.exe", "cls": "", "title": ""}
        w1 = mk_win(10, "Alpha", "a.exe", w=800, h=600)
        w2 = mk_win(5, "Beta", "a.exe", w=800, h=600)
        # 面積同じなら hwnd が小さい方 (-int(hwnd) が大きい)
        self.assertEqual(follow.best_for_rule(r, [w1, w2])["hwnd"], 5)
        # prefer_title があると優先
        self.assertEqual(follow.best_for_rule(r, [w1, w2], prefer_title="Alpha")["hwnd"], 10)
        # prefer_hwnd は prefer_title より優先
        self.assertEqual(follow.best_for_rule(r, [w1, w2], prefer_hwnd=5, prefer_title="Alpha")["hwnd"], 5)

    def test_follower_clock_goes_backwards_does_not_stall_forever(self):
        rules = follow.clean_rules(follow.LOL_RULES)
        game = mk_win(10, "League of Legends (TM) Client", "league of legends.exe")
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        clk = Clock(1000.0)
        f = follow.Follower(rules, now=clk)
        f.adopt(client)
        self.assertEqual(f.update([client, game])[0], "keep")
        # 時刻が大きく逆戻りしてから通常どおり UP_SEC 以上進む
        clk.t = 100.0
        self.assertEqual(f.update([client, game])[0], "keep")
        clk.t = 100.0 + follow.UP_SEC + 1.0
        act, w = f.update([client, game])
        self.assertEqual((act, w["hwnd"] if w else None), ("switch", 10))

    def test_follower_adopt_none_then_wait_and_adopt_nonmatching(self):
        rules = follow.clean_rules([{"exe": "a.exe"}])
        clk = Clock()
        f = follow.Follower(rules, now=clk)
        f.adopt(None)
        self.assertEqual(f.update([]), ("wait", None))
        # ルールに合わないウィンドウを adopt した場合、IDLE_SEC 後に idle になる
        other = mk_win(99, "Other", "other.exe")
        f.adopt(other)
        self.assertEqual(f.update([other])[0], "keep")
        clk.t += follow.IDLE_SEC + 0.1
        self.assertEqual(f.update([other]), ("idle", None))

    def test_follower_constantly_changing_title_kept_when_rule_has_no_title(self):
        rules = follow.clean_rules([{"exe": "browser.exe", "cls": "Chrome_WidgetWin_1"}])
        clk = Clock()
        w0 = mk_win(1, "Tab 1", "browser.exe", "Chrome_WidgetWin_1")
        f = follow.Follower(rules, now=clk)
        f.adopt(w0)
        for i in range(2, 20):
            clk.t += 0.7
            w = mk_win(1, f"Tab {i} - dynamic", "browser.exe", "Chrome_WidgetWin_1")
            act, out = f.update([w])
            self.assertEqual(act, "keep")
            self.assertEqual(out["title"], f"Tab {i} - dynamic")

    def test_follower_hwnd_reuse_same_exe_different_class_rejected(self):
        rules = follow.clean_rules([{"exe": "game.exe", "cls": "GameClass"}])
        clk = Clock()
        f = follow.Follower(rules, now=clk)
        f.adopt(mk_win(50, "Game", "game.exe", "GameClass"))
        # 同じ hwnd が別クラス(ダイアログ等)に使い回された
        reused = mk_win(50, "Crash", "game.exe", "DialogClass")
        self.assertEqual(f.update([reused])[0], "keep")
        clk.t += follow.IDLE_SEC + 0.1
        self.assertEqual(f.update([reused]), ("idle", None))

    def test_follower_many_and_duplicate_rules_priority_order(self):
        # 優先順位: ルール0 > ルール1 > ルール2
        rules = follow.clean_rules([
            {"exe": "r0.exe"}, {"exe": "r1.exe"}, {"exe": "r2.exe"},
            {"exe": "r3.exe"}, {"exe": "r4.exe"}, {"exe": "r5.exe"},
        ])
        self.assertEqual(len(rules), follow.MAX_RULES)
        clk = Clock()
        f = follow.Follower(rules, now=clk)
        w2 = mk_win(2, "w2", "r2.exe")
        w0 = mk_win(0, "w0", "r0.exe")
        w5 = mk_win(5, "w5", "r5.exe")
        # r5 は MAX_RULES を超えて捨てられているので一致しない
        self.assertEqual(f.update([w5]), ("wait", None))
        act, w = f.update([w2, w5])
        self.assertEqual((act, w["hwnd"]), ("switch", 2))
        f.update([w2, w0])
        clk.t += follow.UP_SEC + 0.1
        act, w = f.update([w2, w0])
        self.assertEqual((act, w["hwnd"]), ("switch", 0))


# ==========================================================================
# 2. engine.fit_into: 極端な値(0・負・巨大・非整数・奇数枠)
# ==========================================================================
class FitIntoAdversarialTests(unittest.TestCase):
    def _assert_valid_box(self, fw, fh, x, y, w, h, label=""):
        self.assertIsInstance(fw, int, label)
        self.assertIsInstance(fh, int, label)
        self.assertIsInstance(x, int, label)
        self.assertIsInstance(y, int, label)
        self.assertEqual(fw % 2, 0, label)
        self.assertEqual(fh % 2, 0, label)
        self.assertEqual(x % 2, 0, label)
        self.assertEqual(y % 2, 0, label)
        self.assertGreaterEqual(fw, 0, label)
        self.assertGreaterEqual(fh, 0, label)
        self.assertGreaterEqual(x, 0, label)
        self.assertGreaterEqual(y, 0, label)
        self.assertLessEqual(x + fw, w, label)
        self.assertLessEqual(y + fh, h, label)

    def test_fit_into_zero_and_negative_inputs(self):
        cases = [
            (0, 0, 1920, 1080),
            (-100, 500, 1920, 1080),
            (500, -100, 1920, 1080),
            (-500, -500, 1920, 1080),
        ]
        for iw, ih, w, h in cases:
            with self.subTest(case=(iw, ih, w, h)):
                fw, fh, x, y = engine.fit_into(iw, ih, w, h)
                self._assert_valid_box(fw, fh, x, y, w, h)

    def test_fit_into_negative_or_odd_canvas(self):
        # 奇数や負の枠でも例外を出さず偶数かつ枠内に収まること
        fw, fh, x, y = engine.fit_into(0, 0, 1921, 1081)
        self._assert_valid_box(fw, fh, x, y, 1921, 1081, "odd canvas zero input")
        fw2, fh2, x2, y2 = engine.fit_into(100, 100, -10, 720)
        self.assertGreaterEqual(fw2, 0)
        self.assertEqual(fw2 % 2, 0)

    def test_fit_into_huge_integers_and_non_finite_floats(self):
        # 巨大整数(float 変換オーバーフロー域)や NaN / Inf / 非整数
        for iw, ih in [(10**400, 100), (100, 10**400), (float("nan"), 100), (float("inf"), 100), (1280.7, 720.3)]:
            with self.subTest(iw=iw, ih=ih):
                fw, fh, x, y = engine.fit_into(iw, ih, 1920, 1080)
                self._assert_valid_box(fw, fh, x, y, 1920, 1080, f"{iw}x{ih}")

    def test_black_frame_exact_bytes_and_yuv_values(self):
        bf = engine.black_frame(16, 8)
        self.assertEqual(len(bf), 16 * 8 * 3 // 2)
        self.assertEqual(set(bf[: 16 * 8]), {16})
        self.assertEqual(set(bf[16 * 8 :]), {128})


# ==========================================================================
# 3. WindowCapture: 世代 _gen・競合・二重呼び出し・停止後・例外耐性
# ==========================================================================
class WindowCaptureAdversarialTests(unittest.TestCase):
    class FakePopen:
        def __init__(self, args, **kw):
            self.args = args
            self.code = None
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")
            self.stdin = None

        def poll(self):
            return self.code

        def kill(self):
            self.code = -9

    def _bare_wc(self, w=16, h=8, hwnd=5, follow_mode=True):
        wc = engine.WindowCapture.__new__(engine.WindowCapture)
        wc.ffmpeg = "ffmpeg"
        wc.fps = 30
        wc.max_h = 1080
        wc.follow = follow_mode
        wc.w, wc.h = w, h
        wc.in_w, wc.in_h = w, h
        wc.hwnd = hwnd
        wc.frame_bytes = w * h * 3 // 2
        wc._idle = engine.black_frame(w, h)
        wc._latest = wc._idle
        wc.proc = None
        wc.port = 0
        wc.frames = 0
        wc.target_frames = 0
        wc.sent = 0
        wc.error = ""
        wc._lock = threading.Lock()
        wc._ctl = threading.RLock()
        wc._gen = 1
        wc._stop = threading.Event()
        wc._srv = None
        wc._threads = []
        wc.stderr_tail = engine.deque(maxlen=10)
        wc.restarts = 0
        wc.protected = False
        return wc

    def test_old_gen_read_frames_never_overwrites_latest(self):
        # 実際に _read_frames を動かし、読み取り完了直前に _gen が進んだら _latest を書かないことを検証
        wc = self._bare_wc(w=16, h=8)
        initial = bytes([42]) * wc.frame_bytes
        wc._latest = initial
        gen_old = wc._gen

        entered = threading.Event()
        release = threading.Event()

        class BlockingStdout:
            def readinto(self, mv):
                entered.set()
                release.wait(timeout=5)
                mv[:] = bytes([250]) * len(mv)
                return len(mv)

        class P:
            stdout = BlockingStdout()

        t = threading.Thread(target=wc._read_frames, args=(P(), gen_old), daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=2))
        # 読み取り中に世代を進める(retarget / show_idle / stop と同じ)
        wc._gen += 1
        release.set()
        t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertEqual(wc._latest, initial)
        self.assertEqual(wc.frames, 0)
        self.assertEqual(wc.target_frames, 0)

    def test_current_gen_read_frames_writes_latest_and_stops_on_eof(self):
        wc = self._bare_wc(w=16, h=8)
        payload = bytes([99]) * wc.frame_bytes
        class P:
            stdout = io.BytesIO(payload)
        wc._read_frames(P(), wc._gen)
        self.assertEqual(wc._latest, payload)
        self.assertEqual(wc.frames, 1)
        self.assertEqual(wc.target_frames, 1)

    def test_first_picture_drops_result_if_gen_changed(self):
        wc = self._bare_wc(w=16, h=8)
        initial = bytes([11]) * wc.frame_bytes
        wc._latest = initial
        old_gen = wc._gen
        fake_bgra = bytes([200]) * (16 * 8 * 4)
        new_yuv = bytes([77]) * wc.frame_bytes

        def fake_run(*a, **kw):
            wc._gen += 1  # ffmpeg 実行中に世代が進んだ
            return subprocess.CompletedProcess(a[0], 0, stdout=new_yuv, stderr=b"")

        with mock.patch.object(engine, "grab_window_bgra", return_value=fake_bgra), \
             mock.patch.object(engine.subprocess, "run", side_effect=fake_run):
            wc._first_picture(old_gen, 5, 16, 8, protected=False)
        self.assertEqual(wc._latest, initial)

    def test_double_show_idle_and_double_stop_are_idempotent(self):
        wc = self._bare_wc(w=16, h=8)
        wc.show_idle()
        wc.show_idle()
        self.assertEqual(wc.hwnd, 0)
        self.assertEqual(wc._latest, wc._idle)
        wc.stop()
        wc.stop()
        self.assertFalse(wc.alive)

    def test_show_idle_after_stop_does_not_reanimate_or_crash(self):
        wc = self._bare_wc(w=16, h=8)
        wc.stop()
        wc.show_idle()
        self.assertFalse(wc.alive)
        self.assertIsNone(wc.proc)

    def test_set_idle_frame_after_stop_and_concurrent_with_show_idle(self):
        wc = self._bare_wc(w=16, h=8, hwnd=0)
        f1 = bytes([33]) * wc.frame_bytes
        f2 = bytes([44]) * wc.frame_bytes
        errors = []

        def worker_idle():
            try:
                for _ in range(50):
                    wc.show_idle()
            except Exception as e:
                errors.append(e)

        def worker_set():
            try:
                for i in range(50):
                    wc.set_idle_frame(f1 if i % 2 == 0 else f2)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker_idle)
        t2 = threading.Thread(target=worker_set)
        t1.start()
        t2.start()
        t1.join(3)
        t2.join(3)
        self.assertEqual(errors, [])
        self.assertIn(wc._latest, (f1, f2))

    def test_retarget_popen_oserror_preserves_clean_state_or_does_not_corrupt_hwnd(self):
        # Popen が OSError を投げたとき、前の状態(hwnd=5)が壊れたまま残らないか検証
        wc = self._bare_wc(w=16, h=8, hwnd=5)
        with mock.patch.object(engine, "window_client_size", return_value=(640, 360)), \
             mock.patch.object(engine, "window_process", return_value=(10, "notepad.exe")), \
             mock.patch.object(engine.subprocess, "Popen", side_effect=OSError("spawn fail")):
            with self.assertRaises((RuntimeError, OSError)):      # 起動できなかったことを、知らせる(どちらでもよい)
                wc.retarget(99)
        # 起動に失敗したのに hwnd が 99 に書き換わって proc=None になっていないこと
        self.assertNotEqual(wc.hwnd, 99)

    def test_init_with_hwnd_zero_and_no_canvas_does_not_zero_divide(self):
        # hwnd=0 かつ canvas=None は ZeroDivisionError ではなく明確なエラーまたは安全な動作
        with self.assertRaises(RuntimeError):
            engine.WindowCapture("ffmpeg", 0, 30, 1080, canvas=None)

    def test_non_follow_alive_reflects_capturing_only(self):
        wc = self._bare_wc(w=16, h=8, hwnd=5, follow_mode=False)
        self.assertFalse(wc.alive)
        p = self.FakePopen([])
        wc.proc = p
        self.assertTrue(wc.alive)
        p.code = 1
        self.assertFalse(wc.alive)

    def test_launch_after_stop_does_not_spawn_orphan_process(self):
        wc = self._bare_wc(w=16, h=8, hwnd=5, follow_mode=True)
        wc.stop()
        spawned = []
        with mock.patch.object(engine.subprocess, "Popen", side_effect=lambda *a, **kw: spawned.append(a) or self.FakePopen(a[0])), \
             mock.patch.object(engine._JOB, "add", lambda p: None), \
             mock.patch.object(engine.WindowCapture, "_read_frames", lambda *a: None), \
             mock.patch.object(engine.WindowCapture, "_read_errors", lambda *a: None), \
             mock.patch.object(engine.WindowCapture, "_poke", lambda *a: None):
            wc._launch()
        self.assertEqual(spawned, [])


# ==========================================================================
# 4. Streamer._follow_tick / _follow_switch / _follow_restart / _follow_resize / _follow_audio / refresh_idle_image
# ==========================================================================
class StreamerFollowAdversarialTests(unittest.TestCase):
    def test_blocked_window_unblocks_after_expiry(self):
        s, clk = make_streamer(current=None)
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        t_now = [1000.0]
        with mock.patch.object(engine.time, "monotonic", side_effect=lambda: t_now[0]), \
             mock.patch.object(engine, "list_window_infos", return_value=[client]):
            s._blocked[20] = 1010.0
            s._follow_tick()
            self.assertEqual(s._wincap.calls, [])
            # 期限切れ後(1010.1)は再候補になる
            t_now[0] = 1010.1
            s._follow_tick()
            self.assertEqual(s._wincap.calls, [("retarget", 20)])

    def test_follow_restart_window_30s_prunes_old_restarts(self):
        # 30 秒以上前の再起動履歴は消え、4 回まで許可される
        s, clk = make_streamer(current=mk_win(20, "League of Legends", "leagueclientux.exe"))
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        s._wincap.capturing = False
        t_now = [1000.0]
        with mock.patch.object(engine.time, "monotonic", side_effect=lambda: t_now[0]), \
             mock.patch.object(engine, "list_window_infos", return_value=[client]):
            for _ in range(engine.FOLLOW_MAX_RESTARTS):
                s._follow_tick()
                t_now[0] += 1.0
            self.assertNotIn(20, s._blocked)
            # 31 秒経過すれば古い履歴が消えるので、もう 1 回再起動してもブロックされない
            t_now[0] += 31.0
            s._follow_tick()
            self.assertNotIn(20, s._blocked)

    def test_follow_restart_warning_not_immediately_overwritten_by_idle_msg(self):
        # 取り込み不能でブロックした直後、IDLE_SEC 後の tick で「取り込めません」警告が「待っています」で消されないこと
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        s, clk = make_streamer(current=client)
        s._wincap.capturing = False
        with mock.patch.object(engine, "list_window_infos", return_value=[client]):
            for _ in range(engine.FOLLOW_MAX_RESTARTS + 1):
                s._follow_tick()
            self.assertIn("取り込めません", s.warnings.get("follow", ""))
            # 1 回目の tick で _gone_since が記録され、IDLE_SEC 後の 2 回目で idle に遷移する
            s._follow_tick()
            clk.t += follow.IDLE_SEC + 1.0
            s._follow_tick()
            self.assertIn("取り込めません", s.warnings.get("follow", ""))

    def test_follow_resize_exact_thresholds(self):
        client = mk_win(20, "League of Legends", "leagueclientux.exe", w=1280, h=720)
        s, clk = make_streamer(current=client)
        s._wincap.in_w, s._wincap.in_h = 1280, 720
        # 25% ちょうど (320px 差) かつアスペクト比同一は発火しない (> 0.25)
        edge = dict(client, w=1600, h=900)
        s._follow_resize(s._wincap, edge, 100.0)
        self.assertEqual(s._resize_since, 0.0)
        # 1px 超え (1601x901) で計測開始、1.99s では発火せず 2.0s で発火
        over = dict(client, w=1601, h=901)
        s._follow_resize(s._wincap, over, 100.0)
        self.assertEqual(s._resize_since, 100.0)
        s._follow_resize(s._wincap, over, 101.99)
        self.assertEqual(s._wincap.calls, [])
        s._follow_resize(s._wincap, over, 102.0)
        self.assertEqual(s._wincap.calls, [("retarget", 20)])

    def test_follow_resize_ignores_tiny_or_zero_dimensions(self):
        client = mk_win(20, "League of Legends", "leagueclientux.exe", w=10, h=10)
        s, _ = make_streamer(current=client)
        s._wincap.in_w, s._wincap.in_h = 1280, 720
        s._follow_resize(s._wincap, client, 100.0)
        s._follow_resize(s._wincap, dict(client, w=0, h=None), 105.0)
        self.assertEqual(s._wincap.calls, [])

    def test_follow_audio_consecutive_switches_and_manual_override(self):
        # ユーザーが手動で音声を「なし」に変えたら、自動追従で勝手に AUTO_AUDIO に戻さないこと
        s, _ = make_streamer(current=mk_win(20, "Client", "leagueclientux.exe"))
        s._follow_audio_auto = True
        s._follow_exe = "leagueclientux.exe"
        s.settings = engine.Settings(source="window", audio_device=engine.AUTO_AUDIO)
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", {**engine.S32_INFO, "app": "leagueclientux.exe"})
        # 手動で無音に変更する想定 (change_audio を通す)
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin.buffer = io.BytesIO()
        s._procs["ffmpeg"] = fake_proc
        with mock.patch.object(engine, "app_audio_supported", return_value=True), \
             mock.patch.object(engine, "make_feeder") as mf:
            mf.return_value = mock.MagicMock()
            ok, _ = s.change_audio("")  # ユーザーが「音声なし」を明示選択
            self.assertTrue(ok)
            calls = []
            s.change_audio = lambda dev, **kw: (calls.append(dev), (True, ""))[1]
            s._follow_audio(mk_win(10, "Game", "league of legends.exe"))
            self.assertEqual(calls, [])
            self.assertEqual(s.settings.audio_device, "")

    def test_follow_tick_after_stop_does_not_mutate_follow_info(self):
        # 停止中に _follow_tick が走っても、停止済みの状態を書き換えないこと
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        s, _ = make_streamer(current=None)
        s.phase = "idle"
        s._follow_info = None
        with mock.patch.object(engine, "list_window_infos", return_value=[client]):
            s._follow_tick()
        self.assertIsNone(s._follow_info)

    def test_refresh_idle_image_only_when_follow_live(self):
        s, _ = make_streamer(current=None)
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", None)
        fake_frame = b"X" * 10
        with mock.patch.object(s, "_render_idle", return_value=fake_frame):
            s.refresh_idle_image()
            self.assertEqual(s._wincap.idle_frames, [fake_frame])
            # follow=False のときは反映しない
            s._wincap.follow = False
            s.refresh_idle_image()
            self.assertEqual(len(s._wincap.idle_frames), 1)
            # ctx=None でも落ちない
            s._wincap.follow = True
            s._ffmpeg_ctx = None
            s.refresh_idle_image()

    def test_start_follow_capture_sets_audio_when_rule_finds_initial_window(self):
        # window_hwnd=0 だがルールに一致するウィンドウが既に開いている場合、配信開始後(初回 tick 含む)にそのアプリの音が取り込まれること
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        s = engine.Streamer()
        s.phase = "live"
        settings = engine.Settings(source="window", window_hwnd=0, window_follow=True,
                                   window_rules=follow.clean_rules(follow.LOL_RULES), audio_device=engine.AUTO_AUDIO)
        s.settings = settings
        with mock.patch.object(engine, "app_audio_supported", return_value=True), \
             mock.patch.object(engine, "list_window_infos", return_value=[client]), \
             mock.patch.object(engine, "WindowCapture") as mock_wc, \
             mock.patch.object(s, "_render_idle", return_value=None):
            s2, info = s._resolve_audio(settings, "ffmpeg")
            self.assertTrue(s._follow_audio_auto)
            wc_inst = FakeCapture(hwnd=20)
            wc_inst.start = lambda: None
            wc_inst.stderr_tail = []
            mock_wc.return_value = wc_inst
            with mock.patch.object(engine.time, "sleep", lambda _: None), \
                 mock.patch.object(engine.time, "time", side_effect=[0.0, 3.0]):
                ok = s._start_follow_capture("ffmpeg", s2)
                self.assertTrue(ok)
            audio_calls = []
            s.change_audio = lambda dev, **kw: (audio_calls.append(dev), (True, ""))[1]
            s._follow_tick()
            resolved_app = (info or {}).get("app", "").lower()
            self.assertTrue(
                resolved_app == "leagueclientux.exe" or "app:leagueclientux.exe" in audio_calls,
                f"初期ルール一致ウィンドウの音声が取り込まれず無音のまま: info={info}, calls={audio_calls}",
            )

    def test_start_window_capture_fallback_with_hwnd_zero_does_not_zero_divide(self):
        # window_follow=True, window_hwnd=0, ルール一致ありで WGC 失敗→従来方式フォールバック時に ZeroDivisionError にならないこと
        client = mk_win(20, "League of Legends", "leagueclientux.exe")
        s = engine.Streamer()
        settings = engine.Settings(source="window", window_hwnd=0, window_follow=True,
                                   window_rules=follow.clean_rules(follow.LOL_RULES))
        with mock.patch.object(s, "_start_follow_capture", return_value=False):
            with self.assertRaises(RuntimeError):
                s._start_window_capture("ffmpeg", settings)


# ==========================================================================
# 5. Settings.from_dict: window_rules / window_follow への敵対的入力
# ==========================================================================
class SettingsFromDictAdversarialTests(unittest.TestCase):
    def test_window_follow_rejects_non_bool_truthy_and_falsy(self):
        for bad in (0, 1, "false", "true", "", [], {}, None, 0.0, 1.0):
            with self.subTest(bad=bad):
                s = engine.Settings.from_dict({"window_follow": bad})
                self.assertIs(s.window_follow, True)
        self.assertIs(engine.Settings.from_dict({"window_follow": False}).window_follow, False)

    def test_window_rules_extreme_and_malformed_inputs(self):
        for bad in (None, True, False, 0, 3.14, "rule", {"exe": "a.exe"}, [None, 1, [], {}, {"exe": ""}]):
            with self.subTest(bad=bad):
                s = engine.Settings.from_dict({"window_rules": bad})
                self.assertEqual(s.window_rules, [])
        # 大量ルール + 超長文字列 + 制御文字
        huge = [{"exe": f"A{i}.EXE\x00\n" + "x" * 200, "title": "T" * 500} for i in range(100)]
        s = engine.Settings.from_dict({"window_rules": huge})
        self.assertEqual(len(s.window_rules), follow.MAX_RULES)
        for r in s.window_rules:
            self.assertLessEqual(len(r["exe"]), 64)
            self.assertLessEqual(len(r["title"]), 120)
            self.assertNotIn("\x00", r["exe"])

    def test_window_hwnd_extreme_values(self):
        # bool は int のサブクラスだが、NaN/Inf/巨大文字は安全に既定値になる
        for bad in (float("nan"), float("inf"), float("-inf"), "abc", None, [], {}):
            with self.subTest(bad=bad):
                s = engine.Settings.from_dict({"window_hwnd": bad})
                self.assertEqual(s.window_hwnd, 0)


# ==========================================================================
# 6. idleimage.py + server /api/idle-image/* (normalize モック)
# ==========================================================================
class IdleImageUnitAndServerAdversarialTests(ServerTestBase):
    def _raw_post(self, path, headers, body=b""):
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        c.putrequest("POST", path, skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.app.port}")
        for k, v in headers.items():
            c.putheader(k, v)
        c.endheaders(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = None
        return r.status, parsed

    def test_png_size_of_adversarial_headers(self):
        sig = b"\x89PNG\r\n\x1a\n"
        good = sig + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1920, 1080)
        self.assertEqual(idleimage.png_size_of(good), (1920, 1080))
        # 短すぎ・幅0・高さ0・20001 超え・IHDR 違い
        for bad in (
            b"",
            good[:23],
            sig + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 0, 100),
            sig + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 100, 0),
            sig + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 20001, 100),
            sig + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 0xFFFFFFFF, 100),
            sig + struct.pack(">I", 13) + b"IDAT" + struct.pack(">II", 100, 100),
        ):
            self.assertIsNone(idleimage.png_size_of(bad))

    def test_sniff_edge_cases(self):
        self.assertEqual(idleimage.sniff(b"GIF87a"), "gif")
        self.assertIsNone(idleimage.sniff(b"RIFF\x00\x00\x00\x00WEB"))  # 途中で切れ
        self.assertIsNone(idleimage.sniff(b"\xff\xd8"))  # 2 バイト JPEG

    def test_upload_content_length_lies_and_non_numeric(self):
        base = {"X-Token": self.app.token, "Content-Type": "image/png"}
        # 非数値 Content-Length
        st, _ = self._raw_post("/api/idle-image/upload", {**base, "Content-Length": "abc"}, b"")
        self.assertEqual(st, 400)
        # 欠落 Content-Length
        st, _ = self._raw_post("/api/idle-image/upload", dict(base), b"")
        self.assertEqual(st, 400)
        # 0
        st, _ = self._raw_post("/api/idle-image/upload", {**base, "Content-Length": "0"}, b"")
        self.assertEqual(st, 400)
        # 負数
        st, _ = self._raw_post("/api/idle-image/upload", {**base, "Content-Length": "-10"}, b"")
        self.assertEqual(st, 400)
        # MAX_UPLOAD + 1 -> 413
        st, _ = self._raw_post("/api/idle-image/upload", {**base, "Content-Length": str(idleimage.MAX_UPLOAD + 1)}, b"")
        self.assertEqual(st, 413)

    def test_upload_truncated_body_returns_400(self):
        # Content-Length より少ないバイトを送って切断(EOF) -> 400
        s = socket.create_connection(("127.0.0.1", self.app.port), timeout=5)
        try:
            req = (
                f"POST /api/idle-image/upload HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.app.port}\r\n"
                f"X-Token: {self.app.token}\r\n"
                f"Content-Type: image/png\r\n"
                f"Content-Length: 100\r\n\r\n"
            ).encode() + b"\x89PNG\r\n\x1a\n1234"
            s.sendall(req)
            s.shutdown(socket.SHUT_WR)
            resp = s.recv(4096)
        finally:
            s.close()
        self.assertIn(b" 400 ", resp.splitlines()[0])

    def test_upload_content_type_variants_with_mock_normalize(self):
        self.app.devices.ffmpeg = "fake-ffmpeg"
        png_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 320, 180) + b"\x00" * 10

        def fake_norm(ff, data, out_path):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(png_hdr)
            return True, ""

        with mock.patch.object(idleimage, "normalize", side_effect=fake_norm), \
             mock.patch.object(idleimage, "thumbnail_data_url", return_value="data:image/jpeg;base64,AA=="):
            # パラメータ付き・大文字混在・application/octet-stream は許可
            for ct in ("IMAGE/PNG; charset=binary", "application/octet-stream", "image/webp"):
                st, j = self._raw_post(
                    "/api/idle-image/upload",
                    {"X-Token": self.app.token, "Content-Type": ct, "Content-Length": str(len(png_hdr))},
                    png_hdr,
                )
                self.assertEqual(st, 200, (ct, j))
                self.assertTrue(j["has"])
                self.assertEqual((j["w"], j["h"]), (320, 180))
            # 許可されない Content-Type は 403
            for bad_ct in ("", "image", "text/html", "application/x-www-form-urlencoded", "application/octet-stream-extra"):
                st, _ = self._raw_post(
                    "/api/idle-image/upload",
                    {"X-Token": self.app.token, "Content-Type": bad_ct, "Content-Length": str(len(png_hdr))},
                    png_hdr,
                )
                self.assertEqual(st, 403, bad_ct)

    def test_upload_wrong_methods_and_normalize_failure(self):
        self.app.devices.ffmpeg = "fake-ffmpeg"
        # GET /api/idle-image/upload -> 404, GET /api/idle-image/clear -> 404, POST /api/idle-image -> 404
        self.assertEqual(self.req("GET", "/api/idle-image/upload")[0], 404)
        self.assertEqual(self.req("GET", "/api/idle-image/clear")[0], 404)
        self.assertEqual(self.req("POST", "/api/idle-image", body={})[0], 404)
        # PUT -> 501
        self.assertEqual(self.req("PUT", "/api/idle-image/upload", body=b"abc")[0], 501)
        # normalize が False を返したとき 400
        with mock.patch.object(idleimage, "normalize", return_value=(False, "壊れた画像")):
            st, j = self._raw_post(
                "/api/idle-image/upload",
                {"X-Token": self.app.token, "Content-Type": "image/png", "Content-Length": "4"},
                b"1234",
            )
            self.assertEqual(st, 400)
            self.assertEqual(j["error"], "壊れた画像")

    def test_idle_clear_and_view_without_ffmpeg(self):
        self.app.devices.ffmpeg = None
        with mock.patch.object(engine, "find_ffmpeg", return_value=None):
            st, j = self._raw_post(
                "/api/idle-image/upload",
                {"X-Token": self.app.token, "Content-Type": "image/png", "Content-Length": "4"},
                b"1234",
            )
            self.assertEqual(st, 500)
            # クリアは ffmpeg なしでも 200
            st2, j2, _, _ = self.req("POST", "/api/idle-image/clear", {})
            self.assertEqual(st2, 200)
            self.assertFalse(j2["has"])

    def test_upload_rejects_null_origin_and_bad_host(self):
        # Origin: null (sandboxed iframe / file://) は拒否
        st, _ = self._raw_post(
            "/api/idle-image/upload",
            {"X-Token": self.app.token, "Content-Type": "image/png", "Content-Length": "4", "Origin": "null"},
            b"1234",
        )
        self.assertEqual(st, 403)
        # Host 偽装は拒否
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        c.putrequest("POST", "/api/idle-image/upload", skip_host=True)
        c.putheader("Host", "evil.example:80")
        c.putheader("X-Token", self.app.token)
        c.putheader("Content-Type", "image/png")
        c.putheader("Content-Length", "4")
        c.endheaders(b"1234")
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 403)


# ==========================================================================
# 7. UI 静的検査: ウィンドウ配信ページ・アクセシビリティ・ロック・innerHTML・CSP
# ==========================================================================
class UiWindowFollowStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        cls.js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")

    def test_no_duplicate_ids_and_window_page_elements_present(self):
        ids = re.findall(r'\bid="([^"]+)"', self.html)
        self.assertEqual(len(ids), len(set(ids)))
        for req_id in ("page-window", "lock-window", "set-follow", "rule-list", "rule-empty",
                       "btn-rule-sel", "sel-rule-add", "btn-rule-lol", "idle-thumb", "idle-status",
                       "btn-idle-clear", "idle-file", "follow-chip"):
            self.assertIn(req_id, ids)

    def test_window_page_fieldset_is_locked_while_streaming(self):
        # HTML に <fieldset class="lockable" id="lock-window"> があるなら renderAdvanced で disabled にすること
        self.assertIn('id="lock-window"', self.html)
        m = re.search(r"function renderAdvanced\b.*?\n\}", self.js, re.S)
        self.assertIsNotNone(m)
        self.assertIn("#lock-window", m.group(0))

    def test_window_follow_js_never_uses_innerhtml(self):
        # 新規追加されたウィンドウ配信 UI 部分に innerHTML が使われていないこと
        m = re.search(r"/\* -+ ウィンドウ配信.*?function renderTopaz", self.js, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("innerHTML", m.group(0))
        self.assertNotIn("outerHTML", m.group(0))
        self.assertNotIn("insertAdjacentHTML", m.group(0))

    def test_window_page_accessibility_labels_and_keyboard_file_trigger(self):
        m = re.search(r'<section id="page-window".*?</section>', self.html, re.S)
        self.assertIsNotNone(m)
        sec = m.group(0)
        # すべての select/input に label または aria-label がある
        self.assertIn('aria-label="追いかけるウィンドウを加える"', sec)
        self.assertIn('alt="待機の画像のプレビュー"', sec)
        # idle-file は hidden なので、キーボードで開けるように、button のトリガーがあること
        self.assertRegex(sec, r'<button[^>]*type="button"[^>]*id="btn-idle-pick"')

    def test_csp_allows_data_uri_for_idle_thumb_and_forbids_inline_scripts(self):
        srv = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn("img-src 'self' data:", srv)
        self.assertNotRegex(self.html, r"\son[a-z]+\s*=")
        self.assertNotRegex(self.html, r"\sstyle\s*=")


if __name__ == "__main__":
    unittest.main()
