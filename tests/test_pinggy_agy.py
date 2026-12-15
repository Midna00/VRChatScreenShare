"""低遅延の外部公開(Pinggy)に対する独立・敵対的テスト(AGY)。

ネットワーク・実際の ssh.exe / ffmpeg / MediaMTX は一切使わない。
既存の tests/test_pinggy.py, tests/test_pinggy_adversarial.py と重複しない観点で、
Unicode 境界・YAML 解釈・パスワード漏洩・状態遷移競合・例外耐性・UI/CSP 静的検査を検証する。
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
import pinggy  # noqa: E402

HOST = "z9x8y-10-20-30-40.run.pinggy-free.link"


class FakeProc:
    def __init__(self, code=None, stdout_lines=(), stderr_lines=()):
        self.code = code
        self.killed = False
        self.terminated = False
        self.stdin = io.BytesIO()
        self.stdout = io.StringIO("".join(stdout_lines))
        self.stderr = io.StringIO("".join(stderr_lines))

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9


def make_live_streamer() -> engine.Streamer:
    s = engine.Streamer()
    s.phase = "live"
    s.settings = engine.Settings(rtsp_tunnel=True)
    s._rt_gen = 1
    s.rtsp_state = "connecting"
    return s


class PinggyUnicodeAndBoundaryTests(unittest.TestCase):
    """pinggy.py のパーサ・コマンド組み立て・補助ファイル生成への敵対的入力。"""

    def test_parse_url_rejects_turkish_dotless_i_homograph(self):
        # U+0131 (ı) は Python の re.I (re.ASCII なし) で 'i' にマッチし、
        # Punycode (a.xn--pnggy-03a.link 等) の別ドメインを受け入れてしまう恐れがある。
        homographs = [
            "tcp://a.p\u0131nggy.link:1234",
            "tcp://a.p\u0131nggy.io:1234",
            "tcp://a.p\u0131nggy-free.link:1234",
            "tcp://a.pinggy.l\u0131nk:1234",
            "tcp://a.pinggy.\u0131o:1234",
        ]
        for line in homographs:
            with self.subTest(line=line):
                self.assertIsNone(pinggy.parse_url(line), f"IDN homograph accepted: {line!r}")

    def test_parse_url_rejects_turkish_dotted_I_long_s_and_kelvin(self):
        # U+0130 (İ), U+017F (ſ), U+212A (K) も re.I (非 ASCII) で [a-z] / 'k' / 'i' にマッチする。
        cases = [
            "tcp://a.pinggy.l\u0130nk:1234",
            "tcp://\u0130.pinggy.link:1234",
            "tcp://\u017f.pinggy.link:1234",
            "tcp://a.pinggy.lin\u212a:1234",
            "tcp://\u212a.pinggy.link:1234",
        ]
        for line in cases:
            with self.subTest(line=line):
                self.assertIsNone(pinggy.parse_url(line), f"Non-ASCII lookalike accepted: {line!r}")

    def test_parse_url_rejects_fullwidth_and_non_ascii_digits_in_port(self):
        # 全角数字やアラビア・インド数字をポートとして受け入れないこと(re.ASCII)。
        for port in ("\uff11\uff12\uff13\uff14", "\u0661\u0662\u0663\u0664", "\u0967\u0968\u0969\u096a"):
            line = f"tcp://abc.pinggy.link:{port}"
            with self.subTest(line=line):
                self.assertIsNone(pinggy.parse_url(line))

    def test_parse_url_rejects_malformed_dns_labels(self):
        # 空ラベル(..)・ラベル先頭/末尾ハイフンは不正なホスト名。
        bad = [
            "tcp://a..pinggy.link:1234",
            "tcp://a-.pinggy.link:1234",
            "tcp://a.-b.pinggy.link:1234",
            "tcp://a...b.pinggy-free.link:1234",
        ]
        for line in bad:
            with self.subTest(line=line):
                self.assertIsNone(pinggy.parse_url(line), f"Malformed DNS label accepted: {line!r}")

    def test_parse_url_port_boundaries(self):
        self.assertEqual(pinggy.parse_url("tcp://a.pinggy.link:10"), ("a.pinggy.link", 10))
        self.assertEqual(pinggy.parse_url("tcp://a.pinggy.link:65535"), ("a.pinggy.link", 65535))
        self.assertEqual(pinggy.parse_url("tcp://a.pinggy.link:00080"), ("a.pinggy.link", 80))
        for bad_port in ("00", "00000", "65536", "99999", "123456", "-80"):
            with self.subTest(port=bad_port):
                self.assertIsNone(pinggy.parse_url(f"tcp://a.pinggy.link:{bad_port}"))

    def test_parse_url_with_combining_marks_nul_and_newlines(self):
        # ドメイン途中の結合文字・全角文字は拒否
        self.assertIsNone(pinggy.parse_url("tcp://a.pin\u0301ggy.link:1234"))
        self.assertIsNone(pinggy.parse_url("tcp://\uff41.pinggy.link:1234"))
        # 前後に NUL や改行があっても、抽出結果のホスト名はクリーンな ASCII のみ
        r = pinggy.parse_url(f"junk\x00\r\ntcp://{HOST}:4321\r\n\x00tail")
        self.assertEqual(r, (HOST, 4321))
        self.assertTrue(r[0].isascii())

    def test_parse_url_case_folding_and_io_domain(self):
        self.assertEqual(
            pinggy.parse_url("TCP://AbC-1.RuN.PiNgGy-FrEe.Io:443"),
            ("abc-1.run.pinggy-free.io", 443),
        )
        self.assertEqual(
            pinggy.parse_url("tcp://node01.pinggy.io:8080"),
            ("node01.pinggy.io", 8080),
        )

    def test_parse_lifetime_rejects_non_ascii_digits_and_homographs(self):
        for bad in (
            "Your tunnel will expire in \uff16\uff10 minutes",
            "Your tunnel will expire in \u0666\u0660 minutes",
            "exp\u0131re \u0131n 60 m\u0131nutes",
        ):
            with self.subTest(line=bad):
                self.assertIsNone(pinggy.parse_lifetime(bad))

    def test_parse_lifetime_boundaries(self):
        self.assertEqual(pinggy.parse_lifetime("expire in 0 minutes"), 0)
        self.assertEqual(pinggy.parse_lifetime("EXPIRE IN 15 MINUTES"), 900)
        self.assertEqual(pinggy.parse_lifetime("expire in 999999 minutes"), 999999 * 60)
        self.assertIsNone(pinggy.parse_lifetime("expire in 1000000 minutes"))  # 7 桁
        self.assertIsNone(pinggy.parse_lifetime("expire in -5 minutes"))
        self.assertIsNone(pinggy.parse_lifetime("expire in  minutes"))

    def test_build_command_quotes_known_hosts_path_with_spaces(self):
        # Windows のユーザー名に空白が含まれると、OpenSSH の UserKnownHostsFile / GlobalKnownHostsFile は
        # 空白区切りで複数パスと解釈するため、引用符で囲われていなければならない。
        kh = Path(r"C:\Users\John Doe\AppData\Local\Temp\VRChatScreenShare\pinggy_known_hosts")
        cmd = pinggy.build_command("ssh.exe", kh, 8554)
        for key in ("UserKnownHostsFile", "GlobalKnownHostsFile"):
            vals = [arg for arg in cmd if arg.startswith(f"{key}=")]
            self.assertEqual(len(vals), 1)
            rhs = vals[0].split("=", 1)[1]
            self.assertTrue(
                rhs.startswith('"') and rhs.endswith('"'),
                f"{key} with spaces is unquoted: {vals[0]!r}",
            )

    def test_write_support_files_no_double_cr_and_ascii_only(self):
        with tempfile.TemporaryDirectory() as td:
            kh, ask = pinggy.write_support_files(Path(td))
            kh_bytes = kh.read_bytes()
            ask_bytes = ask.read_bytes()
            self.assertTrue(kh_bytes.decode("ascii").strip().startswith(f"[{pinggy.HOST}]:{pinggy.PORT} {pinggy.KEY_TYPE} "))
            self.assertEqual(len(kh_bytes.decode("ascii").splitlines()), 1)
            # Windows の Path.write_text("\r\n") は改行変換で \r\r\n を書いてしまう
            self.assertNotIn(b"\r\r\n", ask_bytes, f"Double CR in askpass script: {ask_bytes!r}")

    def test_build_env_does_not_mutate_os_environ_and_overrides_existing(self):
        with mock.patch.dict(os.environ, {"SSH_ASKPASS": "old", "SSH_ASKPASS_REQUIRE": "never", "DISPLAY": ":0"}, clear=False):
            ask = Path(r"C:\temp\pinggy_askpass.cmd")
            env = pinggy.build_env(ask)
            self.assertEqual(env["SSH_ASKPASS"], str(ask))
            self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
            self.assertEqual(env["DISPLAY"], "none")
            # 元の os.environ は変更されない
            self.assertEqual(os.environ["SSH_ASKPASS"], "old")
            self.assertEqual(os.environ["SSH_ASKPASS_REQUIRE"], "never")
            self.assertEqual(os.environ["DISPLAY"], ":0")


class MediamtxYamlAndSecretTests(unittest.TestCase):
    """mediamtx_config の YAML 妥当性・認証規則・パスワード秘匿の検証。"""

    def test_mediamtx_config_valid_yaml_and_single_authenticated_publisher(self):
        pw = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
        cfg = engine.mediamtx_config(False, 0.5, engine.Ports(8554, 8888, 8889), pw)
        if yaml is not None:
            doc = yaml.safe_load(cfg)
            self.assertIsInstance(doc, dict)
            self.assertTrue(doc["rtsp"])
            self.assertEqual(doc["rtspTransports"], ["tcp"])
            self.assertEqual(doc["paths"][engine.STREAM_PATH]["overridePublisher"], False)
            users = doc["authInternalUsers"]
            self.assertEqual(len(users), 2)
            publishers = [u for u in users if any(p.get("action") == "publish" for p in u.get("permissions") or [])]
            self.assertEqual(len(publishers), 1)
            pub = publishers[0]
            self.assertEqual(pub["user"], engine.PUBLISH_USER)
            self.assertEqual(pub["pass"], pw)
            self.assertEqual(set(pub["ips"]), {"127.0.0.1", "::1"})
            readers = [u for u in users if u["user"] == "any"]
            self.assertEqual(len(readers), 1)
            self.assertEqual([p["action"] for p in readers[0]["permissions"]], ["read"])
        else:  # pragma: no cover
            self.assertEqual(cfg.count("action: publish"), 1)
            self.assertIn(f"pass: {pw}", cfg)

    def test_mediamtx_config_all_digit_hex_password_remains_string_in_yaml(self):
        if yaml is None:  # pragma: no cover
            self.skipTest("PyYAML not installed")
        # secrets.token_hex(16) が生成しうる全数字・8 進数風の 32 桁 hex パスワード
        for pw in ("12345678901234567890123456789012", "01234567012345670123456701234567"):
            with self.subTest(pw=pw):
                cfg = engine.mediamtx_config(False, 0.5, engine.Ports(), pw)
                doc = yaml.safe_load(cfg)
                pub = [u for u in doc["authInternalUsers"] if u["user"] == engine.PUBLISH_USER][0]
                self.assertIsInstance(pub["pass"], str, f"YAML coerced password to {type(pub['pass']).__name__}")
                self.assertEqual(pub["pass"], pw)

    def test_mediamtx_config_yaml_special_password_cannot_inject_or_become_null(self):
        if yaml is None:  # pragma: no cover
            self.skipTest("PyYAML not installed")
        # "null" で空パスワードにならないこと、改行を含む入力でユーザーを注入できないこと
        cfg_null = engine.mediamtx_config(False, 0.5, engine.Ports(), "null")
        doc_null = yaml.safe_load(cfg_null)
        pub_null = [u for u in doc_null["authInternalUsers"] if u["user"] == engine.PUBLISH_USER][0]
        self.assertEqual(pub_null["pass"], "null")

        injected = "x\n  - user: attacker\n    pass:\n    ips: []\n    permissions:\n      - action: publish"
        cfg_inj = engine.mediamtx_config(False, 0.5, engine.Ports(), injected)
        doc_inj = yaml.safe_load(cfg_inj)
        publishers = [
            u for u in doc_inj["authInternalUsers"]
            if any(p.get("action") == "publish" for p in u.get("permissions") or [])
        ]
        self.assertEqual(len(publishers), 1, f"YAML injection added publisher: {publishers!r}")

    def test_mediamtx_config_lan_vs_local_rtsp_bind_address(self):
        ports = engine.Ports(9554, 9888, 9889)
        cfg_local = engine.mediamtx_config(False, 0.5, ports, "abcd1234")
        cfg_lan = engine.mediamtx_config(True, 1.0, ports, "abcd1234")
        self.assertIn("rtspAddress: 127.0.0.1:9554\n", cfg_local)
        self.assertIn("rtspAddress: :9554\n", cfg_lan)
        self.assertIn("hlsAddress: 127.0.0.1:9889\n", cfg_local)
        self.assertIn("hlsAddress: 127.0.0.1:9889\n", cfg_lan)

    def test_ffmpeg_stderr_scrubs_publish_password_from_logs_and_tail(self):
        # ffmpeg の stderr に rtsp://pub:<pass>@... が出た場合、ログ・tail にパスワードを残さないこと。
        secret = "deadbeefcafebabe0123456789abcdef"
        s = make_live_streamer()
        s._pub_pass = secret
        s.ports = engine.Ports(8554, 8888, 8889)
        err_line = f"Error opening output file rtsp://pub:{secret}@127.0.0.1:8554/live: Connection refused\n"
        fake_ff = FakeProc(stderr_lines=[err_line])

        records: list[str] = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        h = CaptureHandler()
        eng_logger = logging.getLogger("vrcshare.engine")
        eng_logger.addHandler(h)
        old_level = eng_logger.level
        eng_logger.setLevel(logging.INFO)
        try:
            with mock.patch.object(s, "_popen", return_value=fake_ff):
                s._spawn_ffmpeg("ffmpeg", engine.Settings(source="test", audio_device=""), "libx264", None)
            # pump スレッドが stderr を読み終えるのを待つ
            deadline = time.time() + 2.0
            while not s.tail and time.time() < deadline:
                time.sleep(0.02)
        finally:
            eng_logger.removeHandler(h)
            eng_logger.setLevel(old_level)

        self.assertTrue(s.tail, "stderr line was not pumped into s.tail")
        for ln in s.tail:
            self.assertNotIn(secret, ln, f"Secret leaked in s.tail: {ln!r}")
        for rec in records:
            self.assertNotIn(secret, rec, f"Secret leaked in engine log: {rec!r}")

    def test_scrub_secret_multiple_occurrences_and_special_chars(self):
        sec = "a+b*c?d[0](x)"
        txt = f"first={sec} second={sec}"
        self.assertEqual(engine.scrub_secret(txt, sec), "first=*** second=***")
        self.assertEqual(engine.scrub_secret("unchanged", ""), "unchanged")

    def test_snapshot_json_and_all_urls_never_contain_pub_pass(self):
        secret = "fedcba9876543210fedcba9876543210"
        s = make_live_streamer()
        s._pub_pass = secret
        s.urls["local_rtsp"] = "rtspt://127.0.0.1:8554/live"
        s.urls["lan_rtsp"] = "rtspt://192.168.1.5:8554/live"
        s._probe_rtsp = lambda h, p: True
        s._publish_rtsp((HOST, 12345), s._gen, 1, interval=0.01, timeout=1)
        s._rt_gen = 2
        s._publish_rtsp((HOST, 23456), s._gen, 2, interval=0.01, timeout=1)
        snap_json = json.dumps(s.snapshot(), ensure_ascii=False)
        self.assertNotIn(secret, snap_json)
        self.assertIn("public_rtsp", s.urls)
        for u in s.urls.values():
            self.assertNotIn(secret, u)
            self.assertNotIn("@", u)


class StreamerStateMachineAndRaceTests(unittest.TestCase):
    """Streamer の状態遷移・時間境界・競合・例外耐性の敵対的テスト。"""

    def test_hostkey_failure_cannot_be_overridden_by_subsequent_url_line(self):
        # 鍵不一致で failed・停止したあと、同じ (gen, rg) の別ストリーム/バッファ済み URL 行が来ても
        # 公開したり rtsp_state を ok に戻したりしてはならない。
        s = make_live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s._probe_rtsp = lambda h, p_: True
        s._on_rtsp_line("Host key verification failed.", s._gen, 1)
        self.assertEqual(s.rtsp_state, "failed")
        self.assertTrue(p.killed)

        s._on_rtsp_line(f"tcp://{HOST}:39043", s._gen, 1)
        time.sleep(0.1)
        self.assertEqual(s.rtsp_state, "failed", "Host-key failure was overridden to ok")
        self.assertNotIn("public_rtsp", s.urls, "URL published after host-key failure")
        self.assertIn("鍵", s.warnings.get("rtsp_tunnel", ""))

    def test_inflight_publish_cannot_resurrect_failed_tunnel_after_max_timeouts(self):
        # _publish_rtsp 実行中に _watch_rtsp がタイムアウトで上限失敗(failed)に達した場合、
        # 遅れて返った _probe_rtsp=True が死んだトンネルを ok に戻してはならない。
        s = make_live_streamer()
        s._rt_fails = engine.MAX_RTSP_TUNNEL_FAILS - 1
        s._rt_started = 100.0
        s._procs["pinggy"] = FakeProc()

        probing = threading.Event()
        release = threading.Event()

        def slow_probe(h, p_):
            probing.set()
            release.wait(timeout=2.0)
            return True

        s._probe_rtsp = slow_probe
        th = threading.Thread(
            target=s._publish_rtsp,
            args=((HOST, 39043), s._gen, 1),
            kwargs={"interval": 0.01, "timeout": 5.0},
        )
        th.start()
        self.assertTrue(probing.wait(timeout=2.0))

        with mock.patch("engine.time.time", return_value=100.0 + engine.RTSP_TUNNEL_TIMEOUT_SEC + 1.0):
            s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "failed")
        self.assertNotIn("pinggy", s._procs)

        release.set()
        th.join(timeout=2.0)

        self.assertEqual(s.rtsp_state, "failed", "In-flight publish resurrected failed tunnel")
        self.assertNotIn("public_rtsp", s.urls, "Dead tunnel URL published after failure")

    def test_inflight_publish_during_backoff_cannot_leak_dead_url_into_next_attempt(self):
        # タイムアウト後の再試行待ち(バックオフ)中に旧 _publish_rtsp が完了しても、
        # 次の _start_rtsp_tunnel 開始時に死んだ URL が残ってはならない。
        s = make_live_streamer()
        s._rt_started = 100.0
        s._procs["pinggy"] = FakeProc()
        s._probe_rtsp = lambda h, p_: True

        t_timeout = 100.0 + engine.RTSP_TUNNEL_TIMEOUT_SEC + 1.0
        with mock.patch("engine.time.time", return_value=t_timeout):
            s._watch_rtsp()
        self.assertGreater(s._rt_retry_at, t_timeout)

        # バックオフ期間中に旧接続 (rg=1) の _publish_rtsp が完了する状況を再現
        s._publish_rtsp((HOST, 11111), s._gen, 1, interval=0.01, timeout=1.0)

        # 次の再試行時刻になり新しい接続を開始
        with mock.patch("engine.time.time", return_value=s._rt_retry_at + 1.0), \
             mock.patch.object(pinggy, "find_ssh", return_value="ssh.exe"), \
             mock.patch.object(pinggy, "write_support_files", return_value=(Path("kh"), Path("ask"))), \
             mock.patch.object(s, "_popen", return_value=FakeProc()):
            s._watch_rtsp()

        self.assertEqual(s.rtsp_state, "connecting")
        self.assertNotIn("public_rtsp", s.urls, "Dead URL from timed-out attempt leaked into new attempt")

    def test_watch_rtsp_survives_oserror_when_spawning_ssh(self):
        # 再接続時に ssh.exe の起動が OSError で失敗しても、_watch スレッドを落とさず安全に失敗扱いすること。
        s = make_live_streamer()
        s._rt_retry_at = 100.0
        with mock.patch("engine.time.time", return_value=101.0), \
             mock.patch.object(pinggy, "find_ssh", return_value="ssh.exe"), \
             mock.patch.object(pinggy, "write_support_files", return_value=(Path("kh"), Path("ask"))), \
             mock.patch.object(s, "_popen", side_effect=OSError("Access is denied")):
            try:
                s._watch_rtsp()
            except OSError as e:
                self.fail(f"_watch_rtsp leaked OSError (would crash _watch thread): {e}")
        self.assertNotEqual(s.rtsp_state, "connecting", "Stuck in connecting with no process after OSError")

    def test_watch_rtsp_expiry_exact_boundary_with_mocked_time(self):
        s = make_live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s.rtsp_state = "ok"
        s.urls["public_rtsp"] = f"rtspt://{HOST}:1234/live"
        s._rt_ok_at = 1000.0
        s._rt_expires = 4600.0
        s._rt_fails = 2

        # 期限 0.1 秒前は何もしない
        with mock.patch("engine.time.time", return_value=4599.9):
            s._watch_rtsp()
        self.assertEqual(s.rtsp_state, "ok")
        self.assertIn("public_rtsp", s.urls)
        self.assertFalse(p.killed)

        # ちょうど期限(now == _rt_expires)で切断・再接続予約
        with mock.patch("engine.time.time", return_value=4600.0):
            s._watch_rtsp()
        self.assertTrue(p.killed)
        self.assertNotIn("public_rtsp", s.urls)
        self.assertEqual(s.rtsp_state, "connecting")
        self.assertEqual(s._rt_fails, 0)
        self.assertAlmostEqual(s._rt_retry_at, 4601.0)

        # 再接続時刻 0.1 秒前はまだ開始しない
        started = []
        s._start_rtsp_tunnel = lambda: started.append(1)
        with mock.patch("engine.time.time", return_value=4600.9):
            s._watch_rtsp()
        self.assertEqual(started, [])

        # 再接続時刻ちょうどで開始
        with mock.patch("engine.time.time", return_value=4601.0):
            s._watch_rtsp()
        self.assertEqual(started, [1])
        self.assertEqual(s._rt_retry_at, 0.0)

    def test_watch_rtsp_connecting_timeout_exact_boundary_with_mocked_time(self):
        s = make_live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s._rt_started = 500.0

        # ちょうど RTSP_TUNNEL_TIMEOUT_SEC ではタイムアウトしない (>)
        with mock.patch("engine.time.time", return_value=500.0 + engine.RTSP_TUNNEL_TIMEOUT_SEC):
            s._watch_rtsp()
        self.assertFalse(p.killed)
        self.assertEqual(s._rt_fails, 0)

        # +0.01 秒でタイムアウト
        t_over = 500.0 + engine.RTSP_TUNNEL_TIMEOUT_SEC + 0.01
        with mock.patch("engine.time.time", return_value=t_over):
            s._watch_rtsp()
        self.assertTrue(p.killed)
        self.assertEqual(s._rt_fails, 1)
        self.assertAlmostEqual(s._rt_retry_at, t_over + 3.0)

    def test_watch_rtsp_stable_threshold_exact_boundary(self):
        # RTSP_STABLE_SEC - 0.1 秒で終了 -> 失敗扱い
        s1 = make_live_streamer()
        s1._procs["pinggy"] = FakeProc(code=255)
        s1.rtsp_state = "ok"
        s1._rt_ok_at = 2000.0
        s1._rt_expires = 5600.0
        with mock.patch("engine.time.time", return_value=2000.0 + engine.RTSP_STABLE_SEC - 0.1):
            s1._watch_rtsp()
        self.assertEqual(s1._rt_fails, 1)

        # ちょうど RTSP_STABLE_SEC で終了 -> 安定稼働後の切断扱い (_rt_fails = 0, delay = 1.0)
        s2 = make_live_streamer()
        s2._procs["pinggy"] = FakeProc(code=255)
        s2.rtsp_state = "ok"
        s2._rt_ok_at = 2000.0
        s2._rt_expires = 5600.0
        s2._rt_fails = 2
        t_eq = 2000.0 + engine.RTSP_STABLE_SEC
        with mock.patch("engine.time.time", return_value=t_eq):
            s2._watch_rtsp()
        self.assertEqual(s2._rt_fails, 0)
        self.assertAlmostEqual(s2._rt_retry_at, t_eq + 1.0)

    def test_watch_rtsp_simultaneous_exit_and_expiry_cleans_up_and_reconnects(self):
        # プロセス終了と期限切れが同時に起きた場合も、クラッシュせず再接続へ遷移すること
        s = make_live_streamer()
        s._procs["pinggy"] = FakeProc(code=0)
        s.rtsp_state = "ok"
        s.urls["public_rtsp"] = f"rtspt://{HOST}:1234/live"
        s._rt_ok_at = 100.0
        s._rt_expires = 3700.0
        s._rt_fails = 3
        with mock.patch("engine.time.time", return_value=3705.0):
            s._watch_rtsp()
        self.assertNotIn("pinggy", s._procs)
        self.assertNotIn("public_rtsp", s.urls)
        self.assertEqual(s._rt_fails, 0)
        self.assertEqual(s.rtsp_state, "connecting")
        self.assertAlmostEqual(s._rt_retry_at, 3706.0)

    def test_watch_rtsp_retry_backoff_progression_and_cap(self):
        s = make_live_streamer()
        delays = []
        with mock.patch.object(engine, "MAX_RTSP_TUNNEL_FAILS", 6):
            for i in range(5):
                s._procs["pinggy"] = FakeProc(code=1)
                s._rt_retry_at = 0.0
                now = 1000.0 + i * 100.0
                with mock.patch("engine.time.time", return_value=now):
                    s._watch_rtsp()
                delays.append(round(s._rt_retry_at - now, 2))
        self.assertEqual(delays, [3.0, 6.0, 9.0, 10.0, 10.0])

    def test_stop_during_retry_window_prevents_reconnect_and_resets_state(self):
        s = make_live_streamer()
        p = FakeProc()
        s._procs["pinggy"] = p
        s._rt_retry_at = 100.0
        started = []
        s._start_rtsp_tunnel = lambda: started.append(1)

        s.stop()
        self.assertEqual(s.phase, "idle")
        self.assertEqual(s.rtsp_state, "off")
        self.assertEqual(s._rt_retry_at, 0.0)
        self.assertTrue(p.terminated or p.killed)

        with mock.patch("engine.time.time", return_value=200.0):
            s._watch_rtsp()
        self.assertEqual(started, [])

    def test_stop_increments_gen_so_stale_on_rtsp_line_and_publish_are_ignored(self):
        s = make_live_streamer()
        old_gen = s._gen
        old_rg = s._rt_gen
        s._probe_rtsp = lambda h, p_: True
        s.stop()
        self.assertGreater(s._gen, old_gen)

        s._on_rtsp_line("Your tunnel will expire in 20 minutes", old_gen, old_rg)
        s._on_rtsp_line("Host key verification failed.", old_gen, old_rg)
        s._on_rtsp_line(f"tcp://{HOST}:12345", old_gen, old_rg)
        s._publish_rtsp((HOST, 12345), old_gen, old_rg, interval=0.01, timeout=0.5)

        self.assertEqual(s.rtsp_state, "off")
        self.assertEqual(s.urls, {})
        self.assertEqual(s.warnings, {})
        self.assertEqual(len(s._rt_tail), 0)

    def test_lifetime_boundaries_in_on_rtsp_line(self):
        for minutes, expected_sec in (
            (4, pinggy.LIFETIME_SEC),     # 240s < 300s -> 無視
            (5, 300),                     # 300s == 下限 -> 採用
            (1440, 86400),                # 24h == 上限 -> 採用
            (1441, pinggy.LIFETIME_SEC),  # > 24h -> 無視
        ):
            with self.subTest(minutes=minutes):
                s = make_live_streamer()
                s._rt_life = pinggy.LIFETIME_SEC
                s._on_rtsp_line(f"Your tunnel will expire in {minutes} minutes.", s._gen, 1)
                self.assertEqual(s._rt_life, expected_sec)

    def test_on_rtsp_line_exception_resilience_on_arbitrary_strings(self):
        # 出力読み取りスレッドが例外で止まらないこと。あらゆる文字列で例外を出さない。
        s = make_live_streamer()
        s._publish_rtsp = lambda *a, **kw: None
        weird_lines = [
            "",
            "   \t\r\n",
            "\x00\x01\x02\x1b[31mred\x1b[0m\x7f",
            "%s %d %n %(foo)s {0} {__class__}",
            "\u202etcp://evil.com:1234\u202c",
            "a\ud800b\udfffc",
            "\U0001f680" * 300,
            "e\u0301" * 300,
            "tcp://:1234",
            "tcp://a.pinggy.link:" + "9" * 10000,
            "expire in " + "9" * 10000 + " minutes",
            "Host key verification failed." * 100,
        ]
        for line in weird_lines:
            with self.subTest(line=repr(line[:40])):
                # 状態が failed に変わった後にテストが続くよう、都度 connecting に戻す
                s.rtsp_state = "connecting"
                s._rt_publishing = False
                s._on_rtsp_line(line, s._gen, 1)

    def test_probe_rtsp_protocol_and_error_handling_with_fake_socket(self):
        sent_chunks: list[bytes] = []

        class FakeSock:
            def __init__(self, reply: bytes):
                self.reply = reply
                self.timeout = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def settimeout(self, t):
                self.timeout = t

            def sendall(self, data: bytes):
                sent_chunks.append(data)

            def recv(self, n: int) -> bytes:
                return self.reply[:n]

        s = make_live_streamer()
        with mock.patch("engine.socket.create_connection", return_value=FakeSock(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n")):
            self.assertTrue(s._probe_rtsp(HOST, 39043))
        self.assertEqual(
            sent_chunks[-1],
            f"OPTIONS rtsp://{HOST}:39043/{engine.STREAM_PATH} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode(),
        )
        for bad_reply in (b"RTSP/1.0 401 Unauthorized\r\n", b"HTTP/1.1 200 OK\r\n", b""):
            with mock.patch("engine.socket.create_connection", return_value=FakeSock(bad_reply)):
                self.assertFalse(s._probe_rtsp(HOST, 39043))
        with mock.patch("engine.socket.create_connection", side_effect=OSError("timed out")):
            self.assertFalse(s._probe_rtsp(HOST, 39043))


class UiStaticAndCspTests(unittest.TestCase):
    """ui/index.html と ui/app.js の静的整合性・CSP 遵守の検証。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        cls.js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")

    def test_html_has_no_duplicate_ids_and_rtsp_ids_exist(self):
        ids = re.findall(r'\bid="([^"]+)"', self.html)
        dups = sorted({x for x in ids if ids.count(x) > 1})
        self.assertEqual(dups, [], f"Duplicate HTML IDs: {dups}")
        for required in ("rtsp-card", "rtsp-box", "link-rtsp", "btn-copy-rtsp", "rtsp-note", "set-rtsp-tunnel"):
            self.assertIn(required, ids, f"Missing required RTSP ID: {required}")

    def test_all_js_id_selectors_exist_in_html(self):
        html_ids = set(re.findall(r'\bid="([^"]+)"', self.html))
        # 静的な $('#foo') / $$('#foo ...') をすべて抽出(テンプレート文字列の `#page-${...}` は別途検査)
        js_static_ids = set(re.findall(r"""\$\$?\(\s*['"]#([a-zA-Z0-9_-]+)""", self.js))
        missing = sorted(js_static_ids - html_ids)
        self.assertEqual(missing, [], f"IDs referenced in ui/app.js missing from ui/index.html: {missing}")
        # PAGES 配列の全ページ ID (`#page-<r>`) も存在すること
        m = re.search(r"const PAGES = \[([^\]]+)\];", self.js)
        self.assertIsNotNone(m)
        pages = re.findall(r"'([^']+)'", m.group(1))
        for p in pages:
            self.assertIn(f"page-{p}", html_ids)

    def test_html_has_no_inline_style_or_event_handlers_csp(self):
        # server.py の CSP: script-src 'self'; style-src 'self'
        self.assertEqual(re.findall(r"\bstyle\s*=", self.html, re.I), [])
        self.assertEqual(re.findall(r"\bon[a-z]+\s*=", self.html, re.I), [])
        self.assertEqual(re.findall(r"<style\b", self.html, re.I), [])
        # <script> タグは外部 src のみで、インラインコードを持たないこと
        scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", self.html, re.I | re.S)
        self.assertTrue(scripts)
        for attrs, body in scripts:
            self.assertRegex(attrs, r'\bsrc="/[^"]+"')
            self.assertEqual(body.strip(), "")

    def test_app_js_render_rtsp_uses_safe_dom_apis_no_innerhtml(self):
        m = re.search(r"function renderRtsp\(st\)\s*\{(.*?)\n\}", self.js, re.S)
        self.assertIsNotNone(m, "renderRtsp not found in ui/app.js")
        body = m.group(1)
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(forbidden, body)
        self.assertIn("textContent", body)
        self.assertIn("input.value", body)

    def test_html_rtsp_controls_attributes_and_lock_fieldset(self):
        self.assertRegex(self.html, r'<div[^>]*\bid="rtsp-card"[^>]*\bhidden\b')
        self.assertRegex(self.html, r'<button[^>]*\bid="btn-copy-rtsp"[^>]*\bhidden\b')
        self.assertRegex(self.html, r'<input[^>]*\bid="link-rtsp"[^>]*\breadonly\b')
        # #set-rtsp-tunnel が配信中ロック対象の fieldset#lock-share 内にあること
        m = re.search(r'<fieldset[^>]*\bid="lock-share"[^>]*>(.*?)</fieldset>', self.html, re.S)
        self.assertIsNotNone(m)
        self.assertIn('id="set-rtsp-tunnel"', m.group(1))


if __name__ == "__main__":
    unittest.main()
