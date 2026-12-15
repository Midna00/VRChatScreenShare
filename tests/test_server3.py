"""回線テスト・設定セット(server)の単体テスト + 敵対的テスト。"""
import http.client
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import server  # noqa: E402
import speedtest  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402


class SpeedtestServerTests(ServerTestBase):
    def test_state_has_speedtest_and_recommendation_follows_settings(self):
        self.app.speed = {"running": False, "done": True, "ok": True, "up_mbps": 25.0, "rtt_ms": 40.0, "error": ""}
        d = self.req("GET", "/api/state")[1]
        self.assertEqual(d["speedtest"]["recommendation"]["preset"], "recommended")
        self.app.settings = engine.Settings(tunnel=False)
        d2 = self.req("GET", "/api/state")[1]
        self.assertIn("関係ありません", d2["speedtest"]["recommendation"]["message"])        # インターネットに出さないなら、関係ない

    def test_refused_while_streaming(self):
        self.streamer.phase = "live"
        st, d, _, _ = self.req("POST", "/api/speedtest", {})
        self.assertEqual(st, 409)
        self.assertIn("配信中", d["error"])

    def test_runs_in_background_and_stores_the_result(self):
        with mock.patch.object(speedtest, "run", lambda cancel=None: (time.sleep(0.2), {"ok": True, "up_mbps": 55.5, "rtt_ms": 33.0, "bytes": 1, "error": ""})[1]):
            self.assertEqual(self.req("POST", "/api/speedtest", {})[0], 202)
            self.assertTrue(self.req("GET", "/api/state")[1]["speedtest"]["running"])
            self.assertEqual(self.req("POST", "/api/speedtest", {})[0], 200)                  # 実行中の、2 回目は、何も増やさない
            for _ in range(50):
                time.sleep(0.1)
                d = self.req("GET", "/api/state")[1]["speedtest"]
                if d["done"]:
                    break
        self.assertTrue(d["ok"])
        self.assertEqual(d["up_mbps"], 55.5)
        self.assertEqual(d["recommendation"]["preset"], "recommended")                    # S5: 「高画質」は勧めない

    def test_exception_in_the_test_becomes_a_clear_error(self):
        def boom(cancel=None):
            raise RuntimeError("x")
        with mock.patch.object(speedtest, "run", boom):
            self.req("POST", "/api/speedtest", {})
            for _ in range(50):
                time.sleep(0.1)
                d = self.req("GET", "/api/state")[1]["speedtest"]
                if d["done"]:
                    break
        self.assertFalse(d["ok"])
        self.assertTrue(d["error"])
        self.assertNotIn("recommendation", d)

    def test_start_is_refused_while_measuring(self):
        self.app.speed = {"running": True, "done": False, "ok": False, "up_mbps": None, "rtt_ms": None, "error": ""}
        st, d, _, _ = self.req("POST", "/api/start", {"settings": {}})
        self.assertEqual(st, 409)
        self.assertIsNone(self.streamer.started_with)

    def test_needs_token_and_origin(self):
        self.assertEqual(self.req("POST", "/api/speedtest", {}, token=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/speedtest", {}, headers={"Origin": "https://evil.example"})[0], 403)


class ProfileServerTests(ServerTestBase):
    def save(self, name, settings=None):
        return self.req("POST", "/api/profiles/save", {"name": name, "settings": settings if settings is not None else {}})

    def test_save_list_apply_delete(self):
        st, d, _, _ = self.save("ゲーム", {"preset": "quality", "topaz": True, "tunnel": True, "window_hwnd": 99, "topaz_key": "k1"})
        self.assertEqual(st, 200)
        self.assertEqual([p["name"] for p in d["items"]], ["ゲーム"])
        self.assertEqual(self.req("GET", "/api/profiles")[1]["items"][0]["name"], "ゲーム")
        self.app.settings = engine.Settings(preset="compat", window_hwnd=777, window_title="keep")
        st, d, _, _ = self.req("POST", "/api/profiles/apply", {"name": "ゲーム"})
        self.assertEqual(st, 200)
        self.assertEqual(d["settings"]["preset"], "quality")
        self.assertTrue(d["settings"]["topaz"])
        self.assertEqual(d["settings"]["window_hwnd"], 777)                      # 選んでいるウィンドウは、変わらない
        self.assertEqual(self.app.settings.topaz_key, "k1")
        saved = json.loads(paths_settings(self).read_text(encoding="utf-8"))
        self.assertEqual(saved["settings"]["preset"], "quality")                 # 次の起動でも、続く
        st, d, _, _ = self.req("POST", "/api/profiles/delete", {"name": "ゲーム"})
        self.assertEqual((st, d["items"]), (200, []))
        self.assertEqual(self.req("POST", "/api/profiles/delete", {"name": "ゲーム"})[0], 404)

    def test_apply_is_refused_while_streaming_or_unknown(self):
        self.save("a", {"preset": "compat"})
        self.assertEqual(self.req("POST", "/api/profiles/apply", {"name": "ない"})[0], 404)
        self.streamer.phase = "live"
        self.assertEqual(self.req("POST", "/api/profiles/apply", {"name": "a"})[0], 409)

    def test_hostile_bodies(self):
        for body in ({}, {"name": None}, {"name": 5}, {"name": ["a"]}, {"name": {"a": 1}}, {"name": ""}, {"name": "x" * 1000}, {"name": "‮"},
                     {"name": "a", "settings": "no"}, {"name": "a", "settings": [1]}):
            st, d, _, _ = self.req("POST", "/api/profiles/save", body)
            if body.get("name") == "a":
                self.assertEqual(st, 200, body)                                # 設定が不正でも、現在の設定を保存する(落ちない)
            else:
                self.assertEqual(st, 400, body)
        for body in ({}, {"name": None}, {"name": 5}, {"name": ["a"]}):
            self.assertIn(self.req("POST", "/api/profiles/apply", body)[0], (404,))
            self.assertIn(self.req("POST", "/api/profiles/delete", body)[0], (404,))

    def test_corrupted_values_in_the_file_are_cleaned_when_applied(self):
        self.save("a", {"preset": "compat"})
        pf = self.app.profiles.path
        data = json.loads(pf.read_text(encoding="utf-8"))
        data["profiles"][0]["settings"].update({"bitrate_kbps": 10 ** 12, "fps": "x", "topaz_key": "a/b", "source": "window", "window_hwnd": 5})
        pf.write_text(json.dumps(data), encoding="utf-8")
        st, d, _, _ = self.req("POST", "/api/profiles/apply", {"name": "a"})
        self.assertEqual(st, 200)
        s = d["settings"]
        self.assertLessEqual(s["bitrate_kbps"], 30000)
        self.assertEqual(s["topaz_key"], "")
        self.assertNotEqual(s["source"], "window")
        self.assertNotEqual(s["window_hwnd"], 5)

    def test_needs_token_and_origin(self):
        for path in ("/api/profiles/save", "/api/profiles/apply", "/api/profiles/delete"):
            self.assertEqual(self.req("POST", path, {"name": "a"}, token=False)[0], 403)
            self.assertEqual(self.req("POST", path, {"name": "a"}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/profiles", token=False)[0], 403)


def paths_settings(case) -> Path:
    import paths
    return paths.settings_file()


if __name__ == "__main__":
    unittest.main()
