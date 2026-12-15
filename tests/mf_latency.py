"""実機の測定: Windows の再生機能(Media Foundation。VRChat の AVPro が Windows で使うのと同じ系統)で、配信を実際に再生して、
「いまの再生位置が、ライブの最新から、どれだけ遅れているか」を測る。  python tests/mf_latency.py [秒] [LAT_VARIANT 環境変数で設定を差し替え]
(HLS の再生リストの EXT-X-PROGRAM-DATE-TIME と、再生中の位置を突き合わせる。映像の中身は、見ない)"""
from __future__ import annotations

import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import latency_real as lr  # noqa: E402

sr = lr.sr
engine = lr.engine
ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    secs = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    lr.apply_variant(os.environ.get("LAT_VARIANT", ""))
    sr._setup_logging()
    seg = float(os.environ.get("LAT_SEG", "0.5"))
    st = engine.Streamer()
    try:
        st.start(engine.Settings(source="test", tunnel=False, lan=False, audio_device="__auto__", preset="custom", segment=seg,
                                 height=1080, fps=30, bitrate_kbps=6000, low_latency=os.environ.get("LAT_LL", "1") == "1"))
        time.sleep(5)
        url = f"http://127.0.0.1:{st.ports.hls}/live/index.m3u8"
        r = subprocess.run(["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tests" / "mf_probe.ps1"),
                            "-Url", url, "-Seconds", str(secs)], capture_output=True, text=True, timeout=secs + 60,
                           creationflags=engine.CREATE_NO_WINDOW)
    finally:
        st.stop()
    lines = r.stdout.splitlines()
    info = [l for l in lines if l.startswith("INFO")]
    samples = [(int(m.group(1)), l) for l in lines if l.startswith("SAMPLE") for m in [re.search(r"behind_live_ms=(-?\d+)", l)] if m]
    print("\n".join(info))
    if r.returncode != 0 or not samples:
        print("失敗:", r.stdout[-600:], r.stderr[-400:])
        return 1
    vals = [v for v, _ in samples]
    steady = vals[len(vals) // 2:]
    print(f"{len(vals)} 回の測定。再生が始まった直後: {vals[0]} ms → 途中: {vals[len(vals)//2]} ms → 最後: {vals[-1]} ms")
    print(f"後半(安定後)の、ライブの最新からの遅れ: 平均 {statistics.mean(steady):.0f} ms / 最小 {min(steady)} / 最大 {max(steady)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
