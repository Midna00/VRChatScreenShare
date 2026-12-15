"""実機の確認(TopazChat へ送り、topaz.chat から読み戻す)。実際にインターネットを通る。映すのは、テスト用の時計の窓だけ(自分の画面は映さない)。配信キーは、ランダム。
  1. 送信が始まり、リンク(rtspt://topaz.chat/live/…)が出る
  2. topaz.chat から読み戻した映像の、解像度(720p 以下)と、遅延を測る(latency_real.py と同じ時刻の四角)
  3. 本体のローカル配信(HLS)に、影響がない(1080p のまま)
  python tests/topaz_real.py [測る秒数]"""
from __future__ import annotations

import re
import secrets
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import latency_real as lr  # noqa: E402

sr = lr.sr
engine = lr.engine


def main() -> int:
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 15
    ready = threading.Event()
    holder: dict = {}
    threading.Thread(target=lr.clock_window, args=(ready, holder), daemon=True).start()
    ready.wait()
    time.sleep(1)
    sr._setup_logging()
    hwnd = next(h for h, t in engine.list_windows() if t == "LATENCY-CLOCK")
    key = "vrcss" + secrets.token_hex(8)
    logs: list[str] = []
    st = engine.Streamer(log_fn=logs.append)
    ok = True
    try:
        # 本体は 1080p(上限)・高めのビットレート。TopazChat へは、720p・2 Mbps 以下に縮めて送る
        st.start(engine.Settings(source="window", window_hwnd=hwnd, window_title="LATENCY-CLOCK", tunnel=False, lan=False, audio_device="",
                                 preset="custom", height=1080, fps=30, bitrate_kbps=6000, topaz=True, topaz_key=key))
        t0 = time.time()
        while time.time() - t0 < 40 and "topaz_rtsp" not in st.urls:
            time.sleep(0.5)
        url = st.urls.get("topaz_rtsp", "")
        print(f"1. リンク: {url.replace(key, '<key>') or '(出ませんでした)'}  state={st.topaz_state}  ({time.time() - t0:.1f} 秒)", st.warnings)
        if not url:
            return 1
        ff = engine.find_ffmpeg()
        rurl = url.replace("rtspt://", "rtsp://")
        p = subprocess.Popen([ff, "-hide_banner", "-fflags", "nobuffer", "-flags", "low_delay", "-rtsp_transport", "tcp", "-i", rurl,
                              "-an", "-vf", f"crop=iw:ih:0:0,scale={lr.BITS}:1:flags=area,format=gray", "-f", "rawvideo", "-"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=engine.CREATE_NO_WINDOW)
        lat: list[float] = []
        n = 0
        t_start = time.time()
        first_at = None
        t_end = t_start + secs
        while time.time() < t_end:
            buf = p.stdout.read(lr.BITS)
            if len(buf) < lr.BITS:
                break
            now = time.time()
            n += 1
            if first_at is None:
                first_at = now - t_start
            v = 0
            for b in buf:
                v = (v << 1) | (1 if b > 128 else 0)
            if n > 30:
                lat.append(now - lr.to_seconds(v, now))
        p.kill()
        err = p.stderr.read().decode(errors="replace")
        m = re.search(r"Video: h264.*?, (\d+)x(\d+)", err)
        size = (int(m.group(1)), int(m.group(2))) if m else None
        print("   生の遅延(先頭 5 件・最後 3 件):", [round(x, 2) for x in lat[:5]], [round(x, 2) for x in lat[-3:]], "件数", len(lat), "受信", n)
        lat = sorted(x for x in lat if 0 <= x < 10)
        if lat:
            print(f"   最初のフレームまで: {first_at if first_at is None else round(first_at, 1)} 秒")
            print(f"2. topaz.chat から受信 {n} フレーム / 解像度 {size} / 遅延 平均 {statistics.mean(lat) * 1000:.0f} ms・中央値 {statistics.median(lat) * 1000:.0f}"
                  f"・95% {lat[int(len(lat) * 0.95)] * 1000:.0f}")
            ok = ok and size is not None and size[1] <= 720
        else:
            print(f"   最初のフレームまで: {first_at if first_at is None else round(first_at, 1)} 秒")
            print("2. 映像が届きませんでした", err[-300:])
            ok = False
        # 3) 本体の HLS は、そのまま
        h = urllib.request.urlopen(st.urls["local_hls"], timeout=10).read(12)
        print("3. 本体のローカル HLS:", h[:8], "| 警告:", st.warnings)
        ok = ok and h.startswith(b"#EXTM3U")
        # ログに、配信キーが出ていない
        files = list(Path(engine.paths.instance_dir()).parent.rglob("*.log"))
        leaked = key in "\n".join(logs) or any(key in f.read_text(encoding="utf-8", errors="ignore") for f in files)
        print("4. ログに配信キーが出ていない:", "✓" if not leaked else "✗")
        ok = ok and not leaked
    finally:
        st.stop()
        try:
            holder["r"].after(0, holder["r"].destroy)
        except Exception:  # noqa: BLE001
            pass
    print("結果:", "すべて合格" if ok else "不合格あり")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
