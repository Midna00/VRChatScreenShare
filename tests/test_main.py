"""起動処理(main.py)のテスト。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
import paths  # noqa: E402


class InstanceFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = tempfile.tempdir
        tempfile.tempdir = self.tmp.name          # runtime_dir() をテスト用の場所にする
        self.f = paths.runtime_dir() / main.INSTANCE_FILE

    def tearDown(self):
        tempfile.tempdir = self._orig
        self.tmp.cleanup()

    def test_removes_only_its_own_registration(self):
        self.f.write_text(json.dumps({"pid": os.getpid(), "port": 1, "token": "t"}), encoding="utf-8")
        main.remove_instance()
        self.assertFalse(self.f.exists())

    def test_keeps_the_registration_of_another_running_instance(self):
        # 開発用のサーバーなどが終了しても、動いているアプリの接続情報を消さない(実際に起きた不具合)
        self.f.write_text(json.dumps({"pid": os.getpid() + 1, "port": 1, "token": "t"}), encoding="utf-8")
        main.remove_instance()
        self.assertTrue(self.f.exists())

    def test_missing_or_corrupt_file_does_not_crash(self):
        main.remove_instance()
        self.f.write_text("{not json", encoding="utf-8")
        main.remove_instance()
        self.f.write_text(json.dumps({"pid": "abc"}), encoding="utf-8")
        main.remove_instance()


if __name__ == "__main__":
    unittest.main()
