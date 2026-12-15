"""商用レビュー(段階1: プライバシー)の修正を確かめるテスト。

- 映像を隠している間は、音も無音にする(C2)
- 自動ブラックアウトがオンなのに保護できない取り込み方式になったら、開始をやめる(C1)
- 前回の異常終了で残った一時フォルダを消す(M2)
- 配信の途中で鳴り始めたアプリは、ミキサーで既定ミュート(M5)
"""
import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import engine


class _Sink(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def write(self, b):
        with self.lock:
            return super().write(b)

    def snapshot(self) -> bytes:
        with self.lock:
            return self.getvalue()


def _run_feeder(gate) -> bytes:
    """非ゼロの音を 1 回だけ渡して、送り出された中身を返す。"""
    out = _Sink()
    f = engine.LoopbackFeeder({**engine.S32_INFO, "index": -1}, out)
    f.sample_bytes = 4
    f.gate = gate
    f.close_out = False
    with f._lock:
        f._buf += b"\x01\x02\x03\x04" * 960
    t = threading.Thread(target=f._run, daemon=True)
    t.start()
    end = time.monotonic() + 2.0
    while time.monotonic() < end and len(out.snapshot()) < 3840:
        time.sleep(0.01)
    f._stop.set()
    t.join(2)
    return out.snapshot()[:3840]


class HiddenAudioGateTests(unittest.TestCase):
    def test_gate_on_sends_silence(self):
        data = _run_feeder(lambda: True)
        self.assertEqual(len(data), 3840)
        self.assertEqual(data, bytes(3840), "隠している間に、音が漏れた")

    def test_gate_off_sends_sound(self):
        data = _run_feeder(lambda: False)
        self.assertEqual(data, b"\x01\x02\x03\x04" * 960)

    def test_streamer_gate_follows_hidden(self):
        st = engine.Streamer()
        self.assertFalse(st._audio_hidden())
        st._hidden = True
        self.assertTrue(st._audio_hidden())

    def test_make_feeder_passes_the_gate(self):
        g = lambda: True  # noqa: E731
        f = engine.make_feeder({**engine.S32_INFO, "silence": True}, io.BytesIO(), gate=g)
        self.assertIs(f.gate, g)


class FailClosedBlackoutTests(unittest.TestCase):
    def test_start_is_refused_without_a_switchable_capture(self):
        st = engine.Streamer()
        st._blackout_on = True
        st._wincap = None
        for src in ("monitor", "window"):
            with self.assertRaises(RuntimeError):
                st._require_protected_capture(engine.Settings(source=src))

    def test_allowed_when_protected_or_off(self):
        st = engine.Streamer()
        st._blackout_on = True
        st._wincap = object()
        st._require_protected_capture(engine.Settings(source="monitor"))
        st._blackout_on = False
        st._wincap = None
        st._require_protected_capture(engine.Settings(source="monitor"))
        st._blackout_on = True
        st._require_protected_capture(engine.Settings(source="phone"))       # 画面を映さない方式は、対象外

    def test_live_switch_is_on_by_default(self):
        self.assertTrue(engine.Settings().live_switch)


class StaleRunDirTests(unittest.TestCase):
    def test_dead_pid_dirs_are_removed_live_ones_kept(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dead, alive, mine, other = (root / "run-999999", root / "run-1234", root / f"run-{os.getpid()}", root / "keep-me")
            for d in (dead, alive, mine, other):
                d.mkdir()
                (d / "secret.txt").write_text("x", encoding="utf-8")
            with mock.patch.object(engine, "process_exe_map", return_value={1234: "VRChatScreenShare.exe"}):
                n = engine.clean_stale_run_dirs(root)
            self.assertEqual(n, 1)
            self.assertFalse(dead.exists())
            for d in (alive, mine, other):
                self.assertTrue(d.exists(), d)

    def test_nothing_is_removed_when_the_process_list_is_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "run-999999"
            d.mkdir()
            with mock.patch.object(engine, "process_exe_map", return_value={}):
                self.assertEqual(engine.clean_stale_run_dirs(Path(td)), 0)
            self.assertTrue(d.exists())


class MixerLateJoinTests(unittest.TestCase):
    def _poll_once(self, mf, sessions):
        calls = {"n": 0}

        def wait(_t):
            calls["n"] += 1
            mf._stop.set()
            return True
        with mock.patch.object(engine, "list_audio_sessions", return_value=sessions), \
                mock.patch.object(mf, "_spawn", lambda exe: mf._src.__setitem__(exe.lower(), engine._MixSource(exe))), \
                mock.patch.object(mf, "_drop", lambda key: None), \
                mock.patch.object(mf._stop, "wait", wait):
            mf._poll_loop()
        mf._stop.clear()

    def test_apps_at_start_play_late_ones_are_muted(self):
        mf = engine.MixFeeder({"gains": {}}, io.BytesIO())
        self._poll_once(mf, [{"pid": 1, "exe": "Game.exe", "state": 1, "peak": 0.5}])
        self.assertGreater(mf.gain_of("game.exe"), 0)
        self.assertEqual(mf.late_muted, [])
        mf._src["game.exe"] = engine._MixSource("Game.exe")
        self._poll_once(mf, [{"pid": 1, "exe": "Game.exe", "state": 1, "peak": 0.5},
                             {"pid": 2, "exe": "Outlook.exe", "state": 1, "peak": 0.5}])
        self.assertEqual(mf.gain_of("outlook.exe"), 0.0)
        self.assertEqual(mf.late_muted, ["Outlook"])
        st = engine.Streamer()
        st._feeder = mf
        self.assertIn("mix_new", st.snapshot()["warnings"])
        mf.set_gain("Outlook.exe", mute=False)
        self.assertGreater(mf.gain_of("outlook.exe"), 0)
        self.assertEqual(mf.late_muted, [])

    def test_saved_gain_is_respected(self):
        mf = engine.MixFeeder({"gains": {"outlook.exe": {"vol": 80, "mute": False}}}, io.BytesIO())
        mf._first_poll = False
        self._poll_once(mf, [{"pid": 2, "exe": "Outlook.exe", "state": 1, "peak": 0.5}])
        self.assertAlmostEqual(mf.gain_of("outlook.exe"), 0.8)


class NotAudioAppsTests(unittest.TestCase):
    def test_vrchat_is_never_the_followed_audio(self):
        self.assertIn("vrchat.exe", engine.NOT_AUDIO_APPS)


if __name__ == "__main__":
    unittest.main()
