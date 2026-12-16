"""TopazChat への送信(topaz.py と engine の連携)の単体テスト + 敵対的テスト。実際のネットワークは使わない(実機は tests/topaz_real.py)。"""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import topaz  # noqa: E402


class FakeProc:
    def __init__(self, code=None):
        self.code = code
        self.killed = False
        self.stdin = self.stdout = self.stderr = None

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9


def live(key="MyKey_1"):
    s = engine.Streamer()
    s.phase = "live"
    s.settings = engine.Settings(topaz=True, topaz_key=key)
    s.ports = engine.Ports(8554, 8888, 8889)
    s._ffmpeg_ctx = ("ffmpeg", s.settings, "h264_nvenc", None)
    return s


class KeyTests(unittest.TestCase):
    def test_valid_keys(self):
        for k in ("a", "MyKey_1", "abc-DEF_123", "x" * 64, "  spaced  "):
            self.assertEqual(topaz.clean_key(k), k.strip(), k)

    def test_hostile_keys_are_rejected(self):
        bad = ["", " ", "x" * 65, "a/b", "a/../b", "../x", "a?b=c", "a#b", "a@b", "a:b", "a b", "a\nb", "a\r\nb", "a\x00b", "a\tb",
               "鍵", "ａｂｃ", "a%2Fb", "a;b", "a&b", "a|b", "a`b", "a$b", "a\\b", "-rtmp_live", "a‮b", "kK" "ey"]
        for k in bad:
            with self.subTest(repr(k)):
                out = topaz.clean_key(k)
                if out:
                    self.assertRegex(out, r"^[A-Za-z0-9_-]{1,64}$")
        for k in ("a/b", "a?b", "a#b", "a@b", "a:b", "a b", "a\nb", "a\x00b", "鍵", "ａｂｃ", "x" * 65, "a%2Fb"):
            self.assertEqual(topaz.clean_key(k), "", repr(k))

    def test_non_strings_are_rejected(self):
        for v in (None, 123, ["a"], {"a": 1}, b"abc", True):
            self.assertEqual(topaz.clean_key(v), "")

    def test_settings_sanitize_the_key_and_flags(self):
        self.assertEqual(engine.Settings.from_dict({"topaz_key": "good_key"}).topaz_key, "good_key")
        self.assertEqual(engine.Settings.from_dict({"topaz_key": "bad/key"}).topaz_key, "")
        self.assertEqual(engine.Settings.from_dict({"topaz_key": ["a"]}).topaz_key, "")
        self.assertEqual(engine.Settings.from_dict({"topaz_key": "x" * 10000}).topaz_key, "")
        self.assertFalse(engine.Settings().topaz)
        for v in ("true", 1, None, [], "on"):
            self.assertFalse(engine.Settings.from_dict({"topaz": v}).topaz, repr(v))
        self.assertTrue(engine.Settings.from_dict({"topaz": True}).topaz)

    def test_urls(self):
        self.assertEqual(topaz.rtmp_url("k1"), "rtmp://topaz.chat/live/k1")
        self.assertEqual(topaz.rtsp_url("k1"), "rtspt://topaz.chat/live/k1")


class ArgsTests(unittest.TestCase):
    def args(self, enc="h264_nvenc", key="MyKey_1"):
        return topaz.build_args("ffmpeg", enc, 8554, key)

    def test_720p_cap_and_bitrate_cap(self):
        a = self.args()
        j = " ".join(a)
        self.assertIn("min(720,ih)", j)                                 # 720p 限定
        self.assertEqual(a[a.index("-maxrate") + 1], "2000k")             # 上限 2 Mbps 以下
        self.assertLessEqual(int(a[a.index("-b:v") + 1].rstrip("k")), 2000)
        self.assertEqual(a[a.index("-bufsize") + 1], "2000k")

    def test_every_encoder_is_capped_at_2mbps(self):
        for enc in ("h264_nvenc", "h264_amf", "h264_qsv", "libx264", "unknown"):
            a = self.args(enc)
            self.assertEqual(a[a.index("-maxrate") + 1], "2000k", enc)
            self.assertLessEqual(int(a[a.index("-b:v") + 1].rstrip("k")), 2000, enc)

    def test_no_low_latency_tunes_that_break_vrchat(self):
        # 公式: x264 の zerolatency や、NVENC の低遅延(ll)チューンは、VRChat で映像が描画されないことがある
        for enc in ("h264_nvenc", "h264_amf", "h264_qsv", "libx264"):
            j = " ".join(self.args(enc)).lower()
            self.assertNotIn("zerolatency", j, enc)
            for ll in ("ll", "ull", "lowlatency", "low_latency"):
                a = self.args(enc)
                if "-tune" in a:
                    self.assertNotEqual(a[a.index("-tune") + 1], ll, enc)
        a = self.args("h264_nvenc")
        self.assertEqual(a[a.index("-bf") + 1], "0")                      # B フレームなし
        self.assertEqual(a[a.index("-rc-lookahead") + 1], "0")             # 先読みなし
        self.assertEqual(a[a.index("-profile:v") + 1], "high")

    def test_audio_is_copied_and_video_is_the_only_reencode(self):
        a = self.args()
        self.assertEqual(a[a.index("-c:a") + 1], "copy")
        self.assertIn("0:a:0?", a)                                         # 音声がなくても、動く

    def test_output_is_flv_to_the_fixed_host_only(self):
        a = self.args(key="abc")
        self.assertEqual(a[-1], "rtmp://topaz.chat/live/abc")
        self.assertEqual(a[a.index("-f", a.index("-c:a")) + 1], "flv")
        self.assertEqual(a[a.index("-i") + 1], "rtsp://127.0.0.1:8554/live")   # 入力は、この PC の中だけ

    def test_invalid_key_never_produces_a_command(self):
        for k in ("", "a/b", "a b", "x" * 65, "a?x=y"):
            with self.assertRaises(ValueError):
                topaz.build_args("ffmpeg", "h264_nvenc", 8554, k)

    def test_key_cannot_inject_extra_arguments_or_hosts(self):
        for k in ("a -f null", "a;calc", "evil.com/live/x", "a@evil.com"):
            with self.assertRaises(ValueError):
                topaz.build_args("ffmpeg", "h264_nvenc", 8554, k)


class StreamerTopazTests(unittest.TestCase):
    def test_empty_key_fails_clearly_without_starting(self):
        s = live(key="")
        started = []
        s._popen = lambda *a, **k: started.append(1)
        s._start_topaz()
        self.assertEqual(s.topaz_state, "failed")
        self.assertEqual(started, [])
        self.assertIn("配信キー", s.warnings["topaz"])

    def test_starts_one_process_with_the_scrubbed_log(self):
        s = live(key="SecretKey123")
        got = {}

        class P(FakeProc):
            def __init__(self):
                super().__init__()
                import io
                self.stderr = io.StringIO("")
                self.stdout = io.StringIO("")
        s._popen = lambda name, args, **k: (got.update(name=name, args=args), s._procs.__setitem__(name, P()), P())[2]
        s._pump = lambda *a, **k: None
        s._start_topaz()
        self.assertEqual(got["name"], "topaz")
        self.assertEqual(s.topaz_state, "connecting")
        self.assertEqual(got["args"][-1], "rtmp://topaz.chat/live/SecretKey123")

    def test_log_lines_never_contain_the_key(self):
        s = live(key="SecretKey123")
        s._tp_gen = 1
        s._on_topaz_line("Error opening rtmp://topaz.chat/live/SecretKey123: Connection reset", s._gen, 1, "SecretKey123")
        self.assertNotIn("SecretKey123", " ".join(s._tp_tail))
        s._on_topaz_line("x" * 5_000_000, s._gen, 1, "SecretKey123")
        self.assertLessEqual(len(s._tp_tail[-1]), 500)

    def test_becomes_ok_after_it_keeps_running_and_publishes_the_link(self):
        s = live()
        s._procs["topaz"] = FakeProc()
        s.topaz_state = "connecting"
        s._tp_started = time.time() - engine.TOPAZ_OK_SEC - 1
        s._watch_topaz()
        self.assertEqual(s.topaz_state, "ok")
        self.assertEqual(s.urls["topaz_rtsp"], "rtspt://topaz.chat/live/MyKey_1")
        self.assertEqual(s.snapshot()["topaz"], {"state": "ok", "auto": False})

    def test_not_ok_before_the_wait_passes(self):
        s = live()
        s._procs["topaz"] = FakeProc()
        s.topaz_state = "connecting"
        s._tp_started = time.time()
        s._watch_topaz()
        self.assertEqual(s.topaz_state, "connecting")
        self.assertNotIn("topaz_rtsp", s.urls)

    def test_immediate_exit_counts_as_failure_and_backs_off_then_gives_up(self):
        s = live()
        delays = []
        for _ in range(engine.MAX_TOPAZ_FAILS):
            s._procs["topaz"] = FakeProc(code=1)
            s.topaz_state = "connecting"
            s._tp_retry_at = 0.0
            t0 = time.time()
            s._watch_topaz()
            if s._tp_retry_at:
                delays.append(round(s._tp_retry_at - t0))
        self.assertEqual(s.topaz_state, "failed")
        self.assertEqual(delays, sorted(delays))
        self.assertIn("TopazChat に送れません", s.warnings["topaz"])
        s._procs["topaz"] = FakeProc(code=1)
        s._watch_topaz()
        self.assertEqual(s._tp_retry_at, 0.0)                              # あきらめたあとは、何もしない(配信は、続く)

    def test_stable_stream_that_drops_reconnects_without_counting_failure(self):
        s = live()
        s._procs["topaz"] = FakeProc(code=1)
        s.topaz_state = "ok"
        s._tp_ok_at = time.time() - 600
        s.urls["topaz_rtsp"] = "x"
        s._tp_fails = 3
        s._watch_topaz()
        self.assertEqual(s._tp_fails, 0)
        self.assertEqual(s.topaz_state, "connecting")
        self.assertNotIn("topaz_rtsp", s.urls)
        started = []
        s._start_topaz = lambda: started.append(1)
        s._tp_retry_at = time.time() - 1
        s._watch_topaz()
        self.assertEqual(started, [1])

    def test_flapping_stream_is_a_failure(self):
        s = live()
        s._procs["topaz"] = FakeProc(code=1)
        s.topaz_state = "ok"
        s._tp_ok_at = time.time() - 3                                       # 3 秒で切れた
        s._watch_topaz()
        self.assertEqual(s._tp_fails, 1)

    def test_no_reconnect_after_stop_and_state_is_cleared(self):
        s = live()
        s._tp_retry_at = time.time() - 1
        s.phase = "idle"
        started = []
        s._start_topaz = lambda: started.append(1)
        s._watch_topaz()
        self.assertEqual(started, [])
        s.topaz_state = "ok"
        s._teardown()
        self.assertEqual(s.topaz_state, "off")
        self.assertEqual(s.urls, {})

    def test_stale_process_start_after_stop_is_killed(self):
        s = live()
        p = FakeProc()

        def popen(name, args, **k):
            s._gen += 1                                                     # 起動している間に、配信が止まった
            s.phase = "idle"
            s._procs[name] = p
            return p
        s._popen = popen
        s._pump = lambda *a, **k: (_ for _ in ()).throw(AssertionError("読み取りを始めてはいけない"))
        s._start_topaz()
        self.assertTrue(p.killed)
        self.assertNotIn("topaz", s._procs)

    def test_popen_failure_does_not_break_the_stream(self):
        s = live()

        def boom(*a, **k):
            raise OSError("denied")
        s._popen = boom
        s._start_topaz()
        self.assertEqual(s.topaz_state, "failed")
        self.assertIn("OSError", s.warnings["topaz"])

    def test_watch_survives_unexpected_errors_in_topaz(self):
        s = live()
        s._watch_topaz = lambda: (_ for _ in ()).throw(RuntimeError("x"))
        # _watch の呼び出しは try/except で囲まれている(配信の監視を止めない)。コードの形を確かめる
        src = Path(engine.__file__).read_text(encoding="utf-8")
        i = src.index("self._watch_topaz()")
        self.assertIn("try:", src[i - 80:i])
        self.assertIn("except Exception", src[i:i + 120])

    def test_snapshot_never_contains_the_key_except_the_link(self):
        s = live(key="SecretKey123")
        s.topaz_state = "ok"
        snap = s.snapshot()
        self.assertNotIn("SecretKey123", json.dumps(snap))                  # リンクが出る前は、キーは、どこにも出ない


class UiTextTests(unittest.TestCase):
    def test_720p_limit_is_stated_in_the_page(self):
        html = (Path(__file__).resolve().parent.parent / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertGreaterEqual(html.count("720p"), 4)
        self.assertIn("TopazChat は、720p 限定です", html)
        self.assertIn('id="set-topaz-key"', html)
        self.assertIn('maxlength="64"', html)


if __name__ == "__main__":
    unittest.main()
