"""画質の設定ごとに、Windows の MediaFoundation(VRChat の AVPro と同じ土台)で、HLS が再生できるかを調べる。別のポートで、別の配信を立てる。"""
import os
import subprocess
import sys
import tempfile
import time

ROOT = str(__import__("pathlib").Path(__file__).resolve().parent.parent.parent)
sys.path.insert(0, ROOT)
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="mfm-")
import engine  # noqa: E402

engine.PREFERRED_PORTS = (18554, 18888, 18889)
PS1 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mfprobe.ps1")

CASES = [
    ("A recommended 1080p30 6000 high seg0.5", dict(preset="recommended")),
    ("B quality 1080p60 16000 high seg0.5", dict(preset="quality")),
    ("C compat 720p30 3000 main seg1.0", dict(preset="compat")),
    ("D 1080p30 6000 high seg1.0", dict(preset="custom", height=1080, fps=30, bitrate_kbps=6000, segment=1.0, profile="high")),
    ("E 720p30 3000 main seg0.5", dict(preset="custom", height=720, fps=30, bitrate_kbps=3000, segment=0.5, profile="main")),
    ("F 1080p30 6000 main seg0.5", dict(preset="custom", height=1080, fps=30, bitrate_kbps=6000, segment=0.5, profile="main")),
    ("G 720p30 3000 high seg0.5", dict(preset="custom", height=720, fps=30, bitrate_kbps=3000, segment=0.5, profile="high")),
]
only = sys.argv[1:]
for name, kw in CASES:
    if only and name[0] not in only:
        continue
    st = engine.Streamer()
    try:
        st.start(engine.Settings(source="monitor", monitor_index=0, tunnel=False, lan=False, audio_device="", rtsp_tunnel=False, topaz=False, **kw))
        t0 = time.time()
        while st.phase != "live" and time.time() - t0 < 60:
            time.sleep(0.3)
        if st.phase != "live":
            print(name, "-> 開始できず:", st.error, flush=True)
            continue
        time.sleep(6)
        url = st.urls["local_hls"]
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", PS1, "-Url", url, "-Secs", "25"], capture_output=True, text=True, timeout=90)
        line = [l for l in r.stdout.splitlines() if l.startswith("opened=")]
        print(name, "->", line[-1] if line else r.stdout[-200:], flush=True)
    finally:
        st.stop()
        time.sleep(3)
