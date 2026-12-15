"""OBS を参考に足した機能(映像補正・録画とリプレイ・ホットキー・緊急操作・起動オプション・UI)の敵対的テスト。

既存の tests/test_obs_features.py, tests/test_ui.py 等と重複しない境界値・型不正・Unicode偽装・競合・例外・静的検査を扱う。
ffmpeg・ネットワーク・実ウィンドウ・実 RegisterHotKey に依存せず unittest.mock で検証する。
"""
from __future__ import annotations

import math
import os
import queue
import re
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
import hotkey  # noqa: E402
import recorder  # noqa: E402
import relay  # noqa: E402
import server  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

UI = ROOT / "ui"
HTML = (UI / "index.html").read_text(encoding="utf-8")
JS = (UI / "app.js").read_text(encoding="utf-8")


# ==========================================================================
# 1. hotkey.py: Unicode 偽装・制御文字・結合文字・空白・修飾重複・clean_bindings・HotkeyService
# ==========================================================================
class HotkeyAdversarialTests(unittest.TestCase):
    def test_parse_unicode_superscript_digit_does_not_crash_and_returns_none(self):
        # '²' (U+00B2) は Python で str.isdigit() == True だが int('²') が ValueError を投げる
        for bad in ("F\u00b2", "Ctrl+F\u00b2", "Ctrl+Num\u00b2", "F\u00b3", "Ctrl+Num\u00b9"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_parse_rejects_non_ascii_digits_in_f_and_num_keys(self):
        # 全角数字・アラビア・インド数字などは isdigit() も int() も通ってしまうが ASCII 以外は拒否すべき
        for bad in ("F\uff11", "Ctrl+F\uff11", "F\u0661", "Ctrl+Num\uff10", "Ctrl+Num\u0660", "Ctrl+\uff11"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_parse_rejects_zero_padded_function_keys(self):
        # F01 は F1 と同じ VK になり正規化文字列が食い違う(重複チェックをすり抜ける)
        for bad in ("F01", "F001", "Ctrl+F01", "F00"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_parse_rejects_control_chars_and_newlines_around_parts(self):
        # strip() が \n \r \t を剥がしてしまうため、制御文字入りの入力が正規キーとして通らないこと
        for bad in ("Ctrl\n+Alt+M", "Ctrl+\r\nM", "\tCtrl+M", "Ctrl+M\n", "Ctrl+\x0bAlt+M", "Ctrl+\x1fM"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_parse_rejects_combining_marks_and_homoglyphs(self):
        # 結合文字・ゼロ幅文字・キリル文字ホモグリフ(А=U+0410, М=U+041C)・全角記号
        for bad in (
            "Ctrl+M\u0301",
            "Ctrl+Alt+\u200bM",
            "Ctrl+\ufeffM",
            "Ctrl+\u041c",           # Cyrillic М
            "\u0421trl+M",           # Cyrillic С
            "Ctrl\uff0bM",           # Fullwidth plus
            "Ctrl+Alt+m\ufe0f",
            "Ctrl+Alt+\u017f",       # Latin long s (ſ)
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_parse_length_limit_and_huge_inputs(self):
        self.assertIsNone(hotkey.parse(" " * 10000 + "F1"))
        self.assertIsNone(hotkey.parse("Ctrl+" * 500 + "M"))
        # 40 文字ちょうど以内でも空白だらけの正常表記 vs 41 文字超え
        padded_ok = " " * 10 + "Ctrl+Alt+M" + " " * 10   # len == 30
        self.assertEqual(hotkey.parse(padded_ok)[2], "Ctrl+Alt+M")
        padded_over = " " * 20 + "Ctrl+Alt+M" + " " * 20  # len == 50 > 40
        self.assertIsNone(hotkey.parse(padded_over))

    def test_parse_modifier_duplicates_case_and_all_four_mods(self):
        for bad in ("ctrl+CTRL+M", "Alt+alt+F1", "Win+win+Space", "Shift+Ctrl+Shift+A", "Ctrl+Alt+Shift+Win+Ctrl+M"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))
        # 全 4 修飾キーの逆順が MOD_ORDER に正規化される
        mods, vk, canon = hotkey.parse("win + shift + alt + ctrl + backspace")
        self.assertEqual(mods, 0x0001 | 0x0002 | 0x0004 | 0x0008)
        self.assertEqual(vk, 0x08)
        self.assertEqual(canon, "Ctrl+Alt+Shift+Win+Backspace")

    def test_parse_f_key_boundaries_and_unmodified_named_keys(self):
        self.assertEqual(hotkey.parse("F1"), (0, 0x70, "F1"))
        self.assertEqual(hotkey.parse("f24"), (0, 0x87, "F24"))
        for bad in ("F0", "F-1", "F25", "F99", "Enter", "Tab", "Backspace", "Delete", "Left", "Num0"):
            with self.subTest(bad=bad):
                self.assertIsNone(hotkey.parse(bad))

    def test_clean_bindings_huge_dict_and_non_string_keys_values(self):
        huge = {f"unknown_{i}": "Ctrl+Alt+M" for i in range(5000)}
        huge[123] = "F1"  # type: ignore[index]
        huge["mute"] = "  shift + ctrl + num9  "
        huge["hide"] = "Ctrl+Shift+Num9"  # mute と同じ正規表現なので落ちる
        huge["replay"] = ["F9"]
        self.assertEqual(hotkey.clean_bindings(huge), {"mute": "Ctrl+Shift+Num9"})

    def test_hotkey_service_mocked_apply_errors_and_conflict(self):
        svc = hotkey.HotkeyService(lambda n: None)
        fake_user32 = mock.Mock()
        # 1 回目成功、2 回目失敗(他アプリ競合)
        fake_user32.RegisterHotKey.side_effect = [1, 0]
        with mock.patch.object(hotkey.ctypes, "windll", create=True) as windll:
            windll.user32 = fake_user32
            errs = svc._apply({"mute": "Ctrl+Alt+M", "hide": "F9", "replay": "A", "bogus": "F10"})
            self.assertEqual(svc.active, {"mute": "Ctrl+Alt+M"})
            self.assertIn("hide", errs)
            self.assertIn("replay", errs)
            self.assertIn("bogus", errs)
            # 入れ替え時に旧 ID が UnregisterHotKey される
            fake_user32.RegisterHotKey.side_effect = None
            fake_user32.RegisterHotKey.return_value = 1
            errs2 = svc._apply({})
            self.assertEqual(errs2, {})
            self.assertEqual(svc.active, {})
            fake_user32.UnregisterHotKey.assert_called_once_with(None, 1)

    def test_hotkey_service_set_bindings_timeout(self):
        svc = hotkey.HotkeyService(lambda n: None)
        svc._thread = mock.Mock()  # start() を抑止してキューを処理するスレッドなしで呼ぶ
        svc._tid = 12345
        with mock.patch.object(hotkey.ctypes, "windll", create=True) as windll:
            windll.user32.PostThreadMessageW.return_value = 1
            errs = svc.set_bindings({"mute": "Ctrl+Alt+M"}, timeout=0.05)
        self.assertIn("mute", errs)
        self.assertIn("タイムアウト", errs["mute"])

    def test_clean_bindings_deduplicates_same_vk_aliases(self):
        # F1 / F01 / 全角 F１ はすべて同じ仮想キー(VK_F1=0x70)なので、複数アクションに重複登録できてはならない
        b = hotkey.clean_bindings({"mute": "F1", "hide": "F01", "replay": "F\uff11"})
        self.assertEqual(b, {"mute": "F1"})

    def test_hotkey_service_stop_clears_ready_event_for_restart(self):
        svc = hotkey.HotkeyService(lambda n: None)
        svc._thread = mock.Mock()
        svc._tid = 999
        svc._ready.set()
        with mock.patch.object(hotkey.ctypes, "windll", create=True) as windll:
            windll.user32.PostThreadMessageW.return_value = 1
            svc.stop()
        # stop() 後に _ready がクリアされていれば、再 start() 時に新スレッドの _tid 初期化を正しく待てる
        self.assertFalse(svc._ready.is_set())


# ==========================================================================
# 2. recorder.py: select_replay / prune / concat_list_text / clean_replay_seconds / build_args
# ==========================================================================
class RecorderAdversarialTests(unittest.TestCase):
    def test_clean_replay_seconds_extreme_and_midpoint_values(self):
        cases = [
            (0, 0),
            (-0.0, 0),
            (-1, 0),
            (-1e300, 0),
            (float("inf"), 0),
            (float("-inf"), 0),
            (float("nan"), 0),
            (100000, 120),
            (100001, 0),
            (10 ** 30, 0),
            (7.5, 0),       # 0 と 15 のちょうど中間は小さい方
            (22.5, 15),     # 15 と 30 のちょうど中間
            (45, 30),       # 30 と 60 のちょうど中間
            (90, 60),       # 60 と 120 のちょうど中間
            (90.001, 120),
            (False, 0),
            (True, 0),
            (complex(30, 0), 0),
            ("15", 0),
            (b"30", 0),
            ([30], 0),
            ({"s": 30}, 0),
        ]
        for val, expected in cases:
            with self.subTest(val=val):
                self.assertEqual(recorder.clean_replay_seconds(val), expected)

    def test_select_replay_exact_boundary_negative_huge_and_tied_mtime(self):
        now = 10_000.0
        p_old = Path("rb_old.ts")
        p_exact = Path("rb_exact.ts")
        p_tie_b = Path("rb_b.ts")
        p_tie_a = Path("rb_a.ts")
        p_future = Path("rb_future.ts")
        files = [
            (now - 12.0001, p_old),
            (now - 12.0, p_exact),      # seconds=10 -> cutoff = now - 10 - 2 = now - 12 (ちょうど境界)
            (now - 5.0, p_tie_b),
            (now - 5.0, p_tie_a),       # 同じ更新時刻: パス名順
            (now + 100.0, p_future),    # 未来の時刻
        ]
        sel = recorder.select_replay(files, 10, now)
        self.assertEqual(sel, [p_exact, p_tie_a, p_tie_b, p_future])
        # 負の秒数
        self.assertEqual(recorder.select_replay(files, -10, now), [p_future])
        # 巨大な秒数
        self.assertEqual(recorder.select_replay(files, 10 ** 12, now), [p_old, p_exact, p_tie_a, p_tie_b, p_future])

    def test_prune_exact_boundary_and_errors(self):
        with tempfile.TemporaryDirectory() as d:
            ring = Path(d)
            now = 20_000.0
            keep = 15.0
            limit = keep + recorder.RING_EXTRA_SEC  # 27.0
            p_keep = ring / "rb_keep.ts"
            p_drop = ring / "rb_drop.ts"
            p_keep.write_bytes(b"a")
            p_drop.write_bytes(b"b")
            os.utime(p_keep, (now - limit, now - limit))             # ちょうど境界: 消さない (now - mt == limit)
            os.utime(p_drop, (now - limit - 0.5, now - limit - 0.5)) # 境界超え: 消す
            removed = recorder.prune(ring, keep, now)
            self.assertEqual(removed, 1)
            self.assertTrue(p_keep.exists())
            self.assertFalse(p_drop.exists())

    def test_concat_list_text_escapes_quotes_unicode_and_rejects_newline_injection(self):
        # Unicode とクォートとバックスラッシュ
        txt = recorder.concat_list_text([Path("C:\\録画フォルダ\\a'b'c\\日本語.ts")])
        self.assertEqual(txt, "file 'C:/録画フォルダ/a'\\''b'\\''c/日本語.ts'\n")
        # 改行を含むパスが複数行(concat ディレクティブ注入)にならないこと
        injected = Path("C:/tmp/evil.ts'\nfile '/etc/passwd")
        with self.assertRaises(ValueError):                           # 改行を含むパスは、受けない(別の行を、足されないように)
            recorder.concat_list_text([injected])

    def test_build_args_spaces_percent_and_unicode_paths(self):
        out_mp4 = Path("C:/Users/テスト ユーザー/Videos/100% テスト/20260101-000000.mp4")
        ring = Path("C:/tmp/dir with space 100% %Y/replay")
        args = recorder.build_args("C:/Program Files/ffmpeg/ffmpeg.exe", 18554, out_mp4, ring)
        self.assertEqual(args[0], "C:/Program Files/ffmpeg/ffmpeg.exe")
        self.assertIn(str(out_mp4), args)
        self.assertIn("rb_%Y%m%d-%H%M%S.ts", args)
        # ring の親ディレクトリ自体は引数に含まれない(cwd で渡す前提)
        self.assertNotIn(str(ring), args)
        # 再エンコードしていない
        self.assertEqual(args.count("-c"), 2)
        for i, tok in enumerate(args):
            if tok == "-c":
                self.assertEqual(args[i + 1], "copy")

    def test_videos_dir_falls_back_when_userprofile_empty(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": ""}):
            p = recorder.videos_dir()
            self.assertEqual(p.name, "VRChat画面配信")
            self.assertEqual(p.parent.name, "Videos")
            self.assertEqual(p.parent.parent, Path.home())


# ==========================================================================
# 3. relay.py: 状態遷移・二重 start・live=False 時の retry
# ==========================================================================
class RelayAdversarialTests(unittest.TestCase):
    def test_relay_start_twice_kills_previous_process(self):
        p1 = mock.Mock()
        p1.poll.return_value = None
        p2 = mock.Mock()
        p2.poll.return_value = None
        procs = iter([p1, p2])
        r = relay.Relay("rec", lambda: next(procs), now=lambda: 10.0)
        self.assertTrue(r.start())
        self.assertTrue(r.start())
        # 古い子プロセス p1 を放置(リーク)せず停止していること
        p1.kill.assert_called_once()

    def test_relay_retry_when_not_live_leaves_clean_state(self):
        t = [100.0]
        p = mock.Mock()
        p.poll.return_value = 1  # 即終了
        r = relay.Relay("rec", lambda: p, now=lambda: t[0])
        r.start()
        self.assertEqual(r.tick(True), "down")
        self.assertGreater(r.retry_at, 100.0)
        t[0] = r.retry_at + 1.0
        # 配信が落ちている(live=False)タイミングで retry_at 到達: つなぎ直しは、配信が戻るまで、待つ(予約は、消さない)
        self.assertEqual(r.tick(False), "")
        self.assertIsNone(r.proc)
        self.assertGreater(r.retry_at, 0)
        # 配信が戻れば、つなぎ直す(取り残されない)
        q = mock.Mock()
        q.poll.return_value = None
        r.spawn = lambda: q
        r.tick(True)
        self.assertIs(r.proc, q)
        self.assertEqual(r.retry_at, 0.0)


# ==========================================================================
# 4. Settings.from_dict & fx_filter: あらゆる型・bool の罠・ffmpeg 式構文
# ==========================================================================
class SettingsAndFxAdversarialTests(unittest.TestCase):
    def test_from_dict_rejects_booleans_for_int_fx_and_replay_fields(self):
        # Python では isinstance(True, int) == True のため、bool が整数に化けてはならない
        s = engine.Settings.from_dict({
            "fx_brightness": True,
            "fx_contrast": False,
            "fx_saturation": False,
            "fx_gamma": False,
            "fx_sharpen": True,
            "replay_seconds": True,
            "record": 1,               # int は bool として拒否されるべき
        })
        self.assertEqual(s.fx_brightness, 0)
        self.assertEqual(s.fx_contrast, 100)
        self.assertEqual(s.fx_saturation, 100)
        self.assertEqual(s.fx_gamma, 100)
        self.assertEqual(s.fx_sharpen, 0)
        self.assertEqual(s.replay_seconds, 0)
        self.assertFalse(s.record)

    def test_from_dict_hostile_types_for_all_new_fields(self):
        bad_vals = [None, "", "abc", [], {}, object(), float("nan"), float("inf"), float("-inf"), -10 ** 30, 10 ** 30]
        for bad in bad_vals:
            with self.subTest(bad=repr(bad)):
                s = engine.Settings.from_dict({
                    "fx_brightness": bad,
                    "fx_contrast": bad,
                    "fx_saturation": bad,
                    "fx_gamma": bad,
                    "fx_sharpen": bad,
                    "record": bad,
                    "replay_seconds": bad,
                    "hotkeys": bad,
                })
                self.assertTrue(-50 <= s.fx_brightness <= 50)
                self.assertTrue(50 <= s.fx_contrast <= 150)
                self.assertTrue(0 <= s.fx_saturation <= 200)
                self.assertTrue(50 <= s.fx_gamma <= 200)
                self.assertTrue(0 <= s.fx_sharpen <= 100)
                self.assertIsInstance(s.record, bool)
                self.assertIn(s.replay_seconds, recorder.REPLAY_CHOICES)
                self.assertIsInstance(s.hotkeys, dict)

    def test_fx_filter_never_breaks_ffmpeg_syntax_across_valid_grid(self):
        # 端と中間値の全組み合わせで、カンマ・単一引用符・数値書式(nan/inf/科学表記なし)・eq なしを検証
        for b in (-50, -1, 0, 1, 50):
            for c in (50, 100, 150):
                for sat in (0, 100, 200):
                    for g in (50, 100, 200):
                        for sh in (0, 1, 100):
                            fx = engine.fx_filter(engine.Settings(
                                fx_brightness=b, fx_contrast=c, fx_saturation=sat, fx_gamma=g, fx_sharpen=sh
                            ))
                            if (b, c, sat, g, sh) == (0, 100, 100, 100, 0):
                                self.assertEqual(fx, "")
                                continue
                            self.assertTrue(fx.startswith(","))
                            self.assertNotIn("eq=", fx)
                            self.assertNotIn("nan", fx.lower())
                            self.assertNotIn("inf", fx.lower())
                            # 単一引用符は必ず偶数個(閉じており、括弧も均衡)
                            self.assertEqual(fx.count("'") % 2, 0, fx)
                            self.assertEqual(fx.count("("), fx.count(")"), fx)
                            self.assertNotIn(",,", fx)
                            self.assertNotIn(";", fx)

    def test_fx_filter_direct_settings_with_zero_gamma_does_not_crash(self):
        # from_dict を経ずに Settings(fx_gamma=0) を直接渡した場合の ZeroDivisionError 耐性
        fx = engine.fx_filter(engine.Settings(fx_gamma=0))
        self.assertIsInstance(fx, str)
        self.assertNotIn("inf", fx.lower())
        self.assertNotIn("nan", fx.lower())


# ==========================================================================
# 5. Streamer: toggle_mute / toggle_hide / save_replay / _save_replay_worker / _rec_tick / _teardown
# ==========================================================================
class StreamerControlAndRecordingTests(unittest.TestCase):
    def _live_streamer(self, **settings_kw) -> engine.Streamer:
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings(**settings_kw)
        return s

    def test_toggle_mute_after_stop_and_exception_propagates_without_corrupting_state(self):
        s = self._live_streamer(audio_device=engine.AUTO_AUDIO)
        s.phase = "idle"
        self.assertEqual(s.toggle_mute(), (False, "配信中ではありません"))
        s.phase = "stopping"
        self.assertEqual(s.toggle_mute(), (False, "配信中ではありません"))
        s.phase = "live"
        s.change_audio = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            s.toggle_mute()
        self.assertFalse(s._muted)

    def test_toggle_mute_concurrent_calls_do_not_clobber_previous_audio(self):
        # 2 スレッドから同時に toggle_mute したとき _mute_prev が "" に潰されないこと
        s = self._live_streamer(audio_device="loopback:Main")
        gate = threading.Event()
        entered = threading.Event()

        def slow_change(dev, **kw):
            entered.set()
            gate.wait(2.0)
            s.settings = engine.replace(s.settings, audio_device=dev)
            return True, ""

        s.change_audio = slow_change
        res = []
        t1 = threading.Thread(target=lambda: res.append(s.toggle_mute()))
        t2 = threading.Thread(target=lambda: res.append(s.toggle_mute()))
        t1.start()
        self.assertTrue(entered.wait(1.0))
        t2.start()
        time.sleep(0.05)
        gate.set()
        t1.join(3)
        t2.join(3)
        self.assertEqual(len(res), 2)
        # 2 回トグルされたので元に戻り、かつ audio_device も元の "loopback:Main" に戻っているべき
        self.assertFalse(s._muted)
        self.assertEqual(s.settings.audio_device, "loopback:Main")

    def test_toggle_hide_when_show_idle_raises_does_not_stick_hidden(self):
        s = self._live_streamer(source="window")
        wc = mock.Mock()
        wc.hwnd = 42
        wc.show_idle.side_effect = OSError("wincap dead")
        s._wincap = wc
        try:
            s.toggle_hide()
        except OSError:
            pass
        # show_idle が失敗したのに _hidden が True のまま固着してはいけない
        self.assertFalse(s._hidden)

    def test_toggle_hide_refused_for_monitor_and_music_and_stopped(self):
        for src in ("monitor", "music", "test"):
            s = self._live_streamer(source=src)
            ok, msg = s.toggle_hide()
            self.assertFalse(ok)
            self.assertIn("ウィンドウ", msg)
        s = self._live_streamer(source="window")
        s._wincap = mock.Mock(hwnd=9)
        s.phase = "stopping"
        self.assertFalse(s.toggle_hide()[0])

    def test_save_replay_double_call_concurrent_only_one_worker_runs(self):
        s = self._live_streamer(replay_seconds=30)
        s._rec.state = "ok"
        with tempfile.TemporaryDirectory() as d:
            s._replay_dir = Path(d)
            fake_files = [Path(d) / "rb_1.ts"]
            started = []
            # select_replay を遅くして、2 つの呼び出しが、重なる時間を、長くする(検査と印付けが、一度に行われないと、両方が通ってしまう)
            def slow_select(files, sec):
                time.sleep(0.3)
                return fake_files

            with mock.patch.object(recorder, "ring_files", return_value=[(time.time(), fake_files[0])]), \
                    mock.patch.object(recorder, "select_replay", side_effect=slow_select), \
                    mock.patch.object(s, "_save_replay_worker", side_effect=lambda f, g=None: started.append(f)):
                out = []
                t1 = threading.Thread(target=lambda: out.append(s.save_replay()))
                t2 = threading.Thread(target=lambda: out.append(s.save_replay()))
                t1.start()
                t2.start()
                t1.join(3)
                t2.join(3)
            ok_count = sum(1 for ok, _ in out if ok)
            self.assertEqual(ok_count, 1, f"同時呼び出しで両方受け付けられた: {out}")
            self.assertEqual(len(started), 1)

    def test_save_replay_worker_handles_timeout_nonzero_and_zero_byte_output(self):
        s = self._live_streamer(replay_seconds=30)
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", None)
        with tempfile.TemporaryDirectory() as d:
            out_dir = Path(d)
            # 1) subprocess.TimeoutExpired
            with mock.patch.object(recorder, "videos_dir", return_value=out_dir), \
                    mock.patch.object(recorder, "free_bytes", return_value=10 ** 12), \
                    mock.patch.object(engine.subprocess, "run", side_effect=subprocess.TimeoutExpired("ff", 120)):
                s._replay_busy = True
                s._save_replay_worker([out_dir / "a.ts"])
            self.assertFalse(s._replay_busy)
            self.assertIn("保存できません", s._replay_error)
            self.assertEqual(s._replay_saved, 0)

            # 2) returncode == 0 だが 0 バイト出力
            def write_empty(args, **kw):
                Path(args[-1]).write_bytes(b"")
                return subprocess.CompletedProcess(args, 0, b"", b"")
            with mock.patch.object(recorder, "videos_dir", return_value=out_dir), \
                    mock.patch.object(recorder, "free_bytes", return_value=10 ** 12), \
                    mock.patch.object(engine.subprocess, "run", side_effect=write_empty):
                s._replay_busy = True
                s._save_replay_worker([out_dir / "a.ts"])
            self.assertFalse(s._replay_busy)
            self.assertEqual(s._replay_saved, 0)
            self.assertIn("保存できません", s._replay_error)

    def test_teardown_removes_replay_dir_and_resets_recorder_process(self):
        s = self._live_streamer(record=True, replay_seconds=30)
        with tempfile.TemporaryDirectory() as d:
            rdir = Path(d) / "replay"
            rdir.mkdir()
            (rdir / "rb_001.ts").write_bytes(b"data")
            s._replay_dir = rdir
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None
            s._rec.proc = fake_proc
            s._rec.state = "ok"
            s._teardown()
            self.assertFalse(rdir.exists())
            self.assertIsNone(s._replay_dir)
            fake_proc.kill.assert_called_once()
            self.assertEqual(s._rec.state, "off")
            self.assertIsNone(s._rec.proc)

    def test_teardown_also_cleans_replay_list_file_if_created(self):
        s = self._live_streamer(replay_seconds=30)
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", None)
        with tempfile.TemporaryDirectory() as d:
            inst = Path(d) / "inst"
            inst.mkdir()
            out_dir = Path(d) / "videos"
            rdir = inst / "replay"
            rdir.mkdir()
            s._replay_dir = rdir

            def fake_run(args, **kw):
                Path(args[-1]).write_bytes(b"mp4")
                return subprocess.CompletedProcess(args, 0, b"", b"")

            with mock.patch.object(engine.paths, "instance_dir", return_value=inst), \
                    mock.patch.object(recorder, "videos_dir", return_value=out_dir), \
                    mock.patch.object(recorder, "free_bytes", return_value=10 ** 12), \
                    mock.patch.object(engine.subprocess, "run", side_effect=fake_run):
                s._replay_busy = True
                s._save_replay_worker([rdir / "rb_1.ts"])
                s._teardown()
            self.assertFalse(rdir.exists())
            self.assertFalse((inst / "replay_list.txt").exists(), "一時ファイル replay_list.txt が残っている")

    def test_start_recording_mkdir_failure_sets_warning_and_stays_off(self):
        s = self._live_streamer(record=True)
        with mock.patch.object(recorder, "videos_dir", return_value=Path("C:/fake/videos")), \
                mock.patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            s._start_recording(engine.Settings(record=True))
        self.assertIn("rec", s.warnings)
        self.assertIn("PermissionError", s.warnings["rec"])
        self.assertEqual(s._rec.state, "off")

    def test_rec_view_and_snapshot_shapes(self):
        s = self._live_streamer(record=False, replay_seconds=0)
        snap = s.snapshot()
        self.assertEqual(snap["rec"]["on"], False)
        self.assertEqual(snap["rec"]["state"], "off")
        self.assertEqual(snap["muted"], False)
        self.assertEqual(snap["hidden"], False)
        self.assertEqual(snap["video"], {"fps": "", "speed": "", "drop": 0, "dup": 0, "speed_now": None})
        # stats に異常文字列が入っても _video_stats は落ちない
        s.stats = {"fps": "N/A", "speed": "0.0x", "drop_frames": "nan", "dup_frames": None}
        # drop_frames="nan" で int(float("nan")) が ValueError を投げて 0 になるか、None で TypeError にならないか
        vs = s._video_stats()
        self.assertEqual(vs["drop"], 0)
        self.assertEqual(vs["dup"], 0)

    def test_save_replay_worker_from_previous_stream_does_not_corrupt_new_stream(self):
        s = self._live_streamer(replay_seconds=30)
        s._gen = 1
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", None)
        with tempfile.TemporaryDirectory() as d:
            out_dir = Path(d)
            entered = threading.Event()
            release = threading.Event()

            def slow_run(args, **kw):
                entered.set()
                release.wait(2.0)
                Path(args[-1]).write_bytes(b"old_mp4")
                return subprocess.CompletedProcess(args, 0, b"", b"")

            with mock.patch.object(recorder, "videos_dir", return_value=out_dir), \
                    mock.patch.object(recorder, "free_bytes", return_value=10 ** 12), \
                    mock.patch.object(engine.subprocess, "run", side_effect=slow_run):
                s._replay_busy = True
                t = threading.Thread(target=s._save_replay_worker, args=([out_dir / "old.ts"],))
                t.start()
                self.assertTrue(entered.wait(1.0))
                # 旧配信が停止され、新配信(gen=2)が開始された状態を模擬
                s._gen = 2
                s._replay_saved = 0
                s._replay_last = ""
                s._replay_busy = True  # 新配信が別リプレイを保存中
                release.set()
                t.join(3)
            # 旧配信のワーカーが新配信の saved/last/busy を上書きしてはいけない
            self.assertEqual(s._replay_saved, 0)
            self.assertEqual(s._replay_last, "")
            self.assertTrue(s._replay_busy)

    def test_change_audio_while_muted_clears_muted_flag(self):
        s = self._live_streamer(source="monitor", audio_device=engine.AUTO_AUDIO)
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", {"fmt": "s32le", "defaultSampleRate": 48000, "maxInputChannels": 2})
        fake_ff = mock.Mock()
        fake_ff.poll.return_value = None
        fake_ff.stdin = mock.Mock(buffer=mock.Mock())
        s._procs["ffmpeg"] = fake_ff
        fake_feeder = mock.Mock()
        with mock.patch.object(s, "_resolve_audio", side_effect=lambda req, ff: (req, {"fmt": "s32le", "defaultSampleRate": 48000, "maxInputChannels": 2})), \
                mock.patch.object(engine, "make_feeder", return_value=fake_feeder):
            self.assertEqual(s.toggle_mute(), (True, "ミュートしました"))
            self.assertTrue(s._muted)
            # ミュート中に別の音声(無音以外)へ切り替えたらミュート状態は解除されるべき
            ok, _ = s.change_audio(engine.AUTO_AUDIO)
            self.assertTrue(ok)
            self.assertFalse(s._muted)


# ==========================================================================
# 6. server.py: /api/control, /api/open-videos, _hk_view, autostart
# ==========================================================================
class ServerAdversarialTests(ServerTestBase):
    def test_control_wrong_methods_and_malformed_or_huge_bodies(self):
        # GET は 404
        self.assertEqual(self.req("GET", "/api/control")[0], 404)
        # 不正な JSON
        self.assertEqual(self.req("POST", "/api/control", b"{bad json")[0], 400)
        # JSON 配列(dict でない)
        self.assertEqual(self.req("POST", "/api/control", b'["mute"]')[0], 400)
        # 巨大本文 (> 64KB)
        big = ('{"action":"mute","pad":"' + "x" * (server.MAX_BODY + 100) + '"}').encode()
        self.assertEqual(self.req("POST", "/api/control", big)[0], 400)
        # Content-Type なし
        self.assertEqual(self.req("POST", "/api/control", {"action": "mute"}, ctype=False)[0], 403)
        # Host 偽装
        self.assertEqual(self.req("POST", "/api/control", {"action": "mute"}, host="evil.example")[0], 403)

    def test_open_videos_auth_method_huge_body_and_os_error(self):
        self.assertEqual(self.req("GET", "/api/open-videos")[0], 404)
        self.assertEqual(self.req("POST", "/api/open-videos", {}, token=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/open-videos", {}, headers={"Origin": "http://evil.local"})[0], 403)
        self.assertEqual(self.req("POST", "/api/open-videos", {}, ctype=False)[0], 403)
        big = ('{"p":"' + "a" * (server.MAX_BODY + 10) + '"}').encode()
        self.assertEqual(self.req("POST", "/api/open-videos", big)[0], 400)
        with mock.patch.object(server.os, "startfile", side_effect=OSError("no explorer"), create=True), \
                mock.patch.object(recorder, "videos_dir", return_value=Path(self.tmp.name) / "vids"):
            st, d, _, _ = self.req("POST", "/api/open-videos", {})
            self.assertEqual(st, 500)
            self.assertFalse(d["ok"])

    def test_hk_view_repeated_start_stop_cycles_and_registration_failure(self):
        calls = []
        fail_next = [True]

        def fake_set(b, timeout=3.0):
            calls.append(dict(b))
            if b and fail_next[0]:
                fail_next[0] = False
                self.app.hk.active = {}
                return {"mute": "ほかのアプリが、同じキーを使っています"}
            self.app.hk.active = dict(b)
            return {}

        self.app.hk.set_bindings = fake_set
        self.app.settings = engine.replace(self.app.settings, hotkeys={"mute": "Ctrl+Alt+M"})
        for cycle in range(3):
            self.streamer.phase = "live"
            st, d, _, _ = self.req("GET", "/api/state")
            self.assertEqual(st, 200)
            if cycle == 0:
                self.assertIn("mute", d["hotkeys"]["errors"])
                self.assertEqual(d["hotkeys"]["active"], {})
            else:
                self.assertEqual(d["hotkeys"]["errors"], {})
                self.assertEqual(d["hotkeys"]["active"], {"mute": "Ctrl+Alt+M"})
            self.streamer.phase = "idle"
            st, d, _, _ = self.req("GET", "/api/state")
            self.assertEqual(st, 200)
            self.assertEqual(d["hotkeys"]["active"], {})
            self.assertEqual(d["hotkeys"]["errors"], {})
        self.assertEqual(calls, [{"mute": "Ctrl+Alt+M"}, {}, {"mute": "Ctrl+Alt+M"}, {}, {"mute": "Ctrl+Alt+M"}, {}])

    def test_hk_view_survives_exception_from_set_bindings(self):
        # HotkeyService.set_bindings が予期せず例外を投げても /api/state 全体が 500 にならないこと
        self.app.hk.set_bindings = mock.Mock(side_effect=OSError("win32 failure"))
        self.app.settings = engine.replace(self.app.settings, hotkeys={"mute": "F12"})
        self.streamer.phase = "live"
        st, d, _, _ = self.req("GET", "/api/state")
        self.assertEqual(st, 200)

    def test_autostart_does_not_overwrite_settings_while_live(self):
        self.app.profiles.save("夜用", {"preset": "compat", "record": True})
        self.app.settings = engine.Settings(preset="quality", record=False)
        self.streamer.phase = "live"
        self.app.autostart("夜用", False)
        # 配信中は設定を書き換えないはず(_profile_apply は 409 で拒否している)
        self.assertEqual(self.app.settings.preset, "quality")
        self.assertFalse(self.app.settings.record)

    def test_autostart_set_only_applies_profile_without_starting_stream(self):
        self.app.profiles.save("テスト枠", {"preset": "compat", "fx_brightness": 15, "replay_seconds": 60})
        self.app.autostart("テスト枠", False)
        self.assertEqual(self.app.settings.preset, "compat")
        self.assertEqual(self.app.settings.fx_brightness, 15)
        self.assertEqual(self.app.settings.replay_seconds, 60)
        self.assertIsNone(self.streamer.started_with)


# ==========================================================================
# 7. UI 静的検査: ID 重複・CSP・新機能での innerHTML 不使用・aria-label・ホットキー JS 検査
# ==========================================================================
class UiObsFeaturesStaticTests(unittest.TestCase):
    def test_new_sections_and_controls_exist_with_unique_ids(self):
        ids = re.findall(r'\bid="([^"]+)"', HTML)
        self.assertEqual(len(ids), len(set(ids)))
        for required in (
            "fx-group", "fx-brightness", "fx-contrast", "fx-saturation", "fx-gamma", "fx-sharpen", "btn-fx-reset",
            "page-record", "lock-record", "set-record", "set-replay", "btn-open-videos",
            "page-hotkeys", "lock-hotkeys", "hk-mute", "hk-hide", "hk-replay",
            "live-controls", "live-stats", "rec-row", "rec-text", "btn-replay", "btn-mute", "btn-hide",
        ):
            self.assertIn(required, ids, required)

    def test_new_fx_sliders_and_hotkey_inputs_have_accessible_labels_and_ranges(self):
        expected_ranges = {
            "fx-brightness": ("-50", "50"),
            "fx-contrast": ("50", "150"),
            "fx-saturation": ("0", "200"),
            "fx-gamma": ("50", "200"),
            "fx-sharpen": ("0", "100"),
        }
        for fid, (mn, mx) in expected_ranges.items():
            m = re.search(rf'<input[^>]*\bid="{fid}"[^>]*>', HTML)
            self.assertIsNotNone(m, fid)
            tag = m.group(0)
            self.assertIn('aria-label="', tag, fid)
            self.assertIn(f'min="{mn}"', tag, fid)
            self.assertIn(f'max="{mx}"', tag, fid)
        for hk in ("hk-mute", "hk-hide", "hk-replay"):
            m = re.search(rf'<input[^>]*\bid="{hk}"[^>]*>', HTML)
            self.assertIsNotNone(m, hk)
            self.assertIn('aria-label="', m.group(0), hk)
            self.assertIn("readonly", m.group(0), hk)
        for act in ("mute", "hide", "replay"):
            m = re.search(rf'<button[^>]*data-clear="{act}"[^>]*>', HTML)
            self.assertIsNotNone(m, act)
            self.assertIn('aria-label="', m.group(0), act)

    def test_no_innerhtml_in_new_obs_feature_js_block(self):
        m = re.search(r"/\* -+ 映像の補正・録画・ホットキー・緊急の操作 -+ \*/(.*?)/\*\* TopazChat", JS, re.S)
        self.assertIsNotNone(m)
        block = m.group(1)
        self.assertNotIn("innerHTML", block)
        self.assertNotIn("outerHTML", block)
        self.assertNotIn("insertAdjacentHTML", block)

    def test_csp_has_no_unsafe_directives_in_server(self):
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        m = re.search(r'csp\s*=\s*\((.*?)\)', src, re.S)
        self.assertIsNotNone(m)
        csp = m.group(1)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)

    def test_hotkey_keydown_updates_focused_input_display(self):
        # ホットキー入力欄はフォーカス中に keydown を受けて値を更新する。
        # renderHotkeys() が activeElement !== el で書き換えを抑止しているため、
        # keydown 側で el.value を更新するか、renderHotkeys が readonly 欄の値を反映する必要がある。
        m_kd = re.search(r"HK_NAMES\.forEach\(n => \{(.*?)\}\);", JS, re.S)
        m_rn = re.search(r"function renderHotkeys\(\) \{(.*?)\n\}", JS, re.S)
        self.assertIsNotNone(m_kd)
        self.assertIsNotNone(m_rn)
        kd_updates = "el.value" in m_kd.group(1)
        rn_unconditional = "if (document.activeElement !== el) el.value" not in m_rn.group(1)
        self.assertTrue(kd_updates or rn_unconditional,
                        "フォーカス中にホットキーを入力しても入力欄(el.value)の表示が更新されない")

    def test_hotkey_keydown_allows_modified_delete_and_backspace(self):
        # hkFromEvent は Delete をサポートしているが、keydown が修飾キーの有無を見ずに Delete を消去扱いしていないか
        m_kd = re.search(r"HK_NAMES\.forEach\(n => \{(.*?)\}\);", JS, re.S)
        self.assertIsNotNone(m_kd)
        body = m_kd.group(1)
        # 修飾キー付き Delete (Ctrl+Delete 等) を誤って消去ブランチに入れないこと
        m_clear = re.search(r"if\s*\((.*?Delete.*?)\)\s*\{", body)
        self.assertIsNotNone(m_clear)
        cond = m_clear.group(1)
        self.assertTrue(
            any(tok in cond for tok in ("ctrlKey", "altKey", "shiftKey", "metaKey")),
            f"Delete/Backspace 消去判定が修飾キーを確認していない: {cond}"
        )


if __name__ == "__main__":
    unittest.main()
