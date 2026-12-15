"""ゲームを優先する(低い優先度)・配信が使う CPU の表示(engine.set_process_priority / Streamer.set_low_priority / _perf_view / POST /api/low-priority)の、単体テスト + 実プロセスでの確認。"""
import ctypes
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402


def priority_of(pid: int) -> int:
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x1000, False, pid)
    try:
        return k32.GetPriorityClass(h)
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


class RealProcessTests(unittest.TestCase):
    def setUp(self):
        self.p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=engine.CREATE_NO_WINDOW)
        self.addCleanup(self.p.kill)
        self.addCleanup(setattr, engine, "_LOW_PRIORITY", False)

    def test_priority_can_be_lowered_and_restored(self):
        self.assertEqual(priority_of(self.p.pid), engine.NORMAL_PRIORITY_CLASS)
        self.assertTrue(engine.set_process_priority(self.p, True))
        self.assertEqual(priority_of(self.p.pid), engine.BELOW_NORMAL_PRIORITY_CLASS)
        self.assertTrue(engine.set_process_priority(self.p, False))
        self.assertEqual(priority_of(self.p.pid), engine.NORMAL_PRIORITY_CLASS)

    def test_spawn_flags_start_a_process_with_the_low_class(self):
        engine._LOW_PRIORITY = True
        self.assertTrue(engine.spawn_flags() & engine.BELOW_NORMAL_PRIORITY_CLASS)
        q = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=engine.spawn_flags())
        self.addCleanup(q.kill)
        self.assertEqual(priority_of(q.pid), engine.BELOW_NORMAL_PRIORITY_CLASS)
        engine._LOW_PRIORITY = False
        self.assertFalse(engine.spawn_flags() & engine.BELOW_NORMAL_PRIORITY_CLASS)
        self.assertTrue(engine.spawn_flags() & engine.CREATE_NO_WINDOW)

    def test_gone_or_bogus_pids_fail_quietly(self):
        self.assertFalse(engine.set_process_priority(None, True))              # 自分自身の優先度は、変えない
        self.assertFalse(engine.set_process_priority(object(), True))          # ハンドルのないもの
        self.assertFalse(engine.set_process_priority(mock.Mock(_handle=0), True))
        self.assertIsNone(engine.process_cpu_seconds(object()))
        self.assertIsNone(engine.process_cpu_seconds(mock.Mock(_handle=0)))

    def test_cpu_seconds_grows_for_a_busy_process(self):
        busy = subprocess.Popen([sys.executable, "-c", "import time\nt=time.time()\nwhile time.time()-t<3: pass"], creationflags=engine.CREATE_NO_WINDOW)
        self.addCleanup(busy.kill)
        import time
        time.sleep(0.5)
        a = engine.process_cpu_seconds(busy)
        time.sleep(1.0)
        b = engine.process_cpu_seconds(busy)
        self.assertGreater(b - a, 0.5)
        self.assertGreater(engine.process_cpu_seconds(None), 0)                  # None は、このアプリ自身


class StreamerTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, engine, "_LOW_PRIORITY", False)
        self.s = engine.Streamer()
        self.s.phase = "live"
        self.s.settings = engine.Settings()

    def fake_proc(self, pid):
        p = mock.Mock()
        p.pid = pid
        p.poll.return_value = None
        return p

    def test_toggle_applies_to_running_processes_and_future_ones(self):
        self.s._procs = {"ffmpeg": self.fake_proc(111), "mediamtx": self.fake_proc(222)}
        self.s._wincap = mock.Mock(proc=self.fake_proc(333))
        done = mock.Mock(pid=444)
        done.poll.return_value = 0
        self.s._procs["cloudflared"] = done                                   # 終わったものには、触らない
        with mock.patch.object(engine, "set_process_priority", return_value=True) as sp:
            ok, _m = self.s.set_low_priority(True)
        self.assertTrue(ok)
        self.assertEqual(sorted(c.args[0].pid for c in sp.call_args_list), [111, 222, 333])
        self.assertTrue(all(c.args[1] is True for c in sp.call_args_list))
        self.assertTrue(engine._LOW_PRIORITY)
        self.assertTrue(self.s.settings.low_priority)
        with mock.patch.object(engine, "set_process_priority", return_value=True) as sp:
            self.s.set_low_priority(False)
        self.assertTrue(all(c.args[1] is False for c in sp.call_args_list))
        self.assertFalse(engine._LOW_PRIORITY)
        self.assertFalse(self.s.settings.low_priority)

    def test_never_touches_its_own_priority(self):
        self.s._procs = {"ffmpeg": self.fake_proc(111)}
        with mock.patch.object(engine, "set_process_priority", return_value=True) as sp:
            self.s.set_low_priority(True)
        self.assertNotIn(None, [c.args[0] for c in sp.call_args_list])
        self.assertEqual(engine.set_process_priority(None, True), False)

    def test_not_live_only_sets_the_flag(self):
        self.s.phase = "idle"
        self.s._procs = {"ffmpeg": self.fake_proc(111)}
        with mock.patch.object(engine, "set_process_priority", return_value=True) as sp:
            self.assertTrue(self.s.set_low_priority(True)[0])
        sp.assert_not_called()
        self.assertTrue(engine._LOW_PRIORITY)

    def test_cpu_percent_from_two_samples(self):
        self.s._procs = {"ffmpeg": self.fake_proc(111)}
        self.s._wincap = None
        clock = {"t": 100.0}
        cpu = {os.getpid(): 10.0, 111: 20.0}
        n = max(1, os.cpu_count() or 1)
        with mock.patch.object(engine.time, "monotonic", lambda: clock["t"]), \
                mock.patch.object(engine, "process_cpu_seconds", side_effect=lambda proc: cpu.get(os.getpid() if proc is None else proc.pid)):
            self.assertIsNone(self.s._perf_view()["cpu_pct"])                  # 1 回目は、基準を取るだけ
            clock["t"] += 4.0
            cpu[os.getpid()] += 1.0
            cpu[111] += 3.0                                                    # 4 秒で、合計 4 秒分の CPU
            v = self.s._perf_view()
            self.assertAlmostEqual(v["cpu_pct"], round(min(100.0, 4.0 / 4.0 / n * 100), 1), places=1)
            clock["t"] += 0.5                                                  # 2 秒たっていない: 測り直さない
            cpu[111] += 100
            self.assertEqual(self.s._perf_view()["cpu_pct"], v["cpu_pct"])

    def test_new_processes_do_not_count_as_a_jump(self):
        self.s._procs = {"ffmpeg": self.fake_proc(111)}
        self.s._wincap = None
        clock = {"t": 100.0}
        cpu = {os.getpid(): 1.0, 111: 5.0}
        with mock.patch.object(engine.time, "monotonic", lambda: clock["t"]), \
                mock.patch.object(engine, "process_cpu_seconds", side_effect=lambda proc: cpu.get(os.getpid() if proc is None else proc.pid)):
            self.s._perf_view()
            clock["t"] += 3.0
            self.s._procs["mediamtx"] = self.fake_proc(222)
            cpu[222] = 9999.0                                                  # 途中から現れたプロセスの、それまでの CPU は、数えない
            cpu[os.getpid()] += 0.3
            v = self.s._perf_view()
        self.assertLess(v["cpu_pct"], 100.0)
        self.assertLess(v["cpu_pct"], 10.0)

    def test_view_resets_when_not_live(self):
        self.s._cpu_pct, self.s._cpu_at = 12.0, 5.0
        self.s.phase = "idle"
        v = self.s._perf_view()
        self.assertIsNone(v["cpu_pct"])
        self.assertEqual(self.s._cpu_at, 0.0)

    def test_snapshot_includes_perf(self):
        self.s.phase = "idle"
        self.assertEqual(self.s.snapshot()["perf"], {"cpu_pct": None, "low_priority": False})


class StartOrderTests(unittest.TestCase):
    def test_the_flag_is_decided_before_the_first_process_starts(self):
        src = (Path(engine.__file__)).read_text(encoding="utf-8")
        start = src.index("    def _start(self, req: Settings) -> None:")
        body = src[start:src.index("\n    def ", start + 10)]
        flag = body.index("_LOW_PRIORITY = bool(s.low_priority)")
        self.assertLess(flag, body.index("_start_mediamtx("))
        self.assertEqual(body.count("_LOW_PRIORITY = "), 1)              # あとから、上書きしない

    def test_proccap_for_the_mixer_uses_the_flag_too(self):
        src = (Path(engine.__file__)).read_text(encoding="utf-8")
        i = src.index('[str(proccap_path()), "--exe", exe]')
        self.assertIn("spawn_flags()", src[i:i + 300])


class RouteTests(ServerTestBase):
    def test_validates_and_forwards(self):
        calls = []
        self.streamer.set_low_priority = lambda v: (calls.append(v), (True, "しました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/low-priority", {"enabled": True})
        self.assertEqual((st, obj["ok"]), (200, True))
        self.assertTrue(self.app.settings.low_priority)
        st, obj, _r, _h = self.req("POST", "/api/low-priority", {"enabled": False})
        self.assertEqual(st, 200)
        self.assertFalse(self.app.settings.low_priority)
        for bad in ({}, {"enabled": "true"}, {"enabled": 1}, {"enabled": None}, {"enabled": [True]}):
            st, obj, _r, _h = self.req("POST", "/api/low-priority", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(calls, [True, False])

    def test_requires_the_token(self):
        st, _o, _r, _h = self.req("POST", "/api/low-priority", {"enabled": True}, token=False)
        self.assertIn(st, (401, 403))


if __name__ == "__main__":
    unittest.main()
