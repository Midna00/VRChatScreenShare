"""音楽モードの画面(MusicCanvas)の新しいデザインの約束を確かめる。"""
from __future__ import annotations

import colorsys
import itertools
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import music_overlay as mo  # noqa: E402

FF = str(ROOT / "bin" / "ffmpeg.exe")


def _inside(rect: tuple, w: int = mo.W, h: int = mo.H) -> bool:
    x, y, rw, rh = rect
    return x >= 0 and y >= 0 and x + rw <= w and y + rh <= h


@unittest.skipUnless(sys.platform == "win32", "GDI は Windows だけ")
class CanvasDesignTests(unittest.TestCase):
    def test_every_layout_stays_on_screen(self):
        for style, lyr, prog, vis in itertools.product(mo.LYRIC_STYLES, (True, False), (True, False), (True, False)):
            with self.subTest(style=style, lyrics=lyr, progress=prog, visualizer=vis):
                L = mo.canvas_layout(style, lyr, prog, vis)
                ax, ay, asz = L["art"]
                self.assertTrue(_inside((ax, ay, asz, asz)))
                self.assertTrue(_inside(L["head"]))
                if prog:
                    px, py, pw = L["prog"]
                    self.assertTrue(_inside((px, py, pw, 40)))       # バーと、その下の時間
                else:
                    self.assertIsNone(L["prog"])
                if lyr:
                    self.assertTrue(_inside(L["lyr"]))
                else:
                    self.assertIsNone(L["lyr"])
                self.assertEqual(L["vis"] is not None, vis)

    def test_big_lyric_styles_fall_back_to_standard_without_lyrics(self):
        for style in ("large", "karaoke"):
            self.assertEqual(mo.canvas_layout(style, False, True, True)["style"], "standard")
            self.assertEqual(mo.canvas_layout(style, True, True, True)["style"], style)

    def test_card_avoids_dark_orange_that_looks_brown(self):
        orange, purple = (255, 160, 60), (150, 80, 230)
        small = mo._small_bg(((20, 10, 5), orange, purple), "card")
        b, g, r = small[0], small[1], small[2]
        hue = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)[0]
        self.assertTrue(0.65 <= hue <= 0.85, hue)            # 紫のカード

    def test_tracking_is_included_in_the_measured_width(self):
        with mo._GDI_LOCK:
            gdi32, user32 = mo._init_win32()
            hdc, hbmp, old, _ = mo._make_dib(gdi32, 8, 8)
            try:
                plain = mo._text_width(gdi32, user32, hdc, "NOW PLAYING", 17, 600, 0)
                spaced = mo._text_width(gdi32, user32, hdc, "NOW PLAYING", 17, 600, 2)
            finally:
                mo._free_dib(gdi32, hdc, hbmp, old)
        self.assertGreaterEqual(spaced - plain, 2 * 10)

    def test_frames_render_with_long_text_and_lyric_lines_move(self):
        mc = mo.MusicCanvas(FF, beat_fn=lambda: (0.0, 0.0, [0.3] * 16), lyric_style="large")
        cov = bytes((40, 70, 230, 255)) * (mo.COVER_PX * mo.COVER_PX)
        mc.update_cover(None, bgra_override=cov, now=0.0)
        mc.update_state("とても長い曲名 " * 8, "아이유 · Artist", "一行目の歌詞 " * 10, "Next line", 10.0, 200.0,
                        "Spotify", "t1", now=0.0)
        f1 = mc.render_frame_bgra(now=5.0)
        self.assertEqual(len(f1), mo.W * mo.H * 4)
        mc.update_state("とても長い曲名 " * 8, "아이유 · Artist", "二行目の歌詞", "", 11.0, 200.0, "Spotify", "t1", now=5.5)
        moving = mc.render_frame_bgra(now=5.6)              # 行が上へ流れている途中
        settled = mc.render_frame_bgra(now=6.5)
        self.assertNotEqual(moving, settled)
        mc.stop()
        self.assertEqual(mc._dibs, {})                       # GDI の画像を返した

    def test_look_changes_on_the_next_frame(self):
        mc = mo.MusicCanvas(FF, beat_fn=lambda: (0.0, 0.0, [0.3] * 16), lyric_style="standard")
        cov = bytes((40, 70, 230, 255)) * (mo.COVER_PX * mo.COVER_PX)
        mc.update_cover(None, bgra_override=cov, now=0.0)
        mc.update_state("曲名", "歌手", "今の行", "次の行", 10.0, 200.0, "Spotify", "t1", now=0.0)
        std = mc.render_frame_bgra(now=5.0)
        bg_id = mc._cur_bg_id
        mc.set_look(lyric_style="karaoke")                   # 背景の種類が変わる → 背景を作り直す
        self.assertEqual((mc.lyric_style, mc._bg_mode), ("karaoke", "card"))
        self.assertNotEqual(mc._cur_bg_id, bg_id)
        karaoke = mc.render_frame_bgra(now=5.0)
        self.assertNotEqual(std, karaoke)
        bg_id = mc._cur_bg_id
        mc.set_look(lyric_style="large", visualizer=False)   # ぼかし背景へ戻る
        self.assertEqual((mc._bg_mode, mc.visualizer), ("blur", False))
        self.assertNotEqual(mc._cur_bg_id, bg_id)
        bg_id = mc._cur_bg_id
        mc.set_look(lyric_style="side", show_progress=False)  # 背景はそのまま(作り直さない)
        self.assertEqual(mc._cur_bg_id, bg_id)
        mc.set_look(lyric_style="nope")                       # 知らない名前は無視する
        self.assertEqual(mc.lyric_style, "side")
        self.assertEqual(len(mc.render_frame_bgra(now=6.0)), mo.W * mo.H * 4)
        mc.stop()

    def test_placeholder_art_shows_a_note(self):
        with mo._GDI_LOCK:
            gdi32, user32 = mo._init_win32()
            art = mo._make_art_bgra(gdi32, user32, mo.make_placeholder_bgra(), False, 200, 20, (255, 255, 255))
        center = art[(100 * 200 + 100) * 4:(100 * 200 + 140) * 4]
        self.assertGreater(len(set(center[0::4])), 2)        # 中央に音符の形がある
        self.assertEqual(art[3], 0)                         # 角は透明(角丸)
        self.assertEqual(art[(100 * 200 + 100) * 4 + 3], 255)


if __name__ == "__main__":
    unittest.main()
