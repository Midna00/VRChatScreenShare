"""実機の通し確認: 視聴リンクの合言葉・作り直し(本物の配信サーバー)、ワールド移動の検知(合成したログ)、優先度の切り替え(本物の ffmpeg)。
    python tests/link_real.py [tunnel]
`tunnel` を付けると、Cloudflare の外部リンクでも、古いリンクが見られなくなることを確かめる(インターネットが要る)。"""
import http.client
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="link-real-")
import engine  # noqa: E402
import vrcworld  # noqa: E402

results = []


def record(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'✓' if ok else '✗'} {name}  {detail}", flush=True)


def fetch(url, timeout=10):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "link-real"}), timeout=timeout) as r:
            return r.status, r.read(4096)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:  # noqa: BLE001
        return -1, str(e).encode()


def wait_playlist(url, secs=30):
    end = time.time() + secs
    while time.time() < end:
        st, body = fetch(url)
        if st == 200 and body.startswith(b"#EXTM3U"):
            return True
        time.sleep(0.5)
    return False


def child_playlist(url):
    """マスターの中の、子の再生リストの URL(合言葉のついた、同じ道筋)。"""
    st, body = fetch(url)
    for line in body.decode("utf-8", "replace").splitlines():
        if line and not line.startswith("#"):
            return url.rsplit("/", 1)[0] + "/" + line
    return ""


def scene_link(tunnel: bool) -> None:
    print(f"[link] 視聴リンクの合言葉と作り直し{'(外部リンクも)' if tunnel else ''}")
    world_dir = Path(tempfile.mkdtemp(prefix="vrcworld-real-"))
    (world_dir / "output_log_2026-11-28_00-00-00.txt").write_text("2026.11.28 00:00:00 Debug - [Behaviour] Entering Room: 昔のワールド\n", encoding="utf-8")
    st = engine.Streamer()
    logged = []
    st._log_fn = logged.append
    st._world_dir = world_dir
    st.start(engine.Settings(source="monitor", monitor_index=0, tunnel=tunnel, lan=False, audio_device="", preset="recommended", rtsp_tunnel=False, topaz=False))
    try:
        t0 = time.time()
        while st.phase != "live" and time.time() - t0 < 60:
            time.sleep(0.3)
        record("配信が始まる", st.phase == "live", st.error)
        if tunnel:
            end = time.time() + 70
            while time.time() < end and "public_hls" not in st.urls:
                time.sleep(0.5)
        u = dict(st.urls)
        local = u["local_hls"]
        tok = re.search(r"/([A-Za-z0-9_-]{16})/live/", local)
        record("リンクに合言葉が入っている", bool(tok), local)
        record("合言葉つきのリンクで、再生リストが取れる", wait_playlist(local), "")
        child = child_playlist(local)
        record("子の再生リストも、同じ道筋で取れる", bool(child) and fetch(child)[0] == 200, child.rsplit("/", 2)[-2:] if child else "")
        no_tok = re.sub(r"/[A-Za-z0-9_-]{16}/live/", "/live/", local)
        record("合言葉なしのリンクは、404", fetch(no_tok)[0] == 404, str(fetch(no_tok)[0]))
        wrong = re.sub(r"/[A-Za-z0-9_-]{16}/live/", "/AAAAAAAAAAAAAAAA/live/", local)
        record("まちがった合言葉は、404", fetch(wrong)[0] == 404)
        pub_old = u.get("public_hls")
        if tunnel:
            record("外部リンクで、再生リストが取れる", bool(pub_old) and fetch(pub_old, 20)[0] == 200, str(pub_old)[:60])
        ok, msg = st.rotate_link()
        record("リンクを作り直せる", ok, msg)
        new_local = st.urls["local_hls"]
        record("リンクが変わる", new_local != local)
        record("古いリンクは、すぐ 404", fetch(local)[0] == 404)
        record("古い子の再生リストも、404", fetch(child)[0] == 404)
        record("新しいリンクで、再生リストが取れる", wait_playlist(new_local, 15))
        if tunnel:
            new_pub = st.urls.get("public_hls")
            record("外部リンクも変わる(名前の部分は、同じ)", bool(new_pub) and new_pub != pub_old and new_pub.split("/")[2] == pub_old.split("/")[2])
            time.sleep(3)
            record("外部の古いリンクは、404(インターネット経由)", fetch(pub_old, 20)[0] == 404, str(fetch(pub_old, 20)[0]))
            record("外部の新しいリンクで、取れる", fetch(new_pub, 20)[0] == 200)
        record("作り直しの警告が出る", "url_changed" in st.snapshot()["warnings"])

        # ワールド移動(合成したログに、行を足す。VRChat そのものは、動かさない)
        w0 = st.snapshot()["world"]
        record("ワールドの見張りが動いている", w0["on"] and w0["found"] and w0["count"] == 0, str(w0))
        log = world_dir / "output_log_2026-11-28_00-00-00.txt"
        with open(log, "a", encoding="utf-8") as f:
            f.write("2026.11.28 00:10:00 Debug - [Behaviour] Joining wrld_0000:1\n2026.11.28 00:10:01 Debug - [Behaviour] Entering Room: 次のワールド\n")
        end = time.time() + 6
        while time.time() < end and st.snapshot()["world"]["count"] < 1:
            time.sleep(0.2)
        w1 = st.snapshot()["world"]
        record("ワールドが変わると、回数が増える", w1["count"] == 1 and w1["at"] > 0, str(w1))
        record("ワールドの名前は、状態に出ない", "次のワールド" not in str(st.snapshot()))
        record("ワールドの名前は、ログに出ない", "次のワールド" not in " ".join(logged))

        # 優先度
        ff = st._procs.get("ffmpeg")
        pid = ff.pid if ff else 0
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x1000, False, pid)
        record("はじめは、通常の優先度", k32.GetPriorityClass(h) == engine.NORMAL_PRIORITY_CLASS)
        st.set_low_priority(True)
        record("配信中に、低い優先度にできる", k32.GetPriorityClass(h) == engine.BELOW_NORMAL_PRIORITY_CLASS, hex(k32.GetPriorityClass(h)))
        time.sleep(3)
        record("そのあとも、配信は続く", st.phase == "live" and wait_playlist(st.urls["local_hls"], 10))
        st.set_low_priority(False)
        record("戻せる", k32.GetPriorityClass(h) == engine.NORMAL_PRIORITY_CLASS)
        time.sleep(3)
        perf = st.snapshot()["perf"]
        record("配信の CPU の割合が出る", perf["cpu_pct"] is not None and 0 <= perf["cpu_pct"] <= 100, str(perf))
        k32.CloseHandle(ctypes.c_void_p(h))
    finally:
        st.stop()


if __name__ == "__main__":
    scene_link("tunnel" in sys.argv[1:])
    bad = [r for r in results if not r[1]]
    print(f"\n結果: {len(results) - len(bad)}/{len(results)} 合格" + ("" if not bad else "  不合格: " + " / ".join(r[0] for r in bad)))
    sys.exit(1 if bad else 0)
