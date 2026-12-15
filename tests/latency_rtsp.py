"""実機の遅延の測定(RTSP 版)。latency_real.py と同じ時刻の四角を、RTSP(TCP)で受け取って、届いた瞬間との差を測る。
RTSP は、同じ PC か、同じ LAN の人が、VRChat に `rtspt://…` を貼って見るときの経路(インターネット越しの HLS より、ずっと遅れが小さい)。
  python tests/latency_rtsp.py [秒]"""
from __future__ import annotations

import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import latency_real as lr  # noqa: E402

sr = lr.sr
engine = lr.engine


def main() -> int:
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 20
    ready = threading.Event()
    holder: dict = {}
    threading.Thread(target=lr.clock_window, args=(ready, holder), daemon=True).start()
    ready.wait()
    time.sleep(1)
    sr._setup_logging()
    hwnd = next(h for h, t in engine.list_windows() if t == "LATENCY-CLOCK")
    st = engine.Streamer()
    lat = []
    try:
        st.start(engine.Settings(source="window", window_hwnd=hwnd, window_title="LATENCY-CLOCK", tunnel=False, lan=False, audio_device="",
                                 preset="recommended"))
        time.sleep(4)
        ff = engine.find_ffmpeg()
        url = f"rtsp://127.0.0.1:{st.ports.rtsp}/{engine.STREAM_PATH}"
        p = subprocess.Popen([ff, "-hide_banner", "-v", "error", "-fflags", "nobuffer", "-flags", "low_delay", "-rtsp_transport", "tcp", "-i", url,
                              "-an", "-vf", f"crop=iw:ih:0:0,scale={lr.BITS}:1:flags=area,format=gray", "-f", "rawvideo", "-"],
                             stdout=subprocess.PIPE, creationflags=engine.CREATE_NO_WINDOW)
        t_end = time.time() + secs
        n = 0
        while time.time() < t_end:
            buf = p.stdout.read(lr.BITS)
            if len(buf) < lr.BITS:
                break
            now = time.time()
            n += 1
            v = 0
            for b in buf:
                v = (v << 1) | (1 if b > 128 else 0)
            if n > 30:                                   # 最初の数フレームは、捨てる
                lat.append(now - lr.to_seconds(v, now))
        p.kill()
    finally:
        st.stop()
        try:
            holder["r"].after(0, holder["r"].destroy)
        except Exception:  # noqa: BLE001
            pass
    lat = [x for x in lat if 0 <= x < 10]
    if lat:
        lat.sort()
        print(f"RTSP: {len(lat)} フレーム  平均 {statistics.mean(lat) * 1000:.0f} ms / 中央値 {statistics.median(lat) * 1000:.0f} / 95% {lat[int(len(lat) * 0.95)] * 1000:.0f} / 最小 {lat[0] * 1000:.0f}")
    else:
        print("計測できませんでした")
    return 0


if __name__ == "__main__":
    sys.exit(main())
