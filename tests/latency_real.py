"""実機の遅延の測定(自動テストには含めない)。映像の端に、時刻を 16 個の白黒の四角(ビット)で埋め込み、
配信(HLS)から取り出した映像の時刻と、取り出した時刻の差を測る。

  python tests/latency_real.py [window|monitor] [秒] [segment 秒] [preset]

測るのは「配信の端(新しいセグメントが取れるようになった瞬間)の遅れ」。見る人のプレイヤーは、これに加えて、
自分のバッファ(HLS では、通常、セグメント 3 つ分)の遅れが、さらに、かかる。"""
from __future__ import annotations

import http.client
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soak_real as sr  # noqa: E402

engine = sr.engine
BITS = 16
UNIT = 0.01          # 1 ビット = 10 ms 単位。2^16 × 10 ms = 655 秒で一周


def clock_window(ready: threading.Event, holder: dict) -> None:
    r = tk.Tk()
    r.title("LATENCY-CLOCK")
    r.configure(bg="gray")
    r.geometry(f"{BITS * 100}x120+0+0")
    r.attributes("-topmost", True)
    c = tk.Canvas(r, width=BITS * 100, height=120, highlightthickness=0, bg="gray")
    c.pack()
    rects = [c.create_rectangle(i * 100, 0, i * 100 + 100, 120, fill="black", outline="") for i in range(BITS)]
    holder["r"] = r
    state = {"last": -1}

    def tick():
        v = int(time.time() / UNIT) & 0xFFFF
        if v != state["last"]:
            state["last"] = v
            for i in range(BITS):
                c.itemconfig(rects[i], fill="white" if (v >> (BITS - 1 - i)) & 1 else "black")
        r.after(1, tick)
    r.after(1, tick)
    r.update()
    ready.set()
    r.mainloop()


def decode_times(ff: str, seg: bytes, crop: str) -> list[int]:
    """セグメントの全フレームから、埋め込んだ時刻(10 ms 単位の下位 16 ビット)を読む。"""
    with tempfile.NamedTemporaryFile(suffix=".ts", delete=False) as f:
        f.write(seg)
        path = f.name
    try:
        r = subprocess.run([ff, "-hide_banner", "-v", "error", "-i", path, "-an", "-vf", f"{crop},scale={BITS}:1:flags=area,format=gray",
                            "-f", "rawvideo", "-"], capture_output=True, timeout=30, creationflags=engine.CREATE_NO_WINDOW)
    finally:
        Path(path).unlink(missing_ok=True)
    d = r.stdout
    out = []
    for i in range(0, len(d) - BITS + 1, BITS):
        v = 0
        for b in d[i:i + BITS]:
            v = (v << 1) | (1 if b > 128 else 0)
        out.append(v)
    return out


def to_seconds(v16: int, ref: float) -> float:
    """下位 16 ビットから、ref(いまの時刻)に最も近い、絶対時刻を復元する。"""
    period = 65536 * UNIT
    base = (ref // period) * period
    t = base + v16 * UNIT
    while t > ref + 1:
        t -= period
    while t < ref - period + 1:
        t += period
    return t



def apply_variant(name: str) -> None:
    """試験用: 設定を、一時的に差し替えて、遅延への効きを測る(本体のコードは変えない)。
    例: LAT_VARIANT=count3 / low_delay / nvenc_ll / all"""
    parts = set(name.split("+")) if name else set()
    orig_mtx = engine.mediamtx_config
    orig_args = engine.build_ffmpeg_args
    orig_enc = engine._encoder_args

    def mtx(lan, segment, ports):
        cfg = orig_mtx(lan, segment, ports)
        if "llhls" in parts:
            cfg = cfg.replace("hlsVariant: mpegts", "hlsVariant: lowLatency" + chr(10) + "hlsPartDuration: 200ms").replace("hlsSegmentCount: 5", "hlsSegmentCount: 7")
        for n in ("count3", "count4", "count6"):
            if n in parts:
                cfg = cfg.replace("hlsSegmentCount: 5", f"hlsSegmentCount: {n[-1]}")
        return cfg

    def args(*a, **k):
        x = orig_args(*a, **k)
        if "low_delay" in parts:
            i = x.index("-i")
            x[i:i] = ["-fflags", "nobuffer", "-flags", "low_delay"]
            j = x.index("-f", len(x) - 8)
            x[j:j] = ["-flush_packets", "1", "-muxdelay", "0", "-muxpreload", "0"]
        return x

    def enc(e, bitrate, buf, profile):
        r = orig_enc(e, bitrate, buf, profile)
        if e == "h264_nvenc" and "nvenc_ll" in parts:
            r[r.index("-preset") + 1] = "p3"
            r[r.index("-tune") + 1] = "ll"
        if e == "h264_nvenc" and "nvenc_ull" in parts:
            r[r.index("-preset") + 1] = "p1"
            r[r.index("-tune") + 1] = "ull"
        return r
    engine.mediamtx_config, engine.build_ffmpeg_args, engine._encoder_args = mtx, args, enc

    # --- 再生リストの書き換え(中継 HlsProxy で、視聴者に返す直前に)---
    orig_reply = engine.HlsProxy._reply

    def rewrite(text: str) -> str:
        lines = text.splitlines()
        if "td1" in parts:
            lines = [("#EXT-X-TARGETDURATION:1" if l.startswith("#EXT-X-TARGETDURATION") else l) for l in lines]
        if "td0" in parts:
            lines = [("#EXT-X-TARGETDURATION:0" if l.startswith("#EXT-X-TARGETDURATION") else l) for l in lines]
        for n in (2, 3, 4):
            if f"trim{n}" in parts:
                idx = [i for i, l in enumerate(lines) if l.startswith("#EXTINF")]
                drop = max(0, len(idx) - n)
                if drop:
                    cut = idx[drop]                      # EXTINF 行の位置(その前の PROGRAM-DATE-TIME の行も一緒に消す)
                    start = idx[0]
                    # 先頭の「#EXT-X-PROGRAM-DATE-TIME」(あれば)は、残す先頭のセグメントの時刻に付け替える
                    pdt = [i for i in range(len(lines)) if lines[i].startswith("#EXT-X-PROGRAM-DATE-TIME")]
                    new = lines[:start] + lines[cut:]
                    lines = new
                    for i, l in enumerate(lines):
                        if l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                            lines[i] = f"#EXT-X-MEDIA-SEQUENCE:{int(l.split(':')[1]) + drop}"
                    # PROGRAM-DATE-TIME は、消した分(drop 個 × セグメントの長さ)だけ、進める
                    import datetime
                    for i, l in enumerate(lines):
                        if l.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                            d = datetime.datetime.fromisoformat(l.split(":", 1)[1])
                            seg_s = float(next(x for x in lines if x.startswith("#EXTINF")).split(":")[1].rstrip(","))
                            lines[i] = "#EXT-X-PROGRAM-DATE-TIME:" + (d + datetime.timedelta(seconds=drop * seg_s)).isoformat(timespec="milliseconds")
        for k in ("start0", "start1", "start2"):
            if k in parts:
                off = {"start0": "0.0", "start1": "-1.0", "start2": "-2.0"}[k]
                i = next(i for i, l in enumerate(lines) if l.startswith("#EXT-X-TARGETDURATION"))
                lines.insert(i + 1, f"#EXT-X-START:TIME-OFFSET={off},PRECISE=YES")
        return "\n".join(lines) + "\n"

    def reply(h, code, body=b"", ctype="text/plain", extra=None, head=False):
        if body.startswith(b"#EXTM3U") and b"#EXTINF" in body and any(x in parts for x in ("td0", "td1", "trim2", "trim3", "trim4", "start0", "start1", "start2")):
            body = rewrite(body.decode("utf-8")).encode("utf-8")
        return orig_reply(h, code, body, ctype, extra, head)
    engine.HlsProxy._reply = staticmethod(reply)


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "window"
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 30
    seg = float(sys.argv[3]) if len(sys.argv) > 3 else 0.5
    preset = sys.argv[4] if len(sys.argv) > 4 else "recommended"
    import os
    apply_variant(os.environ.get("LAT_VARIANT", ""))
    ready = threading.Event()
    holder: dict = {}
    threading.Thread(target=clock_window, args=(ready, holder), daemon=True).start()
    ready.wait()
    time.sleep(1)
    sr._setup_logging()
    hwnd = next((h for h, t in engine.list_windows() if t == "LATENCY-CLOCK"), 0)
    custom = preset == "custom"
    import os
    use_tunnel = os.environ.get("LAT_TUNNEL") == "1"
    base = dict(tunnel=use_tunnel, lan=False, audio_device="", encoder="auto")
    if mode == "window":
        s = engine.Settings(source="window", window_hwnd=hwnd, window_title="LATENCY-CLOCK", preset=preset, segment=seg, **base)
    else:
        s = engine.Settings(source="monitor", preset=preset, segment=seg, **base)
    if custom:
        s = engine.Settings(**{**s.__dict__, "height": 1080, "fps": 30, "bitrate_kbps": 6000, "segment": seg})
    st = engine.Streamer()
    ff = engine.find_ffmpeg()
    # 四角が写る範囲(ウィンドウ配信: 全体 / 画面配信: 左上の 1600x120。画面の大きさに合わせて割合で切り出す)
    if mode == "window":
        crop = "crop=iw:ih:0:0"
    else:
        import ctypes
        u = ctypes.windll.user32
        mw, mh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        crop = f"crop=iw*{BITS * 100}/{mw}:ih*120/{mh}:0:0"
    lat_first, lat_last, avail_gap = [], [], []
    try:
        st.start(s)
        print(f"配信開始: mode={mode} preset={preset} segment={seg}s encoder={st._ffmpeg_ctx[2]} 実際の設定: {st.settings.fps}fps {st.settings.height}p {st.settings.bitrate_kbps}kbps seg={st.settings.segment}", flush=True)
        time.sleep(5)
        base_path = f"/{engine.STREAM_PATH}/"
        pub_host = None
        if use_tunnel:
            for _ in range(90):
                if st.urls.get("public_hls"):
                    break
                time.sleep(1)
            u = st.urls.get("public_hls", "")
            print("公開リンクの準備:", "できた" if u else "できなかった", flush=True)
            if u:
                import urllib.parse
                pub_host = urllib.parse.urlparse(u).hostname
                time.sleep(3)

        def conn():
            if pub_host:
                return http.client.HTTPSConnection(pub_host, timeout=10)
            return http.client.HTTPConnection("127.0.0.1", st.ports.hls, timeout=5)
        seen = set()
        t_end = time.time() + secs
        last_avail = None
        while time.time() < t_end:
            try:
                c = conn()
                c.request("GET", base_path + "index.m3u8")
                txt = c.getresponse().read().decode("utf-8", "replace")
                var = next((l for l in txt.splitlines() if l and not l.startswith("#")), None)
                if var and var.endswith(".m3u8"):
                    c.request("GET", base_path + var)
                    txt = c.getresponse().read().decode("utf-8", "replace")
                segs = [l for l in txt.splitlines() if l and not l.startswith("#")]
                if segs and segs[-1] not in seen:
                    t_avail = time.time()
                    name = segs[-1]
                    seen.add(name)
                    c.request("GET", base_path + name)
                    data = c.getresponse().read()
                    times = decode_times(ff, data, crop)
                    if times:
                        first = t_avail - to_seconds(times[0], t_avail)
                        last = t_avail - to_seconds(times[-1], t_avail)
                        if 0 <= last < 30:
                            lat_first.append(first)
                            lat_last.append(last)
                    if last_avail is not None:
                        avail_gap.append(t_avail - last_avail)
                    last_avail = t_avail
                c.close()
            except Exception as e:  # noqa: BLE001
                print("  取得の失敗:", type(e).__name__, e)
            time.sleep(0.05)
        # 再生リスト: 目標の長さ・セグメント数
        c = http.client.HTTPConnection("127.0.0.1", st.ports.hls, timeout=5)
        c.request("GET", base_path + "index.m3u8")
        t = c.getresponse().read().decode("utf-8", "replace")
        var = next((l for l in t.splitlines() if l and not l.startswith("#")), "")
        c.request("GET", base_path + var)
        pl = c.getresponse().read().decode("utf-8", "replace")
        print("再生リスト(先頭):", " | ".join(l for l in pl.splitlines()[:8]))
        print("セグメント数:", pl.count("#EXTINF"), "目標の長さ:", re.findall(r"TARGETDURATION:(\d+)", pl))
    finally:
        st.stop()
        try:
            holder["r"].after(0, holder["r"].destroy)
        except Exception:  # noqa: BLE001
            pass

    def pct(a, p):
        a = sorted(a)
        return a[min(len(a) - 1, int(len(a) * p))]
    if lat_last:
        print(f"\n計測: {len(lat_last)} 個のセグメント")
        print(f"  最新フレームの遅れ(セグメントが取れる瞬間): 平均 {statistics.mean(lat_last) * 1000:.0f} ms / 中央値 {statistics.median(lat_last) * 1000:.0f} / 95% {pct(lat_last, 0.95) * 1000:.0f} / 最小 {min(lat_last) * 1000:.0f}")
        print(f"  セグメント先頭フレームの遅れ(プレイヤーが先頭から再生した場合の下限): 平均 {statistics.mean(lat_first) * 1000:.0f} ms / 95% {pct(lat_first, 0.95) * 1000:.0f}")
        print(f"  セグメントの出る間隔: 平均 {statistics.mean(avail_gap) * 1000:.0f} ms")
    else:
        print("計測できませんでした")
    return 0


if __name__ == "__main__":
    sys.exit(main())
