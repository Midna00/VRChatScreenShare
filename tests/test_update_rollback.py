"""自動更新の適用スクリプト(.cmd)を、本物の cmd.exe で動かして確かめる(C3: 起動確認と巻き戻し)。

新しい版の代わりに、Windows に入っている小さなプログラム(whoami.exe)の写しを使う。
巻き戻しで止める対象の名前は、テスト用の存在しない名前にする(動いている本物のアプリを止めないため)。
"""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import app_updater

SYS32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
TINY_EXE = SYS32 / "whoami.exe"


@unittest.skipUnless(os.name == "nt" and TINY_EXE.is_file(), "Windows の cmd.exe が要る")
class ApplyScriptRealRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = Path(self.tmp.name)
        self.install = r / "install"
        self.src = r / "staging" / "extracted" / "VRChatScreenShare"
        self.stg = r / "staging"
        self.state = r / "state"
        self.log = self.state / "logs" / "update.log"
        self.log.parent.mkdir(parents=True)
        for d, tag in ((self.install, b"OLD"), (self.src, b"NEW")):
            (d / "_internal").mkdir(parents=True)
            shutil.copyfile(TINY_EXE, d / app_updater.APP_EXE)
            (d / "_internal" / "marker.txt").write_bytes(tag)
        self.script = r / "apply.cmd"

    def tearDown(self):
        for _ in range(20):
            try:
                self.tmp.cleanup()
                return
            except OSError:
                time.sleep(0.3)

    def _run(self, health_timeout: int, signal_ok: bool) -> None:
        app_updater.write_apply_script(self.src, self.install, self.stg, self.log, self.script,
                                       new_version="9.9.9", state_dir=self.state,
                                       health_timeout_sec=health_timeout, kill_image="vrcss-test-not-running.exe")
        stop = threading.Event()

        def new_version_says_ok():
            # 新しい版の代わりに、起動の印を書き続ける(スクリプトは起動の前に印を消すので、消されたら書き直す)
            while not stop.is_set():
                if (self.install / "_internal" / "marker.txt").read_bytes() == b"NEW":
                    try:
                        app_updater.mark_started(self.state)
                    except OSError:
                        pass
                time.sleep(0.2)
        t = threading.Thread(target=new_version_says_ok, daemon=True)
        if signal_ok:
            t.start()
        try:
            subprocess.run([str(SYS32 / "cmd.exe"), "/c", str(self.script)], timeout=90,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=0x08000000)
        finally:
            stop.set()
            if signal_ok:
                t.join(2)

    def test_healthy_update_keeps_one_previous_generation(self):
        self._run(health_timeout=30, signal_ok=True)
        self.assertEqual((self.install / "_internal" / "marker.txt").read_bytes(), b"NEW")
        self.assertEqual((self.state / app_updater.PREVIOUS_DIR / "_internal" / "marker.txt").read_bytes(), b"OLD")
        self.assertFalse((self.state / app_updater.FAILED_NOTICE).exists())
        self.assertFalse(self.stg.exists(), "一時フォルダが残った")
        self.assertIn("update ok", self.log.read_text(encoding="utf-8", errors="replace"))

    def test_update_that_never_starts_is_rolled_back(self):
        self._run(health_timeout=2, signal_ok=False)
        self.assertEqual((self.install / "_internal" / "marker.txt").read_bytes(), b"OLD", "元の版に戻っていない")
        self.assertEqual((self.state / app_updater.FAILED_NOTICE).read_text(encoding="utf-8").strip(), "9.9.9")
        self.assertIn("rolling back", self.log.read_text(encoding="utf-8", errors="replace"))

    def test_the_old_version_shows_the_failure_once(self):
        (self.state / app_updater.FAILED_NOTICE).write_text("9.9.9\n", encoding="utf-8")
        u = app_updater.AppUpdater("1.0.0", install_dir=self.install, frozen=True,
                                   temp_root=Path(self.tmp.name) / "t", state_dir=self.state)
        snap = u.snapshot()
        self.assertEqual(snap["state"], "error")
        self.assertIn("v9.9.9", snap["error"])
        self.assertIn("元の版", snap["error"])
        self.assertFalse((self.state / app_updater.FAILED_NOTICE).exists())

    def test_unsafe_version_is_refused(self):
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.write_apply_script(self.src, self.install, self.stg, self.log, self.script,
                                           new_version="1.0&calc", state_dir=self.state)


if __name__ == "__main__":
    unittest.main()
