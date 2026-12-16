"""release.ps1 から呼ぶ、ビルド前後の確認(PowerShell で書くと壊れやすいものを Python にまとめる)。

  python tools/release_checks.py lock               requirements.lock と、入っている版が一致するか
  python tools/release_checks.py bin                bin\\SHA256.txt と、同梱部品のハッシュが一致するか
  python tools/release_checks.py bin --write        bin\\SHA256.txt を、いまの同梱部品で作り直す(部品を入れ替えたとき)
  python tools/release_checks.py thumbprints        署名に使ってよい証明書(app_updater の許可リスト)
  python tools/release_checks.py smoke <dir>        作った exe を起動して、操作画面のサーバーが立つまで待つ
  python tools/release_checks.py dedupe <dir>       作ったアプリから、FFmpeg の DLL の重複(使われない写し)を消す
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
BIN_SUMS = BIN / "SHA256.txt"
NOT_HASHED = {"proccap.exe", "SHA256.txt"}      # proccap.exe は、ビルドのたびに作り直す
FFMPEG_DLL = re.compile(r"(?i)^(av[a-z]+|sw[a-z]+|postproc)-\d+\.dll$")


def check_lock() -> int:
    bad = []
    for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, want = line.partition("==")
        try:
            got = metadata.version(name.strip())
        except metadata.PackageNotFoundError:
            got = "(not installed)"
        if got != want.strip():
            bad.append(f"{name.strip()}: want {want.strip()}, got {got}")
    for b in bad:
        print("lock mismatch:", b)
    print("lock OK" if not bad else "lock NG")
    return 1 if bad else 0


def _bin_hashes() -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(BIN.iterdir()) if p.is_file() and p.name not in NOT_HASHED}


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def dedupe(app_dir: Path) -> int:
    """PyInstaller は、bin\\ffmpeg.exe が使う FFmpeg の DLL を、_internal にも写す。ffmpeg.exe は、自分のフォルダ(bin)の DLL を
    読むので、上の階層の写しは使われない(配布物が約 70 MB 重くなるだけ)。中身が同じものだけを消す。"""
    internal = app_dir / "_internal"
    if not (internal / "bin" / "ffmpeg.exe").is_file():
        print(f"dedupe NG: {internal / 'bin' / 'ffmpeg.exe'} is missing")
        return 1
    removed = 0
    for src in sorted((internal / "bin").glob("*.dll")):
        dup = internal / src.name
        if not FFMPEG_DLL.match(src.name) or not dup.is_file():
            continue
        if _sha256(dup) != _sha256(src):
            print(f"dedupe NG: {dup} differs from {src}")
            return 1
        removed += dup.stat().st_size
        dup.unlink()
        print(f"removed duplicate: {dup.name}")
    print(f"dedupe OK ({removed / 1e6:.0f} MB)")
    return 0


def check_bin(write: bool) -> int:
    now = _bin_hashes()
    if write:
        BIN_SUMS.write_text("".join(f"{h}  {n}\n" for n, h in now.items()), encoding="utf-8", newline="\n")
        print(f"wrote {BIN_SUMS} ({len(now)} files)")
        return 0
    if not BIN_SUMS.is_file():
        print("bin\\SHA256.txt is missing. Check the parts, then run: python tools/release_checks.py bin --write")
        return 1
    want = {}
    for line in BIN_SUMS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            h, _, n = line.strip().partition("  ")
            want[n] = h.lower()
    bad = [f"{n}: changed or missing" for n, h in want.items() if now.get(n) != h]
    bad += [f"{n}: not listed" for n in now if n not in want]
    for b in bad:
        print("bin mismatch:", b)
    print("bin OK" if not bad else "bin NG")
    return 1 if bad else 0


def thumbprints() -> int:
    sys.path.insert(0, str(ROOT))
    import app_updater
    print(" ".join(t.strip().upper() for t in app_updater.ALLOWED_SIGNER_THUMBPRINTS if t.strip()))
    return 0


def smoke(app_dir: Path, timeout: float = 30.0) -> int:
    """作った exe を、データの置き場を一時フォルダに向けて起動し、instance.json が出るまで待つ。"""
    exe = app_dir / "VRChatScreenShare.exe"
    if not exe.is_file():
        print(f"smoke NG: {exe} not found")
        return 1
    with tempfile.TemporaryDirectory(prefix="vrcss-smoke-", ignore_cleanup_errors=True) as td:   # 終了直後は、少しの間ロックが残る
        env = dict(os.environ, LOCALAPPDATA=td, TEMP=td, TMP=td)
        inst = Path(td) / "VRChatScreenShare" / "instance.json"
        p = subprocess.Popen([str(exe), "--no-window"], env=env, cwd=td,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ok = False
        try:
            end = time.monotonic() + timeout
            while time.monotonic() < end and p.poll() is None:
                if inst.is_file():
                    try:
                        info = json.loads(inst.read_text(encoding="utf-8"))
                        ok = int(info.get("port", 0)) > 0
                    except (OSError, ValueError):
                        ok = False
                    if ok:
                        break
                time.sleep(0.3)
        finally:
            if p.poll() is None:
                p.kill()                 # 自分で起動した 1 個だけを止める
            p.wait(10)
            time.sleep(0.5)
        if not ok:
            log = Path(td) / "VRChatScreenShare" / "logs" / "app.log"
            tail = log.read_text(encoding="utf-8", errors="replace")[-2000:] if log.is_file() else "(no log)"
            print(f"smoke NG: the exe did not start (exit {p.returncode})\n{tail}")
            return 1
    print("smoke OK")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == "lock":
        return check_lock()
    if cmd == "bin":
        return check_bin("--write" in argv[1:])
    if cmd == "thumbprints":
        return thumbprints()
    if cmd == "smoke" and len(argv) >= 2:
        return smoke(Path(argv[1]))
    if cmd == "dedupe" and len(argv) >= 2:
        return dedupe(Path(argv[1]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
