"""重い・送れないときの「診断レポート」。

配信を渡した人の PC で、遅れ・止まりの原因が「PC の性能(スペック)」か「回線」か「見る人の側」かを見分ける。
- 配信中は、30 秒ごとに「性能:」の 1 行をログに残す(format_perf)。アプリを閉じても、ログから読み直せる(parse_perf)。
- レポートは、この PC の名前と数(CPU・GPU・メモリ・Windows の版)、設定、回線テスト、配信中の記録、主な出来事をまとめる。
- 個人の情報(ユーザー名・リンク・IP・メール・合言葉)は、scrub で消す。ウィンドウ名・曲名の行は、最初から入れない。
- 送るのは、使う人が自分で行う(GitHub の報告ページを、要点を書き込んだ状態で開くだけ。アプリは、何もアップロードしない)。

判定(analyze)は、集めた事実(辞書)だけを見る純粋な関数(テストしやすい)。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Iterable, Optional

ISSUES_URL = "https://github.com/Midna00/VRChatScreenShare/issues/new"
CREATE_NO_WINDOW = 0x08000000
LEVEL_ORDER = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
LEVEL_NAME = {"bad": "原因の可能性が高い", "warn": "確認してください", "info": "参考", "ok": "問題なし"}
SLOW = 0.95                 # これより遅い 30 秒は「遅れていた」とみなす(1.0 = 実時間どおり)
SLOW_AVG = 0.98             # 30 秒の平均がこれより遅いときも(0.97 倍が続くと、1 分で約 2 秒遅れ、見る人の再生が止まる)
BUSY = 90                   # GPU の使用率(%)。これ以上は「使い切っている」
CPU_BUSY = 85               # PC 全体の CPU の使用率(%)
UP_HEADROOM = 0.6           # 回線テストの上りの 6 割を超えて送っていたら「足りない」(回線テストのおすすめと同じ考え方)
SESSION_GAP = 120.0         # 「性能:」の行の間が、これより空いたら、別の配信とみなす
STUTTER_MARK = "カクつきの印: 使う人が「カクついた」を押しました"


# ---------------- この PC の情報(名前と数だけ) ----------------

class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", wt.DWORD), ("BatteryFullLifeTime", wt.DWORD)]


def _reg(root, path: str, name: str):
    import winreg
    try:
        with winreg.OpenKey(root, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def system_info() -> dict:
    """CPU・GPU・メモリ・Windows の版・電源。読めないものは、空のまま(落ちない)。"""
    import winreg
    hk = winreg.HKEY_LOCAL_MACHINE
    nt = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    build = str(_reg(hk, nt, "CurrentBuild") or "")
    disp = str(_reg(hk, nt, "DisplayVersion") or "")
    name = ("Windows 11" if build.isdigit() and int(build) >= 22000 else "Windows 10") if build else "Windows"
    info: dict = {"os": f"{name} {disp} (ビルド {build})".replace("  ", " ").strip(),
                  "cpu": str(_reg(hk, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString") or "").strip(),
                  "threads": os.cpu_count() or 0, "ram_gb": None, "gpus": [], "power": ""}
    try:
        ms = _MemStatus(); ms.dwLength = ctypes.sizeof(ms)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            info["ram_gb"] = round(ms.ullTotalPhys / 1024 ** 3)
        ps = _PowerStatus()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
            info["power"] = {0: "バッテリー", 1: "コンセント"}.get(ps.ACLineStatus, "") if ps.BatteryFlag != 128 else "デスクトップ(電池なし)"
    except (OSError, AttributeError):
        pass
    cls = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    for i in range(16):
        key = f"{cls}\\{i:04d}"
        desc = _reg(hk, key, "DriverDesc")
        if not desc:
            continue
        mem = _reg(hk, key, "HardwareInformation.qwMemorySize")
        if not isinstance(mem, int):
            mem = _reg(hk, key, "HardwareInformation.MemorySize")
            mem = int.from_bytes(mem[:4], "little") if isinstance(mem, bytes) else mem
        gb = round(mem / 1024 ** 3) if isinstance(mem, int) and mem > 256 * 1024 ** 2 else None
        info["gpus"].append({"name": str(desc).strip(), "driver": str(_reg(hk, key, "DriverVersion") or ""), "vram_gb": gb})
    return info


# ---------------- CPU・GPU の使用率(PC 全体) ----------------

class _FmtValue(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _FmtItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _FmtValue)]


_PDH_MORE_DATA = 0x800007D2
_PDH_FMT_DOUBLE_NOCAP = 0x00000200 | 0x00008000
_ENGINE = re.compile(r"luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_(\d+)_eng_(\d+)")
_PID = re.compile(r"^pid_(\d+)_")


class SystemLoad:
    """PC 全体の CPU(GetSystemTimes)と GPU(パフォーマンスカウンターの「GPU Engine」。タスクマネージャーと同じ値)。
    読めない環境では、その値を None にする(落ちない)。sample() は、前回からの平均を返す。
    gpu(3D)からは、このアプリのプロセスを除く: NVIDIA の圧縮(NVENC)を使う ffmpeg は、Windows の数え方では、
    小さな映像でも 3D が 95〜99% に見える(nvidia-smi の実際の使用率は 0〜1%。実測)。残りは、ゲームなどの分。"""

    def __init__(self) -> None:
        self._cpu_prev: Optional[tuple[int, int]] = None
        self._q = wt.HANDLE()
        self._counters: dict[str, wt.HANDLE] = {}
        try:
            pdh = ctypes.WinDLL("pdh")
            pdh.PdhGetFormattedCounterArrayW.restype = wt.DWORD
            pdh.PdhCollectQueryData.restype = wt.DWORD
            self._pdh = pdh
            if pdh.PdhOpenQueryW(None, None, ctypes.byref(self._q)) == 0:
                for key, path in (("gpu", r"\GPU Engine(*engtype_3D)\Utilization Percentage"),
                                  ("gpu_enc", r"\GPU Engine(*engtype_VideoEncode)\Utilization Percentage"),
                                  ("gpu_enc", r"\GPU Engine(*engtype_Video Codec*)\Utilization Percentage")):   # AMD は「Video Codec」
                    c = wt.HANDLE()
                    if pdh.PdhAddEnglishCounterW(self._q, path, None, ctypes.byref(c)) == 0:
                        self._counters.setdefault(key, []).append(c)
                pdh.PdhCollectQueryData(self._q)
        except (OSError, AttributeError):
            self._counters = {}
        self._cpu_times()

    def _cpu_times(self) -> Optional[float]:
        idle, kern, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        try:
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
                return None
        except (OSError, AttributeError):
            return None
        val = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime   # noqa: E731
        cur = (val(idle), val(kern) + val(user))                       # kernel には idle が含まれる
        prev, self._cpu_prev = self._cpu_prev, cur
        if prev is None or cur[1] <= prev[1]:
            return None
        return round(max(0.0, min(100.0, 100.0 * (1 - (cur[0] - prev[0]) / (cur[1] - prev[1])))))

    def _gpu(self, counter, exclude: frozenset = frozenset()) -> Optional[float]:
        size, n = wt.DWORD(0), wt.DWORD(0)
        if self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_DOUBLE_NOCAP, ctypes.byref(size), ctypes.byref(n), None) != _PDH_MORE_DATA:
            return None
        buf = (ctypes.c_byte * size.value)()
        if self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_DOUBLE_NOCAP, ctypes.byref(size), ctypes.byref(n), buf) != 0:
            return None
        items = ctypes.cast(buf, ctypes.POINTER(_FmtItem * n.value)).contents if n.value else []
        per: dict[str, float] = {}
        for it in items:
            if it.FmtValue.CStatus not in (0, 1):                      # 有効な値だけ
                continue
            pm = _PID.match(it.szName or "")
            if pm and int(pm.group(1)) in exclude:
                continue
            m = _ENGINE.search(it.szName or "")
            key = m.group(0) if m else ""
            per[key] = per.get(key, 0.0) + max(0.0, it.FmtValue.doubleValue)
        return round(min(100.0, max(per.values()))) if per else 0.0   # エンジンごとに、プロセスの分を足し、いちばん忙しいもの

    def sample(self, exclude_pids: Iterable[int] = ()) -> dict:
        """exclude_pids: 3D の使用率から除くプロセス(このアプリが起動した ffmpeg など)。"""
        out: dict = {"cpu": self._cpu_times(), "gpu": None, "gpu_enc": None}
        ex = frozenset(exclude_pids)
        if self._counters:
            try:
                if self._pdh.PdhCollectQueryData(self._q) == 0:
                    for key, cs in self._counters.items():
                        vals = [v for c in cs if (v := self._gpu(c, ex if key == "gpu" else frozenset())) is not None]
                        out[key] = max(vals) if vals else None
            except OSError:
                pass
        return out


# ---------------- 「性能:」の行(ログ) ----------------

def _pct(v) -> str:
    return "-" if v is None else f"{v:.0f}%"


def format_perf(e: dict) -> str:
    """30 秒ぶんの記録を、ログの 1 行にする(人が読めて、parse_perf で読み戻せる形)。"""
    sp = "-" if e.get("speed") is None else f"{e['speed']:.2f}x"
    lo = "-" if e.get("speed_min") is None else f"{e['speed_min']:.2f}x"
    return (f"性能: 速さ {sp}(最低 {lo}) · CPU {_pct(e.get('cpu'))}(配信 {_pct(e.get('cpu_app'))})"
            f" · GPU {_pct(e.get('gpu'))}(圧縮 {_pct(e.get('gpu_enc'))}) · 上り {e.get('up_mbps', 0.0):.1f}Mbps"
            f" · 見る人 約{e.get('viewers', 0)} · 取り込み {'-' if e.get('cap_fps') is None else format(e['cap_fps'], '.1f')}fps"
            f" · 取り込みの飛ばし {e.get('drops', 0)} · 欠け {e.get('enc_drop', 0)} · 重複 {e.get('enc_dup', 0)}"
            f" · {e.get('quality', '-')} {e.get('enc', '-')}")


_PERF = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\S* \w+ \S+ 性能: 速さ (?P<speed>[\d.]+x|-)\(最低 (?P<speed_min>[\d.]+x|-)\)"
                   r" · CPU (?P<cpu>\d+%|-)\(配信 (?P<cpu_app>[\d.]+%|-)\) · GPU (?P<gpu>\d+%|-)\(圧縮 (?P<gpu_enc>\d+%|-)\)"
                   r" · 上り (?P<up>[\d.]+)Mbps · 見る人 約(?P<viewers>\d+) · 取り込み (?P<cap>[\d.]+|-)fps · 取り込みの飛ばし (?P<drops>\d+)"
                   r" · 欠け (?P<enc_drop>\d+) · 重複 (?P<enc_dup>\d+) · (?P<quality>\S+ \S+) (?P<enc>\S+)")


def parse_perf(line: str) -> Optional[dict]:
    m = _PERF.match(line.strip())
    if not m:
        return None
    num = lambda k: None if m[k] == "-" else float(m[k].rstrip("x%"))   # noqa: E731
    return {"t": time.mktime(time.strptime(m["ts"], "%Y-%m-%d %H:%M:%S")), "time": m["ts"][11:], "speed": num("speed"),
            "speed_min": num("speed_min"), "cpu": num("cpu"), "cpu_app": num("cpu_app"), "gpu": num("gpu"), "gpu_enc": num("gpu_enc"),
            "up_mbps": float(m["up"]), "viewers": int(m["viewers"]), "drops": int(m["drops"]), "cap_fps": None if m["cap"] == "-" else float(m["cap"]),
            "enc_drop": int(m["enc_drop"]), "enc_dup": int(m["enc_dup"]), "quality": m["quality"], "enc": m["enc"]}


def last_session(perf: list[dict]) -> list[dict]:
    """いちばん新しい配信(行の間が SESSION_GAP 秒以内で続くもの)だけを返す。"""
    out: list[dict] = []
    for p in reversed(perf):
        if out and out[-1]["t"] - p["t"] > SESSION_GAP:
            break
        out.append(p)
    return list(reversed(out))


# ---------------- ログから読む(個人の情報は消す) ----------------

_SPEED = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d):\d\d\S* \w+ \S+ 回線テスト: 上り ([\d.]+) Mbps / 往復 ([\d.]+|-) ms")


def speedtest_from_log(lines: list[str]) -> dict:
    """いちばん新しい回線テストの結果(アプリを閉じたあとでも、レポートに使えるように)。"""
    for ln in reversed(lines):
        m = _SPEED.match(ln)
        if m:
            return {"ok": True, "up_mbps": float(m[2]), "rtt_ms": None if m[3] == "-" else float(m[3]), "at": m[1]}
    return {}


_EVENT = re.compile(r"(カクつきの印|エンコーダ: |配信が止まり|配信を開始できません|映像の出力|つなぎ直|再接続|応答が途絶え|画質の自動調整|PC の負荷"
                    r"|外部公開リンクを確認|作り直しました| WARNING | ERROR )")
_SKIP = re.compile(r"(曲が変わり|歌詞|\[mediamtx\].* INF |\[cloudflared\].* INF |Traceback|^\s)")
_LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d))[,.]\d+ (\w+) \S+ (.*)$")


def read_log(log_dir: Path, max_lines: int = 40000) -> list[str]:
    """app.log.1 → app.log の順に、末尾の行を読む(古い順)。"""
    lines: list[str] = []
    for name in ("app.log.1", "app.log"):
        try:
            lines += (log_dir / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            pass
    return lines[-max_lines:]


def marks_from_log(lines: Iterable[str], since: float = 0.0) -> list[float]:
    """「カクついた」を押した時刻(エポック秒)。"""
    out = []
    for ln in lines:
        if STUTTER_MARK in ln:
            m = _LOG_TS.match(ln)
            if m:
                t = time.mktime(time.strptime(m[1], "%Y-%m-%d %H:%M:%S"))
                if t >= since:
                    out.append(t)
    return out


def events_from_log(lines: Iterable[str], since: float = 0.0, limit: int = 40) -> list[str]:
    """主な出来事(止まった・つなぎ直した・画質を変えた・警告)だけ。時刻つき、個人の情報は消す。"""
    out: list[str] = []
    for ln in lines:
        m = _LOG_TS.match(ln)
        if not m or not _EVENT.search(ln) or _SKIP.search(m[4]) or m[4].startswith("性能:"):
            continue
        if since and time.mktime(time.strptime(m[1], "%Y-%m-%d %H:%M:%S")) < since:
            continue
        lv = "" if m[3] == "INFO" else f"[{m[3]}] "
        out.append(f"{m[2]} {lv}{scrub(m[4])[:200]}")
    return out[-limit:]


_SCRUB = [
    (re.compile(r"(?i)\b[a-z]:[\\/]+(users|documents and settings)[\\/]+[^\\/\s\"'<>|:]+"), r"C:\\Users\\<you>"),
    (re.compile(r"(?i)\b(?:https?|rtspt?|rtmps?|wss?|srt)://[^\s\"'<>]+"), "<リンク>"),
    (re.compile(r"(?i)\b[\w.-]+\.(?:trycloudflare\.com|pinggy\.\w+|a\.pinggy\.link)\b"), "<リンク>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<メール>"),
    (re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<…>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}\b"), "<IP>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{24,}\b"), "<…>"),                     # 合言葉・鍵のような長い文字列
]


def scrub(text: str) -> str:
    """ユーザー名・パス・リンク・IP・メール・合言葉を消す。PC の名前とユーザー名そのものも消す。"""
    for pat, rep in _SCRUB:
        text = pat.sub(rep, text)
    for k in ("USERNAME", "COMPUTERNAME"):
        v = os.environ.get(k, "")
        if len(v) >= 3:
            text = re.sub(re.escape(v), "<you>", text, flags=re.IGNORECASE)
    return text


# ---------------- 圧縮の速さ(試し) ----------------

def bench(ffmpeg: str, enc_args: list[str], width: int, height: int, fps: int, seconds: float = 4.0) -> Optional[float]:
    """試しの映像を、配信と同じ圧縮方式で圧縮し、実時間の何倍の速さで終わったか(1 以上なら間に合う)。測れなければ None。"""
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-stats", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
            "-t", f"{seconds:g}", "-pix_fmt", "yuv420p", *enc_args, "-g", str(fps), "-f", "null", "-"]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=seconds * 8 + 10, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    sp = re.findall(r"speed=\s*([\d.]+)x", r.stderr or "")
    return float(sp[-1]) if r.returncode == 0 and sp else None


# ---------------- 判定 ----------------

def _f(id_: str, level: str, kind: str, title: str, detail: str = "", fix: str = "") -> dict:
    return {"id": id_, "level": level, "kind": kind, "title": title, "detail": detail, "fix": fix}


def _fps_of(p: dict) -> Optional[int]:
    m = re.search(r"p(\d+)\b", p.get("quality") or "")
    return int(m.group(1)) if m else None


def _slow(p: dict) -> bool:
    """この 30 秒、圧縮が実時間に追いついていなかったか。"""
    return ((p.get("speed_min") is not None and p["speed_min"] < SLOW)
            or (p.get("speed") is not None and p["speed"] < SLOW_AVG))


def why(p: dict, up_cap: Optional[float] = None) -> tuple[str, str, str]:
    """記録の 1 行(最長 30 秒)の、カクつきの原因の見立て: (level, kind, 文)。送る側に乱れがなければ、見る人の側。"""
    fps = _fps_of(p) or 30
    secs = 30.0
    hw = f"(GPU {_pct(p.get('gpu'))} / CPU {_pct(p.get('cpu'))})"
    if _slow(p):
        return "bad", "spec", f"圧縮が遅れていました(平均 {p['speed'] or 0:.2f} 倍・最低 {p['speed_min'] or 0:.2f} 倍){hw}。PC の性能が足りていません"
    if (p.get("enc_drop") or 0) > fps * secs * 0.01:
        return "bad", "spec", f"圧縮が間に合わず、コマを {p['enc_drop']} 枚捨てていました{hw}"
    if (p.get("drops") or 0) >= 2:
        return "bad", "spec", f"取り込んだ絵を {p['drops']} 回捨てていました{hw}。GPU が混んでいます"
    if p.get("cap_fps") is not None and p["cap_fps"] < fps * 0.85:
        return "warn", "spec", (f"取り込みが、{p['cap_fps']:.0f} fps しかありませんでした(設定 {fps} fps)。"
                                "ウィンドウの配信なら、ゲーム自体のコマ数が落ちています。画面の配信なら、GPU が混んで、取り込みが遅れています")
    if (p.get("enc_dup") or 0) > fps * secs * 0.05:
        return "warn", "spec", f"同じコマの繰り返しが多めでした({p['enc_dup']} 枚)。取り込みから圧縮への受け渡しが、ときどき遅れています{hw}"
    if (p.get("gpu_enc") or 0) >= BUSY:
        return "warn", "spec", (f"動画の圧縮の回路が、ほぼいっぱいでした({_pct(p['gpu_enc'])})。ほかのアプリ(録画・OBS・Discord の画面共有など)と、"
                                "取り合っている可能性があります")
    if up_cap and (p.get("up_mbps") or 0) >= up_cap * UP_HEADROOM:
        return "bad", "net", f"上りの回線が、ほぼいっぱいでした({p['up_mbps']:.1f} / {up_cap:.1f} Mbps、見る人 約 {p.get('viewers', 0)} 人)"
    return "ok", "viewer", "送る側(この PC と回線)の記録には、乱れがありません。見る人の回線か、VRChat の動画プレイヤーの側の可能性があります"


def analyze(facts: dict) -> list[dict]:
    """原因の候補を、重い順に返す。kind: spec(PC の性能)/ net(回線)/ viewer(見る人の側)/ info。
    先頭は「見立て」(id=verdict)。"""
    perf = facts.get("perf") or []
    st = facts.get("speedtest") or {}
    bench_sp = facts.get("bench")
    out: list[dict] = []
    if not perf:
        out.append(_f("no_perf", "info", "info", "配信中の記録がありません",
                      "記録は、配信中に 30 秒ごとに残ります(画面・ウィンドウ・音楽・試験の、どの配信でも)。",
                      "重い・止まると感じる配信を 2〜3 分続けてから、もう一度レポートを作ってください。"))
    else:
        mins = len(perf) / 2
        slow = [p for p in perf if _slow(p)]
        ratio = len(slow) / len(perf)
        if ratio >= 0.2:
            gpu_busy = sum(1 for p in slow if (p.get("gpu") or 0) >= BUSY) / len(slow)
            cpu_busy = sum(1 for p in slow if (p.get("cpu") or 0) >= CPU_BUSY) / len(slow)
            detail = f"配信した約 {mins:.0f} 分のうち、{ratio:.0%} の時間で、映像の圧縮が実時間に追いついていませんでした。"
            if gpu_busy >= 0.5:
                out.append(_f("spec_gpu", "bad", "spec", "PC の性能: GPU が足りません(ゲームと配信で、GPU の取り合い)",
                              detail + f" 遅れていた時間の {gpu_busy:.0%} で、GPU が {BUSY}% 以上でした。",
                              "画質を「自動」か「互換性優先」にしてください。VRChat の最大フレームレートを下げる(例: 90 → 60)と、配信に GPU が回ります。"))
            elif cpu_busy >= 0.5:
                out.append(_f("spec_cpu", "bad", "spec", "PC の性能: CPU が足りません",
                              detail + f" 遅れていた時間の {cpu_busy:.0%} で、PC 全体の CPU が {CPU_BUSY}% 以上でした。",
                              "画質を下げるか、「ゲームを優先する」をオンにしてください。ブラウザの動画など、ほかの重いものを閉じると軽くなります。"))
            else:
                out.append(_f("spec_other", "bad", "spec", "PC の処理が追いついていません(CPU・GPU には、余裕がありました)",
                              detail + " 電源の設定(省電力)や、ノート PC の電池運転で、性能が抑えられていることがあります。",
                              "ノート PC は、コンセントにつないでください。Windows の電源モードを「最適なパフォーマンス」にしてください。"))
        elif slow:
            out.append(_f("spec_ok", "warn", "spec", "PC の性能は、ふだんは足りていますが、ときどき遅れます",
                          f"配信した約 {mins:.0f} 分のうち、圧縮が遅れていた時間は {ratio:.0%} でした(その間は、カクつきます)。"
                          "ゲームの重い場面など、一時的に GPU・CPU が混んだときです。",
                          "気になるときは、画質を「自動」にしてください(混んだときだけ、画質を下げます)。"))
        else:
            out.append(_f("spec_ok", "ok", "spec", "PC の性能は足りています",
                          f"配信した約 {mins:.0f} 分のうち、圧縮が遅れていた時間は {ratio:.0%} でした。"))
        fps = _fps_of(perf[-1]) or 30
        enc_drop = sum(p.get("enc_drop") or 0 for p in perf)
        if enc_drop > len(perf) * 30 * fps * 0.01:
            out.append(_f("enc_drop", "bad", "spec", "圧縮が間に合わず、コマを捨てていました(カクつきの原因です)",
                          f"配信全体で {enc_drop} 枚({enc_drop / (len(perf) * 30 * fps):.1%})。",
                          "画質を「自動」か「互換性優先」にしてください。60fps なら 30fps にすると、半分の仕事で済みます。"))
        caps = [p for p in perf if p.get("cap_fps") is not None]
        slow_src = [p for p in caps if p["cap_fps"] < fps * 0.85]
        if caps and len(slow_src) / len(caps) >= 0.3:
            avg_src = sum(p["cap_fps"] for p in slow_src) / len(slow_src)
            out.append(_f("source_slow", "warn", "spec", f"取り込みのコマ数が足りず、カクついて見えます(約 {avg_src:.0f} fps / 設定 {fps} fps)",
                          "ウィンドウの配信では、ゲーム自体のコマ数が落ちているか、ウィンドウの中身が止まっています(最小化など)。"
                          "画面の配信では、GPU が混んでいて、取り込みが遅れています。",
                          "ゲームのフレームレートを確かめるか、配信を 30fps にしてください。"))
        dup = sum(p.get("enc_dup") or 0 for p in perf)
        if dup > len(perf) * 30 * fps * 0.05:
            out.append(_f("enc_dup", "warn", "spec", "同じコマの繰り返しが多めです(なめらかさが落ちます)",
                          f"配信全体で {dup} 枚({dup / (len(perf) * 30 * fps):.0%})。取り込みから圧縮への受け渡しが、ときどき遅れています。",
                          "「ゲームを優先する」をオフにする、ほかの重いアプリを閉じる、画質を下げる、を試してください。"))
        busy_enc = [p for p in perf if (p.get("gpu_enc") or 0) >= BUSY]
        if len(busy_enc) / len(perf) >= 0.3:
            out.append(_f("enc_busy", "warn", "spec", "動画の圧縮の回路が、ほぼいっぱいです(いまは間に合っていますが、余裕がありません)",
                          f"記録の {len(busy_enc) / len(perf):.0%} で、圧縮の回路の使用率が {BUSY}% 以上でした。"
                          "ほかのアプリ(録画・OBS・Discord の画面共有・NVIDIA の録画など)も、同じ回路を使います。",
                          "配信中は、ほかの録画・画面共有を止めてください。止められないときは、60fps を 30fps にしてください。"))
        drops = sum(p.get("drops") or 0 for p in perf)
        if drops >= 3 * len(perf):
            out.append(_f("capture_drops", "warn", "spec", "画面の取り込みが、ときどき間に合っていません",
                          f"30 秒に平均 {drops / len(perf):.0f} 回、取り込んだ絵を捨てていました(GPU が混んでいると起きます)。",
                          "画質を「自動」にするか、60fps を 30fps にしてください。"))
        up = max(p.get("up_mbps") or 0.0 for p in perf)
        viewers = max(p.get("viewers") or 0 for p in perf)
        per_viewer = up / viewers if viewers else 0.0
        if st.get("ok") and isinstance(st.get("up_mbps"), (int, float)) and st["up_mbps"] > 0:
            cap = float(st["up_mbps"])
            room = f" この上りでは、いまの画質で、見る人 約 {int(cap * UP_HEADROOM / per_viewer)} 人までが目安です。" if per_viewer > 0 else ""
            if up >= cap * UP_HEADROOM:
                out.append(_f("net_up", "bad", "net", "回線: 上りが足りません",
                              f"配信中に、最大 {up:.1f} Mbps 送っていました(見る人 約 {viewers} 人。見る人 1 人ごとに、同じ量を送ります)。"
                              f"回線テストの上りは {cap:.1f} Mbps です。{room}",
                              "画質を下げると、1 人あたりの量が減ります。VRChat では、同じインスタンスで動画を読み込んでいる全員が「見る人」になります。"))
            else:
                out.append(_f("net_ok", "ok", "net", "回線(上り)は足りています",
                              f"配信中の最大 {up:.1f} Mbps(見る人 約 {viewers} 人)に対して、回線テストの上りは {cap:.1f} Mbps です。{room}"))
        else:
            out.append(_f("net_unknown", "warn", "net", "回線テストをしていないので、上りが足りているか分かりません",
                          f"配信中は、最大 {up:.1f} Mbps 送っていました(見る人 約 {viewers} 人。見る人 1 人ごとに、同じ量を送ります)。",
                          "配信を止めて、「設定」→「画質」の「回線テスト」をしてから、もう一度レポートを作ってください。"))
    cap = float(st["up_mbps"]) if st.get("ok") and isinstance(st.get("up_mbps"), (int, float)) and st["up_mbps"] > 0 else None
    for mt in (facts.get("marks") or [])[-3:]:                       # 「カクついた」を押した時刻: その時点までの記録(押した瞬間に 1 行にしている)
        near = [p for p in perf if 0 <= p["t"] - mt <= 40]
        when = time.strftime("%H:%M:%S", time.localtime(mt))
        if not near:
            out.append(_f("mark", "info", "info", f"{when} に「カクついた」: その前後の記録がありません"))
            continue
        lv, kind, text = why(near[0], cap)
        out.append(_f("mark", lv, kind, f"{when} に「カクついた」: {text}"))
    events = facts.get("events") or []
    reconnects = sum(1 for e in events if re.search(r"つなぎ直|再接続|応答が途絶え", e))
    if reconnects >= 2:
        out.append(_f("net_tunnel", "warn", "net", f"外部公開(Cloudflare)の接続が不安定でした({reconnects} 回、つなぎ直し)",
                      "見る人の映像が止まるのは、つなぎ直している間です。",
                      "ルーターの再起動、VPN を切る、ほかの大きな通信(アップロード・ダウンロード)を止める、を試してください。"))
    stops = [e for e in events if "配信が止まり" in e or "映像の出力" in e]
    if stops:
        out.append(_f("stopped", "warn", "info", f"配信が止まった・作り直したことがあります({len(stops)} 回)", stops[-1]))
    if isinstance(bench_sp, (int, float)):
        label = facts.get("bench_label", "")
        if bench_sp < 1.3:
            out.append(_f("bench_slow", "bad" if bench_sp < 1.0 else "warn", "spec", f"この PC では、いまの画質の圧縮に余裕がありません({label}: {bench_sp:.1f} 倍)",
                          "試しの映像を圧縮した速さです。1 倍より遅いと、配信が遅れます(ゲームを動かすと、さらに遅くなります)。",
                          "画質を「互換性優先」にしてください。"))
        else:
            out.append(_f("bench_ok", "info", "spec", f"圧縮の速さ(試し): {label} で {bench_sp:.1f} 倍",
                          "1 倍以上なら、圧縮は間に合います(ゲームを止めた状態で測っています)。"))
    out.sort(key=lambda f: LEVEL_ORDER.get(f["level"], 9))
    out.insert(0, _verdict(out, bool(perf)))
    return out


def _verdict(findings: list[dict], has_perf: bool) -> dict:
    bad = {f["kind"] for f in findings if f["level"] == "bad"}
    warn = {f["kind"] for f in findings if f["level"] == "warn"}
    if "spec" in bad and "net" in bad:
        return _f("verdict", "bad", "both", "見立て: PC の性能と、回線の両方が足りません")
    if "spec" in bad:
        return _f("verdict", "bad", "spec", "見立て: PC の性能(スペック)が原因です")
    if "net" in bad:
        return _f("verdict", "bad", "net", "見立て: 回線(上り)が原因です")
    if not has_perf:
        return _f("verdict", "info", "info", "見立て: まだ判断できません(配信中の記録がありません)")
    if warn:
        return _f("verdict", "warn", "info", "見立て: はっきりした原因は見つかりませんでした(確認してほしい点があります)")
    return _f("verdict", "ok", "viewer", "見立て: 送る側(この PC と回線)には、問題は見つかりませんでした",
              "見る人の回線(下り)や、VRChat の動画プレイヤーの側の可能性があります。",
              "見る人に、プレイヤーの読み直し(Reload / Resync)を頼んでください。見る人の回線が細いときは、画質を下げてください。")


# ---------------- 文章にする ----------------

def _pc_line(si: dict) -> list[str]:
    gpus = ", ".join(f"{g['name']}" + (f"({g['vram_gb']} GB)" if g.get("vram_gb") else "") for g in si.get("gpus", [])) or "-"
    ram = f"{si['ram_gb']} GB" if si.get("ram_gb") else "-"
    return [f"Windows: {si.get('os') or '-'} / 電源: {si.get('power') or '-'}",
            f"CPU: {si.get('cpu') or '-'}({si.get('threads') or '-'} スレッド) / メモリ: {ram}",
            f"GPU: {gpus}"]


def render(facts: dict, findings: list[dict]) -> str:
    """レポートの全文(使う人が読んで、そのまま送れる文章)。"""
    si = facts.get("system") or {}
    st = facts.get("speedtest") or {}
    lines = ["# VRChat 画面配信 診断レポート", f"作成: {facts.get('created', '')} / アプリの版: {facts.get('version', '-')}", ""]
    lines += ["## 見つかったこと"]
    for f in findings:
        lines.append(f"- [{LEVEL_NAME.get(f['level'], '')}] {f['title']}")
        if f.get("detail"):
            lines.append(f"  {f['detail']}")
        if f.get("fix"):
            lines.append(f"  → {f['fix']}")
    lines += ["", "## この PC", *_pc_line(si)]
    for g in si.get("gpus", []):
        if g.get("driver"):
            lines.append(f"  {g['name']}: ドライバ {g['driver']}")
    lines += ["", "## 設定", facts.get("settings_line", "-")]
    if st.get("ok"):
        lines += ["", "## 回線テスト", f"上り {st.get('up_mbps')} Mbps / 往復 {st.get('rtt_ms')} ms" + (f"({st['at']})" if st.get("at") else "")]
    else:
        lines += ["", "## 回線テスト", "まだしていません"]
    perf = facts.get("perf") or []
    if perf:
        lines += ["", f"## 配信中の記録(30 秒ごと、最新の配信 {len(perf)} 件のうち、新しい 20 件)"]
        lines += ["(GPU は、このアプリ以外(ゲームなど)の 3D の使用率。圧縮は、動画の圧縮の回路の使用率)"]
        lines += [f"{p['time']} " + format_perf(p)[4:] for p in perf[-20:]]
    ev = facts.get("events") or []
    if ev:
        lines += ["", "## 主な出来事(個人の情報は消してあります)", *ev]
    return "\n".join(lines) + "\n"


def issue_url(facts: dict, findings: list[dict], max_len: int = 6000) -> str:
    """GitHub の報告ページを、要点(見つかったこと・PC・設定)を書き込んだ状態で開くリンク。全文は、ファイルを添えてもらう。
    日本語は 1 文字が 9 バイトになるので、リンクが max_len を超えない所まで、行を足す(長すぎると、開けないことがある)。"""
    si = facts.get("system") or {}
    title = f"診断レポート: {findings[0]['title'].removeprefix('見立て: ')}" if findings else "診断レポート"
    head = ["(この下に、保存した診断レポートのファイルを、ドラッグして添えてください)", f"アプリの版: {facts.get('version', '-')}"]
    rest = ["", "## 見つかったこと", *[f"- [{LEVEL_NAME.get(f['level'], '')}] {f['title']}" for f in findings[:8]],
            "", "## この PC", *_pc_line(si), "", "## 設定", facts.get("settings_line", "-"),
            "", "## 困っていること(わかる範囲で)", "- いつから / どの配信で / 見る人は何人くらい: "]
    make = lambda body: f"{ISSUES_URL}?" + urllib.parse.urlencode({"title": title[:100], "body": "\n".join(body)})   # noqa: E731
    body = head
    for ln in rest:
        if len(make(body + [ln])) > max_len:
            break
        body = body + [ln]
    return make(body)
