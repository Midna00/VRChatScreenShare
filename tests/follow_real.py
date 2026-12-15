"""実機の試験: ウィンドウ配信と、自動追従。色だけのウィンドウ(tests/_tkwin.py)を、実際に開閉して、配信の映像の色を、実際に読んで確かめる。
(League of Legends など、実際のゲームは、使わない。ゲームのクライアントとゲームが別のウィンドウ、という構造を、2 つのウィンドウで、まねる)
  python tests/follow_real.py [場面の名前 ...]      場面: single follow_basic priority idle_image no_window resize minimize nofollow live_switch"""
from __future__ import annotations

import ctypes
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import engine  # noqa: E402

FF = engine.find_ffmpeg()
TK = str(Path(__file__).resolve().parent / "_tkwin.py")
NOWIN = engine.CREATE_NO_WINDOW
COLORS = {"red": "FF0000", "green": "00FF00", "blue": "0000FF"}
procs: list[subprocess.Popen] = []
results: list[tuple[str, bool, str]] = []


def open_win(title: str, color: str, w: int = 800, h: int = 450, extra: tuple = ()) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, TK, title, COLORS[color], str(w), str(h), *[str(x) for x in extra]], creationflags=NOWIN)
    procs.append(p)
    return p


def open_anim(title: str, color: str, w: int = 800, h: int = 450) -> subprocess.Popen:
    """動き続けるウィンドウ(色の地に、小さな動く印)。動きのない窓は、取り込みが、フレームを出さない。"""
    p = subprocess.Popen([sys.executable, str(Path(TK).with_name("_tkanim.py")), title, COLORS[color], str(w), str(h)], creationflags=NOWIN)
    procs.append(p)
    return p


def close_win(p: subprocess.Popen) -> None:
    try:
        p.kill()
        p.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def find_hwnd(title: str, wait: float = 10.0) -> int:
    end = time.time() + wait
    while time.time() < end:
        for w in engine.list_window_infos():
            if w["title"] == title:
                return w["hwnd"]
        time.sleep(0.2)
    return 0


def pixels(rtsp: str, grid: int = 3) -> list[tuple[int, int, int]]:
    """配信を読んで、1 枚だけ取り、grid×grid に縮めた色(RGB)。"""
    r = subprocess.run([FF, "-hide_banner", "-v", "error", "-rtsp_transport", "tcp", "-i", rtsp, "-frames:v", "1", "-vf",
                        f"scale={grid}:{grid}:flags=area,format=rgb24", "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=30, creationflags=NOWIN)
    d = r.stdout
    return [(d[i], d[i + 1], d[i + 2]) for i in range(0, grid * grid * 3, 3)] if len(d) == grid * grid * 3 else []


def kind(px: tuple[int, int, int]) -> str:
    r, g, b = px
    if max(r, g, b) < 45:
        return "black"
    if r > 150 and g < 100 and b < 100:
        return "red"
    if g > 150 and r < 100 and b < 100:
        return "green"
    if b > 150 and r < 100 and g < 100:
        return "blue"
    return f"other{px}"


def center_kind(rtsp: str) -> str:
    p = pixels(rtsp)
    return kind(p[4]) if p else "none"


def wait_for(rtsp: str, want: str, secs: float) -> tuple[bool, float, str]:
    t0 = time.time()
    last = ""
    while time.time() - t0 < secs:
        try:
            last = center_kind(rtsp)
        except subprocess.TimeoutExpired:
            last = "timeout"
        if last == want:
            return True, time.time() - t0, last
        time.sleep(0.3)
    return False, time.time() - t0, last


def record(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))
    print(("  ✓ " if ok else "  ✗ ") + name + "  " + detail, flush=True)


def start(**kw) -> engine.Streamer:
    base = dict(source="window", tunnel=False, lan=False, audio_device="", preset="custom", height=720, fps=30, bitrate_kbps=3000)
    base.update(kw)
    st = engine.Streamer()
    st.start(engine.Settings(**base))
    return st


def rtsp_of(st: engine.Streamer) -> str:
    return f"rtsp://127.0.0.1:{st.ports.rtsp}/live"


# ---------------------------------------------------------------- 場面
def scene_single() -> None:
    print("[single] ふつうのウィンドウ配信(追従なし)で、ちゃんと映るか")
    a = open_win("FT-Single", "red")
    hw = find_hwnd("FT-Single")
    st = start(window_hwnd=hw, window_title="FT-Single", window_follow=False)
    try:
        ok, t, last = wait_for(rtsp_of(st), "red", 15)
        record("追従なしで、ウィンドウの色が映る", ok, f"{t:.1f} 秒 ({last})")
        px = pixels(rtsp_of(st), 5)
        record("画面全体が、ウィンドウの色(余白なし)", all(kind(p) == "red" for p in px), str([kind(p) for p in px][:6]))
    finally:
        st.stop()
        close_win(a)


def scene_nofollow() -> None:
    print("[nofollow] 追従なし: ウィンドウを閉じたら、従来どおり、配信が止まる")
    a = open_win("FT-NoFollow", "red")
    hw = find_hwnd("FT-NoFollow")
    st = start(window_hwnd=hw, window_title="FT-NoFollow", window_follow=False)
    try:
        wait_for(rtsp_of(st), "red", 15)
        close_win(a)
        t0 = time.time()
        while time.time() - t0 < 15 and st.phase == "live":
            time.sleep(0.3)
        record("追従なしでは、ウィンドウを閉じると、配信が止まる(従来どおり)", st.phase != "live", f"phase={st.phase} {time.time() - t0:.1f} 秒 error={st.error[:30]}")
    finally:
        st.stop()
        close_win(a)


def scene_follow_basic() -> None:
    print("[follow_basic] 追従あり: 閉じて、開き直す")
    a = open_win("FT-Follow", "red")
    hw = find_hwnd("FT-Follow")
    st = start(window_hwnd=hw, window_title="FT-Follow", window_follow=True, window_rules=[{"title": "FT-Follow"}])
    try:
        ok, t, last = wait_for(rtsp_of(st), "red", 15)
        record("最初に、赤が映る", ok, f"{t:.1f} 秒")
        close_win(a)
        ok, t, last = wait_for(rtsp_of(st), "black", 15)
        record("ウィンドウを閉じると、待機(黒)になる(配信は、続く)", ok and st.phase == "live", f"{t:.1f} 秒 phase={st.phase} warn={'follow' in st.warnings}")
        record("待機中の警告が出る", "follow" in st.warnings and bool((st.snapshot().get('follow') or {}).get('waiting')), st.warnings.get("follow", "")[:30])
        b = open_win("FT-Follow", "green")                 # 同じタイトルで、開き直す(別のプロセス・別のハンドル)
        ok, t, last = wait_for(rtsp_of(st), "green", 20)
        record("開き直すと、自動で見つけて、映す", ok, f"{t:.1f} 秒")
        record("待機の警告が消える", "follow" not in st.warnings, str(st.warnings))
        close_win(b)
        c = open_win("FT-Follow", "blue")
        ok, t, last = wait_for(rtsp_of(st), "blue", 25)
        record("もう一度、閉じて開き直しても、追いかける", ok, f"{t:.1f} 秒 ({last})")
        close_win(c)
    finally:
        st.stop()


def scene_priority() -> None:
    print("[priority] 優先順位: ゲーム(緑)> クライアント(赤)。League of Legends のように、別のウィンドウに分かれている場合")
    client = open_win("FT-Client", "red")
    hw = find_hwnd("FT-Client")
    rules = [{"title": "FT-Game", "label": "ゲーム"}, {"title": "FT-Client", "label": "クライアント"}]
    st = start(window_hwnd=hw, window_title="FT-Client", window_follow=True, window_rules=rules)
    game = None
    try:
        ok, t, _ = wait_for(rtsp_of(st), "red", 15)
        record("クライアントだけのとき、クライアント(赤)が映る", ok, f"{t:.1f} 秒")
        game = open_win("FT-Game", "green")
        ok, t, last = wait_for(rtsp_of(st), "green", 20)
        record("ゲームが開くと、ゲーム(緑)に切り替わる", ok, f"{t:.1f} 秒 ({last})")
        time.sleep(3)
        record("そのまま、ゲームが映り続ける(行ったり来たりしない)", center_kind(rtsp_of(st)) == "green", (st.snapshot().get("follow") or {}).get("title", ""))
        close_win(game)
        ok, t, last = wait_for(rtsp_of(st), "red", 20)
        record("ゲームが終わると、クライアント(赤)に戻る", ok, f"{t:.1f} 秒 ({last})")
        game = open_win("FT-Game", "green")
        ok, t, _ = wait_for(rtsp_of(st), "green", 20)
        record("次の試合でも、ゲームに切り替わる", ok, f"{t:.1f} 秒")
        close_win(client)
        time.sleep(3)
        record("ゲーム中に、クライアントが閉じても、ゲームは映り続ける", center_kind(rtsp_of(st)) == "green", "")
        close_win(game)
        ok, t, _ = wait_for(rtsp_of(st), "black", 15)
        record("両方なくなると、待機(黒)になる", ok, f"{t:.1f} 秒")
    finally:
        st.stop()
        close_win(client)
        if game:
            close_win(game)


def scene_no_window() -> None:
    print("[no_window] ウィンドウが、まだ、ないうちに、配信を始める(ゲームを起動する前)")
    rules = [{"title": "FT-Late"}]
    st = start(window_hwnd=0, window_title="", window_follow=True, window_rules=rules)
    w = None
    try:
        ok, t, last = wait_for(rtsp_of(st), "black", 15)
        record("ウィンドウがなくても、配信が始まり、待機(黒)を映す", ok and st.phase == "live", f"phase={st.phase} {t:.1f} 秒")
        w = open_win("FT-Late", "green")
        ok, t, last = wait_for(rtsp_of(st), "green", 25)
        record("あとから開いたウィンドウを、見つけて、映す", ok, f"{t:.1f} 秒 ({last})")
    finally:
        st.stop()
        if w:
            close_win(w)


def scene_idle_image() -> None:
    print("[idle_image] 待機の画像")
    import idleimage
    with tempfile.TemporaryDirectory() as d:
        png = Path(d) / "blue.png"
        subprocess.run([FF, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=c=0x0000FF:s=640x360", "-frames:v", "1", str(png)], check=True, creationflags=NOWIN)
        ok, err = idleimage.normalize(FF, png.read_bytes(), engine.idle_image_path())
        record("画像を登録できる", ok, err)
        w = None
        rules = [{"title": "FT-Idle"}]
        st = start(window_hwnd=0, window_title="", window_follow=True, window_rules=rules)
        try:
            ok, t, last = wait_for(rtsp_of(st), "blue", 15)
            record("ウィンドウがない間、待機の画像(青)を映す", ok, f"{t:.1f} 秒 ({last})")
            px = pixels(rtsp_of(st), 3)
            record("画像は、縦横比を保って、中央(16:9 同士なので、全面)", all(kind(p) == "blue" for p in px), str([kind(p) for p in px]))
            w = open_win("FT-Idle", "red")
            ok, t, _ = wait_for(rtsp_of(st), "red", 25)
            record("ウィンドウが開くと、ウィンドウに切り替わる", ok, f"{t:.1f} 秒")
            close_win(w)
            ok, t, _ = wait_for(rtsp_of(st), "blue", 15)
            record("閉じると、待機の画像に戻る", ok, f"{t:.1f} 秒")
            engine.idle_image_path().unlink()
            st.refresh_idle_image()
            ok, t, _ = wait_for(rtsp_of(st), "black", 15)
            record("画像を戻す(削除)と、配信中でも、黒になる", ok, f"{t:.1f} 秒")
        finally:
            st.stop()
            if w:
                close_win(w)
            try:
                engine.idle_image_path().unlink()
            except OSError:
                pass


def scene_resize() -> None:
    print("[resize] ウィンドウの大きさ(縦横比)が、配信中に変わる")
    a = open_win("FT-Resize", "red", 960, 540, extra=(16, 500, 700))
    hw = find_hwnd("FT-Resize")
    st = start(window_hwnd=hw, window_title="FT-Resize", window_follow=True, window_rules=[{"title": "FT-Resize"}])
    try:
        ok, t, _ = wait_for(rtsp_of(st), "red", 15)
        first = [kind(p) for p in pixels(rtsp_of(st), 5)]
        record("最初(16:9)は、全面が赤", ok and all(k == "red" for k in first), str(first[:8]) + f" 取り込み {st._wincap.in_w}x{st._wincap.in_h} 枠 {st._wincap.w}x{st._wincap.h}")
        time.sleep(15)                                              # 16 秒後に 500×700(縦長)に変わり、2 秒の確認のあと、枠に収め直す
        px = pixels(rtsp_of(st), 5)
        kinds = [kind(p) for p in px]
        # 縦長のウィンドウを 16:9 の枠に収めると、左右が黒、中央が赤
        mid = kinds[10:15]
        record("縦長に変わると、左右に黒い余白、中央が赤(引き伸ばされない)", mid[0] == "black" and mid[4] == "black" and mid[2] == "red", str(mid))
    finally:
        st.stop()
        close_win(a)


def scene_minimize() -> None:
    print("[minimize] 最小化・元に戻す")
    a = open_win("FT-Min", "red")
    hw = find_hwnd("FT-Min")
    st = start(window_hwnd=hw, window_title="FT-Min", window_follow=True, window_rules=[{"title": "FT-Min"}])
    u32 = ctypes.windll.user32
    try:
        wait_for(rtsp_of(st), "red", 15)
        u32.ShowWindow(hw, 6)                                      # SW_MINIMIZE
        ok, t, _ = wait_for(rtsp_of(st), "black", 15)
        record("最小化すると、止まった映像ではなく、待機(黒)になる", ok, f"{t:.1f} 秒")
        u32.ShowWindow(hw, 9)                                      # SW_RESTORE
        ok, t, _ = wait_for(rtsp_of(st), "red", 20)
        record("元に戻すと、また映る", ok, f"{t:.1f} 秒")
    finally:
        st.stop()
        close_win(a)


def scene_live_switch() -> None:
    print("[live_switch] 配信中に、映すウィンドウを、自分で選び直す(優先順位のルールより、選んだものを優先)")
    client = open_win("FT-Client", "red")
    hw = find_hwnd("FT-Client")
    rules = [{"title": "FT-Game", "label": "ゲーム"}, {"title": "FT-Client", "label": "クライアント"}]
    st = start(window_hwnd=hw, window_title="FT-Client", window_follow=True, window_rules=rules)
    st._dbg_lines = []
    st._log_fn = lambda m: st._dbg_lines.append(f"{time.strftime('%H:%M:%S')} {m}")
    other = game = None
    try:
        ok, t, _ = wait_for(rtsp_of(st), "red", 15)
        record("はじめは、クライアント(赤)が映る", ok, f"{t:.1f} 秒")
        other = open_win("FT-Other", "blue")
        hb = find_hwnd("FT-Other")
        ok, msg = st.switch_window(hb)
        record("配信中に、別のウィンドウ(青)を選べる", ok, msg)
        ok, t, last = wait_for(rtsp_of(st), "blue", 15)
        record("選んだウィンドウ(青)に、切り替わる", ok, f"{t:.1f} 秒 ({last})")
        snap = st.snapshot()
        record("配信は、止まらない(live のまま)・固定中と表示される", snap["phase"] == "live" and (snap["follow"] or {}).get("pinned") is True, str(snap["follow"]))
        game = open_win("FT-Game", "green")
        time.sleep(5)
        ck = center_kind(rtsp_of(st))
        record("優先のゲーム(緑)が開いても、選んだ青を映し続ける", ck == "blue", ck)
        if ck != "blue":
            print("   --- 診断 ---", st.snapshot()["follow"], flush=True)
            for line in list(getattr(st, "_dbg_lines", []))[-14:]:
                print("   ", line, flush=True)
        close_win(other)
        ok, t, last = wait_for(rtsp_of(st), "green", 20)
        record("選んだウィンドウを閉じると、自動の追従(ゲーム=緑)に戻る", ok, f"{t:.1f} 秒 ({last})")
        record("固定は、解除されている", (st.snapshot()["follow"] or {}).get("pinned") is False, "")
        other = open_win("FT-Other", "blue")
        hb = find_hwnd("FT-Other")
        st.switch_window(hb)
        wait_for(rtsp_of(st), "blue", 15)
        ok, msg = st.switch_window(0)
        record("「自動の追従に戻す」で、ゲーム(緑)に戻る", ok, msg)
        ok, t, last = wait_for(rtsp_of(st), "green", 20)
        record("戻したあと、緑が映る", ok, f"{t:.1f} 秒 ({last})")
    finally:
        st.stop()
        for w in (client, other, game):
            if w:
                close_win(w)


def scene_live_monitor() -> None:
    print("[live_monitor] ウィンドウ配信 → 配信中に「画面」へ → ウィンドウへ戻る")
    a = open_win("FT-Mon", "red", 400, 225)
    hw = find_hwnd("FT-Mon")
    st = start(window_hwnd=hw, window_title="FT-Mon", window_follow=True)
    try:
        ok, t, _ = wait_for(rtsp_of(st), "red", 15)
        record("はじめは、ウィンドウ(赤)が映る", ok, f"{t:.1f} 秒")
        ok, msg = st.switch_monitor(0)
        record("配信中に、画面(ディスプレイ 1)へ切り替えられる", ok, msg)
        time.sleep(6)
        px = pixels(rtsp_of(st), 5)
        kinds = [kind(p) for p in px]
        record("画面(デスクトップ)が映る(ウィンドウ全面の赤ではない)", len(set(kinds)) > 1 or kinds[0] != "red", str(kinds[:10]))
        snap = st.snapshot()
        record("配信は続き、画面を映していると表示される", snap["phase"] == "live" and (snap["follow"] or {}).get("monitor") == 0, str(snap["follow"]))
        ok, msg = st.switch_window(hw)
        record("ウィンドウへ、切り替え直せる", ok, msg)
        ok, t, last = wait_for(rtsp_of(st), "red", 20)
        record("ウィンドウ(赤)が、また映る", ok, f"{t:.1f} 秒 ({last})")
        record("画面の表示は、消える", (st.snapshot()["follow"] or {}).get("monitor") is None, "")
    finally:
        st.stop()
        close_win(a)


def scene_live_switch_start() -> None:
    print("[live_switch_start] 「画面」で、切り替えを許して始める → 配信中にウィンドウへ → 閉じると、画面に戻る")
    a = open_win("FT-Start", "green", 400, 225)
    hw = find_hwnd("FT-Start")
    st = start(source="monitor", live_switch=True, monitor_index=0, window_follow=False)
    try:
        time.sleep(8)
        px = pixels(rtsp_of(st), 5)
        kinds = [kind(p) for p in px]
        record("画面で始まり、デスクトップが映る", bool(px) and len(set(kinds)) > 1, str(kinds[:10]))
        snap = st.snapshot()
        record("切り替えられる状態(画面を映している)", (snap["follow"] or {}).get("monitor") == 0, str(snap["follow"]))
        ok, msg = st.switch_window(hw)
        record("配信中に、ウィンドウ(緑)へ切り替えられる", ok, msg)
        ok, t, last = wait_for(rtsp_of(st), "green", 20)
        record("ウィンドウ(緑)が映る", ok, f"{t:.1f} 秒 ({last})")
        close_win(a)
        time.sleep(8)
        snap = st.snapshot()
        record("ウィンドウを閉じると、元の画面に戻る(表示が、画面になる)", (snap["follow"] or {}).get("monitor") == 0, str(snap["follow"]))
        b = open_win("FT-Probe", "blue", 800, 450)                   # デスクトップが暗いので、別の窓を出して、「画面」が映っていることを、色で確かめる
        find_hwnd("FT-Probe")
        time.sleep(5)
        px = pixels(rtsp_of(st), 5)
        record("戻った画面に、いま開いた窓(青)が映る(待機の黒ではない)", bool(px) and any(p[2] > p[0] + 60 and p[2] > p[1] + 60 for p in px), str([kind(p) for p in px][:10]))
        close_win(b)
        record("配信は、ずっと続いている", snap["phase"] == "live", snap["phase"])
    finally:
        st.stop()
        close_win(a)


def cell_kind(rtsp: str, row: int, col: int, grid: int = 8) -> str:
    px = pixels(rtsp, grid)
    return kind(px[row * grid + col]) if px else "none"


def wait_cells(rtsp: str, want: dict, secs: float) -> tuple[bool, float, dict]:
    """want = {(行, 列): 色}。すべて、そうなるまで待つ(8×8 の格子)。"""
    t0 = time.time()
    got: dict = {}
    while time.time() - t0 < secs:
        try:
            px = pixels(rtsp, 8)
        except subprocess.TimeoutExpired:
            px = []
        if px:
            got = {k: kind(px[k[0] * 8 + k[1]]) for k in want}
            if got == want:
                return True, time.time() - t0, got
        time.sleep(0.3)
    return False, time.time() - t0, got


def scene_pip(follow: bool = True) -> None:
    print(f"[pip{'' if follow else '_nofollow'}] ピクチャ・イン・ピクチャ: 2 つ目のウィンドウ(青)を、映像の隅に、小さく重ねる(主は赤)")
    a = open_anim("PIP-Main", "red")                        # 主は、動く窓(動きのない窓だけだと、重ねる映像が、始まらない)
    hw = find_hwnd("PIP-Main")
    st = start(window_hwnd=hw, window_title="PIP-Main", window_follow=follow)
    b = None
    TL, BR = (0, 0), (6, 6)
    try:
        ok, t, _ = wait_for(rtsp_of(st), "red", 20)
        record("はじめは、主のウィンドウ(赤)だけが映る", ok, f"{t:.1f} 秒")
        b = open_win("PIP-Sub", "blue", 500, 300)
        hb = find_hwnd("PIP-Sub")
        ok, msg = st.set_pip(hb, "br", 25)
        record("配信中に、2 つ目のウィンドウを重ねられる", ok, msg)
        ok, t, got = wait_cells(rtsp_of(st), {TL: "red", BR: "blue"}, 25)
        record("右下に青(重ねた窓)、左上は赤(主)のまま", ok, f"{t:.1f} 秒 {got}")
        snap = st.snapshot()
        record("配信は続き、重ねている窓が、表示される", snap["phase"] == "live" and (snap["pip"] or {}).get("hwnd") == hb, str(snap["pip"]))
        ok, msg = st.set_pip(hb, "tl", 25)
        record("隅を、左上に変えられる", ok, msg)
        ok, t, got = wait_cells(rtsp_of(st), {TL: "blue", BR: "red"}, 25)
        record("左上に青、右下は赤になる", ok, f"{t:.1f} 秒 {got}")
        ok, msg = st.set_pip(hw, "br", 25)
        record("映しているウィンドウと同じものは、重ねられない", not ok, msg)
        ok, msg = st.set_pip(0, "br", 25)
        record("外せる", ok, msg)
        ok, t, got = wait_cells(rtsp_of(st), {TL: "red", BR: "red"}, 25)
        record("外すと、主(赤)だけに戻る", ok, f"{t:.1f} 秒 {got}")
        ok, msg = st.set_pip(hb, "br", 25)
        wait_cells(rtsp_of(st), {BR: "blue"}, 25)
        close_win(b)
        b = None
        time.sleep(4)
        snap = st.snapshot()
        record("重ねていた窓を閉じると、自動で外れる(配信は、止まらない)", snap["phase"] == "live" and snap["pip"] is None and "pip" in snap["warnings"], f"{snap['phase']} {snap['pip']} {list(snap['warnings'])}")
        ok, t, got = wait_cells(rtsp_of(st), {TL: "red", BR: "red"}, 25)
        record("そのあとも、主(赤)が、映り続ける", ok, f"{t:.1f} 秒 {got}")
    finally:
        st.stop()
        close_win(a)
        if b:
            close_win(b)


SCENES = {"single": scene_single, "nofollow": scene_nofollow, "follow_basic": scene_follow_basic, "priority": scene_priority,
          "no_window": scene_no_window, "idle_image": scene_idle_image, "resize": scene_resize, "minimize": scene_minimize, "live_switch": scene_live_switch, "live_monitor": scene_live_monitor, "live_switch_start": scene_live_switch_start, "pip": scene_pip, "pip_nofollow": lambda: scene_pip(False)}


def main() -> int:
    import os
    tmp = tempfile.mkdtemp(prefix="follow-real-")
    os.environ["LOCALAPPDATA"] = tmp                       # ユーザーの設定・画像には、触れない
    names = sys.argv[1:] or list(SCENES)
    try:
        for n in names:
            SCENES[n]()
    finally:
        for p in procs:
            close_win(p)
    bad = [r for r in results if not r[1]]
    print(f"\n結果: {len(results) - len(bad)}/{len(results)} 合格" + ("" if not bad else "  不合格: " + " / ".join(r[0] for r in bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
