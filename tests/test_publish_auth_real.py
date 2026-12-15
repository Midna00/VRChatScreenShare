"""敵対的テスト(実際の MediaMTX と ffmpeg を、この PC の中だけで起動する。インターネットは使わない)。
トンネルの向こうの攻撃者は、MediaMTX には 127.0.0.1 から来たように見える。配信(publish)を乗っ取る・割り込む・読み間違いを誘う、あらゆる試みが、断られることを確かめる。
「断られた」が、テスト自体の不具合(つながらない等)によるものでないことを、正しいパスワードでの配信(正の対照)で確かめる。"""
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402

FF = engine.find_ffmpeg()
MTX = engine.component_exe("mediamtx")
NOWIN = engine.CREATE_NO_WINDOW


def publish(port: int, userinfo: str, path: str = "live", secs: float = 1.5, background: bool = False, host: str = "127.0.0.1"):
    """テスト映像を、RTSP で配信しようとする。userinfo は 'user:pass@' の形(なければ空)。"""
    args = [FF, "-hide_banner", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", str(secs),
            "-c:v", "mpeg4", "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{userinfo}{host}:{port}/{path}"]
    if background:
        return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NOWIN)
    return subprocess.run(args, capture_output=True, text=True, timeout=20, creationflags=NOWIN)


def read(port: int, userinfo: str = "", path: str = "live", secs: float = 1.0):
    return subprocess.run([FF, "-hide_banner", "-v", "error", "-rtsp_transport", "tcp", "-i", f"rtsp://{userinfo}127.0.0.1:{port}/{path}",
                           "-t", str(secs), "-an", "-f", "null", "-"], capture_output=True, text=True, timeout=20, creationflags=NOWIN)


@unittest.skipUnless(FF and MTX.exists(), "ffmpeg / mediamtx がありません")
class PublishAuthAdversarialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = "1234567890123456789012345678e123"      # 16 進数だけで書けるが、YAML では「数(1.23e+..)」に読める最悪のパスワード
        cls.ports = engine.Ports(engine._free_port(), engine._free_port(), engine._free_port())
        cls.dir = tempfile.mkdtemp(prefix="authtest-")
        cfg = Path(cls.dir) / "mediamtx.yml"
        cfg.write_text(engine.mediamtx_config(False, 0.5, cls.ports, cls.pw), encoding="utf-8")
        cls.log = open(Path(cls.dir) / "mediamtx.log", "wb")      # 読まないパイプに出すと、いっぱいになって MediaMTX が止まる
        cls.proc = subprocess.Popen([str(MTX), str(cfg)], stdout=cls.log, stderr=subprocess.STDOUT, creationflags=NOWIN)
        for _ in range(50):
            time.sleep(0.2)
            try:
                import socket
                socket.create_connection(("127.0.0.1", cls.ports.rtsp), timeout=0.3).close()
                break
            except OSError:
                continue

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        cls.proc.wait(timeout=10)
        cls.log.close()

    def assertRefused(self, r, label=""):
        self.assertNotEqual(r.returncode, 0, f"{label}: 通ってしまった")
        self.assertRegex(r.stderr, r"401|Unauthorized|403|Forbidden|not found|404|Server returned|failed|Connection refused|Invalid data", label)

    def test_00_positive_control_correct_password_publishes(self):
        r = publish(self.ports.rtsp, f"pub:{self.pw}@")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_credentials_refused(self):
        self.assertRefused(publish(self.ports.rtsp, ""), "資格情報なし")

    def test_wrong_passwords_refused(self):
        for label, cred in (("まちがい", "pub:wrong@"), ("空", "pub:@"), ("先頭だけ一致", f"pub:{self.pw[:-1]}@"),
                            ("末尾に足す", f"pub:{self.pw}x@"), ("大文字にする", f"pub:{self.pw.upper()}@"),
                            ("ユーザー名の大文字", f"PUB:{self.pw}@"), ("別のユーザー名", f"admin:{self.pw}@"),
                            ("any", f"any:{self.pw}@"), ("any・空", "any:@"), ("ユーザー名なし", f":{self.pw}@")):
            with self.subTest(label):
                self.assertRefused(publish(self.ports.rtsp, cred), label)

    def test_other_paths_refused_even_with_the_password(self):
        for path in ("other", "live2", "x/live", "LIVE", "live/../other", "%6Cive", ""):
            with self.subTest(path):
                r = publish(self.ports.rtsp, f"pub:{self.pw}@", path=path)
                # 正しいパスワードでも、設定にない path には、配信できない
                self.assertNotEqual(r.returncode, 0, f"path={path!r} に配信できてしまった")

    def test_viewing_needs_no_password_but_cannot_be_used_to_publish(self):
        p = publish(self.ports.rtsp, f"pub:{self.pw}@", secs=40, background=True)
        try:
            time.sleep(2.5)
            r = read(self.ports.rtsp)
            self.assertEqual(r.returncode, 0, f"視聴できない: {r.stderr}")
            # 視聴の資格情報(なし)で、配信の乗っ取りを試みる(オーバーライドの試み)
            for cred in ("", "pub:wrong@", "any:@"):
                self.assertRefused(publish(self.ports.rtsp, cred), cred)
            # 正しいパスワードを持つ 2 つ目の配信元でも、すでにある配信を奪えない(overridePublisher: false)
            second = publish(self.ports.rtsp, f"pub:{self.pw}@")
            self.assertNotEqual(second.returncode, 0, "2 つ目の配信元が、元の配信を奪った")
            # 元の配信は、まだ受信できる
            r2 = read(self.ports.rtsp)
            self.assertEqual(r2.returncode, 0, f"攻撃のあと、元の配信を受信できない: {r2.stderr}")
        finally:
            p.kill()
            p.wait(timeout=10)

    def test_attempts_are_logged_and_the_password_is_not(self):
        # 設定のパスワードは、MediaMTX のログに出ない(ログは、ユーザーに見えうる)
        publish(self.ports.rtsp, f"pub:{self.pw}@")
        publish(self.ports.rtsp, "pub:wrong@")
        time.sleep(0.5)
        self.proc.poll()
        self.assertIsNone(self.proc.returncode, "MediaMTX が、攻撃の試みで落ちた")
        self.log.flush()
        text = (Path(self.dir) / "mediamtx.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("authentication failed", text)          # 攻撃の試みが、記録されている
        self.assertNotIn(self.pw, text)                       # 本物のパスワードは、ログに出ない


if __name__ == "__main__":
    unittest.main()
