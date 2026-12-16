"""安定性と軽さの点検(v1.8.0 のあと)で直したことを確かめる。"""
import contextlib
import ctypes
import io
import socket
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

import browserpolicy  # noqa: E402
import engine  # noqa: E402
import music_overlay  # noqa: E402
import youtube  # noqa: E402

sys.path.insert(0, str(ROOT / "tools"))
import release_checks  # noqa: E402


def _streamer() -> engine.Streamer:
    s = engine.Streamer.__new__(engine.Streamer)
    s.warnings = {}
    s._gen, s.phase = 1, "live"
    s._resync_busy = False
    s._exc_log_at = {}
    s._log = lambda m: None
    return s


class RestartTests(unittest.TestCase):
    def test_a_slow_restart_does_not_switch_the_stall_watch_off(self):
        """自動の再開で、配信サーバーへの到達の確認が時間切れになっても、「再開しています」を残さない(残ると、止まりの見張りが休んだまま)。"""
        s = _streamer()
        s._ffmpeg_ctx = ("ffmpeg", engine.Settings(), "libx264", None)
        s._ff_restart_times = []
        alive = mock.Mock()
        alive.poll.return_value = None
        s._kill_ffmpeg = lambda: None
        s._spawn_ffmpeg = lambda *a: (setattr(s, "_out_advanced_at", time.time() + engine.FFMPEG_STARTUP_GRACE_SEC), alive)[1]
        s._wait_hls_ready = lambda f: False
        with mock.patch.object(engine.time, "sleep", lambda x: None):
            self.assertTrue(s._try_restart_ffmpeg(1, "映像の出力が止まっていました"))
        self.assertNotIn("restart", s.warnings)
        self.assertTrue(s._output_stalled(now=time.time() + 3600), "出力が進まないままなら、見張りが気づく")
        self.assertFalse(s._output_stalled(now=time.time()), "起動直後の猶予の間は、まだ見ない")


class MusicTests(unittest.TestCase):
    def test_the_music_loop_keeps_going_after_an_unexpected_error(self):
        s = _streamer()
        calls = []

        def loop(gen):
            calls.append(gen)
            if len(calls) == 1:
                raise ValueError("おかしな曲の情報")
            s.phase = "idle"                              # 2 回目: 配信が終わった

        s._music_loop = loop
        with mock.patch.object(engine.time, "sleep", lambda x: None), mock.patch.object(engine.log, "exception"):
            s._music_guard(1)
        self.assertEqual(calls, [1, 1], "例外のあと、もう一度動かす")
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        self.assertIn("target=self._music_guard", src)
        self.assertNotIn("target=self._music_loop", src)

    def test_the_music_picture_keeps_flowing_when_drawing_fails(self):
        mc = music_overlay.MusicCanvas(str(ROOT / "bin" / "ffmpeg.exe"))
        good = bytes([7]) * (music_overlay.W * music_overlay.H * 4)
        n = {"i": 0}

        def render(now=None):
            n["i"] += 1
            if n["i"] == 1:
                return good
            raise ValueError("描けない")

        mc.render_frame_bgra = render
        quiet = mock.patch.object(music_overlay.log, "exception")
        quiet.start()
        self.addCleanup(quiet.stop)
        port = mc.start()
        try:
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            want, got = len(good) * 3, 0
            c.settimeout(5)
            buf = bytearray()
            while got < want:
                b = c.recv(1 << 20)
                if not b:
                    break
                got += len(b)
                buf += b[: max(0, 4096 - len(buf))]
            c.close()
            self.assertGreaterEqual(got, want, "描けなくても、直前の絵を送り続ける")
            self.assertEqual(bytes(buf[:16]), good[:16])
            self.assertTrue(mc._render_failed)
        finally:
            mc.stop()


class SmallTests(unittest.TestCase):
    def test_exception_log_keys_do_not_collide(self):
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        self.assertEqual(src.count('_throttled_exception("watch4",'), 1, "外部公開の確認だけが使う")
        self.assertEqual(src.count('_throttled_exception("watch4b",'), 1)

    def test_the_youtube_worker_ends_with_the_app(self):
        proc = object()
        with mock.patch.object(engine._JOB, "add") as add:
            youtube._join_app_job(proc)
        add.assert_called_once_with(proc)
        with mock.patch.object(engine._JOB, "add", side_effect=OSError("x")):
            youtube._join_app_job(proc)                 # 入れられなくても、例外にしない
        src = (ROOT / "youtube.py").read_text(encoding="utf-8")
        i = src.index("creationflags=NO_WINDOW,\n            )\n            _join_app_job(proc)")
        self.assertGreater(i, 0)


# 起動したままの proccap の代わり(--watch の約束どおりに、一覧と "." を出し、標準入力が閉じたら終わる)
FAKE_WATCH = r'''
import sys, threading
what, ms = sys.argv[2], int(sys.argv[3])
closed = threading.Event()
threading.Thread(target=lambda: (sys.stdin.read(), closed.set()), daemon=True).start()
n = 0
while not closed.is_set():
    n += 1
    print(f"{n}\t{what}.exe\t1\t0.500")
    print(".", flush=True)
    closed.wait(ms / 1000)
'''
OLD_TOOL = "import sys; print('usage', file=sys.stderr); sys.exit(2)"    # --watch を知らない、古い proccap


class WatchTests(unittest.TestCase):
    def watch(self, script=FAKE_WATCH, ms=100):
        real_popen = subprocess.Popen
        spawned = []

        def popen(cmd, **kw):
            spawned.append(cmd)
            return real_popen([sys.executable, "-c", script, *cmd[1:]], **kw)
        for p in (mock.patch.object(engine, "proccap_path", return_value=Path("proccap.exe")),
                  mock.patch.object(engine.subprocess, "Popen", popen)):
            p.start()
            self.addCleanup(p.stop)
        w = engine._ProccapWatch("sessions", ms)
        self.addCleanup(self.stop, w)
        return w, spawned

    @staticmethod
    def stop(w):
        p = w._proc
        if p is not None:
            p.kill()
            p.wait(5)

    def test_it_starts_on_repeated_use_and_keeps_one_process(self):
        w, spawned = self.watch()
        self.assertIsNone(w.latest(1.0), "1 回だけの呼び出しでは、起動しない(呼んだ側が 1 回ずつ起動する)")
        self.assertEqual(spawned, [])
        first = w.latest(1.0)
        self.assertIsNotNone(first)
        self.assertEqual(spawned, [["proccap.exe", "--watch", "sessions", "100"]])
        time.sleep(0.5)
        later = w.latest(1.0)
        self.assertNotEqual(first, later, "新しい一覧が届いている")
        self.assertEqual(len(spawned), 1, "起動し直さない")
        self.assertIn("sessions.exe", later)

    def test_a_change_is_never_answered_with_an_older_list(self):
        w, _ = self.watch()
        w.latest(1.0)
        self.assertIsNotNone(w.latest(1.0))
        w.changed()
        self.assertIsNone(w.latest(1.0), "変えた直後は、1 回ずつの起動で、確実に新しい状態を読む")

    def test_it_stops_when_nobody_uses_it(self):
        w, _ = self.watch()
        with mock.patch.object(engine._ProccapWatch, "IDLE_SEC", 0.3):
            w.latest(1.0)
            self.assertIsNotNone(w.latest(1.0))
            p = w._proc
            p.wait(5)                                       # 使われないので、止まる
            for _ in range(50):
                if w._proc is None:
                    break
                time.sleep(0.05)
            self.assertIsNone(w._proc)

    def test_an_old_tool_falls_back_without_restarting_again_and_again(self):
        w, spawned = self.watch(script=OLD_TOOL)
        w.latest(1.0)
        self.assertIsNone(w.latest(1.0))
        self.assertIsNone(w.latest(1.0))
        self.assertEqual(len(spawned), 1, "すぐには起動し直さない")
        self.assertGreater(w._retry_at - time.monotonic(), 10)

    def test_callers_use_the_watch(self):
        with mock.patch.object(engine._SESSIONS_WATCH, "latest", return_value="12\tSpotify.exe\t1\t0.250"), \
                mock.patch.object(engine.subprocess, "run") as run:
            self.assertEqual(engine.list_audio_sessions(), [{"pid": 12, "exe": "Spotify.exe", "state": 1, "peak": 0.25}])
        run.assert_not_called()
        done = mock.Mock(returncode=0, stdout=b"")
        with mock.patch.object(engine._ROUTE_WATCH, "latest", return_value="D\tid\tname\t1\t0"), \
                mock.patch.object(engine, "proccap_path", return_value=Path("proccap.exe")), \
                mock.patch.object(engine.subprocess, "run", return_value=done) as run, \
                mock.patch.object(engine._ROUTE_WATCH, "changed") as changed:
            self.assertEqual(engine.run_proccap(["--route-state"]), (0, "D\tid\tname\t1\t0"))
            run.assert_not_called()
            engine.run_proccap(["--mute", "id", "1"])
            changed.assert_called_once()

    def test_the_real_tool_in_watch_mode(self):
        exe = ROOT / "bin" / "proccap.exe"
        src = ROOT / "tools" / "proccap.cs"
        if not exe.is_file() or exe.stat().st_mtime < src.stat().st_mtime:
            self.skipTest("bin\\proccap.exe is missing or older than tools\\proccap.cs")
        p = subprocess.Popen([str(exe), "--watch", "sessions", "200"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, creationflags=engine.CREATE_NO_WINDOW)
        try:
            ends = 0
            t0 = time.monotonic()
            while ends < 3 and time.monotonic() - t0 < 10:
                line = p.stdout.readline().decode("utf-8", "replace").strip()
                ends += line == "."
            self.assertEqual(ends, 3, "一覧が、くり返し届く")
            p.stdin.close()
            self.assertEqual(p.wait(5), 0, "標準入力が閉じたら、終わる")
        finally:
            if p.poll() is None:
                p.kill()
            engine._close_pipes(p)


class GpuScaleTests(unittest.TestCase):
    @staticmethod
    def capture(in_w, in_h, w, h):
        wc = engine.WindowCapture.__new__(engine.WindowCapture)
        wc.ffmpeg, wc.hwnd, wc.fps, wc.in_w, wc.in_h, wc.w, wc.h, wc.monitor = "ffmpeg", 77, 60, in_w, in_h, w, h, -1
        wc.pip_hwnd, wc.pip_dim, wc.pip_corner, wc.pip_scale, wc.pip_protected, wc.pip_camera = 0, (0, 0), "br", 0.25, False, ""
        return wc

    @staticmethod
    def graph(wc):
        a = wc._primary_capture_args()
        return a[a.index("-i") + 1]

    def test_the_window_is_shrunk_on_the_gpu_up_to_half(self):
        self.assertEqual(engine.gpu_fit_size(2560, 1440, 1920, 1080), (1920, 1080))
        self.assertEqual(engine.gpu_fit_size(3840, 2160, 1920, 1080), (1920, 1080))     # ちょうど半分までは、GPU だけ
        self.assertEqual(engine.gpu_fit_size(3840, 2160, 1280, 720), (2560, 1440))     # それより小さくは、CPU で仕上げる
        g = self.graph(self.capture(2560, 1440, 1920, 1080))
        self.assertIn("width=1920:height=1080:resize_mode=scale_aspect:scale_mode=bicubic,hwdownload,format=bgra", g)
        self.assertNotIn("flags=bicubic", g, "CPU では縮めない")
        g = self.graph(self.capture(3840, 2160, 1280, 720))
        self.assertIn("width=2560:height=1440", g)
        self.assertIn("scale=1280:720:flags=bicubic", g)

    def screen(self, lookup=(123, 2560, 1440), in_dim=(2560, 1440), out=(1920, 1080)):
        wc = self.capture(*in_dim, *out)
        wc.hwnd, wc.monitor, wc.protected = 0, 0, True
        if lookup is not None:
            wc.screen_lookup = lambda idx: lookup                # 本物の配信では monitor_handle(DXGI)
        return wc

    def test_the_screen_is_shrunk_on_the_gpu_only_when_it_is_surely_the_same_screen(self):
        with mock.patch("sys.getwindowsversion", return_value=mock.Mock(build=22631)):
            g = self.graph(self.screen())
            self.assertIn("gfxcapture=hmonitor=123:max_framerate=60:capture_cursor=1:width=1920:height=1080:"
                          "resize_mode=scale_aspect:scale_mode=bicubic,hwdownload,format=bgra", g)
            self.assertNotIn("ddagrab", g)
            self.assertNotIn("flags=bicubic", g, "CPU では縮めない")
            self.assertIn("pad=1920:1080", self.graph(self.screen(lookup=(123, 1920, 1200), in_dim=(1920, 1200))), "縦横比が違えば、黒い帯")
            for wc, why in ((self.screen(lookup=None), "本物の配信ではない(テストなど)"),
                            (self.screen(lookup=(123, 1920, 1080)), "ddagrab と同じ画面だと確かめられない(大きさが違う)"),
                            (self.screen(lookup=(0, 0, 0)), "画面がわからない(2 つ目の GPU にも画面がある等)"),
                            (self.screen(lookup=(123, 1920, 1080), in_dim=(1920, 1080)), "縮めない")):
                g = self.graph(wc)
                self.assertIn("ddagrab=output_idx=0", g, why)
                self.assertNotIn("gfxcapture", g, why)
            wc = self.screen()
            wc.screen_lookup = mock.Mock(side_effect=OSError("dxgi"))
            with mock.patch.object(engine.log, "exception"):
                self.assertIn("ddagrab=output_idx=0", self.graph(wc), "調べられない: 取り込みは止めず、元の方式")
            wc = self.screen()
            wc.gpu_scale = False
            self.assertIn("ddagrab=output_idx=0:framerate=60:draw_mouse=1,hwdownload,format=bgra,scale=1920:1080:flags=bicubic",
                          self.graph(wc), "GPU で始まらなかった: 元の方式")
        with mock.patch("sys.getwindowsversion", return_value=mock.Mock(build=19045)):
            self.assertIn("ddagrab=output_idx=0", self.graph(self.screen()), "Windows 10 は、画面全体に黄色い枠が出て、消せない")

    def test_the_launch_remembers_which_way_it_started(self):
        with mock.patch("sys.getwindowsversion", return_value=mock.Mock(build=22631)), \
                mock.patch.object(engine.subprocess, "Popen") as popen, mock.patch.object(engine, "_JOB"), \
                mock.patch.object(engine.threading, "Thread"):
            wc = self.screen()
            wc._ctl, wc._stop, wc._gen, wc._threads = threading.RLock(), threading.Event(), 0, []
            wc._launch()
            self.assertTrue(wc._launched_gpu)
            self.assertIn("gfxcapture=hmonitor=123", " ".join(popen.call_args[0][0]))
            wc.gpu_scale = False
            wc._launch()
            self.assertFalse(wc._launched_gpu)
            self.assertIn("ddagrab=output_idx=0", " ".join(popen.call_args[0][0]))

    def test_a_gpu_screen_capture_without_a_first_frame_is_stopped(self):
        """止まらずに映像も来ない: 止める(読み取りの終わりで、元の方式に戻る)。映っている・取り替えたあとは、止めない。"""
        wc = self.screen()
        wc._stop, wc._gen, wc._launched_gpu = threading.Event(), 3, True
        for frames, gen, kills in ((0, 3, 1), (1, 3, 0), (0, 4, 0)):
            wc.target_frames = frames
            proc = mock.Mock()
            proc.poll.return_value = None
            with mock.patch.object(engine, "SCREEN_FIRST_FRAME_SEC", 0.01), mock.patch.object(engine.log, "warning"):
                wc._poke(proc, gen, 0, 2560, 1440, True)
            self.assertEqual(proc.kill.call_count, kills, (frames, gen))

    def test_the_screen_handle_is_a_real_monitor(self):
        self.assertEqual(engine.monitor_handle(99), (0, 0, 0))
        h, w, hh = engine.monitor_handle(0)
        if not h:
            self.skipTest("この PC では、画面を確かめられない(2 つ目の GPU にも画面がある等)")
        self.assertGreater(w, 0)
        self.assertGreater(hh, 0)

        class MonitorInfo(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", ctypes.c_long * 4), ("rcWork", ctypes.c_long * 4),
                        ("dwFlags", ctypes.c_ulong)]
        mi = MonitorInfo()
        mi.cbSize = ctypes.sizeof(mi)
        self.assertTrue(ctypes.windll.user32.GetMonitorInfoW(ctypes.c_void_p(h), ctypes.byref(mi)), "Windows が知っている画面")

    def failing(self, frames=0, same_gen=True, pip=False):
        wc = self.capture(2560, 1440, 1920, 1080)
        wc._ctl, wc._stop, wc.stderr_tail = threading.RLock(), threading.Event(), ["error"]
        wc._gen = wc._pip_gen = 5
        wc._launched_gpu = wc._pip_launched_gpu = True
        wc.target_frames = wc._pip_frames = frames
        wc._kill_proc, wc._launch, wc._kill_pip_proc, wc._launch_pip = (mock.Mock() for _ in range(4))
        proc = mock.Mock()
        proc.wait.return_value = 1
        with mock.patch.object(engine.log, "warning"):
            wc._gpu_scale_failed(proc, 5 if same_gen else 4, pip=pip)
        return wc

    def test_a_gpu_capture_that_never_starts_is_retried_the_old_way(self):
        wc = self.failing()
        self.assertFalse(wc.gpu_scale)
        wc._kill_proc.assert_called_once()
        wc._launch.assert_called_once()
        self.assertIn("width=2560:height=1440", self.graph(wc), "次からは、元の方式")
        wc = self.failing(pip=True)
        self.assertFalse(wc.gpu_scale)
        wc._launch_pip.assert_called_once()
        wc._launch.assert_not_called()

    def test_a_capture_that_ran_or_was_replaced_is_left_alone(self):
        wc = self.failing(frames=10)                       # 映っていた(ウィンドウが閉じたなど): GPU のせいではない
        self.assertTrue(wc.gpu_scale)
        wc._launch.assert_not_called()
        wc = self.failing(same_gen=False)                  # 見張りが、もう起動し直した: 重ねて起動しない(次からは元の方式)
        self.assertFalse(wc.gpu_scale)
        wc._launch.assert_not_called()


class BrowserPolicyRaceTests(unittest.TestCase):
    """安定性の 6: 閉じた直後に起動し直すと、古い方の「元に戻す」確認が、あとから通ることがある。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "browser_policy.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_late_restore_keeps_the_record_of_the_new_app(self):
        from tests import test_browserpolicy as tbp
        reg = tbp.clean_machine()
        before = reg.snapshot()

        def make(elevate=None):
            return browserpolicy.BrowserPolicy(self.file, elevate or reg.elevate, reg.read, lambda: tbp.SID)

        self.assertEqual(make().ensure("chrome.exe"), "applied")           # 古い方: 配信で入れた
        gate, done = threading.Event(), []
        old = make(lambda cmds: (gate.wait(5), reg.elevate(cmds))[1])
        t = threading.Thread(target=lambda: done.append(old.restore()))
        t.start()                                                          # 古い方: 閉じて、確認の答えを待つ
        for _ in range(200):
            if old._busy:
                break
            time.sleep(0.01)
        new = make()
        self.assertEqual(new.ensure("msedge.exe"), "applied")              # 新しい方: 起動して、Edge を映した
        gate.set()                                                         # 古い方の確認に、あとから「はい」
        t.join(5)
        self.assertEqual(done, [True])
        self.assertTrue(self.file.exists(), "新しい方が入れた Edge の控えは、消さない")
        self.assertTrue(new.restore())
        self.assertEqual(reg.snapshot(), before, "Edge も、元のとおりに戻せる")

    def test_a_setting_reverted_during_the_stream_is_put_back_once(self):
        s = engine.Streamer.__new__(engine.Streamer)
        s.settings = engine.Settings(browser_keep_drawing=True)
        s._browser_policy = pol = mock.Mock(declined=False)
        pol.ensure.return_value = "applied"
        s._policy_seen, s._policy_ok, s.warnings = set(), {}, {}
        s._log = lambda m: None
        s._apply_browser_policy("chrome.exe")
        self.assertEqual(s._policy_ok, {"chrome.exe": False})
        started = []
        wc = mock.Mock(hwnd=0, monitor=0, pip_hwnd=0)
        with mock.patch.object(engine.threading, "Thread",
                               lambda target, args, daemon: mock.Mock(start=lambda: started.append(args))):
            pol.applied.return_value = True
            s._browser_policy_tick(wc)
            self.assertEqual(started, [], "入ったままなら、何もしない")
            pol.applied.return_value = False
            s._browser_policy_tick(wc)
            self.assertEqual(started, [], "見回りは、間を空けて")
            s._policy_check_at = 0.0
            s._browser_policy_tick(wc)
            self.assertEqual(started, [("chrome.exe",)], "戻されていたら、入れ直す")
            s._policy_check_at = 0.0
            s._browser_policy_tick(wc)
            self.assertEqual(started, [("chrome.exe",)], "入れ直すのは、1 度だけ(確認を出し続けない)")
        src = (ROOT / "engine.py").read_text(encoding="utf-8")
        start = src[src.index("    def start(self, settings: Settings) -> None:"):]
        self.assertIn("self._policy_ok = {}", start[:3000], "次の配信では、また確かめる")


class PackageTests(unittest.TestCase):
    def test_duplicated_ffmpeg_dlls_are_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "VRChatScreenShare"
            internal, binp = app / "_internal", app / "_internal" / "bin"
            binp.mkdir(parents=True)
            (binp / "ffmpeg.exe").write_bytes(b"exe")
            for name, data in (("avcodec-62.dll", b"codec"), ("swscale-9.dll", b"scale"), ("libfoo-1.dll", b"foo")):
                (binp / name).write_bytes(data)
                (internal / name).write_bytes(data)
            (internal / "python312.dll").write_bytes(b"py")
            quiet = contextlib.redirect_stdout(io.StringIO())       # 台本向けの表示は、試験の記録に出さない
            quiet.__enter__()
            self.addCleanup(quiet.__exit__, None, None, None)
            self.assertEqual(release_checks.dedupe(app), 0)
            self.assertFalse((internal / "avcodec-62.dll").exists())
            self.assertFalse((internal / "swscale-9.dll").exists())
            self.assertTrue((binp / "avcodec-62.dll").exists(), "ffmpeg.exe のそばの本物は、残す")
            self.assertTrue((internal / "libfoo-1.dll").exists(), "FFmpeg の部品でないものは、触らない")
            self.assertTrue((internal / "python312.dll").exists())
            (internal / "avutil-60.dll").write_bytes(b"old")
            (binp / "avutil-60.dll").write_bytes(b"new")
            self.assertEqual(release_checks.dedupe(app), 1, "中身が違えば、消さずに止める")
            self.assertTrue((internal / "avutil-60.dll").exists())
            (binp / "ffmpeg.exe").unlink()
            self.assertEqual(release_checks.dedupe(app), 1)

    def test_build_scripts_drop_them_before_signing(self):
        for script, before in (("release.ps1", "== sign"), ("build.ps1", "== sign")):
            src = (ROOT / script).read_text(encoding="ascii")
            i = src.index("release_checks.py dedupe")
            self.assertLess(src.index("python -m PyInstaller"), i, script)
            self.assertLess(i, src.index(before), script)


if __name__ == "__main__":
    unittest.main()
