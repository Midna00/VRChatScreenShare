"""商用レビュー(段階3: 安定性)の修正を確かめるテスト。"""
import threading
import time
import unittest
from unittest import mock

import diagnose
import engine
import main


class OutputStallTests(unittest.TestCase):
    """S3: ffmpeg が生きたまま映像を出さなくなったのを見つける。"""

    def test_progress_advances_the_clock_only_when_the_value_grows(self):
        st = engine.Streamer()
        st._on_progress("out_time_us=1000000")
        t1 = st._out_advanced_at
        self.assertGreater(t1, 0)
        with mock.patch.object(engine.time, "time", return_value=t1 + 30):
            st._on_progress("out_time_us=1000000")                   # 同じ値: 進んでいない
        self.assertEqual(st._out_advanced_at, t1)

    def test_stall_detection_and_exclusions(self):
        st = engine.Streamer()
        st._out_advanced_at = 100.0
        self.assertFalse(st._output_stalled(now=100.0 + engine.FFMPEG_STALL_SEC - 1))
        self.assertTrue(st._output_stalled(now=100.0 + engine.FFMPEG_STALL_SEC + 1))
        st._resync_busy = True
        self.assertFalse(st._output_stalled(now=1e9))
        st._resync_busy = False
        st.warnings["restart"] = "…"
        self.assertFalse(st._output_stalled(now=1e9))
        st.warnings.clear()
        st._out_advanced_at = 0.0                                     # まだ ffmpeg を起動していない
        self.assertFalse(st._output_stalled(now=1e9))

    def test_watch_restarts_a_stalled_ffmpeg(self):
        st = engine.Streamer()
        st.phase, st._gen = "live", 7
        ff = mock.MagicMock()
        ff.poll.return_value = None
        st._procs["ffmpeg"] = ff
        st._out_advanced_at = time.time() - engine.FFMPEG_STALL_SEC - 5
        calls = []

        def fake_restart(gen, reason):
            calls.append(reason)
            st.phase = "idle"                                        # 1 回で監視を終わらせる
            return True
        with mock.patch.object(st, "_try_restart_ffmpeg", side_effect=fake_restart), \
                mock.patch.object(engine.time, "sleep", lambda _s: None):
            st._watch(7)
        self.assertEqual(len(calls), 1)
        self.assertIn("出力", calls[0])


class WatchResilienceTests(unittest.TestCase):
    def test_unexpected_exception_does_not_end_the_watch(self):
        st = engine.Streamer()
        st.phase, st._gen = "live", 3
        n = {"i": 0}

        def flaky(gen):
            n["i"] += 1
            if n["i"] == 1:
                raise RuntimeError("boom")
            st.phase = "idle"
        with mock.patch.object(st, "_watch_loop", side_effect=flaky), mock.patch.object(engine.time, "sleep", lambda _s: None):
            st._watch(3)
        self.assertEqual(n["i"], 2, "例外のあとも、監視を続けること")

    def test_repeated_exceptions_are_logged_once_a_minute(self):
        st = engine.Streamer()
        with self.assertLogs("vrcshare.engine", level="DEBUG") as cm:
            for _ in range(5):
                try:
                    raise ValueError("x")
                except ValueError:
                    st._throttled_exception("k", "同じ例外")
        errors = [r for r in cm.records if r.levelname == "ERROR"]
        self.assertEqual(len(errors), 1)

    def test_blackout_failure_is_shown_after_five(self):
        st = engine.Streamer()
        st.phase, st._gen, st._blackout_on = "live", 1, True
        n = {"i": 0}

        def bad_tick():
            n["i"] += 1
            if n["i"] >= 6:
                st.phase = "idle"
            raise OSError("enum failed")
        with mock.patch.object(st, "_blackout_tick", side_effect=bad_tick), mock.patch.object(engine.time, "sleep", lambda _s: None):
            st._blackout_loop(1)
        self.assertIn("blackout_error", st.warnings)


class AudioDeviceLossTests(unittest.TestCase):
    def test_lost_loopback_device_is_reported_and_reselected(self):
        st = engine.Streamer()
        fd = engine.LoopbackFeeder({"defaultSampleRate": 48000, "maxInputChannels": 2, "index": 0}, mock.MagicMock())
        fd._stream = mock.MagicMock()
        fd._stream.is_active.return_value = False
        st._feeder = fd
        started = []
        with mock.patch.object(engine.threading, "Thread") as T:
            T.return_value.start.side_effect = lambda: started.append(True)
            st._watch_audio_device()
            st._watch_audio_device()                                 # 30 秒以内は、繰り返さない
        self.assertIn("audio", st.warnings)
        self.assertEqual(len(started), 1)

    def test_active_device_is_left_alone(self):
        st = engine.Streamer()
        fd = engine.LoopbackFeeder({"defaultSampleRate": 48000, "maxInputChannels": 2, "index": 0}, mock.MagicMock())
        fd._stream = mock.MagicMock()
        fd._stream.is_active.return_value = True
        st._feeder = fd
        st._watch_audio_device()
        self.assertNotIn("audio", st.warnings)


class HeartbeatTests(unittest.TestCase):
    """M13: スリープ復帰直後(時計が飛ぶ)の 1 回だけの判定では、終了しない。"""

    def test_needs_to_stay_silent(self):
        w = main.SilenceWatch()
        last = 1000.0
        now = last + main.HEARTBEAT_TIMEOUT + 1
        self.assertFalse(w.expired(now, last, live=False, mono=50.0))        # 1 回目: まだ
        self.assertFalse(w.expired(now, last, live=False, mono=55.0))
        self.assertTrue(w.expired(now, last, live=False, mono=50.0 + main.HEARTBEAT_CONFIRM_SEC))

    def test_recovers_when_the_page_answers(self):
        w = main.SilenceWatch()
        self.assertFalse(w.expired(10_000.0, 0.0, live=False, mono=1.0))
        self.assertFalse(w.expired(10_000.0, 9_999.0, live=False, mono=5.0))  # 画面が応答した
        self.assertEqual(w.since, 0.0)

    def test_live_waits_longer(self):
        w = main.SilenceWatch()
        last = 0.0
        now = main.HEARTBEAT_TIMEOUT + 10
        self.assertFalse(w.expired(now, last, live=True, mono=0.0))
        self.assertFalse(w.expired(now, last, live=True, mono=100.0))


class TunnelRetryTests(unittest.TestCase):
    def test_backoff_grows_and_slow_retry_is_scheduled(self):
        st = engine.Streamer()
        st.phase, st._gen = "live", 1
        st._tunnel_restarts = engine.MAX_TUNNEL_RESTARTS
        st._restart_tunnel()
        self.assertEqual(st.tunnel_state, "failed")
        self.assertIn("5 分ごと", st.warnings["tunnel"])
        self.assertGreater(st._tunnel_slow_retry_at, time.time() + engine.TUNNEL_SLOW_RETRY_SEC - 5)

    def test_failure_kinds(self):
        cases = {
            "rate_limited": ["ERR Error unmarshaling QuickTunnel response: 429 Too Many Requests"],
            "dns": ["ERR failed to dial: lookup region1.v2.argotunnel.com: no such host"],
            "timeout": ["ERR Failed to create new quic connection error=\"context deadline exceeded\""],
            "blocked": ["ERR dial tcp 198.41.192.7:7844: connectex: connection refused"],
            "unknown": ["INF something"],
        }
        for kind, lines in cases.items():
            got, msg = engine.classify_tunnel_failure(lines)
            self.assertEqual(got, kind, lines)
            self.assertIn("LAN", msg)

    def test_diagnose_shows_the_reason_once(self):
        facts = {"phase": "live", "tunnel": True, "tunnel_state": "failed", "urls": {},
                 "warnings": {"tunnel": "名前の解決(DNS)に失敗して…"}}
        items = diagnose.analyze(facts)
        ids = [x["id"] for x in items]
        self.assertIn("tunnel_failed", ids)
        self.assertNotIn("warn_tunnel", ids)
        self.assertIn("DNS", next(x for x in items if x["id"] == "tunnel_failed")["detail"])


class UiNoticeTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        self.js = (Path(engine.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")

    def test_error_toast_stays_longer_and_can_be_closed(self):
        self.assertIn("function toastErr(", self.js)
        self.assertIn("Math.max(6000", self.js)
        self.assertIn("toast-close", self.js)

    def test_auto_stop_is_announced_on_every_page(self):
        self.assertIn("prevPhase === 'live' && idle && state.error", self.js)

    def test_closing_while_live_asks_first(self):
        self.assertIn("beforeunload", self.js)


class TeardownTests(unittest.TestCase):
    def test_processes_are_stopped_even_if_an_early_step_fails(self):
        st = engine.Streamer()
        st._media_watcher = mock.MagicMock()
        st._media_watcher.stop.side_effect = RuntimeError("watcher broke")
        st._wincap = mock.MagicMock()
        st._wincap.stop.side_effect = OSError("capture broke")
        cf = mock.MagicMock()
        cf.poll.return_value = None
        st._procs["cloudflared"] = cf
        st._teardown()
        cf.terminate.assert_called_once()
        self.assertEqual(st._procs, {})


class AdaptiveBitrateTests(unittest.TestCase):
    """S4: 既定はオフ。戻したあと 30 分は下げない。"""

    def test_off_by_default(self):
        self.assertFalse(engine.Settings().adaptive_bitrate)

    def test_no_drop_soon_after_restoring(self):
        st = engine.Streamer()
        st.phase, st._gen = "live", 1
        st.settings = engine.Settings.from_dict({"preset": "recommended", "adaptive_bitrate": True}).effective()
        st._ffmpeg_ctx = ("ffmpeg", st.settings, "h264_nvenc", None)
        st._adaptive_base_kbps = st._adaptive_cur_kbps = 6000
        st._adaptive_step, st._adaptive_last_change = 1, 0.0
        calls = []
        st._apply_adaptive_bitrate = lambda g, step, kbps: calls.append((step, kbps))
        with mock.patch.object(engine.threading, "Thread", lambda target, args, daemon: mock.Mock(start=lambda: target(*args))):
            st._watch_adaptive_bitrate(1, 1.0)
            st._adaptive_good_since -= 181.0
            st._watch_adaptive_bitrate(1, 1.0)                     # 戻す
            st._adaptive_busy, st._adaptive_step = False, 0
            st._watch_adaptive_bitrate(1, 0.5)
            st._adaptive_bad_since -= 20.0
            st._watch_adaptive_bitrate(1, 0.5)                     # すぐには下げない
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 0)


class CrashDumpTests(unittest.TestCase):
    """L5: Python ごと落ちたとき、crash.log に呼び出し履歴が残る。"""

    def test_fatal_crash_is_written(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        root = Path(engine.__file__).parent
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            env = dict(os.environ, LOCALAPPDATA=d)
            code = "import main, ctypes; main.enable_crash_dump(); ctypes.string_at(0)"
            subprocess.run([sys.executable, "-B", "-c", code], cwd=root, env=env, capture_output=True, timeout=60)
            logs = list(Path(d).rglob("crash.log"))
            self.assertEqual(len(logs), 1)
            text = logs[0].read_text(encoding="utf-8", errors="replace")
            self.assertRegex(text, r"Windows fatal exception|Fatal Python error")
            self.assertIn("string_at", text)                     # どこで落ちたかが分かる


class SettingsRaceTests(unittest.TestCase):
    """M26: 別々の場所からの settings の書き換えが、互いを消さない。"""

    def test_concurrent_updates_are_all_kept(self):
        st = engine.Streamer()
        st.settings = engine.Settings()
        names = [f"app{i}.exe" for i in range(40)]

        def mixer():
            for n in names:
                st.set_mix(n, vol=50)

        def other():
            for i in range(200):
                st._set_settings(low_priority=bool(i % 2))
        ts = [threading.Thread(target=mixer), threading.Thread(target=other)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(sorted(k for k in st.settings.mix if k.startswith("app")), sorted(names))


if __name__ == "__main__":
    unittest.main()
