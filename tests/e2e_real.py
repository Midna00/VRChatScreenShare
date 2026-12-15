"""実機の通し試験(自動テストには含めない)。実際に画面・ウィンドウ・音声を取り込んで配信し、
VRChat と同じ手順の接続テストまで通す。 使い方: python tests/e2e_real.py [--no-tunnel]"""
import json
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import engine  # noqa: E402

use_tunnel = "--no-tunnel" not in sys.argv
proc = subprocess.Popen([sys.executable, "-X", "utf8", "-u", str(ROOT / "main.py"), "--no-window"],
                        stdout=subprocess.PIPE, text=True, encoding="utf-8")
url = ""
for line in proc.stdout:
    if line.startswith("http://127.0.0.1:") and "?t=" in line:
        url = line.strip()
        break
base, token = url.split("/?t=")
H = {"X-Token": token, "Content-Type": "application/json"}


def call(path, body=None):
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 headers=H, method="POST" if body is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


# 取り込み用のテストウィンドウ
ready = threading.Event()


def window():
    r = tk.Tk()
    r.title("e2e-capture-window")
    r.geometry("640x360")
    tk.Label(r, text="e2e", font=("Arial", 48)).pack(expand=True)
    r.after(150000, r.destroy)
    ready.set()
    r.mainloop()


threading.Thread(target=window, daemon=True).start()
ready.wait()
time.sleep(1.5)

# 確認用に、既定の出力デバイスへ小さな音を鳴らす
tone = subprocess.Popen(["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", "10",
                         "-f", "lavfi", "-i", "sine=frequency=440:duration=120"], stdout=subprocess.DEVNULL)

results = []


def run_case(name, settings):
    print(f"\n=== {name}", flush=True)
    print(" start:", call("/api/start", {"settings": settings}).get("ok"), flush=True)
    st = {}
    for _ in range(40):
        time.sleep(1)
        st = call("/api/state")
        if st["phase"] == "idle":
            print(" FAILED to start:", st["error"], flush=True)
            results.append((name, False))
            return
        if st["phase"] == "live" and (not settings.get("tunnel") or "public_hls" in st["urls"]):
            break
    time.sleep(3)
    st = call("/api/state")
    print(" phase:", st["phase"], "| audio:", st["audio"]["mode"], st["audio"]["device"], "| level:", st["audio"]["level_db"],
          "| fps:", st["fps"], "| speed:", st["speed"], "| warnings:", list(st["warnings"]), flush=True)
    call("/api/selftest", {})
    for _ in range(60):
        time.sleep(1)
        t = call("/api/state")["selftest"]
        if t.get("done"):
            break
    for s in t.get("steps", []):
        print("  ", "OK " if s["ok"] else "NG ", s["name"], "-", s["detail"], flush=True)
    ok = bool(t.get("ok")) and st["phase"] == "live"
    results.append((name, ok))
    call("/api/stop", {})
    for _ in range(20):
        time.sleep(0.5)
        if call("/api/state")["phase"] == "idle":
            break


hwnd = next(h for h, t in engine.list_windows() if t.startswith("e2e-capture-window"))
try:
    run_case("画面 + PC の音(自動)", {"source": "monitor", "tunnel": use_tunnel, "audio_device": engine.AUTO_AUDIO})
    run_case("ウィンドウ(hwnd指定) + PC の音(自動) / 互換性優先", {
        "source": "window", "window_hwnd": hwnd, "window_title": "e2e", "tunnel": use_tunnel,
        "audio_device": engine.AUTO_AUDIO, "preset": "compat"})
    run_case("画面 / 音声なし / LAN公開 / 高画質", {"source": "monitor", "tunnel": False, "lan": True,
                                          "audio_device": "", "preset": "quality"})
finally:
    tone.kill()
    try:
        call("/api/quit", {})
    except Exception:
        pass
    time.sleep(2)
    proc.kill()

print("\n==== 結果")
for n, ok in results:
    print(("PASS " if ok else "FAIL ") + n)
sys.exit(0 if all(ok for _, ok in results) and len(results) == 3 else 1)
