"""YouTube(VRCStream) 組み込みの追加契約テスト(API 検証・トークン・409・--yt-worker・UI 要素)。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import youtube  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

VID = "dQw4w9WgXcQ"


class YoutubeApiExtraTests(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.app.yt = youtube.Service(Path(self.tmp.name) / "youtube", runner=self._ok_runner)

    def _ok_runner(self, url, force, allow720):
        now = time.time()
        exp = int(now) + 6 * 3600
        direct = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{exp}/ei/x/id/abc/file/index.m3u8"
        summary = {
            "id": VID,
            "width": 1920,
            "height": 1080,
            "vcodec": "avc1.640028",
            "acodec": "mp4a.40.2",
            "expires_unix": exp,
            "resolved_at_unix": now,
            "title": "テスト",
        }
        return direct, summary

    def test_endpoints_require_token_and_origin(self):
        for method, path, body in (
            ("GET", "/api/yt", None),
            ("POST", "/api/yt/resolve", {"url": f"https://youtu.be/{VID}"}),
            ("POST", "/api/yt/copy", {}),
            ("POST", "/api/yt/engine-update", {}),
            ("POST", "/api/yt/settings", {"yt_allow720": True}),
        ):
            self.assertEqual(self.req(method, path, body=body, token=False)[0], 403, (method, path))
            if method == "POST":
                self.assertEqual(
                    self.req(method, path, body=body, headers={"Origin": "https://evil.example"})[0],
                    403,
                    (method, path),
                )

    def test_resolve_returns_409_when_busy_and_400_on_bad_types(self):
        gate = threading.Event()

        def slow(url, force, allow720):
            gate.wait(5)
            return self._ok_runner(url, force, allow720)

        self.app.yt._runner = slow
        self.assertEqual(self.req("POST", "/api/yt/resolve", body={"url": 123})[0], 400)
        self.assertEqual(self.req("POST", "/api/yt/resolve", body={"url": f"https://youtu.be/{VID}", "force": "yes"})[0], 400)
        self.assertEqual(self.req("POST", "/api/yt/resolve", body={"url": f"https://youtu.be/{VID}", "allow720": 1})[0], 400)
        self.assertEqual(self.req("POST", "/api/yt/resolve", body={"url": f"https://youtu.be/{VID}"})[0], 200)
        self.assertEqual(self.req("POST", "/api/yt/resolve", body={"url": "https://youtu.be/aaaaaaaaaaa"})[0], 409)
        gate.set()
        end = time.time() + 5
        while time.time() < end and self.app.yt.snapshot()["busy"]:
            time.sleep(0.02)

    def test_engine_update_returns_202(self):
        with mock.patch.object(youtube, "update_engine", return_value={"updated": False, "message": "最新です"}):
            st, d, _, _ = self.req("POST", "/api/yt/engine-update", body={})
            self.assertEqual(st, 202)
            self.assertTrue(d["ok"])
            end = time.time() + 5
            while time.time() < end and self.app.yt.snapshot()["engine"]["updating"]:
                time.sleep(0.02)


class WorkerEntrypointTests(unittest.TestCase):
    def test_main_yt_worker_writes_result_without_starting_server(self):
        with tempfile.TemporaryDirectory() as td:
            job = Path(td) / "job"
            job.mkdir()
            (job / "request.json").write_text(json.dumps({"url": "https://evil.com/not-youtube", "out": td}), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--yt-worker", str(job)],
                capture_output=True,
                text=True,
                timeout=15,
                cwd=str(ROOT),
            )
            self.assertNotEqual(r.returncode, 0)
            res = json.loads((job / "result.json").read_text(encoding="utf-8"))
            self.assertFalse(res["success"])
            self.assertTrue(res["error"])


class YoutubeUiRouteTests(unittest.TestCase):
    def test_sidebar_and_page_youtube_exist(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-route="youtube"', html)
        self.assertIn('href="#/settings/youtube"', html)
        self.assertIn('<section id="page-youtube"', html)


if __name__ == "__main__":
    unittest.main()
