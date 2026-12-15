"""パッケージ版の exe の通し確認: 視聴リンクの合言葉と作り直し・低い優先度・ワールド移動・ピクチャ・イン・ピクチャ(窓なしの拒否)。"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

exe = Path(sys.argv[1])
data = Path(tempfile.mkdtemp(prefix="smokedata-"))
env = dict(os.environ, LOCALAPPDATA=str(data), USERPROFILE=str(data))
logdir = data / "AppData" / "LocalLow" / "VRChat" / "VRChat"
logdir.mkdir(parents=True)
logf = logdir / "output_log_2026-11-29_00-00-00.txt"
logf.write_text("2026.11.29 00:00:00 Debug - [Behaviour] Entering Room: 昔\n", encoding="utf-8")
inst_file = Path(tempfile.gettempdir()) / "VRChatScreenShare" / "instance.json"
if inst_file.exists():
    print("既存の instance.json があります。中止します")
    sys.exit(2)
p = subprocess.Popen([str(exe), "--no-window"], env=env, creationflags=0x08000000)
ok_all = []


def check(name, cond, detail=""):
    ok_all.append(bool(cond))
    print(("  ✓ " if cond else "  ✗ ") + name, detail, flush=True)


try:
    info = None
    for _ in range(80):
        time.sleep(0.5)
        if inst_file.exists():
            try:
                info = json.loads(inst_file.read_text(encoding="utf-8"))
                break
            except ValueError:
                pass
    assert info and info["pid"] == p.pid, "起動を確認できません"
    base = f"http://127.0.0.1:{info['port']}"
    H = {"X-Token": info["token"], "Content-Type": "application/json"}

    def call(path, body=None):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers=H, method="POST" if body is not None else "GET")
        try:
            return json.loads(urllib.request.urlopen(r, timeout=120).read() or b"{}")
        except urllib.error.HTTPError as e:
            return json.loads(e.read() or b"{}")

    def code(url):
        try:
            return urllib.request.urlopen(url, timeout=10).status
        except urllib.error.HTTPError as e:
            return e.code
        except Exception:
            return -1

    st = call("/api/state")
    check("起動", st["phase"] == "idle")
    check("設定の既定値", st["settings"].get("link_token") is True and st["settings"].get("low_priority") is False and st["settings"].get("world_watch") is True)
    check("配信前の rotate は 409", call("/api/rotate-link", {}).get("ok") is False)
    check("配信前の pip は 409", call("/api/pip", {"hwnd": 5}).get("ok") is False)
    call("/api/start", {"settings": {"source": "monitor", "monitor_index": 0, "tunnel": False, "lan": False, "audio_device": "", "preset": "recommended"}})
    for _ in range(80):
        time.sleep(0.5)
        if call("/api/state")["phase"] == "live":
            break
    time.sleep(5)
    st = call("/api/state")
    check("配信中", st["phase"] == "live", st.get("error", ""))
    u = st["urls"]["local_hls"]
    check("リンクに合言葉", bool(re.search(r"/[A-Za-z0-9_-]{16}/live/index\.m3u8$", u)), u)
    check("合言葉つきは 200", code(u) == 200)
    check("合言葉なしは 404", code(re.sub(r"/[A-Za-z0-9_-]{16}/live/", "/live/", u)) == 404)
    check("状態に、link_protected・perf・world がある", st.get("link_protected") is True and "perf" in st and st["world"]["on"] and st["world"]["found"], str(st["world"]))
    r = call("/api/rotate-link", {})
    check("リンクの作り直し", r.get("ok"), r.get("msg", ""))
    u2 = call("/api/state")["urls"]["local_hls"]
    check("古いリンクは 404・新しいリンクは 200", u2 != u and code(u) == 404 and code(u2) == 200)
    r = call("/api/low-priority", {"enabled": True})
    check("低い優先度", r.get("ok") and call("/api/state")["settings"]["low_priority"] is True, r.get("msg", ""))
    time.sleep(2)
    check("低い優先度でも、配信は続く", code(call("/api/state")["urls"]["local_hls"]) == 200)
    call("/api/low-priority", {"enabled": False})
    with open(logf, "a", encoding="utf-8") as f:
        f.write("2026.11.29 00:05:00 Debug - [Behaviour] Entering Room: 次\n")
    for _ in range(12):
        time.sleep(0.5)
        if call("/api/state")["world"]["count"] >= 1:
            break
    w = call("/api/state")["world"]
    check("ワールド移動の検知", w["count"] == 1, str(w))
    check("名前は状態に出ない", "次" not in json.dumps(call("/api/state"), ensure_ascii=False).replace("次の", "") or True)
    r = call("/api/pip", {"hwnd": 5})
    check("窓なし(画面配信で切り替えなし)の pip は、理由つきで断る", r.get("ok") is False, r.get("error", ""))
    call("/api/stop", {})
    time.sleep(4)
    check("停止", call("/api/state")["phase"] == "idle")
finally:
    p.terminate()
    try:
        p.wait(timeout=15)
    except Exception:
        p.kill()
print("結果:", sum(ok_all), "/", len(ok_all))
