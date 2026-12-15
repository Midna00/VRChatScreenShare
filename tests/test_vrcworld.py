"""VRChat のワールド移動の検知(vrcworld.WorldWatcher / Streamer の見張り / POST /api/world)の、単体テスト + 敵対的テスト。
実際の VRChat は使わない。ログは、この PC の実ログの形(2026-11 に確認)を、まねて作る。"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import vrcworld  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

ENTER = "2026.11.28 21:15:03 Debug      -  [Behaviour] Entering Room: 秘密のワールド名\n"
JOIN = "2026.11.28 21:15:02 Debug      -  [Behaviour] Joining wrld_00000000-0000-0000-0000-000000000000:12345~private(usr_x)\n"
NOISE = "2026.11.28 21:15:04 Debug      -  [Network Processing] RPC invoked\n"


class Folder:
    def __init__(self, test):
        self.dir = Path(tempfile.mkdtemp(prefix="vrcworld-"))
        test.addCleanup(self._rm)

    def _rm(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def log(self, name="output_log_2026-11-28_21-00-00.txt", mtime=None):
        p = self.dir / name
        if mtime is not None and p.exists():
            os.utime(p, (mtime, mtime))
        return p

    def append(self, name, text, encoding="utf-8"):
        p = self.dir / name
        with open(p, "ab") as f:
            f.write(text.encode(encoding))
        return p


class Counter:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1


def watcher(test, folder, clock=None):
    c = Counter()
    clock = clock or (lambda: time.monotonic())
    w = vrcworld.WorldWatcher(c, folder=folder.dir, clock=clock)
    return w, c


class ParseTests(unittest.TestCase):
    def test_only_entering_room_lines(self):
        self.assertTrue(vrcworld.is_world_line(ENTER.strip()))
        self.assertFalse(vrcworld.is_world_line(JOIN))
        self.assertFalse(vrcworld.is_world_line(NOISE))
        self.assertFalse(vrcworld.is_world_line("Entering Room: x"))                 # [Behaviour] の印がない
        self.assertFalse(vrcworld.is_world_line("[Behaviour] Leaving Room"))
        self.assertTrue(vrcworld.is_world_line("[Behaviour]   Entering Room:   名前なし"))

    def test_default_dir_uses_the_profile(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\someone"}):
            self.assertEqual(vrcworld.default_dir(), Path(r"C:\Users\someone") / "AppData" / "LocalLow" / "VRChat" / "VRChat")


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.f = Folder(self)
        self.t = {"v": 1000.0}

    def clock(self):
        return self.t["v"]

    def make(self):
        return watcher(self, self.f, self.clock)

    def test_history_before_start_is_not_counted(self):
        self.f.append("output_log_a.txt", ENTER + ENTER)
        w, c = self.make()
        w.start()
        self.addCleanup(w.stop)
        self.assertEqual(w.poll_once(), 0)
        self.assertEqual(c.n, 0)

    def test_new_world_lines_are_counted(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        self.f.append("output_log_a.txt", JOIN + NOISE + ENTER)
        self.assertEqual(w.poll_once(), 1)
        self.assertEqual((c.n, w.count), (1, 1))
        self.assertEqual(w.poll_once(), 0)                                              # 読み終えた分は、二重に数えない
        self.assertEqual(c.n, 1)

    def test_debounce_counts_a_burst_once_but_not_a_later_one(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        self.f.append("output_log_a.txt", ENTER + ENTER)
        w.poll_once()
        self.assertEqual(c.n, 1)
        self.t["v"] += vrcworld.DEBOUNCE_SEC + 0.1
        self.f.append("output_log_a.txt", ENTER)
        w.poll_once()
        self.assertEqual(c.n, 2)

    def test_partial_line_is_completed_later(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        half = ENTER[:40]
        self.f.append("output_log_a.txt", half)
        w.poll_once()
        self.assertEqual(c.n, 0)                                                        # 書きかけは、まだ数えない
        self.f.append("output_log_a.txt", ENTER[40:])
        w.poll_once()
        self.assertEqual(c.n, 1)

    def test_multibyte_split_across_reads_is_fine(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        data = ENTER.encode("utf-8")
        cut = data.index("秘".encode("utf-8")) + 1                                        # 文字の途中で切る
        p = self.f.dir / "output_log_a.txt"
        with open(p, "ab") as fh:
            fh.write(data[:cut])
        w.poll_once()
        with open(p, "ab") as fh:
            fh.write(data[cut:])
        w.poll_once()
        self.assertEqual(c.n, 1)

    def test_invalid_utf8_and_binary_noise_do_not_break_it(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        with open(self.f.dir / "output_log_a.txt", "ab") as fh:
            fh.write(b"\xff\xfe\x00garbage\n" + os.urandom(300).replace(b"\n", b"x") + b"\n")
        self.f.append("output_log_a.txt", ENTER)
        w.poll_once()
        self.assertEqual(c.n, 1)

    def test_rotation_to_a_newer_log_reads_from_its_start(self):
        a = self.f.append("output_log_a.txt", NOISE + ENTER)
        os.utime(a, (1, 1))
        w, c = self.make()
        w._prime()
        b = self.f.append("output_log_b.txt", NOISE + ENTER)                             # VRChat を起動し直した
        os.utime(b, (2000, 2000))
        w.poll_once()
        self.assertEqual(c.n, 1)
        self.f.append("output_log_b.txt", ENTER)
        self.t["v"] += 10
        w.poll_once()
        self.assertEqual(c.n, 2)

    def test_truncated_log_is_read_again_from_the_start(self):
        p = self.f.append("output_log_a.txt", NOISE * 50)
        w, c = self.make()
        w._prime()
        p.write_bytes(ENTER.encode("utf-8"))                                            # 短くなった(作り直された)
        w.poll_once()
        self.assertEqual(c.n, 1)

    def test_no_log_folder_or_files_is_quiet(self):
        w = vrcworld.WorldWatcher(Counter(), folder=self.f.dir / "does-not-exist", clock=self.clock)
        w._prime()
        self.assertFalse(w.found)
        self.assertEqual(w.poll_once(), 0)
        empty, c = self.make()
        empty._prime()
        self.assertFalse(empty.found)
        self.assertEqual(empty.poll_once(), 0)
        self.f.append("output_log_new.txt", ENTER)                                      # あとから、ログができた
        empty.poll_once()
        self.assertTrue(empty.found)
        self.assertEqual(c.n, 1)

    def test_other_files_are_ignored(self):
        self.f.append("output_log_a.txt", NOISE)
        self.f.append("notes.txt", ENTER)
        w, c = self.make()
        w._prime()
        self.f.append("notes.txt", ENTER)
        w.poll_once()
        self.assertEqual(c.n, 0)

    def test_a_giant_line_without_newline_is_dropped(self):
        self.f.append("output_log_a.txt", NOISE)
        w, c = self.make()
        w._prime()
        self.f.append("output_log_a.txt", "x" * (vrcworld.MAX_PARTIAL + 10))
        w.poll_once()
        self.assertEqual(w._buf, b"")
        self.f.append("output_log_a.txt", "\n" + ENTER)
        w.poll_once()
        self.assertEqual(c.n, 1)

    def test_a_failing_callback_does_not_stop_counting(self):
        self.f.append("output_log_a.txt", NOISE)
        calls = []

        def bad():
            calls.append(1)
            raise RuntimeError("boom")
        w = vrcworld.WorldWatcher(bad, folder=self.f.dir, clock=self.clock)
        w._prime()
        self.f.append("output_log_a.txt", ENTER)
        w.poll_once()
        self.t["v"] += 10
        self.f.append("output_log_a.txt", ENTER)
        w.poll_once()
        self.assertEqual((len(calls), w.count), (2, 2))

    def test_the_world_name_is_never_kept_or_logged(self):
        self.f.append("output_log_a.txt", NOISE)
        w, _c = self.make()
        w._prime()
        self.f.append("output_log_a.txt", ENTER)
        with self.assertNoLogs("vrcscreenshare"):
            w.poll_once()
        self.assertNotIn("秘密", repr(vars(w)))

    def test_thread_runs_and_stops(self):
        self.f.append("output_log_a.txt", NOISE)
        c = Counter()
        w = vrcworld.WorldWatcher(c, folder=self.f.dir, poll=0.05)
        w.start()
        self.f.append("output_log_a.txt", ENTER)
        end = time.time() + 3
        while time.time() < end and c.n == 0:
            time.sleep(0.05)
        w.stop()
        self.assertEqual(c.n, 1)
        time.sleep(0.2)
        self.assertFalse(w._thread.is_alive())


class StreamerTests(unittest.TestCase):
    def setUp(self):
        self.f = Folder(self)
        self.f.append("output_log_a.txt", NOISE)
        self.s = engine.Streamer()
        self.s.phase = "live"
        self.s.settings = engine.Settings()
        self.s._world_dir = self.f.dir
        self.addCleanup(self.s._stop_world_watch)

    def test_start_counts_new_worlds_and_reports(self):
        self.s._start_world_watch()
        self.s._world.poll = 0.05
        self.assertEqual(self.s.snapshot()["world"], {"on": True, "found": True, "count": 0, "at": 0})
        self.f.append("output_log_a.txt", ENTER)
        self.s._world.poll_once()
        v = self.s.snapshot()["world"]
        self.assertEqual(v["count"], 1)
        self.assertGreater(v["at"], 0)
        self.assertNotIn("秘密", str(self.s.snapshot()))                                  # ワールドの名前は、状態にも、出ない

    def test_toggle_live(self):
        self.assertFalse(self.s.snapshot()["world"]["on"])
        self.assertTrue(self.s.set_world_watch(True)[0])
        self.assertTrue(self.s.snapshot()["world"]["on"])
        self.assertTrue(self.s.set_world_watch(True)[0])                                  # 二重に始めない
        w = self.s._world
        self.s.set_world_watch(False)
        self.assertFalse(self.s.snapshot()["world"]["on"])
        self.assertTrue(w._stop.is_set())
        self.assertFalse(self.s.settings.world_watch)

    def test_teardown_stops_the_watcher(self):
        self.s._start_world_watch()
        w = self.s._world
        self.s._teardown()
        self.assertTrue(w._stop.is_set())
        self.assertIsNone(self.s._world)
        self.assertEqual(self.s.snapshot()["world"]["on"], False)

    def test_a_missing_log_folder_does_not_break_the_stream(self):
        self.s._world_dir = self.f.dir / "nope"
        self.s._start_world_watch()
        v = self.s.snapshot()["world"]
        self.assertEqual((v["on"], v["found"]), (True, False))

    def test_defaults(self):
        s = engine.Settings()
        self.assertTrue(s.world_watch)
        self.assertFalse(s.world_autocopy)


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.f = Folder(self)
        self.t = {"v": 1000.0}

    def make(self):
        c = Counter()
        return vrcworld.WorldWatcher(c, folder=self.f.dir, clock=lambda: self.t["v"]), c

    def test_a_temporarily_invisible_log_does_not_cause_a_full_reread(self):
        self.f.append("output_log_a.txt", NOISE + ENTER)
        w, c = self.make()
        w._prime()
        with mock.patch.object(vrcworld, "newest_log", return_value=None):
            w.poll_once()
        w.poll_once()                                                    # また、見えた
        self.assertEqual(c.n, 0)                                         # 過去の行は、数え直さない

    def test_an_older_log_resurfacing_is_treated_as_history(self):
        old = self.f.append("output_log_old.txt", NOISE + ENTER)
        os.utime(old, (1, 1))
        cur = self.f.append("output_log_cur.txt", NOISE)
        os.utime(cur, (5000, 5000))
        w, c = self.make()
        w._prime()
        cur.unlink()                                                     # 現行のログが、消えた: 古いものが、一番新しくなる
        w.poll_once()
        self.assertEqual(c.n, 0)

    def test_unknown_size_at_start_reads_from_the_end(self):
        self.f.append("output_log_a.txt", NOISE + ENTER)
        w, c = self.make()
        real = Path.stat
        calls = {"n": 0}

        def flaky(self_, *a, **k):
            if self_.name.startswith("output_log"):
                calls["n"] += 1
                if calls["n"] == 2:                                        # 1 回目は、新しさの比べ、2 回目が、大きさ
                    raise OSError("busy")
            return real(self_, *a, **k)
        with mock.patch.object(Path, "stat", flaky):
            w._prime()
        self.assertEqual(w._pos, -1)
        w.poll_once()
        self.assertEqual(c.n, 0)
        self.f.append("output_log_a.txt", ENTER)
        self.t["v"] += 10
        w.poll_once()
        self.assertEqual(c.n, 1)


class StreamerReviewTests(unittest.TestCase):
    def setUp(self):
        self.f = Folder(self)
        self.f.append("output_log_a.txt", NOISE)
        self.s = engine.Streamer()
        self.s.phase, self.s.settings, self.s._world_dir = "live", engine.Settings(), self.f.dir
        self.addCleanup(self.s._stop_world_watch)

    def test_toggling_keeps_the_count_going(self):
        self.s._start_world_watch()
        self.f.append("output_log_a.txt", ENTER)
        self.s._world.poll_once()
        self.assertEqual(self.s.snapshot()["world"]["count"], 1)
        self.s.set_world_watch(False)
        self.s.set_world_watch(True)
        self.assertEqual(self.s.snapshot()["world"]["count"], 1)          # 0 に戻さない
        self.f.append("output_log_a.txt", ENTER)
        self.s._world.clock = lambda: time.monotonic() + 100
        self.s._world.poll_once()
        self.assertEqual(self.s.snapshot()["world"]["count"], 2)

    def test_a_late_callback_after_stop_is_ignored(self):
        self.s._start_world_watch()
        self.s._stop_world_watch()
        self.s._on_world()
        self.assertEqual(self.s._world_count, 0)
        self.assertEqual(self.s._world_at, 0.0)

    def test_two_starts_make_one_watcher(self):
        ts = [threading.Thread(target=self.s._start_world_watch) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertIsNotNone(self.s._world)
        alive = [t for t in threading.enumerate() if t.name == "vrc-world" and t.is_alive()]
        self.assertEqual(len(alive), 1)


class RouteTests(ServerTestBase):
    def test_validates_and_forwards(self):
        calls = []
        self.streamer.set_world_watch = lambda v: (calls.append(v), (True, "しました"))[1]
        st, obj, _r, _h = self.req("POST", "/api/world", {"watch": False})
        self.assertEqual((st, obj["ok"]), (200, True))
        self.assertFalse(self.app.settings.world_watch)
        st, obj, _r, _h = self.req("POST", "/api/world", {"autocopy": True})
        self.assertEqual(st, 200)
        self.assertTrue(self.app.settings.world_autocopy)
        self.assertEqual(calls, [False])                                                  # autocopy だけのときは、見張りに触らない
        st, obj, _r, _h = self.req("POST", "/api/world", {"watch": True, "autocopy": False})
        self.assertEqual(st, 200)
        self.assertEqual(calls, [False, True])
        for bad in ({}, {"watch": "yes"}, {"watch": 1}, {"autocopy": None, "watch": None}, {"autocopy": [True]}, {"watch": True, "autocopy": "x"}):
            st, obj, _r, _h = self.req("POST", "/api/world", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(calls, [False, True])

    def test_requires_the_token(self):
        st, _o, _r, _h = self.req("POST", "/api/world", {"watch": True}, token=False)
        self.assertIn(st, (401, 403))


if __name__ == "__main__":
    unittest.main()
