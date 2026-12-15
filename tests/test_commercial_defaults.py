"""商用レビュー(段階4: 既定値・エンコーダ・色・配布物・案内)の修正を確かめるテスト。"""
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import engine
import speedtest
import topaz

ROOT = Path(engine.__file__).parent
FF = str(ROOT / "bin" / "ffmpeg.exe")


class DefaultPresetTests(unittest.TestCase):
    """S5: 実機の VRChat で映ることが確かめられている 720p を既定にする。"""

    def test_new_users_start_with_compat(self):
        self.assertEqual(engine.Settings().preset, "compat")
        self.assertEqual(engine.Settings.from_dict({}).preset, "compat")
        self.assertEqual(engine.Settings.from_dict({"preset": "bogus"}).preset, "compat")

    def test_saved_choice_is_kept(self):
        self.assertEqual(engine.Settings.from_dict({"preset": "recommended"}).preset, "recommended")

    def test_speed_test_never_recommends_unverified_quality(self):
        self.assertNotIn("quality", [k for k, _l, _b in speedtest.LADDER])
        for up in (50, 200, 1000):
            self.assertNotEqual(speedtest.recommend(up)["preset"], "quality")


class MediaFoundationEncoderTests(unittest.TestCase):
    """S6: GPU のエンコーダが無い PC でも、Windows 標準の h264_mf で配信できる。"""

    def test_mf_is_the_last_resort(self):
        self.assertEqual(engine._ENCODER_ORDER[-1], "h264_mf")
        self.assertEqual(engine.Settings.from_dict({"encoder": "h264_mf"}).encoder, "h264_mf")

    def test_mf_args_have_no_named_profile(self):
        a = engine._encoder_args("h264_mf", 3000, 1.0, "main")
        self.assertEqual(a[:2], ["-c:v", "h264_mf"])
        self.assertNotIn("-profile:v", a)                     # 名前では受け付けず、起動に失敗する(実測)
        self.assertIn("3000k", a)
        self.assertNotIn("-profile:v", topaz.video_args("h264_mf"))

    def test_failure_advice_points_to_an_encoder_that_exists(self):
        msg = engine.explain_ffmpeg_failure(["Cannot load nvcuda.dll", "OpenEncodeSession failed"], engine.Settings())
        self.assertIn("h264_mf", msg)
        self.assertNotIn("libx264", msg)

    @unittest.skipUnless(os.path.exists(FF), "同梱の ffmpeg がない")
    def test_bundled_ffmpeg_can_encode_with_mf_and_keyframes_follow_the_segment(self):
        out = Path(os.environ.get("TEMP", ".")) / "vrcss_mf_test.ts"
        s = engine.Settings(source="test", audio_device="").effective()
        a = engine.build_ffmpeg_args(FF, s, "h264_mf", engine.Ports(rtsp=1, hls=2))
        k = a.index("-f", len(a) - 6)
        a = a[:k] + ["-t", "3", "-f", "mpegts", str(out)]
        a.remove("-progress")
        a.remove("pipe:1")
        try:
            r = subprocess.run(a, capture_output=True, text=True, timeout=60, creationflags=engine.CREATE_NO_WINDOW)
            self.assertEqual(r.returncode, 0, r.stderr[-500:])
            info = subprocess.run([FF, "-hide_banner", "-i", str(out), "-vf", "showinfo", "-f", "null", "-"],
                                  capture_output=True, text=True, timeout=60, creationflags=engine.CREATE_NO_WINDOW).stderr
            self.assertGreaterEqual(info.count("iskey:1"), 3)    # 区間(1 秒)ごとにキーフレーム
        finally:
            out.unlink(missing_ok=True)


class ColorSpaceTests(unittest.TestCase):
    """M14: 色の変換を BT.709 にそろえ、目印を付ける。"""

    def vf(self, **kw):
        s = engine.Settings(audio_device="", **kw).effective()
        cap = {"port": 1, "w": 640, "h": 360} if kw.get("source") == "window" else None
        a = engine.build_ffmpeg_args("ff", s, "h264_nvenc", engine.Ports(), None, None, cap)
        return a[a.index("-vf") + 1] if "-vf" in a else a[a.index("-filter_complex") + 1]

    def test_every_source_converts_to_bt709(self):
        for src in ("monitor", "window", "test", "music"):
            vf = self.vf(source=src)
            self.assertIn("out_color_matrix=bt709", vf, src)
            self.assertIn("colorspace=bt709", vf, src)

    def test_topaz_output_is_tagged(self):
        args = topaz.build_args("ffmpeg", "h264_nvenc", 8554, "a" * 20)
        self.assertIn("colorspace=bt709", args[args.index("-vf") + 1])

    @unittest.skipUnless(os.path.exists(FF), "同梱の ffmpeg がない")
    def test_colors_survive_the_round_trip(self):
        """RGB(48,192,80)を変換し、BT.709 として戻すと、元の色に近い(BT.601 のままだと、緑が 20 以上ずれた)。"""
        base = [FF, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x30C050:s=64x64", "-frames:v", "1"]
        conv = f"scale=flags=bicubic:{engine.YUV709_CONV},format=yuv420p,{engine.YUV709_TAG}"
        yuv = subprocess.run(base + ["-vf", conv, "-f", "rawvideo", "-"], capture_output=True, timeout=30,
                             creationflags=engine.CREATE_NO_WINDOW).stdout
        rgb = subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "yuv420p",
                              "-video_size", "64x64", "-i", "-", "-vf", "scale=in_color_matrix=bt709:in_range=tv,format=rgb24",
                              "-f", "rawvideo", "-"], input=yuv, capture_output=True, timeout=30,
                             creationflags=engine.CREATE_NO_WINDOW).stdout
        r, g, b = rgb[0], rgb[1], rgb[2]
        self.assertLessEqual(abs(r - 48) + abs(g - 192) + abs(b - 80), 9, (r, g, b))


class SensitiveWindowTests(unittest.TestCase):
    """M8・L1: 分からない窓・全画面の窓には、再描画の要求などを送らない。"""

    def test_unknown_owner_is_protected(self):
        with mock.patch.object(engine, "window_process", lambda h: (0, "")):
            self.assertTrue(engine.window_is_sensitive(5))

    def test_listed_game_is_protected(self):
        with mock.patch.object(engine, "window_process", lambda h: (9, "VALORANT.exe")):
            self.assertTrue(engine.window_is_sensitive(5))

    def test_fullscreen_window_of_unlisted_app_is_protected(self):
        with mock.patch.object(engine, "window_process", lambda h: (9, "somegame.exe")), \
                mock.patch.object(engine, "_covers_monitor", lambda h: True):
            self.assertTrue(engine.window_is_sensitive(5))

    def test_ordinary_window_is_not(self):
        with mock.patch.object(engine, "window_process", lambda h: (9, "notepad.exe")), \
                mock.patch.object(engine, "_covers_monitor", lambda h: False):
            self.assertFalse(engine.window_is_sensitive(5))

    def test_desktop_covers_the_monitor(self):
        import ctypes
        self.assertTrue(engine._covers_monitor(ctypes.windll.user32.GetDesktopWindow()))
        self.assertFalse(engine._covers_monitor(0x7FFFFFF0))       # 存在しない窓


class DistributionTests(unittest.TestCase):
    """S10・S13: 配布 ZIP の案内と、ライセンスの全文。"""

    def test_licenses_are_present_and_copied(self):
        names = {p.name for p in (ROOT / "licenses").iterdir()}
        for n in ("MediaMTX-LICENSE.txt", "Apache-2.0.txt", "FFmpeg-LGPL-3.0.txt", "GPL-3.0.txt", "PortAudio-LICENSE.txt",
                  "PyAudioWPatch-LICENSE.txt", "Python-3.12-LICENSE.txt", "PyInstaller-COPYING.txt"):
            self.assertIn(n, names)
        self.assertIn("Copyright (c) 2019 aler9", (ROOT / "licenses" / "MediaMTX-LICENSE.txt").read_text(encoding="utf-8"))
        ps = (ROOT / "release.ps1").read_text(encoding="ascii")
        self.assertIn("Copy-Item licenses", ps)
        self.assertIn("Copy-Item README.txt", ps)

    def test_notices_state_the_real_licenses(self):
        t = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("LGPL-3.0-or-later", t)
        self.assertNotIn("LGPL-2.1+", t)
        self.assertNotIn("MIT 系", t)                           # PyAudioWPatch は Apache-2.0

    def test_zip_readme_tells_how_to_start_and_uninstall(self):
        t = (ROOT / "README.txt").read_text(encoding="utf-8-sig")
        for word in ("VRChatScreenShare.exe", "展開", "詳細情報", "アンインストール", "Allow Untrusted URLs"):
            self.assertIn(word, t)
        self.assertNotIn("start.bat", t)

    def test_readme_first_step_is_the_exe(self):
        t = (ROOT / "README.md").read_text(encoding="utf-8")
        steps = t[t.index("## 使い方"):t.index("### 音楽モード")]
        self.assertIn("VRChatScreenShare.exe", steps.splitlines()[2])
        self.assertIn("1.1.1.1", t)                             # 通信先の洗い出しの漏れ


class ViewerGuidanceTests(unittest.TestCase):
    """S11・M19: VRChat 側の必須設定を、目立つ場所に出す。読み上げを埋めない。"""

    def setUp(self):
        self.html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")

    def test_untrusted_url_note_is_a_notice_next_to_the_link(self):
        i_link = self.html.index('id="link-note"')
        i_note = self.html.index('id="viewer-note"')
        self.assertLess(i_note - i_link, 300)
        self.assertIn('class="notice info" id="viewer-note"', self.html)
        self.assertIn("あなた自身も", self.html)

    def test_live_timer_and_countdown_stay_out_of_live_regions(self):
        self.assertIn('id="live-time" aria-hidden="true"', self.html)
        self.assertNotIn("読み取ってください（あと", self.js)

    def test_toggle_labels_do_not_repeat_the_state(self):
        self.assertNotIn("ミュート中(解除する)", self.js)
        self.assertNotIn("映像を隠し中(戻す)", self.js)


if __name__ == "__main__":
    unittest.main()
