"""映らないときの自動診断(diagnose.py と POST /api/diagnose)の、単体テスト + 敵対的テスト。"""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import diagnose  # noqa: E402
import engine  # noqa: E402
from tests.test_server import ServerTestBase  # noqa: E402

FF = engine.find_ffmpeg()


def live(**kw):
    """正常な配信の、事実。"""
    base = {"phase": "live", "source": "monitor", "elapsed": 60, "video": {"fps": "30.0", "speed": "1.0x"},
            "audio": {"mode": "mix", "level_db": -30.0}, "urls": {"local_hls": "http://127.0.0.1:8888/live/index.m3u8", "public_hls": "https://x.trycloudflare.com/live/index.m3u8"},
            "tunnel": True, "tunnel_state": "ok", "probe": {"advancing": True, "luma": 80.0},
            "ports": {"rtsp": 8554, "hls": 8888, "internal": 8889}}
    base.update(kw)
    return base


def ids(findings):
    return [f["id"] for f in findings]


class AnalyzeTests(unittest.TestCase):
    def test_healthy_stream_has_no_problem(self):
        f = diagnose.analyze(live())
        self.assertIn("all_good", ids(f))
        self.assertFalse([x for x in f if x["level"] in ("bad", "warn")])
        self.assertIn("viewer", ids(f))                                 # 見る側の注意は、いつも出る

    def test_not_live(self):
        f = diagnose.analyze({"phase": "idle"})
        self.assertEqual(ids(f), ["not_live"])
        self.assertEqual(f[0]["level"], "bad")

    def test_state_causes(self):
        self.assertIn("test_mode", ids(diagnose.analyze(live(test=True))))
        self.assertIn("hidden", ids(diagnose.analyze(live(hidden=True))))
        self.assertIn("muted", ids(diagnose.analyze(live(muted=True))))
        self.assertIn("waiting", ids(diagnose.analyze(live(follow_waiting=True))))
        f = diagnose.analyze(live(hidden=True, auto_hidden=True, blackout_label="1Password"))
        self.assertIn("blackout", ids(f))
        self.assertNotIn("hidden", ids(f))
        self.assertIn("1Password", f[0]["title"])
        self.assertEqual(f[0]["page"], "privacy")

    def test_hidden_cause_comes_first_and_black_is_not_blamed_on_the_window(self):
        f = diagnose.analyze(live(hidden=True, source="window", probe={"advancing": True, "luma": 0.0}))
        self.assertEqual(f[0]["id"], "hidden")
        self.assertNotIn("black_window", ids(f))                        # 隠しているから黒い(別の原因を、疑わせない)

    def test_black_window_and_monitor_messages_differ(self):
        w = diagnose.analyze(live(source="window", probe={"advancing": True, "luma": 1.0}))
        m = diagnose.analyze(live(source="monitor", probe={"advancing": True, "luma": 1.0}))
        self.assertIn("black_window", ids(w))
        self.assertIn("black_monitor", ids(m))
        self.assertIn("管理者権限", next(x for x in w if x["id"] == "black_window")["detail"])

    def test_test_mode_and_waiting_do_not_report_black(self):
        self.assertNotIn("black", " ".join(ids(diagnose.analyze(live(test=True, probe={"advancing": True, "luma": 0.0})))))
        self.assertNotIn("black_window", ids(diagnose.analyze(live(source="window", follow_waiting=True, probe={"luma": 0.0}))))

    def test_video_problems_wait_for_warm_up(self):
        self.assertNotIn("no_video", ids(diagnose.analyze(live(elapsed=3, video={"fps": "0", "speed": "0.2x"}))))
        self.assertIn("no_video", ids(diagnose.analyze(live(video={"fps": "1.0", "speed": "1.0x"}))))
        self.assertIn("slow", ids(diagnose.analyze(live(elapsed=200, video={"fps": "30", "speed": "0.8x"}))))     # 平均だけのときは、長くたってから
        self.assertIn("slow", ids(diagnose.analyze(live(elapsed=20, video={"fps": "30", "speed": "1.0x", "speed_now": 0.8}))))
        self.assertNotIn("slow", ids(diagnose.analyze(live(video={"fps": "30", "speed": "0.97x"}))))
        self.assertIn("no_video", ids(diagnose.analyze(live(video={}))))                    # 値が、まったく無い

    def test_audio_causes(self):
        self.assertIn("audio_silent", ids(diagnose.analyze(live(audio={"mode": "app", "level_db": None}))))
        self.assertIn("audio_app_waiting", ids(diagnose.analyze(live(audio={"mode": "app", "level_db": None, "app_state": "waiting"}))))
        self.assertIn("audio_none", ids(diagnose.analyze(live(audio={"mode": "none"}))))
        self.assertNotIn("audio_silent", ids(diagnose.analyze(live(audio={"mode": "app", "level_db": -40.0}))))
        self.assertNotIn("audio_silent", ids(diagnose.analyze(live(muted=True, audio={"mode": "app", "level_db": None}))))     # ミュートが、原因(別に、出す)

    def test_server_probe_results(self):
        self.assertIn("stalled", ids(diagnose.analyze(live(probe={"advancing": False, "luma": 50.0}))))
        self.assertIn("probe_failed", ids(diagnose.analyze(live(probe={"advancing": None, "luma": None, "error": "応答がありません"}))))
        self.assertNotIn("stalled", ids(diagnose.analyze(live(probe={"advancing": None, "luma": 50.0}))))     # 調べられないだけでは、止まっているとは、言わない

    def test_selftest_steps_map_to_causes(self):
        steps = [{"name": "配信サーバー", "ok": False, "detail": "x"}, {"name": "映像と音声", "ok": False, "detail": "y"},
                 {"name": "VRChat での再生手順", "ok": False, "detail": "z"}, {"name": "インターネットからの接続", "ok": False, "detail": "w"}]
        f = diagnose.analyze(live(steps=steps))
        for i in ("step_server", "step_media", "step_vrchat", "step_public"):
            self.assertIn(i, ids(f))
        ok_steps = [{"name": "配信サーバー", "ok": True, "detail": ""}, {"name": "VRChat での再生手順", "ok": True, "skipped": True, "detail": ""}]
        self.assertNotIn("step_server", ids(diagnose.analyze(live(steps=ok_steps))))

    def test_sharing_causes(self):
        self.assertIn("lan_only", ids(diagnose.analyze(live(tunnel=False, urls={"local_hls": "x"}))))
        self.assertIn("tunnel_failed", ids(diagnose.analyze(live(tunnel_state="failed", urls={"local_hls": "x"}))))
        self.assertIn("tunnel_pending", ids(diagnose.analyze(live(tunnel_state="connecting", urls={"local_hls": "x"}))))
        self.assertNotIn("tunnel_failed", ids(diagnose.analyze(live())))
        self.assertIn("lan_firewall", ids(diagnose.analyze(live(lan=True))))
        self.assertIn("rtsp_failed", ids(diagnose.analyze(live(rtsp_tunnel_want=True, rtsp_tunnel_state="failed"))))
        self.assertIn("topaz_failed", ids(diagnose.analyze(live(topaz_want=True, topaz_state="failed"))))
        self.assertNotIn("rtsp_failed", ids(diagnose.analyze(live(rtsp_tunnel_want=False, rtsp_tunnel_state="failed"))))

    def test_environment_notes_are_info_only(self):
        f = diagnose.analyze(live(ports={"rtsp": 9000, "hls": 9001, "internal": 9002}, encoder_fallback=True, vrchat_running=False))
        for i in ("ports", "encoder_cpu", "vrchat_off"):
            self.assertEqual(next(x for x in f if x["id"] == i)["level"], "info")
        self.assertIn("all_good", ids(f))                                # 参考情報だけなら、「問題なし」
        self.assertIn("disk_low", ids(diagnose.analyze(live(record_on=True, disk_free_gb=0.5))))
        self.assertNotIn("disk_low", ids(diagnose.analyze(live(record_on=False, disk_free_gb=0.5))))

    def test_engine_warnings_are_passed_through_except_covered_ones(self):
        f = diagnose.analyze(live(warnings={"url_changed": "リンクが変わりました", "follow": "待っています", "encoder": "CPU"}, follow_waiting=True))
        self.assertIn("warn_url_changed", ids(f))
        self.assertNotIn("warn_follow", ids(f))                         # 「待っています」は、別の言い方で、出している
        self.assertNotIn("warn_encoder", ids(f))
        g = diagnose.analyze(live(warnings={"blackout": "使えません", "follow": "この画面を取り込めません"}))
        self.assertIn("warn_blackout", ids(g))                          # 取り込みの失敗・使えない機能は、そのまま出す
        self.assertIn("warn_follow", ids(g))

    def test_sorted_by_severity_and_stable(self):
        f = diagnose.analyze(live(muted=True, hidden=True, tunnel=False, warnings={"a": "x"}))
        order = [x["level"] for x in f]
        self.assertEqual(order, sorted(order, key=lambda l: diagnose.LEVEL_ORDER[l]))

    def test_every_finding_is_well_formed(self):
        facts = live(test=True, hidden=True, muted=True, follow_waiting=True, source="window", lan=True, tunnel=False,
                     rtsp_tunnel_want=True, rtsp_tunnel_state="failed", topaz_want=True, topaz_state="failed", record_on=True, disk_free_gb=0.1,
                     encoder_fallback=True, vrchat_running=False, warnings={"w": "x"},
                     steps=[{"name": n, "ok": False, "detail": "d"} for n in ("配信サーバー", "映像と音声", "VRChat での再生手順", "インターネットからの接続")],
                     probe={"advancing": False, "luma": 0.0}, video={"fps": "1", "speed": "0.5x"}, audio={"mode": "app", "level_db": None})
        for f in diagnose.analyze(facts):
            self.assertEqual(set(f), {"id", "level", "title", "detail", "fix", "page"})
            self.assertIn(f["level"], diagnose.LEVEL_ORDER)
            self.assertTrue(f["title"])
            self.assertIsInstance(f["page"], str)

    def test_hostile_facts_never_crash(self):
        for facts in ({}, {"phase": "live"}, {"phase": "live", "video": None, "audio": None, "probe": None, "steps": None, "warnings": None, "urls": None},
                      {"phase": "live", "video": {"fps": "abc", "speed": None}, "audio": {"level_db": "x"}, "elapsed": "z", "ports": {"rtsp": None}},
                      {"phase": "live", "steps": ["x", None, 5], "warnings": {"k": None}}, {"phase": "live", "probe": {"luma": float("nan"), "error": 5}}):
            try:
                diagnose.analyze(facts)
            except Exception as e:  # noqa: BLE001
                self.fail(f"{facts} -> {e!r}")

    def test_no_secret_or_url_in_the_texts(self):
        f = diagnose.analyze(live(urls={"public_hls": "https://secret-token.trycloudflare.com/x"}, tunnel=False))
        self.assertNotIn("secret-token", str(f))


class PlaylistTests(unittest.TestCase):
    PL1 = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:10\n#EXTINF:1.0,\nseg10.ts\n#EXTINF:1.0,\nseg11.ts\n"

    def test_parse(self):
        seq, parts = diagnose.playlist_progress(self.PL1)
        self.assertEqual((seq, parts), (10, ["seg10.ts", "seg11.ts"]))
        self.assertEqual(diagnose.playlist_progress("")[0], None)

    def test_advancing_stalled_and_unknown(self):
        seq = iter([self.PL1.encode(), self.PL1.replace("10", "11").encode()])
        self.assertTrue(diagnose.probe_playlist("u", 0, get=lambda u: next(seq), sleep=lambda s: None))
        same = lambda u: self.PL1.encode()  # noqa: E731
        self.assertFalse(diagnose.probe_playlist("u", 0, get=same, sleep=lambda s: None))
        self.assertIsNone(diagnose.probe_playlist("u", 0, get=lambda u: (_ for _ in ()).throw(OSError("x")), sleep=lambda s: None))
        self.assertIsNone(diagnose.probe_playlist("u", 0, get=lambda u: b"<html>", sleep=lambda s: None))

    def test_low_latency_parts_count_as_progress(self):
        a = '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n#EXT-X-PART:DURATION=0.2,URI="p1.mp4"\n'
        b = '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n#EXT-X-PART:DURATION=0.2,URI="p1.mp4"\n#EXT-X-PART:DURATION=0.2,URI="p2.mp4"\n'
        seq = iter([a.encode(), b.encode()])
        self.assertTrue(diagnose.probe_playlist("u", 0, get=lambda u: next(seq), sleep=lambda s: None))


@unittest.skipUnless(FF, "ffmpeg がありません")
class LumaTests(unittest.TestCase):
    def make(self, d, color, name):
        out = Path(d) / name
        subprocess.run([FF, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=320x180:d=1", "-frames:v", "1", str(out)],
                       check=True, creationflags=engine.CREATE_NO_WINDOW)
        return str(out)

    def test_black_white_and_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            black = diagnose.probe_luma(FF, self.make(d, "black", "b.png"))
            white = diagnose.probe_luma(FF, self.make(d, "white", "w.png"))
            self.assertLessEqual(black, diagnose.DARK_LUMA)
            self.assertGreater(white, 200)
            self.assertIsNone(diagnose.probe_luma(FF, str(Path(d) / "none.png")))
            self.assertIsNone(diagnose.probe_luma("C:/no/such/ffmpeg.exe", "x"))


class RouteTests(ServerTestBase):
    def wait_done(self, secs=10):
        end = time.time() + secs
        while time.time() < end:
            if self.app.diagnosis.get("done"):
                return
            time.sleep(0.05)
        self.fail("診断が、終わりません")

    def test_not_live_gives_the_reason_at_once(self):
        st, obj, _r, _h = self.req("POST", "/api/diagnose", {})
        self.assertEqual(st, 409)
        self.assertEqual(ids(self.app.diagnosis["findings"]), ["not_live"])
        self.assertTrue(self.app.diagnosis["done"])

    def test_live_runs_probes_and_selftest_and_reports(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        with mock.patch.object(diagnose, "probe_playlist", return_value=False), mock.patch.object(diagnose, "probe_luma", return_value=50.0), \
                mock.patch.object(self.app.__class__, "devices", create=True, new=mock.Mock(ffmpeg="ffmpeg.exe")), \
                mock.patch("selftest.run_selftest", return_value=[{"name": "配信サーバー", "ok": False, "detail": "x"}]):
            st, obj, _r, _h = self.req("POST", "/api/diagnose", {})
            self.assertEqual(st, 202)
            self.wait_done()
        found = ids(self.app.diagnosis["findings"])
        self.assertIn("stalled", found)
        self.assertIn("step_server", found)
        self.assertFalse(self.app.diagnosis["running"])

    def test_second_request_while_running_is_refused(self):
        self.streamer.phase = "live"
        self.app.diagnosis = {"running": True, "findings": [], "done": False, "at": 0.0}
        st, _o, _r, _h = self.req("POST", "/api/diagnose", {})
        self.assertEqual(st, 409)

    def test_state_includes_the_diagnosis_and_it_is_reset_on_start(self):
        self.app.diagnosis = {"running": False, "findings": [{"id": "x"}], "done": True, "at": 1.0}
        st, obj, _r, _h = self.req("GET", "/api/state")
        self.assertEqual(obj["diagnosis"]["findings"], [{"id": "x"}])
        self.req("POST", "/api/start", {"settings": {"source": "test"}})
        time.sleep(0.3)
        self.assertEqual(self.app.diagnosis["findings"], [])

    def test_probe_exception_does_not_break_the_run(self):
        self.streamer.phase = "live"
        self.streamer.urls = {"local_hls": "http://127.0.0.1:1/x.m3u8"}
        with mock.patch.object(diagnose, "probe_playlist", side_effect=RuntimeError("boom")):
            self.req("POST", "/api/diagnose", {})
            self.wait_done()
        self.assertTrue(self.app.diagnosis["done"])
        self.assertIn("error", self.app.diagnosis)

    def test_requires_token(self):
        st, _o, _r, _h = self.req("POST", "/api/diagnose", {}, token=False)
        self.assertIn(st, (401, 403))


if __name__ == "__main__":
    unittest.main()
