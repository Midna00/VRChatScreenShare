"""画面共有を、かくかくさせない・安定させるための約束(v1.5.1)。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402


class SmoothShareTests(unittest.TestCase):
    def test_relay_fifo_absorbs_gpu_jitter(self):
        # GPU 100% の 1080p60 で、2 枚では重複・飛ばしが 1 秒に 4 回近く出た。4 枚ならほぼ 0(実測)
        wc = engine.WindowCapture("ffmpeg", 0, 60, 1080, canvas=(1920, 1080), monitor=0, monitor_dim=(2560, 1440))
        self.assertGreaterEqual(wc._q.maxlen, 4)
        self.assertLessEqual(wc._q.maxlen, 6)            # 遅れを増やしすぎない

    def test_segment_is_always_one_second(self):
        for preset in (*engine.PRESETS, "custom"):
            for old in (0.5, 1.0, 2.0):
                s = engine.Settings.from_dict({"preset": preset, "segment": old}).effective()
                self.assertEqual(s.segment, 1.0, (preset, old))
        self.assertEqual(engine.Settings().segment, 1.0)

    def test_segment_choice_is_gone_from_the_screen(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("set-segment", html)
        self.assertNotIn("set-segment", js)


if __name__ == "__main__":
    unittest.main()
