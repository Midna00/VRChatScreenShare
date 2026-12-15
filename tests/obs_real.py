"""実機の試験(OBS を参考に足した機能): 録画・リプレイバッファ・「映像を隠す」。
  python tests/obs_real.py [場面 ...]      場面: record hide_follow hide_nofollow fx
保存先(ビデオフォルダ)は、一時フォルダに替える。ユーザーの設定・ファイルには、触れない。"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import follow_real as fr  # noqa: E402

engine, recorder = fr.engine, fr.engine.recorder
FF = fr.FF
results = fr.results
record = fr.record


def info(path: Path) -> tuple[float, str, str]:
    t = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True, creationflags=engine.CREATE_NO_WINDOW).stderr
    d = re.search(r"Duration: (\d+):(\d+):([\d.]+)", t)
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else -1
    return dur, (re.search(r"Video: (\w+)", t) or [0, ""])[1], (re.search(r"Audio: (\w+)", t) or [0, ""])[1]


def scene_record() -> None:
    print("[record] 録画とリプレイバッファ(テスト映像 + テスト音)")
    out = Path(tempfile.mkdtemp(prefix="obs-real-videos-"))
    recorder.videos_dir = lambda: out                        # 保存先を、一時フォルダに替える
    st = engine.Streamer()
    try:
        st.start(engine.Settings(source="test", tunnel=False, lan=False, audio_device=engine.AUTO_AUDIO, preset="custom", height=720, fps=30,
                                 bitrate_kbps=3000, record=True, replay_seconds=15))
        t0 = time.time()
        while time.time() - t0 < 30 and st._rec.state != "ok":
            time.sleep(0.4)
        record("録画が始まる", st._rec.state == "ok", f"state={st._rec.state} {time.time() - t0:.1f} 秒 file={st._rec_file}")
        time.sleep(14)
        v = st.snapshot()["rec"]
        record("状態に、録画中・経過時間が出る", v["recording"] and v["elapsed"] >= 10, str({k: v[k] for k in ("recording", "elapsed", "replay", "file")}))
        ok, why = st.save_replay()
        record("リプレイの保存を、受け付ける", ok, why)
        t0 = time.time()
        while time.time() - t0 < 20 and st._replay_saved == 0:
            time.sleep(0.2)
        files = sorted(out.glob("replay-*.mp4"))
        dur, vc, ac = info(files[0]) if files else (-1, "", "")
        record("リプレイの MP4 ができる(約 15 秒・映像と音声つき)", bool(files) and 10 <= dur <= 22 and vc == "h264" and ac == "aac", f"{dur:.1f} 秒 {vc} {ac} 保存に {time.time() - t0:.1f} 秒")
        rec = sorted(p for p in out.glob("*.mp4") if not p.name.startswith("replay-"))
        record("録画ファイルが、書かれている(書き込み中でも読める)", bool(rec) and info(rec[0])[0] > 8, f"{info(rec[0])[0]:.1f} 秒" if rec else "なし")
        before = list(st._replay_dir.glob("rb_*.ts"))
        time.sleep(30)
        after = list(st._replay_dir.glob("rb_*.ts"))
        record("リプレイの輪は、古いものが消えて、増え続けない", len(after) <= 15 // recorder.SEGMENT_SEC + 8, f"{len(before)} → {len(after)} 個")
        ring = st._replay_dir
    finally:
        st.stop()
    time.sleep(1)
    rec = sorted(p for p in out.glob("*.mp4") if not p.name.startswith("replay-"))
    record("止めたあと、録画は、最後まで再生できる", bool(rec) and info(rec[0])[0] > 35 and info(rec[0])[2] == "aac", f"{info(rec[0])[0]:.1f} 秒" if rec else "なし")
    record("止めたあと、リプレイの一時ファイルが消える", not list(ring.glob("rb_*.ts")) if ring.exists() else True, "")


def scene_hide(follow: bool) -> None:
    label = "追従あり" if follow else "追従なし"
    print(f"[hide] 映像を隠す・戻す({label})")
    a = fr.open_win("FT-Hide", "red")
    hw = fr.find_hwnd("FT-Hide")
    st = fr.start(window_hwnd=hw, window_title="FT-Hide", window_follow=follow, window_rules=[{"title": "FT-Hide"}] if follow else [])
    try:
        ok, t, _ = fr.wait_for(fr.rtsp_of(st), "red", 15)
        record(f"({label}) 最初は、ウィンドウが映る", ok, f"{t:.1f} 秒")
        r = st.control("hide")
        ok, t, _ = fr.wait_for(fr.rtsp_of(st), "black", 10)
        record(f"({label}) 「隠す」で、黒(待機)になる。配信は、止まらない", r[0] and ok and st.phase == "live", f"{r} {t:.1f} 秒")
        time.sleep(4)
        record(f"({label}) 隠している間、ウィンドウが開いたままでも、隠れたまま", fr.center_kind(fr.rtsp_of(st)) == "black" and st.phase == "live", "")
        r = st.control("hide")
        ok, t, _ = fr.wait_for(fr.rtsp_of(st), "red", 20)
        record(f"({label}) 「戻す」で、ウィンドウが、また映る", r[0] and ok, f"{r} {t:.1f} 秒")
    finally:
        st.stop()
        fr.close_win(a)


def scene_fx() -> None:
    print("[fx] 映像の補正が、実際の配信に、効いているか(赤い窓)")
    a = fr.open_win("FT-Fx", "red")
    hw = fr.find_hwnd("FT-Fx")
    res = {}
    try:
        for name, kw in (("なし", {}), ("彩度 0", {"fx_saturation": 0}), ("明るさ -40", {"fx_brightness": -40})):
            st = fr.start(window_hwnd=hw, window_title="FT-Fx", window_follow=False, **kw)
            try:
                fr.wait_for(fr.rtsp_of(st), "red" if not kw else "", 1) if False else time.sleep(5)
                px = fr.pixels(fr.rtsp_of(st), 3)[4]
                res[name] = px
                print("   ", name, px)
            finally:
                st.stop()
        r0, g0, b0 = res["なし"]
        rs, gs, bs = res["彩度 0"]
        rb, gb, bb = res["明るさ -40"]
        record("彩度 0 にすると、赤が、灰色になる", abs(rs - gs) < 25 and abs(gs - bs) < 25 and r0 > 150, f"なし{res['なし']} → 彩度0 {res['彩度 0']}")
        record("明るさを下げると、赤が、暗くなる", rb < r0 - 30, f"{r0} → {rb}")
    finally:
        fr.close_win(a)


SCENES = {"record": scene_record, "hide_follow": lambda: scene_hide(True), "hide_nofollow": lambda: scene_hide(False), "fx": scene_fx}


def main() -> int:
    os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="obs-real-")
    try:
        for n in (sys.argv[1:] or list(SCENES)):
            SCENES[n]()
    finally:
        for p in fr.procs:
            fr.close_win(p)
    bad = [r for r in results if not r[1]]
    print(f"\n結果: {len(results) - len(bad)}/{len(results)} 合格" + ("" if not bad else "  不合格: " + " / ".join(r[0] for r in bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
