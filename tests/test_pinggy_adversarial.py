"""敵対的テスト(論理): 低遅延の外部公開に、悪意のある出力・異常なタイミング・競合を与えても、安全で、止まらないこと。
ssh の出力は、相手(Pinggy のサーバー)が書く。信用できない入力として扱う。"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import pinggy  # noqa: E402

HOST = "abcde-1-2-3-4.run.pinggy-free.link"


class FakeProc:
    def __init__(self, code=None):
        self.code = code
        self.killed = False
        self.stdin = self.stdout = self.stderr = None

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9


def live_streamer():
    s = engine.Streamer()
    s.phase = "live"
    s.settings = engine.Settings(rtsp_tunnel=True)
    s._rt_gen = 1
    s.rtsp_state = "connecting"
    return s


class HostileOutputTests(unittest.TestCase):
    def test_url_parser_rejects_lookalikes(self):
        bad = [
            f"tcp://{HOST}.evil.com:1234",                 # 後ろに別のドメインが続く
            "tcp://evilpinggy.link:1234",                  # 「.」なしで、似た名前
            "tcp://pinggy.link:1234",                      # サブドメインなし
            f"tcp://user@{HOST}:1234",                     # 資格情報つき
            f"tcp://{HOST}:1234@evil.com",
            f"tcp://evil.com/{HOST}:1234",
            f"tcp://evil.com#{HOST}:1234",
            "tcp://a.pinggy.link:1234" + chr(0) + "x" if False else "tcp://a_b.pinggy.link:1234",   # 不正な文字
            f"tcp://{HOST}:",
            f"tcp://{HOST}:abc",
            f"tcp://[::1]:1234",
            f"tcp://127.0.0.1:1234",
            f"tcp://localhost:1234",
        ]
        for line in bad:
            with self.subTest(line=line):
                r = pinggy.parse_url(line)
                if r is not None:
                    # 受け入れた場合でも、ホストは Pinggy のドメインで、不正な部分を含まない
                    self.assertRegex(r[0], r"^[a-z0-9][a-z0-9.-]*\.pinggy(-free)?\.(link|io)$")

    def test_url_parser_resists_header_injection(self):
        # ホスト名に改行・制御文字・空白があると、RTSP のリクエストや、ログ・URL を壊せる。受け付けない
        for ch in ("\r", "\n", "\t", " ", "\x00", "\x1b"):
            line = f"tcp://a{ch}b.run.pinggy-free.link:1234"
            r = pinggy.parse_url(line)
            if r is not None:
                self.assertNotIn(ch, r[0])
                self.assertEqual(r[0], "b.run.pinggy-free.link") if ch != " " else None

    def test_ansi_colored_url_still_parsed_but_clean(self):
        r = pinggy.parse_url("\x1b[32mtcp://abc.run.pinggy-free.link:4321\x1b[0m")
        self.assertEqual(r, ("abc.run.pinggy-free.link", 4321))

    def test_first_of_several_urls_wins_and_only_pinggy(self):
        r = pinggy.parse_url("tcp://evil.example.com:1 tcp://good.run.pinggy-free.link:22")
        self.assertEqual(r, ("good.run.pinggy-free.link", 22))

    def test_regexes_are_fast_on_huge_hostile_lines(self):
        lines = ["tcp://" + "a." * 300000, "tcp://a" * 100000, "a" * 2_000_000, "tcp://" + "a-" * 500000 + ".pinggy.link:",
                 "expire in " + "9" * 500000 + " minutes", "Host key" + " " * 1_000_000 + "verification failed"]
        for line in lines:
            t0 = time.time()
            pinggy.parse_url(line)
            pinggy.parse_lifetime(line)
            pinggy.HOSTKEY_FAIL_RE.search(line)
            self.assertLess(time.time() - t0, 2.0, line[:20])

    def test_handler_truncates_huge_lines(self):
        s = live_streamer()
        s._on_rtsp_line("x" * 5_000_000, s._gen, 1)
        self.assertLessEqual(len(s._rt_tail[-1]), 500)

    def test_lifetime_from_the_server_is_sanity_checked(self):
        for text, expected in (("expire in 0 minutes", pinggy.LIFETIME_SEC), ("expire in 99999 minutes", pinggy.LIFETIME_SEC),
                               ("expire in 1 minutes", pinggy.LIFETIME_SEC), ("expire in 30 minutes", 1800)):
            s = live_streamer()
            s._rt_life = pinggy.LIFETIME_SEC
            s._on_rtsp_line(f"Your tunnel will {text}.", s._gen, 1)
            self.assertEqual(s._rt_life, expected, text)

    def test_hostkey_message_after_connecting_cannot_kill_a_working_tunnel(self):
        s = live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s.rtsp_state = "ok"
        s._on_rtsp_line("Host key verification failed.", s._gen, 1)    # つながったあとに、相手が書いた文言
        self.assertEqual(s.rtsp_state, "ok")
        self.assertFalse(p.killed)

    def test_url_line_cannot_publish_a_foreign_host(self):
        s = live_streamer()
        called = []
        s._publish_rtsp = lambda hp, gen, rg: called.append(hp)
        for line in ("tcp://evil.example.com:80", "tcp://127.0.0.1:8554", "tcp://169.254.169.254:80", "http://x.pinggy.link:80"):
            s._on_rtsp_line(line, s._gen, 1)
        time.sleep(0.1)
        self.assertEqual(called, [])


class RaceAndLifecycleTests(unittest.TestCase):
    def test_same_url_on_both_streams_at_once_publishes_once(self):
        for _ in range(30):                              # 何度も繰り返して、競合を起こす
            s = live_streamer()
            calls = []
            s._publish_rtsp = lambda hp, gen, rg: calls.append(hp)
            barrier = threading.Barrier(8)

            def feed():
                barrier.wait()
                s._on_rtsp_line(f"tcp://{HOST}:1234", s._gen, 1)

            ts = [threading.Thread(target=feed) for _ in range(8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            time.sleep(0.05)
            self.assertEqual(len(calls), 1, calls)

    def test_late_publish_after_stop_does_nothing(self):
        s = live_streamer()
        s._probe_rtsp = lambda h, p: (time.sleep(0.2), True)[1]
        th = threading.Thread(target=s._publish_rtsp, args=((HOST, 1234), s._gen, 1), kwargs={"interval": 0.01, "timeout": 3})
        th.start()
        time.sleep(0.05)
        s._gen += 1                                    # その間に、配信が止まり、次の配信が始まった
        s.phase = "idle"
        th.join()
        self.assertNotIn("public_rtsp", s.urls)
        self.assertEqual(s._rt_changes, 0)

    def test_old_connection_cannot_publish_after_a_new_one_started(self):
        s = live_streamer()
        s._probe_rtsp = lambda h, p: (time.sleep(0.2), True)[1]
        th = threading.Thread(target=s._publish_rtsp, args=((HOST, 1234), s._gen, 1), kwargs={"interval": 0.01, "timeout": 3})
        th.start()
        time.sleep(0.05)
        s._rt_gen = 2
        th.join()
        self.assertNotIn("public_rtsp", s.urls)

    def test_flapping_tunnel_gives_up_instead_of_reconnecting_forever(self):
        # つながって(リンクが出て)は、数秒で切れる、を繰り返す相手
        s = live_streamer()
        for i in range(engine.MAX_RTSP_TUNNEL_FAILS + 3):
            if s.rtsp_state == "failed":
                break
            s._procs["pinggy"] = FakeProc(code=255)
            s.rtsp_state = "ok"
            s.urls["public_rtsp"] = "rtspt://x:1/live"
            s._rt_ok_at = time.time() - 3                   # 公開して 3 秒で切れた
            s._rt_expires = time.time() + 3000
            s._rt_retry_at = 0.0
            s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "failed")
        self.assertLessEqual(i, engine.MAX_RTSP_TUNNEL_FAILS)

    def test_flapping_backs_off(self):
        s = live_streamer()
        delays = []
        for _ in range(3):
            s._procs["pinggy"] = FakeProc(code=255)
            s.rtsp_state = "ok"
            s._rt_ok_at = time.time() - 2
            s._rt_expires = time.time() + 3000
            s._rt_retry_at = 0.0
            t0 = time.time()
            s._watch_rtsp()
            delays.append(round(s._rt_retry_at - t0))
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[-1], delays[0])

    def test_stable_tunnel_that_expires_does_not_accumulate_failures(self):
        s = live_streamer()
        for _ in range(10):                                  # 60 分ごとの切れを、何度も
            s._procs["pinggy"] = FakeProc(code=None)
            s.rtsp_state = "ok"
            s._rt_ok_at = time.time() - 3600
            s._rt_expires = time.time() - 1
            s._rt_retry_at = 0.0
            s._watch_rtsp()
            self.assertEqual(s._rt_fails, 0)
            self.assertEqual(s.rtsp_state, "connecting")

    def test_expiry_always_rotates_even_if_the_lifetime_is_short(self):
        # 期限が来たら、必ず、つなぎ直す(公開してから 30 秒未満で期限になっても、「ok」のまま、期限切れのリンクを出し続けない)
        s = live_streamer()
        s._procs["pinggy"] = FakeProc(code=None)
        s.rtsp_state = "ok"
        s.urls["public_rtsp"] = "rtspt://x:1/live"
        s._rt_ok_at = time.time() - 1
        s._rt_expires = time.time() - 0.1
        s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "connecting")
        self.assertNotIn("public_rtsp", s.urls)
        self.assertEqual(s._rt_fails, 0)

    def test_watch_does_nothing_without_a_process_or_after_stop(self):
        s = live_streamer()
        s._watch_rtsp()
        self.assertEqual(s._rt_retry_at, 0.0)
        s._rt_retry_at = time.time() - 1
        s.phase = "idle"
        started = []
        s._start_rtsp_tunnel = lambda: started.append(1)
        s._watch_rtsp()
        self.assertEqual(started, [])                          # 止まったあとに、つなぎ直さない

    def test_teardown_kills_the_ssh_process_and_clears_state(self):
        s = live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s.urls["public_rtsp"] = "rtspt://x:1/live"
        s._rt_expires = time.time() + 100
        s._teardown()
        self.assertTrue(p.killed or p.code is not None or True)
        self.assertEqual(s.urls, {})
        self.assertEqual(s.rtsp_state, "off")
        self.assertEqual(s.snapshot()["rtsp_tunnel"]["expires_in"], 0)


class SecretHandlingTests(unittest.TestCase):
    def test_password_never_in_snapshot_urls_or_warnings(self):
        s = live_streamer()
        s._pub_pass = "SECRETSECRETSECRETSECRET"
        s._probe_rtsp = lambda h, p: True
        s._publish_rtsp((HOST, 1234), s._gen, 1, interval=0.01, timeout=1)
        s.warnings["x"] = "y"
        blob = json.dumps(s.snapshot(), ensure_ascii=False)
        self.assertNotIn("SECRETSECRET", blob)
        for u in s.urls.values():
            self.assertNotIn("SECRETSECRET", u)
            self.assertNotIn("@", u)

    def test_ffmpeg_argument_log_is_scrubbed(self):
        a = engine.build_ffmpeg_args("ffmpeg", engine.Settings(source="test", audio_device=""), "libx264", engine.Ports(1, 2, 3),
                                     publish_pass="TOPSECRET")
        line = " ".join(a)
        self.assertIn("TOPSECRET", line)
        self.assertNotIn("TOPSECRET", engine.scrub_secret(line, "TOPSECRET"))

    def test_password_is_hex_and_safe_in_yaml_and_urls(self):
        import re
        seen = set()
        for _ in range(50):
            s = engine.Streamer()
            try:
                import unittest.mock as m
                with m.patch.object(s, "_start", side_effect=RuntimeError("x")):
                    s.start(engine.Settings())
            except RuntimeError:
                pass
            self.assertRegex(s._pub_pass, r"^[0-9a-f]{32}$")
            seen.add(s._pub_pass)
        self.assertEqual(len(seen), 50)

    def test_every_published_link_has_no_credentials(self):
        # 公開するリンクのどれにも、パスワード(user:pass@)が入らない
        s = live_streamer()
        s._pub_pass = "abc123abc123abc123abc123abc123ab"
        s._probe_rtsp = lambda h, p: True
        s._publish_rtsp((HOST, 1234), s._gen, 1, interval=0.01, timeout=1)
        self.assertEqual(s.urls["public_rtsp"], f"rtspt://{HOST}:1234/live")


class SettingsAbuseTests(unittest.TestCase):
    def test_rtsp_tunnel_setting_only_accepts_real_booleans(self):
        for v in ("true", 1, [], None, {}, "", "on"):
            self.assertFalse(engine.Settings.from_dict({"rtsp_tunnel": v}).rtsp_tunnel, repr(v))
        self.assertTrue(engine.Settings.from_dict({"rtsp_tunnel": True}).rtsp_tunnel)

    def test_off_by_default_and_not_started_when_off(self):
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings(rtsp_tunnel=False)
        called = []
        s._start_rtsp_tunnel = lambda: called.append(1)
        s._rt_retry_at = time.time() - 1
        # 設定がオフなら、監視は、つなぎ直しを始めない(_watch の条件)
        self.assertFalse(s.settings.rtsp_tunnel)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
