"""S18: 「アプリが落ちたら、子プロセス(ffmpeg・cloudflared など)も終わる」を、本物の Job Object で確かめる。

子の Python が engine._JOB に孫プロセスを登録したあと、子を強制終了し、孫が数秒以内に消えることを見る。
生きているかは、プロセスの一覧(スナップショット)で調べる(ほかのプロセスのハンドルは開かない)。
"""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

import engine

ROOT = Path(__file__).resolve().parent.parent
CHILD = r"""
import subprocess, sys, time
import engine
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
engine._JOB.add(p)
print(p.pid, flush=True)
time.sleep(120)
"""


@unittest.skipUnless(os.name == "nt", "Windows の Job Object を試す")
class JobObjectRealTests(unittest.TestCase):
    def test_grandchild_dies_with_the_app(self):
        self.assertTrue(engine._JOB.handle, "Job Object を作れていない")
        child = subprocess.Popen([sys.executable, "-B", "-c", CHILD], cwd=str(ROOT), stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        try:
            line = child.stdout.readline().decode().strip()
            self.assertTrue(line.isdigit(), f"孫の pid を受け取れません: {line!r}")
            grand = int(line)
            self.assertIn(grand, engine.process_exe_map(max_age=0))
            child.kill()                                   # アプリの異常終了の代わり
            child.wait(10)
            end = time.monotonic() + 10
            while time.monotonic() < end and grand in engine.process_exe_map(max_age=0):
                time.sleep(0.2)
            self.assertNotIn(grand, engine.process_exe_map(max_age=0), "アプリが落ちても、子プロセスが残った")
        finally:
            if child.poll() is None:
                child.kill()
            child.stdout.close()

    def test_assign_failure_is_logged(self):
        job = engine._Job()
        job._k32 = type("K", (), {"AssignProcessToJobObject": staticmethod(lambda h, p: 0),
                                  "GetLastError": staticmethod(lambda: 5)})()
        fake = type("P", (), {"_handle": 1, "pid": 4242})()
        with self.assertLogs("vrcshare.engine", level="WARNING") as cm:
            job.add(fake)
        self.assertIn("4242", "\n".join(cm.output))


if __name__ == "__main__":
    unittest.main()
