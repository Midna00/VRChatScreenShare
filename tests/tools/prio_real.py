"""ゲームを優先する設定の、実測。CPU を使い切る負荷(ゲームの代わり)を、通常の優先度で動かしながら、配信(libx264)の速度と、負荷の進み方を、比べる。"""
import os
import subprocess
import sys
import tempfile
import threading
import time

ROOT = str(__import__("pathlib").Path(__file__).resolve().parent.parent.parent)
sys.path.insert(0, ROOT)
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="prio-")
import engine  # noqa: E402

BURN = r"""
import sys, time
t_end = time.time() + float(sys.argv[1]); n = 0; last = time.time(); c = 0
while time.time() < t_end:
    for _ in range(20000): n += 1
    c += 1
    now = time.time()
    if now - last >= 1.0:
        print(now, c, flush=True); last = now; c = 0
"""
N = os.cpu_count() or 4


def burners(secs):
    ps = [subprocess.Popen([sys.executable, "-c", BURN, str(secs)], stdout=subprocess.PIPE, text=True, creationflags=engine.CREATE_NO_WINDOW) for _ in range(N)]
    out = []

    def rd(p):
        for line in p.stdout:
            try:
                t, c = line.split()
                out.append((float(t), int(c)))
            except ValueError:
                pass
    ths = [threading.Thread(target=rd, args=(p,), daemon=True) for p in ps]
    for t in ths:
        t.start()
    return ps, out, ths


def run(low, with_stream=True):
    speeds = []
    cpu = None
    st = None
    if with_stream:
        st = engine.Streamer()
        st.start(engine.Settings(source="monitor", monitor_index=0, tunnel=False, lan=False, audio_device="", preset="quality", encoder="auto",
                                 low_priority=low, fps=60, rtsp_tunnel=False, topaz=False))
        t0 = time.time()
        while st.phase != "live" and time.time() - t0 < 90:
            time.sleep(0.3)
        time.sleep(6)
        s0 = st.snapshot()
        print("  配信だけ(負荷なし): 速度", s0["video"].get("speed"), "CPU", s0["perf"]["cpu_pct"], flush=True)
        time.sleep(2.5)
    ps, out, ths = burners(40 if with_stream else 14)
    if with_stream:
        time.sleep(8)
        w0 = time.time()
        for _ in range(10):
            time.sleep(2.0)
            s = st.snapshot()
            sp = s["video"].get("speed")
            if sp:
                speeds.append(float(str(sp).rstrip("x")))
            cpu = s["perf"]["cpu_pct"]
        w1 = time.time()
        st.stop()
    else:
        time.sleep(4)
        w0, w1 = time.time() - 6, time.time()
    for p in ps:
        p.kill()
    for t in ths:
        t.join(timeout=2)
    iters = sum(c for t, c in out if w0 <= t <= w1)
    rate = iters / max(0.1, w1 - w0) / N
    return rate, speeds, cpu


base, _, _ = run(False, with_stream=False)
print(f"負荷だけ(配信なし): 1 プロセスあたり {base:.0f} 回/秒", flush=True)
for low in (False, True):
    rate, speeds, cpu = run(low)
    sp = sum(speeds) / len(speeds) if speeds else float("nan")
    print(f"low_priority={low}: 負荷の進み {rate / base * 100:.0f}% / 配信の速度 平均 {sp:.2f}x(最小 {min(speeds) if speeds else float('nan'):.2f}x) / 配信の CPU {cpu}%", flush=True)
