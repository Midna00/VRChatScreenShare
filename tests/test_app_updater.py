"""app_updater と /api/app-update エンドポイントの単体・結合テスト。"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import app_updater
import engine
import server


def _make_zip(path: Path, entries: dict[str, bytes]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class AppUpdaterUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.install_dir = self.root / "install"
        self.install_dir.mkdir()
        (self.install_dir / app_updater.APP_EXE).write_bytes(b"old-exe")
        self.temp_root = self.root / "temp"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_updater(self, ver: str = "1.0.0", frozen: bool = True) -> app_updater.AppUpdater:
        return app_updater.AppUpdater(
            current_version=ver,
            repo="Midna00/VRChatScreenShare",
            install_dir=self.install_dir,
            frozen=frozen,
            temp_root=self.temp_root,
            state_dir=self.temp_root / "state",
        )

    def test_check_detects_newer_version_with_github_digest(self) -> None:
        u = self._make_updater("1.0.0")
        digest = "a" * 64
        u.fetch_json = lambda _url: {
            "tag_name": "v1.0.1",
            "html_url": "https://github.com/Midna00/VRChatScreenShare/releases/tag/v1.0.1",
            "body": "## 変更点\n- 音ズレ修正\n- 安定性向上",
            "assets": [
                {
                    "name": "VRChatScreenShare-1.0.1-win64.zip",
                    "browser_download_url": "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.0.1/VRChatScreenShare-1.0.1-win64.zip",
                    "size": 123456,
                    "digest": f"sha256:{digest}",
                }
            ],
        }
        snap = u.check(manual=True)
        self.assertTrue(snap["available"])
        self.assertEqual(snap["latest"], "1.0.1")
        self.assertEqual(snap["state"], "available")
        self.assertIn("音ズレ修正", snap["notes"])
        self.assertEqual(u._asset_sha256, digest)

    def test_check_falls_back_to_sha256sums_txt(self) -> None:
        u = self._make_updater("1.0.0")
        digest = "0123456789abcdef" * 4
        u.fetch_json = lambda _url: {
            "tag_name": "v1.1.0",
            "assets": [
                {
                    "name": "VRChatScreenShare-1.1.0-win64.zip",
                    "browser_download_url": "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.1.0/VRChatScreenShare-1.1.0-win64.zip",
                    "size": 1000,
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.1.0/SHA256SUMS.txt",
                },
            ],
        }
        u.fetch_text = lambda _url: f"{digest}  VRChatScreenShare-1.1.0-win64.zip\n"
        snap = u.check(manual=True)
        self.assertTrue(snap["available"])
        self.assertEqual(u._asset_sha256, digest)

    def test_check_same_or_older_version_is_up_to_date(self) -> None:
        for tag in ("v1.0.0", "v0.9.9"):
            u = self._make_updater("1.0.0")
            u.fetch_json = lambda _url, t=tag: {
                "tag_name": t,
                "assets": [{"name": "VRChatScreenShare-1.0.0-win64.zip", "browser_download_url": "https://github.com/x"}],
            }
            snap = u.check(manual=True)
            self.assertFalse(snap["available"])
            self.assertEqual(snap["state"], "up_to_date")

    def test_check_404_is_silent_on_auto_and_friendly_on_manual(self) -> None:
        def raise_404(_url: str):
            raise urllib.error.HTTPError(_url, 404, "Not Found", {}, None)

        u = self._make_updater("1.0.0")
        u.fetch_json = raise_404
        snap_auto = u.check(manual=False)
        self.assertEqual(snap_auto["state"], "idle")
        self.assertEqual(snap_auto["status"], "")
        self.assertEqual(snap_auto["error"], "")

        snap_manual = u.check(manual=True)
        self.assertEqual(snap_manual["state"], "up_to_date")
        self.assertIn("まだありません", snap_manual["status"])

    def test_safe_extract_supports_nested_and_flat_layouts(self) -> None:
        z_nested = self.root / "nested.zip"
        _make_zip(z_nested, {
            "VRChatScreenShare/VRChatScreenShare.exe": b"new-exe",
            "VRChatScreenShare/_internal/mod.dll": b"dll",
        })
        out1 = app_updater.safe_extract_zip(z_nested, self.root / "ext1")
        self.assertEqual(out1.name, "VRChatScreenShare")
        self.assertTrue((out1 / "VRChatScreenShare.exe").is_file())

        z_flat = self.root / "flat.zip"
        _make_zip(z_flat, {"VRChatScreenShare.exe": b"flat-exe"})
        out2 = app_updater.safe_extract_zip(z_flat, self.root / "ext2")
        self.assertEqual(out2.resolve(), (self.root / "ext2").resolve())

    def test_safe_extract_rejects_zip_slip_and_missing_exe(self) -> None:
        for bad_name in ("../evil.exe", "/abs/evil.exe", "C:/evil.exe", "a/../../evil.exe"):
            z = self.root / f"bad_{abs(hash(bad_name))}.zip"
            _make_zip(z, {bad_name: b"bad", "VRChatScreenShare.exe": b"ok"})
            with self.assertRaises(app_updater.AppUpdateError):
                app_updater.safe_extract_zip(z, self.root / f"ext_{abs(hash(bad_name))}")

        z_no_exe = self.root / "noexe.zip"
        _make_zip(z_no_exe, {"VRChatScreenShare/README.md": b"hi"})
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.safe_extract_zip(z_no_exe, self.root / "ext_noexe")

    def test_apply_refuses_non_frozen_and_missing_digest(self) -> None:
        u_dev = self._make_updater("1.0.0", frozen=False)
        u_dev._available = True
        u_dev._asset_url = "https://github.com/x"
        u_dev._asset_sha256 = "a" * 64
        ok, msg = u_dev.apply_in_background(lambda: None)
        self.assertFalse(ok)
        self.assertIn("配布版", msg)

        u_nodigest = self._make_updater("1.0.0", frozen=True)
        u_nodigest._available = True
        u_nodigest._asset_url = "https://github.com/x"
        u_nodigest._asset_sha256 = ""
        ok2, msg2 = u_nodigest.apply_in_background(lambda: None)
        self.assertFalse(ok2)
        self.assertIn("SHA-256", msg2)

    def test_apply_rejects_sha256_mismatch(self) -> None:
        src_zip = self.root / "payload.zip"
        _make_zip(src_zip, {"VRChatScreenShare/VRChatScreenShare.exe": b"new-exe"})

        u = self._make_updater("1.0.0", frozen=True)
        u._available = True
        u._latest = "1.0.2"
        u._asset_url = "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.0.2/VRChatScreenShare-1.0.2-win64.zip"
        u._asset_name = "VRChatScreenShare-1.0.2-win64.zip"
        u._asset_size = src_zip.stat().st_size
        u._asset_sha256 = "f" * 64  # intentionally wrong

        def fake_dl(_url, dest: Path, max_bytes=0, progress=None):
            data = src_zip.read_bytes()
            dest.write_bytes(data)
            if progress:
                progress(len(data))
            return hashlib.sha256(data).hexdigest()

        u.download = fake_dl
        quit_called = threading.Event()
        ok, _ = u.apply_in_background(quit_called.set)
        self.assertTrue(ok)
        for _ in range(50):
            if u.snapshot()["state"] == "error":
                break
            time.sleep(0.05)
        snap = u.snapshot()
        self.assertEqual(snap["state"], "error")
        self.assertIn("SHA-256", snap["error"])
        self.assertFalse(quit_called.is_set())

    def test_apply_full_flow_writes_safe_script_and_triggers_quit(self) -> None:
        src_zip = self.root / "good.zip"
        sha = _make_zip(src_zip, {
            "VRChatScreenShare/VRChatScreenShare.exe": b"new-exe-v102",
            "VRChatScreenShare/_internal/python312.dll": b"py-dll",
        })

        u = self._make_updater("1.0.0", frozen=True)
        u._available = True
        u._latest = "1.0.2"
        u._asset_url = "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.0.2/VRChatScreenShare-1.0.2-win64.zip"
        u._asset_name = "VRChatScreenShare-1.0.2-win64.zip"
        u._asset_size = src_zip.stat().st_size
        u._asset_sha256 = sha

        def fake_dl(_url, dest: Path, max_bytes=0, progress=None):
            data = src_zip.read_bytes()
            dest.write_bytes(data)
            if progress:
                progress(len(data))
            return hashlib.sha256(data).hexdigest()

        spawned: list[Path] = []
        u.download = fake_dl
        u.verify_signatures = lambda _p: None
        u.spawn_helper = lambda p: spawned.append(p)
        quit_called = threading.Event()

        ok, _ = u.apply_in_background(quit_called.set)
        self.assertTrue(ok)
        self.assertTrue(quit_called.wait(timeout=5.0))
        self.assertEqual(u.snapshot()["state"], "restarting")
        self.assertEqual(len(spawned), 1)
        script_txt = spawned[0].read_text(encoding="utf-8")
        # Top dir uses /E (never deletes unrelated user files), _internal uses /MIR
        self.assertIn('robocopy "%SRC%" "%DST%" /E', script_txt)
        self.assertIn('robocopy "%SRC%\\_internal" "%DST%\\_internal" /MIR', script_txt)
        self.assertIn("goto fail_locked", script_txt)
        self.assertIn("goto fail_restore", script_txt)
        self.assertIn(":fail_restore", script_txt)
        # A7: fail_locked でもアプリを再起動して消失状態にしないこと
        fail_locked_sec = script_txt.split(":fail_locked", 1)[1].split(":fail_backup", 1)[0]
        self.assertIn('start "" "%EXE%"', fail_locked_sec)
        self.assertIn('start "" "%EXE%"', script_txt)
        # A9: PowerShell をフルパスで起動すること
        ps_path = app_updater._powershell_exe()
        self.assertTrue(Path(ps_path).is_absolute())
        self.assertTrue(ps_path.lower().endswith(r"system32\windowspowershell\v1.0\powershell.exe"))

    def test_verify_release_package_rejects_internal_tamper_extra_file_and_rollback(self) -> None:
        """A6: 署名済みカタログによる _internal 改ざん・余分なファイル混入・バージョン巻き戻し検知テスト。"""
        import shutil
        import subprocess
        # テスト用の署名済み最小パッケージを作成できる環境(コード署名証明書あり)で実検証
        real_exe = Path(__file__).resolve().parent.parent / "build" / "stage" / "VRChatScreenShare" / "VRChatScreenShare.exe"
        if not real_exe.is_file():
            self.skipTest("built VRChatScreenShare.exe not found")
        pkg = self.root / "pkg_v115"
        (pkg / "_internal" / "scripts").mkdir(parents=True)
        shutil.copy2(real_exe, pkg / app_updater.APP_EXE)
        (pkg / "_internal" / "scripts" / "smtc_watch.ps1").write_text("# clean\n", encoding="utf-8")
        (pkg / app_updater.MANIFEST_FILE).write_text(json.dumps({"app": "VRChatScreenShare", "version": "1.1.5"}), encoding="utf-8")
        cat_tmp = self.root / "pkg.cat"
        thumb = app_updater.ALLOWED_SIGNER_THUMBPRINTS[0]
        ps = (
            f"$c = @(Get-ChildItem Cert:\\CurrentUser\\My -CodeSigningCert | Where-Object {{ $_.Thumbprint -eq '{thumb}' }}); "
            "if ($c.Count -lt 1) { exit 3 }; "
            "New-FileCatalog -CatalogFilePath $env:T_CAT -Path $env:T_PKG -CatalogVersion 2.0 | Out-Null; "
            "Set-AuthenticodeSignature -FilePath $env:T_CAT -Certificate $c[0] -HashAlgorithm SHA256 | Out-Null"
        )
        env = dict(os.environ)
        env["T_CAT"] = str(cat_tmp)
        env["T_PKG"] = str(pkg)
        r = subprocess.run([app_updater._powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, env=env, timeout=30)
        if r.returncode == 3:
            self.skipTest("pinned signing cert not installed in Cert:\\CurrentUser\\My")
        self.assertEqual(r.returncode, 0, r.stderr)
        shutil.copy2(cat_tmp, pkg / app_updater.CATALOG_FILE)

        # 1) 正常パッケージ + 一致バージョン → 通過
        app_updater.verify_release_package(pkg, expected_version="1.1.5")

        # 2) ロールバック攻撃(本物の 1.1.5 パッケージを 9.9.9 として配布) → 拒否
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.verify_release_package(pkg, expected_version="9.9.9")

        # 3) _internal への余分な悪意ファイル混入 → 拒否
        evil = pkg / "_internal" / "evil.dll"
        evil.write_bytes(b"evil")
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.verify_release_package(pkg, expected_version="1.1.5")
        evil.unlink()

        # 4) _internal 内のスクリプト 1 バイト改ざん → 拒否
        ps1 = pkg / "_internal" / "scripts" / "smtc_watch.ps1"
        ps1.write_text("# tampered\n", encoding="utf-8")
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.verify_release_package(pkg, expected_version="1.1.5")
        ps1.write_text("# clean\n", encoding="utf-8")

        # 5) カタログ欠如 → 拒否
        (pkg / app_updater.CATALOG_FILE).unlink()
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.verify_release_package(pkg, expected_version="1.1.5")

    def test_verify_authenticode_signature_real_and_tampered(self) -> None:
        # Unsigned file must be rejected
        unsigned = self.root / "unsigned.exe"
        unsigned.write_bytes(b"MZ" + b"\x00" * 128)
        with self.assertRaises(app_updater.AppUpdateError):
            app_updater.verify_authenticode_signature(unsigned)

        # If a real signed build exists locally, verify valid pass, wrong thumbprint rejection, and 1-byte tamper rejection
        real_exe = Path(__file__).resolve().parent.parent / "build" / "stage" / "VRChatScreenShare" / "VRChatScreenShare.exe"
        if not real_exe.is_file():
            real_exe = Path(__file__).resolve().parent.parent / "dist" / "VRChatScreenShare" / "VRChatScreenShare.exe"
        if real_exe.is_file():
            app_updater.verify_authenticode_signature(real_exe)
            with self.assertRaises(app_updater.AppUpdateError):
                app_updater.verify_authenticode_signature(real_exe, allowed_thumbprints=("0" * 40,))
            tampered = self.root / "tampered.exe"
            raw = bytearray(real_exe.read_bytes())
            # PE コード領域(先頭付近)の 1 バイトを改ざんして Authenticode ハッシュ不一致を検証する
            raw[1024] ^= 0xFF
            tampered.write_bytes(bytes(raw))
            with self.assertRaises(app_updater.AppUpdateError):
                app_updater.verify_authenticode_signature(tampered)

    def test_apply_aborts_if_can_quit_becomes_false(self) -> None:
        src_zip = self.root / "good2.zip"
        sha = _make_zip(src_zip, {"VRChatScreenShare/VRChatScreenShare.exe": b"new-exe"})
        u = self._make_updater("1.0.0", frozen=True)
        u._available = True
        u._latest = "1.0.3"
        u._asset_url = "https://github.com/Midna00/VRChatScreenShare/releases/download/v1.0.3/VRChatScreenShare-1.0.3-win64.zip"
        u._asset_name = "VRChatScreenShare-1.0.3-win64.zip"
        u._asset_size = src_zip.stat().st_size
        u._asset_sha256 = sha
        u.download = lambda _url, dest, max_bytes=0, progress=None: (dest.write_bytes(src_zip.read_bytes()), sha)[1]
        u.verify_signatures = lambda _p: None
        spawned: list[Path] = []
        u.spawn_helper = lambda p: spawned.append(p)
        quit_called = threading.Event()
        ok, _ = u.apply_in_background(quit_called.set, can_quit=lambda: False)
        self.assertTrue(ok)
        for _ in range(50):
            if u.snapshot()["state"] == "error":
                break
            time.sleep(0.05)
        self.assertEqual(u.snapshot()["state"], "error")
        self.assertIn("配信が始まった", u.snapshot()["error"])
        self.assertEqual(spawned, [])
        self.assertFalse(quit_called.is_set())

    def test_snapshot_caches_can_apply_without_repeated_disk_probes(self) -> None:
        u = self._make_updater("1.0.0", frozen=True)
        snap1 = u.snapshot()
        self.assertTrue(snap1["can_apply"])
        with mock.patch.object(Path, "write_bytes", side_effect=AssertionError("should not probe disk on snapshot")):
            for _ in range(5):
                self.assertTrue(u.snapshot()["can_apply"])


class AppUpdateApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.streamer = mock.MagicMock(spec=engine.Streamer)
        self.streamer.phase = "idle"
        self.streamer.snapshot.return_value = {
            "phase": "idle", "elapsed": 0, "urls": {}, "warnings": {}, "audio": {}, "video": {},
            "av_sync": {"drift_ms": None, "busy": False, "auto_resyncs": 0},
        }
        self.ui_dir = Path(__file__).resolve().parent.parent / "ui"
        self.app = server.AppServer(self.streamer, self.ui_dir, server.LogBuffer(), on_quit=lambda: None)
        self.app.start()

    def tearDown(self) -> None:
        self.app.stop()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        headers = {
            "Host": f"127.0.0.1:{self.app.port}",
            "X-Token": self.app.token,
            "Origin": f"http://127.0.0.1:{self.app.port}",
        }
        payload = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body if body is not None else {}).encode("utf-8")
        conn.request(method, path, body=payload, headers=headers)
        r = conn.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        conn.close()
        return r.status, data

    def test_state_and_app_update_endpoints(self) -> None:
        code, st = self._req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertIn("app_update", st)
        self.assertEqual(st["app_update"]["repo"], app_updater.APP_REPO)

        code2, info = self._req("GET", "/api/app-update")
        self.assertEqual(code2, 200)
        self.assertEqual(info["current"], server.VERSION)

    def test_rejects_check_and_apply_while_streaming(self) -> None:
        self.streamer.phase = "live"
        code1, d1 = self._req("POST", "/api/app-update/check", {})
        self.assertEqual(code1, 409)
        self.assertFalse(d1["ok"])
        code2, d2 = self._req("POST", "/api/app-update/apply", {})
        self.assertEqual(code2, 409)
        self.assertFalse(d2["ok"])

    def test_rejects_start_while_app_update_applying_but_allows_checking(self) -> None:
        # R1: 自動更新確認中(checking)は配信開始を妨げない
        self.app.app_updater._state = "checking"
        code_chk, d_chk = self._req("POST", "/api/start", {})
        self.assertEqual(code_chk, 202)
        self.assertTrue(d_chk["ok"])
        # ダウンロード〜再起動の適用中だけ 409 で拒否する
        self.app.app_updater._state = "downloading"
        code, d = self._req("POST", "/api/start", {})
        self.assertEqual(code, 409)
        self.assertFalse(d["ok"])
        self.assertIn("更新", d.get("error") or d.get("message") or "")


if __name__ == "__main__":
    unittest.main()
