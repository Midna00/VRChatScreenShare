"""実機の試験: 映らないときの自動診断。実際の配信(色だけのウィンドウ)を、サーバー経由(HTTP)で診断して、原因が、正しく出るかを確かめる。
  python tests/diag_real.py"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="diag-real-")        # ユーザーの設定に、触れない
import engine  # noqa: E402
import paths  # noqa: E402
import server  # noqa: E402
from tests import follow_real as fr  # noqa: E402
from tests.blackout_real import open_tk  # noqa: E402

results = fr.results


def main() -> int:
    streamer = engine.Streamer()
    app = server.AppServer(streamer, paths.resource_dir() / "ui", server.LogBuffer(), on_quit=lambda: None)
    app.start()
    base = f"http://127.0.0.1:{app.port}"
    H = {"X-Token": app.token, "Content-Type": "application/json"}

    def call(path, body=None):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers=H, method="POST" if body is not None else "GET")
        try:
            return json.loads(urllib.request.urlopen(r, timeout=120).read() or b"{}")
        except urllib.error.HTTPError as e:
            return json.loads(e.read() or b"{}")

    def diagnose(wait=90):
        call("/api/diagnose", {})
        end = time.time() + wait
        while time.time() < end:
            d = call("/api/state")["diagnosis"]
            if d.get("done"):
                return d
            time.sleep(0.5)
        return call("/api/state")["diagnosis"]

    def ids(d):
        return [f["id"] for f in d["findings"]]

    def start(settings):
        base_s = dict(tunnel=False, lan=False, audio_device="", preset="custom", height=720, fps=30, bitrate_kbps=3000)
        base_s.update(settings)
        call("/api/start", {"settings": base_s})
        for _ in range(120):
            time.sleep(0.5)
            if call("/api/state")["phase"] == "live":
                return
        raise RuntimeError("配信が始まりません")

    tk = None
    try:
        # ---- 配信していない ----
        d = call("/api/diagnose", {})
        st = call("/api/state")["diagnosis"]
        fr.record("配信していないときは、「始まっていません」と答える", ids(st) == ["not_live"], str(ids(st)))

        # ---- 健全な配信(色つきのウィンドウ・インターネットには公開していない)----
        tk = open_tk("DG-Win", "green")
        hw = fr.find_hwnd("DG-Win")
        start({"source": "window", "window_hwnd": hw, "window_title": "DG-Win", "window_follow": True})
        time.sleep(18)
        t0 = time.time()
        d = diagnose()
        got = ids(d)
        fr.record("健全な配信: 問題なし(配信する側)と出る", "all_good" in got and not [f for f in d["findings"] if f["level"] in ("bad", "warn")], f"{got}  {time.time() - t0:.0f} 秒")
        fr.record("インターネット未公開が、参考情報として出る", "lan_only" in got, "")
        fr.record("見る側の確認が、出る", "viewer" in got, "")

        # ---- 映像を隠している ----
        call("/api/control", {"action": "hide"})
        time.sleep(2)
        d = diagnose()
        fr.record("映像を隠していると、それが、いちばん上に出る", ids(d)[:1] == ["hidden"], str(ids(d)[:3]))
        fr.record("隠している間の黒を、別の原因(窓が取り込めない)と、取り違えない", not any(i.startswith("black") for i in ids(d)), "")
        call("/api/control", {"action": "hide"})
        time.sleep(3)

        # ---- ミュート ----
        call("/api/control", {"action": "mute"})
        time.sleep(2)
        d = diagnose()
        fr.record("ミュートが、原因として出る", "muted" in ids(d), str(ids(d)[:4]))
        call("/api/control", {"action": "mute"})

        # ---- 自動ブラックアウト ----
        call("/api/blackout", {"enabled": True, "rules": [{"title": "DG-Win", "label": "テスト用"}]})
        time.sleep(1.5)
        d = diagnose()
        fr.record("自動ブラックアウトが、働いているとき、その理由が出る", ids(d)[:1] == ["blackout"], str(ids(d)[:3]))
        call("/api/blackout", {"enabled": False, "rules": []})
        time.sleep(2)
        call("/api/stop", {})
        time.sleep(4)
        fr.close_win(tk)
        tk = None

        # ---- 真っ黒なウィンドウ ----
        black = open_tk("DG-Black", "red")                          # 色の設定上、赤。下で、黒に、置き換える代わりに、黒い窓を、別に作る
        fr.close_win(black)
        import subprocess
        tk = subprocess.Popen([sys.executable, str(ROOT / "tests" / "_tkwin.py"), "DG-Black", "000000", "800", "450"], creationflags=engine.CREATE_NO_WINDOW)
        fr.procs.append(tk)
        hw = fr.find_hwnd("DG-Black")
        start({"source": "window", "window_hwnd": hw, "window_title": "DG-Black", "window_follow": True})
        time.sleep(15)
        d = diagnose()
        fr.record("真っ黒なウィンドウは、「映像がほぼ真っ黒」と、出る(取り込めない場合の、手がかり)", "black_window" in ids(d), str(ids(d)[:4]))
        call("/api/stop", {})
    finally:
        try:
            call("/api/stop", {})
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
        app.stop()
        for p in fr.procs:
            fr.close_win(p)
    bad = [r for r in results if not r[1]]
    print(f"\n結果: {len(results) - len(bad)}/{len(results)} 合格" + ("" if not bad else "  不合格: " + " / ".join(r[0] for r in bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
