"""画質の「自動」の約束(配信する PC の重さに合わせて、段階を上下する)。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402

AQ = engine.AutoQuality


def run(aq: AQ, start: float, seconds: float, speed, drops_per_sec: float = 0.0, drops0: int = 0):
    """1 秒ごとに feed する。最初に返った段階と、その時刻を返す。"""
    t, drops = start, float(drops0)
    while t < start + seconds:
        t += 1.0
        drops += drops_per_sec
        nxt = aq.feed(t, speed, int(drops))
        if nxt is not None:
            return nxt, t
    return None, t


class AutoQualityTests(unittest.TestCase):
    def test_ladder(self):
        self.assertEqual(engine.PRESETS["auto"], engine.AUTO_LADDER[engine.AUTO_START])
        hs = [(lv["height"], lv["fps"], lv["bitrate_kbps"]) for lv in engine.AUTO_LADDER]
        self.assertEqual(hs, sorted(hs, reverse=True))                     # 下ほど軽い
        self.assertTrue(all(lv["segment"] == 1.0 for lv in engine.AUTO_LADDER))
        self.assertEqual(engine.Settings.from_dict({"preset": "auto"}).effective().fps, 30)
        self.assertEqual(engine.Settings().preset, "compat")                # 既定は変えない

    def test_steps_down_when_slow_for_10_seconds(self):
        aq = AQ(1, 0.0)
        self.assertEqual(run(aq, 0.0, 19, 0.5)[0], None)                   # 変えた直後(20 秒)は見ない
        nxt, t = run(aq, 19.0, 30, 0.7)
        self.assertEqual(nxt, 2)
        self.assertLessEqual(t - 20.0, 11.0)

    def test_steps_down_on_frame_skips(self):
        aq = AQ(1, 0.0)
        self.assertEqual(run(aq, 20.0, 30, 1.0, drops_per_sec=0.5)[0], 2)  # 10 秒に 5 回
        aq2 = AQ(1, 0.0)
        self.assertIsNone(run(aq2, 20.0, 60, 1.0, drops_per_sec=0.1)[0])   # 10 秒に 1 回なら、そのまま

    def test_short_hiccup_does_not_change(self):
        aq = AQ(1, 0.0)
        self.assertIsNone(run(aq, 20.0, 5, 0.5)[0])
        self.assertIsNone(run(aq, 25.0, 5, 1.0)[0])                         # 5 秒で戻った
        self.assertIsNone(run(aq, 30.0, 5, 0.5)[0])

    def test_steps_up_after_two_quiet_minutes(self):
        aq = AQ(2, 0.0)
        self.assertIsNone(run(aq, 20.0, 100, 1.0)[0])
        nxt, _ = run(aq, 120.0, 60, 1.0)
        self.assertEqual(nxt, 1)
        top = AQ(0, 0.0)
        self.assertIsNone(run(top, 20.0, 400, 1.0)[0])                     # いちばん上より上はない
        bottom = AQ(3, 0.0)
        self.assertIsNone(run(bottom, 20.0, 60, 0.3)[0])                   # いちばん下より下はない

    def test_bounce_blocks_going_up_for_30_minutes(self):
        aq = AQ(1, 0.0)
        aq.applied(0, 100.0)                                               # 上げた
        nxt, t = run(aq, 120.0, 30, 0.6)                                   # すぐ重くなった
        self.assertEqual(nxt, 1)
        aq.applied(1, t)
        self.assertIsNone(run(aq, t + 20, 600, 1.0)[0])                   # 10 分たっても上げない
        self.assertEqual(run(aq, t + 1830, 200, 1.0)[0], 0)               # 30 分後なら上げる

    def test_level_of(self):
        self.assertEqual(engine.auto_level_of(engine.Settings.from_dict({"preset": "auto"}).effective()), engine.AUTO_START)
        self.assertIsNone(engine.auto_level_of(engine.Settings.from_dict({"preset": "quality"}).effective()))


class CaptureFpsTests(unittest.TestCase):
    def test_set_fps_relaunches_the_capture(self):
        wc = engine.WindowCapture("ffmpeg", 0, 60, 1080, canvas=(1920, 1080), monitor=0, monitor_dim=(2560, 1440))
        wc.proc = mock.Mock()
        with mock.patch.object(wc, "_kill_proc") as kill, mock.patch.object(wc, "_launch") as launch:
            wc.set_fps(30)
            self.assertEqual(wc.fps, 30)
            kill.assert_called_once()
            launch.assert_called_once()
            wc.set_fps(30)                                                 # 同じなら、何もしない
            self.assertEqual(launch.call_count, 1)
        self.assertIn("framerate=30", wc._primary_graph())

    def test_set_fps_while_hidden_waits(self):
        wc = engine.WindowCapture("ffmpeg", 0, 60, 1080, canvas=(1920, 1080), monitor=0, monitor_dim=(2560, 1440))
        wc.proc, wc.hold = mock.Mock(), 1.0
        with mock.patch.object(wc, "_launch") as launch:
            wc.set_fps(30)
            launch.assert_not_called()
        self.assertEqual(wc.fps, 30)


    def test_drops_count_only_while_the_encoder_is_connected(self):
        import io
        for serving, want in ((False, 0), (True, 6)):
            wc = engine.WindowCapture("ffmpeg", 0, 30, 64, canvas=(64, 64), monitor=0, monitor_dim=(64, 64))
            wc._serving = serving
            proc = mock.Mock(stdout=io.BytesIO(b"\0" * wc.frame_bytes * 10))
            wc._read_frames(proc, wc._gen)                                  # 10 枚、送り出さずにためる(4 枚まで)
            self.assertEqual(wc.drops, want, serving)


class StreamerWatchTests(unittest.TestCase):
    def test_watch_applies_and_realigns(self):
        st = engine.Streamer.__new__(engine.Streamer)
        s = engine.Settings.from_dict({"preset": "auto", "source": "monitor"}).effective()
        st._auto = AQ(engine.AUTO_START, 0.0)
        st._ffmpeg_ctx = ("ffmpeg", engine.replace(s, **engine.AUTO_LADDER[2]), "h264_nvenc", None)
        st._gen, st.phase, st._resync_busy, st._adaptive_busy = 1, "live", False, False
        st._wincap = mock.Mock(fps=30, drops=0)
        st._watch_auto_quality(1, 1.0)
        self.assertEqual(st._auto.level, 2)                                # ほかの作り直しでずれた段階に合わせる
        st._wincap.fps = 60
        st._watch_auto_quality(1, 1.0)
        st._wincap.set_fps.assert_called_with(30)                          # 取り込みの fps もそろえる

    def test_adaptive_bitrate_is_off_with_auto(self):
        st = engine.Streamer.__new__(engine.Streamer)
        st.settings = engine.Settings.from_dict({"preset": "auto", "adaptive_bitrate": True, "source": "monitor"})
        st._gen, st.phase = 1, "live"
        with mock.patch("threading.Thread") as th:
            st._watch_adaptive_bitrate(1, 0.1)
            th.assert_not_called()


class ScreenTests(unittest.TestCase):
    def test_auto_choice_on_screen(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-preset="auto"', html)
        self.assertIn('data-desc="auto"', html)
        self.assertIn("auto_quality", js)


if __name__ == "__main__":
    unittest.main()
