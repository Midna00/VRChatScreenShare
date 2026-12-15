"""実機の試験: 見せたくないウィンドウの自動ブラックアウト。色だけのウィンドウ(tests/_tkwin.py)を、実際に開閉して、
配信の映像(エンコード後)を録画し、1 フレームずつ、色を数えて、「何フレーム、漏れたか」を測る。
  python tests/blackout_real.py [場面 ...]      場面: monitor window refuse"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.argv = [sys.argv[0]] + sys.argv[1:]
import engine  # noqa: E402
from tests import follow_real as fr  # noqa: E402

FF = engine.find_ffmpeg()
NOWIN = engine.CREATE_NO_WINDOW
TK = str(Path(__file__).resolve().parent / "_tkwin.py")
FPS = 30


def open_tk(title: str, color: str, w: int = 800, h: int = 450, retitle: str = "") -> subprocess.Popen:
    env = dict(os.environ)
    if retitle:
        env["TKWIN_RETITLE"] = retitle                        # 「秒|新しいタイトル;秒|新しいタイトル」
    p = subprocess.Popen([sys.executable, TK, title, fr.COLORS[color], str(w), str(h)], env=env, creationflags=NOWIN)
    fr.procs.append(p)
    return p


def record(rtsp: str, secs: float, out: Path) -> subprocess.Popen:
    return subprocess.Popen([FF, "-hide_banner", "-v", "error", "-y", "-i", rtsp, "-t", str(secs), "-an", "-c", "copy", "-flush_packets", "1", "-movflags", "+frag_keyframe+empty_moov+default_base_moof", str(out)],
                            creationflags=NOWIN)


def record_ok(rtsp: str, secs: float, out: Path) -> subprocess.Popen:
    """録画を始め、数秒たっても、動いている(すぐ終わっていない)ことを確かめる。すぐ終わったら、やり直す。"""
    for _ in range(4):
        p = record(rtsp, secs, out)
        time.sleep(4)
        if p.poll() is None:
            return p
        out.unlink(missing_ok=True)
    raise RuntimeError("録画を始められません")


def frame_kinds(path: Path, grid: int = 4) -> list[set]:
    """録画の、1 フレームごとに、「どの色が、含まれるか」(red / green / blue。何もなければ、空)。"""
    r = subprocess.run([FF, "-hide_banner", "-v", "error", "-i", str(path), "-vf", f"scale={grid}:{grid}:flags=area,format=rgb24", "-f", "rawvideo", "pipe:1"],
                       capture_output=True, creationflags=NOWIN, timeout=120)
    d = r.stdout
    size = grid * grid * 3
    out = []
    for f in range(len(d) // size):
        kinds = set()
        for i in range(grid * grid):
            rr, gg, bb = d[f * size + i * 3: f * size + i * 3 + 3]
            if rr > 120 and gg < 80 and bb < 80:
                kinds.add("red")
            elif gg > 120 and rr < 80 and bb < 80:
                kinds.add("green")
            elif bb > 120 and rr < 80 and gg < 80:
                kinds.add("blue")
        out.append(kinds)
    return out


def runs(kinds: list[set], name: str) -> list[tuple[float, float]]:
    """name の色が、続いている区間(秒)。"""
    out, start = [], None
    for i, k in enumerate(kinds + [set()]):
        if name in k and start is None:
            start = i
        elif name not in k and start is not None:
            out.append((start / FPS, i / FPS))
            start = None
    return out


# ---------------------------------------------------------------- 場面
def scene_monitor(control: bool = False, exe_rule: bool = False) -> None:
    print("[monitor" + (" 対照(ブラックアウトなし)" if control else "") + (" プログラム名のルール" if exe_rule else "") + "] 「画面」を映している間に、見せたくないウィンドウ(赤)が開く → すぐ隠れる → 閉じると戻る")
    rules = [{"exe": "python3.12.exe", "title": "BO-SECRET", "label": "テスト用の秘密"}] if exe_rule else [{"title": "BO-SECRET", "label": "テスト用の秘密"}]
    st = fr.start(source="monitor", monitor_index=0, blackout=not control, blackout_rules=rules, live_switch=True, preset="custom", fps=FPS, height=720, bitrate_kbps=4000, window_follow=False)
    tmp = Path(tempfile.mkdtemp(prefix="bo-"))
    try:
        time.sleep(7)
        snap = st.snapshot()
        fr.record("切り替えられる取り込み(中継)で、始まる", (snap["follow"] or {}).get("monitor") == 0, str(snap["follow"]))
        if not control:
            fr.record("ルールが、読み込まれている", snap["blackout"]["on"] and snap["blackout"]["rules"] == 1, str(snap["blackout"]))
        rec = record_ok(st.urls["local_hls"], 18, tmp / "m.mp4")
        time.sleep(1)
        secret = open_tk("BO-SECRET", "red")
        time.sleep(1.5)
        snap = st.snapshot()
        if not control:
            fr.record("開いて、1.5 秒後には、隠れている", snap["blackout"]["active"] and snap["hidden"], str(snap["blackout"]))
        time.sleep(2.5)
        fr.close_win(secret)
        time.sleep(4.0)
        snap = st.snapshot()
        if not control:
            fr.record("閉じて、数秒で、戻っている", not snap["hidden"], str(snap["blackout"]))
        ok = open_tk("BO-OK", "blue")
        time.sleep(7)
        rec.wait(timeout=40)
        kinds = frame_kinds(tmp / "m.mp4")
        red, blue = runs(kinds, "red"), runs(kinds, "blue")
        leak = sum(b - a for a, b in red)
        if control:
            fr.record("対照: ブラックアウトなしなら、赤が、長く映る(測り方が、正しい)", leak >= 3.0, f"{leak:.2f} 秒")
            fr.close_win(ok)
            return
        fr.record("録画に、赤(見せたくないウィンドウ)が漏れた時間", leak <= 0.5, f"{leak:.2f} 秒({int(leak * FPS)} フレーム)  区間={[(round(a, 2), round(b, 2)) for a, b in red]}")
        fr.record("戻ったあと、画面(青い窓)が、また映る", bool(blue), f"青の区間={[(round(a, 2), round(b, 2)) for a, b in blue]}")
        fr.close_win(ok)
    finally:
        st.stop()
        fr.close_win(secret) if "secret" in dir() else None


def set_title(hwnd: int, title: str) -> None:
    import ctypes
    ctypes.windll.user32.SetWindowTextW(hwnd, title)             # 別のプロセスの窓のタイトルを、変える(ブラウザのタブが、切り替わる場面を、まねる)


def scene_window() -> None:
    print("[window] 「ウィンドウ」を映している間に、そのタイトルが、見せたくない言葉(GMAIL)に変わる → 隠れる → 戻ると、映る")
    rules = [{"title": "GMAIL", "label": "メール"}]
    safe = open_tk("BO-Safe", "green")
    hw = fr.find_hwnd("BO-Safe")
    st = fr.start(window_hwnd=hw, window_title="BO-Safe", window_follow=True, blackout=True, blackout_rules=rules, preset="custom", fps=FPS, height=720, bitrate_kbps=4000)
    tmp = Path(tempfile.mkdtemp(prefix="bo-"))
    try:
        ok, t, _ = fr.wait_for(fr.rtsp_of(st), "green", 25)
        fr.record("はじめは、安全なタイトルで、映る", ok, f"{t:.1f} 秒")
        time.sleep(2)
        rec = record_ok(st.urls["local_hls"], 26, tmp / "w.mp4")
        time.sleep(2)
        set_title(hw, "BO-GMAIL")                                  # タブが、メールに、切り替わった
        time.sleep(1.2)
        snap = st.snapshot()
        fr.record("タイトルが変わって、1.2 秒後には、隠れている", snap["blackout"]["active"] and snap["hidden"], str(snap["blackout"]))
        time.sleep(4.8)
        set_title(hw, "BO-Safe")                                   # 戻した
        time.sleep(14)
        rec.wait(timeout=60)
        kinds = frame_kinds(tmp / "w.mp4")
        print("   録画:", (tmp / "w.mp4").stat().st_size, "バイト", len(kinds), "フレーム", "最初の数枚:", [sorted(k) for k in kinds[:3]], flush=True)
        green = runs(kinds, "green")
        leak_end = [(a, b) for a, b in green]
        fr.record("緑(窓)が、途中で、途切れる(隠れた)", len(green) >= 2, f"緑の区間={[(round(a, 2), round(b, 2)) for a, b in green]}")
        gap = green[1][0] - green[0][1] if len(green) >= 2 else 0
        fr.record("隠れていた時間が、タイトルが危ない間(約 6 秒)+ 戻りの待ち(2 秒ほど)", 5.0 <= gap <= 13.0, f"{gap:.1f} 秒")
        fr.record("戻ったあと、緑が、また映る", len(green) >= 2 and green[-1][1] - green[-1][0] > 1.0, "")
        snap = st.snapshot()
        fr.record("配信は、ずっと続いている・もう隠れていない", snap["phase"] == "live" and not snap["hidden"], f"{snap['phase']} hidden={snap['hidden']}")
    finally:
        st.stop()
        fr.close_win(safe)


def scene_refuse() -> None:
    print("[refuse] 配信中に、見せたくないウィンドウは、映せない(選べない)")
    rules = [{"title": "BO-SECRET", "label": "秘密"}]
    a = open_tk("BO-Main", "green")
    hw = fr.find_hwnd("BO-Main")
    st = fr.start(window_hwnd=hw, window_title="BO-Main", window_follow=True, blackout=True, blackout_rules=rules)
    secret = None
    try:
        fr.wait_for(fr.rtsp_of(st), "green", 20)
        secret = open_tk("BO-SECRET", "red")
        hs = fr.find_hwnd("BO-SECRET")
        ok, msg = st.switch_window(hs)
        fr.record("見せたくないウィンドウへの切り替えは、断られる", (not ok) and "見せたくない" in msg, msg)
        time.sleep(3)
        fr.record("映像は、緑のまま(赤は映らない)", fr.center_kind(fr.rtsp_of(st)) == "green", fr.center_kind(fr.rtsp_of(st)))
        # 配信中に、ルールを足す(いま映しているウィンドウが、当たる): すぐ、隠れる
        st.set_blackout(True, [{"title": "BO-Main", "exe": "", "cls": "", "label": "メイン"}])
        time.sleep(1.5)
        snap = st.snapshot()
        fr.record("配信中に、ルールを足すと、すぐ、隠れる", snap["blackout"]["active"], str(snap["blackout"]))
        st.set_blackout(False, [])
        time.sleep(1.5)
        fr.record("機能を切ると、すぐ、戻る", not st.snapshot()["hidden"], "")
    finally:
        st.stop()
        fr.close_win(a)
        if secret:
            fr.close_win(secret)


SCENES = {"control": lambda: scene_monitor(True), "exe": lambda: scene_monitor(False, True), "monitor": scene_monitor, "window": scene_window, "refuse": scene_refuse}


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="blackout-real-")
    os.environ["LOCALAPPDATA"] = tmp
    names = sys.argv[1:] or list(SCENES)
    try:
        for n in names:
            SCENES[n]()
    finally:
        for p in fr.procs:
            fr.close_win(p)
    bad = [r for r in fr.results if not r[1]]
    print(f"\n結果: {len(fr.results) - len(bad)}/{len(fr.results)} 合格" + ("" if not bad else "  不合格: " + " / ".join(r[0] for r in bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
