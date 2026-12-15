"""実機の確認(Pinggy の無料トンネル越しの RTSP)。実際にインターネットを通る。映すのは、テスト用の時計の窓だけ(自分の画面は映さない)。
  1. トンネルが張れて、リンク(rtspt://….pinggy-free.link:ポート/live)が出る
  2. そのリンクで、映像が届く。遅延を測る(latency_real.py と同じ時刻の四角)
  3. トンネルの向こうから、パスワードなしで配信(publish)しようとしても、断られる(配信の乗っ取りの防止)
  4. ログに、配信のパスワードが出ていない
  python tests/pinggy_real.py [測る秒数]"""
from __future__ import annotations

import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import latency_real as lr  # noqa: E402

sr = lr.sr
engine = lr.engine


def main() -> int:
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 20
    ready = threading.Event()
    holder: dict = {}
    threading.Thread(target=lr.clock_window, args=(ready, holder), daemon=True).start()
    ready.wait()
    time.sleep(1)
    sr._setup_logging()
    hwnd = next(h for h, t in engine.list_windows() if t == "LATENCY-CLOCK")
    logs: list[str] = []
    st = engine.Streamer(log_fn=logs.append)
    ok = True
    try:
        st.start(engine.Settings(source="window", window_hwnd=hwnd, window_title="LATENCY-CLOCK", tunnel=False, lan=False,
                                 audio_device="", preset="recommended", rtsp_tunnel=True))
        t0 = time.time()
        while time.time() - t0 < 60 and "public_rtsp" not in st.urls:
            time.sleep(0.5)
        url = st.urls.get("public_rtsp", "")
        print(f"1. リンク: {url or '(出ませんでした)'}  state={st.rtsp_state}  ({time.time() - t0:.1f} 秒)")
        if not url:
            print("   警告:", st.warnings.get("rtsp_tunnel"))
            return 1
        print("   スナップショット:", st.snapshot()["rtsp_tunnel"])
        ff = engine.find_ffmpeg()
        url = url.replace("rtspt://", "rtsp://")      # ffmpeg は rtspt:// を知らない(-rtsp_transport tcp で同じ)
        p = subprocess.Popen([ff, "-hide_banner", "-v", "error", "-fflags", "nobuffer", "-flags", "low_delay", "-rtsp_transport", "tcp",
                              "-i", url, "-an", "-vf", f"crop=iw:ih:0:0,scale={lr.BITS}:1:flags=area,format=gray", "-f", "rawvideo", "-"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=engine.CREATE_NO_WINDOW)
        lat: list[float] = []
        n = 0
        t_end = time.time() + secs
        while time.time() < t_end:
            buf = p.stdout.read(lr.BITS)
            if len(buf) < lr.BITS:
                break
            now = time.time()
            n += 1
            v = 0
            for b in buf:
                v = (v << 1) | (1 if b > 128 else 0)
            if n > 30:
                lat.append(now - lr.to_seconds(v, now))
        p.kill()
        lat = sorted(x for x in lat if 0 <= x < 10)
        if lat:
            print(f"2. 受信 {n} フレーム / 遅延 平均 {statistics.mean(lat) * 1000:.0f} ms・中央値 {statistics.median(lat) * 1000:.0f}"
                  f"・95% {lat[int(len(lat) * 0.95)] * 1000:.0f}・最小 {lat[0] * 1000:.0f}")
        else:
            print("2. 映像が届きませんでした", p.stderr.read().decode(errors="replace")[:300])
            ok = False

        # 3) 乗っ取り: パスワードなし / まちがったパスワードで、同じ path に配信しようとする
        host_port = url.split("//", 1)[1].split("/", 1)[0]
        for label, cred in (("パスワードなし", ""), ("まちがったパスワード", "pub:wrong@")):
            h = subprocess.run([ff, "-hide_banner", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "3",
                                "-c:v", "mpeg4", "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{cred}{host_port}/live"],
                               capture_output=True, text=True, timeout=40, creationflags=engine.CREATE_NO_WINDOW)
            refused = h.returncode != 0
            print(f"3. 乗っ取り({label}): {'断られた ✓' if refused else '通ってしまった ✗'}  ({(h.stderr or '').strip()[:100]})")
            ok = ok and refused
        time.sleep(1)
        # 乗っ取られていないことを、もう一度、受信して確かめる
        chk = subprocess.run([ff, "-hide_banner", "-v", "error", "-rtsp_transport", "tcp", "-i", url, "-t", "2", "-an", "-f", "null", "-"],
                             capture_output=True, text=True, timeout=40, creationflags=engine.CREATE_NO_WINDOW)
        print(f"   乗っ取り後も、元の配信を受信できる: {'✓' if chk.returncode == 0 else '✗ ' + chk.stderr[:100]}")
        ok = ok and chk.returncode == 0

        # 4) ログに、パスワードが出ていない
        pw = st._pub_pass
        log_text = "\n".join(logs)
        try:
            log_file = Path(engine.paths.instance_dir()).parent
            leaked = pw in log_text or any(pw in f.read_text(encoding="utf-8", errors="ignore")
                                           for f in log_file.rglob("*.log"))
        except Exception:  # noqa: BLE001
            leaked = pw in log_text
        print(f"4. ログにパスワードが出ていない: {'✓' if not leaked else '✗'}")
        ok = ok and not leaked
    finally:
        st.stop()
        try:
            holder["r"].after(0, holder["r"].destroy)
        except Exception:  # noqa: BLE001
            pass
    print("結果:", "すべて合格" if ok else "不合格あり")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
