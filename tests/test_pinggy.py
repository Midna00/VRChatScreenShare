"""低遅延の外部公開(Pinggy の無料トンネル越しの RTSP)の単体テスト。実際のネットワークは使わない(実機は tests/pinggy_real.py)。"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import pinggy  # noqa: E402

HOST = "uqggm-2404-7a84-560-800-7d9f-4592-fcd9-4c45.run.pinggy-free.link"
URL_LINE = f"tcp://{HOST}:39043"


class PinggyModuleTests(unittest.TestCase):
    def test_pinned_key_matches_the_published_fingerprint(self):
        # 公式サイトに載っている指紋(2026-11 に、実際の接続で確かめた値)と、固定した鍵が、一致する
        self.assertEqual(pinggy.key_fingerprint(), "SHA256:nFd5rfJMGuZXvfeRzJ/BtT3TfksAxTWMajcrHRcI7AM")
        self.assertEqual(pinggy.FINGERPRINT, pinggy.key_fingerprint())

    def test_parse_url(self):
        self.assertEqual(pinggy.parse_url(URL_LINE), (HOST, 39043))
        self.assertEqual(pinggy.parse_url("  " + URL_LINE.upper()), (HOST, 39043))   # 大文字でも、小文字にそろえる
        self.assertEqual(pinggy.rtsp_url(HOST, 39043, "live"), f"rtspt://{HOST}:39043/live")

    def test_parse_url_accepts_only_pinggy_hosts(self):
        for bad in ("tcp://evil.example.com:39043", "tcp://x.pinggy-free.link.evil.com:1234", "http://a.pinggy.link:80",
                    "tcp://a.pinggy.link:99999999", "tcp://a.pinggy.link", "rtsp://a.run.pinggy-free.link:1234", "hello"):
            self.assertIsNone(pinggy.parse_url(bad), bad)
        self.assertIsNone(pinggy.parse_url("tcp://a.run.pinggy-free.link:0"))

    def test_parse_lifetime(self):
        self.assertEqual(pinggy.parse_lifetime("You are not authenticated. Your tunnel will expire in 60 minutes. Upgrade"), 3600)
        self.assertEqual(pinggy.parse_lifetime("Your tunnel will expire in 1 minute"), 60)
        self.assertIsNone(pinggy.parse_lifetime("hello"))

    def test_command_is_strict_and_ignores_user_config(self):
        kh = Path("C:/tmp/kh")
        a = pinggy.build_command("ssh.exe", kh, 8554)
        j = " ".join(a)
        self.assertEqual(a[0], "ssh.exe")
        self.assertEqual(a[a.index("-F") + 1].upper() if os.name == "nt" else a[a.index("-F") + 1], "NUL" if os.name == "nt" else "/dev/null")
        self.assertIn("StrictHostKeyChecking=yes", j)
        self.assertIn('UserKnownHostsFile="C:/tmp/kh"', j)
        self.assertIn('GlobalKnownHostsFile="C:/tmp/kh"', j)     # ほかの known_hosts を、見ない
        self.assertIn("PubkeyAuthentication=no", j)
        self.assertIn("ExitOnForwardFailure=yes", j)
        self.assertEqual(a[a.index("-R") + 1], "0:127.0.0.1:8554")   # この PC の中の RTSP だけを、公開する
        self.assertEqual(a[-1], "tcp@free.pinggy.io")
        self.assertNotIn("StrictHostKeyChecking=no", j)
        self.assertNotIn("-i ", j)                          # 秘密鍵は、使わない

    def test_support_files(self):
        with tempfile.TemporaryDirectory() as d:
            kh, ask = pinggy.write_support_files(Path(d))
            line = kh.read_text(encoding="ascii").strip().split()
            self.assertEqual(line, [f"[{pinggy.HOST}]:{pinggy.PORT}", "ssh-rsa", pinggy.KEY_B64])   # 固定した鍵「だけ」
            self.assertTrue(ask.exists())
            env = pinggy.build_env(ask)
            self.assertEqual(env["SSH_ASKPASS"], str(ask))
            self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
            self.assertIn("PATH", {k.upper() for k in env})   # もとの環境を引き継ぐ(ssh が動くため)

    def test_find_ssh(self):
        with mock.patch.object(pinggy.Path, "exists", return_value=False), mock.patch.object(pinggy.shutil, "which", return_value=None):
            self.assertIsNone(pinggy.find_ssh())
        with mock.patch.object(pinggy.Path, "exists", return_value=False), mock.patch.object(pinggy.shutil, "which", return_value="X:/ssh"):
            self.assertEqual(pinggy.find_ssh(), "X:/ssh")

    def test_hostkey_failure_lines(self):
        for line in ("Host key verification failed.", "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"):
            self.assertTrue(pinggy.HOSTKEY_FAIL_RE.search(line), line)
        self.assertIsNone(pinggy.HOSTKEY_FAIL_RE.search("Permission denied"))


class PublishPasswordTests(unittest.TestCase):
    """トンネルを通ってきた接続は、MediaMTX には 127.0.0.1 から来たように見える。配信(publish)は、パスワードが無いと受け付けない。"""

    def test_config_requires_password_for_publish(self):
        cfg = engine.mediamtx_config(False, 0.5, engine.Ports(), "s3cret")
        self.assertIn("user: pub", cfg)
        self.assertIn('pass: "s3cret"', cfg)
        self.assertEqual(cfg.count("action: publish"), 1)
        # 「誰でも(any)」に許される操作は、視聴だけ
        any_blocks = [b for b in cfg.split("- user:")[1:] if b.strip().startswith("any")]
        self.assertEqual(len(any_blocks), 1)
        self.assertIn("action: read", any_blocks[0])
        self.assertNotIn("publish", any_blocks[0])

    def test_config_without_password_keeps_the_old_rule(self):
        cfg = engine.mediamtx_config(False, 0.5, engine.Ports())
        self.assertNotIn("user: pub", cfg)
        self.assertEqual(cfg.count("action: publish"), 1)

    def test_ffmpeg_publishes_with_the_password(self):
        a = engine.build_ffmpeg_args("ffmpeg", engine.Settings(source="test", audio_device=""), "libx264", engine.Ports(9001, 9002, 9003),
                                     publish_pass="s3cret")
        self.assertEqual(a[-1], "rtsp://pub:s3cret@127.0.0.1:9001/live")
        b = engine.build_ffmpeg_args("ffmpeg", engine.Settings(source="test", audio_device=""), "libx264", engine.Ports(9001, 9002, 9003))
        self.assertEqual(b[-1], "rtsp://127.0.0.1:9001/live")

    def test_scrub_secret(self):
        self.assertEqual(engine.scrub_secret("rtsp://pub:abc123@127.0.0.1/live", "abc123"), "rtsp://pub:***@127.0.0.1/live")
        self.assertEqual(engine.scrub_secret("x", ""), "x")

    def test_each_session_gets_a_new_random_password(self):
        seen = set()
        for _ in range(3):
            s = engine.Streamer()
            with mock.patch.object(s, "_start", side_effect=RuntimeError("stop")):
                try:
                    s.start(engine.Settings())
                except RuntimeError:
                    pass
            self.assertGreaterEqual(len(s._pub_pass), 32)
            seen.add(s._pub_pass)
        self.assertEqual(len(seen), 3)


class RtspTunnelTests(unittest.TestCase):
    def make(self):
        s = engine.Streamer()
        s.phase = "live"
        s.settings = engine.Settings(rtsp_tunnel=True)
        s.rtsp_state = "connecting"                  # 実際の流れでは、起動した直後は、この状態
        return s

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

    def test_default_is_off_and_it_is_a_setting(self):
        self.assertFalse(engine.Settings().rtsp_tunnel)
        self.assertTrue(engine.Settings.from_dict({"rtsp_tunnel": True}).rtsp_tunnel)
        self.assertFalse(engine.Settings.from_dict({"rtsp_tunnel": "yes"}).rtsp_tunnel)     # 真偽以外は、既定値(オフ)

    def test_url_line_publishes_after_it_is_reachable(self):
        s = self.make()
        s._rt_gen = 1
        s._probe_rtsp = lambda h, p: True
        s._on_rtsp_line("You are not authenticated. Your tunnel will expire in 30 minutes.", s._gen, 1)
        s._on_rtsp_line(URL_LINE, s._gen, 1)
        for _ in range(100):
            if "public_rtsp" in s.urls:
                break
            time.sleep(0.02)
        self.assertEqual(s.urls["public_rtsp"], f"rtspt://{HOST}:39043/live")
        self.assertEqual(s.rtsp_state, "ok")
        self.assertEqual(s._rt_changes, 1)
        self.assertNotIn("rtsp_url_changed", s.warnings)           # 最初のリンクは、「変わった」ではない
        left = s.snapshot()["rtsp_tunnel"]["expires_in"]
        self.assertTrue(1700 < left <= 1800, left)                 # 出力に書かれた「30 分」を使う

    def test_url_line_is_published_only_once(self):
        s = self.make()
        s._rt_gen = 1
        calls = []
        s._publish_rtsp = lambda hp, gen, rg: calls.append(hp)
        s._on_rtsp_line(URL_LINE, s._gen, 1)
        s._on_rtsp_line(URL_LINE, s._gen, 1)
        time.sleep(0.1)
        self.assertEqual(calls, [(HOST, 39043)])

    def test_waits_until_reachable_and_gives_up(self):
        s = self.make()
        s._rt_gen = 1
        results = iter([False, False, True])
        s._probe_rtsp = lambda h, p: next(results)
        s._publish_rtsp((HOST, 1234), s._gen, 1, interval=0.01, timeout=5)
        self.assertIn("public_rtsp", s.urls)
        s2 = self.make()
        s2._rt_gen = 1
        s2._probe_rtsp = lambda h, p: False
        s2._publish_rtsp((HOST, 1234), s2._gen, 1, interval=0.01, timeout=0.1)
        self.assertNotIn("public_rtsp", s2.urls)

    def test_stale_connection_output_is_ignored(self):
        s = self.make()
        s._rt_gen = 2
        calls = []
        s._publish_rtsp = lambda hp, gen, rg: calls.append(hp)
        s._on_rtsp_line(URL_LINE, s._gen, 1)                       # 古い接続の出力
        s._on_rtsp_line(URL_LINE, s._gen + 1, 2)                   # 古い配信の出力
        time.sleep(0.1)
        self.assertEqual(calls, [])

    def test_changed_link_is_announced(self):
        s = self.make()
        s._rt_gen = 1
        s._rt_published_once = True
        s._probe_rtsp = lambda h, p: True
        s._publish_rtsp((HOST, 1234), s._gen, 1, interval=0.01, timeout=1)
        self.assertIn("rtsp_url_changed", s.warnings)

    def test_wrong_host_key_stops_without_retrying(self):
        s = self.make()
        s._rt_gen = 1
        p = self.FakeProc()
        s._procs["pinggy"] = p
        s.rtsp_state = "connecting"
        s._on_rtsp_line("Host key verification failed.", s._gen, 1)
        self.assertEqual(s.rtsp_state, "failed")
        self.assertTrue(p.killed)
        self.assertIn("鍵", s.warnings["rtsp_tunnel"])
        s._watch_rtsp()                                            # 以後、つなぎ直さない
        self.assertEqual(s._rt_retry_at, 0.0)
        self.assertNotIn("pinggy", s._procs)

    def test_hourly_expiry_reconnects_and_resets_failures(self):
        s = self.make()
        s._procs["pinggy"] = self.FakeProc()
        s.rtsp_state = "ok"
        s.urls["public_rtsp"] = "rtspt://x:1/live"
        s._rt_expires = time.time() - 1                            # 60 分が過ぎた
        s._rt_fails = 3
        s._watch_rtsp()
        self.assertNotIn("public_rtsp", s.urls)                    # 古いリンクは、すぐに隠す
        self.assertEqual(s.rtsp_state, "connecting")
        self.assertEqual(s._rt_fails, 0)                           # 60 分ごとの切れは、失敗に数えない
        self.assertGreater(s._rt_retry_at, 0)
        self.assertNotIn("pinggy", s._procs)
        started = []
        s._start_rtsp_tunnel = lambda: started.append(1)
        s._rt_retry_at = time.time() - 1
        s._watch_rtsp()
        self.assertEqual(started, [1])
        self.assertEqual(s._rt_retry_at, 0.0)

    def test_connection_that_drops_after_working_reconnects(self):
        s = self.make()
        s._procs["pinggy"] = self.FakeProc(code=255)
        s.rtsp_state = "ok"
        s._rt_expires = time.time() + 1000
        s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "connecting")
        self.assertIn("つなぎ直", s.warnings["rtsp_tunnel"])

    def test_repeated_failures_give_up_with_a_clear_message(self):
        s = self.make()
        for i in range(engine.MAX_RTSP_TUNNEL_FAILS):
            s._procs["pinggy"] = self.FakeProc(code=255)
            s._rt_retry_at = 0.0
            s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "failed")
        self.assertIn("接続できません", s.warnings["rtsp_tunnel"])
        s._procs["pinggy"] = self.FakeProc(code=255)
        s._watch_rtsp()
        self.assertEqual(s._rt_retry_at, 0.0)                      # あきらめたあとは、何もしない(配信は、続く)

    def test_connecting_timeout(self):
        s = self.make()
        p = self.FakeProc()
        s._procs["pinggy"] = p
        s.rtsp_state = "connecting"
        s._rt_started = time.time() - engine.RTSP_TUNNEL_TIMEOUT_SEC - 1
        s._watch_rtsp()
        self.assertTrue(p.killed)
        self.assertEqual(s._rt_fails, 1)

    def test_no_ssh_is_explained(self):
        s = self.make()
        with mock.patch.object(pinggy, "find_ssh", return_value=None):
            s._start_rtsp_tunnel()
        self.assertEqual(s.rtsp_state, "failed")
        self.assertIn("OpenSSH", s.warnings["rtsp_tunnel"])

    def test_snapshot_and_teardown(self):
        s = self.make()
        s.rtsp_state = "off"
        self.assertEqual(s.snapshot()["rtsp_tunnel"], {"state": "off", "changes": 0, "expires_in": 0})
        s.rtsp_state = "ok"
        s._rt_expires = time.time() + 120
        self.assertTrue(100 < s.snapshot()["rtsp_tunnel"]["expires_in"] <= 120)
        s._teardown()
        self.assertEqual(s.snapshot()["rtsp_tunnel"]["state"], "off")
        self.assertEqual(s.snapshot()["rtsp_tunnel"]["expires_in"], 0)

    def test_probe_returns_false_for_a_closed_port(self):
        self.assertFalse(engine.Streamer()._probe_rtsp("127.0.0.1", 9))


if __name__ == "__main__":
    unittest.main()
