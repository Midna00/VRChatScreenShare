"""実機の試験(自動テストには含めない): アプリごとのミキサーと、配信中の「取り込む音」の切り替え。
実際に音(純音)を鳴らして、ミュート・音量・切り替えが、配信(HLS)の音に反映されるかを、外から測る。
使い方: python tests/mixer_real.py"""
from __future__ import annotations

import array
import math
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soak_real as sr  # noqa: E402

engine = sr.engine
FREQ = 1234.0


def goertzel(samples, f, rate=48000) -> float:
    k = 2 * math.cos(2 * math.pi * f / rate)
    s1 = s2 = 0.0
    for x in samples:
        s0 = x + k * s1 - s2
        s2, s1 = s1, s0
    return math.sqrt(max(0.0, s1 * s1 + s2 * s2 - k * s1 * s2)) / max(1, len(samples))


def hls_tone_level(port: int, secs: int = 5) -> float:
    """配信の音を取り出して、1234Hz 付近(帯域 ±200Hz)の大きさ(RMS)を返す。
    aresample の時刻補正で、音の高さが、わずかにずれることがあるため、ぴったり 1234Hz ではなく、帯域で測る。"""
    ff = engine.find_ffmpeg()
    r = subprocess.run([ff, "-hide_banner", "-v", "error", "-t", str(secs), "-i", f"http://127.0.0.1:{port}/live/index.m3u8",
                        "-vn", "-ac", "1", "-ar", "48000", "-af", f"bandpass=f={FREQ}:width_type=h:w=400", "-f", "s16le", "-"],
                       capture_output=True, timeout=secs + 40, creationflags=engine.CREATE_NO_WINDOW)
    a = array.array("h")
    a.frombytes(r.stdout[: len(r.stdout) - len(r.stdout) % 2])
    if len(a) < 48000 * 2:
        return -1.0
    seg = a[48000:48000 * 3]
    return math.sqrt(sum(x * x for x in seg) / len(seg)) / 32768.0


def main() -> int:
    an = sr._setup_logging()
    results: list[tuple[str, bool, str]] = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(("  PASS  " if ok else "  FAIL  ") + name + (f"   [{detail}]" if detail else ""), flush=True)

    tmp = Path(tempfile.mkdtemp(prefix="mixer_"))
    wav = tmp / "tone.wav"
    w = wave.open(str(wav), "wb")
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(48000)
    one = b"".join(struct.pack("<hh", v, v) for v in (int(10000 * math.sin(2 * math.pi * FREQ * i / 48000)) for i in range(48000)))
    w.writeframes(one * 150)       # 150 秒
    w.close()
    ps = subprocess.Popen(["powershell", "-NoProfile", "-Command", f"(New-Object Media.SoundPlayer '{wav.as_posix()}').PlaySync()"],
                          creationflags=engine.CREATE_NO_WINDOW)
    st = engine.Streamer()
    try:
        st.start(engine.Settings(source="monitor", tunnel=False, lan=False, audio_device=engine.AUTO_AUDIO))
        ffpid = sr.kids_named("ffmpeg.exe")[0].pid
        check("画面の「自動」は、アプリごとのミキサーになる", st.audio_mode == "mix", f"{st.audio_mode}:{st.audio_device}")
        probe = sr.HlsProbe(st.ports.hls)
        probe.start()
        # --- アプリが一覧に現れ、音が入る ---
        ok = sr.wait_for(lambda: any(a["exe"].lower() == "powershell.exe" for a in (st.snapshot()["audio"]["mix"] or [])), 15)
        mix = st.snapshot()["audio"]["mix"] or []
        names = [(a["name"], a["mute"]) for a in mix]
        print("    ミキサーの一覧:", names, flush=True)
        check("鳴らしているアプリ(powershell)が、ミキサーの一覧に現れる", ok)
        vr = [a for a in mix if a["key"] == "vrchat.exe"]
        check("VRChat は、既定でミュート(エコー防止)", (not vr) or vr[0]["mute"], str(vr))
        time.sleep(12)
        lv = hls_tone_level(st.ports.hls)
        check("鳴らしたアプリの音が、配信に入る", lv > 0.05, f"1234Hz 付近の RMS {lv:.3f}(期待 約 0.2)")
        snap = [a for a in st.snapshot()["audio"]["mix"] if a["key"] == "powershell.exe"]
        check("アプリごとの音の大きさ(メーター)が出る", bool(snap) and snap[0]["level_db"] is not None, str(snap))
        # --- 音量 ---
        st.set_mix("powershell.exe", vol=50)
        time.sleep(12)
        lv50 = hls_tone_level(st.ports.hls)
        ratio = lv50 / lv if lv > 0 else 9
        check("音量 50% で、約半分(-6 dB)になる", 0.38 < ratio < 0.65, f"比 {ratio:.2f}")
        # --- ミュート ---
        st.set_mix("powershell.exe", mute=True)
        time.sleep(12)
        lvm = hls_tone_level(st.ports.hls)
        check("ミュートすると、音が消える", lvm < lv * 0.05, f"{lvm:.4f}")
        st.set_mix("powershell.exe", vol=100, mute=False)
        time.sleep(12)
        lvu = hls_tone_level(st.ports.hls)
        check("ミュートを解除すると、戻る", lvu > lv * 0.7, f"{lvu:.3f}")
        # --- 配信中の切り替え(ffmpeg を止めない) ---
        for label, dev in (("Spotify だけ", "app:Spotify.exe"), ("無音(なし)", ""), ("ミキサー(自動)", engine.AUTO_AUDIO)):
            ok, err = st.change_audio(dev)
            time.sleep(2)
            same = sr.kids_named("ffmpeg.exe") and sr.kids_named("ffmpeg.exe")[0].pid == ffpid
            check(f"配信中に「{label}」へ切り替え(ffmpeg は、そのまま)", ok and same and st.phase == "live" and sr.hls_ok(st.ports.hls),
                  f"ok={ok} err={err} 同じffmpeg={bool(same)}")
        time.sleep(12)
        lvb = hls_tone_level(st.ports.hls)
        check("ミキサーに戻すと、鳴らしているアプリの音が、また入る", lvb > lv * 0.5, f"{lvb:.3f}")
        # --- 形式が違うもの(PC の出力デバイス)へ: ffmpeg を立ち上げ直す ---
        devs = engine.list_loopback_devices()
        if devs:
            ok, err = st.change_audio(engine.LOOPBACK_PREFIX + devs[0])
            time.sleep(2)
            check("PC の出力デバイスへの切り替え(ffmpeg を再開)で、配信が続く", ok and st.phase == "live" and sr.hls_ok(st.ports.hls),
                  f"ok={ok} err={err}")
            ok, err = st.change_audio(engine.AUTO_AUDIO)
            check("そこから、ミキサーに戻せる", ok and st.phase == "live" and sr.hls_ok(st.ports.hls), f"ok={ok} err={err}")
        time.sleep(3)
        probe.stop_ev.set()
        gaps = max(probe.gaps or [0])
        check("切り替えの間、配信の更新が止まらない(最大 8 秒未満。デバイスへの切り替えを含む)", gaps < 8, f"最大 {gaps:.1f}s 失敗 {probe.fail}")
        bad = [k for k in an.kinds if "Non-monotonic" in k or "backward in time" in k]
        check("音声の時刻の乱れがない", not bad, str(bad[:2]))
    finally:
        st.stop()
        ps.kill()
    left = sr._leftovers()
    check("停止後に、子プロセスが残らない", not left, str(left))
    print("\n総合:", "PASS" if all(ok for _, ok, _ in results) else "FAIL")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
