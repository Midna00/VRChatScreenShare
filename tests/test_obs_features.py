"""OBS を参考に足した機能(映像の補正・録画とリプレイ・ホットキー・緊急の操作・起動オプション)の単体テスト + 敵対的テスト。"""
import ctypes
import os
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
import server  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

FF = engine.find_ffmpeg()
NOWIN = engine.CREATE_NO_WINDOW


class FxTests(unittest.TestCase):
    def test_defaults_add_nothing(self):
        self.assertEqual(engine.fx_filter(engine.Settings()), "")
        a = engine.build_ffmpeg_args("ff", engine.Settings(source="test", audio_device="").effective(), "libx264", engine.Ports())
        self.assertNotIn("lutyuv", " ".join(a))
        self.assertNotIn("unsharp", " ".join(a))

    def test_each_control_builds_its_filter(self):
        S = engine.Settings
        self.assertIn("lutyuv", engine.fx_filter(S(fx_brightness=10)))
        self.assertIn("lutyuv", engine.fx_filter(S(fx_contrast=120)))
        self.assertIn("lutyuv", engine.fx_filter(S(fx_gamma=150)))
        self.assertEqual(engine.fx_filter(S(fx_saturation=0)), ",hue=s=0.000")
        self.assertIn("unsharp", engine.fx_filter(S(fx_sharpen=50)))
        self.assertNotIn("eq=", engine.fx_filter(S(fx_brightness=10, fx_contrast=110, fx_saturation=90, fx_gamma=120, fx_sharpen=10)))   # eq は GPL(同梱の LGPL 版には、ない)

    def test_applied_after_the_conversion_for_every_video_source_except_music(self):
        for src, kw in (("monitor", {}), ("test", {}), ("window", {})):
            s = engine.Settings(source=src, audio_device="", fx_sharpen=30).effective()
            a = engine.build_ffmpeg_args("ff", s, "libx264", engine.Ports(), None, None, {"port": 1, "w": 640, "h": 360} if src == "window" else None)
            vf = a[a.index("-vf") + 1]
            self.assertRegex(vf, r"format=yuv420p,setparams=[^,]*,unsharp", src)     # M14: BT.709 の目印のあとに、効果
        m = engine.Settings(source="music", audio_device="", fx_sharpen=30).effective()
        a = engine.build_ffmpeg_args("ff", m, "libx264", engine.Ports(), None, {})
        self.assertNotIn("unsharp", " ".join(a))

    def test_values_are_clamped_and_hostile_types_ignored(self):
        s = engine.Settings.from_dict({"fx_brightness": 10 ** 9, "fx_contrast": -5, "fx_saturation": 5000, "fx_gamma": 0, "fx_sharpen": -3})
        self.assertEqual((s.fx_brightness, s.fx_contrast, s.fx_saturation, s.fx_gamma, s.fx_sharpen), (50, 50, 200, 50, 0))
        for bad in ("x", None, [1], {"a": 1}, float("nan"), float("inf")):
            s2 = engine.Settings.from_dict({"fx_brightness": bad, "fx_contrast": bad})
            self.assertEqual((s2.fx_brightness, s2.fx_contrast), (0, 100), repr(bad))

    @unittest.skipUnless(FF, "ffmpeg がありません")
    def test_the_filters_run_in_the_bundled_ffmpeg_at_the_extremes(self):
        for kw in ({"fx_brightness": 50, "fx_contrast": 150, "fx_gamma": 200, "fx_saturation": 200, "fx_sharpen": 100},
                   {"fx_brightness": -50, "fx_contrast": 50, "fx_gamma": 50, "fx_saturation": 0, "fx_sharpen": 0}):
            fx = engine.fx_filter(engine.Settings(**kw))
            r = subprocess.run([FF, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=5", "-vf", "format=yuv420p" + fx,
                                "-frames:v", "3", "-f", "null", "-"], capture_output=True, creationflags=NOWIN)
            self.assertEqual(r.returncode, 0, r.stderr[-200:])

    @unittest.skipUnless(FF, "ffmpeg がありません")
    def test_controls_move_the_picture_in_the_expected_direction(self):
        def y(fx, color="0x404040"):
            r = subprocess.run([FF, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=64x64,format=yuv420p", "-vf", "format=yuv420p" + fx,
                                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"], capture_output=True, creationflags=NOWIN)
            return r.stdout[0]
        S = engine.Settings
        base = y("")
        self.assertGreater(y(engine.fx_filter(S(fx_brightness=20))), base)
        self.assertLess(y(engine.fx_filter(S(fx_brightness=-20))), base)
        self.assertGreater(y(engine.fx_filter(S(fx_gamma=200))), base)
        self.assertLess(y(engine.fx_filter(S(fx_contrast=150))), base)             # 暗い色は、コントラストを上げると、より暗くなる
        self.assertGreater(y(engine.fx_filter(S(fx_contrast=150)), "0xC0C0C0"), y("", "0xC0C0C0"))


class RecorderTests(unittest.TestCase):
    def test_replay_choices(self):
        for v, e in ((0, 0), (15, 15), (16, 15), (45, 30), (100, 120), (10 ** 6, 0), (-5, 0), ("30", 0), (None, 0), (True, 0), (float("nan"), 0), (30.4, 30)):
            self.assertEqual(recorder.clean_replay_seconds(v), e, repr(v))

    def test_names_come_from_the_time_only(self):
        d = Path("C:/x")
        p = recorder.record_path(d, 1_700_000_000.0)
        self.assertRegex(p.name, r"^\d{8}-\d{6}\.mp4$")
        self.assertRegex(recorder.replay_path(d, 1_700_000_000.0).name, r"^replay-\d{8}-\d{6}\.mp4$")
        self.assertTrue(recorder.record_path(d, 1_700_000_000.0, "-2").name.endswith("-2.mp4"))
        self.assertEqual(recorder.videos_dir().name, "VRChat画面配信")

    def test_build_args_variants(self):
        ring = Path("C:/tmp/ring 100%")
        both = recorder.build_args("ff", 8554, Path("C:/v/a.mp4"), ring)
        self.assertEqual(both.count("copy"), 2)                                  # どちらも、再エンコードしない
        self.assertIn("+frag_keyframe+empty_moov+default_base_moof", both)
        self.assertEqual(both[both.index("-flush_packets") + 1], "1")                 # 動きの少ない画面でも、すぐディスクに書く(クラッシュに強い)
        self.assertIn("rb_%Y%m%d-%H%M%S.ts", both)                              # 輪のファイル名は、相対(フォルダの名前に % があっても、壊れない)
        self.assertNotIn(str(ring), " ".join(both))
        self.assertEqual(both[both.index("-i") + 1], "rtsp://127.0.0.1:8554/live")
        only_ring = recorder.build_args("ff", 8554, None, ring)
        self.assertNotIn("mp4", only_ring)
        only_rec = recorder.build_args("ff", 8554, Path("C:/v/a.mp4"), None)
        self.assertNotIn("segment", only_rec)
        with self.assertRaises(ValueError):
            recorder.build_args("ff", 8554, None, None)

    def test_ring_selection_and_pruning(self):
        with tempfile.TemporaryDirectory() as d:
            ring = Path(d)
            now = 10_000.0
            for i, age in enumerate((100, 50, 20, 9, 5, 2, 0)):
                p = ring / f"rb_{i:03d}.ts"
                p.write_bytes(b"x")
                os.utime(p, (now - age, now - age))
            (ring / "other.txt").write_text("x")
            files = recorder.ring_files(ring)
            self.assertEqual(len(files), 7)                                       # rb_*.ts だけ
            sel = recorder.select_replay(files, 10, now)
            self.assertEqual([p.name for p in sel], ["rb_003.ts", "rb_004.ts", "rb_005.ts", "rb_006.ts"])      # 直近 10 秒(+ 1 区間)
            self.assertEqual(recorder.select_replay(files, 0, now)[-1].name, "rb_006.ts")
            self.assertEqual(recorder.select_replay([], 30, now), [])
            n = recorder.prune(ring, 15, now)                                     # 15 + 12 秒より古いものを消す
            self.assertEqual(n, 2)
            self.assertEqual(len(recorder.ring_files(ring)), 5)
            self.assertTrue((ring / "other.txt").exists())
        self.assertEqual(recorder.ring_files(Path("C:/no/such/dir")), [])

    def test_concat_list_escapes_hostile_names(self):
        txt = recorder.concat_list_text([Path("C:/a/it's.ts"), Path("C:\\b\\c d.ts")])
        self.assertIn("file 'C:/a/it'\\''s.ts'", txt)
        self.assertIn("file 'C:/b/c d.ts'", txt)
        self.assertTrue(txt.endswith("\n"))
        a = recorder.concat_args("ff", Path("l.txt"), Path("o.mp4"))
        self.assertIn("copy", a)
        self.assertIn("-safe", a)

    def test_free_bytes(self):
        self.assertGreater(recorder.free_bytes(Path(tempfile.gettempdir()) / "no" / "such"), 0)      # 無いフォルダは、親で調べる
        with mock.patch.object(recorder.shutil, "disk_usage", side_effect=OSError):
            self.assertEqual(recorder.free_bytes(Path("C:/")), 0)

    @unittest.skipUnless(FF, "ffmpeg がありません")
    def test_real_replay_concat_produces_a_playable_mp4(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            segs = []
            for i in range(3):
                p = d / f"rb_{i}.ts"
                subprocess.run([FF, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
                                "-t", "2", "-c:v", "mpeg4", "-c:a", "aac", "-f", "mpegts", str(p)], check=True, creationflags=NOWIN)
                segs.append(p)
            lst = d / "l.txt"
            lst.write_text(recorder.concat_list_text(segs), encoding="utf-8")
            out = d / "o.mp4"
            r = subprocess.run(recorder.concat_args(FF, lst, out), capture_output=True, creationflags=NOWIN)
            self.assertEqual(r.returncode, 0, r.stderr[-200:])
            info = subprocess.run([FF, "-hide_banner", "-i", str(out)], capture_output=True, text=True, creationflags=NOWIN).stderr
            self.assertIn("Duration: 00:00:06", info)
            self.assertIn("Audio: aac", info)


class HotkeyParseTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(hotkey.parse("ctrl+alt+m")[2], "Ctrl+Alt+M")
        self.assertEqual(hotkey.parse("Alt+Ctrl+Shift+Win+F12")[2], "Ctrl+Alt+Shift+Win+F12")        # 順番は、そろえる
        self.assertEqual(hotkey.parse("F9")[2], "F9")
        self.assertEqual(hotkey.parse("Ctrl+PageDown")[2], "Ctrl+PageDown")
        self.assertEqual(hotkey.parse("Ctrl+Num0")[2], "Ctrl+Num0")
        self.assertEqual(hotkey.parse("Shift+Space")[2], "Shift+Space")

    def test_invalid_and_hostile(self):
        bad = ["", " ", None, 5, [], "M", "A", "1", "Space", "Ctrl", "Ctrl+", "+M", "Ctrl+Alt", "Ctrl+Ctrl+M", "Ctrl+Alt+F25", "Ctrl+Alt+ｍ", "Ctrl+Alt+M+N",
               "Ctrl + Alt + M x", "Ctrl+Alt+\x00", "Ctrl+Alt+" + "a" * 100, "Meta+M", "Ctrl+Alt+Esc", "Ctrl+Alt+K\u212a", "ctrl+alt+\u0131"]
        for b in bad:
            self.assertIsNone(hotkey.parse(b), repr(b)[:30])

    def test_bindings_are_cleaned(self):
        b = hotkey.clean_bindings({"mute": "ctrl+alt+m", "hide": "ctrl+alt+m", "replay": "F9", "evil": "Ctrl+A", "x": 5})
        self.assertEqual(b, {"mute": "Ctrl+Alt+M", "replay": "F9"})           # 同じキーは、最初の 1 つだけ。知らない操作は、捨てる
        for v in (None, [], "x", 5, {"mute": None}):
            self.assertEqual(hotkey.clean_bindings(v), {})
        self.assertEqual(engine.Settings.from_dict({"hotkeys": {"mute": "Ctrl+Alt+M", "bad": "x"}}).hotkeys, {"mute": "Ctrl+Alt+M"})
        self.assertEqual(engine.Settings.from_dict({"hotkeys": "x"}).hotkeys, {})


class HotkeyServiceTests(unittest.TestCase):
    """実際の RegisterHotKey(めったに使われない組み合わせ Ctrl+Alt+Shift+F20〜F24 だけ)。"""

    def test_register_fire_conflict_and_clear(self):
        fired = []
        svc = hotkey.HotkeyService(fired.append)
        svc2 = hotkey.HotkeyService(lambda n: None)
        try:
            svc.start()
            err = svc.set_bindings({"mute": "Ctrl+Alt+Shift+F24", "hide": "Ctrl+Alt+Shift+F23"})
            self.assertEqual(err, {})
            self.assertEqual(svc.active, {"mute": "Ctrl+Alt+Shift+F24", "hide": "Ctrl+Alt+Shift+F23"})
            ctypes.windll.user32.PostThreadMessageW(svc._tid, 0x0312, 1, 0)            # WM_HOTKEY(1 番目に登録したもの)
            for _ in range(50):
                if fired:
                    break
                time.sleep(0.05)
            self.assertEqual(fired, ["mute"])
            svc2.start()
            err2 = svc2.set_bindings({"replay": "Ctrl+Alt+Shift+F24"})                # すでに使われている
            self.assertIn("replay", err2)
            self.assertEqual(svc2.active, {})
            self.assertEqual(svc.set_bindings({}), {})                                # 空にすると、すべて外れる
            self.assertEqual(svc.active, {})
            self.assertEqual(svc2.set_bindings({"replay": "Ctrl+Alt+Shift+F24"}), {})    # 外れたので、別のところで、取れる
        finally:
            svc.stop()
            svc2.stop()

    def test_invalid_bindings_are_reported_not_registered(self):
        svc = hotkey.HotkeyService(lambda n: None)
        try:
            err = svc.set_bindings({"mute": "M", "evil": "Ctrl+Alt+Shift+F22", "hide": "Ctrl+Alt+Shift+F22"})
            self.assertIn("mute", err)
            self.assertIn("evil", err)
            self.assertEqual(svc.active, {"hide": "Ctrl+Alt+Shift+F22"})
        finally:
            svc.stop()

    def test_stop_is_idempotent_and_callback_errors_do_not_kill_the_thread(self):
        calls = []

        def boom(n):
            calls.append(n)
            raise RuntimeError("x")
        svc = hotkey.HotkeyService(boom)
        try:
            svc.set_bindings({"mute": "Ctrl+Alt+Shift+F21"})
            for _ in range(3):
                ctypes.windll.user32.PostThreadMessageW(svc._tid, 0x0312, 1, 0)
            time.sleep(0.4)
            self.assertEqual(calls, ["mute"] * 3)                                     # 例外が出ても、受け取りは、続く
        finally:
            svc.stop()
            svc.stop()


class ControlTests(unittest.TestCase):
    def live(self):
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings(source="window", audio_device=engine.AUTO_AUDIO)
        return s

    def test_not_live_is_refused(self):
        s = engine.Streamer()
        for a in ("mute", "hide", "replay"):
            ok, msg = s.control(a)
            self.assertFalse(ok)
            self.assertTrue(msg)
        self.assertEqual(s.control("nope"), (False, "不明な操作です"))

    def test_mute_toggles_between_silence_and_the_previous_audio(self):
        s = self.live()
        calls = []
        s.change_audio = lambda dev, **kw: (calls.append(dev), s.__setattr__("settings", engine.replace(s.settings, audio_device=dev)), (True, ""))[2]
        self.assertEqual(s.toggle_mute(), (True, "ミュートしました"))
        self.assertTrue(s.snapshot()["muted"])
        self.assertEqual(calls, [""])
        self.assertEqual(s.toggle_mute(), (True, "ミュートを解除しました"))
        self.assertEqual(calls, ["", engine.AUTO_AUDIO])                              # 元の「自動」に戻る
        self.assertFalse(s.snapshot()["muted"])

    def test_mute_failure_keeps_the_state(self):
        s = self.live()
        s.change_audio = lambda dev, **kw: (False, "だめ")
        self.assertEqual(s.toggle_mute(), (False, "だめ"))
        self.assertFalse(s._muted)

    def test_hide_requires_window_capture_and_toggles(self):
        s = self.live()
        self.assertFalse(s.toggle_hide()[0])

        class WC:
            hwnd = 7
            calls = []

            def show_idle(self):
                self.calls.append("idle")
                self.hwnd = 0

            def retarget(self, h):
                self.calls.append(("retarget", h))
                self.hwnd = h
        wc = WC()
        s._wincap = wc
        self.assertEqual(s.toggle_hide(), (True, "映像を隠しました"))
        self.assertTrue(s.snapshot()["hidden"])
        self.assertEqual(wc.calls, ["idle"])
        self.assertEqual(s.toggle_hide(), (True, "映像を戻しました"))                # 追従なし: 元のウィンドウに戻す
        self.assertEqual(wc.calls, ["idle", ("retarget", 7)])
        self.assertFalse(s._hidden)

    def test_hide_blocks_follow_switching_and_the_stop_on_close(self):
        s = self.live()
        s._hidden = True
        s._follower = mock.Mock()
        s._wincap = mock.Mock()
        s._follow_tick()
        s._follower.update.assert_not_called()
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        self.assertIn('if self._follower is None and wc is not None and not getattr(wc, "phone_main", False) and not self._hidden and self._capture_dead(wc):', src)

    def test_hide_restore_failure_stays_hidden(self):
        s = self.live()
        wc = mock.Mock()
        wc.hwnd = 5
        wc.phone_main = False                                                       # Mock の既定は真になり、スマホ単体配信の扱いになる
        wc.retarget.side_effect = RuntimeError("gone")
        s._wincap = wc
        s.toggle_hide()
        with mock.patch.object(engine, "window_exists", return_value=True):        # ウィンドウは、まだあるのに、取り込めない: 隠したまま
            self.assertEqual(s.toggle_hide()[0], False)
        self.assertTrue(s._hidden)

    def test_replay_refusals(self):
        s = self.live()
        self.assertFalse(s.save_replay()[0])                                           # オフ
        s.settings = engine.Settings(replay_seconds=30)
        s._replay_dir = Path(tempfile.gettempdir())
        s._rec.state = "connecting"
        self.assertIn("準備", s.save_replay()[1])
        s._rec.state = "ok"
        s._replay_busy = True
        self.assertEqual(s.save_replay(), (False, "保存中です"))
        s._replay_busy = False
        with mock.patch.object(recorder, "ring_files", return_value=[]):
            self.assertIn("まだ", s.save_replay()[1])

    def test_replay_worker_success_and_failure(self):
        s = self.live()
        s._ffmpeg_ctx = ("ffmpeg", s.settings, "libx264", None)
        with tempfile.TemporaryDirectory() as d:
            out_dir = Path(d)

            def fake_run(args, **kw):
                Path(args[-1]).write_bytes(b"mp4data")
                return subprocess.CompletedProcess(args, 0, b"", b"")
            with mock.patch.object(recorder, "videos_dir", return_value=out_dir), mock.patch.object(engine.subprocess, "run", fake_run), \
                    mock.patch.object(recorder, "free_bytes", return_value=10 ** 12):
                s._replay_busy = True
                s._save_replay_worker([Path(d) / "a.ts"])
            self.assertEqual(s._replay_saved, 1)
            self.assertTrue(s._replay_last.startswith("replay-"))
            self.assertFalse(s._replay_busy)
            # 失敗(空き不足)
            with mock.patch.object(recorder, "videos_dir", return_value=out_dir), mock.patch.object(recorder, "free_bytes", return_value=0):
                s._replay_busy = True
                s._save_replay_worker([])
            self.assertEqual(s._replay_saved, 1)
            self.assertIn("保存できません", s._replay_error)
            self.assertFalse(s._replay_busy)

    def test_recording_events_and_warnings(self):
        s = self.live()
        s.settings = engine.Settings(record=True)
        s._rec.tick = lambda live: "down"
        s._rec_tick()
        self.assertEqual(s._rec_parts, 1)
        self.assertIn("新しいファイル", s.warnings["rec"])
        s._rec.tick = lambda live: "failed"
        s._rec_tick()
        self.assertIn("続けられません", s.warnings["rec"])
        s._rec.tick = lambda live: "ok"
        s._rec_tick()
        self.assertNotIn("rec", s.warnings)

    def test_start_recording_refuses_when_disk_is_full(self):
        s = self.live()
        with mock.patch.object(recorder, "free_bytes", return_value=1000), mock.patch.object(recorder, "videos_dir", return_value=Path(tempfile.gettempdir())):
            s._start_recording(engine.Settings(record=True))
        self.assertIn("空き", s.warnings["rec"])
        self.assertEqual(s._rec.state, "off")

    def test_stats_snapshot(self):
        s = engine.Streamer()
        s.stats = {"fps": "29.97", "speed": "1.01x", "drop_frames": "3", "dup_frames": "N/A"}
        self.assertEqual(s.snapshot()["video"], {"fps": "29.97", "speed": "1.01x", "drop": 3, "dup": 0, "speed_now": None})


class ServerControlTests(ServerTestBase):
    def test_control_validation_and_auth(self):
        self.assertEqual(self.req("POST", "/api/control", {"action": "nope"})[0], 400)
        self.assertEqual(self.req("POST", "/api/control", {})[0], 400)
        self.assertEqual(self.req("POST", "/api/control", {"action": ["mute"]})[0], 400)
        self.assertEqual(self.req("POST", "/api/control", {"action": "mute"}, token=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/control", {"action": "mute"}, headers={"Origin": "https://evil.example"})[0], 403)

    def test_control_goes_to_the_streamer_and_is_reported(self):
        self.streamer.control = lambda a: (a == "mute", "メッセージ")
        st, d, _, _ = self.req("POST", "/api/control", {"action": "mute"})
        self.assertEqual((st, d["ok"]), (200, True))
        st, d, _, _ = self.req("POST", "/api/control", {"action": "hide"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"], "メッセージ")
        lc = self.req("GET", "/api/state")[1]["last_control"]
        self.assertEqual((lc["action"], lc["ok"]), ("hide", False))
        self.assertGreaterEqual(lc["seq"], 2)

    def test_open_videos_opens_only_the_fixed_folder(self):
        opened = []
        with mock.patch.object(server.os, "startfile", lambda p: opened.append(p), create=True), \
                mock.patch.object(recorder, "videos_dir", return_value=Path(tempfile.gettempdir()) / "vrc-test-videos"):
            st, d, _, _ = self.req("POST", "/api/open-videos", {"path": "C:/Windows"})        # 本文の値は、使わない
            self.assertEqual(st, 200)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].endswith("vrc-test-videos"))

    def test_hotkeys_register_only_while_live(self):
        calls = []
        self.app.hk.set_bindings = lambda b, timeout=3.0: (calls.append(dict(b)), {})[1]
        self.app.settings = engine.replace(self.app.settings, hotkeys={"mute": "Ctrl+Alt+M"})
        self.req("GET", "/api/state")
        self.assertEqual(calls, [])                                                 # 待機中は、登録しない
        self.streamer.phase = "live"
        self.req("GET", "/api/state")
        self.assertEqual(calls, [{"mute": "Ctrl+Alt+M"}])
        self.req("GET", "/api/state")
        self.assertEqual(len(calls), 1)                                             # 変わらなければ、登録し直さない
        self.streamer.phase = "idle"
        self.req("GET", "/api/state")
        self.assertEqual(calls[-1], {})                                             # 配信が終わったら、外す

    def test_hotkey_press_calls_the_streamer(self):
        got = []
        self.streamer.control = lambda a: (got.append(a), (True, "ok"))[1]
        self.app._hotkey_fired("replay")
        self.assertEqual(got, ["replay"])
        self.assertEqual(self.app.last_control["action"], "replay")

    def test_autostart_applies_a_set_and_starts(self):
        self.app.profiles.save("ゲーム", {"preset": "quality", "record": True})
        self.app.autostart("ゲーム", True)
        self.assertEqual(self.app.settings.preset, "quality")
        self.assertTrue(self.app.settings.record)
        for _ in range(50):
            if self.streamer.started_with is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(self.streamer.started_with)
        self.assertEqual(self.streamer.started_with.preset, "quality")

    def test_autostart_unknown_set_or_errors_do_not_raise(self):
        self.app.autostart("ない名前", False)
        self.app.autostart("", False)
        self.streamer.phase = "live"
        self.app.autostart("", True)                                                # すでに配信中でも、落ちない

    def test_main_accepts_the_launch_options(self):
        import main
        import argparse
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('"--start"', src)
        self.assertIn('"--set"', src)


if __name__ == "__main__":
    unittest.main()
