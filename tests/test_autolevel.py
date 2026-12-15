"""自動音量(audio_level / dynaudnorm)の、単体テスト + 実際の音で、大小の差が縮まることの確認。"""
import math
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import profiles  # noqa: E402

FF = engine.find_ffmpeg()


class ChainTests(unittest.TestCase):
    def test_default_chain_is_unchanged(self):
        self.assertEqual(engine.audio_chain(engine.Settings()), engine.LIMITER)

    def test_leveler_comes_before_compressor_and_limiter(self):
        c = engine.audio_chain(engine.Settings(audio_level=True, audio_compress=True, audio_delay_ms=100))
        parts = c.split(",", 1)[0], c
        self.assertTrue(c.index("adelay") < c.index("dynaudnorm") < c.index("acompressor") < c.index("alimiter"))
        self.assertTrue(c.endswith(engine.LIMITER))                      # リミッターは、最後(音割れを防ぐ)

    def test_leveler_alone(self):
        c = engine.audio_chain(engine.Settings(audio_level=True))
        self.assertEqual(c, f"{engine.LEVELER},{engine.LIMITER}")

    def test_pipe_audio_keeps_its_prefix(self):
        c = engine.audio_chain(engine.Settings(audio_level=True), {"fmt": "s32le"})
        self.assertTrue(c.startswith("aresample=async=1:first_pts=0,volume=12dB,"))
        self.assertIn("dynaudnorm", c)

    def test_setting_is_bool_only_and_saved_in_profiles(self):
        self.assertFalse(engine.Settings().audio_level)
        self.assertTrue(engine.Settings.from_dict({"audio_level": True}).audio_level)
        for bad in (1, "true", None, [True]):
            self.assertFalse(engine.Settings.from_dict({"audio_level": bad}).audio_level)
        self.assertIn("audio_level", profiles.FIELDS)

    def test_max_gain_is_limited(self):
        self.assertIn("m=15", engine.LEVELER)                            # 無音に近い部分の雑音を、持ち上げすぎない
        self.assertIn("t=0.003", engine.LEVELER)                         # ピークが -50 dB より小さい部分は、持ち上げない


def rms_db(path, t0, t1):
    w = wave.open(str(path))
    sr = w.getframerate()
    w.setpos(int(t0 * sr))
    data = w.readframes(int((t1 - t0) * sr))
    w.close()
    s = struct.unpack("<%dh" % (len(data) // 2), data)
    return 10 * math.log10(sum(x * x for x in s) / max(1, len(s)) / 32768 ** 2 + 1e-12)


def peak(path):
    w = wave.open(str(path))
    data = w.readframes(w.getnframes())
    w.close()
    return max(abs(x) for x in struct.unpack("<%dh" % (len(data) // 2), data)) / 32768


@unittest.skipUnless(FF, "ffmpeg がありません")
class RealAudioTests(unittest.TestCase):
    def run_ff(self, *args):
        subprocess.run([FF, "-hide_banner", "-v", "error", "-y", *args], check=True, creationflags=engine.CREATE_NO_WINDOW)

    def test_loud_and_quiet_sections_get_closer(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            # 10 秒ごとに、大きい(-12 dB ほど)と小さい(-32 dB ほど)が入れ替わる、ノイズ
            self.run_ff("-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:r=48000:a=1", "-af", "volume='if(lt(mod(t,20),10),0.25,0.025)':eval=frame",
                        "-ac", "2", str(d / "in.wav"))
            self.run_ff("-i", str(d / "in.wav"), "-af", engine.audio_chain(engine.Settings(audio_level=True)), str(d / "out.wav"))
            before = rms_db(d / "in.wav", 5, 9) - rms_db(d / "in.wav", 15, 19)
            after = rms_db(d / "out.wav", 5, 9) - rms_db(d / "out.wav", 15, 19)
            self.assertGreater(before, 15)
            self.assertLess(after, before - 4)                           # 差が、4 dB 以上、縮まる(実測: 約 20 dB → 約 14 dB)
            self.assertLess(peak(d / "out.wav"), 0.95)                   # 音割れしない(リミッターが、最後)

    def test_off_leaves_the_levels_alone(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.run_ff("-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:r=48000:a=1", "-af", "volume='if(lt(mod(t,20),10),0.25,0.025)':eval=frame",
                        "-ac", "2", str(d / "in.wav"))
            self.run_ff("-i", str(d / "in.wav"), "-af", engine.audio_chain(engine.Settings()), str(d / "out.wav"))
            diff_in = rms_db(d / "in.wav", 5, 9) - rms_db(d / "in.wav", 15, 19)
            diff_out = rms_db(d / "out.wav", 5, 9) - rms_db(d / "out.wav", 15, 19)
            self.assertAlmostEqual(diff_in, diff_out, delta=1.5)

    def test_does_not_change_the_length(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.run_ff("-f", "lavfi", "-i", "sine=f=440:d=10:sample_rate=48000", "-ac", "2", str(d / "in.wav"))
            self.run_ff("-i", str(d / "in.wav"), "-af", engine.audio_chain(engine.Settings(audio_level=True)), str(d / "out.wav"))
            with wave.open(str(d / "in.wav")) as a, wave.open(str(d / "out.wav")) as b:
                self.assertAlmostEqual(a.getnframes() / a.getframerate(), b.getnframes() / b.getframerate(), delta=0.2)

    def test_silence_stays_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.run_ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "5", str(d / "in.wav"))
            self.run_ff("-i", str(d / "in.wav"), "-af", engine.audio_chain(engine.Settings(audio_level=True)), str(d / "out.wav"))
            self.assertLess(peak(d / "out.wav"), 0.001)                  # 無音を、雑音に変えない


if __name__ == "__main__":
    unittest.main()
