"""Pinggy の無料トンネル(SSH)で、MediaMTX の RTSP を、インターネットに公開する。

HLS(Cloudflare)は、約 3 秒の遅れが下限になる。RTSP(TCP)なら、約 0.4 秒。
視聴者(友人)は、何も準備しなくてよい。配信する側は、Windows 標準の ssh.exe を 1 つ起動するだけ。アカウントも、無料枠のための登録も、いらない。

制約(無料枠の仕様):
  - トンネルは 60 分で切れる。再接続すると、リンクが変わる(友人は、新しいリンクを貼り直す)。
  - 通信は、Pinggy のサーバーを経由する(映像と音が、第三者のサーバーを通る)。
  - 近いサーバーが日本にあるとは限らず、遅延が増えることがある。

安全のために、次の 3 つを守る。
  1. Pinggy のサーバーの鍵(RSA)を、このファイルに固定してある。一致しない相手には、接続しない(なりすまし防止)。
  2. ユーザーの ssh の設定ファイル(-F)や、既存の known_hosts を使わない。
  3. 配信(publish)は、パスワードがないと受け付けない(engine.mediamtx_config)。
     トンネルを通る接続は、MediaMTX には 127.0.0.1 から来たように見えるため、「この PC だけ許可」では守れない。
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
from pathlib import Path
from typing import Optional

HOST = "free.pinggy.io"
PORT = 443
KEY_TYPE = "ssh-rsa"
# 公式サイトに載っている指紋と一致することを、tests/test_pinggy.py が確かめる
FINGERPRINT = "SHA256:nFd5rfJMGuZXvfeRzJ/BtT3TfksAxTWMajcrHRcI7AM"
KEY_B64 = (
    "AAAAB3NzaC1yc2EAAAADAQABAAACAQDF0YJigZJU62vn4rsKGRjIRTtMe/suc3d4YDe0iIvFzLMuaN78oxhWn9Uqefe1gN++dYVssspsgsvTX"
    "TTBcxxo3WoFeNr1z/+osJ45+Yxoa0pbaJdAwbr8CqjDa96r9/AhAXHoKncAByEOSiXfdWCXf84YC+Hu48/gZOqSZ3VqPz+nNGFByJcqYJ+jSE"
    "LSqCNWVLWFxx7vH270Kymw2XkdOW47zzDNO7X4uByxHfaZMgI6phoaNglGizM0VNMQPL5GbspVGejFQE85QJbX3oF8vuCYnM+OMkwopHG+muh"
    "6Tro8+fm6G/fcmu34YJNbU3oaTdW1YPqvcKFX1AuIY9CA5lLZR9A1rOJ+fd4JEYaoTxwUN2ZPcrf7JEnvHmcV9hmupTSllJzLk4smDpl5PSknD"
    "m68/h/z/ZmaDlunGsHnn397fwCwS7sO9Q1yIuZ+Bri0td7+N2EK1mvM/qsnrSauOymcmqYVy6TLiejHdoVl8+lKqatkTxyFf/3MP8ylCKSoP0S"
    "JZratcU1n+0EciG+IjEzdPZ/1tuJZhBWqOUbYfUl+WgovH+J+AQKtoNzPP+fLtLNcmLEhx99N2y5l7A8IOlyy41Minq4N7V5X8Q7QHhEoocatN"
    "Nn5JRYe/25P9aQelF0ItMD0PEmf8rIHWMqbwnwQ8pVVdDhE6mwhDskBIw=="
)
LIFETIME_SEC = 60 * 60          # 無料枠は 60 分で切れる(出力にも書いてある)
FORWARD_ADDR = "127.0.0.1"

# 大文字小文字は区別しない。ただし、ASCII だけ(re.ASCII なしでは、ı・ſ などが i・s に、全角の数字が数字に、一致してしまう)。
# ホスト名は、正しい DNS のラベル(空でない・ハイフンで始まらない・終わらない・63 文字まで)だけ
URL_RE = re.compile(r"tcp://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+pinggy(?:-free)?\.(?:link|io)):(\d{2,5})\b", re.I | re.ASCII)
EXPIRE_RE = re.compile(r"expire in (\d{1,6}) minutes?", re.I | re.ASCII)
HOSTKEY_FAIL_RE = re.compile(r"host key verification failed|remote host identification has changed", re.I | re.ASCII)


def key_fingerprint(key_b64: str = KEY_B64) -> str:
    """公開鍵の指紋(OpenSSH の SHA256 形式)。"""
    digest = hashlib.sha256(base64.b64decode(key_b64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def find_ssh() -> Optional[str]:
    """Windows 標準の OpenSSH(ssh.exe)。無ければ None(「オプション機能」で追加できる)。"""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    p = Path(root) / "System32" / "OpenSSH" / "ssh.exe"
    if p.exists():
        return str(p)
    return shutil.which("ssh")


def parse_url(line: str) -> Optional[tuple[str, int]]:
    """ssh の出力から、トンネルの宛先(ホスト, ポート)を読み取る。Pinggy 以外のホスト名は、受け取らない。"""
    m = URL_RE.search(line)
    if not m:
        return None
    port = int(m.group(2))
    if not 1 <= port <= 65535:
        return None
    return m.group(1).lower(), port


def parse_lifetime(line: str) -> Optional[int]:
    """「Your tunnel will expire in 60 minutes」から、有効な秒数。"""
    m = EXPIRE_RE.search(line)
    return int(m.group(1)) * 60 if m else None


def rtsp_url(host: str, port: int, path: str) -> str:
    return f"rtspt://{host}:{port}/{path}"


def write_support_files(workdir: Path) -> tuple[Path, Path]:
    """known_hosts(Pinggy の鍵だけ)と、パスワード入力を空で返すスクリプトを、書く。"""
    kh = workdir / "pinggy_known_hosts"
    kh.write_bytes(f"[{HOST}]:{PORT} {KEY_TYPE} {KEY_B64}\n".encode("ascii"))
    askpass = workdir / "pinggy_askpass.cmd"
    # 無料枠は、パスワードを見ない(空でよい)。ssh は、標準入力が端末でないと、パスワードを尋ねられない: SSH_ASKPASS で答える
    askpass.write_bytes(b"@echo off\r\necho.\r\n")      # write_text だと、Windows で \r\r\n になる
    return kh, askpass


def build_command(ssh: str, kh: Path, local_port: int) -> list[str]:
    nul = "NUL" if os.name == "nt" else "/dev/null"
    return [
        ssh, "-F", nul, "-p", str(PORT), "-T",
        "-o", "StrictHostKeyChecking=yes",
        # ssh の設定の書き方では、空白で、複数のファイルに分かれる。ユーザー名に空白があるパスでも壊れないよう、引用符で囲む(区切りは / にする)
        "-o", f'UserKnownHostsFile="{kh.as_posix()}"',
        "-o", f'GlobalKnownHostsFile="{kh.as_posix()}"',
        "-o", "PreferredAuthentications=password",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "LogLevel=ERROR",
        "-R", f"0:{FORWARD_ADDR}:{local_port}",
        f"tcp@{HOST}",
    ]


def build_env(askpass: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["SSH_ASKPASS"] = str(askpass)
    env["SSH_ASKPASS_REQUIRE"] = "force"
    env["DISPLAY"] = "none"
    return env
