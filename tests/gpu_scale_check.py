"""手で動かす確認: GPU で縮める方式(gpu_scale)と、元の方式(CPU で縮める)を、本物の取り込みで比べる。ウィンドウと画面の両方。

画面がついていて、ロックされていないときに動かす(ロック中は、ウィンドウも ddagrab の画面も、取り込めない)。
  python tests/gpu_scale_check.py [出力のフォルダ]
試験用のウィンドウ(色の帯・灰色の階段・1 ピクセルの縞・文字・動く印)を主の画面に出して、同じ式(engine の WindowCapture)で 2 通りに取り込み、
動いたか、CPU の時間、2 つの映像の差(PSNR・SSIM)、色の帯の平均の値を出し、見比べる画像(PNG)を保存する。
画面は、GPU = gfxcapture(hmonitor)で縮める、元 = ddagrab + CPU で縮める。マウスの印は、映さない。"""
import ctypes
import ctypes.wintypes as wt
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402

WIN = r'''
import sys, tkinter as tk
W, H = int(sys.argv[1]), int(sys.argv[2])
root = tk.Tk()
root.title("VRCSS-GPU-CHECK")
root.geometry(f"{W}x{H}+10+10")
c = tk.Canvas(root, width=W, height=H, highlightthickness=0, bd=0, bg="#ffffff")
c.pack()
cols = ["#ffffff", "#ffff00", "#00ffff", "#00ff00", "#ff00ff", "#ff0000", "#0000ff", "#000000"]
bw = W // len(cols)
for i, col in enumerate(cols):
    c.create_rectangle(i * bw, 0, (i + 1) * bw, H // 3, fill=col, outline="")
for x in range(0, W, 4):
    v = int(255 * x / W)
    c.create_rectangle(x, H // 3, x + 4, H // 2, fill=f"#{v:02x}{v:02x}{v:02x}", outline="")
for x in range(0, W // 2, 2):
    c.create_line(x, H // 2, x, H * 2 // 3, fill="#000000")
for i in range(6):
    c.create_text(20, H * 2 // 3 + 20 + i * 40, anchor="nw", fill="#202020", font=("Yu Gothic UI", 10 + i * 4),
                  text="VRChat 画面共有 テスト ABCDEFG abcdefg 0123456789")
dot = c.create_rectangle(W - 60, H - 60, W - 20, H - 20, fill="#ff0000", outline="")    # 動く印(取り込みが、くり返し届くように)
state = [0]
def tick():
    state[0] ^= 1
    c.itemconfigure(dot, fill="#ff0000" if state[0] else "#0000ff")
    root.after(16, tick)
root.update()
print(int(root.wm_frame(), 16), flush=True)
tick()
root.after(90000, root.destroy)
root.mainloop()
'''
FRAME_W, FRAME_H, N = 1920, 1080, 300          # 少ないと、ffmpeg の起動の分が、1 枚あたりの CPU の時間に大きく混ざる


def _primary_screen() -> tuple[int, int, int]:
    """試験のウィンドウがある主の画面の (ddagrab の番号, 幅, 高さ)。わからなければ (-1, 0, 0)。"""
    user32 = ctypes.windll.user32
    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    want = user32.MonitorFromPoint(wt.POINT(20, 20), 1)
    for i in range(8):
        h, w, hh = engine.monitor_handle(i)
        if h and h == want:
            return i, w, hh
    return -1, 0, 0


def measure(name: str, wc, out: Path) -> int:
    """N 枚を取り込んで捨て、1 枚あたりの CPU(利用者 + システム)を出す。そのあと、見比べる映像を 30 枚だけ、ファイルに書く。
    PC の使い方で、数は揺れる。何度か動かして比べる。"""
    a = wc._primary_capture_args()
    raw = out / f"{name}.yuv"
    head = ["info" if x == "warning" else x for x in a[:a.index("-fps_mode")]]          # -benchmark の結果は、info で出る
    t0 = time.monotonic()
    r = subprocess.run(head + ["-benchmark", "-frames:v", str(N), "-f", "null", "-"], capture_output=True, text=True,
                       timeout=60, creationflags=engine.CREATE_NO_WINDOW)
    secs = time.monotonic() - t0
    fr = re.findall(r"frame=\s*(\d+)", r.stderr)
    n = int(fr[-1]) if fr else 0
    m = re.search(r"utime=([\d.]+)s stime=([\d.]+)s", r.stderr)
    cpu = float(m.group(1)) + float(m.group(2)) if m else float("nan")
    print(f"[{name}] 動いた: {n == N}({n}/{N} 枚、{secs:.1f} 秒)  CPU {cpu / max(1, n) * 1000:.2f} ms/枚  式: {a[a.index('-i') + 1]}")
    if n == 0:
        print("  ffmpeg:", r.stderr.strip().splitlines()[-3:])
        return 0
    subprocess.run(head + ["-frames:v", "30", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-y", str(raw)], capture_output=True,
                   timeout=60, creationflags=engine.CREATE_NO_WINDOW)
    return raw.stat().st_size // (wc.w * wc.h * 3 // 2) if raw.exists() else 0


def compare(gpu: str, cpu: str, out: Path, ff: str) -> None:
    size = f"{FRAME_W}x{FRAME_H}"
    last = lambda k: ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", size, "-sseof", "-0.05", "-i", str(out / f"{k}.yuv")]
    cmp = subprocess.run([ff, "-hide_banner"] + last(gpu) + last(cpu) +
                         ["-lavfi", "[0:v]crop=iw-200:ih-200:0:0[a];[1:v]crop=iw-200:ih-200:0:0[b];[a][b]ssim;"
                          "[0:v]crop=iw-200:ih-200:0:0[c];[1:v]crop=iw-200:ih-200:0:0[d];[c][d]psnr", "-f", "null", "-"],
                         capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW)
    for line in cmp.stderr.splitlines():
        if "SSIM" in line or "PSNR" in line:
            print("差(動く印と、画面の下の端を除く):", line.split("]")[-1].strip())
    for k in (gpu, cpu):
        subprocess.run([ff, "-hide_banner", "-v", "error"] + last(k) + ["-frames:v", "1", "-y", str(out / f"{k}.png")],
                       creationflags=engine.CREATE_NO_WINDOW)
        stats = subprocess.run([ff, "-hide_banner"] + last(k) + ["-vf", "crop=iw/8:ih/4:0:ih/40,signalstats,metadata=print",
                               "-frames:v", "1", "-f", "null", "-"], capture_output=True, text=True,
                               creationflags=engine.CREATE_NO_WINDOW).stderr
        y = re.search(r"YAVG=([\d.]+)", stats)
        print(f"[{k}] 白い帯の明るさの平均(Y): {y.group(1) if y else '?'}  画像: {out / (k + '.png')}")


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="vrcss-gpu-"))
    out.mkdir(parents=True, exist_ok=True)
    ff = str(engine.BIN / "ffmpeg.exe")
    win = subprocess.Popen([sys.executable, "-c", WIN, "2400", "1300"], stdout=subprocess.PIPE, text=True)
    try:
        hwnd = int(win.stdout.readline())
        time.sleep(1.0)
        cw, ch = engine.window_client_size(hwnd)
        print(f"試験のウィンドウ: {cw}×{ch}")
        got = {}
        for gpu in (True, False):
            wc = engine.WindowCapture.__new__(engine.WindowCapture)
            wc.ffmpeg, wc.hwnd, wc.fps, wc.in_w, wc.in_h, wc.w, wc.h, wc.monitor = ff, hwnd, 60, cw, ch, FRAME_W, FRAME_H, -1
            wc.show_cursor, wc.gpu_scale = False, gpu
            got[gpu] = measure("gpu" if gpu else "cpu", wc, out)
        if all(got.values()):
            compare("gpu", "cpu", out, ff)

        idx, mw, mh = _primary_screen()
        if idx < 0:
            print("画面: 主の画面を確かめられないため、比べません(2 つ目の GPU にも画面がある等)")
        else:
            print(f"画面 {idx}: {mw}×{mh}")
            got = {}
            for gpu in (True, False):
                wc = engine.WindowCapture(ff, 0, 60, FRAME_H, (FRAME_W, FRAME_H), None, monitor=idx, monitor_dim=(mw, mh),
                                          show_cursor=False)
                wc.screen_lookup, wc.gpu_scale = engine.monitor_handle, gpu
                got[gpu] = measure("screen-gpu" if gpu else "screen-cpu", wc, out)
            if all(got.values()):
                compare("screen-gpu", "screen-cpu", out, ff)
        print("見比べ方: 2 つずつの PNG の、細い縞と小さい文字。GPU の方が、ちらつき・にじみが目立たないこと。色の帯の明るさが、ほぼ同じこと。")
    finally:
        win.kill()
        win.wait(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
