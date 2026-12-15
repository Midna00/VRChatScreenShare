"""部品の自動更新(updater.py)の試験。通信は、すべて、模擬(本物の通信はしない)。"""
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import updater  # noqa: E402


def make_zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return b.getvalue()


class FakeNet:
    def __init__(self, blob: bytes, tag="v1.22.0", sha=None, name="mediamtx_v1.22.0_windows_amd64.zip", updated="2026-12-30T00:00:00Z"):
        self.blob = blob
        self.sha = hashlib.sha256(blob).hexdigest() if sha is None else sha
        self.rel = {"tag_name": tag, "assets": [{"name": name, "browser_download_url": f"https://github.com/x/y/releases/download/{tag}/{name}",
                                                  "size": len(blob), "digest": ("sha256:" + self.sha) if self.sha else None,
                                                  "updated_at": updated}]}

    def fetch_json(self, url):
        return self.rel

    def download(self, url, dest, max_bytes=0, progress=None):
        Path(dest).write_bytes(self.blob)
        return hashlib.sha256(self.blob).hexdigest()


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="upd-"))
        self.bundled = self.tmp / "bundled"
        self.bundled.mkdir()
        self.root = self.tmp / "data"
        self.u = updater.Updater(self.bundled, root=self.root)
        self.u.current_version_text = lambda name: {"mediamtx": "v1.21.4", "cloudflared": "cloudflared version 2026.11.2 (built x)",
                                                     "ffmpeg": "ffmpeg version n8.1.3-41-gabc-20261127 Copyright"}[name]
        self.u._selftest = lambda name, stage: None        # 実行ファイルは、ダミーなので、自己テストは、別に試す

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 版の比較 --
    def test_version_parsing_and_comparison(self):
        self.assertEqual(updater.parse_version("v1.21.4"), (1, 21, 4))
        self.assertEqual(updater.ffmpeg_build_date("n8.1.3-41-ga8029b6528-20261127 Copyright"), 20261127)
        info = {"tag": "v1.21.5", "updated": ""}
        self.assertTrue(self.u.is_newer("mediamtx", info, "v1.21.4"))
        self.assertFalse(self.u.is_newer("mediamtx", {"tag": "v1.21.4", "updated": ""}, "v1.21.4"))
        self.assertFalse(self.u.is_newer("mediamtx", {"tag": "v2.0.0", "updated": ""}, "v1.21.4"))     # 大きな版は、自動で上げない
        self.assertTrue(self.u.is_newer("cloudflared", {"tag": "2026.12.0", "updated": ""}, "cloudflared version 2026.11.2 (built x)"))

    def test_ffmpeg_is_updated_only_when_30_days_newer_unless_checked_by_hand(self):
        cur = "ffmpeg version n8.1.3-41-gabc-20261127"
        self.assertFalse(self.u.is_newer("ffmpeg", {"tag": "latest", "updated": "20261128"}, cur))
        self.assertFalse(self.u.is_newer("ffmpeg", {"tag": "latest", "updated": "20261220"}, cur))
        self.assertTrue(self.u.is_newer("ffmpeg", {"tag": "latest", "updated": "20261228"}, cur))
        self.assertTrue(self.u.is_newer("ffmpeg", {"tag": "latest", "updated": "20261128"}, cur, manual=True))

    # -- 取得先の制限 --
    def test_only_https_to_allowed_hosts(self):
        for bad in ("http://github.com/x", "https://evil.example.com/a.zip", "https://github.com.evil.com/a", "ftp://github.com/a"):
            with self.assertRaises(updater.UpdateError):
                updater._check_url(bad)
        updater._check_url("https://github.com/bluenviron/mediamtx/releases/download/v1/a.zip")
        updater._check_url("https://objects.githubusercontent.com/x")

    # -- 更新の流れ --
    def _zip(self):
        return make_zip({"mediamtx.exe": b"MZ-new", "mediamtx.yml": b"x"})

    def test_updates_when_newer_and_digest_matches(self):
        net = FakeNet(self._zip())
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        r = self.u.update_one("mediamtx")
        self.assertIn("更新しました", r["status"])
        self.assertTrue(self.u.path_of("mediamtx").exists())
        self.assertEqual(self.u.path_of("mediamtx").read_bytes(), b"MZ-new")
        self.assertIn(str(self.root), str(self.u.path_of("mediamtx")))        # 同梱版は、書き換えない
        self.assertFalse((self.bundled / "mediamtx.exe").exists())

    def test_digest_mismatch_is_rejected_and_nothing_is_installed(self):
        net = FakeNet(self._zip(), sha="0" * 64)
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        with self.assertRaises(updater.UpdateError) as cm:
            self.u.update_one("mediamtx")
        self.assertIn("一致しません", str(cm.exception))
        self.assertIsNone(self.u.active_dir("mediamtx"))

    def test_missing_digest_is_refused_for_unsigned_components(self):
        net = FakeNet(self._zip(), sha="")
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        with self.assertRaises(updater.UpdateError) as cm:
            self.u.update_one("mediamtx")
        self.assertIn("SHA-256", str(cm.exception))

    def test_up_to_date_does_nothing(self):
        net = FakeNet(self._zip(), tag="v1.21.4")
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        self.assertEqual(self.u.update_one("mediamtx")["status"], "最新です")
        self.assertIsNone(self.u.active_dir("mediamtx"))

    def test_zip_slip_is_rejected(self):
        net = FakeNet(make_zip({"mediamtx.exe": b"MZ", "../../evil.txt": b"x"}))
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        with self.assertRaises(updater.UpdateError):
            self.u.update_one("mediamtx")
        self.assertFalse((self.tmp / "evil.txt").exists())
        self.assertIsNone(self.u.active_dir("mediamtx"))

    def test_failed_selftest_keeps_the_old_version(self):
        def boom(name, stage):
            raise updater.UpdateError("自己テストに失敗")
        self.u._selftest = boom
        net = FakeNet(self._zip())
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        with self.assertRaises(updater.UpdateError):
            self.u.update_one("mediamtx")
        self.assertIsNone(self.u.active_dir("mediamtx"))

    def test_second_update_keeps_one_previous_and_mark_bad_rolls_back(self):
        net = FakeNet(self._zip(), tag="v1.22.0")
        self.u.fetch_json, self.u.download = net.fetch_json, net.download
        self.u.update_one("mediamtx")
        first = self.u.active_dir("mediamtx")
        net2 = FakeNet(make_zip({"mediamtx.exe": b"MZ-newer"}), tag="v1.23.0", name="mediamtx_v1.23.0_windows_amd64.zip")
        self.u.fetch_json, self.u.download = net2.fetch_json, net2.download
        self.u.current_version_text = lambda name: "v1.22.0"
        self.u.update_one("mediamtx")
        second = self.u.active_dir("mediamtx")
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())                         # 前の版は、1 つ残る
        self.u.mark_bad("mediamtx")                             # 新しい版が動かなかった → 前の版に戻る
        self.assertEqual(self.u.active_dir("mediamtx"), first)
        self.u.mark_bad("mediamtx")                             # それも動かない → 同梱版に戻る
        self.assertEqual(self.u.path_of("mediamtx"), self.bundled / "mediamtx.exe")

    def test_path_escape_in_the_registry_is_ignored(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "registry.json").write_text(json.dumps({"mediamtx": {"version": "x", "dir": "../bundled"}}), encoding="utf-8")
        (self.bundled / "mediamtx.exe").write_bytes(b"MZ")
        self.assertIsNone(self.u.active_dir("mediamtx"))

    def test_network_errors_do_not_raise_out_of_the_batch_and_are_reported(self):
        def broken(url):
            raise OSError("offline")
        self.u.fetch_json = broken
        rep = self.u.check_and_update()
        self.assertEqual(len(rep), 3)
        self.assertTrue(all(r["error"] for r in rep))
        self.assertIn("確認できませんでした", self.u.status)
        self.assertFalse(self.u.running)

    def test_due_only_once_a_day(self):
        self.assertTrue(self.u.due())

        def broken(url):
            raise OSError("offline")
        self.u.fetch_json = broken
        self.u.check_and_update()
        self.assertFalse(self.u.due())


if __name__ == "__main__":
    unittest.main()
