"""診断レポート(重い・送れないとき)の約束: 原因を「PC の性能」「回線」「見る人の側」に見分け、個人の情報を入れない。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import report  # noqa: E402


def perf(n=6, speed=1.0, cpu=30, gpu=50, up=3.4, viewers=1, drops=0, cap=30.0, enc_drop=0, enc_dup=0, t0=1_800_000_000.0):
    return [{"t": t0 + 30 * i, "time": "00:00:00", "speed": speed, "speed_min": speed, "cpu": cpu, "cpu_app": 5.0,
             "gpu": gpu, "gpu_enc": 20, "up_mbps": up, "viewers": viewers, "drops": drops, "cap_fps": cap, "enc_drop": enc_drop,
             "enc_dup": enc_dup, "quality": "720p30 3000k", "enc": "h264_nvenc"} for i in range(n)]


def ids(fs):
    return [f["id"] for f in fs]


class PerfLineTests(unittest.TestCase):
    def test_round_trip(self):
        e = {"speed": 0.93, "speed_min": 0.81, "cpu": 88.4, "cpu_app": 12.25, "gpu": 99, "gpu_enc": 40, "up_mbps": 20.44,
             "viewers": 6, "drops": 4, "cap_fps": 47.25, "enc_drop": 3, "enc_dup": 11, "quality": "1080p60 8000k", "enc": "h264_amf"}
        p = report.parse_perf("2026-12-16 00:10:30,123 INFO vrcshare.engine: " + report.format_perf(e))
        self.assertEqual((p["speed"], p["speed_min"], p["cpu"], p["gpu"], p["up_mbps"], p["viewers"], p["drops"]),
                         (0.93, 0.81, 88.0, 99.0, 20.4, 6, 4))
        self.assertEqual((p["quality"], p["enc"], p["time"]), ("1080p60 8000k", "h264_amf", "00:10:30"))
        self.assertEqual((p["cap_fps"], p["enc_drop"], p["enc_dup"]), (47.2, 3, 11))

    def test_missing_values(self):
        e = {"speed": None, "speed_min": None, "cpu": None, "cpu_app": None, "gpu": None, "gpu_enc": None,
             "up_mbps": 0.0, "viewers": 0, "drops": 0, "cap_fps": None, "quality": "- -", "enc": "-"}
        p = report.parse_perf("2026-12-16 00:10:30,123 INFO vrcshare.engine: " + report.format_perf(e))
        self.assertIsNotNone(p)
        self.assertIsNone(p["gpu"])
        self.assertIsNone(p["cap_fps"])
        self.assertIsNone(report.parse_perf("2026-12-16 00:10:30,123 INFO vrcshare.engine: 曲が変わりました"))

    def test_last_session(self):
        a = perf(3, t0=1000.0)
        b = perf(2, t0=1000.0 + 3600)
        self.assertEqual(report.last_session(a + b), b)
        self.assertEqual(report.last_session([]), [])


class ScrubTests(unittest.TestCase):
    def test_personal_info_is_removed(self):
        raw = ("C:\\Users\\Taro Yamada\\AppData\\x.exe https://abc-def.trycloudflare.com/tok/live/index.m3u8 "
               "rtspt://a.pinggy.link:1234/live 192.168.1.20:8888 taro@example.com "
               "ab12cd34ef56gh78ij90kl12mn34op56 7f3c1d2e-1111-2222-3333-444455556666 fe80:0:0:0:1:2:3:4 foo.a.pinggy.link")
        out = report.scrub(raw)
        for bad in ("Taro", "trycloudflare", "192.168", "example.com", "ab12cd34", "7f3c1d2e", "fe80", "pinggy"):
            self.assertNotIn(bad, out, bad)
        self.assertIn("C:\\Users\\<you>", out)

    def test_computer_name_is_removed(self):
        with mock.patch.dict(os.environ, {"COMPUTERNAME": "MYPC-0123", "USERNAME": "hanako"}):
            self.assertEqual(report.scrub("on MYPC-0123 by Hanako"), "on <you> by <you>")

    def test_events_pick_the_important_lines_only(self):
        lines = [
            "2026-12-16 00:00:01,000 INFO vrcshare.engine: エンコーダ: h264_nvenc",
            "2026-12-16 00:00:02,000 INFO vrcshare.engine: 曲が変わりました [Spotify]",
            "2026-12-16 00:00:03,000 INFO vrcshare.engine: [mediamtx] 2026/12/16 00:00:03 INF [HLS] [session 1] created by 10.0.0.2",
            "2026-12-16 00:00:04,000 WARNING vrcshare.engine: 外部公開の応答が途絶えたため、自動でつなぎ直します https://x.trycloudflare.com",
            "2026-12-16 00:00:05,000 INFO vrcshare.engine: " + report.format_perf(perf(1)[0]),
            "Traceback (most recent call last):",
        ]
        ev = report.events_from_log(lines)
        self.assertEqual(len(ev), 2)
        self.assertTrue(ev[0].startswith("00:00:01 エンコーダ"))
        self.assertIn("[WARNING]", ev[1])
        self.assertNotIn("trycloudflare", ev[1])
        self.assertEqual(report.events_from_log(lines, since=4e9), [])

    def test_speedtest_from_log(self):
        lines = ["2026-12-15 20:00:00,000 INFO vrcshare.server: 回線テスト: 上り 12.5 Mbps / 往復 40 ms",
                 "2026-12-16 09:00:00,000 INFO vrcshare.server: 回線テスト: 上り 350.2 Mbps / 往復 - ms"]
        st = report.speedtest_from_log(lines)
        self.assertEqual((st["ok"], st["up_mbps"], st["rtt_ms"], st["at"]), (True, 350.2, None, "2026-12-16 09:00"))
        self.assertEqual(report.speedtest_from_log([]), {})


class AnalyzeTests(unittest.TestCase):
    ST = {"ok": True, "up_mbps": 100.0, "rtt_ms": 20}

    def test_gpu_shortage_is_a_spec_problem(self):
        fs = report.analyze({"perf": perf(speed=0.8, gpu=99), "speedtest": self.ST})
        self.assertEqual((fs[0]["id"], fs[0]["kind"], fs[0]["level"]), ("verdict", "spec", "bad"))
        self.assertIn("spec_gpu", ids(fs))
        self.assertIn("net_ok", ids(fs))

    def test_cpu_shortage(self):
        fs = report.analyze({"perf": perf(speed=0.8, cpu=95, gpu=40), "speedtest": self.ST})
        self.assertIn("spec_cpu", ids(fs))

    def test_slow_with_room_points_to_power_settings(self):
        fs = report.analyze({"perf": perf(speed=0.8, cpu=30, gpu=40), "speedtest": self.ST})
        self.assertIn("spec_other", ids(fs))

    def test_short_hiccup_is_not_a_spec_problem(self):
        p = perf(10)
        p[3]["speed_min"] = 0.7                                       # 10 回のうち 1 回だけ
        fs = report.analyze({"perf": p, "speedtest": self.ST})
        self.assertIn("spec_ok", ids(fs))

    def test_upload_shortage_counts_viewers(self):
        fs = report.analyze({"perf": perf(up=20.4, viewers=6), "speedtest": {"ok": True, "up_mbps": 25.0}})
        self.assertEqual((fs[0]["kind"], fs[0]["level"]), ("net", "bad"))
        net = next(f for f in fs if f["id"] == "net_up")
        self.assertIn("約 6 人", net["detail"])
        self.assertIn("約 4 人まで", net["detail"])                    # 25 × 0.6 / 3.4 ≒ 4

    def test_both_spec_and_network(self):
        fs = report.analyze({"perf": perf(speed=0.8, gpu=99, up=20.4, viewers=6), "speedtest": {"ok": True, "up_mbps": 25.0}})
        self.assertEqual(fs[0]["kind"], "both")

    def test_sender_is_fine_points_to_viewers(self):
        fs = report.analyze({"perf": perf(), "speedtest": self.ST})
        self.assertEqual((fs[0]["kind"], fs[0]["level"]), ("viewer", "ok"))
        self.assertIn("Reload", fs[0]["fix"])

    def test_without_speedtest_asks_for_it(self):
        fs = report.analyze({"perf": perf(), "speedtest": {}})
        self.assertIn("net_unknown", ids(fs))
        self.assertEqual(fs[0]["level"], "warn")

    def test_without_records(self):
        fs = report.analyze({"perf": [], "speedtest": self.ST})
        self.assertEqual((fs[0]["level"], fs[1]["id"]), ("info", "no_perf"))

    def test_capture_drops_and_tunnel(self):
        ev = ["00:01 外部公開の応答が途絶えたため、自動でつなぎ直します", "00:05 外部公開を再接続します(1/5)"]
        fs = report.analyze({"perf": perf(drops=9), "speedtest": self.ST, "events": ev})
        self.assertIn("capture_drops", ids(fs))
        self.assertIn("net_tunnel", ids(fs))

    def test_bench(self):
        slow = report.analyze({"perf": [], "bench": 0.8, "bench_label": "1080p60 h264_amf"})
        self.assertIn("bench_slow", ids(slow))
        self.assertEqual(slow[0]["kind"], "spec")
        ok = report.analyze({"perf": [], "bench": 4.0, "bench_label": "720p30 h264_nvenc"})
        self.assertIn("bench_ok", ids(ok))

    def test_findings_are_sorted_by_level(self):
        fs = report.analyze({"perf": perf(speed=0.8, gpu=99, drops=9), "speedtest": {}})
        order = [report.LEVEL_ORDER[f["level"]] for f in fs[1:]]
        self.assertEqual(order, sorted(order))


class StutterTests(unittest.TestCase):
    ST = {"ok": True, "up_mbps": 100.0}

    def one(self, **kw):
        return perf(1, **kw)[0]

    def test_why_names_the_part_that_was_late(self):
        self.assertEqual(report.why(self.one(speed=0.8, gpu=99))[:2], ("bad", "spec"))
        self.assertIn("コマを 30 枚捨てて", report.why(self.one(enc_drop=30))[2])
        self.assertIn("取り込んだ絵を 4 回", report.why(self.one(drops=4))[2])
        self.assertIn("20 fps しか", report.why(self.one(cap=20.0))[2])
        self.assertIn("同じコマの繰り返し", report.why(self.one(enc_dup=60))[2])
        self.assertEqual(report.why(self.one(up=70.0, viewers=20), up_cap=100.0)[:2], ("bad", "net"))
        self.assertEqual(report.why(self.one())[:2], ("ok", "viewer"))
        self.assertEqual(report.why({**self.one(), "cap_fps": None})[:2], ("ok", "viewer"))   # 音楽・試験の配信(取り込みなし)

    def test_marks_use_the_line_written_when_pressed(self):
        p = perf(4, t0=1000.0)
        p[2]["drops"] = 6
        fs = report.analyze({"perf": p, "speedtest": self.ST, "marks": [1000.0 + 60 - 1, 5000.0]})
        marks = [f for f in fs if f["id"] == "mark"]
        self.assertEqual(len(marks), 2)
        self.assertIn("取り込んだ絵を 6 回", marks[0]["title"])
        self.assertEqual(marks[0]["level"], "bad")
        self.assertIn("記録がありません", marks[1]["title"])
        self.assertEqual(fs[0]["kind"], "spec")

    def test_mark_with_clean_records_points_to_viewers(self):
        fs = report.analyze({"perf": perf(4, t0=1000.0), "speedtest": self.ST, "marks": [1000.0]})
        mark = next(f for f in fs if f["id"] == "mark")
        self.assertIn("見る人", mark["title"])
        self.assertEqual(fs[0]["kind"], "viewer")

    def test_session_level_stutter_findings(self):
        fs = report.analyze({"perf": perf(enc_drop=40), "speedtest": self.ST})
        self.assertIn("enc_drop", ids(fs))
        fs = report.analyze({"perf": perf(cap=18.0), "speedtest": self.ST})
        self.assertIn("source_slow", ids(fs))
        fs = report.analyze({"perf": perf(enc_dup=90), "speedtest": self.ST})
        self.assertIn("enc_dup", ids(fs))

    def test_occasional_slowness_is_not_green(self):
        p = perf(6)
        p[3]["speed_min"] = 0.8
        ok = next(f for f in report.analyze({"perf": p, "speedtest": self.ST}) if f["id"] == "spec_ok")
        self.assertEqual(ok["level"], "warn")
        ok = next(f for f in report.analyze({"perf": perf(6), "speedtest": self.ST}) if f["id"] == "spec_ok")
        self.assertEqual(ok["level"], "ok")
        p = perf(1)
        p[0]["speed"] = 0.97                                            # 平均だけ遅い(最低は 0.96): 1 分で約 2 秒遅れる
        p[0]["speed_min"] = 0.96
        self.assertEqual(report.why(p[0])[:2], ("bad", "spec"))

    def test_encoder_busy_is_a_warning(self):
        p = perf(1)[0]
        p["gpu_enc"] = 100
        self.assertEqual(report.why(p)[:2], ("warn", "spec"))
        ps = perf(4)
        for q in ps:
            q["gpu_enc"] = 99
        self.assertIn("enc_busy", ids(report.analyze({"perf": ps, "speedtest": self.ST})))

    def test_marks_from_log(self):
        lines = ["2026-12-16 00:00:01,000 INFO vrcshare.engine: " + report.STUTTER_MARK, "2026-12-16 00:00:02,000 INFO x: ほか"]
        self.assertEqual(len(report.marks_from_log(lines)), 1)
        self.assertEqual(report.marks_from_log(lines, since=4e9), [])
        self.assertTrue(report.events_from_log(lines)[0].endswith("押しました"))


class EnginePerfTests(unittest.TestCase):
    """本体の、30 秒ごとの記録と、「カクついた」を押した瞬間の書き出し。"""

    def make(self):
        import threading
        import engine
        st = engine.Streamer.__new__(engine.Streamer)
        st._perf_lock, st._perf_sample_at, st._perf_acc, st._perf_last = threading.Lock(), -1e9, None, None
        st._sysload = mock.Mock(sample=lambda exclude_pids=(): {"cpu": 40, "gpu": 95, "gpu_enc": 30})
        st._stream_procs = lambda: [mock.Mock(pid=4321)]
        st._proxy = mock.Mock(sent_bytes=0, seg_reqs=0)
        st._wincap = mock.Mock(drops=0, frames=0)
        st.stats = {"drop_frames": "0", "dup_frames": "0"}
        s = engine.Settings.from_dict({"preset": "compat"}).effective()
        st._ffmpeg_ctx, st.settings, st.phase = ("ffmpeg", s, "h264_nvenc", None), s, "live"
        st._perf_view = lambda: {"cpu_pct": 4.0}
        st.logs = []
        st._log = st.logs.append
        st._instant_speed = lambda: 0.9
        return st

    def test_line_every_30_seconds_with_deltas(self):
        st = self.make()
        with mock.patch("engine.time.monotonic", side_effect=[0.0, 5.0, 31.0]):
            st._perf_tick(1.0)                                         # 始まり(基準を取るだけ)
            st._perf_tick(0.9)
            st._proxy.sent_bytes, st._proxy.seg_reqs = 31 * 3_400_000 // 8, 62
            st._wincap.frames, st._wincap.drops = 31 * 29, 2
            st.stats = {"drop_frames": "5", "dup_frames": "7"}
            st._perf_tick(0.8)
        lines = [l for l in st.logs if l.startswith("性能:")]
        self.assertEqual(len(lines), 1)
        p = report.parse_perf("2026-12-16 00:00:00,000 INFO e: " + lines[0])
        self.assertEqual((p["speed_min"], p["gpu"], p["viewers"], p["drops"], p["enc_drop"], p["enc_dup"]), (0.8, 95.0, 2, 2, 5, 7))
        self.assertAlmostEqual(p["up_mbps"], 3.4, places=1)
        self.assertAlmostEqual(p["cap_fps"], 29.0, places=1)
        self.assertEqual(st._perf_last, {"viewers": 2, "up_mbps": 3.4})

    def test_mark_flushes_now(self):
        st = self.make()
        with mock.patch("engine.time.monotonic", side_effect=[0.0, 4.0]):
            st._perf_tick(1.0)
            self.assertTrue(st.mark_stutter())
        self.assertEqual(st.logs[0], report.STUTTER_MARK)
        self.assertTrue(st.logs[1].startswith("性能:"))
        st.phase = "idle"
        self.assertFalse(st.mark_stutter())


class RollbackTests(unittest.TestCase):
    """配信を始められなかったとき、更新した ffmpeg を「使わない」にするのは、ffmpeg 自体が圧縮できないときだけ。"""

    def test_screen_problems_never_roll_back(self):
        import engine
        never = mock.Mock(side_effect=AssertionError("試さない"))
        self.assertFalse(engine.should_roll_back_ffmpeg("画面を取り込めません", "ff", "h264_nvenc", never))
        self.assertFalse(engine.should_roll_back_ffmpeg("ウィンドウが見つかりません", "ff", "h264_nvenc", never))

    def test_rolls_back_only_when_ffmpeg_cannot_encode(self):
        import engine
        msg = "映像を作れましたが、配信サーバーに届きませんでした。エンコーダとの相性かもしれません。"
        self.assertFalse(engine.should_roll_back_ffmpeg(msg, "ff", "h264_nvenc", lambda f, e: True))    # 圧縮はできる: ほかの原因(画面のロックなど)
        self.assertTrue(engine.should_roll_back_ffmpeg(msg, "ff", "h264_nvenc", lambda f, e: False))

    def test_missing_monitor_is_reported_plainly(self):
        import engine
        st = engine.Streamer.__new__(engine.Streamer)
        st.warnings = {}
        s = engine.Settings.from_dict({"source": "monitor", "monitor_index": 2}).effective()
        with mock.patch("engine.monitor_size", side_effect=RuntimeError("その画面は、見つかりません(取り込めません)")):
            with self.assertRaises(RuntimeError) as cm:
                st._start_switchable_monitor("ff", s)
        self.assertIn("ディスプレイ 3", str(cm.exception))
        self.assertNotIn("部品", str(cm.exception))


class RenderTests(unittest.TestCase):
    def facts(self):
        return {"created": "2026-12-16 00:00", "version": "9.9.9",
                "system": {"os": "Windows 11 24H2 (ビルド 26100)", "cpu": "AMD Ryzen 7 5800X 8-Core Processor", "threads": 16,
                           "ram_gb": 32, "power": "デスクトップ(電池なし)",
                           "gpus": [{"name": "NVIDIA GeForce RTX 3060", "driver": "32.0.15.1", "vram_gb": 12}]},
                "speedtest": {"ok": True, "up_mbps": 350.0, "rtt_ms": 12}, "perf": perf(speed=0.8, gpu=99),
                "settings_line": "配信の元: 画面 / 画質: 自動", "events": ["00:00:01 エンコーダ: h264_nvenc"]}

    def test_text_has_everything_needed(self):
        f = self.facts()
        text = report.render(f, report.analyze(f))
        for want in ("見立て: PC の性能", "RTX 3060", "5800X", "上り 350.0 Mbps", "配信中の記録", "エンコーダ: h264_nvenc", "9.9.9"):
            self.assertIn(want, text)

    def test_issue_link_is_short_and_prefilled(self):
        f = self.facts()
        f["settings_line"] = "あ" * 3000                               # 長すぎる行は、入れない
        url = report.issue_url(f, report.analyze(f))
        self.assertTrue(url.startswith(report.ISSUES_URL + "?"))
        self.assertLessEqual(len(url), 6000)
        q = urllib.parse.parse_qs(url.split("?", 1)[1])
        self.assertIn("PC の性能", q["title"][0])
        self.assertIn("ファイル", q["body"][0])
        self.assertNotIn("あああ", q["body"][0])


class SystemTests(unittest.TestCase):
    def test_system_info_and_load_do_not_fail(self):
        si = report.system_info()
        self.assertIn("Windows", si["os"])
        self.assertGreater(si["threads"], 0)
        load = report.SystemLoad().sample()
        self.assertEqual(set(load), {"cpu", "gpu", "gpu_enc"})


class ServerReportTests(unittest.TestCase):
    def setUp(self):
        from test_server import ServerTestBase                         # noqa: WPS433
        self.base = ServerTestBase("run")
        self.base.setUp()
        import paths
        d = paths.log_dir()
        rows = [f"2026-12-16 00:00:{i:02d},000 INFO vrcshare.engine: " + report.format_perf(p) for i, p in enumerate(perf(4, speed=0.8, gpu=99))]
        rows.append("2026-12-16 00:01:00,000 INFO vrcshare.engine: 選んだフォルダ C:\\Users\\Someone\\Videos")
        (d / "app.log").write_text("\n".join(rows) + "\n", encoding="utf-8")

    def tearDown(self):
        self.base.tearDown()

    def test_stutter_only_while_live(self):
        st, d, _, _ = self.base.req("POST", "/api/stutter", body={})
        self.assertEqual(st, 409)
        self.base.streamer.phase = "live"
        st, d, _, _ = self.base.req("POST", "/api/stutter", body={})
        self.assertEqual(st, 200)
        self.assertIn("診断レポート", d["msg"])

    def test_report_save_and_github(self):
        import server
        st, d, _, _ = self.base.req("POST", "/api/report/github", body={})
        self.assertEqual(st, 409)                                       # まだ作っていない
        st, d, _, _ = self.base.req("POST", "/api/report", body={"bench": False})
        self.assertEqual(st, 200)
        self.assertEqual(d["findings"][0]["kind"], "spec")
        self.assertNotIn("Someone", d["text"])
        home = Path(self.base.tmp.name)
        (home / "Downloads").mkdir()
        with mock.patch.object(server.os, "startfile", create=True) as sf, mock.patch.object(server.Path, "home", return_value=home):
            st, d, _, _ = self.base.req("POST", "/api/report/save", body={})
            self.assertEqual(st, 200)
            saved = list((home / "Downloads").glob("VRChat画面配信_診断_*.txt"))
            self.assertEqual(len(saved), 1)
            self.assertIn("見立て", saved[0].read_text(encoding="utf-8-sig"))
            st, d, _, _ = self.base.req("POST", "/api/report/github", body={})
            self.assertEqual(st, 200)
            self.assertTrue(sf.call_args[0][0].startswith(report.ISSUES_URL + "?"))


if __name__ == "__main__":
    unittest.main()
