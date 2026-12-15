"""実機の長時間・異常系の試験(自動テストには含めない)。実際の ffmpeg / MediaMTX / Spotify の音で配信を動かし、
配信の健全性を、外から測る。 使い方:  python tests/soak_real.py <シナリオ> [分]

シナリオ:
  music [分]     音楽モード。曲・ジャケット(大きさ・形式・壊れた画像)・曲名・歌詞を、次々に変えながら流し続ける
  monitor [分]   画面の配信(音は Spotify のみ)
  idle [分]      Spotify が起動していない(音が来ない)状態で、配信が止まらないか
  chaos          子プロセスを、わざと落とす(proccap / ffmpeg / MediaMTX)。止まり方・後始末・再開を確かめる
  cycle [回]     開始と停止を繰り返す。残るプロセス・ポート・メモリを確かめる
  viewers [分]   視聴者を多数にして、同時に取得する

使用中のアプリ(既定のポート)と衝突しないよう、別のポートで動かす。Spotify の再生は操作しない(曲の切り替えは、模擬)。"""
from __future__ import annotations

import collections
import http.client
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import engine  # noqa: E402

BENIGN = re.compile(r"Guessed Channel Layout|forced_idr|RTP packets are too big|Resumed reading at pts [\d.]+ with rate 1.050 after a lag of "
                    r"(0\.\d+|1\.\d+)s|Thank you for trying|ICMP proxy|CONNECTIVITY|precheck|Settings:|Version|GOOS|Generated Connector|"
                    r"Initial protocol|Starting metrics|Tunnel connection|DNS|UDP|TCP|Cloudflare API|SUMMARY|Registered|Requesting|quick Tunnel|"
                    r"https://[-a-z0-9]+\.trycloudflare|Cannot determine|does not support loading|\+---")


def norm(s: str) -> str:
    s = re.sub(r"0x[0-9a-fA-F]+|@ [0-9a-f]{8,}", "#", s)
    return re.sub(r"\d+(\.\d+)?", "#", s)[:140]


class Anomalies(logging.Handler):
    """エンジンのログ(ffmpeg / MediaMTX / proccap の出力を含む)から、異常の疑いがある行を集める。"""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.kinds: collections.Counter = collections.Counter()
        self.first: dict[str, str] = {}
        self.mu = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        m = record.getMessage()
        flag = False
        if record.levelno >= logging.WARNING and "vrcshare" in record.name:
            flag = True
        if m.startswith("[ffmpeg]") or m.startswith("[proccap]"):
            flag = not BENIGN.search(m) and ("proccap] ready" not in m) and ("proccap] waiting" not in m)
        elif m.startswith("[mediamtx]"):
            flag = bool(re.search(r"\b(WAR|ERR)\b", m)) and "RTP packets are too big" not in m
        elif m.startswith("[cloudflared]"):
            flag = bool(re.search(r"\bERR\b", m))
        if flag:
            k = norm(m)
            with self.mu:
                self.kinds[k] += 1
                self.first.setdefault(k, time.strftime("%H:%M:%S ") + m[:200])


class HlsProbe(threading.Thread):
    """視聴者と同じ手順で、再生リストと最新のセグメントを取り続け、更新が止まる時間を測る。"""

    def __init__(self, port: int, host_hdr: str = "") -> None:
        super().__init__(daemon=True)
        self.port = port
        self.stop_ev = threading.Event()
        self.fail = 0
        self.polls = 0
        self.seq_last = -1
        self.t_last_adv = time.time()
        self.gaps: list[float] = []
        self.seg_ok = 0
        self.seg_fail = 0
        self.seg_dur: list[float] = []
        self.big_gaps: list[tuple[str, float]] = []
        self.errors: collections.Counter = collections.Counter()

    def _get(self, path: str):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.request("GET", path)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def run(self) -> None:
        base = f"/{engine.STREAM_PATH}/"
        while not self.stop_ev.is_set():
            time.sleep(0.5)
            self.polls += 1
            try:
                st, body = self._get(base + "index.m3u8")
                txt = body.decode("utf-8", "replace")
                if st == 200 and "#EXT-X-STREAM-INF" in txt:
                    var = next(l for l in txt.splitlines() if l and not l.startswith("#"))
                    st, body = self._get(base + var)
                    txt = body.decode("utf-8", "replace")
                if st != 200 or not txt.startswith("#EXTM3U"):
                    self.fail += 1
                    self.errors[f"playlist HTTP {st}"] += 1
                    continue
                m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", txt)
                seq = int(m.group(1)) if m else -1
                segs = [l for l in txt.splitlines() if l and not l.startswith("#")]
                durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", txt)]
                now = time.time()
                if seq > self.seq_last:
                    if self.seq_last >= 0:
                        self.gaps.append(now - self.t_last_adv)
                        if now - self.t_last_adv > 2.5:
                            self.big_gaps.append((time.strftime("%H:%M:%S"), round(now - self.t_last_adv, 1)))
                    self.seq_last, self.t_last_adv = seq, now
                    if durs:
                        self.seg_dur.append(durs[-1])
                    if segs:
                        sst, sbody = self._get(base + segs[-1])
                        if sst == 200 and len(sbody) > 1000:
                            self.seg_ok += 1
                        else:
                            self.seg_fail += 1
                            self.errors[f"segment HTTP {sst} len {len(sbody)}"] += 1
            except Exception as e:  # noqa: BLE001
                self.fail += 1
                self.errors[type(e).__name__ + ": " + str(e)[:60]] += 1

    def stall_now(self) -> float:
        return time.time() - self.t_last_adv


class ProcSampler(threading.Thread):
    def __init__(self, st: engine.Streamer) -> None:
        super().__init__(daemon=True)
        self.st = st
        self.stop_ev = threading.Event()
        self.rows: list[dict] = []
        self.me = psutil.Process()

    def run(self) -> None:
        while not self.stop_ev.is_set():
            try:
                kids = self.me.children(recursive=True)
                names = collections.Counter(k.name().lower() for k in kids)
                rss_kids = sum(k.memory_info().rss for k in kids) / 1e6
                d = engine.paths.instance_dir()
                self.rows.append({
                    "t": time.time(), "rss": self.me.memory_info().rss / 1e6, "thr": self.me.num_threads(),
                    "hnd": self.me.num_handles(), "kids": dict(names), "rss_kids": rss_kids,
                    "files": sum(1 for _ in d.iterdir()), "cpu_kids": sum(k.cpu_percent(None) for k in kids)})
            except Exception:  # noqa: BLE001
                pass
            self.stop_ev.wait(10)


def decode_check(port: int, secs: int = 10) -> tuple[list[str], str]:
    """配信を、プレイヤーと同じように、実際にデコードして、警告を集める。"""
    ff = engine.find_ffmpeg()
    r = subprocess.run([ff, "-hide_banner", "-v", "info", "-t", str(secs), "-i", f"http://127.0.0.1:{port}/live/index.m3u8",
                        "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=secs + 40, creationflags=engine.CREATE_NO_WINDOW)
    lines = [l for l in r.stderr.splitlines() if re.search(r"(?i)warn|error|corrupt|non-monotonic|invalid|discontinuity|missing|dropp|overrun|underrun|concealing", l)
             and "volumedetect" not in l and "Opening" not in l]
    vol = next((l.split("mean_volume:")[1].strip() for l in r.stderr.splitlines() if "mean_volume" in l), "?")
    return lines, vol


# ---------------------------------------------------------------- 模擬の「再生中の曲」
def make_covers(tmp: Path) -> list:
    ff = engine.find_ffmpeg()
    out: list = []
    specs = [("640x640", "rgb24"), ("300x300", "rgb24"), ("1000x1000", "rgba"), ("800x450", "rgba"), ("200x500", "pal8"),
             ("64x64", "rgb24"), ("640x640", "gray"), ("1x1", "rgb24"), ("3000x3000", "rgb24")]
    for i, (size, pix) in enumerate(specs):
        p = tmp / f"cov{i}.png"
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", ("color=c=orange:s=" + size) if size == "1x1" else f"testsrc2=s={size}",
                        "-frames:v", "1", "-update", "1", "-pix_fmt", pix, str(p)], check=True, creationflags=engine.CREATE_NO_WINDOW)
        out.append(p)
    jpg = tmp / "cov_j.jpg"
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=500x500", "-frames:v", "1", "-update", "1", str(jpg)],
                   check=True, creationflags=engine.CREATE_NO_WINDOW)
    out.append(jpg)                       # 拡張子と中身が一致しない(jpg を cover_new.png として渡す)場合も
    broken = tmp / "cov_broken.png"
    broken.write_bytes(b"\x89PNG\r\n\x1a\nthis is not a png")
    trunc = tmp / "cov_trunc.png"
    trunc.write_bytes(out[0].read_bytes()[:3000])
    out += [broken, trunc, None, None]    # None = ジャケットなし
    return out


TITLES = [
    ("Normal Title", "Normal Artist"),
    ("長い曲名" * 14, "とても長いアーティスト名" * 6),
    ("🎵 Song 🔥 Remix 😀", "DJ 😎"),
    ('"Hello" \'World\'', "Quote\"s"),
    ("100% Pure : Love \\ Test", "C:\\path\\file"),
    ("%{pts} %{n} ${x}", "{{braces}}"),
    ("a'b:c,d;e[f]g=h", "x;y,z"),
    ("Line1\nLine2\r\nLine3\ttab", "A\nB"),
    ("مرحبا بالعالم", "فنان"),
    ("é̶̢̛͎͓̼̮̥͚̆̓̈́͊͝ Zalgo ̷̡̛̼̭̖͈͙͎̈́͐̋̎̀", "Z̸̢̛̫͖͎̯͈̝̑̌̀͠"),
    ("x", ""),
    ("   ", "only artist"),
    ("", ""),
    ("Ⅷ ① ㈱ ﬁ ℡ ㊙", "全角ＡＢＣ　１２３"),
    ("A" * 400, "B" * 200),
]

LYRIC_LINES = ["", "通常の歌詞です", "長い歌詞の行" * 12, '"quote" \'single\' %{pts} : \\ ;', "🎵 emoji 🔥", "a" * 300,
               "改行\nを含む", "مرحبا", "　", "…"]


class FakeWatcher:
    """MediaWatcher の代わり。曲の切り替え・一時停止・ジャケットなどを、模擬する(実際の Spotify は操作しない)。"""

    def __init__(self, covers: list, every: float, rng: random.Random) -> None:
        self.covers, self.every, self.rng = covers, every, rng
        self.cover_path = None
        self.n = 0
        self.t0 = time.time()
        self.info: dict = {}
        self._set()

    def _set(self) -> None:
        title, artist = TITLES[self.n % len(TITLES)]
        cov = self.covers[self.n % len(self.covers)]
        self.cover_path = cov
        self.t0 = time.time()
        self.cur = {"found": True, "title": title, "artist": artist, "album": f"album{self.n}", "status": "Playing",
                    "cover_key": f"k{self.n}" if cov is not None else "", "app": "Spotify.exe", "end": 200.0}

    def latest(self, max_age: float = 5.0):
        if time.time() - self.t0 > self.every:
            self.n += 1
            self._set()
        i = dict(self.cur)
        i["pos"] = time.time() - self.t0
        i["upd"] = time.time()
        if (self.n % 5) == 4 and (time.time() - self.t0) > self.every / 2:
            i["status"] = "Paused"
        if (self.n % 7) == 6 and (time.time() - self.t0) < 2:
            return None                       # 一瞬、情報が取れない
        return i

    def start(self) -> bool:
        return True

    def stop(self) -> None:
        pass


def fake_lyrics(artist: str, title: str, album: str, dur: float):
    time.sleep(random.uniform(0.0, 1.5))     # 通信の遅れ
    if "album3" in album:
        raise OSError("ネットワークの失敗(模擬)")
    lines = [(i * 2.5, LYRIC_LINES[i % len(LYRIC_LINES)]) for i in range(80)]
    return engine.Lyrics(lines=lines, synced=True)


# ---------------------------------------------------------------- 共通の実行
class Run:
    def __init__(self, settings: engine.Settings, minutes: float, fake_music: bool = False, every: float = 15) -> None:
        engine.PREFERRED_PORTS = (engine._free_port(), engine._free_port(), engine._free_port())
        self.an = Anomalies()
        lg = logging.getLogger("vrcshare.engine")
        lg.setLevel(logging.INFO)
        lg.addHandler(self.an)
        self.st = engine.Streamer()
        self.settings, self.minutes, self.fake, self.every = settings, minutes, fake_music, every
        self.rng = random.Random(7)
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))

    def go(self) -> None:
        try:
            self._go()
        finally:
            self.st.stop()

    def _go(self) -> None:
        import tempfile
        st = self.st
        tmp = Path(tempfile.mkdtemp(prefix="soak_"))
        if self.fake:
            cov = make_covers(tmp)
            engine.MediaWatcher = lambda out_dir: FakeWatcher(cov, self.every, self.rng)
            st._lyrics_feed._fetch = fake_lyrics
        t_start = time.time()
        st.start(self.settings)
        self.t_live = time.time() - t_start
        print(f"[{time.strftime('%H:%M:%S')}] 配信開始 ({self.t_live:.1f}s) ports={st.ports} audio={st.audio_mode}:{st.audio_device}", flush=True)
        probe = HlsProbe(st.ports.hls)
        sampler = ProcSampler(st)
        probe.start()
        sampler.start()
        time.sleep(8)
        end = time.time() + self.minutes * 60
        nxt = time.time() + 20
        dec_issues: list[str] = []
        vols: list[str] = []
        while time.time() < end:
            time.sleep(2)
            if st.phase != "live":
                print(f"[{time.strftime('%H:%M:%S')}] !! 配信が live ではなくなりました: phase={st.phase} error={st.error}", flush=True)
                break
            if probe.stall_now() > 8:
                print(f"[{time.strftime('%H:%M:%S')}] !! HLS が {probe.stall_now():.0f} 秒更新されていません", flush=True)
            if time.time() >= nxt:
                nxt = time.time() + 90
                try:
                    lines, vol = decode_check(st.ports.hls)
                    vols.append(vol)
                    dec_issues += lines
                    print(f"[{time.strftime('%H:%M:%S')}] デコード確認: 警告 {len(lines)} 件 / 平均音量 {vol} | "
                          f"曲 {getattr(st._media_watcher, 'n', '-')} | seg {probe.seg_ok} gaps最大 {max(probe.gaps or [0]):.1f}s",
                          flush=True)
                except Exception as e:  # noqa: BLE001
                    dec_issues.append(f"decode_check 例外: {e}")
        # --- 集計 ---
        probe.stop_ev.set()
        sampler.stop_ev.set()
        live_at_end = st.phase == "live"
        snap = st.snapshot()
        rows = sampler.rows
        self.report(probe, rows, dec_issues, vols, live_at_end, snap)
        st.stop()
        time.sleep(1.5)
        left = [k.name() for k in psutil.Process().children(recursive=True)]
        self.check("停止後に子プロセスが残らない", not left, str(left))
        self.print_checks()

    def report(self, probe, rows, dec_issues, vols, live_at_end, snap) -> None:
        gaps = probe.gaps
        print("\n===== 結果 =====")
        print(f"HLS 取得: {probe.polls} 回 / 失敗 {probe.fail} / セグメント {probe.seg_ok} 件成功 {probe.seg_fail} 件失敗")
        if gaps:
            print(f"セグメント更新の間隔: 平均 {sum(gaps)/len(gaps):.2f}s / 最大 {max(gaps):.2f}s / 3 秒超 {sum(g > 3 for g in gaps)} 回")
        if probe.big_gaps:
            print("2.5 秒を超えた更新の遅れ(時刻, 秒):", probe.big_gaps[:20])
        if probe.errors:
            print("HLS エラー:", dict(probe.errors))
        if rows:
            r0, r1 = rows[1] if len(rows) > 2 else rows[0], rows[-1]
            span = (r1["t"] - r0["t"]) / 60 or 1
            print(f"Python RSS {r0['rss']:.0f}→{r1['rss']:.0f} MB ({(r1['rss']-r0['rss'])/span:+.1f} MB/分), スレッド {r0['thr']}→{r1['thr']}, "
                  f"ハンドル {r0['hnd']}→{r1['hnd']}, 子 RSS {r0['rss_kids']:.0f}→{r1['rss_kids']:.0f} MB, 一時ファイル {r0['files']}→{r1['files']}")
            print("子プロセス:", r1["kids"])
            self.rows = rows
        print("音量の推移:", vols)
        print(f"異常の疑いのあるログ: {sum(self.an.kinds.values())} 件 / {len(self.an.kinds)} 種類")
        for k, n in self.an.kinds.most_common(12):
            print(f"  ×{n}  {self.an.first[k]}")
        print("デコード時の警告:", len(dec_issues))
        for l in dec_issues[:8]:
            print("  ", l[:200])
        self.check("配信が最後まで live", live_at_end, f"phase={snap['phase']} error={snap.get('error')}")
        self.check("HLS の取得に失敗しない", probe.fail == 0 and probe.seg_fail == 0, str(dict(probe.errors)))
        self.check("セグメントの更新が止まらない(最大 6 秒未満)", (max(gaps) if gaps else 99) < 6, f"max={max(gaps or [0]):.1f}")
        bad = [k for k in self.an.kinds if re.search(r"Non-monotonic|backward in time|Broken pipe|Invalid|Error|error|corrupt|drop|Past duration", k)]
        self.check("音声の時刻の乱れ・エンコードの異常がない", not bad, "; ".join(bad[:3]))
        self.check("デコード時に警告がない", not dec_issues, f"{len(dec_issues)} 件")
        if rows and len(rows) > 6:
            r0, r1 = rows[2], rows[-1]
            self.check("Python のメモリが増え続けない(+30MB 未満)", r1["rss"] - r0["rss"] < 30, f"{r0['rss']:.0f}→{r1['rss']:.0f}")
            self.check("スレッドが増え続けない(+8 未満)", r1["thr"] - r0["thr"] < 8, f"{r0['thr']}→{r1['thr']}")
            self.check("ハンドルが増え続けない(+60 未満)", r1["hnd"] - r0["hnd"] < 60, f"{r0['hnd']}→{r1['hnd']}")
            self.check("一時ファイルが増え続けない", r1["files"] - r0["files"] <= 2, f"{r0['files']}→{r1['files']}")
            keep = lambda k: {n: c for n, c in k.items() if n in ("mediamtx.exe", "proccap.exe", "cloudflared.exe")}   # 確認用の ffmpeg と、conhost は除く
            self.check("子プロセスの数が変わらない", keep(r0["kids"]) == keep(r1["kids"]), f"{r0['kids']} → {r1['kids']}")

    def print_checks(self) -> None:
        print("\n===== 判定 =====")
        ok_all = True
        for name, ok, detail in self.checks:
            ok_all &= ok
            print(("  PASS  " if ok else "  FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))
        print("総合:", "PASS" if ok_all else "FAIL")


def main() -> None:
    sc = sys.argv[1] if len(sys.argv) > 1 else "music"
    arg = float(sys.argv[2]) if len(sys.argv) > 2 else 5
    if sc == "music":
        Run(engine.Settings(source="music", tunnel=False, lan=False, audio_device=engine.AUTO_AUDIO, lyrics=True), arg, fake_music=True).go()
    elif sc == "monitor":
        Run(engine.Settings(source="monitor", tunnel=False, lan=False, audio_device="app:Spotify.exe"), arg).go()
    elif sc == "idle":
        Run(engine.Settings(source="music", tunnel=False, lan=False, audio_device="app:NoSuchApp.exe", lyrics=False), arg, fake_music=True).go()
    elif sc == "chaos":
        chaos()
    elif sc == "cycle":
        cycle(int(arg) if len(sys.argv) > 2 else 10)
    elif sc == "viewers":
        viewers(arg)
    else:
        print("unknown scenario", sc)


# ---------------------------------------------------------------- 異常系・繰り返し・多数の視聴者
def kids_named(name: str) -> list:
    out = []
    for k in psutil.Process().children(recursive=True):
        try:
            if k.name().lower() == name:
                out.append(k)
        except psutil.Error:
            pass
    return out


def wait_for(cond, timeout: float, step: float = 0.3) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def hls_ok(port: int) -> bool:
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("GET", "/live/index.m3u8")
        r = c.getresponse()
        b = r.read(100)
        c.close()
        return r.status == 200 and b.startswith(b"#EXTM3U")
    except OSError:
        return False


def port_free(port: int) -> bool:
    return engine._can_bind("127.0.0.1", port)


def music_settings(**kw) -> engine.Settings:
    d = dict(source="music", tunnel=False, lan=False, audio_device=engine.AUTO_AUDIO, lyrics=False)
    d.update(kw)
    return engine.Settings(**d)


def _setup_logging() -> Anomalies:
    engine.PREFERRED_PORTS = (engine._free_port(), engine._free_port(), engine._free_port())
    an = Anomalies()
    lg = logging.getLogger("vrcshare.engine")
    lg.setLevel(logging.INFO)
    lg.addHandler(an)
    return an


def _leftovers() -> list:
    return [k.name() for k in psutil.Process().children(recursive=True)
            if k.name().lower() in ("ffmpeg.exe", "mediamtx.exe", "proccap.exe", "cloudflared.exe")]


def chaos() -> None:
    """子プロセスをわざと落として、止まり方・後始末・復旧を確かめる。"""
    an = _setup_logging()
    results: list = []

    def case(name: str, fn) -> None:
        st = engine.Streamer()
        print(f"\n--- {name}", flush=True)
        ports = None
        try:
            st.start(music_settings())
            ports = st.ports
            time.sleep(6)
            assert st.phase == "live" and hls_ok(st.ports.hls), "開始直後に live でない"
            ok, detail = fn(st)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"例外: {type(e).__name__}: {e}"
        finally:
            st.stop()
            time.sleep(1.5)
        left = _leftovers()
        freed = bool(ports) and all(port_free(x) for x in (ports.rtsp, ports.hls, ports.internal))
        results.append((name, ok, detail))
        results.append((name + " → 停止後の後始末(残プロセスなし・ポート解放)", not left and freed, f"left={left} freed={freed}"))
        print(f"    {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    def audio_recovers(st):
        # Spotify が鳴っていなくても確かめられるよう、「別のプロセスとして起動し直され、状態が ready に戻る」ことを見る
        pc = kids_named("proccap.exe")
        assert pc, "proccap がいない"
        old_pid = pc[0].pid
        pc[0].kill()
        t0 = time.time()
        back = wait_for(lambda: (lambda k: bool(k) and k[0].pid != old_pid)(kids_named("proccap.exe")) and st._feeder is not None
                        and getattr(st._feeder, "state", "") in ("ready", "waiting"), 25)   # Spotify が起動していなければ、waiting
        return back and st.phase == "live", f"起動し直し={back} ({time.time() - t0:.1f}s) phase={st.phase}"

    def ffmpeg_killed(st):
        old_pid = kids_named("ffmpeg.exe")[0].pid
        kids_named("ffmpeg.exe")[0].kill()
        t0 = time.time()
        back = wait_for(lambda: (lambda k: bool(k) and k[0].pid != old_pid)(kids_named("ffmpeg.exe")) and hls_ok(st.ports.hls)
                        and st.phase == "live", 25)
        time.sleep(4)
        still = st.phase == "live" and hls_ok(st.ports.hls)
        return back and still, f"自動再開={back} ({time.time() - t0:.1f}s) 4 秒後も live={still}"

    def ffmpeg_keeps_dying(st):
        # 何度落としても直らない場合は、無限に再開せず、あきらめて、止める(5 分に 3 回まで)
        for _ in range(6):
            wait_for(lambda: bool(kids_named("ffmpeg.exe")) or st.phase == "idle", 15)
            if st.phase == "idle":
                break
            for k in kids_named("ffmpeg.exe"):
                k.kill()
            time.sleep(0.5)
        stopped = wait_for(lambda: st.phase == "idle", 20)
        return stopped and bool(st.error), f"あきらめて停止={stopped} メッセージ={st.error[:50]!r}"

    def mediamtx_killed(st):
        kids_named("mediamtx.exe")[0].kill()
        stopped = wait_for(lambda: st.phase == "idle", 12)
        return stopped and bool(st.error), f"停止={stopped} メッセージ={st.error[:60]!r}"

    def files_deleted(st):
        d = engine.paths.instance_dir()
        before = dict(an.kinds)           # 前のケースで出たログと、混ざらないようにする
        for f in d.glob("nowplaying*"):
            try:
                f.unlink()
            except OSError:
                pass
        time.sleep(6)
        alive = wait_for(lambda: st.phase == "live" and hls_ok(st.ports.hls), 15)
        time.sleep(3)
        alive = alive and st.phase == "live" and hls_ok(st.ports.hls)
        errs = [k for k, n in an.kinds.items() if n > before.get(k, 0) and re.search(r"Non-monotonic|No such file|Error|error|Broken pipe", k)]
        return alive, f"live={alive}(自動再開を含む) 出たエラー={errs[:2]}"

    case("A. 音声取り込み(proccap)が落ちた", audio_recovers)
    case("B. ffmpeg が一度だけ落ちた(自動で再開する)", ffmpeg_killed)
    case("B2. ffmpeg が何度も落ちる(あきらめて止める)", ffmpeg_keeps_dying)
    case("C. MediaMTX が落ちた", mediamtx_killed)
    case("D. 曲名・ジャケットのファイルが消された(ウイルス対策ソフト等)", files_deleted)
    print("\n===== 判定 =====")
    ok_all = True
    for n, ok, d in results:
        ok_all &= ok
        print(("  PASS  " if ok else "  FAIL  ") + n + (f"   [{d}]" if not ok else ""))
    print("異常の疑いのあるログ:", dict(an.kinds) if an.kinds else "なし")
    print("総合:", "PASS" if ok_all else "FAIL")


def cycle(n: int) -> None:
    """開始・停止を繰り返す。1 回ごとに、残るもの・増えるものを測る。"""
    an = _setup_logging()
    me = psutil.Process()
    variants = [("music/app", music_settings()),
                ("monitor/app", engine.Settings(source="monitor", tunnel=False, audio_device="app:Spotify.exe")),
                ("test/tone", engine.Settings(source="test", tunnel=False)),
                ("music/無音", music_settings(audio_device="")),
                ("monitor/PC全体", engine.Settings(source="monitor", tunnel=False, audio_device=engine.AUTO_AUDIO))]
    rows: list = []
    fails: list = []
    for i in range(n):
        name, sett = variants[i % len(variants)]
        st = engine.Streamer()
        t0 = time.time()
        ports = None
        try:
            st.start(sett)
            t_live = time.time() - t0
            ports = st.ports
            time.sleep(3)
            ok = hls_ok(st.ports.hls)
            t1 = time.time()
            st.stop()
            t_stop = time.time() - t1
        except Exception as e:  # noqa: BLE001
            fails.append(f"#{i + 1} {name}: 例外 {e}")
            try:
                st.stop()
            except Exception:  # noqa: BLE001
                pass
            continue
        time.sleep(1)
        left = _leftovers()
        freed = all(port_free(x) for x in (ports.rtsp, ports.hls, ports.internal))
        rows.append((i + 1, name, t_live, t_stop, ok, left, freed, me.memory_info().rss / 1e6, me.num_threads(), me.num_handles()))
        print(f"#{i + 1:2d} {name:14s} live {t_live:4.1f}s 停止 {t_stop:4.1f}s HLS={'OK' if ok else 'NG'} 残={left} ポート解放={freed} "
              f"RSS {rows[-1][7]:.0f}MB thr {rows[-1][8]} hnd {rows[-1][9]}", flush=True)
        if not ok or left or not freed:
            fails.append(f"#{i + 1} {name}: HLS={ok} 残={left} ポート解放={freed}")
    print("\n===== 判定 =====")
    if rows:
        r0, r1 = rows[min(1, len(rows) - 1)], rows[-1]
        print(f"RSS {r0[7]:.0f}→{r1[7]:.0f}MB, スレッド {r0[8]}→{r1[8]}, ハンドル {r0[9]}→{r1[9]}; "
              f"最長の開始 {max(r[2] for r in rows):.1f}s / 最長の停止 {max(r[3] for r in rows):.1f}s")
        if r1[7] - r0[7] > 40 or r1[8] - r0[8] > 6 or r1[9] - r0[9] > 80:
            fails.append("繰り返しで、メモリ・スレッド・ハンドルが増えている")
    print("異常の疑いのあるログ:", dict(an.kinds) if an.kinds else "なし")
    for f in fails:
        print("  FAIL ", f)
    print("総合:", "PASS" if not fails else "FAIL")


def viewers(minutes: float, n: int = 8) -> None:
    """視聴者が多い状態を模擬する(再生リストと新しいセグメントを n 人分、同時に取得)。ffmpeg での実デコードも 2 本。"""
    an = _setup_logging()
    st = engine.Streamer()
    st.start(music_settings())
    time.sleep(6)
    probes = [HlsProbe(st.ports.hls) for _ in range(n)]
    for pr in probes:
        pr.start()
    decs = [subprocess.Popen([engine.find_ffmpeg(), "-hide_banner", "-v", "warning", "-i",
                              f"http://127.0.0.1:{st.ports.hls}/live/index.m3u8", "-t", str(int(minutes * 60)), "-f", "null", "-"],
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             creationflags=engine.CREATE_NO_WINDOW) for _ in range(2)]
    t_end = time.time() + minutes * 60
    psutil.cpu_percent(None)
    while time.time() < t_end and st.phase == "live":
        time.sleep(5)
    cpu = psutil.cpu_percent(None)
    for pr in probes:
        pr.stop_ev.set()
    dec_out = []
    for d in decs:
        try:
            _, err = d.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            d.kill()
            err = "(timeout)"
        dec_out.append([l for l in (err or "").splitlines() if l.strip()])
    alive = st.phase == "live"
    st.stop()
    print("\n===== 結果 =====")
    print(f"視聴者 {n} 人 + ffmpeg 2 本 / {minutes} 分 / 全体の CPU {cpu:.0f}%")
    tot_fail = sum(p.fail + p.seg_fail for p in probes)
    worst = max(max(p.gaps or [0]) for p in probes)
    print(f"失敗合計 {tot_fail} / 更新間隔の最大 {worst:.1f}s / セグメント取得 {sum(p.seg_ok for p in probes)} 件")
    print("エラー:", {k: v for p in probes for k, v in p.errors.items()})
    print("ffmpeg の警告:", [len(x) for x in dec_out], [x[:3] for x in dec_out if x])
    print("異常の疑いのあるログ:", dict(an.kinds) if an.kinds else "なし")
    print("総合:", "PASS" if (alive and tot_fail == 0 and worst < 6 and not any(dec_out)) else "FAIL")


if __name__ == "__main__":
    main()
