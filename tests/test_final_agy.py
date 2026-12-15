"""最終版の敵対的テスト(TopazChat・回線テスト・設定セット・UI の新しい部分)。

既存のテスト(test_topaz / test_speedtest / test_profiles / test_server3 / test_ui)と重複しない観点で、
Unicode 偽装・境界値・競合・状態遷移の不整合・異常な HTTP 入力・静的検査を網羅する。
ネットワーク・実バイナリは使わない。
"""
from __future__ import annotations

import http.client
import io
import json
import math
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import profiles  # noqa: E402
import server  # noqa: E402
import speedtest  # noqa: E402
import topaz  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

UI = ROOT / "ui"
HTML = (UI / "index.html").read_text(encoding="utf-8")
JS = (UI / "app.js").read_text(encoding="utf-8")


class FakeProc:
    def __init__(self, code=None, kill_exc=None, close_exc=None):
        self.code = code
        self.killed = False
        self.kill_exc = kill_exc
        self.stdin = None
        self.stdout = _FakePipe(close_exc)
        self.stderr = _FakePipe(close_exc)

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True
        if self.kill_exc is not None:
            raise self.kill_exc
        self.code = -9


class _FakePipe:
    def __init__(self, close_exc=None):
        self.closed = False
        self.close_exc = close_exc

    def close(self):
        self.closed = True
        if self.close_exc is not None:
            raise self.close_exc


def make_live_streamer(key: str = "MyKey_1", encoder: str = "h264_nvenc") -> engine.Streamer:
    s = engine.Streamer()
    s.phase = "live"
    s._gen = 1
    s.settings = engine.Settings(topaz=True, topaz_key=key)
    s.ports = engine.Ports(8554, 8888, 8889)
    s._ffmpeg_ctx = ("ffmpeg", s.settings, encoder, None)
    return s


# ==========================================================================
# 1. topaz.py 敵対的テスト
# ==========================================================================
class TopazAdversarialTests(unittest.TestCase):
    def test_clean_key_rejects_unicode_confusables_and_combining_marks(self):
        confusables = [
            "key\u212a",         # ケルビン記号 K (U+212A)
            "\u212aey",          # 先頭にケルビン記号
            "\u0391BC",          # ギリシャ大文字 Alpha (U+0391)
            "\u0430bc",          # キリル小文字 a (U+0430)
            "a\u0301",           # 結合文字 (a + acute)
            "\uff21\uff22\uff23",  # 全角 ABC
            "\uff11\uff12\uff13",  # 全角数字 123
            "\u0661\u0662\u0663",  # アラビア・インド数字
            "ab\u200bcd",        # ゼロ幅スペース
            "\ufeffabc",         # BOM
            "ab\u202ecd",        # RLO (双方向制御)
            "a\u2010b",          # Unicode ハイフン (U+2010)
            "a\uff3fb",          # 全角アンダースコア
        ]
        for k in confusables:
            with self.subTest(key=repr(k)):
                self.assertEqual(topaz.clean_key(k), "")

    def test_clean_key_embedded_controls_and_trailing_newlines(self):
        # 埋め込みの制御文字・改行・NUL は拒否
        for bad in ("a\nb", "a\rb", "a\x00", "\x00a", "a\x0bb", "a\x0cb", "a\x1bb", "a\x7fb", "a\u2028b", "a\u2029b"):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(topaz.clean_key(bad), "")
        # 末尾改行は strip 後に検査されるため、改行が URL に残らないこと
        out = topaz.clean_key("validKey\r\n")
        self.assertEqual(out, "validKey")
        self.assertNotIn("\n", out)
        self.assertNotIn("\r", out)

    def test_clean_key_exact_length_boundaries(self):
        self.assertEqual(topaz.clean_key(""), "")
        self.assertEqual(topaz.clean_key("a"), "a")
        self.assertEqual(topaz.clean_key("a" * 63), "a" * 63)
        self.assertEqual(topaz.clean_key("a" * 64), "a" * 64)
        self.assertEqual(topaz.clean_key("  " + "a" * 64 + "  "), "a" * 64)
        self.assertEqual(topaz.clean_key("a" * 65), "")
        self.assertEqual(topaz.clean_key("  " + "a" * 65 + "  "), "")

    def test_video_args_exact_encoder_flags_and_tune_safety(self):
        nv = topaz.video_args("h264_nvenc")
        self.assertEqual(nv[nv.index("-c:v") + 1], "h264_nvenc")
        self.assertEqual(nv[nv.index("-tune") + 1], "hq")
        self.assertEqual(nv[nv.index("-preset") + 1], "p5")
        self.assertEqual(nv[nv.index("-spatial-aq") + 1], "0")
        self.assertEqual(nv[nv.index("-temporal-aq") + 1], "0")
        self.assertEqual(nv[nv.index("-forced_idr") + 1], "1")

        amf = topaz.video_args("h264_amf")
        self.assertEqual(amf[amf.index("-c:v") + 1], "h264_amf")
        self.assertEqual(amf[amf.index("-usage") + 1], "transcoding")
        self.assertEqual(amf[amf.index("-bf") + 1], "0")
        self.assertNotIn("-tune", amf)

        qsv = topaz.video_args("h264_qsv")
        self.assertEqual(qsv[qsv.index("-c:v") + 1], "h264_qsv")
        self.assertEqual(qsv[qsv.index("-look_ahead") + 1], "0")
        self.assertEqual(qsv[qsv.index("-bf") + 1], "0")
        self.assertNotIn("-tune", qsv)

        for fallback in ("libx264", "auto", "", "hevc_nvenc", "h264_nvenc "):
            x = topaz.video_args(fallback)
            self.assertEqual(x[x.index("-c:v") + 1], "libx264", fallback)
            self.assertEqual(x[x.index("-bf") + 1], "0", fallback)
            self.assertNotIn("-tune", x, fallback)

    def test_build_args_leading_hyphen_key_stays_inside_rtmp_url(self):
        # ハイフン始まりのキーは許可されるが、必ず rtmp://... のパス末尾に置かれオプション注入にならない
        args = topaz.build_args("ffmpeg", "libx264", 8554, "-filter_complex")
        self.assertEqual(args[-1], "rtmp://topaz.chat/live/-filter_complex")
        self.assertNotIn("-filter_complex", args[:-1])

    def test_build_args_rejects_non_string_and_unicode_keys(self):
        for bad in (None, 12345, b"key", ["key"], "key\u212a", "a\u0301", "a" * 65):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    topaz.build_args("ffmpeg", "libx264", 8554, bad)  # type: ignore[arg-type]

    def test_build_args_custom_port_and_stream_path(self):
        args = topaz.build_args("C:/ff/ffmpeg.exe", "h264_qsv", 19554, "My_Key-09", stream_path="custom")
        self.assertEqual(args[0], "C:/ff/ffmpeg.exe")
        self.assertEqual(args[args.index("-i") + 1], "rtsp://127.0.0.1:19554/custom")
        self.assertEqual(args[args.index("-rtsp_transport") + 1], "tcp")
        self.assertEqual(args[args.index("-pix_fmt") + 1], "yuv420p")
        self.assertIn("-force_key_frames", args)
        self.assertEqual(args[-1], "rtmp://topaz.chat/live/My_Key-09")


# ==========================================================================
# 2. Settings.from_dict と profiles.py 敵対的テスト
# ==========================================================================
class SettingsAndProfilesAdversarialTests(unittest.TestCase):
    def test_settings_from_dict_non_string_topaz_key_must_not_become_literal_key(self):
        # None / bool / int を渡したときに "None" や "True" が配信キーになってはならない
        for bad in (None, True, False, 12345, 0, 3.14):
            with self.subTest(bad=repr(bad)):
                s = engine.Settings.from_dict({"topaz_key": bad})
                self.assertEqual(s.topaz_key, "", f"topaz_key={bad!r} が {s.topaz_key!r} になった")

    def test_settings_from_dict_topaz_flag_extreme_types(self):
        for bad in (0, 1, "true", "True", "false", "", None, [], {}, float("nan"), object()):
            with self.subTest(bad=repr(bad)):
                self.assertFalse(engine.Settings.from_dict({"topaz": bad}).topaz)
        self.assertTrue(engine.Settings.from_dict({"topaz": True}).topaz)
        self.assertFalse(engine.Settings.from_dict({"topaz": False}).topaz)

    def test_settings_from_dict_inf_and_nan_numbers_do_not_crash(self):
        # JSON の 1e400 や Infinity / NaN で OverflowError 等で落ちてはならない
        cases = [
            {"fps": float("inf")},
            {"fps": float("-inf")},
            {"bitrate_kbps": float("inf")},
            {"height": float("nan")},
            {"monitor_index": float("inf")},
            {"audio_delay_ms": float("inf")},
            {"segment": float("nan")},
            {"segment": float("inf")},
            {"segment": float("-inf")},
        ]
        for d in cases:
            with self.subTest(d=d):
                s = engine.Settings.from_dict(d)
                self.assertFalse(math.isnan(s.segment))
                self.assertTrue(0.25 <= s.segment <= 2.0)
                self.assertTrue(10 <= s.fps <= 60)

    def test_profiles_clean_name_unicode_nfkc_expansion_and_separators(self):
        # NFKC 正規化で文字数が増える文字が MAX_NAME(24) を超えたら拒否
        self.assertEqual(profiles.clean_name("\u3231" * 9), "")   # ㈱ x 9 -> "(株)" x 9 = 27 文字
        self.assertEqual(profiles.clean_name("\ufb01" * 13), "")  # ﬁ x 13 -> "fi" x 13 = 26 文字
        self.assertEqual(profiles.clean_name("\ufb01" * 12), "fi" * 12)  # 24 文字ちょうどは許可
        # 行・段落区切り(Zl/Zp)・書式文字(Cf)・私用文字(Co)は除去
        self.assertEqual(profiles.clean_name("a\u2028b\u2029c"), "abc")
        self.assertEqual(profiles.clean_name("\ufeff\u200d\u2066テスト\u2069"), "テスト")
        self.assertEqual(profiles.clean_name("\ue000"), "")       # 私用文字のみ -> 空

    def test_profiles_extract_filters_sources_and_keeps_expected_fields(self):
        for src, expected_present in (("monitor", True), ("music", True), ("window", False), ("test", False), ("evil", False)):
            s = engine.Settings(source=src, window_hwnd=42, window_title="secret", auto_update=False,
                                topaz=True, topaz_key="k_1", mix={"game.exe": {"vol": 80, "mute": False}})
            d = profiles.extract(s)
            self.assertEqual("source" in d, expected_present, src)
            self.assertNotIn("window_hwnd", d)
            self.assertNotIn("window_title", d)
            self.assertNotIn("auto_update", d)
            self.assertEqual(d["mix"], {"game.exe": {"vol": 80, "mute": False}})

    def test_profiles_summarize_survives_corrupted_types(self):
        # 手で書き換えられた profiles.json の値で TypeError にならないこと
        bad_dicts = [
            {"preset": "custom", "bitrate_kbps": "6000", "height": "1080", "fps": "60"},
            {"preset": "custom", "bitrate_kbps": None, "height": None, "fps": None},
            {"preset": "custom", "bitrate_kbps": ["bad"]},
            {"preset": ["unhashable"]},
            {"preset": {"nested": 1}},
        ]
        for d in bad_dicts:
            with self.subTest(d=d):
                out = profiles.summarize(d)
                self.assertIsInstance(out, str)

    def test_profile_store_list_survives_tampered_settings_values(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "profiles.json"
            p.write_text(json.dumps({"version": 1, "profiles": [
                {"name": "壊れたカスタム", "settings": {"preset": "custom", "bitrate_kbps": "not-a-number"}},
                {"name": "壊れたプリセット", "settings": {"preset": ["list"]}},
            ]}), encoding="utf-8")
            store = profiles.ProfileStore(p)
            items = store.list()
            self.assertEqual(len(items), 2)

    def test_profile_store_concurrent_saves_lists_and_deletes(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "profiles.json"
            store = profiles.ProfileStore(p)
            errors: list[Exception] = []

            def worker(tid: int) -> None:
                try:
                    for i in range(15):
                        name = f"t{tid}_{i % 4}"
                        store.save(name, {"preset": "compat", "bitrate_kbps": 1000 + i})
                        store.list()
                        store.get(name)
                        if i % 3 == 0:
                            store.delete(name)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            items = store.list()
            self.assertLessEqual(len(items), profiles.MAX_PROFILES)
            self.assertFalse(p.with_suffix(".tmp").exists())
            # ファイルが有効な JSON のままであること
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                self.assertIsInstance(raw, dict)

    def test_profile_store_deeply_nested_invalid_utf8_and_huge_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "profiles.json"
            store = profiles.ProfileStore(p)

            # 1) 不正 UTF-8 バイト列
            p.write_bytes(b"\xff\xfe\x00\x80")
            self.assertEqual(store.list(), [])
            self.assertTrue(p.with_suffix(".bak").exists())

            # 2) 深くネストした JSON (RecursionError)
            p.write_text("[" * 2500 + "]" * 2500, encoding="utf-8")
            self.assertEqual(store.list(), [])

            # 3) 巨大な正常 JSON (2000 件) -> MAX_PROFILES に収まる
            huge = {"version": 1, "profiles": [{"name": f"p{i}", "settings": {"preset": "compat"}} for i in range(2000)]}
            p.write_text(json.dumps(huge), encoding="utf-8")
            self.assertEqual(len(store.list()), profiles.MAX_PROFILES)

    def test_profile_store_casefold_unicode_equivalence(self):
        with tempfile.TemporaryDirectory() as td:
            store = profiles.ProfileStore(Path(td) / "profiles.json")
            self.assertTrue(store.save("straße", {"preset": "quality"})[0])
            self.assertTrue(store.save("STRASSE", {"preset": "compat"})[0])
            items = store.list()
            self.assertEqual(len(items), 1)
            self.assertEqual(store.get("straße")["preset"], "compat")


# ==========================================================================
# 3. Streamer の TopazChat 状態遷移 敵対的テスト
# ==========================================================================
class StreamerTopazAdversarialTests(unittest.TestCase):
    def test_ok_transition_exact_time_boundary(self):
        s = make_live_streamer("Key_Boundary")
        s._procs["topaz"] = FakeProc()
        s.topaz_state = "connecting"
        s._tp_started = 1000.0

        with mock.patch.object(engine.time, "time", return_value=1000.0 + engine.TOPAZ_OK_SEC - 0.001):
            s._watch_topaz()
        self.assertEqual(s.topaz_state, "connecting")
        self.assertNotIn("topaz_rtsp", s.urls)

        with mock.patch.object(engine.time, "time", return_value=1000.0 + engine.TOPAZ_OK_SEC):
            s._watch_topaz()
        self.assertEqual(s.topaz_state, "ok")
        self.assertEqual(s.urls["topaz_rtsp"], "rtspt://topaz.chat/live/Key_Boundary")

    def test_stable_boundary_for_fail_reset_and_disconnect(self):
        s = make_live_streamer()
        s._procs["topaz"] = FakeProc()
        s.topaz_state = "ok"
        s._tp_ok_at = 2000.0
        s._tp_fails = engine.MAX_TOPAZ_FAILS - 1

        # TOPAZ_STABLE_SEC 未満では失敗回数はリセットされない
        with mock.patch.object(engine.time, "time", return_value=2000.0 + engine.TOPAZ_STABLE_SEC - 0.001):
            s._watch_topaz()
        self.assertEqual(s._tp_fails, engine.MAX_TOPAZ_FAILS - 1)

        # ちょうど TOPAZ_STABLE_SEC でリセット
        with mock.patch.object(engine.time, "time", return_value=2000.0 + engine.TOPAZ_STABLE_SEC):
            s._watch_topaz()
        self.assertEqual(s._tp_fails, 0)

        # TOPAZ_STABLE_SEC 未満で切れた場合は失敗カウントが増え、上限到達で failed
        s2 = make_live_streamer()
        s2._procs["topaz"] = FakeProc(code=1)
        s2.topaz_state = "ok"
        s2._tp_ok_at = 3000.0
        s2._tp_fails = engine.MAX_TOPAZ_FAILS - 1
        with mock.patch.object(engine.time, "time", return_value=3000.0 + engine.TOPAZ_STABLE_SEC - 0.001):
            s2._watch_topaz()
        self.assertEqual(s2.topaz_state, "failed")
        self.assertEqual(s2._tp_fails, engine.MAX_TOPAZ_FAILS)

    def test_on_topaz_line_ignores_stale_gen_and_stale_tp_gen(self):
        s = make_live_streamer("MySecret")
        s._gen = 5
        s._tp_gen = 3
        s._on_topaz_line("stale gen line", gen=4, tg=3, key="MySecret")
        s._on_topaz_line("stale tg line", gen=5, tg=2, key="MySecret")
        self.assertEqual(list(s._tp_tail), [])

        s._on_topaz_line("current line with MySecret", gen=5, tg=3, key="MySecret")
        self.assertEqual(len(s._tp_tail), 1)
        self.assertNotIn("MySecret", s._tp_tail[0])

    def test_on_topaz_line_does_not_leak_secret_across_500_char_truncation(self):
        # 配信キーが 500 文字境界をまたぐ場合でも、キーの一部がログ・tail に漏れてはならない
        secret = "SuperSecretKey_1234567890"
        s = make_live_streamer(secret)
        s._gen = 1
        s._tp_gen = 1
        line = "a" * 490 + secret + " trailing"
        s._on_topaz_line(line, gen=1, tg=1, key=secret)
        self.assertNotIn(secret[:10], s._tp_tail[-1])

    def test_start_topaz_when_idle_must_not_leave_topaz_state_connecting(self):
        # stop() と競合して phase == "idle" のまま _start_topaz() が呼ばれた場合、
        # topaz_state が "connecting" に書き換わったまま残ってはならない
        s = make_live_streamer("Key_Race")
        s.phase = "idle"
        s.topaz_state = "off"
        p = FakeProc()
        s._popen = lambda name, args, **k: (s._procs.__setitem__(name, p), p)[1]
        s._pump = lambda *a, **k: None
        s._start_topaz()
        self.assertEqual(s.topaz_state, "off")
        self.assertNotIn("topaz", s._procs)

    def test_start_topaz_popen_error_after_stop_must_not_mutate_state(self):
        s = make_live_streamer("Key_Race2")

        def popen_and_stop(name, args, **k):
            s._gen += 1
            s.phase = "idle"
            s.topaz_state = "off"
            s.warnings.clear()
            raise OSError("boom after stop")

        s._popen = popen_and_stop
        s._start_topaz()
        self.assertEqual(s.topaz_state, "off")
        self.assertNotIn("topaz", s.warnings)

    def test_watch_topaz_when_not_live_must_not_publish_url_or_schedule_retry(self):
        # 停止後(phase == "idle")に _watch_topaz が動いても、URL 公開や再接続予約をしてはならない
        s = make_live_streamer("Key_AfterStop")
        s.phase = "idle"
        s._procs["topaz"] = FakeProc()
        s.topaz_state = "connecting"
        s._tp_started = 100.0
        with mock.patch.object(engine.time, "time", return_value=200.0):
            s._watch_topaz()
        self.assertNotIn("topaz_rtsp", s.urls)
        self.assertNotEqual(s.topaz_state, "ok")

        # 終了済みプロセスに対しても停止後に再接続予約をしてはならない
        s2 = make_live_streamer("Key_AfterStop2")
        s2.phase = "stopping"
        s2._procs["topaz"] = FakeProc(code=-9)
        s2.topaz_state = "ok"
        s2._tp_ok_at = 100.0
        with mock.patch.object(engine.time, "time", return_value=110.0):
            s2._watch_topaz()
        self.assertEqual(s2._tp_retry_at, 0.0)
        self.assertNotIn("topaz", s2.warnings)

    def test_stop_topaz_proc_tolerates_kill_and_pipe_close_errors(self):
        s = make_live_streamer()
        p = FakeProc(code=None, kill_exc=OSError("already dead"), close_exc=OSError("bad fd"))
        s._procs["topaz"] = p
        old_tg = s._tp_gen
        s._stop_topaz_proc()
        self.assertEqual(s._tp_gen, old_tg + 1)
        self.assertNotIn("topaz", s._procs)
        self.assertTrue(p.killed)
        self.assertTrue(p.stdout.closed)
        self.assertTrue(p.stderr.closed)

    def test_backoff_schedule_and_missing_ffmpeg_ctx(self):
        # _ffmpeg_ctx が None なら何もせず終了
        s0 = make_live_streamer()
        s0._ffmpeg_ctx = None
        s0._popen = lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not popen"))
        s0._start_topaz()
        self.assertEqual(s0.topaz_state, "off")

        # バックオフ秒数が 3, 6, 9, 12 になり 5 回目で failed
        s = make_live_streamer()
        delays = []
        now = 5000.0
        for _ in range(engine.MAX_TOPAZ_FAILS):
            s._procs["topaz"] = FakeProc(code=1)
            s.topaz_state = "connecting"
            s._tp_retry_at = 0.0
            with mock.patch.object(engine.time, "time", return_value=now):
                s._watch_topaz()
            if s._tp_retry_at:
                delays.append(s._tp_retry_at - now)
        self.assertEqual(delays, [3.0, 6.0, 9.0, 12.0])
        self.assertEqual(s.topaz_state, "failed")


# ==========================================================================
# 4. speedtest.py 敵対的テスト
# ==========================================================================
class SpeedtestAdversarialTests(unittest.TestCase):
    def test_recommend_exact_60_percent_and_80_percent_tight_boundaries(self):
        # 60% ちょうど: 5.0 * 0.6 = 3.0 Mbps -> compat (tight)
        r_compat = speedtest.recommend(5.0)
        self.assertEqual(r_compat["preset"], "compat")
        self.assertEqual(r_compat["level"], "tight")

        # 4.99 Mbps -> usable = 2.994 < 3.0 -> bad
        r_bad = speedtest.recommend(4.99)
        self.assertEqual(r_bad["preset"], "compat")
        self.assertEqual(r_bad["level"], "bad")

        # 80% 境界: compat (3.0) / 0.8 = 3.75 usable -> 3.75 / 0.6 = 6.25 Mbps -> ok
        self.assertEqual(speedtest.recommend(6.25)["level"], "ok")
        self.assertEqual(speedtest.recommend(6.24)["level"], "tight")

        # recommended (6.0) / 0.6 = 10.0 Mbps -> recommended (tight)
        r_rec = speedtest.recommend(10.0)
        self.assertEqual(r_rec["preset"], "recommended")
        self.assertEqual(r_rec["level"], "tight")
        self.assertEqual(speedtest.recommend(9.99)["preset"], "compat")

        # recommended ok 境界: 6.0 / 0.8 / 0.6 = 12.5 Mbps
        self.assertEqual(speedtest.recommend(12.5)["level"], "ok")
        self.assertEqual(speedtest.recommend(12.49)["level"], "tight")

        # quality (16.0): 26.67 * 0.6 = 16.002 -> quality
        self.assertEqual(speedtest.recommend(26.67)["preset"], "quality")
        self.assertEqual(speedtest.recommend(26.66)["preset"], "recommended")

    def test_recommend_topaz_only_without_tunnel_must_account_for_topaz_upload(self):
        # tunnel=False, rtsp_tunnel=False でも topaz=True なら TopazChat へ約 2 Mbps 送る。
        # 上り 1.0 Mbps(安全枠 0.6 Mbps)で "need_mbps: 0.0 / level: ok" になってはならない。
        r = speedtest.recommend(1.0, tunnel=False, rtsp_tunnel=False, topaz=True)
        self.assertGreater(r["need_mbps"], 0.0)
        self.assertEqual(r["level"], "bad")

    def test_recommend_rtt_boundary_and_special_floats(self):
        self.assertNotIn("往復", speedtest.recommend(30, rtt_ms=150.0)["message"])
        self.assertIn("往復", speedtest.recommend(30, rtt_ms=150.1)["message"])
        self.assertNotIn("往復", speedtest.recommend(30, rtt_ms=float("nan"))["message"])
        # 負の速度でも落ちない
        r_neg = speedtest.recommend(-10.0)
        self.assertEqual(r_neg["level"], "bad")

    def test_measure_upload_zero_elapsed_and_backward_clock(self):
        # 経過時間 0 (last == first) -> ゼロ除算せず None
        ticks = [100.0]

        def post_fast(url, data):
            pass

        up, sent = speedtest.measure_upload(post_fast, now=lambda: ticks[0], seconds=1.0, max_bytes=3_000_000, workers=1, chunk=1_000_000)
        self.assertIsNone(up)
        self.assertGreaterEqual(sent, 2_000_000)

        # 時刻が逆戻り (t1 < t0 -> last < first) -> None (負の Mbps を返さない)
        # t_end=101.0, loop check=100.0, t0=100.0, t1=95.0, next check=100.0 -> max_bytes 達成で終了
        vals = iter([100.0, 100.0, 100.0, 95.0, 100.0])
        up2, _ = speedtest.measure_upload(post_fast, now=lambda: next(vals, 100.0), seconds=1.0, max_bytes=2_000_000, workers=1, chunk=2_000_000)
        self.assertIsNone(up2)

    def test_measure_rtt_partial_failures_and_exact_two_samples(self):
        # 2 回しか成功しない場合は最初の 1 回を捨てない(len(ts) <= 2)
        seq = iter([0.02, 0.04])
        clock = [0.0]
        calls = [0]

        def get(url):
            calls[0] += 1
            if calls[0] <= 3:
                raise OSError("fail")
            clock[0] += next(seq)

        r = speedtest.measure_rtt(get, n=5, now=lambda: clock[0])
        self.assertEqual(r, 30.0)

    def test_measure_rtt_backward_clock_must_not_return_negative_ms(self):
        # time.time() が NTP 補正等で逆戻りした場合でも、負の RTT を返してはならない
        vals = iter([100.0, 99.95, 100.0, 99.95, 100.0, 99.95])
        r = speedtest.measure_rtt(lambda url: None, n=3, now=lambda: next(vals))
        if r is not None:
            self.assertGreaterEqual(r, 0.0)

    def test_run_already_cancelled_skips_rtt_network_probes(self):
        # すでにキャンセル済みの Event を渡した場合、不要な RTT 通信を行わず中止すべき
        c = threading.Event()
        c.set()
        get_calls = []
        r = speedtest.run(cancel=c, get=lambda u: get_calls.append(u), post=lambda u, d: None)
        self.assertFalse(r["ok"])
        self.assertEqual(get_calls, [], "キャンセル済みなのに measure_rtt が通信を実行した")


# ==========================================================================
# 5. server.py 敵対的テスト (/api/profiles/*, /api/speedtest)
# ==========================================================================
class ServerAdversarialTests(ServerTestBase):
    def test_wrong_http_methods_on_new_endpoints(self):
        for p in ("/api/speedtest", "/api/profiles/save", "/api/profiles/apply", "/api/profiles/delete"):
            self.assertEqual(self.req("GET", p)[0], 404, p)
        self.assertEqual(self.req("POST", "/api/profiles", {})[0], 404)
        for m in ("PUT", "DELETE"):
            self.assertEqual(self.req(m, "/api/profiles", {})[0], 501, m)

    def test_oversized_deeply_nested_and_invalid_json_bodies(self):
        # MAX_BODY + 1
        big = '{"name":"a","x":"' + ("b" * server.MAX_BODY) + '"}'
        self.assertEqual(self.req("POST", "/api/profiles/save", body=big)[0], 400)
        # 非 UTF-8
        self.assertEqual(self.req("POST", "/api/profiles/save", body=b"\xff\xfe")[0], 400)
        # JSON プリミティブ・配列
        for raw in ("null", "123", '"str"', "[]", "true"):
            self.assertEqual(self.req("POST", "/api/profiles/save", body=raw)[0], 400, raw)
            self.assertEqual(self.req("POST", "/api/speedtest", body=raw)[0], 400, raw)
        # 深くネストした JSON (RecursionError を 400 か 500 にならず安全に処理すること)
        nested = '{"a":' * 1500 + '1' + '}' * 1500
        st = self.req("POST", "/api/profiles/save", body=nested)[0]
        self.assertEqual(st, 400)

    def test_content_length_lies_and_truncation(self):
        def raw_send(raw_req: bytes) -> int:
            with socket.create_connection(("127.0.0.1", self.app.port), timeout=5) as sock:
                sock.sendall(raw_req)
                sock.shutdown(socket.SHUT_WR)
                resp = sock.recv(4096)
            first = resp.split(b"\r\n", 1)[0].decode("latin1", "replace")
            return int(first.split()[1])

        base_hdr = (
            f"POST /api/profiles/save HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.app.port}\r\n"
            f"X-Token: {self.app.token}\r\n"
            f"Content-Type: application/json\r\n"
        )
        # 負の Content-Length
        self.assertEqual(raw_send((base_hdr + "Content-Length: -10\r\n\r\n").encode()), 400)
        # 非数値 Content-Length
        self.assertEqual(raw_send((base_hdr + "Content-Length: bogus\r\n\r\n").encode()), 400)
        # 巨大 Content-Length 宣言(実データなし)
        self.assertEqual(raw_send((base_hdr + "Content-Length: 999999999\r\n\r\n").encode()), 400)
        # 宣言より短い不完全 JSON で EOF
        self.assertEqual(raw_send((base_hdr + "Content-Length: 50\r\n\r\n{\"name\":\"a").encode()), 400)

    def test_json_overflow_number_1e400_must_not_cause_500(self):
        # RFC 8259 で妥当な数値 1e400 は Python json.loads で float('inf') になり、
        # Settings.from_dict が int(inf) で OverflowError (HTTP 500) になるのを検出する
        raw = '{"name":"p1","settings":{"fps":1e400}}'
        st, d, _, _ = self.req("POST", "/api/profiles/save", body=raw)
        self.assertNotEqual(st, 500, f"1e400 で HTTP 500 が返った: {d}")
        st2, d2, _, _ = self.req("POST", "/api/settings", body='{"settings":{"bitrate_kbps":1e400}}')
        self.assertNotEqual(st2, 500, f"1e400 で HTTP 500 が返った: {d2}")

    def test_profile_save_with_null_topaz_key_does_not_store_literal_none(self):
        st, _, _, _ = self.req("POST", "/api/profiles/save", {"name": "nullkey", "settings": {"topaz": True, "topaz_key": None}})
        self.assertEqual(st, 200)
        st2, d2, _, _ = self.req("POST", "/api/profiles/apply", {"name": "nullkey"})
        self.assertEqual(st2, 200)
        self.assertEqual(d2["settings"]["topaz_key"], "")

    def test_speedtest_and_profile_apply_refused_in_starting_and_stopping_phases(self):
        self.req("POST", "/api/profiles/save", {"name": "s1", "settings": {"preset": "compat"}})
        for phase in ("starting", "live", "stopping"):
            self.streamer.phase = phase
            self.assertEqual(self.req("POST", "/api/speedtest", {})[0], 409, phase)
            self.assertEqual(self.req("POST", "/api/profiles/apply", {"name": "s1"})[0], 409, phase)

    def test_profiles_unicode_and_metadata_via_http(self):
        st, meta, _, _ = self.req("GET", "/api/profiles")
        self.assertEqual(st, 200)
        self.assertEqual(meta["max"], profiles.MAX_PROFILES)
        self.assertEqual(meta["max_name"], profiles.MAX_NAME)
        self.assertEqual(meta["items"], [])

        # 全角・空白込みで保存し、半角小文字で適用・削除できる
        self.assertEqual(self.req("POST", "/api/profiles/save", {"name": "  Ｇａｍｅ　🎮  ", "settings": {"preset": "quality"}})[0], 200)
        st2, d2, _, _ = self.req("POST", "/api/profiles/apply", {"name": "game 🎮"})
        self.assertEqual(st2, 200)
        self.assertEqual(d2["settings"]["preset"], "quality")
        self.assertEqual(self.req("POST", "/api/profiles/delete", {"name": "GAME 🎮"})[0], 200)

    def test_speedtest_security_headers_and_content_type(self):
        self.assertEqual(self.req("POST", "/api/speedtest", body="{}", ctype=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/speedtest", body="{}", headers={"Content-Type": "text/plain"}, ctype=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/speedtest", body={}, host="evil.com")[0], 403)
        self.assertEqual(self.req("POST", "/api/speedtest", body={}, headers={"Origin": "http://127.0.0.1:9999"})[0], 403)

    def test_get_profiles_with_tampered_custom_file_must_not_500(self):
        self.app.profiles.path.write_text(json.dumps({"version": 1, "profiles": [
            {"name": "tampered", "settings": {"preset": "custom", "bitrate_kbps": "not-int"}},
        ]}), encoding="utf-8")
        st, d, _, _ = self.req("GET", "/api/profiles")
        self.assertEqual(st, 200, f"壊れた profiles.json で HTTP {st} が返った: {d}")


# ==========================================================================
# 6. UI 静的検査 (新しい部品の CSP・DOM 安全・アクセシビリティ・整合性)
# ==========================================================================
class UiAdversarialTests(unittest.TestCase):
    def _extract_js_function(self, name: str) -> str:
        m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", JS)
        self.assertIsNotNone(m, f"関数 {name} が見つかりません")
        start = m.start()
        depth = 0
        for i in range(m.end() - 1, len(JS)):
            ch = JS[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return JS[start:i + 1]
        self.fail(f"関数 {name} の閉じ波括弧が見つかりません")

    def test_new_js_functions_use_no_innerHTML_or_unsafe_sinks(self):
        for fn in ("renderTopaz", "renderSpeed", "renderProfiles", "shareText", "applyProfile", "loadProfiles"):
            body = self._extract_js_function(fn)
            for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
                self.assertNotIn(sink, body, f"{fn} に危険な記述 {sink} がある")

    def test_new_html_parts_csp_and_no_duplicate_ids(self):
        ids = re.findall(r'\bid="([^"]+)"', HTML)
        self.assertEqual(len(ids), len(set(ids)), "ID が重複している")
        for target_id in ("topaz-card", "page-profiles", "home-profile", "btn-speed", "speed-result", "set-topaz-key"):
            self.assertIn(f'id="{target_id}"', HTML)
        self.assertNotRegex(HTML, r'\sstyle\s*=')
        self.assertNotRegex(HTML, r'\son[a-z]+\s*=')
        self.assertNotIn("javascript:", HTML.lower())

    def test_new_controls_accessibility_labels_roles_and_limits(self):
        # 入力欄・セレクト・ステータス・スイッチのアクセシビリティ属性
        self.assertRegex(HTML, r'<input[^>]*id="link-topaz"[^>]*readonly[^>]*aria-label="[^"]+"')
        self.assertRegex(HTML, r'<input[^>]*id="set-topaz"[^>]*type="checkbox"[^>]*role="switch"')
        self.assertRegex(HTML, r'<input[^>]*id="set-topaz-key"[^>]*maxlength="64"[^>]*aria-label="[^"]+"')
        self.assertRegex(HTML, r'<input[^>]*id="profile-name"[^>]*maxlength="24"[^>]*aria-label="[^"]+"')
        self.assertRegex(HTML, r'<select[^>]*id="home-profile"[^>]*aria-label="[^"]+"')
        self.assertRegex(HTML, r'id="speed-status"[^>]*role="status"')
        self.assertRegex(HTML, r'id="profile-msg"[^>]*role="status"')

    def test_all_api_endpoints_used_in_js_exist_in_server(self):
        server_src = (ROOT / "server.py").read_text(encoding="utf-8")
        server_paths = set(re.findall(r'"(/api/[^"]+)"', server_src))
        js_paths = set(re.findall(r"api\(\s*'(/api/[^']+)'", JS))
        self.assertTrue(js_paths)
        self.assertEqual(sorted(js_paths - server_paths), [])

    def test_share_text_covers_topaz_and_rtsp_tunnel(self):
        body = self._extract_js_function("shareText")
        for key in ("settings.tunnel", "settings.rtsp_tunnel", "settings.topaz", "settings.lan"):
            self.assertIn(key, body)

    def test_viewer_note_considers_topaz_when_local_only(self):
        # tunnel=False, lan=False, rtsp_tunnel=False でも topaz=True なら外部公開されているため、
        # #viewer-note の非表示判定は settings.topaz も考慮すべき
        m = re.search(r"\$\('#viewer-note'\)\.hidden\s*=\s*([^;]+);", JS)
        self.assertIsNotNone(m)
        expr = m.group(1)
        self.assertIn("topaz", expr, f"#viewer-note の非表示条件が TopazChat を考慮していない: {expr}")


if __name__ == "__main__":
    unittest.main()
