"""指定の設定で、別のポートに配信を立てて、URL を書き出し、しばらく保つ。 python mf_hold.py <名前> <秒>"""
import json
import os
import sys
import tempfile
import time

ROOT = str(__import__("pathlib").Path(__file__).resolve().parent.parent.parent)
sys.path.insert(0, ROOT)
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="mfh-")
import engine  # noqa: E402

engine.PREFERRED_PORTS = (18554, 18888, 18889)
CASES = {
    "A": dict(preset="recommended"),
    "B": dict(preset="quality"),
    "C": dict(preset="compat"),
    "D": dict(preset="custom", height=1080, fps=30, bitrate_kbps=6000, segment=1.0, profile="high"),
    "E": dict(preset="custom", height=720, fps=30, bitrate_kbps=3000, segment=0.5, profile="main"),
    "F": dict(preset="custom", height=1080, fps=30, bitrate_kbps=6000, segment=0.5, profile="main"),
    "G": dict(preset="custom", height=720, fps=30, bitrate_kbps=3000, segment=0.5, profile="high"),
}
kw = CASES[sys.argv[1]]
secs = int(sys.argv[2]) if len(sys.argv) > 2 else 90
st = engine.Streamer()
try:
    st.start(engine.Settings(source="monitor", monitor_index=0, tunnel=False, lan=False, audio_device="", rtsp_tunnel=False, topaz=False, **kw))
    t0 = time.time()
    while st.phase != "live" and time.time() - t0 < 60:
        time.sleep(0.3)
    time.sleep(5)
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hold_url.txt"), "w").write(st.urls["local_hls"])
    print("READY", st.urls["local_hls"], flush=True)
    time.sleep(secs)
finally:
    st.stop()
