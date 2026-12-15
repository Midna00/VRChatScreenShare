"""回線テスト(speedtest.py)の単体テスト + 敵対的テスト。実際のネットワークは使わない(実機は、手で speedtest.run() を呼ぶ)。"""
import math
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import speedtest  # noqa: E402


class MeasureTests(unittest.TestCase):
    def test_upload_speed_is_computed_from_own_timing_only(self):
        # 1 回 1 MB の送信に、0.02 秒かかる偽の通信。2 本で、約 2 MB / 0.02 秒 = 約 800 Mbps
        def post(url, data):
            time.sleep(0.02)
        up, sent = speedtest.measure_upload(post, seconds=0.4, workers=2, chunk=1_000_000)
        self.assertIsNotNone(up)
        self.assertGreater(sent, 2_000_000)
        self.assertTrue(200 < up < 1200, up)

    def test_byte_cap_stops_the_test(self):
        calls = []

        def post(url, data):
            calls.append(len(data))
        up, sent = speedtest.measure_upload(post, seconds=5, max_bytes=5_000_000, workers=2, chunk=1_000_000)
        self.assertLessEqual(sent, 5_000_000 + 2_000_000)                    # 上限を、大きく超えない
        self.assertLessEqual(sum(calls), 7_000_000)

    def test_failures_are_not_counted_and_give_up(self):
        def post(url, data):
            raise OSError("down")
        up, sent = speedtest.measure_upload(post, seconds=1, workers=2, chunk=1000)
        self.assertIsNone(up)
        self.assertEqual(sent, 0)

    def test_too_little_data_is_not_a_result(self):
        n = [0]

        def post(url, data):
            n[0] += 1
            if n[0] > 1:
                raise OSError("down")
        up, sent = speedtest.measure_upload(post, seconds=1, workers=1, chunk=1000)
        self.assertIsNone(up)

    def test_cancel_stops_quickly(self):
        cancel = threading.Event()
        t0 = time.time()
        threading.Timer(0.1, cancel.set).start()
        speedtest.measure_upload(lambda u, d: time.sleep(0.02), cancel=cancel, seconds=30, workers=2, chunk=1000)
        self.assertLess(time.time() - t0, 2.0)

    def test_hostile_server_responses_are_irrelevant(self):
        # 相手が何を返しても(例外・巨大・遅い)、使うのは、自分の測った時間だけ。例外は、失敗として扱う
        for exc in (TimeoutError(), ConnectionResetError(), ValueError("x"), RuntimeError("y")):
            def post(url, data, exc=exc):
                raise exc
            up, _ = speedtest.measure_upload(post, seconds=0.3, workers=1, chunk=1000)
            self.assertIsNone(up)

    def test_rtt_median_skips_the_first_connection_and_survives_errors(self):
        seq = iter([0.5, 0.05, 0.06, 0.07, 0.9])
        clock = [0.0]

        def now():
            return clock[0]

        def get(url):
            clock[0] += next(seq)
        r = speedtest.measure_rtt(get, n=5, now=now)
        self.assertTrue(55 <= r <= 70, r)

        def bad(url):
            raise OSError()
        self.assertIsNone(speedtest.measure_rtt(bad))

    def test_run_reports_clear_errors(self):
        def bad(url, *a):
            raise OSError("offline")
        r = speedtest.run(post=bad, get=bad)
        self.assertFalse(r["ok"])
        self.assertIn("接続できません", r["error"])
        ok_get = lambda url: None  # noqa: E731
        r2 = speedtest.run(post=bad, get=ok_get)
        self.assertFalse(r2["ok"])
        self.assertIn("測れませんでした", r2["error"])
        c = threading.Event()
        c.set()
        r3 = speedtest.run(cancel=c, post=lambda u, d: time.sleep(0.01), get=ok_get)
        self.assertFalse(r3["ok"])

    def test_constants_keep_traffic_small(self):
        self.assertLessEqual(speedtest.MAX_BYTES, 60_000_000)
        self.assertLessEqual(speedtest.MAX_SECONDS, 6.0)
        self.assertTrue(speedtest.UP_URL.startswith("https://speed.cloudflare.com/"))   # 固定の https の窓口だけ


class RecommendTests(unittest.TestCase):
    def test_ladder_matches_the_real_presets(self):
        for key, _label, kbps in speedtest.LADDER:
            self.assertEqual(engine.PRESETS[key]["bitrate_kbps"], kbps, key)

    def test_basic_choices(self):
        self.assertEqual(speedtest.recommend(100)["preset"], "recommended")   # S5: 「高画質」は VRChat で未確認なので、勧めない
        self.assertEqual(speedtest.recommend(25)["preset"], "recommended")
        self.assertNotIn("quality", [k for k, _l, _b in speedtest.LADDER])
        self.assertEqual(speedtest.recommend(8)["preset"], "compat")
        r = speedtest.recommend(2)
        self.assertEqual(r["preset"], "compat")
        self.assertEqual(r["level"], "bad")
        self.assertIn("足りません", r["message"])

    def test_more_outputs_need_more_upload(self):
        base = speedtest.recommend(15)["preset"]
        heavy = speedtest.recommend(15, rtsp_tunnel=True, topaz=True)["preset"]
        order = [k for k, _l, _b in speedtest.LADDER]
        self.assertGreaterEqual(order.index(heavy), order.index(base))            # 重い設定では、画質は、同じか、下がる
        self.assertNotEqual(base, heavy)

    def test_never_recommends_more_than_the_line_can_carry(self):
        for up in (1, 2, 3, 5, 8, 10, 15, 20, 27, 28, 30, 50, 80, 120):
            for flags in ({}, {"rtsp_tunnel": True}, {"topaz": True}, {"topaz": True, "rtsp_tunnel": True}):
                r = speedtest.recommend(up, **flags)
                if r["level"] != "bad":
                    self.assertLessEqual(r["need_mbps"], r["usable_mbps"] + 0.05, (up, flags, r))

    def test_monotonic_in_upload_speed(self):
        order = [k for k, _l, _b in speedtest.LADDER]
        prev = len(order)
        for up in range(1, 120):
            idx = order.index(speedtest.recommend(up)["preset"])
            self.assertLessEqual(idx, prev)                                       # 速いほど、同じか、良いプリセット
            prev = idx

    def test_local_only_ignores_upload(self):
        r = speedtest.recommend(0.1, tunnel=False)
        self.assertEqual(r["preset"], "recommended")
        self.assertIn("関係ありません", r["message"])

    def test_weird_numbers_do_not_crash(self):
        for v in (0, -5, float("inf"), 1e12, 1e-9):
            r = speedtest.recommend(v)
            self.assertIn(r["preset"], ("quality", "recommended", "compat"))
        r = speedtest.recommend(float("nan"))
        self.assertEqual(r["level"], "bad")
        self.assertFalse(math.isnan(r["need_mbps"]))

    def test_slow_round_trip_is_mentioned(self):
        self.assertIn("往復", speedtest.recommend(30, rtt_ms=400)["message"])
        self.assertNotIn("往復", speedtest.recommend(30, rtt_ms=40)["message"])


if __name__ == "__main__":
    unittest.main()
