"""配信エンジン。

画面 → ffmpeg(エンコード) → MediaMTX(配信サーバー) → HLS 中継 → (cloudflared で外部公開)

UI(server.py)から使う。単体でも `python engine.py --source test` で動作確認できる。
"""
from __future__ import annotations

import argparse
import array
import ctypes
import ctypes.wintypes as wt
import hmac
import http.client
import json
import logging
import math
import os
import re
import secrets
import struct
import zlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import unicodedata
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass, field, fields, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import browserpolicy
import follow
import hotkey
import idleimage
import music_overlay
import paths
import quiet
import phonecam
import pinggy
import recorder
import relay
import report
import topaz
import updater
import vrcworld

log = logging.getLogger("vrcshare.engine")

BIN = paths.resource_dir() / "bin"
STREAM_PATH = "live"
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
_LOW_PRIORITY = False                                     # True の間に起動する配信用のプロセスは、通常より低い優先度で動く(ゲームを優先する)


def spawn_flags() -> int:
    """配信用のプロセスを起動するときの、creationflags。"""
    return CREATE_NO_WINDOW | (BELOW_NORMAL_PRIORITY_CLASS if _LOW_PRIORITY else 0)


def _own_handle(proc) -> int:
    """自分が起動した子プロセス(Popen)のハンドル。None なら、このアプリ自身(擬似ハンドル)。ほかのプロセスのハンドルは、開かない。"""
    if proc is None:
        return int(ctypes.c_void_p(ctypes.windll.kernel32.GetCurrentProcess()).value or -1)
    return int(getattr(proc, "_handle", 0) or 0)


def set_process_priority(proc, low: bool) -> bool:
    """自分が起動した子プロセス(Popen)の優先度を、通常 / 通常より低い、に切り替える。できなければ False。"""
    try:
        h = _own_handle(proc)
        if not h or proc is None:
            return False
        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]
        return bool(k32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS if low else NORMAL_PRIORITY_CLASS))
    except Exception:  # noqa: BLE001
        return False


def process_cpu_seconds(proc) -> Optional[float]:
    """自分が起動した子プロセス(Popen。None なら、このアプリ自身)が、これまでに使った CPU 時間(秒。カーネル + ユーザー)。取れなければ None。"""
    try:
        h = _own_handle(proc)
        if not h:
            return None
        k32 = ctypes.windll.kernel32
        k32.GetProcessTimes.argtypes = [wt.HANDLE, ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME)]
        c, e, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return None
        ticks = lambda f: (f.dwHighDateTime << 32) | f.dwLowDateTime        # noqa: E731  (100 ナノ秒)
        return (ticks(k) + ticks(u)) / 1e7
    except Exception:  # noqa: BLE001
        return None
TRYCLOUDFLARE_RE = re.compile(r"https://[-a-z0-9]+\.trycloudflare\.com")
AUTO_AUDIO = "__auto__"          # 配信開始時に自動で選ぶ
LOOPBACK_PREFIX = "loopback:"    # PC の出力音(WASAPI ループバック)
APP_PREFIX = "app:"              # 特定のアプリの音だけ(プロセス単位のループバック。例: "app:Spotify.exe")
SPOTIFY_EXE = "Spotify.exe"
APP_CHOICES = (("Spotify の音だけ", SPOTIFY_EXE), ("Chrome の音だけ", "chrome.exe"), ("Edge の音だけ", "msedge.exe"),
               ("Firefox の音だけ", "firefox.exe"), ("Discord の音だけ", "Discord.exe"))
TONE_AUDIO = "__tone__"          # テスト映像用の「ピッ」という音(音声の経路だけを確かめる)
SILENCE_AUDIO = "__silence__"    # 音声「なし」。無音の音声トラックを流す(配信中に、あとから、取り込む音を選べるように)
MIX_AUDIO = "__mix__"            # 画面の「自動」: 起動中のアプリの音を、アプリごとに音量を変えて混ぜる
# 既定でミュートにするアプリ: VRChat(配信を VRChat で見ると、音が回り込んで、エコーになる)と、通話・チャットのアプリ
# (通話の相手の声が、うっかり、配信に流れないように)。必要なら、ミキサーで、ミュートを外す。
MIX_DEFAULT_MUTED = {"vrchat.exe", "discord.exe", "discordptb.exe", "discordcanary.exe", "teams.exe", "ms-teams.exe", "zoom.exe",
                     "slack.exe", "line.exe", "skype.exe", "webex.exe", "whatsapp.exe", "telegram.exe", "signal.exe", "viber.exe"}
# 音量の余裕(ヘッドルーム)。32bit のミキサーで、-12 dB 下げて混ぜ、ffmpeg で +12 dB に戻してから、リミッターをかける。
# 複数のアプリが大きな音を出しても、混ぜた時点で割れない(OBS と同じ考え方)。
HEADROOM = 0.25
S32_INFO = {"defaultSampleRate": 48000, "maxInputChannels": 2, "fmt": "s32le"}
# リミッター: -1 dBFS を超えさせない(音割れの防止)。小さい音は、変えない。OBS の「リミッター」フィルタと同じ役割。
LIMITER = "alimiter=limit=0.891:level_out=0.891:attack=5:release=60"
# 自動音量。60 ミリ秒の枠・3 枠の窓で、すばやく追いつく(実測: 大きい区間と小さい区間の差 20.2 dB → 約 13.8 dB。追加の遅れは、約 0.2 秒)。
# 最大の持ち上げは 15 倍(約 24 dB)まで: 無音に近い部分の雑音を、持ち上げすぎない
AUDIO_BACKLOG_SEC = 0.5          # L3: 取り込んだ音を溜める上限(秒)。ffmpeg が詰まったあとに、遅れたまま流し続けない(以前は 2 秒)
FFMPEG_STALL_SEC = 15.0          # S3: ffmpeg の出力がこれだけ止まったら、立ち上げ直す
FFMPEG_STARTUP_GRACE_SEC = 15.0  # 起動直後は、最初の出力まで、さらにこれだけ待つ
BLACKOUT_POLL_SEC = 0.08      # 見せたくないウィンドウを探す間隔(短いほど露出を減らせるが、開いた直後の数フレームは取り込まれ得る)
BLACKOUT_CLEAR_SEC = 2.0      # 見せたくないウィンドウが、見えなくなってから、映像を戻すまで(一瞬の切り替えで、点滅しない)
# 見せたくないウィンドウの、ひな形(「加える」で、まとめて、登録できる)。プログラム名は、公開されている、よく使われるものの、実行ファイル名
BLACKOUT_PRESETS = [
    {"id": "password", "label": "パスワード管理アプリ", "rules": [
        {"exe": "1password.exe", "label": "1Password"}, {"exe": "bitwarden.exe", "label": "Bitwarden"},
        {"exe": "keepass.exe", "label": "KeePass"}, {"exe": "keepassxc.exe", "label": "KeePassXC"},
        {"exe": "dashlane.exe", "label": "Dashlane"}, {"exe": "nordpass.exe", "label": "NordPass"},
        {"exe": "enpass.exe", "label": "Enpass"}]},
]
LEVELER = "dynaudnorm=f=60:g=3:p=0.8:m=15:s=5:t=0.003"      # t: ピークが -50 dB より小さい部分(雑音・無音)は、持ち上げない(実測: -40 dB だと、小さい区間まで、持ち上がらなくなる)
TUNNEL_TIMEOUT_SEC = 80
MAX_TUNNEL_RESTARTS = 8
CF_NAME_MISSING = "Cloudflare の DNS に、リンクの名前が載りません"   # 一時公開の名前が、Cloudflare 側で作られない(この PC の問題ではない)
TUNNEL_SLOW_RETRY_SEC = 300      # M17: 再接続の上限に達したあとも、この間隔で、ゆっくり試し続ける(夜間の無人配信でも回復する)
LYRIC_STYLES = ("standard", "large", "karaoke", "side")
MUSIC_SOURCES = ("auto", "any", "spotify")   # auto: 音楽アプリだけ / any: ブラウザなども(明示的に選んだときだけ) / spotify
RTSP_TUNNEL_TIMEOUT_SEC = 45     # Pinggy: 接続して、リンクを受け取り、外から届くと確かめるまで
RTSP_STABLE_SEC = 30              # Pinggy: 公開してから、これより短く切れたものは、「安定していない」(失敗に数える)
OWN_WINDOW_TITLES = ("VRChat 画面配信",)      # このアプリ自身の窓は、追いかけない
FOLLOW_WAIT_MSG = "配信するウィンドウを待っています。見つかり次第、自動で映します(それまでは、待機の画像を映しています)。"
FOLLOW_MAX_RESTARTS = 4                       # 追従: 同じウィンドウの取り込みが、30 秒のうちに、これだけ続けて止まったら、取り込めないとみなす
TOPAZ_OK_SEC = 6                 # TopazChat: 送信を始めて、この秒数、続いたら「つながった」とみなす(つながらないときは、すぐ終了する)
TOPAZ_STABLE_SEC = 30            # TopazChat: これより短く切れたものは、「安定していない」(失敗に数える)
TOPAZ_FALLBACK_SEC = 45         # 外部公開のリンクが、この秒数、出ないままなら、代わりに TopazChat で配信する
MAX_TOPAZ_FAILS = 5              # TopazChat: 続けて失敗した回数の上限
MAX_RTSP_TUNNEL_FAILS = 4        # Pinggy: 続けて失敗した回数の上限(60 分ごとの切れは、失敗に数えない)
PUBLISH_USER = "pub"             # 配信(publish)用のユーザー名。パスワードは、配信のたびに、ランダムに作る


# --------------------------------------------------------------------------
# 設定とプリセット
# --------------------------------------------------------------------------
PRESETS: dict[str, dict[str, Any]] = {
    # おすすめ: ほとんどのワールド・回線で無難。低遅延寄り。
    # 画質は「1 フレームあたりのビットレート」で決まる(fps を 2 倍にすると、同じ画質には約 2 倍が必要)。
    # 区間はどれも 1.0 秒: 0.5 秒は Cloudflare への問い合わせが倍になり、Windows の再生機能で映らないこともあった(docs/12)。
    "recommended": {"height": 1080, "fps": 30, "bitrate_kbps": 6000, "segment": 1.0, "profile": "high"},
    # 互換性・安定性優先: Quest やモバイル、遅い回線、古い PC 向け。
    "compat": {"height": 720, "fps": 30, "bitrate_kbps": 3000, "segment": 1.0, "profile": "main"},
    # 高画質: 上り回線に余裕があるとき。Cloudflare 経由の 1080p 60fps で低遅延と安定性を両立する区間 1.0 秒。
    "quality": {"height": 1080, "fps": 60, "bitrate_kbps": 16000, "segment": 1.0, "profile": "high"},
}

# 画質の「自動」: 配信する PC の重さを見て、この段階を上下する(下ほど軽い)。始めは AUTO_START(1080p30)。
AUTO_LADDER: list[dict[str, Any]] = [
    {"height": 1080, "fps": 60, "bitrate_kbps": 8000, "segment": 1.0, "profile": "high"},
    {"height": 1080, "fps": 30, "bitrate_kbps": 6000, "segment": 1.0, "profile": "high"},
    {"height": 720, "fps": 30, "bitrate_kbps": 3000, "segment": 1.0, "profile": "main"},
    {"height": 720, "fps": 30, "bitrate_kbps": 2000, "segment": 1.0, "profile": "main"},
]
AUTO_START = 1
PRESETS["auto"] = AUTO_LADDER[AUTO_START]


class AutoQuality:
    """画質の「自動」の判断だけを行う(作り直しは Streamer)。変えるたびに見る人の映像が 1〜2 秒止まるので、慎重に動かす。
    下げる: 圧縮が実時間に追いつかない(速さ < 0.85)か、取り込みのコマの飛ばしが 10 秒に 3 回以上、が 10 秒続いたとき。
    上げる: 速さ >= 0.98 で飛ばしなし、が 2 分続いたとき。上げて 5 分以内に下げたら、30 分は上げない。"""
    DOWN_AFTER, UP_AFTER, SETTLE, WINDOW = 10.0, 120.0, 20.0, 10.0
    BOUNCE, HOLD_UP, DROPS_BAD = 300.0, 1800.0, 3

    def __init__(self, level: int = AUTO_START, now: float = 0.0) -> None:
        self.level = level
        self.changed_at = now
        self.up_at = -1e9
        self.no_up_until = 0.0
        self.bad_since: Optional[float] = None
        self.good_since: Optional[float] = None
        self._drops: deque[tuple[float, int]] = deque()

    def feed(self, now: float, speed: Optional[float], drops_total: int) -> Optional[int]:
        """いまの様子を渡す。段階を変えるべきときだけ、新しい段階を返す。"""
        self._drops.append((now, drops_total))
        while len(self._drops) > 1 and now - self._drops[0][0] > self.WINDOW:
            self._drops.popleft()
        if speed is None or now - self.changed_at < self.SETTLE:     # 変えた直後は、立ち上がりの乱れを見ない
            self.bad_since = self.good_since = None
            return None
        recent = drops_total - self._drops[0][1]
        if speed < 0.85 or recent >= self.DROPS_BAD:
            self.good_since = None
            self.bad_since = now if self.bad_since is None else self.bad_since
            if now - self.bad_since >= self.DOWN_AFTER and self.level < len(AUTO_LADDER) - 1:
                if now - self.up_at < self.BOUNCE:
                    self.no_up_until = now + self.HOLD_UP
                return self.level + 1
        elif speed >= 0.98 and recent == 0:
            self.bad_since = None
            self.good_since = now if self.good_since is None else self.good_since
            if now - self.good_since >= self.UP_AFTER and self.level > 0 and now >= self.no_up_until:
                return self.level - 1
        else:
            self.bad_since = self.good_since = None
        return None

    def applied(self, level: int, now: float) -> None:
        if level < self.level:
            self.up_at = now
        self.level = level
        self.changed_at = now
        self.bad_since = self.good_since = None
        self._drops.clear()


def auto_level_of(s: "Settings") -> Optional[int]:
    """設定が、自動の段階のどれか(なければ None)。"""
    for i, lv in enumerate(AUTO_LADDER):
        if (s.height, s.fps, s.bitrate_kbps) == (lv["height"], lv["fps"], lv["bitrate_kbps"]):
            return i
    return None


# 音楽モードの映像(ジャケット・ぼかし背景・多言語歌詞・波形)。動きが少ないので低いビットレートで十分。音声は別に 192kbps。
MUSIC_VIDEO: dict[str, Any] = {"height": 720, "fps": 15, "bitrate_kbps": 1200, "segment": 1.0, "profile": "main"}
MUSIC_BG = "0x0f0f12"
MUSIC_FONTS = (r"C:\Windows\Fonts\YuGothM.ttc", r"C:\Windows\Fonts\meiryo.ttc",
               r"C:\Windows\Fonts\msgothic.ttc", r"C:\Windows\Fonts\arial.ttf")


def _clean_mix(v: Any) -> dict:
    """アプリごとの音量の設定を、安全な形にそろえる(壊れた保存ファイルや、不正な入力でも落ちない)。"""
    out: dict[str, dict] = {}
    if not isinstance(v, dict):
        return out
    for k, e in list(v.items())[:200]:
        if not isinstance(k, str) or not isinstance(e, dict) or not k.strip():
            continue
        try:
            vol = max(0, min(int(e.get("vol", 100)), 150))
        except (TypeError, ValueError):
            vol = 100
        out[k.strip().lower()[:80]] = {"vol": vol, "mute": bool(e.get("mute", False))}
    return out


EQ_MIN_DB, EQ_MAX_DB = -12, 12
EQ_BANDS: tuple[tuple[str, int, float, str], ...] = (
    ("eq_60", 60, 0.9, "60 Hz (超低音)"),
    ("eq_230", 230, 1.0, "230 Hz (低音)"),
    ("eq_910", 910, 1.0, "910 Hz (中音)"),
    ("eq_3600", 3600, 1.0, "3.6 kHz (中高音)"),
    ("eq_12000", 12000, 0.8, "12 kHz (高音)"),
)
EQ_PRESETS: dict[str, dict[str, Any]] = {
    "flat":  {"label": "フラット(オフ)",          "gains": [0, 0, 0, 0, 0],   "desc": "音質を変えず、そのまま届けます。"},
    "movie": {"label": "映画・会話くっきり",      "gains": [-2, -1, 4, 3, 1], "desc": "こもった低音を抑え、セリフや声を聞きやすくします。"},
    "bass":  {"label": "ライブ重低音",            "gains": [6, 4, 0, 1, 3],   "desc": "迫力のある重低音と抜けのよい高音にします。"},
    "vocal": {"label": "ボーカル・歌詞くっきり",  "gains": [-2, 0, 4, 4, 2],  "desc": "歌声やアコースティック楽器を前に出します。"},
    "club":  {"label": "ダンス・EDM(ドンシャリ)", "gains": [5, 2, -2, 2, 5],  "desc": "低音と高音を強調したクラブ・ダンスワールド向けです。"},
    "night": {"label": "深夜・ささやき最適化",    "gains": [-4, -1, 3, 2, -2], "desc": "響く低音や刺さる高音を抑え、小音量でも聞きやすくします。"},
}


def _clean_eq_bands(v: Any) -> list[int]:
    if not isinstance(v, (list, tuple)):
        return [0, 0, 0, 0, 0]
    out: list[int] = []
    for i in range(len(EQ_BANDS)):
        raw = v[i] if i < len(v) else 0
        try:
            if isinstance(raw, bool):
                g = 0
            else:
                fx = float(raw)
                g = int(round(fx)) if math.isfinite(fx) else 0
        except (TypeError, ValueError, OverflowError):
            g = 0
        out.append(max(EQ_MIN_DB, min(EQ_MAX_DB, g)))
    return out


def eq_gains(s: "Settings") -> list[int]:
    """現在有効な 5 バンド EQ ゲイン [dB] を返す。"""
    if s.audio_eq_preset == "custom":
        return _clean_eq_bands(s.audio_eq_bands)
    preset = EQ_PRESETS.get(s.audio_eq_preset)
    return list(preset["gains"]) if preset else [0, 0, 0, 0, 0]


def eq_filter_parts(s: "Settings") -> list[str]:
    """0 dB 以外のバンドだけ FFmpeg equalizer フィルタ式を組み立てる。"""
    out: list[str] = []
    for (_key, freq, q, _lbl), g in zip(EQ_BANDS, eq_gains(s)):
        if g != 0:
            out.append(f"equalizer=f={freq}:t=q:w={q}:g={g}")
    return out


@dataclass
class Settings:
    source: str = "monitor"      # monitor | window | music | test
    monitor_index: int = 0       # ddagrab の output_idx
    window_hwnd: int = 0         # source == window のとき
    window_title: str = ""       # 表示・ログ用
    # S5: 既定は compat(720p)。1080p の組み合わせは、実機の VRChat(AVPro)で映らなかった例があり、確認が済むまで既定にしない(docs/12)
    preset: str = "compat"  # compat | auto(PC の重さに合わせて自動) | recommended | quality | custom
    height: int = 1080           # 出力の高さ上限。0 = 元サイズ  (custom のとき有効)
    fps: int = 30                # (custom のとき有効)
    bitrate_kbps: int = 4000     # (custom のとき有効)
    segment: float = 1.0         # HLS のセグメント秒数(画面では選ばせない。effective() で 1.0 に固定する)
    profile: str = "high"        # H.264 プロファイル(custom のとき有効)
    audio_device: str = AUTO_AUDIO  # "" = 音声なし / AUTO_AUDIO / "loopback:名前" / DirectShow 名
    encoder: str = "auto"        # auto | h264_nvenc | h264_amf | h264_qsv | libx264 | h264_mf
    lyrics: bool = True          # 音楽モード: 歌詞を映像に出す(曲名・アーティスト・曲の長さを lrclib.net に送って検索する)
    mix: dict = field(default_factory=dict)   # アプリごとの音量: {"実行ファイル名(小文字)": {"vol": 0〜150, "mute": 真偽}}
    audio_delay_ms: int = 0      # 音を映像より遅らせる(ミリ秒)。映像が遅れて見えるときの、音のずれ補正(OBS の「同期オフセット」)
    audio_level: bool = False    # 自動音量: 場面で大きくなったり小さくなったりする音を、聞きやすい大きさにそろえる(dynaudnorm)
    audio_compress: bool = False # 音量を自動でそろえる(小さい声を持ち上げ、大きい音を抑える。OBS の「コンプレッサー」)
    audio_eq_preset: str = "flat"  # イコライザーのプリセット: flat | movie | bass | vocal | club | night | custom
    audio_eq_bands: list = field(default_factory=lambda: [0, 0, 0, 0, 0])  # カスタム EQ 5 バンド [60, 230, 910, 3600, 12000 Hz] (-12〜+12 dB)
    auto_update: bool = True     # 同梱の部品(MediaMTX・cloudflared・FFmpeg)を、自動で最新にする(updater.py)
    low_latency: bool = True     # 再生リストを、新しい 4 個に短くして、プレイヤーの遅れを小さくする(trim_playlist)
    lan: bool = False            # LAN にも公開する
    tunnel: bool = True          # Cloudflare Tunnel で外部公開する
    topaz: bool = False          # TopazChat にも送る(720p まで・2 Mbps 以下。topaz.py)
    topaz_key: str = ""          # TopazChat の配信キー(ワールドのプレイヤーに表示されている英数字)
    fx_brightness: int = 0       # 映像の補正(OBS の「色補正」「シャープ」フィルターに相当): 明るさ -50〜50
    fx_contrast: int = 100       # コントラスト 50〜150(%)
    fx_saturation: int = 100     # 彩度 0〜200(%)
    fx_gamma: int = 100          # ガンマ 50〜200(%)
    fx_sharpen: int = 0          # シャープ 0〜100
    record: bool = False         # 配信と同時に、ビデオフォルダへ録画する(recorder.py。再エンコードなし)
    replay_seconds: int = 0      # リプレイバッファ: 直近の N 秒を、いつでも保存できるようにする(0 = オフ。15・30・60・120)
    hotkeys: dict = field(default_factory=dict)   # ホットキー(hotkey.py): {"mute": "Ctrl+Alt+M", "hide": ..., "replay": ...}
    world_watch: bool = True     # VRChat のログを読んで、ワールドの移動を知らせる(読むだけ。ワールドの名前は、読まない)
    world_autocopy: bool = False  # ワールドが変わったとき、リンクを、自動でコピーする(貼り直しやすくする)
    low_priority: bool = False   # 配信用のプロセス(ffmpeg 等)を、通常より低い優先度で動かす(CPU の取り合いになったとき、ゲームを優先する)
    link_token: bool = True      # 視聴リンクに、推測できない合言葉(ランダムな文字列)を入れる(作り直すと、古いリンクは、使えなくなる)
    pip_corner: str = "br"       # ピクチャ・イン・ピクチャ: 重ねる隅(tl 左上 / tr 右上 / bl 左下 / br 右下)
    pip_size: int = 25           # 同じく、大きさ(枠の幅に対する、%)
    blackout: bool = False       # 見せたくないウィンドウ(下のルール)が、画面に出たら、自動で、映像を隠す(閉じたら、自動で戻る)
    blackout_rules: list = field(default_factory=list)   # 見せたくないウィンドウ(プログラム・タイトルの一部)
    live_switch: bool = True     # 既定でオン: 「画面」配信でも「映像を隠す」・自動ブラックアウトを使えるように。「画面」で始めても、配信中に、ウィンドウへ切り替えられるようにする(取り込みを、ウィンドウ配信と同じ中継にする。負荷が、少し増える)
    window_follow: bool = True   # ウィンドウ配信: 閉じて開き直した・別のウィンドウに切り替わったとき、自動で追いかける(follow.py)
    window_rules: list = field(default_factory=list)   # 追いかけるウィンドウ(優先順)。空なら、選んだウィンドウと、同じ種類のウィンドウ
    rtsp_tunnel: bool = False    # Pinggy(無料)で、RTSP(低遅延)も外部公開する。60 分ごとにリンクが変わる(pinggy.py)
    music_source: str = "auto"   # 音楽モードの取得元: auto(音楽アプリだけ: Spotify/Apple Music等) | any(ブラウザも: YouTube Music等) | spotify(Spotify固定)
    music_blur_bg: bool = True   # 音楽モード: ジャケットをぼかした背景を表示する
    music_visualizer: bool = True  # 音楽モード: 音に合わせたリアルタイム波形ビジュアライザーを重ねる
    music_progress: bool = True  # 音楽モード: 再生バーと経過時間/曲の長さを表示する
    music_color_theme: bool = True  # 音楽モード: ジャケット代表色をテーマカラーに反映する
    music_beat_react: bool = True   # 音楽モード: 低音ビートに合わせてジャケット拡大・背景明滅する
    music_transition: bool = True   # 音楽モード: 曲切替時にクロスフェード・スライドイン・NEXT 表示を行う
    lyric_style: str = "standard"  # 音楽の画面のデザイン: standard(左にジャケット) | large(歌詞を大きく) | karaoke(色のカードに歌詞) | side(ジャケットを中央に)
    show_cursor: bool = True     # 画面・ウィンドウ配信にマウスカーソルを映す(False で隠す)
    browser_keep_drawing: bool = True  # Chrome・Edge・Brave を映すとき、隠れても描き続ける設定を、アプリを閉じるまで入れる(browserpolicy.py)
    # S4: 既定はオフ。判定に使うのは ffmpeg の進み(PC の負荷)だけで、回線の混雑には反応しない。下げるときに配信を数秒止めて立て直す
    adaptive_bitrate: bool = False  # PC の負荷で映像の出力が遅れ続けたとき、自動でビットレートを下げる
    notify_sound: bool = True    # 回線復帰やリンク変更・ワールド移動を音で知らせる
    yt_clipboard: bool = False   # YouTube: クリップボードの YouTube URL を自動で変換してコピーする
    yt_vrclog: bool = False      # YouTube: VRChat のログで再生しようとした YouTube URL を自動で変換する
    yt_auto_update: bool = True  # YouTube: 取得エンジン(yt-dlp / yt-dlp-ejs)を自動で更新する
    quiet_local: str = "auto"    # PC では鳴らさない(VRChat の中で聞く): auto(VRChat が起動している間だけ) | always | off
    quiet_device: str = ""       # 取り込むアプリを移す先の出力機器の ID(空 = 自動で選ぶ)
    yt_allow720: bool = False    # YouTube: 1080p がないとき 720p の HLS リンクを許可する

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        """辞書から作る。未知のキーは無視し、型や範囲が不正な値は既定値に戻す(UI や保存ファイルが壊れていても落ちない)。"""
        base = cls()
        kw: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in d:
                continue
            default = getattr(base, f.name)
            v = d[f.name]
            try:
                if isinstance(default, bool):
                    if not isinstance(v, bool):
                        raise ValueError
                    kw[f.name] = v
                elif isinstance(default, dict):
                    kw[f.name] = _clean_mix(v) if f.name == "mix" else (hotkey.clean_bindings(v) if f.name == "hotkeys" else {})
                elif isinstance(default, list):
                    if f.name == "audio_eq_bands":
                        kw[f.name] = _clean_eq_bands(v)
                    else:
                        kw[f.name] = (follow.clean_rules(v) if f.name == "window_rules"
                                      else follow.clean_rules(v, follow.BLACKOUT_MAX) if f.name == "blackout_rules" else [])
                elif isinstance(default, int):
                    if isinstance(v, bool) or (isinstance(v, float) and not math.isfinite(v)):
                        raise ValueError                                   # True を 1 にしない
                    kw[f.name] = int(v)
                elif isinstance(default, float):
                    if isinstance(v, bool):
                        raise ValueError
                    x = float(v)
                    if not math.isfinite(x):
                        raise ValueError
                    kw[f.name] = x
                else:
                    if not isinstance(v, str):
                        raise ValueError                 # None・数・真偽を、文字列("None" など)に変えて、有効な値にしない
                    kw[f.name] = v
            except (TypeError, ValueError, OverflowError):
                continue
        s = replace(base, **kw)
        # 範囲の補正
        if s.source not in ("monitor", "window", "music", "phone", "test"):
            s.source = "monitor"
        if s.preset not in (*PRESETS, "custom"):
            s.preset = "compat"
        if s.encoder not in ("auto", "h264_nvenc", "h264_amf", "h264_qsv", "libx264", "h264_mf"):
            s.encoder = "auto"
        if s.profile not in ("baseline", "main", "high"):
            s.profile = "high"
        s.monitor_index = max(0, min(s.monitor_index, 15))
        s.fps = max(10, min(s.fps, 60))
        s.bitrate_kbps = max(500, min(s.bitrate_kbps, 30000))
        s.height = 0 if s.height <= 0 else max(240, min(s.height, 2160))
        s.segment = max(0.25, min(s.segment, 2.0))
        s.audio_delay_ms = max(0, min(s.audio_delay_ms, 2000))
        s.replay_seconds = recorder.clean_replay_seconds(s.replay_seconds)
        s.fx_brightness = max(-50, min(s.fx_brightness, 50))
        s.fx_contrast = max(50, min(s.fx_contrast, 150))
        s.fx_saturation = max(0, min(s.fx_saturation, 200))
        s.fx_gamma = max(50, min(s.fx_gamma, 200))
        s.fx_sharpen = max(0, min(s.fx_sharpen, 100))
        s.topaz_key = topaz.clean_key(s.topaz_key)      # URL の一部になるので、使える文字だけ
        if s.pip_corner not in PIP_CORNERS:
            s.pip_corner = "br"
        s.pip_size = max(10, min(s.pip_size, 50))
        if s.music_source not in MUSIC_SOURCES:
            s.music_source = "auto"
        if s.lyric_style not in LYRIC_STYLES:
            s.lyric_style = "standard"
        if s.quiet_local not in quiet.MODES:
            s.quiet_local = "auto"
        if not isinstance(s.quiet_device, str) or len(s.quiet_device) > 200:
            s.quiet_device = ""
        if s.audio_eq_preset not in EQ_PRESETS and s.audio_eq_preset != "custom":
            s.audio_eq_preset = "flat"
        s.audio_eq_bands = _clean_eq_bands(s.audio_eq_bands)
        return s

    def effective(self) -> "Settings":
        """プリセットを反映した、実際に使う値。custom のときは個別の値をそのまま使う。
        音楽モードの映像は、曲名と波形だけの軽いものなので、画質の設定は使わず、固定の値にする。"""
        if self.source == "music":
            return replace(self, **MUSIC_VIDEO)
        p = PRESETS.get(self.preset)
        return replace(self, **p) if p else replace(self, segment=1.0)   # カスタムでも区間は固定(古い設定の 0.5・2.0 を引き継がない)


@dataclass
class Ports:
    rtsp: int = 8554
    hls: int = 8888        # 公開側(視聴者・トンネルが見る。HlsProxy が待ち受ける)
    internal: int = 8889   # MediaMTX の HLS(この PC 内部専用)
    rtmp: int = 0          # MediaMTX の内部 RTMP(0 より大きいとき ffmpeg → MediaMTX の映像/音声同期に使う。127.0.0.1 専用)


PREFERRED_PORTS: tuple[int, int, int] = (8554, 8888, 8889)   # 開発・試験では、別の値にして、使用中のアプリと衝突させない


def _can_bind(host: str, port: int) -> bool:
    """そのポートを、自分が待ち受けに使えるか。

    bind できるかに加えて、実際に接続できてしまう(= 誰かが待ち受けている)ことも調べる。
    Windows では、相手が 0.0.0.0 で待ち受けていても、127.0.0.1 の bind が成功してしまうことがあるため。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind((host, port))
    except (OSError, OverflowError):  # 使用中、権限なし、範囲外のポート番号
        return False
    finally:
        s.close()
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        return False                  # 接続できた = すでに誰かが待ち受けている
    except OSError:
        return True


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def pick_ports(lan: bool, preferred: Optional[tuple[int, int, int]] = None) -> Ports:
    """既定のポートが使用中なら、空いているポートに自動で切り替える。"""
    preferred = preferred or PREFERRED_PORTS
    host = "0.0.0.0" if lan else "127.0.0.1"
    chosen: list[int] = []
    for pref in preferred:
        if pref not in chosen and _can_bind(host, pref) and _can_bind("127.0.0.1", pref):
            chosen.append(pref)
        else:
            p = _free_port()
            while p in chosen:
                p = _free_port()
            chosen.append(p)
    return Ports(*chosen)


# --------------------------------------------------------------------------
# 子プロセスをアプリ終了時に道連れで終了させる(Windows Job Object)
# --------------------------------------------------------------------------
class _Job:
    def __init__(self) -> None:
        self.handle = None
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.restype = wt.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
            k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
            k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]

            class BASIC(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD),
                ]

            class IOC(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOp", "WriteOp", "OtherOp", "ReadB", "WriteB", "OtherB")]

            class EXT(ctypes.Structure):
                _fields_ = [
                    ("Basic", BASIC),
                    ("Io", IOC),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            h = k32.CreateJobObjectW(None, None)
            info = EXT()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not h or not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise OSError(f"Job Object を設定できません(エラー {k32.GetLastError()})")
            self.handle = h
            self._k32 = k32
        except Exception:
            log.exception("Job Object の作成に失敗(子プロセスの道連れ終了は無効)")
            self.handle = None

    def add(self, proc: subprocess.Popen) -> None:
        if self.handle:
            try:
                ok = self._k32.AssignProcessToJobObject(self.handle, int(proc._handle))  # type: ignore[attr-defined]
                err = 0 if ok else self._k32.GetLastError()
            except Exception as e:  # noqa: BLE001
                ok, err = False, e
            if not ok:
                # 黙って続けると、アプリが落ちたときに、ffmpeg などが残って、配信が止まらないことがある
                log.warning("子プロセスを Job Object に登録できません(pid %s, %s)。アプリが異常終了すると、残るおそれがあります",
                            getattr(proc, "pid", "?"), err)


_JOB = _Job()


# --------------------------------------------------------------------------
# 環境の調査
# --------------------------------------------------------------------------
_UPDATER: Optional[updater.Updater] = None


def get_updater() -> updater.Updater:
    """部品の更新(updater.py)。同梱版は、BIN にある。更新版は、ユーザーのデータフォルダに別に置く。"""
    global _UPDATER
    if _UPDATER is None:
        _UPDATER = updater.Updater(BIN, selftests={"ffmpeg": _selftest_ffmpeg, "mediamtx": _selftest_mediamtx})
    return _UPDATER


_ADMIN: Optional[bool] = None


def running_as_admin() -> bool:
    """管理者として(昇格して)動いているか。"""
    global _ADMIN
    if _ADMIN is None:
        try:
            _ADMIN = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            _ADMIN = False
        if _ADMIN:
            log.warning("管理者として起動しています。更新で入れた部品は使わず、同梱版だけを使います(管理者でなくても動きます)")
    return _ADMIN


def component_exe(name: str) -> Path:
    """部品(mediamtx / cloudflared / ffmpeg)の実行ファイル。更新で入れた(動作確認済みの)版があれば、それ。なければ、同梱版。
    M6: 管理者として動いているときは、同梱版だけ。更新版はユーザーのフォルダにあり、昇格していないプログラムでも差し替えられるため。"""
    if running_as_admin():
        return BIN / f"{name}.exe"
    try:
        return get_updater().path_of(name)
    except Exception:  # noqa: BLE001
        log.exception("部品の場所を調べられません(%s)。同梱版を使います", name)
        return BIN / f"{name}.exe"


def _selftest_ffmpeg(stage: Path) -> None:
    """更新した FFmpeg の自己テスト: 使っている機能(フィルタ)があるか、実際に符号化できるか、いま使えるエンコーダが減っていないか。"""
    ff = str(stage / "ffmpeg.exe")
    r = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
    txt = r.stdout.decode("utf-8", "replace")
    need = ["ddagrab", "gfxcapture", "alimiter", "adelay", "acompressor", "dynaudnorm", "aresample", "drawtext", "overlay", "hwdownload", "showwaves"]
    missing = [n for n in need if not re.search(rf"\b{n}\b", txt)]
    if missing:
        raise updater.UpdateError("新しい FFmpeg に、必要な機能がありません: " + ", ".join(missing))
    r = subprocess.run([ff, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=48000", "-t", "1", "-af", LIMITER, "-c:v", "mpeg4", "-c:a", "aac", "-f", "null", "-"],
                       capture_output=True, timeout=60, creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0:
        raise updater.UpdateError("新しい FFmpeg で、符号化の試験に失敗しました")
    old = BIN / "ffmpeg.exe"
    if old.exists() and usable_encoders(str(old)) and not usable_encoders(ff):
        raise updater.UpdateError("新しい FFmpeg では、この PC の GPU エンコーダを使えません")


def _selftest_mediamtx(stage: Path) -> None:
    """更新した MediaMTX の自己テスト: このアプリの設定で、実際に起動して、待ち受けを始められるか。"""
    ports = Ports(_free_port(), _free_port(), _free_port())
    cfg = Path(tempfile.mkdtemp(prefix="mtxtest-")) / "mediamtx.yml"
    cfg.write_text(mediamtx_config(False, 0.5, ports), encoding="utf-8")
    p = subprocess.Popen([str(stage / "mediamtx.exe"), str(cfg)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         creationflags=CREATE_NO_WINDOW)
    try:
        ok = False
        for _ in range(30):
            time.sleep(0.2)
            if p.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", ports.rtsp), timeout=0.3).close()
                ok = True
                break
            except OSError:
                continue
        if not ok:
            raise updater.UpdateError("新しい MediaMTX が、このアプリの設定で起動しません")
    finally:
        if p.poll() is None:
            p.kill()
        shutil.rmtree(cfg.parent, ignore_errors=True)


def find_ffmpeg() -> Optional[str]:
    try:
        upd = get_updater().active_dir("ffmpeg")           # 更新で入れた(動作確認済みの)版を優先
    except Exception:  # noqa: BLE001
        upd = None
    if upd and (upd / "ffmpeg.exe").exists():
        return str(upd / "ffmpeg.exe")
    for cand in (BIN / "ffmpeg.exe", paths.app_dir() / "bin" / "ffmpeg.exe"):
        if cand.exists():
            return str(cand)
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (r"C:\FFmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\bin\ffmpeg.exe"):
        if Path(cand).exists():
            return cand
    return None


def ffmpeg_encodes(ffmpeg: str, enc: str) -> bool:
    """この ffmpeg で、試しの映像を 1 秒、実際に圧縮できるか(部品の更新版が壊れているのか、ほかの原因かを見分ける)。"""
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                            "-t", "1", "-pix_fmt", "yuv420p", *_encoder_args(enc, 1000, 1.0, "main"), "-f", "null", "-"],
                           capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def should_roll_back_ffmpeg(last_error: str, ffmpeg: str, enc: str, encodes: Callable[[str, str], bool] = ffmpeg_encodes) -> bool:
    """配信を始められなかったとき、更新した ffmpeg を「使わない」にするか。画面・ウィンドウの問題や、
    ffmpeg 自体は圧縮できる(ほかに原因がある)ときは、戻さない(戻すと、正しい更新が無効になり、元にも戻らない)。"""
    if "ウィンドウ" in last_error or "画面" in last_error:
        return False
    return not encodes(ffmpeg, enc)


def _run(args: list[str], timeout: float = 15) -> str:
    """標準出力+標準エラーをまとめて返す。"""
    try:
        r = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
        return (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001
        return f"ERROR {e}"


def list_monitors(ffmpeg: str, limit: int = 6) -> list[tuple[int, str]]:
    """ddagrab で取り込める出力(モニター)を順に試し、(番号, 表示名) を返す。"""
    result: list[tuple[int, str]] = []
    for i in range(limit):
        out = _run([ffmpeg, "-hide_banner", "-loglevel", "info", "-f", "lavfi",
                    "-i", f"ddagrab=output_idx={i}:framerate=5", "-frames:v", "1", "-f", "null", "-"], 10)
        if "Output file" not in out and "frame=" not in out:
            break
        m = re.search(r"Video: .*?(\d{3,5})x(\d{3,5})", out)
        size = f"{m.group(1)}×{m.group(2)}" if m else "?"
        result.append((i, f"ディスプレイ {i + 1}({size})"))
    return result


def monitor_size(ffmpeg: str, idx: int) -> tuple[int, int]:
    """画面(ddagrab の出力番号)の大きさ。取り込めなければ RuntimeError。"""
    if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 15:
        raise RuntimeError("その画面は、見つかりません")
    out = _run([ffmpeg, "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i", f"ddagrab=output_idx={idx}:framerate=5",
                "-frames:v", "1", "-f", "null", "-"], 10)
    m = re.search(r"Video: .*?(\d{3,5})x(\d{3,5})", out)
    if ("Output file" not in out and "frame=" not in out) or not m:
        raise RuntimeError("その画面は、見つかりません(取り込めません)")
    return int(m.group(1)), int(m.group(2))


class _DxgiOutputDesc(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("DesktopCoordinates", wt.RECT), ("AttachedToDesktop", wt.BOOL),
                ("Rotation", ctypes.c_int), ("Monitor", ctypes.c_void_p)]


def _com(obj: ctypes.c_void_p, index: int, *args, argtypes: tuple = ()) -> int:
    """COM の関数(vtable の index 番目)を呼び、HRESULT を返す。"""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])(obj, *args)


def monitor_handle(idx: int) -> tuple[int, int, int]:
    """ddagrab の output_idx の画面の (HMONITOR, 幅, 高さ)。ddagrab と同じく、1 番目の GPU の idx 番目の出力を見る。
    2 つ目の GPU にも画面がつながっているとき(GPU の順は、プロセスごとに違うことがあり、取り違えうる)・わからないときは (0, 0, 0)。"""
    user32, pp = ctypes.windll.user32, ctypes.POINTER(ctypes.c_void_p)
    objs: list = []
    old = None
    found = (0, 0, 0)
    try:
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))      # 拡大率を掛けない大きさで(ddagrab と同じ)
        iid = (ctypes.c_ubyte * 16)(*uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)     # IDXGIFactory1
        f = ctypes.c_void_p()
        if ctypes.WinDLL("dxgi").CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(f)) < 0 or not f:
            return (0, 0, 0)
        objs.append(f)
        for a in range(16):
            ad = ctypes.c_void_p()
            if _com(f, 7, a, ctypes.byref(ad), argtypes=(ctypes.c_uint, pp)) < 0:            # IDXGIFactory::EnumAdapters
                break
            objs.append(ad)
            for o in range(16):
                out = ctypes.c_void_p()
                if _com(ad, 7, o, ctypes.byref(out), argtypes=(ctypes.c_uint, pp)) < 0:      # IDXGIAdapter::EnumOutputs
                    break
                objs.append(out)
                if a:
                    return (0, 0, 0)                                                      # 2 つ目の GPU にも、画面がある
                d = _DxgiOutputDesc()
                if o == idx and _com(out, 7, ctypes.byref(d), argtypes=(ctypes.POINTER(_DxgiOutputDesc),)) >= 0:   # IDXGIOutput::GetDesc
                    r = d.DesktopCoordinates
                    found = (d.Monitor or 0, r.right - r.left, r.bottom - r.top)
        return found
    except Exception:  # noqa: BLE001  (わからなければ、ddagrab で取り込む)
        return (0, 0, 0)
    finally:
        for o in reversed(objs):
            _com(o, 2)                                                                    # Release
        if old:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))


def list_audio_devices(ffmpeg: str) -> list[str]:
    """DirectShow の音声入力デバイス(マイク等)。"""
    out = _run([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"], 10)
    names: list[str] = []
    for line in out.splitlines():
        m = re.search(r'"(.+?)"\s+\(([^)]*)\)', line)
        if m and "audio" in m.group(2) and m.group(1) not in names:
            names.append(m.group(1))
    return names


def list_video_devices(ffmpeg: str) -> list[str]:
    """DirectShow の映像入力デバイス(Web カメラ・OBS 仮想カメラ等)。"""
    out = _run([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"], 10)
    names: list[str] = []
    for line in out.splitlines():
        m = re.search(r'"(.+?)"\s+\(([^)]*)\)', line)
        if m and "video" in m.group(2) and m.group(1) not in names:
            names.append(m.group(1))
    return names


_EXE_TRIED: dict[int, float] = {}                   # プログラム名が、わからなかった、ウィンドウ(再試行の間隔を、あけるため)
_EXE_TRIED_LOCK = threading.Lock()                  # 複数スレッド(ブラックアウト・追従・API)からの同時読み書きを守る


def list_window_infos(exclude_titles: tuple[str, ...] = (), relaxed: bool = False) -> list[dict]:
    """取り込み対象にできるウィンドウの一覧: {"hwnd", "title", "exe"(小文字), "cls", "w", "h"(中身の大きさ)}。
    非表示・最小化・ツールウィンドウ・DWM で隠れているものは除く。ほかのプロセスのハンドルは、開かない(名前は、プロセスの一覧から調べる)。
    relaxed=True(見せたくないウィンドウの確認用): ツールウィンドウ・小さなウィンドウ(40×30 以上)・タイトルのないウィンドウも、含める
    (パスワード管理アプリの、小さなポップアップなどを、見逃さないため)。大きさ(w, h)は、調べない。"""
    user32 = ctypes.windll.user32
    try:
        dwm = ctypes.windll.dwmapi
    except Exception:
        dwm = None
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    result: list[dict] = []
    ignore = {"Program Manager", "Windows 入力エクスペリエンス", "Microsoft Text Input Application", *exclude_titles}
    proto = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0 and not relaxed:
                return True
            if not relaxed and user32.GetWindowLongW(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW
                return True
            if dwm is not None:
                cloaked = ctypes.c_int(0)
                dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
                if cloaked.value:
                    return True
            rc = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            min_w, min_h = (40, 30) if relaxed else (120, 80)
            if rc.right - rc.left < min_w or rc.bottom - rc.top < min_h:
                return True
            buf = ctypes.create_unicode_buffer(max(n, 0) + 1)
            if n > 0:
                user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value.strip()
            if (t or relaxed) and t not in ignore:
                cbuf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cbuf, 256)
                cw, ch = (0, 0) if relaxed else window_client_size(int(hwnd))
                result.append({"hwnd": int(hwnd), "title": t, "exe": window_process(int(hwnd))[1].lower(), "cls": cbuf.value, "w": cw, "h": ch})
        except Exception:
            pass
        return True

    user32.EnumWindows(proto(cb), 0)
    now = time.monotonic()
    with _EXE_TRIED_LOCK:
        fresh = [w for w in result if not w["exe"] and now - _EXE_TRIED.get(w["hwnd"], -99.0) > 5.0]
    if fresh:
        # 起動したばかりのプロセスは、1 秒まで使い回す一覧に、まだ載っていない: 一覧を作り直して、プログラム名を、調べ直す
        # (見せたくないウィンドウが、起動した直後の 1 秒に、すり抜けないように)。調べても、わからないウィンドウ(システムのものなど)は、5 秒、再試行しない
        process_exe_map(max_age=0.0)
        with _EXE_TRIED_LOCK:
            for w in fresh:
                _EXE_TRIED[w["hwnd"]] = now
            if len(_EXE_TRIED) > 500:
                stale = [h for h, t in list(_EXE_TRIED.items()) if now - t > 30]
                for h in stale:
                    _EXE_TRIED.pop(h, None)
        for w in result:
            if not w["exe"]:
                w["exe"] = window_process(w["hwnd"])[1].lower()
    return result


def list_windows(exclude_titles: tuple[str, ...] = ()) -> list[tuple[int, str]]:
    """取り込み対象にできるウィンドウ(hwnd, タイトル)。"""
    return [(w["hwnd"], w["title"]) for w in list_window_infos(exclude_titles)]


def idle_image_path() -> Path:
    """待機の画像(ユーザーが選んだ画像を、安全な PNG にしたもの)。なければ、黒。"""
    return paths.data_dir() / "idle_image.png"


def window_exists(hwnd: int) -> bool:
    try:
        return bool(ctypes.windll.user32.IsWindow(wt.HWND(hwnd)))
    except Exception:
        return False


# S6: h264_mf(Windows 標準の Media Foundation)は、GPU のエンコーダが無い・使えない PC の最後の手段。
# 同梱の LGPL 版 ffmpeg に入っている(libx264 は入っていない。利用者が GPL 版の ffmpeg を置いたときだけ使われる)
YUV709_CONV = "out_color_matrix=bt709:out_range=tv"          # M14: RGB(や BT.601 の yuv)から、BT.709 の yuv へ
YUV709_TAG = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"   # 出力に、BT.709 の目印を付ける
_ENCODER_ORDER = ["h264_nvenc", "h264_amf", "h264_qsv", "libx264", "h264_mf"]
_encoder_cache: dict[str, list[str]] = {}


def usable_encoders(ffmpeg: str) -> list[str]:
    """実際に1回エンコードできるエンコーダを、優先順に返す(結果は保持)。LGPL ビルドの ffmpeg には libx264 が無いので、使えるものだけを返す。"""
    if ffmpeg in _encoder_cache:
        return _encoder_cache[ffmpeg]
    ok: list[str] = []
    for enc in _ENCODER_ORDER:
        try:
            r = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "color=c=black:s=256x144:r=10", "-frames:v", "5",
                 "-c:v", enc, "-f", "null", "-"],
                capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        except Exception:
            continue
        if r.returncode == 0:
            ok.append(enc)
    _encoder_cache[ffmpeg] = ok
    return ok


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # UDP なので実際には送信されない
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# --------------------------------------------------------------------------
# PC の出力音(ゲーム等)の取り込み: WASAPI ループバック
# --------------------------------------------------------------------------
def _pyaudio():
    try:
        import pyaudiowpatch as pa  # type: ignore
        return pa
    except Exception:
        return None


def list_loopback_devices() -> list[str]:
    pa = _pyaudio()
    if not pa:
        return []
    p = pa.PyAudio()
    try:
        return [d["name"] for d in p.get_loopback_device_info_generator()]
    except Exception:
        return []
    finally:
        p.terminate()


def default_loopback_name() -> str:
    pa = _pyaudio()
    if not pa:
        return ""
    p = pa.PyAudio()
    try:
        return p.get_default_wasapi_loopback()["name"]
    except Exception:
        return ""
    finally:
        p.terminate()


def proccap_path() -> Optional[Path]:
    for cand in (BIN / "proccap.exe", paths.app_dir() / "bin" / "proccap.exe"):
        if cand.exists():
            return cand
    return None


class _ProccapWatch:
    """proccap を起動したままにして、一定の間隔で出す一覧(--sessions / --route-state と同じ形)を受け取る。
    1〜2 秒ごとに起動し直すと、.NET の起動だけで 1 回 約 50 ms の CPU を使う(起動したままなら 1 回 約 10 ms)。
    2 回目の呼び出し(くり返し使われている)から起動し、IDLE_SEC 使われなければ止める。
    使えないとき(古い proccap・起動できない・一覧が届かない)は None を返すので、呼んだ側は 1 回ずつの起動に戻る。"""
    IDLE_SEC = 30.0
    REPEAT_SEC = 10.0

    def __init__(self, what: str, interval_ms: int) -> None:
        self.what, self.interval_ms = what, interval_ms
        self._cv = threading.Condition()
        self._proc: Optional[subprocess.Popen] = None
        self._out: Optional[str] = None
        self._out_at = 0.0
        self._used = -1e9
        self._retry_at = 0.0
        self._fails = 0
        self._bypass_until = 0.0

    def changed(self) -> None:
        """状態を変えた(出力先・ミュート)。変える前に取った一覧を使わないよう、しばらく 1 回ずつの起動で読む。"""
        with self._cv:
            self._out = None
            self._bypass_until = time.monotonic() + 2 * self.interval_ms / 1000 + 1.0

    def latest(self, max_age: float, wait: float = 2.0) -> Optional[str]:
        now = time.monotonic()
        with self._cv:
            repeated, self._used = now - self._used < self.REPEAT_SEC, now
            if now < self._bypass_until:
                return None
            if self._proc is None and (not repeated or now < self._retry_at or not self._start()):
                return None
            end = now + wait
            while True:
                if self._out is not None and time.monotonic() - self._out_at <= max_age:
                    return self._out
                left = end - time.monotonic()
                if self._proc is None or left <= 0:
                    return None
                self._cv.wait(left)

    def _start(self) -> bool:
        exe = proccap_path()
        if not exe:
            return False
        try:
            p = subprocess.Popen([str(exe), "--watch", self.what, str(self.interval_ms)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        except OSError:
            self._retry_at = time.monotonic() + 60.0
            return False
        _JOB.add(p)
        self._proc, self._out = p, None
        threading.Thread(target=self._read, args=(p,), daemon=True, name=f"proccap-{self.what}").start()
        return True

    def _read(self, p: subprocess.Popen) -> None:
        lines: list[str] = []
        got = False
        try:
            for raw in p.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line not in (".", "!"):
                    lines.append(line)
                    continue
                if line == ".":
                    got = True
                    with self._cv:
                        self._out, self._out_at = "\n".join(lines), time.monotonic()
                        self._cv.notify_all()
                lines = []                                    # "!" は、失敗した回: 捨てる
                if time.monotonic() - self._used > self.IDLE_SEC:
                    break                                     # 使われていない: 止める(次に使うとき、また起動する)
        except (OSError, ValueError):
            pass
        finally:
            with self._cv:
                if self._proc is p:
                    self._proc = None
                self._fails = 0 if got else self._fails + 1
                self._retry_at = time.monotonic() + (1.0 if got else min(300.0, 15.0 * 2 ** self._fails))
                self._cv.notify_all()
            try:
                p.stdin.close()                               # proccap は、標準入力が閉じたら終わる
                p.wait(3)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                try:
                    p.kill()
                    p.wait(3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            _close_pipes(p)


_SESSIONS_WATCH = _ProccapWatch("sessions", 1500)       # ミキサー(1.5 秒ごと)と、待機中の画面の一覧
_ROUTE_WATCH = _ProccapWatch("route-state", 2000)       # 「PC では鳴らさない」(2 秒ごと)


def run_proccap(args: list) -> tuple[int, str]:
    """proccap.exe の短い操作(--route-state など)を実行する。見つからない・失敗は (-1, "")。"""
    if list(args) == ["--route-state"]:
        out = _ROUTE_WATCH.latest(max_age=3.0)
        if out is not None:
            return 0, out
    exe = proccap_path()
    if not exe:
        return -1, ""
    try:
        r = subprocess.run([str(exe), *args], capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        log.exception("proccap の操作に失敗しました")
        return -1, ""
    finally:
        if args and args[0] in ("--route", "--mute"):
            _ROUTE_WATCH.changed()


def app_audio_supported() -> bool:
    """アプリ単位の音の取り込みは、Windows 10 2004(ビルド 19041)以降で使える。"""
    if sys.platform != "win32" or not proccap_path():
        return False
    try:
        return sys.getwindowsversion().build >= 19041
    except Exception:
        return False


# 「アプリの音だけ」の候補に出さない(音を出さない、または、アプリそのものではない)プロセス
NOT_AUDIO_APPS = {"vrchat.exe", "explorer.exe","applicationframehost.exe", "searchhost.exe", "shellexperiencehost.exe", "textinputhost.exe",
                  "startmenuexperiencehost.exe", "lockapp.exe", "systemsettings.exe", "vrchatscreenshare.exe", "taskmgr.exe",
                  "widgets.exe", "searchapp.exe", "dwm.exe", "msedgewebview2.exe", "proccap.exe"}


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]


_EXE_MAP: tuple[float, dict[int, str]] = (0.0, {})


def process_exe_map(max_age: float = 1.0) -> dict[int, str]:
    """{pid: 実行ファイル名}。プロセスの一覧(スナップショット)から作る。

    ほかのプロセス(ゲームを含む)のハンドルを、一切、開かない。ゲームの不正対策ソフト(Vanguard・EAC など)は、
    ゲームのプロセスへのハンドルを監視するので、名前を調べるためだけに、OpenProcess を使わない。"""
    global _EXE_MAP
    now = time.monotonic()
    if now - _EXE_MAP[0] < max_age and _EXE_MAP[1]:
        return _EXE_MAP[1]
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    out: dict[int, str] = {}
    h = k32.CreateToolhelp32Snapshot(0x2, 0)                   # TH32CS_SNAPPROCESS
    if not h or h == wt.HANDLE(-1).value:
        return _EXE_MAP[1]
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(h, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = e.szExeFile
            ok = k32.Process32NextW(h, ctypes.byref(e))
    finally:
        k32.CloseHandle(h)
    if now >= _EXE_MAP[0]:                                     # 遅れて終わった、古い一覧で、新しい一覧を、上書きしない
        _EXE_MAP = (now, out)
    return out


def _process_exe(pid: int) -> str:
    return process_exe_map().get(pid, "")


def clean_stale_run_dirs(root: Optional[Path] = None) -> int:
    """前回の異常終了で残った一時フォルダ(run-<pid>)を消す。リプレイの映像・曲名・配信パスワード入りの設定を、残さない。
    動いているプロセスのフォルダ(別に起動したこのアプリ)は、消さない。消した数を返す。"""
    alive = process_exe_map(max_age=0)
    if not alive:                                               # 一覧を取れないときは、動いているものを消しかねないので、何もしない
        return 0
    n = 0
    for d in (root or paths.runtime_dir()).glob("run-*"):
        try:
            pid = int(d.name[4:])
        except ValueError:
            continue
        if pid == os.getpid() or pid in alive or not d.is_dir():
            continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    return n


# 不正対策ソフトで守られている、主なゲーム。これらのウィンドウには、再描画の要求や、PrintWindow(ウィンドウへのメッセージ)を送らない。
# (画面の取り込み自体は、Windows 標準の機能で、ゲームには触れない)
ANTICHEAT_PROTECTED = {"vrchat.exe", "league of legends.exe", "leagueclient.exe", "leagueclientux.exe", "valorant.exe",
                       "valorant-win64-shipping.exe", "riotclientservices.exe", "riotclientux.exe", "fortniteclient-win64-shipping.exe",
                       "r5apex.exe", "apexlegends.exe", "eldenring.exe", "cs2.exe", "csgo.exe", "overwatch.exe", "destiny2.exe",
                       "pubg.exe", "tslgame.exe", "rainbowsix.exe", "rainbowsix_vulkan.exe", "dayz_x64.exe", "rustclient.exe",
                       "easyanticheat.exe", "beservice.exe", "vgc.exe", "vgtray.exe"}


def _covers_monitor(hwnd: int) -> bool:
    """窓が、モニター全体を覆っているか(全画面・ボーダーレス全画面のゲームに多い)。分からなければ False。"""
    class _MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
        user32.MonitorFromWindow.restype = wt.HANDLE
        user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.c_void_p]
        r = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return False
        mon = user32.MonitorFromWindow(hwnd, 0)                 # MONITOR_DEFAULTTONULL
        if not mon:
            return False
        mi = _MonitorInfo()
        mi.cbSize = ctypes.sizeof(_MonitorInfo)
        if not user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            return False
        m = mi.rcMonitor
        return r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom
    except Exception:  # noqa: BLE001
        return False


def window_is_sensitive(hwnd: int) -> bool:
    """再描画の要求・窓の大きさの変更・PrintWindow を、送らない窓か。
    M8・L1: 一覧のゲームに加えて、持ち主の exe 名が分からない窓(安全側に倒す)と、モニター全体を覆う窓(一覧にない全画面のゲーム)も守る。"""
    exe = window_process(hwnd)[1].lower()
    return not exe or exe in ANTICHEAT_PROTECTED or _covers_monitor(hwnd)


def window_process(hwnd: int) -> tuple[int, str]:
    """ウィンドウを持っているプロセスの (pid, 実行ファイル名)。取れなければ (0, "")。"""
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return (pid.value, _process_exe(pid.value)) if pid.value else (0, "")
    except Exception:  # noqa: BLE001
        return 0, ""


def app_label(exe: str) -> str:
    """実行ファイル名から、「◯◯ の音だけ」という表示名。"""
    for name, e in APP_CHOICES:
        if e.lower() == exe.lower():
            return name
    return f"{Path(exe).stem} の音だけ"


def list_audio_apps(selected: str = "") -> list[tuple[str, str]]:
    """「音だけ取り込める」アプリの一覧 [(app:実行ファイル名, 表示名)]。いま、ウィンドウを出しているアプリと、Spotify(トレイに入っていることがある)。
    selected があれば、起動していなくても、その項目を残す(選択が消えないように)。"""
    seen: dict[str, str] = {SPOTIFY_EXE.lower(): SPOTIFY_EXE}
    try:
        for hwnd, _title in list_windows():
            _pid, exe = window_process(hwnd)
            if exe and exe.lower() not in NOT_AUDIO_APPS:
                seen.setdefault(exe.lower(), exe)
    except Exception:  # noqa: BLE001
        log.exception("アプリの一覧を取得できません")
    if selected.lower().startswith(APP_PREFIX):
        exe = selected[len(APP_PREFIX):]
        seen.setdefault(exe.lower(), exe)
    items = sorted(seen.values(), key=lambda e: (e.lower() != SPOTIFY_EXE.lower(), app_label(e).lower()))
    return [(APP_PREFIX + e, app_label(e)) for e in items]


def _loopback_info(name: str) -> Optional[dict]:
    pa = _pyaudio()
    if not pa:
        return None
    p = pa.PyAudio()
    try:
        for d in p.get_loopback_device_info_generator():
            if d["name"] == name:
                return dict(d)
    except Exception:
        pass
    finally:
        p.terminate()
    return None


def measure_loopback_levels(sec: float = 1.5) -> dict[str, Optional[float]]:
    """全ループバックデバイスを同時に数秒聞き、平均音量(dB)を返す。録音は保存しない。"""
    pa = _pyaudio()
    levels: dict[str, Optional[float]] = {}
    if not pa:
        return levels
    p = pa.PyAudio()
    opened = []
    try:
        for d in p.get_loopback_device_info_generator():
            acc = [0.0, 0]

            def cb(data, frames, ti, st, acc=acc):
                a = array.array("h")
                a.frombytes(data)
                sub_ = a[::4]
                acc[0] += sum(x * x for x in sub_)
                acc[1] += len(sub_)
                return (None, pa.paContinue)
            try:
                st = p.open(format=pa.paInt16, channels=int(d["maxInputChannels"]),
                            rate=int(d["defaultSampleRate"]), input=True,
                            input_device_index=d["index"], frames_per_buffer=1024, stream_callback=cb)
                opened.append((d["name"], st, acc))
            except Exception:
                levels[d["name"]] = None
        time.sleep(sec)
        for name, st, acc in opened:
            try:
                st.stop_stream()
                st.close()
            except Exception:
                pass
            levels[name] = (20 * math.log10(math.sqrt(acc[0] / acc[1]) / 32768)
                            if acc[1] and acc[0] > 0 else None)
    except Exception:
        log.exception("ループバック音量の測定に失敗")
    finally:
        p.terminate()
    return levels


def detect_audio(ffmpeg: str) -> tuple[str, dict[str, Optional[float]]]:
    """配信する音声ソースを自動で選ぶ。PC の出力音(ループバック)を優先し、マイクは選ばない。
    音が出ていなければ既定の出力デバイスを選ぶ(あとから音が鳴り始めても拾えるように)。"""
    if list_loopback_devices():
        levels = measure_loopback_levels()
        default = default_loopback_name()
        if default and (levels.get(default) or -91) > -70:
            best = default
        else:
            cands = [(lv, n) for n, lv in levels.items() if lv is not None and lv > -70]
            best = max(cands)[1] if cands else default
        return (LOOPBACK_PREFIX + best if best else ""), levels
    return "", {}


class LoopbackFeeder:
    """ループバック音声を ffmpeg の標準入力へ流す。無音のときは無音を補い、映像との同期が止まらないようにする。"""

    def __init__(self, info: dict, out) -> None:
        self.rate = int(info["defaultSampleRate"])
        self.ch = int(info["maxInputChannels"])
        self.index = info["index"]
        self.out = out
        self.level_db: Optional[float] = None
        self.beat = music_overlay.BeatAnalyzer(rate=self.rate)
        self.sample_bytes = 2             # 1 サンプルのバイト数(16bit = 2。ミキサー等の 32bit = 4)
        self.close_out = True             # 止めるとき、ffmpeg への出力を閉じる(取り込む音を切り替えるときは、閉じない)
        self.gate: Optional[Callable[[], bool]] = None   # True を返す間は、無音を送る(映像を隠している間に、音が漏れないように)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pa = None
        self._stream = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        pa = _pyaudio()
        self._pa = pa.PyAudio()

        def cb(data, frames, ti, st):
            frame_sz = max(1, self.ch * self.sample_bytes)
            max_buf = int(self.rate * frame_sz * AUDIO_BACKLOG_SEC)
            with self._lock:
                self._buf += data
                if len(self._buf) > max_buf:
                    drop = len(self._buf) - max_buf
                    drop -= drop % frame_sz
                    if drop > 0:
                        del self._buf[:drop]
            return (None, pa.paContinue)
        self._stream = self._pa.open(
            format=pa.paInt16, channels=self.ch, rate=self.rate, input=True,
            input_device_index=self.index, frames_per_buffer=int(self.rate * 0.02), stream_callback=cb)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _db(self, data: bytes) -> Optional[float]:
        wide = self.sample_bytes == 4
        a = array.array("i" if wide else "h")
        a.frombytes(data[: len(data) - (len(data) % self.sample_bytes)])
        sub_ = a[::8]
        if not sub_:
            return None
        ms = sum(x * x for x in sub_) / len(sub_)
        full = 2147483648.0 * HEADROOM if wide else 32768.0      # 32bit は、HEADROOM を戻した値で測る(16bit と同じ目盛りにする)
        return 20 * math.log10(math.sqrt(ms) / full) if ms > 0 else None

    def _run(self) -> None:
        frame = self.ch * self.sample_bytes
        bps = self.rate * frame
        t0 = time.monotonic()
        written = 0
        last_sound = 0.0
        last_rx = 0.0
        try:
            while not self._stop.is_set():
                time.sleep(0.01)
                with self._lock:
                    data = bytes(self._buf)
                    self._buf.clear()
                now = time.monotonic()
                if data:
                    last_rx = now
                    gate = self.gate
                    self.out.write(bytes(len(data)) if gate is not None and gate() else data)
                    written += len(data)
                    self.beat.feed(data, self.sample_bytes, self.ch, HEADROOM if self.sample_bytes == 4 else 1.0, now=now)
                    lv = self._db(data)
                    if lv is not None:
                        last_sound = now
                        self.level_db = lv if self.level_db is None else 0.6 * self.level_db + 0.4 * lv
                if now - last_sound > 0.4:
                    self.level_db = None
                # 音声データが届いている間は小さなジッタで無音ゼロを挟まない(ぶつぶつ音切れ防止)。
                # 起動直後や 150ms 以上データ途絶(無音/待機/再起動)のときだけ無音を補って映像同期を維持する。
                if last_rx == 0.0 or (now - last_rx) >= 0.15:
                    expected = int((now - t0) * self.rate) * frame
                    deficit = expected - written - int(0.06 * bps)
                    if deficit > 0:
                        deficit -= deficit % frame
                        if deficit > 0:
                            self.out.write(bytes(deficit))
                            written += deficit
                self.out.flush()
        except (OSError, ValueError):
            pass
        finally:
            if self.close_out:
                try:
                    self.out.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
            if self._pa:
                self._pa.terminate()
        except Exception:
            pass
        if self._thread:
            self._thread.join(2)


try:
    import audioop as _audioop      # Python 3.12 まで標準。3.13 で外れた
except ImportError:                 # pragma: no cover
    _audioop = None


def s16_to_s32(data: bytes, gain: float = 1.0) -> bytes:
    """16bit のステレオ PCM を 32bit にして、gain と HEADROOM をかける。"""
    g = gain * HEADROOM
    if _audioop is not None:
        return _audioop.mul(_audioop.lin2lin(data, 2, 4), 4, g)
    a = array.array("h")
    a.frombytes(data)
    return array.array("i", [int(x * 65536 * g) for x in a]).tobytes()


def s32_add(a: bytes, b: bytes) -> bytes:
    """32bit の PCM を足す(長さが違えば、短い方は、無音で埋める)。あふれたら、上限で止める。"""
    if len(a) < len(b):
        a, b = b, a
    b = b + bytes(len(a) - len(b))
    if _audioop is not None:
        return _audioop.add(a, b, 4)
    x, y = array.array("i"), array.array("i")
    x.frombytes(a)
    y.frombytes(b)
    return array.array("i", [max(-2147483648, min(2147483647, p + q)) for p, q in zip(x, y)]).tobytes()


def s32_scale(a: bytes, g: float) -> bytes:
    if _audioop is not None:
        return _audioop.mul(a, 4, g)
    x = array.array("i")
    x.frombytes(a)
    return array.array("i", [max(-2147483648, min(2147483647, int(p * g))) for p in x]).tobytes()


def s16_peak(data: bytes) -> float:
    """16bit の PCM の、最大の大きさ(0〜1。サンプルピーク)。"""
    if not data:
        return 0.0
    if _audioop is not None:
        return _audioop.max(data, 2) / 32768.0
    a = array.array("h")
    a.frombytes(data[: len(data) - len(data) % 2])
    return (max(abs(x) for x in a) / 32768.0) if a else 0.0


def to_db(x: float) -> Optional[float]:
    return 20 * math.log10(x) if x > 0 else None


def make_feeder(info: dict, out, gate: Optional[Callable[[], bool]] = None) -> LoopbackFeeder:
    """取り込む音の種類(info の内容)に合った、供給元を作る。gate が True を返す間は、無音を送る。"""
    if info.get("mix"):
        f: LoopbackFeeder = MixFeeder(info, out)
    elif info.get("silence"):
        f = SilenceFeeder(info, out)
    elif "app" in info:
        f = ProcessFeeder(info, out)
    else:
        f = LoopbackFeeder(info, out)
    f.gate = gate
    return f


def pipe_format(info: Optional[dict]) -> Optional[tuple]:
    """ffmpeg の標準入力の形式。これが同じ供給元どうしは、ffmpeg を止めずに、取り替えられる。"""
    if not info:
        return None
    return (info.get("fmt", "s16le"), int(info["defaultSampleRate"]), int(info["maxInputChannels"]))


def _close_pipes(p: subprocess.Popen) -> None:
    """終了した子プロセスの、標準入出力のハンドルを閉じる(開始・停止を繰り返しても、ハンドルが増え続けないように)。"""
    for stream in (p.stdin, p.stdout, p.stderr):
        try:
            if stream:
                stream.close()
        except Exception:  # noqa: BLE001
            pass


class ProcessFeeder(LoopbackFeeder):
    """特定のアプリの音だけを、ffmpeg の標準入力へ流す。取り込みは、補助プログラム(proccap.exe)が行う。
    アプリが起動していなければ、起動するまで無音を流して待つ。アプリが再起動しても、自動で取り込み直す。"""

    def __init__(self, info: dict, out) -> None:
        super().__init__({**S32_INFO, "index": -1}, out)
        self.sample_bytes = 4
        self.exe = info["app"]
        self.pid = int(info.get("pid") or 0)     # 指定があれば、そのプロセス(とその子)だけ。なければ、実行ファイル名で探す
        self.state = "starting"          # starting | waiting | ready | error
        self.detail = ""
        self._proc: Optional[subprocess.Popen] = None

    def start(self) -> None:
        if not proccap_path():
            raise RuntimeError("proccap.exe が見つかりません")
        self._proc = self._spawn()
        threading.Thread(target=self._supervise, daemon=True).start()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _spawn(self) -> subprocess.Popen:
        target = ["--pid", str(self.pid)] if self.pid else ["--exe", self.exe]
        p = subprocess.Popen([str(proccap_path()), *target], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, creationflags=spawn_flags())
        _JOB.add(p)
        threading.Thread(target=self._read_pcm, args=(p,), daemon=True).start()
        threading.Thread(target=self._read_status, args=(p,), daemon=True).start()
        return p

    def _supervise(self) -> None:
        """取り込みの補助プログラムが、予期せず終了したら、起動し直す(配信は、その間、無音で続く)。"""
        fails = 0
        while not self._stop.is_set():
            p = self._proc
            started = time.monotonic()
            if p is not None:
                p.wait()
                _close_pipes(p)
            if self._stop.is_set():
                return
            self.state = "starting"
            fails = 0 if time.monotonic() - started > 10 else fails + 1
            log.warning("音声の取り込み(proccap)が終了したため、起動し直します(%d 回目)", fails)
            if self._stop.wait(min(0.5 * (2 ** (fails - 1)), 5.0) if fails else 0.5):
                return
            try:
                self._proc = self._spawn()
            except OSError:
                log.exception("proccap を起動できません")
                self._proc = None
                if self._stop.wait(3):
                    return

    def _read_pcm(self, p: subprocess.Popen) -> None:
        rem = b""
        try:
            while True:
                data = p.stdout.read(4096)
                if not data:
                    break
                data = rem + data
                n = len(data) - len(data) % 4         # 1 フレーム(2ch × 16bit = 4 バイト)の途中で切れても、ずれないようにする
                rem = data[n:]
                if n:
                    wide = s16_to_s32(data[:n])
                    frame_sz = max(1, self.ch * self.sample_bytes)
                    max_buf = int(self.rate * frame_sz * AUDIO_BACKLOG_SEC)
                    with self._lock:
                        self._buf += wide
                        if len(self._buf) > max_buf:
                            drop = len(self._buf) - max_buf
                            drop -= drop % frame_sz
                            if drop > 0:
                                del self._buf[:drop]
        except (OSError, ValueError):
            pass

    def _read_status(self, p: subprocess.Popen) -> None:
        try:
            for raw in iter(p.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                log.info("[proccap] %s", line)
                if line.startswith("ready"):
                    self.state, self.detail = "ready", ""
                elif line.startswith("waiting"):
                    self.state = "waiting"
                elif line.startswith("error"):
                    self.state, self.detail = "error", line[5:].strip()
        except (OSError, ValueError):
            pass

    def stop(self) -> None:
        self._stop.set()                      # 先に止める印を立てる(でないと、見張りが、終了したプロセスを起動し直してしまう)
        p, self._proc = self._proc, None
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
        if self._thread:
            self._thread.join(2)


def window_client_size(hwnd: int) -> tuple[int, int]:
    """ウィンドウの中身(枠を除く)の大きさ [ピクセル]。画面の拡大率に左右されない、実際の大きさ。最小化中などは (0, 0)。"""
    user32 = ctypes.windll.user32
    old = None
    try:
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))      # PER_MONITOR_AWARE_V2
    except Exception:  # noqa: BLE001
        pass
    try:
        user32.IsIconic.argtypes = [wt.HWND]
        user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        if user32.IsIconic(hwnd):
            return 0, 0
        rc = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return 0, 0
        return max(0, rc.right - rc.left), max(0, rc.bottom - rc.top)
    finally:
        if old:
            try:
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
            except Exception:  # noqa: BLE001
                pass


def grab_window_bgra(hwnd: int, w: int, h: int) -> Optional[bytes]:
    """ウィンドウの中身を、1 枚だけ、PrintWindow(全内容)で取る(BGRA、上から下)。取れなければ None。
    止まった画面では、Windows Graphics Capture が、最初のフレームを出さないことがあるため、その代わりに使う。"""
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    old = None
    try:
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # noqa: BLE001
        pass
    hdc = mem = bmp = None
    try:
        user32.GetDC.restype = ctypes.c_void_p
        user32.GetDC.argtypes = [ctypes.c_void_p]
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        hdc = user32.GetDC(None)
        mem = gdi32.CreateCompatibleDC(hdc)
        bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
        gdi32.SelectObject(mem, bmp)
        if not user32.PrintWindow(hwnd, mem, 0x1 | 0x2):          # PW_CLIENTONLY | PW_RENDERFULLCONTENT
            return None

        class BMIH(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                        ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                        ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                        ("biClrImportant", wt.DWORD)]
        bi = BMIH(ctypes.sizeof(BMIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        if gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0) != h:
            return None
        return buf.raw
    except Exception:  # noqa: BLE001
        log.exception("ウィンドウの 1 枚取り込みに失敗")
        return None
    finally:
        try:
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem:
                gdi32.DeleteDC(mem)
            if hdc:
                user32.ReleaseDC(None, hdc)
            if old:
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
        except Exception:  # noqa: BLE001
            pass


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def window_output_size(w: int, h: int, max_h: int) -> tuple[int, int]:
    """ウィンドウの大きさから、配信する映像の大きさ(偶数、縦は max_h まで、縦横比は保つ)。"""
    oh = _even(min(h, max_h) if max_h > 0 else h)
    ow = _even(w * oh / h)
    return ow, oh


SCREEN_FIRST_FRAME_SEC = 5.0                          # 画面を GPU で縮める取り込みの、最初のフレームを待つ長さ


def gpu_fit_size(in_w: int, in_h: int, fw: int, fh: int) -> tuple[int, int]:
    """ウィンドウの取り込み(gfxcapture)に、GPU で縮めさせる大きさ。GPU の bicubic は、2 倍を超えて縮めると、細かい文字が
    ちらつくので、そのときは 2 倍の大きさまでを GPU で、残りを CPU(swscale)で縮める。"""
    if in_w > 2 * fw or in_h > 2 * fh:
        return 2 * fw, 2 * fh
    return fw, fh


def fit_into(in_w: int, in_h: int, w: int, h: int) -> tuple[int, int, int, int]:
    """in_w×in_h の映像を、w×h の枠に、縦横比を保って収める。(幅, 高さ, 左の余白, 上の余白)。すべて偶数。
    ほとんど同じ縦横比(誤差 2 ピクセル以内)なら、枠いっぱいに引き伸ばす(余白なし)。"""
    try:
        w, h = max(2, int(w)) // 2 * 2, max(2, int(h)) // 2 * 2
        in_w, in_h = float(in_w), float(in_h)
        if not (0 < in_w < 1e9 and 0 < in_h < 1e9):               # NaN・無限大・0 以下・極端に大きい値
            return w, h, 0, 0
    except (TypeError, ValueError, OverflowError):
        return 1920, 1080, 0, 0
    scale = min(w / in_w, h / in_h)
    fw, fh = min(w, _even(in_w * scale)), min(h, _even(in_h * scale))
    if abs(fw - w) <= 2 and abs(fh - h) <= 2:
        return w, h, 0, 0
    return fw, fh, (w - fw) // 2 // 2 * 2, (h - fh) // 2 // 2 * 2


def black_frame(w: int, h: int) -> bytes:
    """黒の 1 フレーム(yuv420p)。"""
    return bytes([16]) * (w * h) + bytes([128]) * (w * h // 2)


def _blit_yuv420p(dst: bytearray, dw: int, dh: int, src: bytes, sw: int, sh: int, x: int, y: int) -> None:
    """YUV420p フレーム dst(dw×dh) の座標 (x, y) に、小さい YUV420p(sw×sh) を高速合成する(約 0.15ms)。"""
    x, y, sw, sh = x & ~1, y & ~1, sw & ~1, sh & ~1
    if sw <= 0 or sh <= 0 or x < 0 or y < 0 or x + sw > dw or y + sh > dh:
        return
    y_end = dw * dh
    u_end = y_end + (dw // 2) * (dh // 2)
    sy_end = sw * sh
    su_end = sy_end + (sw // 2) * (sh // 2)
    if len(dst) < y_end * 3 // 2 or len(src) < sy_end * 3 // 2:
        return
    for r in range(sh):
        d0 = (y + r) * dw + x
        s0 = r * sw
        dst[d0:d0 + sw] = src[s0:s0 + sw]
    hw, hsw, hsh, hx, hy = dw // 2, sw // 2, sh // 2, x // 2, y // 2
    for r in range(hsh):
        du = y_end + (hy + r) * hw + hx
        su = sy_end + r * hsw
        dst[du:du + hsw] = src[su:su + hsw]
        dv = u_end + (hy + r) * hw + hx
        sv = su_end + r * hsw
        dst[dv:dv + hsw] = src[sv:sv + hsw]


def _nudge_window(hwnd: int) -> None:
    """動きのない窓に、フレームを 1 枚出させる: 窓の幅を 1 ピクセル広げて、すぐ戻す(最大化・最小化している窓には、何もしない)。"""
    user32 = ctypes.windll.user32
    try:
        user32.IsZoomed.argtypes = user32.IsIconic.argtypes = [wt.HWND]
        user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            return
        r = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return
        flags = 0x0004 | 0x0010 | 0x0200                       # NOZORDER | NOACTIVATE | NOOWNERZORDER
        user32.SetWindowPos(hwnd, None, r.left, r.top, r.right - r.left + 1, r.bottom - r.top, flags)
        user32.SetWindowPos(hwnd, None, r.left, r.top, r.right - r.left, r.bottom - r.top, flags)
    except Exception:  # noqa: BLE001
        pass


PIP_CORNERS = ("tl", "tr", "bl", "br")


def _on_monitor(wc) -> bool:
    """取り込みが、画面(ウィンドウではなく)を映しているか。"""
    m = getattr(wc, "monitor", -1)
    return isinstance(m, int) and not isinstance(m, bool) and m >= 0


class WindowCapture:
    """ウィンドウを、Windows Graphics Capture で取り込み、一定の間隔で、ffmpeg に渡す。

    ふつうのウィンドウ取り込み(gdigrab)は、GPU で描かれるウィンドウ(ブラウザ・Discord・ゲーム等)が、真っ黒になる。
    Windows Graphics Capture(ffmpeg の gfxcapture)は、そうしたウィンドウも映せるが、ウィンドウの中身が変わったときだけ
    フレームを出す(止まった画面では、何も出ない)。HLS には一定の間隔の映像が要るので、直近のフレームを、毎回、送り直す。

    流れ: ffmpeg(取り込み専用)→ この中継 → ローカルの TCP → 配信用の ffmpeg。

    自動追従(follow.py)のために、映す相手のウィンドウを、配信を止めずに、取り替えられる(retarget)。
    配信の映像の大きさ(枠)は、最初に決まり、変わらない。違う大きさ・縦横比のウィンドウは、縦横比を保って、枠に収める(余白は黒)。
    ウィンドウがない間は、待機の画像(なければ、黒)を、送り続ける(show_idle)。"""

    def __init__(self, ffmpeg: str, hwnd: int, fps: int, max_h: int, canvas: Optional[tuple[int, int]] = None,
                 idle_frame: Optional[bytes] = None, monitor: int = -1, monitor_dim: Optional[tuple[int, int]] = None,
                 show_cursor: bool = True, phone_main: bool = False) -> None:
        self.ffmpeg, self.fps = ffmpeg, max(1, fps)
        self.max_h = max_h
        self.show_cursor = bool(show_cursor)
        self.phone_main = bool(phone_main)
        self.monitor = monitor if (monitor >= 0 and monitor_dim and canvas is not None and not self.phone_main) else -1  # 0 以上なら、ウィンドウでなく、この画面を映す(ddagrab)
        if not hwnd and canvas is None and not self.phone_main:
            raise RuntimeError("選んだウィンドウが見つかりません。ウィンドウが閉じられていないか確認してください。")
        self.follow = (canvas is not None) or self.phone_main  # 追従・スマホ単体配信は、接続前も待機の画像で続く
        cw = ch = 0
        if hwnd:
            cw, ch = window_client_size(hwnd)
            if cw < 16 or ch < 16:
                raise RuntimeError("選んだウィンドウが、最小化されているか、小さすぎます。ウィンドウを開いた状態にしてください。")
        if canvas is not None:
            self.w, self.h = _even(canvas[0]), _even(canvas[1])
        else:
            self.w, self.h = window_output_size(cw, ch, max_h)
        self.hwnd = hwnd
        self.in_w, self.in_h = (cw, ch) if hwnd else (self.w, self.h)
        if self.monitor >= 0:
            self.in_w, self.in_h = monitor_dim
        self.frame_bytes = self.w * self.h * 3 // 2
        self._idle = idle_frame if (idle_frame and len(idle_frame) == self.frame_bytes) else black_frame(self.w, self.h)
        self._latest = self._idle                         # 最初は、待機の画像(なければ、黒)
        self._latest_raw: Optional[bytes] = None          # PiP 合成前の最新フレーム(静止画面でも PiP だけ更新するため)
        # 取り込みと送出の揺れを吸収する FIFO。GPU 100% の 1080p60 実測(15 秒): 2 枚 = 重複 55・飛ばし 57 回(かくかく)、
        # 4 枚 = 0・1 回。遅れは 60fps で最大 0.05 秒増えるだけ。
        self._q: deque[bytes] = deque(maxlen=4)
        self.drops = 0                                    # 待ち行列があふれて、取り込んだ絵を捨てた回数(画質の「自動」が見る)
        self._serving = False                             # 配信用の ffmpeg がつながっている間だけ、捨てた回数を数える
        self.proc: Optional[subprocess.Popen] = None
        self._pip_proc: Optional[subprocess.Popen] = None # PiP 専用の独立取り込み(主画面の 60fps を絶対に止めない)
        self._pip_gen = 0
        self._pip_frames = 0
        self._pip_launched = 0.0
        self._pip_state: Optional[tuple[bytes, int, int, int, int]] = None
        self._phone_q: deque[bytes] = deque(maxlen=2)     # スマホカメラ JPEG(最新 2 枚まで保持・30fps パイプライン対応)
        self._phone_ev = threading.Event()
        self._phone_last_rx = 0.0
        self._phone_rx_count = 0
        self._phone_fps = 0
        self._phone_fps_at = 0.0
        self._phone_last_seq = 0
        self.port = 0
        self.frames = 0                                   # 受け取ったフレーム数(合計)
        self.target_frames = 0                            # いまのウィンドウで、受け取ったフレーム数
        self.sent = 0
        self.error = ""
        self._lock = threading.Lock()                     # _latest・フレーム数
        self._ctl = threading.RLock()                     # 取り込みの、起動・停止・取り替え
        self._gen = 0                                     # 取り込みの世代(古い読み取りスレッドの出力を、捨てるため)
        self._stop = threading.Event()
        self._srv: Optional[socket.socket] = None
        self._threads: list[threading.Thread] = []
        self.stderr_tail: deque[str] = deque(maxlen=10)
        self.restarts = 0
        # 不正対策ソフトで守られているゲームのウィンドウには、再描画の要求も、PrintWindow も、送らない(取り込みは、Windows 標準の機能だけ)
        self.protected = window_is_sensitive(hwnd) if hwnd else False

    monitor = -1                                      # 0 以上なら、ウィンドウでなく、この画面を映す(ddagrab)
    show_cursor = True                                # 主映像にマウスカーソルを含めるか
    pip_hwnd = 0                                      # ピクチャ・イン・ピクチャで、重ねるウィンドウ(0 = なし)
    pip_camera = ""                                   # ピクチャ・イン・ピクチャで、重ねるカメラ名(空 = なし)
    pip_dim = (0, 0)
    pip_corner = "br"
    pip_scale = 0.25
    pip_protected = False
    launched = 0.0                                    # 取り込みを始めた時刻
    hold = False                                      # True の間(「映像を隠す」の間)は、取り替えを受け付けない
    gpu_scale = True                                  # GPU(gfxcapture)で縮める。始まらなければ、元の方式(CPU で縮める)に戻す
    screen_lookup: Optional[Callable[[int], tuple[int, int, int]]] = None   # 画面の HMONITOR を調べる(本物の配信だけ monitor_handle)
    _launched_gpu = False
    _pip_launched_gpu = False

    @property
    def capturing(self) -> bool:
        """取り込み用の ffmpeg が、動いているか。"""
        return self.proc is not None and self.proc.poll() is None

    @property
    def alive(self) -> bool:
        """配信として、続いているか。追従する配信は、ウィンドウがなくても(待機の画像で)、続く。"""
        if self.follow:
            return not self._stop.is_set()
        return self.capturing

    def fit(self) -> tuple[int, int, int, int]:
        return fit_into(self.in_w, self.in_h, self.w, self.h)

    def _primary_graph(self) -> str:
        """映すもの(画面かウィンドウ)を、枠(canvas)に収める式。最後の、色の形の指定は、含まない。"""
        fw, fh, x, y = self.fit()
        cur = 1 if self.show_cursor else 0
        if self.monitor >= 0:
            hmon = self._screen_hmonitor(fw, fh)
            if hmon:
                graph = self._gfx_graph(f"hmonitor={hmon}", self.in_w, self.in_h, fw, fh, cur)
            else:
                # ddagrab の映像は、CPU で縮める。同梱の ffmpeg の scale_d3d11 は出力を作れず(0x80070057)、Vulkan・OpenCL へも渡せない(実測)
                graph = (f"ddagrab=output_idx={self.monitor}:framerate={self.fps}:draw_mouse={cur},hwdownload,format=bgra,"
                         f"scale={fw}:{fh}:flags=bicubic")
        else:
            graph = self._gfx_graph(f"hwnd={self.hwnd}", self.in_w, self.in_h, fw, fh, cur)
        if (fw, fh) != (self.w, self.h):
            graph += f",pad={self.w}:{self.h}:{x}:{y}:color=black"
        return graph

    def _screen_hmonitor(self, fw: int, fh: int) -> int:
        """画面も GPU(gfxcapture)で縮めるなら、その画面の HMONITOR。0 なら、ddagrab で取り込み、CPU で縮める
        (縮めないとき・Windows 10(画面全体に黄色い枠が出て、消せない)・ddagrab と同じ画面だと確かめられないとき)。"""
        lookup = self.screen_lookup
        if lookup is None or not self.gpu_scale or (fw >= self.in_w and fh >= self.in_h) or sys.getwindowsversion().build < 22000:
            return 0
        try:
            h, w, hh = lookup(self.monitor)
        except Exception:  # noqa: BLE001  (調べられなければ、元の方式で取り込む)
            log.exception("画面の識別子を調べられません")
            return 0
        return h if h and (w, hh) == (self.in_w, self.in_h) else 0

    def _gfx_graph(self, target: str, in_w: int, in_h: int, fw: int, fh: int, cursor: int) -> str:
        """ウィンドウ(target="hwnd=…")か画面("hmonitor=…")を取り込んで、fw×fh(BGRA)にする式。
        GPU で縮める(gpu_scale)か、元の方式(取り込んだ大きさのまま、CPU で縮める。画面は ddagrab なので、ここは通らない)。
        CPU の縮小は、1440p→1080p で 1 枚 約 2.4 ms、2160p→1080p で 約 11 ms(60fps でコアの 14%・68%)。"""
        src = f"gfxcapture={target}:max_framerate={self.fps}:capture_cursor={cursor}:"
        if self.gpu_scale:
            gw, gh = gpu_fit_size(in_w, in_h, fw, fh)
            g = src + f"width={gw}:height={gh}:resize_mode=scale_aspect:scale_mode=bicubic,hwdownload,format=bgra"
        else:
            gw, gh = in_w, in_h
            g = src + f"width={in_w}:height={in_h}:resize_mode=scale_aspect,hwdownload,format=bgra"
        return g if (gw, gh) == (fw, fh) else g + f",scale={fw}:{fh}:flags=bicubic"

    def pip_geometry(self) -> tuple[int, int, int, int]:
        """ピクチャ・イン・ピクチャの、(幅, 高さ, x, y)。枠の幅の割合(pip_scale)で決め、2 つ目の窓の縦横比を保つ。枠の半分を超えない。"""
        iw, ih = self.pip_dim
        pw = _even(max(64, int(self.w * self.pip_scale)))
        ph = _even(max(36, int(pw * ih / max(1, iw))))
        if ph > self.h // 2:                                   # 縦長の窓: 高さが、枠の半分に収まるように
            ph = _even(self.h // 2)
            pw = _even(max(36, int(ph * iw / max(1, ih))))
        m = _even(max(12, int(self.w * 0.02)))
        x = m if self.pip_corner in ("tl", "bl") else self.w - pw - m
        y = m if self.pip_corner in ("tl", "tr") else self.h - ph - m
        return pw, ph, max(0, x), max(0, y)

    def _primary_capture_args(self) -> list[str]:
        """主映像のみの取り込み引数(PiP とは独立に 60fps で回す)。スマホ単体配信時は全画面 MJPEG デコーダを使う。"""
        if getattr(self, "phone_main", False):
            vf = (f"scale={self.w}:{self.h}:force_original_aspect_ratio=decrease:flags=bicubic,"
                  f"pad={self.w}:{self.h}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p")
            return [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
                    "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
                    "-f", "mjpeg", "-i", "pipe:0",
                    "-vf", vf, "-fps_mode", "passthrough", "-flush_packets", "1",
                    "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
        graph = self._primary_graph() + f",setpts=N/({self.fps}*TB),format=yuv420p"
        return [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-f", "lavfi", "-i", graph,
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]

    def _pip_capture_args(self) -> Optional[tuple[list[str], tuple[int, int, int, int]]]:
        """PiP ウィンドウ・Web カメラ・スマホカメラ(QR)専用の独立取り込み引数。主画面の 60fps を framesync で止めない。"""
        if self.pip_camera == phonecam.PHONE_CAMERA_ID:
            pw, ph, x, y = self.pip_geometry()
            vf = (f"scale={pw}:{ph}:force_original_aspect_ratio=increase:flags=bicubic,crop={pw}:{ph},"
                  f"drawbox=x=0:y=0:w=iw:h=ih:color=white@0.85:t=2,format=yuv420p")
            args = [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
                    "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
                    "-f", "mjpeg", "-i", "pipe:0",
                    "-vf", vf, "-fps_mode", "passthrough", "-flush_packets", "1",
                    "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
            return args, (pw, ph, x, y)
        if self.pip_camera:
            pw, ph, x, y = self.pip_geometry()
            cam_fps = min(30, self.fps)
            vf = (f"fps={cam_fps},scale={pw}:{ph}:force_original_aspect_ratio=increase:flags=bicubic,crop={pw}:{ph},"
                  f"drawbox=x=0:y=0:w=iw:h=ih:color=white@0.85:t=2,format=yuv420p")
            args = [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
                    "-f", "dshow", "-rtbufsize", "64M", "-thread_queue_size", "16", "-i", f"video={self.pip_camera}",
                    "-vf", vf, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
            return args, (pw, ph, x, y)
        if not (self.pip_hwnd and self.pip_dim[0] >= 16 and self.pip_dim[1] >= 16):
            return None
        pw, ph, x, y = self.pip_geometry()
        iw, ih = self.pip_dim
        pip = (self._gfx_graph(f"hwnd={self.pip_hwnd}", iw, ih, pw, ph, 0) +
               f",drawbox=x=0:y=0:w=iw:h=ih:color=white@0.85:t=2,setpts=N/({self.fps}*TB),format=yuv420p")
        args = [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-f", "lavfi", "-i", pip,
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
        return args, (pw, ph, x, y)

    def capture_args(self) -> list[str]:
        graph = self._primary_graph()
        if self.pip_hwnd and self.pip_dim[0] >= 16 and self.pip_dim[1] >= 16:
            pw, ph, x, y = self.pip_geometry()
            iw, ih = self.pip_dim
            pip = (self._gfx_graph(f"hwnd={self.pip_hwnd}", iw, ih, pw, ph, 0) +
                   ",drawbox=x=0:y=0:w=iw:h=ih:color=white@0.85:t=2")                         # 白い細い枠(重ねた窓だと、わかるように)
            graph = f"{graph}[a];{pip}[b];[a][b]overlay=x={x}:y={y}:eof_action=repeat:repeatlast=1,setpts=N/({self.fps}*TB),format=yuv420p"
        else:
            graph += f",setpts=N/({self.fps}*TB),format=yuv420p"
        return [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-f", "lavfi", "-i", graph,
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]

    def set_pip(self, hwnd: int, corner: str = "br", scale: float = 0.25, camera: str = "") -> None:
        """ピクチャ・イン・ピクチャ(2 つ目のウィンドウまたは Web カメラ/仮想カメラを枠の隅に小さく重ねる)を設定・解除する。
        hwnd == 0 かつ camera == '' なら解除。主映像の取り込みは止めず 60fps の滑らかさを維持する。"""
        with self._ctl:
            if self._stop.is_set():
                raise RuntimeError("配信は、止まりました")
            if self.hold:
                raise RuntimeError("映像を隠しています")
            if corner not in PIP_CORNERS:
                corner = "br"
            scale = min(0.5, max(0.1, float(scale)))
            old = (self.pip_hwnd, self.pip_camera, self.pip_dim, self.pip_corner, self.pip_scale, self.pip_protected)
            cam = (camera or "").strip()
            if cam:
                self.pip_hwnd, self.pip_camera, self.pip_dim, self.pip_protected = 0, cam, (16, 9), True
            elif hwnd:
                cw, ch = window_client_size(hwnd)
                if cw < 16 or ch < 16:
                    raise RuntimeError("そのウィンドウは、最小化されているか、小さすぎます")
                self.pip_hwnd, self.pip_camera, self.pip_dim = hwnd, "", (cw, ch)
                self.pip_protected = window_is_sensitive(hwnd)
            else:
                self.pip_hwnd, self.pip_camera, self.pip_dim, self.pip_protected = 0, "", (0, 0), False
            self.pip_corner, self.pip_scale = corner, scale
            if self.hwnd or self.monitor >= 0:
                self._kill_pip_proc()
                try:
                    if not self.capturing:
                        self._launch()
                    elif self.pip_hwnd or self.pip_camera:
                        self._launch_pip()
                except OSError as e:
                    self.pip_hwnd, self.pip_camera, self.pip_dim, self.pip_corner, self.pip_scale, self.pip_protected = old
                    try:
                        if self.pip_hwnd or self.pip_camera:
                            self._launch_pip()
                    except OSError:
                        pass
                    raise RuntimeError(f"取り込みを始められませんでした({e.__class__.__name__})") from e

    def start(self) -> None:
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(2)
        self._srv.settimeout(0.5)
        self.port = self._srv.getsockname()[1]
        t = threading.Thread(target=self._serve, daemon=True)
        t.start()
        self._threads.append(t)
        if self.hwnd or self.monitor >= 0 or getattr(self, "phone_main", False):
            self._launch()

    # -- 取り込みの、起動・取り替え --
    def _launch(self) -> None:
        with self._ctl:
            if self._stop.is_set():
                return                                    # 止めたあとに、取り込みを始めない
            self._gen += 1
            gen = self._gen
            self.target_frames = 0
            self.launched = time.monotonic()
            is_phone_main = getattr(self, "phone_main", False)
            if is_phone_main:
                self._phone_q.clear()
                self._phone_ev.clear()
                self._phone_last_rx = 0.0
                self._phone_rx_count = 0
                self._phone_fps = 0
                self._phone_fps_at = time.monotonic()
                self._phone_last_seq = 0
            args = self._primary_capture_args()
            self._launched_gpu = self.gpu_scale and any("gfxcapture=" in a for a in args)   # 始まらなければ、元の方式に戻す
            self.proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE if is_phone_main else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, creationflags=spawn_flags())
            _JOB.add(self.proc)
            proc, hwnd, in_w, in_h, protected = self.proc, self.hwnd, self.in_w, self.in_h, (self.protected or self.monitor >= 0 or is_phone_main)
            tasks: list[tuple[Callable, tuple]] = [(self._read_frames, (proc, gen)), (self._read_errors, (proc,))]
            if is_phone_main:
                tasks.append((self._write_phone_frames, (proc, gen, True)))
            else:
                tasks.append((self._poke, (proc, gen, hwnd, in_w, in_h, protected, 0)))
            for target, args in tasks:
                t = threading.Thread(target=target, args=args, daemon=True)
                t.start()
                self._threads.append(t)
            if (self.pip_hwnd and self.pip_dim[0] >= 16 and self.pip_dim[1] >= 16) or self.pip_camera:
                self._launch_pip()
            self._threads = [x for x in self._threads if x.is_alive()]

    def _launch_pip(self) -> None:
        with self._ctl:
            if self._stop.is_set():
                return
            spec = self._pip_capture_args()
            if spec is None:
                return
            args, geom = spec
            self._pip_gen += 1
            pgen = self._pip_gen
            self._pip_frames = 0
            self._pip_launched = time.monotonic()
            is_phone = self.pip_camera == phonecam.PHONE_CAMERA_ID
            self._phone_q.clear()
            self._phone_ev.clear()
            self._phone_last_rx = 0.0
            self._phone_rx_count = 0
            self._phone_fps = 0
            self._phone_fps_at = time.monotonic()
            self._phone_last_seq = 0
            self._pip_launched_gpu = self.gpu_scale and bool(self.pip_hwnd) and not self.pip_camera
            self._pip_proc = subprocess.Popen(
                args, stdin=subprocess.PIPE if is_phone else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, creationflags=spawn_flags())
            _JOB.add(self._pip_proc)
            pproc = self._pip_proc
            pip_poke = 0 if self.pip_protected else self.pip_hwnd
            tasks: list[tuple[Callable, tuple]] = [
                (self._read_pip_frames, (pproc, pgen, geom)),
                (self._read_errors, (pproc,)),
            ]
            if is_phone:
                tasks.append((self._write_phone_frames, (pproc, pgen)))
            else:
                tasks.append((self._poke_pip, (pgen, pip_poke)))
            for target, targs in tasks:
                t = threading.Thread(target=target, args=targs, daemon=True)
                t.start()
                self._threads.append(t)
            self._threads = [x for x in self._threads if x.is_alive()]

    def push_phone_frame(self, jpeg: bytes, seq: int = 0) -> bool:
        """スマホブラウザから届いた 1 枚の JPEG フレームを主映像または PiP デコーダへ渡す(並列送信時の逆順フレームを自動破棄)。"""
        is_main = getattr(self, "phone_main", False)
        if self._stop.is_set() or self.hold or (not is_main and self.pip_camera != phonecam.PHONE_CAMERA_ID):
            return False
        p = self.proc if is_main else self._pip_proc
        if p is None or p.poll() is not None:
            return False
        if not jpeg or len(jpeg) > phonecam.MAX_FRAME_BYTES or not jpeg.startswith(b"\xff\xd8\xff"):
            return False
        now = time.monotonic()
        if seq > 0:
            if (now - self._phone_last_rx) < 1.5 and seq <= self._phone_last_seq and (self._phone_last_seq - seq) < 64:
                return True  # HTTP/2 並列送信で遅れて到着した古いフレームは無視して 204 を返す
            self._phone_last_seq = seq
        self._phone_last_rx = now
        self._phone_rx_count += 1
        dt = now - self._phone_fps_at
        if dt >= 1.0:
            self._phone_fps = max(1, int(round(self._phone_rx_count / dt)))
            self._phone_rx_count = 0
            self._phone_fps_at = now
        self._phone_q.append(jpeg)
        self._phone_ev.set()
        return True

    def clear_phone_frame(self) -> None:
        """スマホ側で送信停止したとき、静止した最終フレームを画面から外す(再接続はそのまま待てる)。"""
        self._phone_q.clear()
        self._phone_last_rx = 0.0
        self._phone_fps = 0
        self._phone_last_seq = 0
        with self._lock:
            if getattr(self, "phone_main", False):
                self._latest = self._idle
                self._latest_raw = None
                self._q.clear()
            else:
                self._pip_state = None
                if getattr(self, "_latest_raw", None) is not None:
                    self._latest = self._latest_raw

    def _write_phone_frames(self, proc: subprocess.Popen, pgen: int, primary: bool = False) -> None:
        stdin = proc.stdin
        if stdin is None:
            return
        try:
            while not self._stop.is_set() and (pgen == (self._gen if primary else self._pip_gen)) and proc.poll() is None:
                if not self._phone_ev.wait(timeout=0.5):
                    continue
                self._phone_ev.clear()
                while self._phone_q and not self._stop.is_set() and (pgen == (self._gen if primary else self._pip_gen)):
                    try:
                        frame = self._phone_q.popleft()
                    except IndexError:
                        break
                    stdin.write(frame)
                    stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _kill_pip_proc(self) -> None:
        p = getattr(self, "_pip_proc", None)
        self._pip_proc = None
        self._pip_gen = getattr(self, "_pip_gen", 0) + 1
        if hasattr(self, "_phone_q"):
            self._phone_q.clear()
        if hasattr(self, "_phone_ev"):
            self._phone_ev.set()
        self._phone_last_rx = 0.0
        self._phone_fps = 0
        with self._lock:
            self._pip_state = None
            if getattr(self, "_latest_raw", None) is not None:
                self._latest = self._latest_raw
        if p is not None:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
            _close_pipes(p)

    def _kill_proc(self) -> None:
        self._kill_pip_proc()
        p = self.proc
        self.proc = None
        self._gen += 1                                    # 古い読み取りは、以後の出力を捨てる
        with self._lock:
            q = getattr(self, "_q", None)
            if q is not None:
                q.clear()
            self._latest_raw = None
        if p is not None:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
            _close_pipes(p)

    def retarget(self, hwnd: int) -> None:
        """映すウィンドウを、取り替える(配信は、止まらない)。取り替えられなければ、RuntimeError(いまのまま)。"""
        with self._ctl:
            if self._stop.is_set():
                raise RuntimeError("配信は、止まりました")
            if self.hold:
                raise RuntimeError("映像を隠しています")
            cw, ch = window_client_size(hwnd)
            if cw < 16 or ch < 16:
                raise RuntimeError("ウィンドウが、最小化されているか、小さすぎます")
            self._kill_proc()
            self.hwnd = hwnd
            self.monitor = -1
            if hwnd == self.pip_hwnd:                     # 重ねていた窓を、主にした: 同じ窓を、2 回映さない(重ねる方を、外す)
                self.pip_hwnd, self.pip_dim, self.pip_protected = 0, (0, 0), False
            self.in_w, self.in_h = cw, ch
            self.protected = window_is_sensitive(hwnd)
            try:
                self._launch()
            except OSError as e:                          # ffmpeg を起動できなかった: 待機の画像に戻して、知らせる(中途半端な状態を、残さない)
                self.hwnd = 0
                self.in_w, self.in_h = self.w, self.h
                with self._lock:
                    self._latest = self._idle
                raise RuntimeError(f"取り込みを始められませんでした({e.__class__.__name__})") from e

    def set_fps(self, fps: int) -> None:
        """取り込みの fps を変える(画質の「自動」)。送り出す間隔は、次に配信用の ffmpeg がつながったときから変わる。"""
        with self._ctl:
            fps = max(1, int(fps))
            if fps == self.fps or self._stop.is_set():
                return
            self.fps = fps
            if self.proc is not None and not self.hold and not self.phone_main and (self.hwnd or self.monitor >= 0):
                self._kill_proc()
                self._launch()

    def retarget_monitor(self, idx: int, w: int, h: int) -> None:
        """映すものを、画面(ディスプレイ)に、取り替える(配信は、止まらない)。取り替えられなければ、RuntimeError。"""
        with self._ctl:
            if self._stop.is_set():
                raise RuntimeError("配信は、止まりました")
            if self.hold:
                raise RuntimeError("映像を隠しています")
            if w < 16 or h < 16 or idx < 0:
                raise RuntimeError("その画面を、取り込めません")
            self._kill_proc()
            self.hwnd = 0
            self.monitor = idx
            self.in_w, self.in_h = w, h
            self.protected = True                         # ウィンドウではないので、再描画の要求などは、しない
            try:
                self._launch()
            except OSError as e:
                self.monitor = -1
                self.in_w, self.in_h = self.w, self.h
                with self._lock:
                    self._latest = self._idle
                raise RuntimeError(f"取り込みを始められませんでした({e.__class__.__name__})") from e

    def clear_pip(self) -> None:
        """重ねている窓/カメラを、主映像の取り込みを作り直さずに外す(映像を隠すとき・取り込みを止めているときに使う)。"""
        with self._ctl:
            self.pip_hwnd, self.pip_camera, self.pip_dim, self.pip_protected = 0, "", (0, 0), False
            self._kill_pip_proc()

    def show_idle(self) -> None:
        """ウィンドウがない間の映像(待機の画像。なければ、黒)に、切り替える。"""
        with self._ctl:
            self._kill_proc()
            self.hwnd = 0
            self.monitor = -1
            self.in_w, self.in_h = self.w, self.h
            with self._lock:
                self._latest = self._idle

    def set_idle_frame(self, frame: Optional[bytes]) -> None:
        """待機の画像を、取り替える(配信中でも、よい)。ウィンドウがない間なら、すぐ、映像も替わる。"""
        with self._lock:
            self._idle = frame if (frame and len(frame) == self.frame_bytes) else black_frame(self.w, self.h)
            if not self.hwnd and self.monitor < 0:
                self._latest = self._idle

    # -- 読み取り(取り込み 1 回ごとに、1 組のスレッド) --
    def _read_frames(self, proc: subprocess.Popen, gen: int) -> None:
        buf = bytearray(self.frame_bytes)
        view = memoryview(buf)
        try:
            while not self._stop.is_set() and gen == self._gen:
                got = 0
                while got < self.frame_bytes:
                    n = proc.stdout.readinto(view[got:])
                    if not n:
                        self._gpu_scale_failed(proc, gen, pip=False)
                        return
                    got += n
                raw = bytes(buf)                          # 3MB 超のコピーをロック外で済ませ、送出スレッドを待たせない
                pip_st = getattr(self, "_pip_state", None)
                if pip_st is not None:
                    _blit_yuv420p(buf, self.w, self.h, pip_st[0], pip_st[1], pip_st[2], pip_st[3], pip_st[4])
                    frame = bytes(buf)
                else:
                    frame = raw
                with self._lock:
                    if gen != self._gen:
                        return
                    self._latest_raw = raw
                    self._latest = frame
                    q = getattr(self, "_q", None)
                    if q is not None:
                        if len(q) == q.maxlen and self._serving:
                            self.drops += 1
                        q.append(frame)
                    self.frames += 1
                    self.target_frames += 1
        except (OSError, ValueError):
            pass

    def _read_pip_frames(self, proc: subprocess.Popen, pgen: int, geom: tuple[int, int, int, int]) -> None:
        pw, ph, x, y = geom
        pbytes = pw * ph * 3 // 2
        buf = bytearray(pbytes)
        view = memoryview(buf)
        try:
            while not self._stop.is_set() and pgen == self._pip_gen:
                got = 0
                while got < pbytes:
                    n = proc.stdout.readinto(view[got:])
                    if not n:
                        self._gpu_scale_failed(proc, pgen, pip=True)
                        return
                    got += n
                pframe = bytes(buf)
                raw = getattr(self, "_latest_raw", None)
                comp = None
                if raw is not None and len(raw) == self.frame_bytes:
                    tmp = bytearray(raw)
                    _blit_yuv420p(tmp, self.w, self.h, pframe, pw, ph, x, y)
                    comp = bytes(tmp)
                with self._lock:
                    if pgen != self._pip_gen:
                        return
                    self._pip_state = (pframe, pw, ph, x, y)
                    self._pip_frames += 1
                    if comp is not None:
                        self._latest = comp
        except (OSError, ValueError):
            pass

    def _poke_pip(self, pgen: int, pip: int) -> None:
        """静止している PiP ウィンドウの最初の 1 枚が出るまで再描画を促す(主画面は一切止めない)。"""
        if not pip:
            return
        user32 = ctypes.windll.user32
        user32.RedrawWindow.argtypes = [wt.HWND, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        t0 = time.monotonic()
        nudged = False
        while not self._stop.is_set() and pgen == self._pip_gen and self._pip_frames == 0 and time.monotonic() - t0 < 20:
            if not nudged and time.monotonic() - t0 > 1.5:
                nudged = True
                _nudge_window(pip)
            try:
                user32.RedrawWindow(pip, None, None, 0x0001 | 0x0004 | 0x0100 | 0x0400)
            except Exception:  # noqa: BLE001
                return
            self._stop.wait(0.4)

    def _gpu_scale_failed(self, proc: subprocess.Popen, gen: int, pip: bool) -> None:
        """GPU で縮める取り込みが、1 枚も出さずに止まった: 元の方式(CPU で縮める)で、すぐに取り込み直す(この取り込みの間は、元の方式)。"""
        launched_gpu, frames = (self._pip_launched_gpu, self._pip_frames) if pip else (self._launched_gpu, self.target_frames)
        if not launched_gpu or frames or self._stop.is_set():
            return
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            return
        self.gpu_scale = False                            # 見張りが起動し直しても、元の方式になる
        with self._ctl:
            if self._stop.is_set() or self.hold or gen != (self._pip_gen if pip else self._gen):
                return
            log.warning("GPU で縮める取り込みが始まりませんでした。CPU で縮めます: %s", " / ".join(list(self.stderr_tail)[-2:]))
            try:
                if pip:
                    self._kill_pip_proc()
                    self._launch_pip()
                else:
                    self._kill_proc()
                    self._launch()
            except OSError:
                log.exception("取り込みを、元の方式で始め直せませんでした")

    def _read_errors(self, proc: subprocess.Popen) -> None:
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.stderr_tail.append(line)
                    log.info("[wincap] %s", line)
        except (OSError, ValueError):
            pass

    def _first_picture(self, gen: int, hwnd: int, in_w: int, in_h: int, protected: bool) -> None:
        """最初のフレームが来ないとき(止まった画面)、1 枚だけ、別の方法で取って、最初の映像にする。守られているゲームのウィンドウには、使わない。"""
        if protected:
            return
        raw = grab_window_bgra(hwnd, in_w, in_h)
        if not raw or not any(raw[: 4096 * 4]) and not any(raw[len(raw) // 2: len(raw) // 2 + 4096]):
            return                                           # 取れない・真っ黒(GPU だけで描かれているウィンドウ)なら、使わない
        fw, fh, x, y = fit_into(in_w, in_h, self.w, self.h)
        vf = f"scale={fw}:{fh}:flags=bicubic" + (f",pad={self.w}:{self.h}:{x}:{y}:color=black" if (fw, fh) != (self.w, self.h) else "") + ",format=yuv420p"
        try:
            r = subprocess.run([self.ffmpeg, "-hide_banner", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgra", "-video_size",
                                f"{in_w}x{in_h}", "-i", "pipe:0", "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "pipe:1"], input=raw,
                               capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return
        if r.returncode == 0 and len(r.stdout) == self.frame_bytes:
            with self._lock:
                if self.target_frames == 0 and gen == self._gen:      # その間に、本来のフレームが来ていれば、そちらを使う
                    self._latest = r.stdout
            log.info("ウィンドウの最初の 1 枚を、PrintWindow で取りました")

    def _poke(self, proc: subprocess.Popen, gen: int, hwnd: int, in_w: int, in_h: int, protected: bool, pip: int = 0) -> None:
        """止まった画面では、最初のフレームが来ないことがある。再描画を促し、それでも来なければ、1 枚だけ別の方法で取る。
        守られているゲームのウィンドウには、何も送らない(再描画の要求も、PrintWindow も)。
        重ねるウィンドウ(pip)は、最初のフレームが出るまで、再描画を促し、それでも出ないときは、1 度だけ、窓を 1 ピクセル広げて戻す
        (動きのない窓は、中身が変わらないと、フレームを出さない。重ねる窓の最初のフレームが来ないと、合成の映像は、始まらない)。
        画面を GPU で縮める取り込み(gfxcapture)で、最初のフレームが来ないとき(まれ。ロック中に見た)は、止めて、元の方式(ddagrab。
        止まった画面でも、くり返し出す)に戻す(読み取りの終わりで、_gpu_scale_failed)。"""
        if self.monitor >= 0 and self._launched_gpu and not pip:
            if not self._stop.wait(SCREEN_FIRST_FRAME_SEC) and gen == self._gen and self.target_frames == 0 and proc.poll() is None:
                log.warning("画面の取り込み(GPU で縮める)から、映像が来ません。元の方式に戻します")
                try:
                    proc.kill()
                except OSError:
                    pass
            return
        if protected and not pip:
            return
        user32 = ctypes.windll.user32
        user32.RedrawWindow.argtypes = [wt.HWND, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        t0 = time.monotonic()
        tried = nudged = False
        while not self._stop.is_set() and gen == self._gen and self.target_frames == 0 and time.monotonic() - t0 < 20:
            age = time.monotonic() - t0
            if not protected and not tried and age > 1.2:
                tried = True
                if not pip:                                # 合成のときは、1 枚だけ別の方法で取っても、合成できない
                    self._first_picture(gen, hwnd, in_w, in_h, protected)
            if pip and not nudged and age > 1.5:
                nudged = True
                _nudge_window(pip)
            try:
                for target in ((0 if protected else hwnd), pip):
                    if target:
                        user32.RedrawWindow(target, None, None, 0x0001 | 0x0004 | 0x0100 | 0x0400)   # INVALIDATE | UPDATENOW | ALLCHILDREN | FRAME
            except Exception:  # noqa: BLE001
                return
            self._stop.wait(0.4)

    def _serve(self) -> None:
        """配信用の ffmpeg がつながるたびに、一定の間隔で、直近のフレームを送る(ffmpeg が再起動しても、つなぎ直せる)。"""
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                # 1080p 1 フレーム(約 3.1MB)を一括送出できるよう送信バッファを拡張し、60fps 送出時の詰まりを防ぐ
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, max(4 * 1024 * 1024, self.frame_bytes * 2))
            except OSError:
                pass
            step = 1.0 / self.fps
            nxt = time.monotonic()
            self._serving = True
            try:
                while not self._stop.is_set():
                    with self._lock:
                        q = getattr(self, "_q", None)
                        frame = q.popleft() if q else self._latest
                    conn.sendall(frame)
                    self.sent += 1
                    nxt += step
                    delay = nxt - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                    elif delay < -2.0:
                        nxt = time.monotonic()          # スリープ復帰など極端な停止時だけ仕切り直す(短時間の遅延は追いついて音ズレを防ぐ)
            except OSError:
                pass
            finally:
                self._serving = False
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        with self._ctl:
            self._kill_proc()
        try:
            if self._srv:
                self._srv.close()
        except OSError:
            pass
        for t in list(self._threads):
            t.join(2)


class SilenceFeeder(LoopbackFeeder):
    """音声「なし」: 無音を流し続ける。無音の音声トラックを持っておくと、配信を止めずに、あとから、取り込む音を選べる。"""

    def __init__(self, info: dict, out) -> None:
        super().__init__({**S32_INFO, "index": -1}, out)
        self.sample_bytes = 4

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()


KNOWN_APP_NAMES = {"spotify.exe": "Spotify", "chrome.exe": "Chrome", "msedge.exe": "Edge", "firefox.exe": "Firefox",
                   "discord.exe": "Discord", "brave.exe": "Brave Browser", "vrchat.exe": "VRChat", "steam.exe": "Steam",
                   "steamwebhelper.exe": "Steam Client WebHelper", "leagueclient.exe": "League Client",
                   "league of legends.exe": "League of Legends", "riotclientservices.exe": "Riot Client"}


def display_name(exe: str) -> str:
    """ミキサーに出す、アプリの名前。"""
    return KNOWN_APP_NAMES.get(exe.lower(), Path(exe).stem)


def list_audio_sessions(timeout: float = 4.0) -> list[dict]:
    """音を出す(出したことがある)アプリの一覧。Windows の「音量ミキサー」と同じ情報(オーディオセッション)。
    [{"pid", "exe", "state"(1 = 再生中), "peak"(0〜1)}]。システム音(通知音)は、含まない。"""
    text = _SESSIONS_WATCH.latest(max_age=2.5)
    if text is None:
        exe = proccap_path()
        if not exe:
            return []
        try:
            r = subprocess.run([str(exe), "--sessions"], capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return []
        text = r.stdout.decode("utf-8", "replace")
    out: list[dict] = []
    for line in text.splitlines():
        parts = line.strip().split(chr(9))
        if len(parts) < 4:
            continue
        try:
            out.append({"pid": int(parts[0]), "exe": parts[1], "state": int(parts[2]), "peak": float(parts[3])})
        except ValueError:
            continue
    return out


def mix_apps(sessions: list[dict]) -> list[dict]:
    """セッションを、アプリ(実行ファイル)ごとにまとめる。ミキサーに出すもの。このアプリ自身などは、除く。"""
    groups: dict[str, dict] = {}
    for x in sessions:
        key = x["exe"].lower()
        if key in NOT_AUDIO_APPS:
            continue
        g = groups.setdefault(key, {"key": key, "exe": x["exe"], "active": False, "peak": 0.0})
        g["active"] = g["active"] or x["state"] == 1
        g["peak"] = max(g["peak"], x["peak"])
    return sorted(groups.values(), key=lambda g: display_name(g["exe"]).lower())


class _MixSource:
    def __init__(self, exe: str) -> None:
        self.exe = exe
        self.proc: Optional[subprocess.Popen] = None
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.primed = False        # 初期ジッタ吸収クッション(60ms)が溜まったか
        self.level = 0.0           # 直近の、音の大きさ(0〜1)。フェーダーの前の値(ミュート中も、鳴っていることが分かる)
        self.recent = 0.0          # 前回の読み取り以降の最大
        self.hold = 0.0            # ピークホールド
        self.hold_t = 0.0
        self.last_data = 0.0
        self.gone_since = 0.0


class MixFeeder(LoopbackFeeder):
    """起動中のアプリの音を、アプリごとに、音量を変えて混ぜる(OBS の「アプリ音声キャプチャ」を、ミキサーに並べたもの)。
    取り込みは、アプリごとに proccap.exe が行い、ここで、32bit で足し合わせる(足しても割れないよう、HEADROOM を取る)。
    新しいアプリが音を出し始めたら、自動で、加える。終了したら、外す。"""

    HOLD_SEC = 5.0     # ピークホールドの長さ

    def __init__(self, info: dict, out) -> None:
        super().__init__({**S32_INFO, "index": -1}, out)
        self.sample_bytes = 4
        self.gains: dict[str, tuple[int, bool]] = {}
        for k, v in (info.get("gains") or {}).items():
            try:
                self.gains[str(k).lower()] = (max(0, min(int(v.get("vol", 100)), 150)), bool(v.get("mute", False)))
            except (AttributeError, TypeError, ValueError):
                continue
        self.master = 100
        self.apps: list[dict] = []
        self._src: dict[str, _MixSource] = {}
        self._src_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._first_poll = True
        self.late_muted: list[str] = []   # 配信の途中で音を出し始めたので、自動でミュートにしたアプリ(画面に知らせる)

    # -- 音量 --
    def set_gain(self, exe: str, vol: Optional[int] = None, mute: Optional[bool] = None) -> None:
        key = exe.lower()
        cur_vol, cur_mute = self.gains.get(key, (100, key in MIX_DEFAULT_MUTED))
        if vol is not None:
            cur_vol = max(0, min(int(vol), 150))
        if mute is not None:
            cur_mute = bool(mute)
            if not cur_mute:
                self.late_muted = [n for n in self.late_muted if n != display_name(exe)]
        self.gains[key] = (cur_vol, cur_mute)

    def gain_of(self, key: str) -> float:
        vol, mute = self.gains.get(key, (100, key in MIX_DEFAULT_MUTED))
        return 0.0 if mute else vol / 100.0

    # -- 開始・停止 --
    def start(self) -> None:
        for target in (self._poll_loop, self._mix_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._src_lock:
            for key in list(self._src):
                self._drop(key)
        for t in self._threads:
            t.join(2)
        if self._thread:
            self._thread.join(2)

    # -- アプリの出入り --
    def _spawn(self, exe: str) -> None:
        src = _MixSource(exe)
        try:
            p = subprocess.Popen([str(proccap_path()), "--exe", exe], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, bufsize=0, creationflags=spawn_flags())
        except OSError:
            log.exception("proccap を起動できません(%s)", exe)
            return
        _JOB.add(p)
        src.proc = p
        self._src[exe.lower()] = src
        t = threading.Thread(target=self._read, args=(src, p), daemon=True)
        t.start()
        self._threads.append(t)
        log.info("ミキサー: %s を加えました", exe)

    def _drop(self, key: str) -> None:
        src = self._src.pop(key, None)
        if src and src.proc is not None:
            if src.proc.poll() is None:
                try:
                    src.proc.kill()
                except OSError:
                    pass
            _close_pipes(src.proc)
            log.info("ミキサー: %s を外しました", src.exe)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            apps = mix_apps(list_audio_sessions())
            self.apps = apps
            wanted = {a["key"] for a in apps}
            now = time.monotonic()
            with self._src_lock:
                for a in apps:
                    if a["key"] not in self._src and not self._stop.is_set():
                        if not self._first_poll and a["key"] not in self.gains:
                            # 配信の途中で鳴り始めたアプリ(通知音・通話など)は、既定でミュート。ミキサーで外せる
                            self.gains[a["key"]] = (100, True)
                            self.late_muted = (self.late_muted + [display_name(a["exe"])])[-5:]
                        self._spawn(a["exe"])
                for key, src in list(self._src.items()):
                    dead = src.proc is None or src.proc.poll() is not None
                    src.gone_since = 0.0 if key in wanted else (src.gone_since or now)
                    if dead or (src.gone_since and now - src.gone_since > 5.0):
                        self._drop(key)
            self._first_poll = False
            self._stop.wait(1.5)

    def _read(self, src: _MixSource, p: subprocess.Popen) -> None:
        rem = b""
        try:
            while True:
                data = p.stdout.read(4096)
                if not data:
                    break
                data = rem + data
                n = len(data) - len(data) % 4
                rem = data[n:]
                if not n:
                    continue
                chunk = data[:n]
                pk = s16_peak(chunk)
                now = time.monotonic()
                with src.lock:
                    src.buf += chunk
                    if len(src.buf) > 48000 * 4 * 2:         # 2 秒以上たまったら、古い方を捨てる(遅れが積もらないように)
                        del src.buf[: len(src.buf) - 48000 * 4]
                    src.level = pk
                    src.recent = max(src.recent, pk)
                    src.last_data = now
                    if pk >= src.hold or now - src.hold_t > self.HOLD_SEC:
                        src.hold, src.hold_t = pk, now
        except (OSError, ValueError):
            pass

    # -- 混ぜる(固定 20ms フレーム時計で各アプリから同じ長さだけ取り出して合成する) --
    # 可変長で取り出すと、別アプリの proccap.exe が位相違いで無音パケットを出した瞬間に
    # 20ms の無音ギャップが挟まり、音が「ぶつぶつ」途切れるため、必ず固定ブロック + ジッタバッファで同期合成する。
    def _mix_loop(self) -> None:
        step = 0.02                          # 20ms 固定ブロック(48kHz × 20ms = 960 フレーム)
        block_s16 = 960 * 4                  # 16bit ステレオ 20ms = 3840 バイト
        block_s32 = 960 * 8                  # 32bit ステレオ 20ms = 7680 バイト
        prime_s16 = block_s16 * 2            # 40ms ジッタ吸収クッション(Windows Sleep 15.6ms + WASAPI 揺らぎを吸収しつつ音ズレ最小化)
        max_s16 = block_s16 * 6              # 120ms 上限(遅れが積もらないよう古い分を切る)
        zero_s32 = bytes(block_s32)
        nxt = time.monotonic()
        while not self._stop.is_set():
            nxt += step
            delay = nxt - time.monotonic()
            if delay > 0:
                if self._stop.wait(delay):
                    return
            elif delay < -2.0:
                nxt = time.monotonic()       # 極端な停止時だけ仕切り直す(短時間の遅延は追いついて映像とのズレを防ぐ)
            with self._src_lock:
                items = list(self._src.items())
            total = b""
            for key, src in items:
                g = self.gain_of(key)
                data = b""
                with src.lock:
                    if len(src.buf) > max_s16:
                        trim = len(src.buf) - prime_s16
                        trim -= trim % 4
                        if trim > 0:
                            del src.buf[:trim]
                    if g <= 0:
                        if len(src.buf) >= block_s16:
                            del src.buf[:block_s16]
                        else:
                            src.buf.clear()
                            src.primed = False
                    else:
                        if not src.primed and len(src.buf) >= prime_s16:
                            src.primed = True
                        if src.primed:
                            if len(src.buf) >= block_s16:
                                data = bytes(src.buf[:block_s16])
                                del src.buf[:block_s16]
                            else:
                                src.primed = False
                if not data or g <= 0:
                    continue
                chunk = s16_to_s32(data, g)
                total = s32_add(total, chunk) if total else chunk
            if total:
                if self.master != 100:
                    total = s32_scale(total, self.master / 100.0)
            else:
                total = zero_s32
            with self._lock:
                self._buf += total
                if len(self._buf) > 48000 * 8 * 2:
                    trim = len(self._buf) - 48000 * 8
                    trim -= trim % 8
                    if trim > 0:
                        del self._buf[:trim]

    # -- 画面に出す状態 --
    def mix_snapshot(self) -> list[dict]:
        now = time.monotonic()
        out: list[dict] = []
        with self._src_lock:
            srcs = dict(self._src)
        for a in list(self.apps):
            key = a["key"]
            vol, mute = self.gains.get(key, (100, key in MIX_DEFAULT_MUTED))
            src = srcs.get(key)
            level = hold = None
            if src is not None:
                with src.lock:
                    recent, src.recent = src.recent, 0.0
                    fresh = now - src.last_data < 0.5
                    held = src.hold if now - src.hold_t <= self.HOLD_SEC else 0.0
                level = to_db(recent) if fresh else None
                hold = to_db(held)
            out.append({"key": key, "exe": a["exe"], "name": display_name(a["exe"]), "vol": vol, "mute": mute,
                        "active": bool(a["active"]), "level_db": level, "peak_db": hold})
        return out


# --------------------------------------------------------------------------
# 音楽モード: 曲名の取得と、映像(曲名 + 波形)の生成
# --------------------------------------------------------------------------
def ff_path(p) -> str:
    """FFmpeg のフィルタ指定に入れるパス。/ 区切りにして、: を \\: にする(フィルタ指定と引数の 2 段階のエスケープ)。"""
    return str(p).replace("\\", "/").replace(":", r"\\:")


def music_font() -> str:
    """日本語を描画できるフォント(Windows 標準)。見つからなければ空。"""
    for f in MUSIC_FONTS:
        if Path(f).exists():
            return f
    return ""


def title_width(text: str) -> int:
    """表示幅の目安。全角(日本語など)は 2、半角は 1。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def truncate_title(text: str, max_width: int = 46) -> str:
    """映像に収まるよう、長い曲名を末尾で省略する。改行や制御文字は取り除く。"""
    text = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    if title_width(text) <= max_width:
        return text
    out, w = "", 0
    for ch in text:
        cw = title_width(ch)
        if w + cw > max_width - 1:
            break
        out += ch
        w += cw
    return out.rstrip() + "…"


def audio_chain(s: Settings, loop_info: Optional[dict] = None) -> str:
    """音声のフィルタ。時刻をそろえる → (32bit のミキサーなら)余裕を戻す → 遅らせる → 音量をそろえる → リミッター(最後)。
    順番は、OBS の推奨(コンプレッサーを前、リミッターを最後)と同じ。"""
    parts: list[str] = []
    if loop_info:
        parts.append("aresample=async=1:first_pts=0")      # パイプの音声は、実時間で時刻をつけているので、0 起点にそろえる
        if loop_info.get("fmt") == "s32le":
            parts.append("volume=12dB")                     # HEADROOM(-12 dB)を戻す。ここは、浮動小数点なので、割れない
    if s.audio_delay_ms > 0:
        parts.append(f"adelay={int(s.audio_delay_ms)}:all=1")
    parts.extend(eq_filter_parts(s))
    if s.audio_level:
        parts.append(LEVELER)                                # 全体の大きさを、そろえる(コンプレッサーの前)
    if s.audio_compress:
        parts.append("acompressor=threshold=0.125:ratio=3:attack=6:release=120")     # -18 dB から、3:1
    parts.append(LIMITER)
    return ",".join(parts)


SMTC_APP_MAP = (
    ("spotify", "Spotify.exe", "Spotify"),
    ("brave", "brave.exe", "Brave"),
    ("chrome", "chrome.exe", "Chrome"),
    ("msedge", "msedge.exe", "Edge"),
    ("microsoft.microsoftedge", "msedge.exe", "Edge"),
    ("firefox", "firefox.exe", "Firefox"),
    ("opera", "opera.exe", "Opera"),
    ("vivaldi", "vivaldi.exe", "Vivaldi"),
    ("arc", "Arc.exe", "Arc"),
    ("applemusic", "AppleMusic.exe", "Apple Music"),
    ("appleinc.applemusic", "AppleMusic.exe", "Apple Music"),
    ("itunes", "iTunes.exe", "iTunes"),
    ("tidal", "TIDAL.exe", "TIDAL"),
    ("amazonmusic", "Amazon Music.exe", "Amazon Music"),
    ("zunemusic", "Microsoft.Media.Player.exe", "Media Player"),
    ("microsoft.media.player", "Microsoft.Media.Player.exe", "Media Player"),
    ("foobar2000", "foobar2000.exe", "foobar2000"),
    ("musicbee", "MusicBee.exe", "MusicBee"),
    ("aimp", "AIMP.exe", "AIMP"),
    ("vlc", "vlc.exe", "VLC"),
)


def smtc_app_to_exe(app_id: str) -> str:
    """SMTC の SourceAppUserModelId から実行ファイル名(例: brave.exe, Spotify.exe)を推定する。"""
    low = (app_id or "").strip().lower()
    if not low:
        return ""
    for needle, exe, _label in SMTC_APP_MAP:
        if needle in low:
            return exe
    base = app_id.replace("\\", "/").rsplit("/", 1)[-1].split("!", 1)[0].strip()
    if base.lower().endswith(".exe") and len(base) <= 64:
        return base
    return ""


def smtc_app_label(app_id: str) -> str:
    """SMTC の SourceAppUserModelId から画面表示用のプレイヤー名を作る。"""
    low = (app_id or "").strip().lower()
    if not low:
        return ""
    for needle, _exe, label in SMTC_APP_MAP:
        if needle in low:
            return label
    exe = smtc_app_to_exe(app_id)
    return display_name(exe) if exe else app_id.split("!", 1)[0].rsplit(".", 1)[-1][:24]


def format_music_progress(pos: Optional[float], end: float, width: int = 24) -> str:
    """再生位置と曲の長さから、drawtext 用のプログレスバー文字列を作る。"""
    if pos is None or end <= 1.0:
        return ""
    p = max(0.0, min(float(pos), float(end)))
    ratio = p / float(end)
    filled = max(0, min(width, int(round(ratio * width))))
    bar = "━" * filled + "─" * (width - filled)
    def mmss(sec: float) -> str:
        t = max(0, int(sec))
        return f"{t // 60}:{t % 60:02d}"
    return f"{mmss(p)}   {bar}   {mmss(end)}"


def build_music_filter(has_audio: bool, fontfile: str, title_file: str, artist_file: str,
                       cover_index: int, lyric_file: str = "", lyric2_file: str = "",
                       audio_filter: str = "aresample=async=1:first_pts=0",
                       blur_bg: bool = False, visualizer: bool = False,
                       progress_file: str = "", lyric_style: str = "standard",
                       fps: int = 15, overlay_index: Optional[int] = None) -> str:
    """ジャケット・ぼかし背景・再生バー・波形ビジュアライザー・多言語曲名/歌詞の映像を作る filter_complex。
    overlay_index が指定された場合は多言語 GDI 透過 PNG オーバーレイを合成する(韓国語・中国語・タイ語等も文字化けしない)。
    出力は [v]、(音声があれば)[a]。"""
    style = lyric_style if lyric_style in LYRIC_STYLES else "standard"
    has_extras = bool(progress_file or visualizer)
    cov_size, cov_x, cov_y = music_overlay.cover_layout(style, has_extras)

    parts: list[str] = []
    # ジャケット(+任意でぼかし背景)
    if blur_bg:
        parts.append(f"[{cover_index}:v]split=2[cov_a][cov_b]")
        parts.append(
            f"[cov_a]scale={cov_size}:{cov_size}:force_original_aspect_ratio=decrease:flags=bicubic,"
            f"pad={cov_size}:{cov_size}:(ow-iw)/2:(oh-ih)/2:color=0x2c2c2e,format=rgba[cover]"
        )
        parts.append(
            "[cov_b]scale=320:180:force_original_aspect_ratio=increase:flags=fast_bilinear,"
            "crop=320:180,gblur=sigma=18,scale=1280:720:flags=bilinear,"
            "drawbox=x=0:y=0:w=iw:h=ih:color=black@0.50:t=fill,format=rgba[bgbase]"
        )
        bg_in = "[bgbase]"
    else:
        parts.append(
            f"[{cover_index}:v]scale={cov_size}:{cov_size}:force_original_aspect_ratio=decrease:flags=bicubic,"
            f"pad={cov_size}:{cov_size}:(ow-iw)/2:(oh-ih)/2:color=0x2c2c2e,format=rgba[cover]"
        )
        bg_in = "[0:v]"

    if overlay_index is not None:
        # 多言語 GDI オーバーレイ PNG(曲名・アーティスト・再生バー・歌詞)を直接合成
        if has_audio and visualizer:
            parts.append(f"[1:a]{audio_filter},asplit=2[a][avis]")
            parts.append(f"[avis]showwaves=s=760x56:mode=cline:rate={max(10, int(fps))}:colors=0xffffff@0.55:scale=sqrt,format=rgba[wave]")
            parts.append(f"{bg_in}[cover]overlay={cov_x}:{cov_y}:format=rgb[bg1]")
            parts.append(f"[bg1][{overlay_index}:v]overlay=0:0:format=rgb[bg2]")
            parts.append("[bg2][wave]overlay=(W-w)/2:654:shortest=0,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v]")
            return ";".join(parts)
        parts.append(f"{bg_in}[cover]overlay={cov_x}:{cov_y}:format=rgb[bg1]")
        parts.append(f"[bg1][{overlay_index}:v]overlay=0:0:format=rgb,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v]")
        if has_audio:
            parts.append(f"[1:a]{audio_filter}[a]")
        return ";".join(parts)

    # レガシー drawtext パス(overlay_index 未指定時の互換用)
    font = f"fontfile={ff_path(fontfile)}:" if fontfile else ""
    if style == "side":
        txt_x = "380"
        text = (f"drawtext={font}text='NOW PLAYING':fontsize=22:fontcolor=0xaeaeb2:x={txt_x}:y=86,"
                f"drawtext={font}textfile={ff_path(title_file)}:reload=1:expansion=none:fontsize=46:fontcolor=white:"
                f"borderw=2:bordercolor=black@0.6:x={txt_x}:y=126,"
                f"drawtext={font}textfile={ff_path(artist_file)}:reload=1:expansion=none:fontsize=30:fontcolor=0xd1d1d6:"
                f"borderw=1:bordercolor=black@0.6:x={txt_x}:y=192")
        prog_x, prog_y = txt_x, 252
        lyr1_y, lyr2_y = 430, 520
        lyr1_sz, lyr2_sz = 54, 34
        lyr1_col, lyr2_col = "white", "0xd1d1d6"
        lyr1_extra = ":borderw=2:bordercolor=black@0.75"
    elif style == "large":
        text = (f"drawtext={font}text='NOW PLAYING':fontsize=22:fontcolor=0xaeaeb2:x=(w-text_w)/2:y=292,"
                f"drawtext={font}textfile={ff_path(title_file)}:reload=1:expansion=none:fontsize=42:fontcolor=white:"
                f"borderw=2:bordercolor=black@0.6:x=max(40\\,(w-text_w)/2):y=324,"
                f"drawtext={font}textfile={ff_path(artist_file)}:reload=1:expansion=none:fontsize=28:fontcolor=0xd1d1d6:"
                f"x=max(40\\,(w-text_w)/2):y=378")
        prog_x, prog_y = "(w-text_w)/2", 422
        lyr1_y, lyr2_y = 478, 566
        lyr1_sz, lyr2_sz = 58, 36
        lyr1_col, lyr2_col = "white", "0xd1d1d6"
        lyr1_extra = ":borderw=3:bordercolor=black@0.8"
    elif style == "karaoke":
        text = (f"drawtext={font}text='NOW PLAYING':fontsize=22:fontcolor=0xaeaeb2:x=(w-text_w)/2:y=328,"
                f"drawtext={font}textfile={ff_path(title_file)}:reload=1:expansion=none:fontsize=42:fontcolor=white:"
                f"borderw=2:bordercolor=black@0.6:x=max(40\\,(w-text_w)/2):y=360,"
                f"drawtext={font}textfile={ff_path(artist_file)}:reload=1:expansion=none:fontsize=26:fontcolor=0xd1d1d6:"
                f"x=max(40\\,(w-text_w)/2):y=412")
        prog_x, prog_y = "(w-text_w)/2", 452
        lyr1_y, lyr2_y = 504, 588
        lyr1_sz, lyr2_sz = 50, 30
        lyr1_col, lyr2_col = "0xffd60a", "0xd1d1d6"
        lyr1_extra = ":borderw=3:bordercolor=black@0.85:box=1:boxcolor=black@0.42:boxborderw=10"
    else:  # standard
        y_off = -26 if has_extras else 0
        text = (f"drawtext={font}text='NOW PLAYING':fontsize=22:fontcolor=0x8e8e93:x=(w-text_w)/2:y={360 + y_off},"
                f"drawtext={font}textfile={ff_path(title_file)}:reload=1:expansion=none:fontsize=44:fontcolor=white:"
                f"x=max(40\\,(w-text_w)/2):y={392 + y_off},"
                f"drawtext={font}textfile={ff_path(artist_file)}:reload=1:expansion=none:fontsize=28:fontcolor=0xaeaeb2:"
                f"x=max(40\\,(w-text_w)/2):y={448 + y_off}")
        prog_x, prog_y = "(w-text_w)/2", 464
        lyr1_y, lyr2_y = (514 if has_extras else 546), (586 if has_extras else 618)
        lyr1_sz, lyr2_sz = 44, 28
        lyr1_col, lyr2_col = "white", "0x8e8e93"
        lyr1_extra = ":borderw=2:bordercolor=black@0.65" if blur_bg else ""

    if progress_file:
        text += (f",drawtext={font}textfile={ff_path(progress_file)}:reload=1:expansion=none:fontsize=22:"
                 f"fontcolor=0xe5e5ea:x={prog_x}:y={prog_y}")
    if lyric_file and lyric2_file:
        text += (f",drawtext={font}textfile={ff_path(lyric_file)}:reload=1:expansion=none:fontsize={lyr1_sz}:"
                 f"fontcolor={lyr1_col}{lyr1_extra}:x=max(40\\,(w-text_w)/2):y={lyr1_y},"
                 f"drawtext={font}textfile={ff_path(lyric2_file)}:reload=1:expansion=none:fontsize={lyr2_sz}:"
                 f"fontcolor={lyr2_col}:x=max(40\\,(w-text_w)/2):y={lyr2_y}")

    if has_audio and visualizer:
        parts.append(f"[1:a]{audio_filter},asplit=2[a][avis]")
        parts.append(f"[avis]showwaves=s=760x56:mode=cline:rate={max(10, int(fps))}:colors=0xffffff@0.55:scale=sqrt,format=rgba[wave]")
        parts.append(f"{bg_in}{text},format=rgba[bg0]")
        parts.append(f"[bg0][cover]overlay={cov_x}:{cov_y}:format=rgb[bg1]")
        parts.append("[bg1][wave]overlay=(W-w)/2:654:shortest=0,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v]")
        return ";".join(parts)

    parts.append(f"{bg_in}{text},format=rgba[bg0]")
    parts.append(f"[bg0][cover]overlay={cov_x}:{cov_y}:format=rgb,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v]")
    if has_audio:
        parts.append(f"[1:a]{audio_filter}[a]")
    return ";".join(parts)


COVER_SIZE = 640     # 映像に入れるジャケット画像は、常にこの大きさ・RGBA の PNG にそろえる(理由は、normalize_cover)


def make_placeholder_png(size: int = COVER_SIZE, rgb: tuple[int, int, int] = (44, 44, 46)) -> bytes:
    """ジャケットが無いときの、無地の画像(PNG・RGBA)。外部ライブラリなしで作る。"""
    row = b"\x00" + bytes((*rgb, 255)) * size
    raw = row * size

    def chunk(tag: bytes, data: bytes) -> bytes:
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def normalize_cover(src: Path, dst: Path, ffmpeg: Optional[str]) -> bool:
    """ジャケット画像を、COVER_SIZE 四方の RGBA の PNG にそろえて dst に書く。成功したら True。

    実機で起きた不具合: 曲が変わって、ジャケットの大きさや形式が変わると、ffmpeg が内部の処理(フィルタ)を作り直す。
    そのとき、音声の時刻が 0 に戻り、音声だけが止まって、VRChat のプレイヤーが固まる(Non-monotonic DTS が大量に出る)。
    どの曲のジャケットでも、同じ大きさ・同じ形式にそろえておけば、作り直しが起きない。"""
    if not ffmpeg or not src.exists():
        return False
    # M7: ジャケットは、ほかのアプリが SMTC に載せた任意のバイト列。待機画像と同じく、大きさと先頭のバイトを確かめ、
    # 形式を決め打ちして標準入力で渡す(ファイル名を渡すと、ffmpeg が再生リストなどとして外部の URL を取りに行き得る)
    try:
        if src.stat().st_size > idleimage.MAX_UPLOAD:
            return False
        data = src.read_bytes()
    except OSError:
        return False
    kind = idleimage.sniff(data[:16])
    if kind is None:
        return False
    vf = (f"scale={COVER_SIZE}:{COVER_SIZE}:force_original_aspect_ratio=decrease,"
          f"pad={COVER_SIZE}:{COVER_SIZE}:(ow-iw)/2:(oh-ih)/2:color=0x2c2c2e,format=rgba")
    try:
        r = idleimage._ffmpeg(ffmpeg, idleimage.DECODERS[kind], data, ["-vf", vf], ["-f", "image2pipe", "-c:v", "png"], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0 or idleimage.png_size_of(r.stdout[:24]) is None:
        return False
    try:
        dst.write_bytes(r.stdout)
    except OSError:
        return False
    return True


class MediaWatcher:
    """Windows が把握している「再生中のメディア」(曲名・アーティスト・ジャケット)を、
    PowerShell の監視スクリプト(SMTC)から受け取る。Spotify を優先する。

    ウィンドウのタイトルより確実で、一時停止中でも直前の曲が分かり、ジャケット画像も取れる。"""

    def __init__(self, out_dir: Path, prefer: str = "auto") -> None:
        self.out_dir = out_dir
        self.prefer = prefer if prefer in MUSIC_SOURCES else "auto"
        self.cover_path = out_dir / "cover_new.png"
        self._info: Optional[dict] = None
        self._at = 0.0
        self._proc: Optional[subprocess.Popen] = None

    def start(self) -> bool:
        script = paths.resource_dir() / "scripts" / "smtc_watch.ps1"
        if not script.exists():
            log.warning("smtc_watch.ps1 が無いため、曲名はウィンドウのタイトルから取得します")
            return False
        ps = paths.system32() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        try:
            self._proc = subprocess.Popen(
                [str(ps) if ps.exists() else "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script), "-OutDir", str(self.out_dir), "-Prefer", self.prefer],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", creationflags=spawn_flags())   # 低優先度の設定も効かせる
        except OSError:
            log.exception("メディア情報の監視を開始できません")
            return False
        _JOB.add(self._proc)
        threading.Thread(target=self._read, args=(self._proc,), daemon=True).start()
        return True

    def _read(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    self._info = json.loads(line)
                    self._at = time.time()
                except ValueError:
                    continue
        except Exception:
            pass

    def latest(self, max_age: float = 5.0) -> Optional[dict]:
        """最新の情報。監視が止まっている(古い)ときは None。"""
        if self._info is not None and time.time() - self._at <= max_age:
            return self._info
        return None

    def stop(self) -> None:
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


# --------------------------------------------------------------------------
# 歌詞(LRCLIB: 無料の公開データベース。曲名・アーティスト・曲の長さで検索し、再生位置に合わせて、いまの行を出す)
# --------------------------------------------------------------------------
LRCLIB_BASE = "https://lrclib.net"
LYRIC_NUDGE_SEC = 0.5        # 「歌詞を早める・遅らせる」の 1 回分(秒)。データベースの時刻がずれている曲を、その場で直す
LYRIC_OFFSET_MAX = 10.0
LYRIC_OFFSETS_KEEP = 300     # 覚えておく曲の数(古いものから消す)
_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")


@dataclass
class Lyrics:
    lines: list[tuple[float, str]]   # (開始時刻[秒], 歌詞の行)。時刻順
    synced: bool                     # 時刻つきか(False なら、時刻のない歌詞)


def parse_lrc(text: str) -> list[tuple[float, str]]:
    """LRC 形式("[01:23.45] 歌詞")を、(秒, 行) の一覧にする。1 行に複数の時刻があってもよい。[ar:...] などの情報行は無視する。"""
    out: list[tuple[float, str]] = []
    for raw in (text or "").splitlines():
        stamps = list(_LRC_TIME.finditer(raw))
        if not stamps:
            continue
        line = raw[stamps[-1].end():].strip()
        for m in stamps:
            sec = m.group(2).replace(":", ".")
            out.append((int(m.group(1)) * 60 + float(sec), line))
    out.sort(key=lambda x: x[0])
    return out


def lyric_at(lines: list[tuple[float, str]], t: float, lead: float = 0.2) -> tuple[str, str]:
    """時刻 t の「いまの行」と「次の行」。歌い出しの少し前(lead 秒)に切り替える。"""
    cur_i = -1
    for i, (ts, _) in enumerate(lines):
        if ts <= t + lead:
            cur_i = i
        else:
            break
    cur = lines[cur_i][1] if cur_i >= 0 else ""
    nxt = lines[cur_i + 1][1] if cur_i + 1 < len(lines) else ""
    return cur, nxt


def estimate_position(info: dict, now: float) -> Optional[float]:
    """メディアアプリが知らせる再生位置と更新時刻から、いまの再生位置を推定する。
    LastUpdatedTime が未設定(DateTimeOffset.MinValue 等の不正な古い値)のアプリでは外挿しない。"""
    pos = info.get("pos")
    if pos is None:
        return None
    t = max(0.0, float(pos))
    upd = info.get("upd")
    if info.get("status") == "Playing" and upd is not None:
        try:
            u = float(upd)
        except (TypeError, ValueError):
            u = 0.0
        if 1_000_000_000.0 < u <= now + 30.0 and (now - u) < 43200.0:
            t += max(0.0, now - u)
    end = info.get("end")
    if end and float(end) > 0:
        t = min(t, float(end))
    return t


def title_variants(title: str) -> list[str]:
    """検索で見つかりやすいよう、"(feat. ...)" や "- Remastered" などを取り除いた題名の候補。"""
    out = [title]
    t = re.sub(r"\s*[\(\[（［][^)\]）］]*[\)\]）］]\s*", " ", title).strip()
    t = re.sub(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", "", t, flags=re.I).strip()
    t = re.sub(r"\s+-\s+.*(remaster|version|ver\.|mix|edit|live).*$", "", t, flags=re.I).strip()
    t = re.sub(r"\s+[-~〜～][^-~〜～]+[-~〜～]$", "", t).strip()        # 日本の曲の副題("娑婆堕罵 -Shabadaba-"、"曲名 〜副題〜")
    if t and t not in out:
        out.append(t)
    return out


def _norm(s: str) -> str:
    """比べるための形: 全角・半角、大文字・小文字、空白・記号の違いをなくす。"""
    return "".join(ch for ch in unicodedata.normalize("NFKC", s).casefold() if ch.isalnum())


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _lrclib_json(url: str, timeout: float) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "VRChatScreenShare/1.0 (lyrics lookup)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (固定の公開 API)
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _as_lyrics(d: Any) -> Optional[Lyrics]:
    if not isinstance(d, dict) or d.get("instrumental"):
        return None
    synced = parse_lrc(d.get("syncedLyrics") or "")
    if synced:
        return Lyrics(synced, True)
    plain = [(0.0, ln.strip()) for ln in (d.get("plainLyrics") or "").splitlines() if ln.strip()]
    return Lyrics(plain, False) if plain else None


def lrclib_lookup(artist: str, title: str, album: str, duration: float,
                  base: str = LRCLIB_BASE, timeout: float = 8.0) -> Optional[Lyrics]:
    """LRCLIB で歌詞を探す。時刻つきの歌詞を優先し、無ければ、時刻なしの歌詞を返す。見つからなければ None。"""
    artist = artist.split(" — ")[0].strip()        # Apple Music は、歌手名の欄に「歌手 — アルバム」を入れる
    best_plain: Optional[Lyrics] = None
    for t in title_variants(title):
        params = {"artist_name": artist, "track_name": t, "album_name": album}
        if duration and duration > 0:
            params["duration"] = str(int(round(duration)))
        got = _as_lyrics(_lrclib_json(f"{base}/api/get?{urllib.parse.urlencode(params)}", timeout))
        if got and got.synced:
            return got
        best_plain = best_plain or got
    # 完全一致が無いときは、検索で、曲の長さが近いものを選ぶ
    for t in title_variants(title):
        q = urllib.parse.urlencode({"track_name": t, "artist_name": artist})
        res = _lrclib_json(f"{base}/api/search?{q}", timeout)
        if not isinstance(res, list):
            continue
        cands = []
        for item in res:
            got = _as_lyrics(item)
            if not got or not got.synced:
                continue
            diff = abs(float(item.get("duration") or 0) - duration) if duration else 0.0
            if not duration or diff <= 3.0:
                cands.append((diff, got))
        if cands:
            return min(cands, key=lambda x: x[0])[1]
    # 曲名だけで探す。Spotify は歌手名を日本語で出し、データベースは英字で持っている曲(藤井 風 → Fujii Kaze)。
    # 違う曲を拾わないよう、曲名が同じで、長さの差が 1 秒以内のものに限る。そのうえで、歌手名が似ているか、
    # 「日本語の曲名・日本語の歌手名 → 英字の歌手名」(読みを英字にした名前)のときだけ使う(英語のありふれた曲名は、別の曲と重なりやすい)
    if duration and duration > 0:
        want = {_norm(v) for v in title_variants(title)}
        short = title_variants(title)[-1]
        romaji_ok = bool(_CJK.search(short)) and bool(_CJK.search(artist))
        na = _norm(artist)
        res = _lrclib_json(f"{base}/api/search?{urllib.parse.urlencode({'q': short})}", timeout)
        cands = []
        for item in res if isinstance(res, list) else []:
            if _norm(title_variants(str(item.get("trackName") or ""))[-1]) not in want:
                continue
            diff = abs(float(item.get("duration") or 0) - duration)
            ia_raw = str(item.get("artistName") or "")
            ia = _norm(ia_raw)
            if diff > 1.0 or not ((na and ia and (na in ia or ia in na)) or (romaji_ok and ia and not _CJK.search(ia_raw))):
                continue
            got = _as_lyrics(item)
            if got and got.synced:
                cands.append((diff, ia, got))
        if len({ia for _, ia, _ in cands}) == 1:          # 別々の歌手の曲が当てはまるときは、どれが正しいか分からないので、使わない
            return min(cands, key=lambda x: x[0])[2]
    return best_plain


class LyricsFeed:
    """曲が変わるたびに、裏で歌詞を探す(ネットワークで待たされても、配信は止まらない)。"""

    def __init__(self, fetch: Optional[Callable[..., Optional[Lyrics]]] = None) -> None:
        self._fetch = fetch or lrclib_lookup
        self.key: Optional[str] = None
        self.status = "idle"            # idle | loading | synced | plain | missing | error
        self.lyrics: Optional[Lyrics] = None

    def reset(self) -> None:
        self.key, self.status, self.lyrics = None, "idle", None

    def request(self, key: str, artist: str, title: str, album: str, duration: float) -> None:
        if key == self.key:
            return
        self.key, self.status, self.lyrics = key, "loading", None
        threading.Thread(target=self._run, args=(key, artist, title, album, duration), daemon=True).start()

    def _run(self, key: str, artist: str, title: str, album: str, duration: float) -> None:
        try:
            res = self._fetch(artist, title, album, duration)
        except Exception:  # noqa: BLE001 (通信の失敗で、配信を止めない)
            log.exception("歌詞の検索に失敗")
            if self.key == key:
                self.status = "error"
            return
        if self.key != key:  # 検索中に曲が変わった
            return
        self.lyrics = res
        self.status = "synced" if res and res.synced else ("plain" if res else "missing")
        self._log_result(title)

    def _log_result(self, title: str) -> None:
        log.debug("歌詞: %s (%s)", title, self.status)          # 曲名は個人の情報: 通常のログには残さない


_SPOTIFY_IDLE_TITLES = {"spotify", "spotify free", "spotify premium", "spotify - web player", "",
                        "default ime", "msctfime ui"}


def pick_spotify_track(windows: list[tuple[str, str]]) -> tuple[bool, str]:
    """(ウィンドウのタイトル, 実行ファイル名) の一覧から、Spotify の「いま再生中の曲」を返す。

    Spotify のデスクトップアプリは、再生中だけ、ウィンドウのタイトルを「アーティスト - 曲名」にする。
    戻り値: (Spotify が起動しているか, 曲名。再生中でなければ空)。"""
    found = False
    for title, exe in windows:
        if exe.lower() != "spotify.exe":
            continue
        found = True
        t = title.strip()
        if t.lower() in _SPOTIFY_IDLE_TITLES or t.startswith("GDI+") or "Spotify.exe" in t:
            continue
        return True, t
    return found, ""


def _list_windows_with_exe(only: str = "spotify.exe") -> list[tuple[str, str]]:
    """指定した実行ファイルのトップレベルウィンドウの (タイトル, 実行ファイル名)。非表示のものも含む(トレイに入った Spotify を見つけるため)。"""
    user32 = ctypes.windll.user32
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    result: list[tuple[str, str]] = []
    exes = process_exe_map()                       # ほかのプロセスのハンドルは、開かない
    proto = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def exe_of(pid: int) -> str:
        return exes.get(pid, "")

    def cb(hwnd, _lp):
        try:
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = exe_of(pid.value)
            if exe.lower() != only.lower():   # 他のアプリは調べない(軽く保つ)
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            result.append((buf.value, exe))
        except Exception:
            pass
        return True

    user32.EnumWindows(proto(cb), 0)
    return result


def current_track() -> tuple[bool, str]:
    """(Spotify が起動しているか, いま再生中の曲名)。取得に失敗しても、例外は出さない。"""
    try:
        return pick_spotify_track(_list_windows_with_exe())
    except Exception:
        log.exception("曲名の取得に失敗")
        return False, ""


# --------------------------------------------------------------------------
# コマンド・設定ファイルの生成(副作用なし。テストしやすい)
# --------------------------------------------------------------------------
def scrub_secret(text: str, secret: str) -> str:
    """ログに、パスワードを書かない。"""
    return text.replace(secret, "***") if secret else text


def mediamtx_config(lan: bool, segment: float, ports: Ports, publish_pass: str = "",
                    hls_variant: str = "mpegts") -> str:
    """publish_pass があれば、配信(publish)にパスワードを要求する。

    外部公開のトンネル(Pinggy)を通ってきた接続は、MediaMTX には 127.0.0.1 から来たように見える。
    「この PC からだけ配信を許可」では、トンネルの向こうの誰かが、配信を乗っ取れてしまう。パスワードで防ぐ。"""
    if publish_pass:
        pub_rule = f"""  - user: {PUBLISH_USER}
    pass: {json.dumps(publish_pass)}
    ips: ["127.0.0.1", "::1"]
    permissions:
      - action: publish"""
    else:
        pub_rule = """  - user: any
    pass:
    ips: ["127.0.0.1", "::1"]
    permissions:
      - action: publish"""
    rtsp = f":{ports.rtsp}" if lan else f"127.0.0.1:{ports.rtsp}"
    hls = f"127.0.0.1:{ports.internal}"  # 外向きは HlsProxy が担当
    rtmp_cfg = f"rtmp: true\nrtmpAddress: 127.0.0.1:{ports.rtmp}" if getattr(ports, "rtmp", 0) > 0 else "rtmp: false"
    seg_count = max(6, math.ceil(8.0 / max(0.25, segment)))
    variant = hls_variant if hls_variant in ("mpegts", "fmp4") else "mpegts"
    return f"""\
logLevel: info
logDestinations: [stdout]
api: false
metrics: false
pprof: false
playback: false
{rtmp_cfg}
webrtc: false
srt: false
moq: false

rtsp: true
rtspTransports: [tcp]
rtspAddress: {rtsp}

hls: true
hlsAddress: {hls}
hlsAllowOrigins: ["*"]
hlsAlwaysRemux: true
hlsVariant: {variant}
hlsSegmentCount: {seg_count}
hlsSegmentDuration: {int(segment * 1000)}ms
hlsMuxerCloseAfter: 60s

# 配信(publish)はこの PC 自身からのみ許可(パスワードがあるときは、パスワードも必要)。視聴(read)は誰でも可。
authInternalUsers:
  - user: any
    pass:
    ips: []
    permissions:
      - action: read
{pub_rule}

paths:
  {STREAM_PATH}:
    # 別の配信元が、すでにある配信を奪わない(既定は奪う設定。2 つのアプリが同じサーバーを使ってしまったときの事故を防ぐ)
    overridePublisher: false
"""


def _encoder_args(enc: str, bitrate: int, buf_sec: float, profile: str) -> list[str]:
    # 固定ビットレート(CBR)用: 小さなバッファで厳密に守る。動きの多い画面では画質が落ちやすい。
    cbr = ["-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{int(bitrate * buf_sec)}k",
           "-profile:v", profile]
    # 可変ビットレート(VBR)用: 平均はそのままに、動きの多い場面へ一時的に多くの情報量を回す(上限は 1.5 倍)。
    # HLS は数秒の余裕があるので、これで画質が上がる。
    vbr = ["-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.5)}k", "-bufsize", f"{bitrate}k",
           "-profile:v", profile]
    # -forced_idr 1: 強制キーフレームを必ず IDR にする。AMF は指定しないと「IDR ではない I フレーム」を出し、
    # MediaMTX が HLS のセグメントを区切れず、再生が始まらない(実機の AMF で確認)。
    # 実機の画面を使った比較(SSIM)で、CBR + p4/ll より VBR + p5/hq + 適応量子化の方が、同じ平均ビットレートで高画質だった
    # (NVENC: 0.953 → 0.963、AMF: 0.930 → 0.950)。B フレームは効果が小さく互換性の不安があるので使わない。
    if enc == "h264_nvenc":
        return ["-c:v", enc, "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-bf", "0", "-forced_idr", "1",
                "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "0", *vbr]
    if enc == "h264_amf":
        return ["-c:v", enc, "-usage", "lowlatency", "-quality", "quality", "-rc", "vbr_peak", "-bf", "0",
                "-forced_idr", "1", *vbr]
    if enc == "h264_qsv":
        return ["-c:v", enc, "-preset", "veryfast", "-look_ahead", "0", "-bf", "0", "-forced_idr", "1", *cbr]
    if enc == "h264_mf":
        # -profile:v は名前を受け付けない(数値のみ)ので付けない。Constrained Baseline になる(AVPro で再生できる)。
        # キーフレームは -force_key_frames の指定どおりに出る(実測: 4 秒で 4 枚)
        return ["-c:v", enc, "-rate_control", "cbr", "-scenario", "live_streaming", "-b:v", f"{bitrate}k"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", *cbr]


def fx_filter(s: Settings) -> str:
    """映像の補正(明るさ・コントラスト・ガンマ・彩度・シャープ)の ffmpeg フィルタ。すべて既定値なら、空(処理を足さない)。
    OBS の「色補正」「シャープ」フィルターと同じ考え方。yuv420p の映像に、かける。
    同梱の FFmpeg は LGPL 版で、GPL の eq フィルタが使えないため、lutyuv(明るさ・コントラスト・ガンマ)と hue(彩度)で、同じことをする。"""
    parts = []
    b, c, g = s.fx_brightness / 100, s.fx_contrast / 100, max(50, min(s.fx_gamma, 200)) / 100      # 直接渡されても、0 で割らない
    if (s.fx_brightness, s.fx_contrast, s.fx_gamma) != (0, 100, 100):
        # 輝度(16〜235)を 0〜1 にして、ガンマ → コントラスト(0.5 を中心に)→ 明るさ(足し算)の順にかけ、元の範囲に戻す
        parts.append(f"lutyuv=y='clip(16+219*((pow(clip((val-16)/219,0,1),{1 / g:.4f})-0.5)*{c:.3f}+0.5+{b:.3f}),minval,maxval)'")
    if s.fx_saturation != 100:
        parts.append(f"hue=s={s.fx_saturation / 100:.3f}")
    if s.fx_sharpen > 0:
        parts.append(f"unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount={s.fx_sharpen / 50:.2f}:chroma_amount=0")
    return ("," + ",".join(parts)) if parts else ""


def build_ffmpeg_args(ffmpeg: str, s: Settings, encoder: str, ports: Ports,
                      loop_info: Optional[dict] = None, music_files: Optional[dict] = None,
                      capture: Optional[dict] = None, publish_pass: str = "") -> list[str]:
    """ffmpeg の引数を組み立てる。s は effective() 済みを渡す。"""
    a: list[str] = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
                    "-progress", "pipe:1", "-y"]

    # --- 映像入力 ---
    cursor_flag = 1 if s.show_cursor else 0
    music_live = (s.source == "music" and bool(capture))
    out_fps = int(capture.get("fps") or s.fps) if capture else s.fps
    if s.source == "monitor" and not capture:
        a += ["-f", "lavfi", "-i",
              f"ddagrab=output_idx={s.monitor_index}:framerate={s.fps}:draw_mouse={cursor_flag}"]
        pre = "hwdownload,format=bgra,"
    elif (s.source in ("window", "monitor", "phone") or music_live) and capture:
        # Windows Graphics Capture / ddagrab / MusicCanvas が一定間隔の生の映像を TCP で渡す
        # -use_wallclock_as_timestamps 1 を付けると 60fps(16.6ms)時のわずかな TCP/スケジューラ揺れで
        # -fps_mode cfr が「重複 + 欠け」ペアを大量発生させるため付けない(音声 pipe:0 とも 0 基準で揃う)。
        pix_fmt = str(capture.get("pix_fmt") or "yuv420p")
        a += ["-f", "rawvideo", "-pixel_format", pix_fmt, "-video_size", f"{capture['w']}x{capture['h']}",
              "-framerate", str(out_fps), "-thread_queue_size", "16",
              "-i", f"tcp://127.0.0.1:{capture['port']}"]
        pre = ""
    elif s.source == "window":
        a += ["-f", "gdigrab", "-framerate", str(s.fps), "-draw_mouse", str(cursor_flag), "-i", f"hwnd={s.window_hwnd}"]
        pre = ""
    elif s.source == "music":
        a += ["-re", "-f", "lavfi", "-i", f"color=c={MUSIC_BG}:s=1280x720:r={s.fps}"]
        pre = ""
    else:  # test
        # テスト映像には、いまの時刻(年月日 時:分:秒)を出す。VRChat のプレイヤーに映る時刻と、実際の時計を見比べると、
        # 配信の遅れ(実際に見える遅れ)を、自分で測れる。(書式の指定には、エスケープが要り、壊れやすいので、既定の書式を使う)
        font = f"fontfile={ff_path(music_font())}:" if music_font() else ""
        clock = (f",drawtext={font}text='%{{localtime}}':fontsize=72:fontcolor=white:"
                 "box=1:boxcolor=black@0.7:x=(w-text_w)/2:y=h-150")
        a += ["-re", "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate={s.fps}{clock}"]
        pre = ""

    # --- 音声入力 ---
    has_audio = bool(s.audio_device) and s.audio_device != AUTO_AUDIO
    if has_audio and loop_info:
        # パイプ入力(LoopbackFeeder / ProcessFeeder / MixFeeder / SilenceFeeder)は実時間 48kHz で連続供給される。
        # -use_wallclock_as_timestamps 1 を付けると PTS が Unix 時刻(約 18 億秒)になり、
        # FFmpeg 8.1 の aresample=async=1:first_pts=0 が補償不能エラーを出して完全無音(-91dB)になるため付けない。
        a += ["-f", loop_info.get("fmt", "s16le"), "-ar", str(int(loop_info["defaultSampleRate"])),
              "-ac", str(int(loop_info["maxInputChannels"])),
              "-thread_queue_size", "1024", "-i", "pipe:0"]
    elif has_audio and s.audio_device == TONE_AUDIO:
        # 1 秒ごとに「ピッ」と鳴る音(プレイヤーの音量が低くても聞こえる程度)。取り込むデバイスに関係なく、配信 → 再生の音声の経路だけを確かめられる。
        a += ["-re", "-f", "lavfi", "-i", "sine=frequency=880:beep_factor=4:sample_rate=48000,volume=0.6"]
    elif has_audio:
        a += ["-f", "dshow", "-thread_queue_size", "1024", "-audio_buffer_size", "50",
              "-i", f"audio={s.audio_device}"]

    # --- ジャケット画像(音楽モード: 静的 filter_complex 経路のみ) ---
    mf = music_files or {}
    overlay_idx: Optional[int] = None
    if s.source == "music" and not music_live:
        cov_idx = 2 if has_audio else 1
        a += ["-re", "-f", "image2", "-loop", "1", "-framerate", str(s.fps), "-reinit_filter", "0",
              "-i", mf.get("cover", "nowplaying_cover.png")]
        if mf.get("overlay"):
            overlay_idx = cov_idx + 1
            a += ["-re", "-f", "image2", "-loop", "1", "-framerate", str(s.fps), "-reinit_filter", "0",
                  "-i", mf["overlay"]]

    # --- フィルタ(縮小・偶数化) ---
    if s.source == "music" and not music_live:
        # ジャケット・ぼかし背景・再生バー・波形ビジュアライザー・多言語曲名/歌詞の映像を、その場で作る
        a += ["-filter_complex",
              build_music_filter(has_audio, music_font(), mf.get("title", "nowplaying.txt"),
                                 mf.get("artist", "nowplaying_artist.txt"), 2 if has_audio else 1,
                                 mf.get("lyric", ""), mf.get("lyric2", ""), audio_chain(s, loop_info),
                                 blur_bg=bool(s.music_blur_bg), visualizer=bool(s.music_visualizer),
                                 progress_file=mf.get("progress", "") if s.music_progress else "",
                                 lyric_style=s.lyric_style, fps=s.fps, overlay_index=overlay_idx),
              "-map", "[v]"]
        if has_audio:
            a += ["-map", "[a]"]
    elif music_live:
        a += ["-vf", f"scale={YUV709_CONV},format=yuv420p,{YUV709_TAG}", "-map", "0:v"]
        if has_audio:
            a += ["-map", "1:a"]
    elif s.height > 0:
        scale = f"scale=w=-2:h='trunc(min({s.height},ih)/2)*2'"
    else:
        scale = "scale=w='trunc(iw/2)*2':h='trunc(ih/2)*2'"
    if s.source != "music":
        # 縮小は bicubic。fast_bilinear より、同じ処理時間で SSIM が +0.004、PSNR が +1dB(実機の画面で比較)。
        # M14: 色の変換を BT.709 に揃え、目印も付ける(既定の BT.601 のままだと、HD を BT.709 とみなす再生側で、色がずれる)。
        # 中継(ウィンドウ・スマホ)から届く yuv420p は BT.601 なので、ここで BT.709 に変換し直す(実測で確認)
        a += ["-vf", f"{pre}{scale}:flags=bicubic:{YUV709_CONV},format=yuv420p,{YUV709_TAG}{fx_filter(s)}"]
        a += ["-map", "0:v"]
        if has_audio:
            a += ["-map", "1:a"]

    # --- エンコード ---
    seg = max(0.25, s.segment)
    enc_kbps = max(s.bitrate_kbps, 1600) if music_live else s.bitrate_kbps
    a += _encoder_args(encoder, enc_kbps, seg, s.profile)
    a += ["-pix_fmt", "yuv420p", "-r", str(out_fps), "-fps_mode", "cfr",
          "-g", str(max(1, round(out_fps * seg))), "-force_key_frames", f"expr:gte(t,n_forced*{seg})"]
    if has_audio:
        if s.source != "music" or music_live:  # 静的 filter_complex 音楽モードのみ中で済ませている
            a += ["-af", audio_chain(s, loop_info)]
        a += ["-c:a", "aac", "-b:a", "192k" if s.source == "music" else "128k", "-ar", "48000", "-ac", "2"]

    # --- 出力(ローカルの MediaMTX へ) ---
    # 内部 RTMP ポートが有効なときは FLV/RTMP で送る(RTSP の映像/音声トラック個別開始による 400〜600ms 音ズレを根本解消)
    if getattr(ports, "rtmp", 0) > 0:
        q = f"?user={PUBLISH_USER}&pass={publish_pass}" if publish_pass else ""
        a += ["-flush_packets", "1", "-f", "flv", f"rtmp://127.0.0.1:{ports.rtmp}/{STREAM_PATH}{q}"]
    else:
        cred = f"{PUBLISH_USER}:{publish_pass}@" if publish_pass else ""
        a += ["-flush_packets", "1", "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{cred}127.0.0.1:{ports.rtsp}/{STREAM_PATH}"]
    return a


def explain_ffmpeg_failure(lines: list[str], s: Settings) -> str:
    """ffmpeg の失敗を、「何が起きたか+どうすればよいか」の短い日本語にする。"""
    text = "\n".join(lines).lower()
    if s.source == "window" and ("hwnd" in text or "can't find window" in text or ("window" in text and "find" in text)):
        return "選んだウィンドウを取り込めません。ウィンドウが閉じられていないか、最小化されていないか確認してください。"
    if "duplicate" in text or "dxgi" in text or "ddagrab" in text or "access is denied" in text or "e_accessdenied" in text:
        return ("画面を取り込めません。ユーザーアカウント制御(UAC)の確認画面や、保護された画面が表示されていないか確認してください。"
                "解決しない場合は、「設定」の「映像」で、別のディスプレイを選んでください。")
    if s.source == "music" and ("drawtext" in text or "fontfile" in text or "freetype" in text):
        return "曲名の文字を描画できません。Windows の日本語フォント(游ゴシック / メイリオ)が使えない状態かもしれません。"
    if "direct3d" in text or "d3d11" in text:
        return "グラフィックスの初期化に失敗しました。GPU のドライバーを更新するか、PC を再起動してください。"
    if "nvenc" in text or "openencodesession" in text or "no capable devices" in text or "amf" in text or "qsv" in text:
        return ("映像のエンコードを開始できません(GPU のエンコーダを使えません)。"
                "他のアプリが使用中かもしれません。「設定」の「映像」で、エンコーダを h264_mf(Windows 標準)にしてください。")
    if "dshow" in text or ("audio" in text and "could not" in text):
        return "選んだ音声デバイスを開けません。「設定」の「音声」で、取り込む音を「自動」か「なし」にしてください。"
    if "connection refused" in text or "rtsp" in text or "rtmp" in text:
        return "内部の配信サーバーに接続できません。ウイルス対策ソフトやファイアウォールが通信を止めていないか確認してください。"
    last = [ln for ln in lines if ln.strip()][-2:]
    return "配信を開始できませんでした。" + (" 詳細: " + " / ".join(last) if last else "")


def classify_tunnel_failure(lines: list[str], probe_err: str = "") -> tuple[str, str]:
    """S9: 外部公開(cloudflared)の失敗を、原因の種類に分けて、利用者が次にできることを返す。(種類, 文)"""
    text = ("\n".join(lines[-20:]) + "\n" + (probe_err or "")).lower()
    lan = "この PC と同じ LAN では引き続き視聴できます。"
    if CF_NAME_MISSING.lower() in text:
        return "cf_name", ("Cloudflare 側で、外部公開のリンクの名前が作られません(Cloudflare の一時公開の不具合で、"
                           "この PC やネットワークの問題ではありません)。時間をおいて、自動で作り直します。" + lan)
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate_limited", ("Cloudflare の一時的な利用制限(429)で、外部公開のリンクを作れません。"
                                "数分から 1 時間ほどおいて、自動の再接続を待つか、配信を始め直してください。" + lan)
    if "no such host" in text or "nxdomain" in text or "lookup" in text or "getaddrinfo" in text or "name resolution" in text:
        return "dns", ("名前の解決(DNS)に失敗して、外部公開に接続できません。インターネットにつながっているか、"
                       "DNS の設定・セキュリティソフトを確認してください。" + lan)
    if "context deadline exceeded" in text or "timeout" in text or "timed out" in text or "i/o timeout" in text:
        return "timeout", ("外部公開の接続が時間切れになりました。回線が混んでいるか、会社・学校・公共の回線が外への接続を"
                           "止めている可能性があります。" + lan)
    if "connection refused" in text or "dial tcp" in text or "connectex" in text or "unreachable" in text:
        return "blocked", ("Cloudflare に接続できません。セキュリティソフトやファイアウォールが cloudflared を止めていないか、"
                           "確認してください。" + lan)
    return "unknown", "外部公開に接続できません。インターネット接続を確認してください。" + lan


class QuietHTTPServer(ThreadingHTTPServer):
    """相手が先に接続を切った(視聴者が閉じた等)ときの例外を、画面に出さず握りつぶす。"""

    daemon_threads = True
    request_queue_size = 128      # 既定は 5。視聴者が同時に接続すると、あふれて、接続が切られる(実測: 8 人 + 2 で、再接続が発生)
    # S8: 接続の数の上限。トンネル経由の視聴者は、すべて 127.0.0.1(cloudflared)から来るので、
    # 1 台あたりの上限は、LAN などの外の端末だけにかける(LAN の 1 台が数千の接続を張って、配信を止めるのを防ぐ)
    max_connections = 256
    max_per_remote = 32

    def __init__(self, *args, **kwargs) -> None:
        self._conn_lock = threading.Lock()
        self._conn_total = 0
        self._conn_by_ip: dict[str, int] = {}
        super().__init__(*args, **kwargs)

    def _conn_take(self, ip: str) -> bool:
        local = ip in ("127.0.0.1", "::1")
        with self._conn_lock:
            if self._conn_total >= self.max_connections or (not local and self._conn_by_ip.get(ip, 0) >= self.max_per_remote):
                return False
            self._conn_total += 1
            if not local:
                self._conn_by_ip[ip] = self._conn_by_ip.get(ip, 0) + 1
            return True

    def _conn_give(self, ip: str) -> None:
        with self._conn_lock:
            self._conn_total = max(0, self._conn_total - 1)
            n = self._conn_by_ip.get(ip, 0) - 1
            if n > 0:
                self._conn_by_ip[ip] = n
            else:
                self._conn_by_ip.pop(ip, None)

    def process_request(self, request, client_address) -> None:
        ip = str(client_address[0]) if client_address else ""
        if not self._conn_take(ip):
            log.debug("接続が多すぎるため、切りました(%s)", ip)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_give(ip)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_give(str(client_address[0]) if client_address else "")

    def handle_error(self, request, client_address) -> None:  # noqa: D401
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)) and not isinstance(exc, (MemoryError,)):
            log.debug("接続エラー(無視): %s", exc)
            return
        log.exception("HTTP リクエストの処理中に予期しないエラー")


# --------------------------------------------------------------------------
# HLS 中継(クッキー不要にする)
# --------------------------------------------------------------------------
LOW_LATENCY_SEGMENTS = 3      # 視聴者に見せる再生リストのセグメント数(区間 1.0 秒で 3.0 秒窓。MediaMTX 側は 8 秒分保持し 404 を防ぐ)


def trim_playlist(text: str, keep: int, allow_aggressive: bool = False) -> str:
    """HLS のメディア再生リストを、新しい keep 個のセグメントだけにする。

    Windows の再生機能(VRChat の AVPro と同じ系統)は、再生リストの先頭の近くから再生を始めるため、リストが長いほど、遅れる
    (実測: 5 個 = ライブの最新から約 4.0 秒の遅れ、3〜4 個 = 約 3.0〜3.5 秒)。通常は 3 個未満にしないが、
    開発者モード(allow_aggressive=True)では 1 個窓まで許可する。
    セグメントのファイルは、そのまま取れる(消えるのは、リストの表示だけ)。対象外(マスター再生リスト等)は、そのまま返す。"""
    min_keep = 1 if allow_aggressive else 3
    if keep < min_keep or "#EXTINF" not in text:
        return text
    lines = text.splitlines()
    # セグメントは、「その直前の、セグメント固有のタグ(PROGRAM-DATE-TIME 等) + EXTINF + URI」のまとまり
    def seg_tag(l: str) -> bool:
        return (l.startswith("#EXTINF") or l.startswith("#EXT-X-PROGRAM-DATE-TIME") or l.startswith("#EXT-X-BYTERANGE")
                or l.startswith("#EXT-X-GAP") or (l.startswith("#EXT-X-DISCONTINUITY") and not l.startswith("#EXT-X-DISCONTINUITY-SEQUENCE")))
    first = next((i for i, l in enumerate(lines) if seg_tag(l)), None)
    if first is None:
        return text
    header, body = lines[:first], lines[first:]
    groups: list[list[str]] = []
    cur: list[str] = []
    tail: list[str] = []
    for l in body:
        if l.startswith("#EXT-X-ENDLIST"):
            tail.append(l)
            continue
        cur.append(l)
        if l and not l.startswith("#"):          # URI の行で、1 つのまとまりが終わる
            groups.append(cur)
            cur = []
    if cur:                                       # 末尾の、URI のない行(通常は無い)は、そのまま残す
        tail = cur + tail
    if len(groups) <= keep:
        return text
    dropped = groups[: len(groups) - keep]
    kept = groups[len(groups) - keep:]
    drop_disc = sum(1 for g in dropped for l in g if l.startswith("#EXT-X-DISCONTINUITY"))
    out_header = []
    for l in header:
        if l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                l = f"#EXT-X-MEDIA-SEQUENCE:{int(l.split(':', 1)[1]) + len(dropped)}"
            except ValueError:
                return text
        elif l.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:") and drop_disc:
            try:
                l = f"#EXT-X-DISCONTINUITY-SEQUENCE:{int(l.split(':', 1)[1]) + drop_disc}"
            except ValueError:
                return text
        out_header.append(l)
    out = out_header + [l for g in kept for l in g] + tail
    return "\n".join(out) + "\n"


class HlsProxy:
    """MediaMTX の HLS は hlsSession クッキーが必須で、クッキー無しだと 401 になる。
    VRChat は yt-dlp で URL を解決し、その結果の URL(クッキーなし)を AVPro に渡すため、
    そのままでは再生に失敗する。この中継が 1 つのセッションを代理で保持し、
    視聴側にはクッキー不要の普通の HLS として見せる。"""

    def __init__(self, bind: str, port: int, upstream_port: int, keep_segments: int = 0, token: str = "",
                 allow_aggressive: bool = False) -> None:
        self.upstream_port = upstream_port
        self.token = token                          # 空でなければ、/<token>/live/... だけを通す(それ以外は、404)
        self.keep_segments = keep_segments          # 0 = 再生リストを、そのまま見せる
        self.allow_aggressive = allow_aggressive    # True のとき、開発者モードの 1 本窓トリムを許可する
        self.phone_token = ""                       # スマホカメラ(QR)用の独立トークン(視聴リンクの token とは完全に分離)
        self.on_phone_frame: Optional[Callable[..., bool]] = None
        self.on_phone_stop: Optional[Callable[[], None]] = None
        self.phone_paused: bool = False             # A3: 隠す/ブラックアウト中は固定を解除せずフレーム取り込みだけ一時停止
        self._phone_cid = ""                        # H2: 最初に接続した 1 台のスマホ端末 ID に固定(別端末からの差し込みを拒否)
        self._phone_rl: deque[float] = deque(maxlen=60)  # H2: 正規端末専用の秒間送信数上限(攻撃者の 403 では消費しない)
        self._phone_lock = threading.Lock()
        self._cookie = ""
        self._lock = threading.Lock()
        # S8: 同じ区間(セグメント)を視聴者の数だけ配信サーバーから取り直さない(上りは視聴者数ぶん要るが、処理と遅れを減らす)
        self._cache: dict[str, tuple[float, int, str, list[tuple[str, str]], bytes]] = {}
        self._cache_lock = threading.Lock()
        self.sent_bytes = 0                         # 診断レポート用: 見る人へ返した量(バイト)と、区間(再生リスト以外)の要求の数
        self.seg_reqs = 0
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True
            timeout = 30

            def log_message(self, *args) -> None:  # 静かにする
                pass

            def do_GET(self) -> None:
                proxy._handle(self, head=False)

            def do_HEAD(self) -> None:
                proxy._handle(self, head=True)

            def do_POST(self) -> None:
                proxy._handle_post(self)

            def do_OPTIONS(self) -> None:
                try:
                    self.send_response(204)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Headers", "*")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

        self.httpd = QuietHTTPServer((bind, port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    def _new_session(self) -> str:
        with self._lock:
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=8)
                c.request("GET", f"/{STREAM_PATH}/index.m3u8?cookieCheck=1",
                          headers={"Cookie": "cookieCheck=1"})
                r = c.getresponse()
                r.read()
                for sc in r.msg.get_all("Set-Cookie") or []:
                    m = re.match(r"hlsSession=([^;\s,]+)", sc)
                    if m:
                        self._cookie = f"hlsSession={m.group(1)}; cookieCheck=1"
                        break
                c.close()
            except OSError:
                self._cookie = ""
            return self._cookie

    @staticmethod
    def _reply(h: BaseHTTPRequestHandler, code: int, body: bytes = b"",
               ctype: str = "text/plain", extra: Optional[list[tuple[str, str]]] = None,
               head: bool = False, close: bool = False) -> None:
        try:
            if close and code != 413 and getattr(h, "command", "") == "POST":
                # Windows Winsock で小さな未読 POST 本文が残ったままソケットを閉じると TCP RST(WinError 10053) で
                # 400/403 応答自体がクライアントへ届かなくなることがあるため、4 KB 以下のみ安全に読み捨てる。
                try:
                    clen = int(h.headers.get("Content-Length") or "0")
                    if 0 < clen <= 4096 and not getattr(h, "_vrc_body_read", False):
                        h.rfile.read(clen)
                        setattr(h, "_vrc_body_read", True)
                except (ValueError, OSError):
                    pass
            h.send_response(code)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Access-Control-Allow-Origin", "*")
            if close:
                h.send_header("Connection", "close")
                h.close_connection = True
            for k, v in extra or []:
                h.send_header(k, v)
            h.end_headers()
            if not head:
                h.wfile.write(body)
            h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass  # 視聴側が先に切断した

    def reset_phone_client(self) -> None:
        with self._phone_lock:
            self._phone_cid = ""
            self._phone_rl.clear()

    def _handle_post(self, h: BaseHTTPRequestHandler) -> None:
        """スマホカメラ(QR)からのフレーム送信(POST /<phone_token>/frame)および停止通知を受け取る。
        L1: エラー応答時は本文未読による HTTP/1.1 Keep-Alive ズレを防ぐため必ず Connection: close にする。"""
        ptok = self.phone_token
        if not ptok:
            self._reply(h, 410, b"inactive", close=True)
            return
        raw_path, _, query = h.path.partition("?")
        seg, sep, rest = raw_path[1:].partition("/")
        if not sep or not hmac.compare_digest(seg.encode("utf-8", "replace"), ptok.encode("utf-8")):
            self._reply(h, 404, b"not found", close=True)
            return
        cid = ""
        if query:
            m_cid = re.search(r"(?:^|&)cid=([A-Za-z0-9_-]{8,64})(?:&|$)", query)
            if m_cid:
                cid = m_cid.group(1)
        if rest not in ("frame", "stop"):
            self._reply(h, 404, b"not found", close=True)
            return
        # A4: frame / stop ともに有効な cid を必須とする(未指定の差し込み・停止を拒否)
        if not cid:
            self._reply(h, 400, b"missing client id", close=True)
            return
        if rest == "stop":
            try:
                clen = int(h.headers.get("Content-Length") or "0")
                if 0 < clen <= 4096:
                    h.rfile.read(clen)
                    setattr(h, "_vrc_body_read", True)
            except (ValueError, OSError):
                pass
            with self._phone_lock:
                # A1: 固定済み端末と一致しない /stop は必ず 403 で拒否する
                if self._phone_cid and not hmac.compare_digest(self._phone_cid, cid):
                    self._reply(h, 403, b"client locked", close=True)
                    return
            cb = self.on_phone_stop
            if cb and not self.phone_paused:
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    pass
            self._reply(h, 204, b"")
            return
        now = time.monotonic()
        with self._phone_lock:
            # A2: まず端末固定を判定し、別端末は正規端末のレート枠を消費させず即 403 にする
            if self._phone_cid and not hmac.compare_digest(self._phone_cid, cid):
                self._reply(h, 403, b"client locked", close=True)
                return
            # H2: 正規端末に対するレート上限(1 秒あたり 50 フレームまで)
            while self._phone_rl and now - self._phone_rl[0] > 1.0:
                self._phone_rl.popleft()
            if len(self._phone_rl) >= 50:
                self._reply(h, 429, b"too many requests", close=True)
                return
            self._phone_rl.append(now)
        try:
            clen = int(h.headers.get("Content-Length") or "0")
        except ValueError:
            self._reply(h, 400, b"bad length", close=True)
            return
        if clen < 4:
            self._reply(h, 400, b"empty", close=True)
            return
        if clen > phonecam.MAX_FRAME_BYTES:
            self._reply(h, 413, b"frame too large", close=True)
            return
        try:
            body = h.rfile.read(clen)
            setattr(h, "_vrc_body_read", True)
        except OSError:
            return
        if len(body) != clen or not body.startswith(b"\xff\xd8\xff"):
            self._reply(h, 400, b"invalid jpeg", close=True)
            return
        with self._phone_lock:
            if not self._phone_cid:
                self._phone_cid = cid
            elif not hmac.compare_digest(self._phone_cid, cid):
                self._reply(h, 403, b"client locked", close=True)
                return
        if self.phone_paused:
            # A3: 隠す/ブラックアウト中は固定を保ったままフレームを捨てて 204 を返す
            self._reply(h, 204, b"", extra=[("Cache-Control", "no-store")])
            return
        seq = 0
        if query:
            m_seq = re.search(r"(?:^|&)seq=(\d{1,12})(?:&|$)", query)
            if m_seq:
                seq = int(m_seq.group(1))
        cb = self.on_phone_frame
        ok = False
        if cb:
            try:
                ok = bool(cb(body, seq))
            except TypeError:
                ok = bool(cb(body))
        if ok:
            self._reply(h, 204, b"", extra=[("Cache-Control", "no-store")])
        else:
            self._reply(h, 410, b"inactive", extra=[("Cache-Control", "no-store")], close=True)

    def _handle(self, h: BaseHTTPRequestHandler, head: bool) -> None:
        path = h.path
        # スマホカメラページ(GET /<phone_token>/phonecam)は視聴リンク token とは別ルートで認証する
        ptok = self.phone_token
        if ptok:
            pseg, psep, prest = path.split("?", 1)[0][1:].partition("/")
            if psep and hmac.compare_digest(pseg.encode("utf-8", "replace"), ptok.encode("utf-8")):
                if prest == "phonecam":
                    page = phonecam.render_phone_page(ptok)
                    csp = "default-src 'self' 'unsafe-inline'; connect-src 'self'; media-src 'self' blob:"
                    self._reply(h, 200, page, "text/html; charset=utf-8",
                                [("Cache-Control", "no-store"), ("Content-Security-Policy", csp)], head=head)
                else:
                    self._reply(h, 404, b"not found", head=head)
                return
        tok = self.token
        if tok:                                                    # 合言葉つき: 最初の区切りが、合言葉と同じものだけを通す(定数時間で比べる)
            seg, _sep, rest = path[1:].partition("/")
            if not _sep or not hmac.compare_digest(seg.encode("utf-8", "replace"), tok.encode("utf-8")):
                self._reply(h, 404, b"not found", head=head)
                return
            path = "/" + rest
        if not path.startswith(f"/{STREAM_PATH}/"):
            self._reply(h, 404, b"not found", head=head)
            return
        # MediaMTX は index.m3u8 に ?cookieCheck=1 が無いと、クッキーがあっても 302 を返す
        base = path.split("?")[0]
        if base.endswith("index.m3u8"):
            path = base + "?cookieCheck=1"
        hit = self._cache_get(path)
        if hit is not None:
            self._count(path, hit[0], hit[3], head)
            self._reply(h, hit[0], hit[3], hit[1], hit[2], head)
            return
        for _ in range(2):
            cookie = self._cookie or self._new_session()
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=10)
                c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
                r = c.getresponse()
                body = r.read()
                status, ctype = r.status, r.getheader("Content-Type", "application/octet-stream")
                cache = r.getheader("Cache-Control")
                c.close()
            except (OSError, ValueError) as e:               # ValueError: 非 ASCII のパスなど([2-9])
                log.warning("HLS 中継: 配信サーバーへの接続に失敗(%s): %s", path.split("?")[0][:80], e.__class__.__name__)
                self._reply(h, 502, b"upstream error", head=head)
                return
            if status in (401, 302):  # セッション切れ → 取り直して 1 回だけ再試行
                self._cookie = ""
                self._cache_clear()
                continue
            if status == 404:
                self._cookie = ""     # muxer 再作成後に古いセッション Cookie が残らないようにする
                self._cache_clear()   # 作り直した配信で、同じ名前の区間が別の中身になり得る
            extra = [("Cache-Control", cache)] if cache else [("Cache-Control", "no-cache")]
            if self.keep_segments and status == 200 and "mpegurl" in ctype.lower() and body.startswith(b"#EXTM3U"):
                try:
                    if self.allow_aggressive:
                        body = trim_playlist(body.decode("utf-8"), self.keep_segments, allow_aggressive=True).encode("utf-8")
                    else:
                        body = trim_playlist(body.decode("utf-8"), self.keep_segments).encode("utf-8")
                except (UnicodeDecodeError, ValueError):
                    pass                                   # 書き換えられなければ、元のまま
            if status == 200:
                self._cache_put(path, status, ctype, extra, body)
            self._count(path, status, body, head)
            self._reply(h, status, body, ctype, extra, head)
            return
        self._reply(h, 502, b"session error", head=head)

    CACHE_PLAYLIST_SEC = 0.3     # 再生リストは、すぐ変わる。同じ瞬間の要求だけをまとめる
    CACHE_SEGMENT_SEC = 4.0      # 区間は、名前ごとに中身が変わらない(配信の作り直しに備えて、短めに)
    CACHE_MAX = 40

    def _cache_clear(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _count(self, path: str, status: int, body: bytes, head: bool) -> None:
        """診断レポート用: 見る人へ返した量と、区間の要求の数(見る人の数の目安になる)。"""
        if status != 200 or head:
            return
        with self._cache_lock:
            self.sent_bytes += len(body)
            if not path.split("?")[0].endswith(".m3u8"):
                self.seg_reqs += 1

    def _cache_get(self, key: str) -> Optional[tuple[int, str, list[tuple[str, str]], bytes]]:
        now = time.monotonic()
        with self._cache_lock:
            e = self._cache.get(key)
            if e is None or e[0] < now:
                return None
            return e[1], e[2], e[3], e[4]

    def _cache_put(self, key: str, status: int, ctype: str, extra: list[tuple[str, str]], body: bytes) -> None:
        playlist = "mpegurl" in ctype.lower() or key.split("?")[0].endswith(".m3u8")
        now = time.monotonic()
        with self._cache_lock:
            self._cache[key] = (now + (self.CACHE_PLAYLIST_SEC if playlist else self.CACHE_SEGMENT_SEC), status, ctype, extra, body)
            if len(self._cache) > self.CACHE_MAX:
                for k in [k for k, v in self._cache.items() if v[0] < now]:
                    del self._cache[k]
                while len(self._cache) > self.CACHE_MAX:
                    del self._cache[min(self._cache, key=lambda k: self._cache[k][0])]


# --------------------------------------------------------------------------
# 配信の実行管理
# --------------------------------------------------------------------------
class Cancelled(Exception):
    pass


def _ts_av_drift_ms(data: bytes) -> Optional[float]:
    """MPEG-TS(.ts) 先頭データから最初の映像 PES と音声 PES の 90kHz PTS 差(音声 - 映像, ms)を軽量算出する。"""
    v_pts: Optional[int] = None
    a_pts: Optional[int] = None
    n = len(data)
    i = data.find(b"\x47")
    if i < 0:
        return None
    while i + 188 <= n and (v_pts is None or a_pts is None):
        if data[i] != 0x47:
            nxt = data.find(b"\x47", i + 1)
            if nxt < 0:
                break
            i = nxt
            continue
        pusi = (data[i + 1] & 0x40) != 0
        afc = (data[i + 3] >> 4) & 0x03
        if pusi and (afc & 0x01):
            off = i + 4
            if afc & 0x02:
                off += 1 + data[off]
            if off + 14 <= i + 188 and data[off:off + 3] == b"\x00\x00\x01":
                sid = data[off + 3]
                pts_flags = data[off + 7] & 0xC0
                if (pts_flags & 0x80) and off + 14 <= i + 188:
                    b0, b1, b2, b3, b4 = data[off + 9:off + 14]
                    pts = ((b0 & 0x0E) << 29) | (b1 << 22) | ((b2 & 0xFE) << 14) | (b3 << 7) | (b4 >> 1)
                    if 0xE0 <= sid <= 0xEF and v_pts is None:
                        v_pts = pts
                    elif 0xC0 <= sid <= 0xDF and a_pts is None:
                        a_pts = pts
        i += 188
    if v_pts is None or a_pts is None:
        return None
    diff = (a_pts - v_pts) & ((1 << 33) - 1)
    if diff >= (1 << 32):
        diff -= (1 << 33)
    return diff / 90.0


class Streamer:
    """MediaMTX / HLS 中継 / ffmpeg / cloudflared の起動・監視・停止。スレッドセーフ。"""

    def __init__(self, log_fn: Callable[[str], None] = lambda m: None) -> None:
        self._log_fn = log_fn
        self._procs: dict[str, subprocess.Popen] = {}
        self._proxy: Optional[HlsProxy] = None
        self._feeder: Optional[LoopbackFeeder] = None
        self._lock = threading.RLock()
        # M26: settings の「読む → replace → 代入」をまとめて守る。中で、ほかのロックを取らない(順序の問題を作らない)
        self._settings_lock = threading.Lock()
        self._tls = threading.local()      # 各開始スレッドが自分の世代番号を持ち、キャンセル後の再開始と競合しないようにする
        self._cancel = False
        self._gen = 0                      # 配信のたびに増える世代番号(古い監視スレッドを止める)
        self.phase = "idle"                # idle | starting | live | stopping
        self.error = ""
        self.warnings: dict[str, str] = {}
        self.urls: dict[str, str] = {}
        self.stats: dict[str, str] = {}
        self.ports = Ports()
        self.settings: Optional[Settings] = None
        self.started_at = 0.0
        self.tunnel_state = "off"          # off | connecting | ok | failed
        self.audio_mode = "none"           # none | loopback | app | dshow | tone
        self.audio_device = ""
        self.tail: deque[str] = deque(maxlen=40)
        self._out_samples: deque[tuple[float, float]] = deque(maxlen=60)   # (実時間, 出力済みの映像の長さ[秒])
        self._cf_errors: deque[str] = deque(maxlen=20)   # cloudflared のエラーの行(失敗の原因を分ける)
        self.tunnel_fail_kind = ""
        self._exc_log_at: dict[str, float] = {}     # M12: 同じ例外のログは 60 秒に 1 回(原因のログを押し流さない)
        self._blackout_fails = 0
        self._audio_lost_at = -1e9
        self._out_last_val = -1.0          # S3: 出力済みの長さが最後に増えた値と時刻(ffmpeg が生きたまま止まったのを見つける)
        self._out_advanced_at = 0.0
        self._tunnel_restarts = 0
        self._tunnel_started = 0.0
        self._ffmpeg_ctx: Optional[tuple] = None      # 自動で再開するための、起動時の条件(ffmpeg, 設定, エンコーダ, 音声)
        self._audio_lock = threading.RLock()          # 取り込む音の切り替えを、1 つずつにする
        self._wincap: Optional[WindowCapture] = None  # ウィンドウ配信の、取り込み(Windows Graphics Capture)
        self._music_canvas: Optional[music_overlay.MusicCanvas] = None  # 音楽モードの 24fps リアルタイム演出合成器
        self._ff_restart_times: list[float] = []
        self.now_playing = ""              # 音楽モード: いま再生中の曲名("アーティスト - 曲名")
        self.now_title = ""
        self.now_artist = ""
        self.now_status = ""               # Playing / Paused など
        self.music_app = ""                # 音楽モード: 再生元アプリの表示名(Spotify / Brave / Apple Music 等)
        self._music_audio_auto = False     # 音楽モード「自動」で SMTC の再生アプリに音声を自動追従させるか
        self._music_exe = ""               # いま音楽モードが追従している実行ファイル名
        self.cover_ok = False              # ジャケット画像が取れているか
        self.spotify_found = False
        self._av_drift_ms: Optional[float] = None   # 周期チェックで測った映像/音声の時刻差(ms)
        self._av_drift_bad = 0                      # 250ms 以上のズレが連続した回数
        self._av_last_check = 0.0
        self._av_last_resync = 0.0
        self._av_resyncs = 0
        self._resync_busy = False
        self._adaptive_base_kbps = 0       # 自動ビットレート調整: 元の目標 kbps
        self._adaptive_cur_kbps = 0        # 現在の適用 kbps
        self._adaptive_step = 0            # 下げ段階(0=元, 1=一段階低下, 2=二段階低下)
        self._adaptive_bad_since = 0.0
        self._adaptive_good_since = 0.0
        self._adaptive_last_change = 0.0
        self._adaptive_no_drop_until = 0.0    # S4: 元に戻したあと、しばらく下げない(下げる・戻すの繰り返しで、数分ごとに映像が切れないように)
        self._adaptive_busy = False
        self._tunnel_event_seq = 0
        self._tunnel_event_kind = ""       # reconnecting | recovered | failed
        self._tunnel_probe_at = 0.0
        self._tunnel_probe_fails = 0
        self._tunnel_probing = False
        self._tunnel_ok_at = 0.0
        d = paths.instance_dir()
        self._music_file = d / "nowplaying.txt"
        self._artist_file = d / "nowplaying_artist.txt"
        self._cover_file = d / "nowplaying_cover.png"
        self._lyric_file = d / "nowplaying_lyric.txt"
        self._quiet = quiet.QuietLocal(run_proccap, paths.data_dir() / "audio_quiet.json")    # PC では鳴らさない(VRChat の中で聞く)
        self._browser_policy = browserpolicy.BrowserPolicy(paths.data_dir() / "browser_policy.json")  # 隠れたブラウザも描き続ける
        self._policy_seen: set[int] = set()                                    # この配信で、ブラウザかどうかを調べたウィンドウ
        self._policy_ok: dict[str, bool] = {}                                  # この配信で設定を入れたブラウザ → 入れ直したか
        self._lyric_offsets_file = paths.data_dir() / "lyric_offsets.json"    # 曲ごとの、歌詞のタイミングの調整(秒。正 = 遅らせる)
        self._lyric_offsets: Optional[dict[str, float]] = None                 # 初めて使うときに読む
        self._lyric2_file = d / "nowplaying_lyric2.txt"
        self._progress_file = d / "nowplaying_progress.txt"
        self._overlay_file = d / "nowplaying_overlay.png"
        self._music_retry_at = 0.0
        self._lyrics_feed = LyricsFeed()
        self.now_lyric = ""
        self._media_watcher: Optional[MediaWatcher] = None
        self._tunnel_candidate = ""        # cloudflared が出力したリンク(まだ公開しない)
        self._tunnel_base = ""             # 同じ、https://xxxx.trycloudflare.com の部分
        self._tunnel_seq = 0               # トンネルを作る(作り直す)たびに増える
        self._world: Optional[vrcworld.WorldWatcher] = None     # VRChat のワールド移動の見張り
        self._world_dir: Optional[Path] = None                  # ログのフォルダ(テスト用。なければ、いつもの場所)
        self._world_lock = threading.Lock()
        self._world_at = 0.0                                    # 最後にワールドが変わった時刻(epoch)
        self._world_count = 0
        self._cpu_last: dict = {}          # pid -> (CPU 秒)。配信用のプロセスが使った CPU の割合を出すため
        self._cpu_at = 0.0
        self._cpu_pct: Optional[float] = None
        self._sysload: Optional[report.SystemLoad] = None   # 診断レポート用(PC 全体の CPU・GPU)。最初の配信で作る
        self._perf_acc: Optional[dict] = None
        self._perf_sample_at = 0.0
        self._perf_last: Optional[dict] = None             # 最新の 30 秒の、見る人の数と上り(画面の「映像の状態」に出す)
        self._perf_lock = threading.Lock()                # 監視のループと、「カクついた」の両方から呼ばれる
        self._link_token = ""              # 視聴リンクの合言葉(配信ごとに作る。空なら、合言葉なし)
        self._phone_token = ""             # スマホカメラ(QR)用の独立トークン(視聴リンクとは別)
        self._link_lock = threading.Lock()
        self._tunnel_publishing = False
        self._pub_pass = ""                # 配信(publish)のパスワード(配信のたびに作る。ログには出さない)
        self.rtsp_state = "off"            # Pinggy: off / connecting / ok / failed
        self._rt_started = 0.0             # この接続を始めた時刻
        self._rt_expires = 0.0             # この接続が切れる時刻(リンクを受け取ったとき、60 分後)
        self._rt_fails = 0                 # 続けての失敗
        self._rt_changes = 0               # リンクが変わった回数(画面が、新しいリンクを知らせる・コピーするために見る)
        self._rt_gen = 0                   # 接続ごとの番号(古い接続の出力を、無視するため)
        self._rt_life = pinggy.LIFETIME_SEC
        self._rt_publishing = False
        self._rt_published_once = False
        self._rt_retry_at = 0.0
        self._rt_ok_at = 0.0
        self.topaz_state = "off"           # TopazChat: off / connecting / ok / failed
        self._topaz_auto = False           # 外部公開のリンクが出ないので、代わりに TopazChat を使っている(設定は変えない)
        self._topaz_auto_key = ""          # そのときの配信キー(設定にキーがなければ、この配信だけの使い捨て)
        self._tunnel_down_since = 0.0
        self._rec = relay.Relay("録画", self._spawn_recorder, wanted=self._rec_wanted, log=self._log)   # 録画・リプレイの ffmpeg の見守り
        self._rec_file = ""                # いま録画しているファイル名(画面に出す)
        self._muted = False                # ホットキー・画面のボタンの「ミュート」で、音を無音にしている
        self._mute_prev = ""
        self._hidden = False               # 「映像を隠す」(ウィンドウ配信): 待機の画像(なければ黒)を映している
        self._hidden_hwnd = 0
        self._rec_parts = 0                # 録画が途中で切れて、続きを新しいファイルにした回数
        self._rec_started_at = 0.0
        self._replay_dir: Optional[Path] = None
        self._replay_busy = False
        self._replay_saved = 0             # リプレイを保存した回数(画面が、新しく保存されたのを知るため)
        self._replay_last = ""
        self._replay_error = ""
        self._follower: Optional[follow.Follower] = None   # ウィンドウの自動追従
        self._follow_info: Optional[dict] = None           # 画面に出す、いま映しているウィンドウ
        self._live_monitor: Optional[int] = None           # いま映している画面(ディスプレイ)の番号。ウィンドウを映しているときは、None
        self._live_monitor_dim = (0, 0)
        self._home_monitor_dim = (0, 0)
        self._home_monitor: Optional[int] = None           # 「画面」で始めたとき、その画面(映すウィンドウが閉じたら、ここに戻る)
        self._blackout_on = False                          # 見せたくないウィンドウの、自動ブラックアウト(配信中にも、変えられる)
        self._blackout_rules: list = []
        self._auto_hidden = False                          # 自動で隠している(自分で隠したときは、False)
        self._blackout_seen = 0.0                          # 最後に、見せたくないウィンドウを見た時刻
        self._blackout_label = ""
        self._hide_lock = threading.RLock()                # 「戻す」を、同時に 2 つ、走らせない
        self._pip_title = ""                               # ピクチャ・イン・ピクチャで重ねているウィンドウの名前(画面に出す)
        self._manual_hide = False                          # 自分で押して、隠した(自動では、戻さない)
        self._hide_epoch = 0                               # 「隠す」を、した回数(戻している最中に、重なったことを、知るため)
        self._blackout_all = False                         # 隠したとき、画面全体を見ていたか(True)・映していたウィンドウだけか(False)
        self._follow_lock = threading.RLock()              # 追従の見守り(0.7 秒ごと)と、画面からの「ウィンドウを変える」が、重ならないように
        self._follow_audio_auto = False                    # 音声が「自動」(ウィンドウのアプリ)のとき、追従に合わせて、音も切り替える
        self._follow_exe = ""
        self._cap_restarts: list[float] = []
        self._blocked: dict[int, float] = {}               # 取り込めなかったウィンドウ(しばらく、候補から外す)
        self._resize_since = 0.0
        self._follow_block_msg = ""
        self._fallback_hwnd = 0
        self._tp_gen = 0
        self._tp_started = self._tp_ok_at = self._tp_retry_at = 0.0
        self._tp_fails = 0
        self._tp_tail: deque[str] = deque(maxlen=6)
        self._rt_tail: deque[str] = deque(maxlen=6)

    # -- ログ --
    def _log(self, msg: str) -> None:
        log.info(msg)
        try:
            self._log_fn(msg)
        except Exception:
            pass

    @property
    def running(self) -> bool:
        return self.phase in ("starting", "live")

    def _follow_view(self) -> Optional[dict]:
        info, fol, wc = self._follow_info, self._follower, self._wincap          # 停止と重なっても、途中で None にならないよう、先に取り出す
        if not info:
            return None
        return {**info, "pinned": bool(fol is not None and fol.pinned),
                "hwnd": int(wc.hwnd) if wc is not None else 0, "monitor": self._live_monitor,
                "auto_ok": bool(fol is not None and fol.rules)}                 # 「自動の追従に戻す」が、できるか(ルールがなければ、戻せない)

    def snapshot(self) -> dict:
        """UI 向けの現在の状態。"""
        with self._lock:
            fd = self._feeder
            level = fd.level_db if fd else None
            app_state = getattr(fd, "state", "") if fd else ""
            mix = fd.mix_snapshot() if isinstance(fd, MixFeeder) else None
            return {
                "phase": self.phase,
                "error": self.error,
                "warnings": ({**self.warnings, "mix_new": "配信の途中で音を出し始めたアプリをミュートにしました: " + "、".join(fd.late_muted)
                              + "。流すときは、ミキサーでミュートを外してください。"}
                             if isinstance(fd, MixFeeder) and fd.late_muted else dict(self.warnings)),
                "urls": dict(self.urls),
                "elapsed": int(time.time() - self.started_at) if self.phase == "live" and self.started_at else 0,
                "fps": self.stats.get("fps", ""),
                "speed": self.stats.get("speed", ""),
                "tunnel": self.tunnel_state,
                "topaz": {"state": self.topaz_state, "auto": self._topaz_auto},
                "follow": self._follow_view(),
                "video": self._video_stats(),
                "rec": self._rec_view(),
                "muted": self._muted,
                "hidden": self._hidden,
                "blackout": self._blackout_view(),
                "link_protected": bool(self._link_token),
                "world": self._world_view(),
                "perf": self._perf_view(),
                "pip": self._pip_view(),
                "phonecam": self._phonecam_view(),
                "can_hide": self._wincap is not None,                           # 「映像を隠す」が、使えるか(追従なしのウィンドウ配信でも、使える)
                "av_sync": {"drift_ms": self._av_drift_ms, "resyncs": self._av_resyncs, "busy": self._resync_busy},
                "adaptive": {"on": bool(self.settings and self.settings.adaptive_bitrate and self.settings.source not in ("music", "test")),
                             "base_kbps": self._adaptive_base_kbps, "current_kbps": self._adaptive_cur_kbps, "step": self._adaptive_step},
                "auto_quality": self._auto_view(),
                "perf_last": self._perf_last if self.phase == "live" else None,
                "tunnel_event": {"seq": self._tunnel_event_seq, "kind": self._tunnel_event_kind},
                "rtsp_tunnel": {"state": self.rtsp_state, "changes": self._rt_changes,
                                "expires_in": max(0, int(self._rt_expires - time.time())) if self._rt_expires else 0},
                "quiet": self.quiet_view(),
                "audio": {"mode": self.audio_mode, "device": self.audio_device, "level_db": level, "app_state": app_state,
                          "mix": mix, "audio_setting": self.settings.audio_device if self.settings else ""},
                "music": {"track": self.now_playing, "spotify": self.spotify_found, "title": self.now_title,
                          "artist": self.now_artist, "status": self.now_status, "cover": self.cover_ok,
                          "app": self.music_app,
                          "lyrics": self._lyrics_feed.status if (self.settings is None or self.settings.lyrics) else "off",
                          "lyric": self.now_lyric,
                          "lyric_offset": self.lyric_offset(self.now_artist, self.now_title) if self.now_title else 0.0},
            }

    def _video_stats(self) -> dict:
        """映像の状態(OBS の「統計」に相当): fps・エンコード速度・欠けたフレーム・重複したフレーム。"""
        def num(k):
            try:
                return int(float(self.stats.get(k, "0")))
            except (ValueError, TypeError, OverflowError):
                return 0
        try:
            now = self._instant_speed()
        except Exception:  # noqa: BLE001
            now = None
        return {"fps": self.stats.get("fps", ""), "speed": self.stats.get("speed", ""), "drop": num("drop_frames"), "dup": num("dup_frames"),
                "speed_now": None if now is None else round(float(now), 2)}

    def dismiss(self, key: str) -> None:
        with self._lock:
            self.warnings.pop(key, None)

    # -- 子プロセス --
    def _pump(self, name: str, stream, handler: Optional[Callable[[str], None]] = None) -> None:
        def run() -> None:
            try:
                for line in stream:
                    line = line.rstrip()
                    if not line:
                        continue
                    if handler:
                        handler(line)
                    else:
                        log.debug("[%s] %s", name, line)
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

    def _popen(self, name: str, args: list[str], stdin_pipe: bool = False, env: Optional[dict] = None, cwd: Optional[str] = None) -> subprocess.Popen:
        tls = getattr(self, "_tls", None)
        my_gen = getattr(tls, "gen", None) if tls is not None else None
        if my_gen is not None and (self._cancel or my_gen != self._gen):
            raise Cancelled()
        old = self._procs.pop(name, None)
        if old is not None and old.poll() is None:
            try:
                old.kill()
                old.wait(timeout=2)
            except Exception:
                pass
            _close_pipes(old)
        p = subprocess.Popen(
            args, stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
            text=True, encoding="utf-8", errors="replace", creationflags=spawn_flags())
        _JOB.add(p)
        self._procs[name] = p
        return p

    def _check_cancel(self) -> None:
        tls = getattr(self, "_tls", None)
        my_gen = getattr(tls, "gen", None) if tls is not None else None
        if self._cancel or (my_gen is not None and my_gen != self._gen):
            raise Cancelled()

    # -- 開始 --
    def start(self, settings: Settings) -> None:
        with self._lock:
            if self.phase != "idle":
                raise RuntimeError("すでに配信中、または準備中です")
            self.phase = "starting"
            self._cancel = False
            self._gen += 1
            gen = self._gen
            self.error = ""
            self.warnings = {}
            self._policy_seen = set()
            self._policy_ok = {}
            if getattr(self, "_browser_policy", None) is not None:
                self._browser_policy.declined = False         # 前の配信で断られても、この配信では、もう一度聞く
            self.urls = {}
            self.stats = {}
            self.tail.clear()
            self._out_samples.clear()
            self.started_at = 0.0
            self.tunnel_state = "off"
            self.audio_mode, self.audio_device = "none", ""
            self._tunnel_restarts = 0
            self._ffmpeg_ctx = None
            self._ff_restart_times = []
            self._link_token = ""
            self._phone_token = ""
            self._pub_pass = secrets.token_hex(16)
            self.rtsp_state = "off"
            self._rt_started = self._rt_expires = self._rt_retry_at = 0.0
            self._rt_fails = self._rt_changes = 0
            self._rt_published_once = self._rt_publishing = False
            self._rt_tail.clear()
            self.topaz_state = "off"
            self._tp_started = self._tp_ok_at = self._tp_retry_at = 0.0
            self._tp_fails = 0
            self._topaz_auto, self._topaz_auto_key, self._tunnel_down_since = False, "", 0.0
            self._tp_tail.clear()
            self._rec.reset()
            self._muted, self._mute_prev, self._hidden, self._hidden_hwnd = False, "", False, 0
            self._auto_hidden, self._blackout_seen, self._blackout_label, self._blackout_all = False, 0.0, "", False
            self._manual_hide = False
            self._rec_file, self._rec_parts, self._rec_started_at = "", 0, 0.0
            self._replay_busy, self._replay_saved, self._replay_last, self._replay_error = False, 0, "", ""
            self._follower = None
            self._follow_info = None
            self._live_monitor, self._live_monitor_dim, self._home_monitor, self._home_monitor_dim = None, (0, 0), None, (0, 0)
            self._follow_audio_auto = False
            self._follow_exe = ""
            self._cap_restarts = []
            self._blocked = {}
            self._resize_since = 0.0
            self._follow_block_msg = ""
            self._fallback_hwnd = 0
            self._av_drift_ms = None
            self._av_drift_bad = 0
            self._av_last_check = time.monotonic()
            self._av_last_resync = 0.0
            self._av_resyncs = 0
            self._resync_busy = False
        self._tls.gen = gen
        self._tls.owned = []
        try:
            self._start(settings)
        except Cancelled:
            if self._gen == gen:
                self._teardown()
                with self._lock:
                    if self._gen == gen:
                        self.phase = "idle"
            else:
                self._cleanup_owned()
        except Exception as e:  # noqa: BLE001
            if self._gen != gen:
                self._cleanup_owned()
                return
            log.exception("配信の開始に失敗")
            self.error = str(e)
            self._teardown()
            with self._lock:
                if self._gen == gen:
                    self.phase = "idle"
            raise
        else:
            with self._lock:
                if self.phase == "starting" and self._gen == gen:
                    self.phase = "live"
                    self.started_at = time.time()
            if self._gen == gen:
                threading.Thread(target=self._watch, args=(gen,), daemon=True).start()
                self._quiet.start(lambda: self.settings.quiet_local if self.settings else "off", self._quiet_target,
                                  lambda: self.settings.quiet_device if self.settings else "")
            else:
                self._cleanup_owned()
        finally:
            self._tls.gen = None
            self._tls.owned = None

    def _track_owned(self, fn: Callable[[], None]) -> None:
        """現在の開始スレッドが確保した資源の後始末関数を登録する(キャンセル時の取り残し防止)。"""
        owned = getattr(self._tls, "owned", None)
        if isinstance(owned, list):
            owned.append(fn)

    def _cleanup_owned(self) -> None:
        """世代が進んだ(キャンセル済みの)開始スレッドが、自分で起動した資源だけを確実に解放する。"""
        owned = getattr(self._tls, "owned", None)
        if not isinstance(owned, list):
            return
        for fn in reversed(owned):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        owned.clear()

    def _cur_hwnd(self, s: Settings) -> int:
        """いま映している(取り込んでいる)ウィンドウ。切り替えたあとは、始めに選んだものではなく、こちら。"""
        wc = self._wincap
        return int(wc.hwnd) if (wc is not None and wc.hwnd) else int(s.window_hwnd or 0)

    def _resolve_audio(self, s: Settings, ffmpeg: str) -> tuple[Settings, Optional[dict]]:
        """音声ソースを確定する。失敗しても配信は止めず、音声なしで続ける(警告のみ)。"""
        dev = s.audio_device
        if dev == SILENCE_AUDIO:
            dev = ""
        if s.source == "test" and dev:
            # テスト映像のときは、音も「ピッ」というテスト音にする(音声の有無は「なし」で選べる)
            self.audio_mode, self.audio_device = "tone", "テスト音(1 秒ごとに「ピッ」)"
            self._log("音声: テスト音")
            return replace(s, audio_device=TONE_AUDIO), None
        if dev == AUTO_AUDIO and s.source == "phone":
            # スマホカメラ単体配信の「自動」は PC 側のゲーム音や通話を誤送信しないよう既定で無音(必要なら「音声」で選べる)
            self.audio_mode, self.audio_device = "none", ""
            self._log("音声: なし(スマホカメラ配信)")
            return replace(s, audio_device=SILENCE_AUDIO), {**S32_INFO, "silence": True}
        if dev == AUTO_AUDIO and s.source == "monitor" and app_audio_supported():
            # 画面の「自動」: 起動中のアプリを、アプリごとに混ぜる(音量・ミュートを変えられる)。VRChat の音は、既定でミュート
            self.audio_mode, self.audio_device = "mix", "アプリごとの音(ミキサー)"
            self._log("音声: アプリごとの音(ミキサー)")
            return (replace(s, audio_device=MIX_AUDIO), {**S32_INFO, "mix": True, "gains": dict(s.mix)})
        if dev == AUTO_AUDIO and s.source == "music" and app_audio_supported():
            # 音楽モードの「自動」: SMTC で再生中のプレイヤー(Spotify / YouTube Music(ブラウザ) / Apple Music 等)の音だけを取り込む
            exe = SPOTIFY_EXE
            if s.music_source in ("auto", "any"):
                self._music_audio_auto = True
                info = self._media_watcher.latest() if self._media_watcher else None
                cand = smtc_app_to_exe(str(info.get("app", ""))) if (info and info.get("found")) else ""
                if cand:
                    exe = cand
            else:
                self._music_audio_auto = False
            self._music_exe = exe.lower()
            dev = APP_PREFIX + exe
        if dev == AUTO_AUDIO and s.source == "window" and s.window_follow and app_audio_supported():
            self._follow_audio_auto = True                     # 追従で、映すウィンドウが替わったら、音も、そのアプリに切り替える
            if self._follow_exe and self._follow_exe not in NOT_AUDIO_APPS:
                self.audio_mode, self.audio_device = "app", app_label(self._follow_exe)          # いま追従しているアプリ(画面に切り替えている間・映像を隠している間も)
                return (replace(s, audio_device=APP_PREFIX + self._follow_exe), {**S32_INFO, "app": self._follow_exe})
            if not (self._cur_hwnd(s) and window_exists(self._cur_hwnd(s))):
                # まだウィンドウがない: PC 全体の音(関係ない音)は、流さない。無音で待ち、ウィンドウが見つかったら、そのアプリの音にする
                self.audio_mode, self.audio_device = "none", ""
                self._log("音声: ウィンドウが見つかるまで、無音で待ちます")
                return replace(s, audio_device=SILENCE_AUDIO), {**S32_INFO, "silence": True}
        if dev == AUTO_AUDIO and s.source == "window" and app_audio_supported() and self._cur_hwnd(s):
            pid, exe = window_process(self._cur_hwnd(s))
            if pid and exe and exe.lower() not in NOT_AUDIO_APPS:
                self._follow_exe = exe.lower()
                self.audio_mode, self.audio_device = "app", app_label(exe)
                self._log(f"音声: {self.audio_device}(ウィンドウのアプリ・pid {pid})")
                return (replace(s, audio_device=APP_PREFIX + exe), {**S32_INFO, "app": exe, "pid": pid})
            # PC 全体の音にすると、通話や通知音まで乗る。既定でミュートの一覧が効くミキサーにする
            self._log(f"音声: このウィンドウのアプリ({exe or '不明'})の音だけを取り込めないため、アプリごとの音(ミキサー)にします")
            self.warnings["audio"] = "このウィンドウのアプリの音だけを取り込めないため、アプリごとの音(ミキサー)にしました。通話アプリなどは、既定でミュートです。"
            self.audio_mode, self.audio_device = "mix", "アプリごとの音(ミキサー)"
            return (replace(s, audio_device=MIX_AUDIO), {**S32_INFO, "mix": True, "gains": dict(s.mix)})
        if dev.startswith(APP_PREFIX):
            if not app_audio_supported():
                self.warnings["audio"] = "この Windows では、アプリ単位の音を取り込めません(Windows 10 2004 以降が必要)。PC 全体の音に切り替えます。"
                dev = AUTO_AUDIO
            else:
                exe = dev[len(APP_PREFIX):]
                label = app_label(exe)
                self.audio_mode, self.audio_device = "app", label
                self._log(f"音声: {label}")
                return replace(s, audio_device=dev), {**S32_INFO, "app": exe}
        if dev == AUTO_AUDIO:
            self._log("音声デバイスを検出中…")
            dev, levels = detect_audio(ffmpeg)
            if levels:
                self._log("  音量: " + ", ".join(f"{d}={'-' if v is None else f'{v:.0f}dB'}" for d, v in levels.items()))
            if not dev:
                self.warnings["audio"] = "PC の音を取り込めるデバイスが見つからないため、音声なしで配信します。"
        s = replace(s, audio_device=dev)
        loop_info = None
        if dev.startswith(LOOPBACK_PREFIX):
            name = dev[len(LOOPBACK_PREFIX):]
            loop_info = _loopback_info(name)
            if not loop_info:
                self.warnings["audio"] = "選んだ出力デバイスの音を取り込めないため、音声なしで配信します。"
                s = replace(s, audio_device="")
            else:
                self.audio_mode, self.audio_device = "loopback", name.replace(" [Loopback]", "")
                self._log(f"音声: PC の出力音({self.audio_device})")
        elif dev:
            self.audio_mode, self.audio_device = "dshow", dev
            self._log(f"音声: {dev}")
        elif s.source != "test":
            # 音声「なし」: 無音のトラックを流す(配信中に、あとから、取り込む音を選べるように)
            self.audio_mode, self.audio_device = "none", ""
            return replace(s, audio_device=SILENCE_AUDIO), {**S32_INFO, "silence": True}
        return s, loop_info

    # -- 音楽モード: 曲名・アーティスト・ジャケットの表示 --
    @staticmethod
    def _replace_file(tmp: Path, dst: Path) -> None:
        """ffmpeg が読んでいる最中でも、途中の状態を読まれないよう、一度に差し替える(読まれている間は少し待って再試行)。"""
        for _ in range(40):
            try:
                os.replace(tmp, dst)
                return
            except PermissionError:
                time.sleep(0.05)
        raise OSError(f"{dst.name} を差し替えられません")

    def _write_music_text(self, title: str, artist: str = "") -> None:
        for text, dst in ((title, self._music_file), (artist, self._artist_file)):
            tmp = dst.with_suffix(".tmp")
            tmp.write_text(truncate_title(text, 44 if dst is self._music_file else 56) or " ", encoding="utf-8")
            self._replace_file(tmp, dst)

    def _write_lyric_text(self, cur: str, nxt: str) -> None:
        for text, dst, width in ((cur, self._lyric_file, 56), (nxt, self._lyric2_file, 76)):
            tmp = dst.with_suffix(".tmp")
            tmp.write_text(truncate_title(text, width) or " ", encoding="utf-8")
            self._replace_file(tmp, dst)

    def _write_progress_text(self, text: str) -> None:
        tmp = self._progress_file.with_suffix(".tmp")
        tmp.write_text(text or " ", encoding="utf-8")
        self._replace_file(tmp, self._progress_file)

    def _write_overlay(self, title: str, artist: str = "", lyric1: str = "", lyric2: str = "",
                       pos: Optional[float] = None, end: float = 0.0, app_label: str = "") -> None:
        s = self.settings
        png = music_overlay.render_overlay_png(
            title=title, artist=artist, lyric1=lyric1, lyric2=lyric2,
            pos=pos, end=end,
            show_progress=bool(s is None or s.music_progress),
            show_lyrics=bool(s is None or s.lyrics),
            lyric_style=(s.lyric_style if s else "standard"),
            blur_bg=bool(s is None or s.music_blur_bg),
            visualizer=bool(s is None or s.music_visualizer),
            app_label=app_label,
        )
        tmp = self._overlay_file.with_suffix(".tmp.png")
        tmp.write_bytes(png)
        self._replace_file(tmp, self._overlay_file)

    def _audio_beat(self) -> tuple[float, float, list[float]]:
        """現在の音声フィーダーから (beat_pulse, bass_level, bars) を取得する(ミュート/無音時は 0)。"""
        f = self._feeder
        if self._muted or f is None or not hasattr(f, "beat"):
            return 0.0, 0.0, [0.0] * 16
        return f.beat.snapshot()

    def _install_cover(self, src: Optional[Path]) -> None:
        """映像に使うジャケット画像を差し替える。無いときは、無地の画像にする。"""
        tmp = self._cover_file.with_suffix(".tmp.png")
        ok = src is not None and normalize_cover(src, tmp, find_ffmpeg())
        if not ok:
            tmp.write_bytes(make_placeholder_png())
        self._replace_file(tmp, self._cover_file)
        self.cover_ok = ok
        mc = self._music_canvas
        if mc is not None:
            try:
                mc.update_cover(self._cover_file if ok else None)
            except Exception:  # noqa: BLE001
                log.debug("MusicCanvas ジャケット更新失敗", exc_info=True)

    def _update_lyrics(self, info: Optional[dict], last: Optional[tuple[str, str]]) -> Optional[tuple[str, str]]:
        """歌詞の「いまの行・次の行」を、再生位置に合わせて、ファイルに書く。変わったときだけ書く。"""
        feed = self._lyrics_feed
        lines: tuple[str, str] = ("", "")
        if self.settings is not None and not self.settings.lyrics:
            feed.reset()
        elif info and info.get("found") and info.get("title") and info.get("artist"):
            key = f"{info.get('app')}|{info.get('title')}|{info.get('artist')}|{info.get('album')}"
            feed.request(key, str(info["artist"]), str(info["title"]), str(info.get("album", "")), float(info.get("end") or 0))
            lyr = feed.lyrics
            pos = estimate_position(info, time.time())
            if lyr and lyr.synced and pos is not None:
                lines = lyric_at(lyr.lines, pos - self.lyric_offset(str(info["artist"]), str(info["title"])))
        else:
            feed.reset()
        self.now_lyric = lines[0]
        if lines != last:
            try:
                self._write_lyric_text(*lines)
            except OSError:
                log.exception("歌詞のファイルを書けません")
                return last
        return lines

    def _offsets(self) -> dict[str, float]:
        if self._lyric_offsets is None:
            offs: dict[str, float] = {}
            try:
                d = json.loads(self._lyric_offsets_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            for k, v in (d.items() if isinstance(d, dict) else ()):
                if isinstance(k, str) and isinstance(v, (int, float)) and math.isfinite(v):
                    offs[k] = max(-LYRIC_OFFSET_MAX, min(LYRIC_OFFSET_MAX, float(v)))
            self._lyric_offsets = offs
        return self._lyric_offsets

    def lyric_offset(self, artist: str, title: str) -> float:
        return self._offsets().get(f"{artist}|{title}", 0.0)

    def nudge_lyrics(self, delta: float) -> tuple[bool, str]:
        """いまの曲の歌詞を、delta 秒、遅らせる(負なら、早める)。曲ごとに覚えて、次に流れたときも使う。"""
        if self._lyrics_feed.status != "synced" or not self.now_title:
            return False, "時刻つきの歌詞が出ている曲で、使えます"
        offs = self._offsets()
        key = f"{self.now_artist}|{self.now_title}"
        v = round(max(-LYRIC_OFFSET_MAX, min(LYRIC_OFFSET_MAX, offs.pop(key, 0.0) + delta)), 2)
        if v:
            offs[key] = v                                  # 最後に直した曲を、後ろへ(古いものから消す)
        while len(offs) > LYRIC_OFFSETS_KEEP:
            offs.pop(next(iter(offs)))
        try:
            tmp = self._lyric_offsets_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(offs, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._lyric_offsets_file)
        except OSError:
            log.exception("歌詞のタイミングを保存できません")
        if not v:
            return True, "この曲の歌詞のタイミングを、元に戻しました"
        return True, f"この曲の歌詞を {abs(v):.1f} 秒{'遅らせて' if v > 0 else '早めて'}います"

    def _music_guard(self, gen: int) -> None:
        """音楽の表示を更新し続ける。思わぬ例外で止まると、曲名・歌詞が固まったままになるので、受け止めて、続ける。"""
        while self._gen == gen and self.phase in ("starting", "live"):
            try:
                self._music_loop(gen)
                return
            except Exception:  # noqa: BLE001
                self._throttled_exception("music", "音楽の表示の更新で例外(続けます)")
                time.sleep(1.0)

    def _music_loop(self, gen: int) -> None:
        last_text: Optional[tuple[str, str]] = None
        last_cover: Optional[str] = None
        last_lyrics: Optional[tuple[str, str]] = None
        last_prog: Optional[str] = None
        last_ov_key: Optional[tuple] = None
        w = self._media_watcher
        w_started = time.monotonic()
        w_last_restart = 0.0
        w_restarts = 0
        files = (self._music_file, self._artist_file, self._cover_file, self._lyric_file, self._lyric2_file, self._progress_file, self._overlay_file)
        while self._gen == gen and self.phase in ("starting", "live"):
            if not all(x.exists() for x in files):
                # ウイルス対策ソフトや掃除ツールに、表示用のファイルを消されたら、すぐに書き直す(ffmpeg が読めずに止まるのを防ぐ)
                try:
                    self._music_file.parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                last_text = last_cover = last_lyrics = last_prog = last_ov_key = None
                log.warning("表示用のファイルが消えたため、書き直します")
            info = w.latest() if w else None
            if info is not None:
                w_restarts = 0
            # M6 + A8: SMTC 監視プロセスが固まった・終了した場合は指数バックオフ付きで最大 3 回まで再起動する
            now_m = time.monotonic()
            cooldown = 30.0 * (2 ** min(w_restarts, 3))
            if w is not None and info is None and w_restarts < 3 and (now_m - w_started) > 15.0 and (now_m - w_last_restart) > cooldown:
                if w.latest(max_age=12.0) is None:
                    w_restarts += 1
                    log.warning("メディア情報の監視が応答しないため、再起動します (%d/3)", w_restarts)
                    try:
                        w.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    prefer = self.settings.music_source if self.settings else "auto"
                    nw = MediaWatcher(paths.instance_dir(), prefer=prefer)
                    nw.start()
                    self._media_watcher = w = nw
                    w_started = w_last_restart = now_m
            app_id = ""
            if info and info.get("found") and info.get("title"):
                # Windows のメディア情報(SMTC): 曲名・アーティスト・ジャケットが取れる。一時停止中でも直前の曲が分かる
                title, artist = str(info["title"]), str(info.get("artist", ""))
                found, status = True, str(info.get("status", ""))
                cover_key = str(info.get("cover_key", ""))
                app_id = str(info.get("app", ""))
                self.music_app = smtc_app_label(app_id)
            else:
                # 代わりに、Spotify のウィンドウのタイトルから(再生中だけ「アーティスト - 曲名」)
                found, track = current_track()
                title, artist, status, cover_key = track, "", ("Playing" if track else ""), ""
                self.music_app = "Spotify" if found else ""
            # 音楽モード「自動」: Spotify 以外のプレイヤー(YouTube Music 等)が再生開始したら音声取り込みも自動で切り替える
            if (self._music_audio_auto and self.phase == "live" and not self._muted and app_id
                    and status == "Playing" and app_audio_supported() and time.monotonic() >= self._music_retry_at):
                new_exe = smtc_app_to_exe(app_id)
                if new_exe and new_exe.lower() != self._music_exe and new_exe.lower() not in NOT_AUDIO_APPS:
                    ok, _ = self.change_audio(APP_PREFIX + new_exe, _from_follow=True)
                    if ok:
                        self._music_exe = new_exe.lower()
                        with self._audio_lock:
                            if self.settings is not None and self._music_audio_auto:
                                self._set_settings(audio_device=AUTO_AUDIO)
                    else:
                        self._music_retry_at = time.monotonic() + 5.0
            self.spotify_found = found
            self.now_title, self.now_artist, self.now_status = title, artist, status
            self.now_playing = f"{artist} - {title}" if (artist and title) else title
            pos_val: Optional[float] = None
            end_val = 0.0
            if info and info.get("found") and info.get("title"):
                pos_val = estimate_position(info, time.time())
                end_val = float(info.get("end") or 0)
            last_lyrics = self._update_lyrics(info if (info and info.get("found") and info.get("title")) else None, last_lyrics)
            cur_l1, cur_l2 = last_lyrics or ("", "")
            try:
                shown = (title or ("音楽を再生してください" if not found else "一時停止中"), artist)
                if shown != last_text:
                    self._write_music_text(*shown)
                    last_text = shown
                    if title:
                        src_tag = f" [{self.music_app}]" if self.music_app else ""
                        self._log(f"曲が変わりました{src_tag}")          # 曲名はログに残さない(画面の「再生中」には出る)
                        log.debug("曲: %s", self.now_playing)
                prog = ""
                if (self.settings is None or self.settings.music_progress) and pos_val is not None and end_val > 1.0:
                    prog = format_music_progress(pos_val, end_val)
                if prog != last_prog:
                    self._write_progress_text(prog)
                    last_prog = prog
                show_p = bool(self.settings is None or self.settings.music_progress)
                pos_bucket = int(pos_val) if (show_p and pos_val is not None and end_val > 1.0) else -1
                end_bucket = int(end_val) if (show_p and end_val > 1.0) else 0
                ov_key = (shown[0], shown[1], cur_l1, cur_l2, pos_bucket, end_bucket, self.music_app)
                if ov_key != last_ov_key:
                    mc = self._music_canvas
                    if mc is not None:
                        mc.update_state(
                            title=shown[0], artist=shown[1], lyric1=cur_l1, lyric2=cur_l2,
                            pos=(pos_val if pos_bucket >= 0 else None), end=end_val,
                            app_label=self.music_app,
                            track_key=(f"{title}|{artist}" if title else ""),
                        )
                    else:
                        self._write_overlay(
                            shown[0], shown[1], cur_l1, cur_l2,
                            pos=(pos_val if pos_bucket >= 0 else None), end=end_val,
                            app_label=self.music_app,
                        )
                    last_ov_key = ov_key
                if cover_key != last_cover:
                    self._install_cover(w.cover_path if (w and cover_key) else None)
                    last_cover = cover_key
            except OSError:
                log.exception("曲名・ジャケットのファイルを書けません")
            time.sleep(0.25)   # 歌詞を、歌い出しに合わせて切り替えるため、細かく見る

    def _spawn_ffmpeg(self, ffmpeg: str, s: Settings, encoder: str, loop_info: Optional[dict]) -> subprocess.Popen:
        if self._wincap is not None:
            cap = {"port": self._wincap.port, "w": self._wincap.w, "h": self._wincap.h}
        elif s.source == "music" and self._music_canvas is not None:
            cap = {
                "port": self._music_canvas.port,
                "w": self._music_canvas.w,
                "h": self._music_canvas.h,
                "pix_fmt": "bgra",
                "fps": self._music_canvas.fps,
            }
        else:
            cap = None
        args = build_ffmpeg_args(ffmpeg, s, encoder, self.ports, loop_info,
                                 {"title": str(self._music_file), "artist": str(self._artist_file),
                                  "cover": str(self._cover_file),
                                  "overlay": str(self._overlay_file),
                                  "progress": str(self._progress_file),
                                  "lyric": str(self._lyric_file) if (self.settings is None or self.settings.lyrics) else "",
                                  "lyric2": str(self._lyric2_file) if (self.settings is None or self.settings.lyrics) else ""},
                                 cap, self._pub_pass)
        self._log(f"エンコーダ: {encoder}")
        log.info("ffmpeg: %s", scrub_secret(" ".join(f'"{x}"' if " " in x else x for x in args[1:]), self._pub_pass))
        self.tail.clear()
        self._out_last_val = -1.0
        self._out_advanced_at = time.time() + FFMPEG_STARTUP_GRACE_SEC     # 起動直後は、最初の出力まで待つ
        f = self._popen("ffmpeg", args, stdin_pipe=True)
        self._pump("ffmpeg", f.stdout, self._on_progress)
        self._pump("ffmpeg", f.stderr, lambda line: self._on_ffmpeg_line(line))
        if loop_info:
            feeder = make_feeder(loop_info, f.stdin.buffer, gate=self._audio_hidden)
            feeder.start()
            self._track_owned(feeder.stop)
            self._feeder = feeder
        return f

    def _on_ffmpeg_line(self, line: str) -> None:
        line = scrub_secret(line, self._pub_pass)       # ffmpeg は、エラーに、配信先の URL(パスワードつき)を書くことがある
        self.tail.append(line)
        log.info("[ffmpeg] %s", line)

    def _wait_hls_ready(self, ffmpeg_proc: subprocess.Popen, timeout: float = 12.0) -> bool:
        """ffmpeg の映像が、HLS(視聴者が実際に取得する経路)として取得できるまで待つ。"""
        end = time.time() + timeout
        while time.time() < end:
            self._check_cancel()
            if ffmpeg_proc.poll() is not None:
                return False
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.ports.hls, timeout=3)
                c.request("GET", "/" + self._hls_rel())
                r = c.getresponse()
                body = r.read(200)
                c.close()
                if r.status == 200 and body.startswith(b"#EXTM3U"):
                    return True
            except OSError:
                pass
            time.sleep(0.4)
        return False

    def _kill_ffmpeg(self) -> None:
        if self._feeder:
            self._feeder.stop()
            self._feeder = None
        f = self._procs.pop("ffmpeg", None)
        if f and f.poll() is None:
            try:
                f.terminate()
                f.wait(timeout=3)
            except Exception:
                try:
                    f.kill()
                except Exception:
                    pass
        if f:
            _close_pipes(f)

    def _render_idle(self, ffmpeg: str, canvas: tuple[int, int]) -> Optional[bytes]:
        return idleimage.render_frame(ffmpeg, idle_image_path(), canvas[0], canvas[1])

    def refresh_idle_image(self) -> None:
        """待機の画像が、変わった(設定された・戻された)。配信中なら、すぐ反映する。"""
        wc, ctx = self._wincap, self._ffmpeg_ctx
        if wc is None or not wc.follow or ctx is None:
            return
        wc.set_idle_frame(self._render_idle(ctx[0], (wc.w, wc.h)))

    def _start_follow_capture(self, ffmpeg: str, s: Settings) -> bool:
        """追従する取り込みを始める。Windows Graphics Capture が使えなければ False(従来の方式に戻す)。"""
        wins = [w for w in list_window_infos(OWN_WINDOW_TITLES) if not self.is_blackout_window(w)]       # 見せたくないウィンドウは、最初から、映さない
        sel = next((w for w in wins if w["hwnd"] == s.window_hwnd), None)
        rules = [r for r in (s.window_rules or ([follow.auto_rule(sel)] if sel else [])) if r]
        if not rules:
            raise RuntimeError("選んだウィンドウが見つかりません。ウィンドウが閉じられていないか確認してください。")
        fol = follow.Follower(rules, s.window_title)
        first = sel if (sel is not None and follow.rule_rank(rules, sel) is not None) else None
        if first is None:
            cands = fol._candidates(wins)
            first = cands[0][1] if cands else None
        fol.adopt(first)
        cw, ch = (first["w"], first["h"]) if first else (1920, 1080)
        canvas = window_output_size(max(16, cw), max(16, ch), s.height)
        wc = WindowCapture(ffmpeg, first["hwnd"] if first else 0, s.fps, s.height, canvas, self._render_idle(ffmpeg, canvas),
                           show_cursor=s.show_cursor)
        wc.screen_lookup = monitor_handle                 # 画面に移ったときも、GPU で縮める
        wc.start()
        self._track_owned(wc.stop)
        if first:
            end = time.time() + 2.5
            try:
                while time.time() < end:
                    self._check_cancel()
                    if not wc.capturing:
                        break
                    time.sleep(0.1)
            except BaseException:
                wc.stop()
                raise
            if not wc.capturing:
                tail = " / ".join(list(wc.stderr_tail)[-2:])
                log.warning("Windows Graphics Capture を使えません。従来の方式に戻します: %s", tail)
                wc.stop()
                self._fallback_hwnd = first["hwnd"]
                return False
        self._wincap, self._follower = wc, fol
        if first:
            self._follow_info = {"title": first["title"], "exe": first["exe"], "waiting": False}
            self._log(f"ウィンドウの取り込み(追従): {first['exe']} {wc.in_w}×{wc.in_h} → 枠 {wc.w}×{wc.h}")
        else:
            self._follow_info = {"title": "", "exe": "", "waiting": True}
            self.warnings["follow"] = FOLLOW_WAIT_MSG
            self._log("追いかけるウィンドウが、まだ、ありません。待機の画像を映して、待ちます")
        return True

    def _follow_tick(self) -> None:
        """追従: ウィンドウの一覧を見て、映すウィンドウを決め、必要なら、取り替える(配信は、止めない)。0.7 秒ごと。"""
        with self._follow_lock:
            self._follow_tick_locked()

    def _follow_tick_locked(self) -> None:
        wc, fol = self._wincap, self._follower
        if wc is None or fol is None or self.phase != "live" or self._hidden:
            return                                                  # 停止中・停止後・「隠す」の間は、何も書き換えない
        self._pip_watch(wc)
        if self._live_monitor is not None:
            self._monitor_watch(wc)                                 # 画面を映している間は、ウィンドウの追従は、しない
            return
        now = time.monotonic()
        self._blocked = {h: t for h, t in self._blocked.items() if t > now}
        wins = [w for w in list_window_infos(OWN_WINDOW_TITLES) if w["hwnd"] not in self._blocked and not self.is_blackout_window(w)]
        was_pinned = fol.pinned
        act, win = fol.update(wins)
        if was_pinned is not None and fol.pinned is None:
            self._log("選んだウィンドウが、しばらく見えないので、自動の追従に戻します")
            if act != "switch" and self._home_monitor is not None and self._back_to_home_monitor(wc):
                return                                              # 「画面」で始めた配信は、閉じたら、すぐ元の画面に戻る(待機の画像を、挟まない)
        if act == "switch" and win is not None:
            self._follow_switch(wc, win)
        elif act in ("idle", "wait"):
            if act == "idle" and self._home_monitor is not None and self._back_to_home_monitor(wc):
                return                                              # 「画面」で始めた配信は、ウィンドウが閉じたら、その画面に戻る
            if act == "idle":
                wc.show_idle()
                self._log("追いかけているウィンドウが、なくなりました。待機の画像を映して、待ちます")
            self._follow_info = {"title": "", "exe": "", "waiting": True}
            # 取り込めなかったウィンドウを、候補から外している間は、その理由を出す(「待っています」で、上書きしない)
            self.warnings["follow"] = self._follow_block_msg if (self._blocked and self._follow_block_msg) else FOLLOW_WAIT_MSG
        elif win is not None:
            present = next((w for w in wins if w["hwnd"] == win["hwnd"]), None)
            if present is None:
                return                                              # 作り直しの一瞬(最後の映像のまま、待つ)
            if wc.hwnd != present["hwnd"]:
                self._follow_switch(wc, present)
                return
            if not wc.capturing:
                self._follow_restart(wc, present)
                return
            self._follow_info = {"title": present["title"], "exe": present["exe"], "waiting": False}
            self.warnings.pop("follow", None)
            if self._follow_audio_auto and not self._follow_exe:
                self._follow_audio(present)                         # 無音で待っていた(始めるときに、窓がなかった)ので、このアプリの音にする
            self._follow_resize(wc, present, now)

    def _follow_switch(self, wc: WindowCapture, win: dict, reset_restarts: bool = True) -> None:
        try:
            wc.retarget(win["hwnd"])
        except (RuntimeError, OSError) as e:
            log.warning("ウィンドウを切り替えられません(%s): %s", win.get("exe") or "?", e)
            self._blocked[win["hwnd"]] = time.monotonic() + 10      # 少しの間、候補から外す(小さすぎる・最小化など)
            return
        self._follow_info = {"title": win["title"], "exe": win["exe"], "waiting": False}
        self.warnings.pop("follow", None)
        if reset_restarts:
            self._cap_restarts = []
        self._log(f"配信するウィンドウを切り替えました: {win['exe']}")
        self._follow_audio(win)

    def _probe_monitor(self, idx: int, fallback: tuple) -> tuple:
        """画面の、いまの大きさ(解像度が変わっていることがある)。調べられなければ、前の値。"""
        ff = find_ffmpeg()
        if not ff:
            return fallback
        try:
            return monitor_size(ff, idx)
        except RuntimeError:
            return fallback

    def _monitor_watch(self, wc: WindowCapture) -> None:
        """画面の取り込みが止まったら(画面の構成が変わった等)、つなぎ直す。続けて止まるなら、待機の画像にして、知らせる。"""
        if wc.capturing or wc.hold or self._live_monitor is None:
            return
        if getattr(wc, "pip_hwnd", 0) or getattr(wc, "pip_camera", ""):  # 重ねている窓/カメラが、原因かもしれない: 先に、外して、やり直す
            self._drop_pip(wc, "ピクチャ・イン・ピクチャの取り込みが止まったので、外しました")
            return
        now = time.monotonic()
        self._cap_restarts = [t for t in self._cap_restarts if now - t < 30] + [now]
        if len(self._cap_restarts) > FOLLOW_MAX_RESTARTS:
            self._cap_restarts = []
            wc.show_idle()
            self.warnings["follow"] = "この画面を取り込めません。別の画面かウィンドウを選んでください。"
            self._log("画面を取り込めません。待機の画像にします")
            return
        idx = self._live_monitor
        dim = self._probe_monitor(idx, self._live_monitor_dim)           # 解像度・向きが変わっていたら、枠に収め直す
        try:
            wc.retarget_monitor(idx, *dim)
            self._live_monitor_dim = dim
        except (RuntimeError, OSError) as e:
            log.warning("画面を取り込み直せません: %s", e)

    def _back_to_home_monitor(self, wc: WindowCapture) -> bool:
        idx = self._home_monitor
        if idx is None:
            return False
        dim = self._probe_monitor(idx, self._home_monitor_dim)
        if self._forbidden_visible():                              # 戻る先の画面に、見せたくないウィンドウが、開いている: 映さずに、隠したまま、戻る
            self._live_monitor, self._live_monitor_dim = idx, dim
            self._blackout_seen = time.monotonic()
            ok, _msg = self._do_hide(wc, auto=True)
            self._blackout_label = "見せたくないウィンドウ"
            self.warnings.pop("follow", None)
            return ok
        try:
            wc.retarget_monitor(idx, *dim)
        except (RuntimeError, OSError) as e:
            log.warning("元の画面に戻せません: %s", e)
            return False
        self._live_monitor, self._live_monitor_dim = idx, dim
        self._follow_info = {"title": self._monitor_label(idx), "exe": "", "waiting": False}
        self.warnings.pop("follow", None)
        self._cap_restarts = []
        self._log("映していたウィンドウが閉じたので、元の画面に戻しました")
        return True

    def _rollback_capture(self, wc: WindowCapture, prev_hwnd: int, prev_monitor: Optional[int]) -> None:
        """取り替えに失敗したとき、取り込みを、前の状態(画面・ウィンドウ・待機の画像)に戻す。"""
        try:
            if prev_monitor is not None:
                wc.retarget_monitor(prev_monitor, *self._live_monitor_dim)
            elif prev_hwnd and window_exists(prev_hwnd):
                wc.retarget(prev_hwnd)
            else:
                wc.show_idle()
        except (RuntimeError, OSError) as e:
            log.warning("前の映像に戻せません: %s", e)
            try:
                wc.show_idle()
            except Exception:  # noqa: BLE001
                pass

    def _still_this_stream(self, wc: WindowCapture, fol) -> bool:
        """取り替えの途中で、停止・「隠す」と重なっていないか。"""
        return self.phase == "live" and self._wincap is wc and self._follower is fol and not self._hidden and not wc.hold

    def switch_monitor(self, idx: int) -> tuple[bool, str]:
        """配信中に、映すものを、画面(ディスプレイ)に切り替える(配信は止まらない)。"""
        s, wc, fol = self.settings, self._wincap, self._follower
        if self.phase != "live" or s is None:
            return False, "配信中だけ、切り替えられます"
        if wc is None or fol is None or not wc.follow:
            return False, self._no_switch_msg(s)
        if self._hidden:
            return False, "映像を隠している間は、変えられません。先に、映像を戻してください"
        if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 15:
            return False, "画面を指定してください"
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return False, "ffmpeg が見つかりません"
        try:
            mw, mh = monitor_size(ffmpeg, idx)                     # ロックの外で調べる(約 0.5 秒。追従の見守りを、止めない)
        except RuntimeError as e:
            return False, str(e)
        if self._forbidden_visible():
            return False, "見せたくないウィンドウが、開いているので、画面には、切り替えられません。閉じるか、「プライバシー」のルールから外してください"
        with self._follow_lock:
            if not self._still_this_stream(wc, fol):
                return False, "配信の状態が変わりました。もう一度お試しください"
            if self._forbidden_visible():                          # 鍵を待っている間に、開かれたかもしれない
                return False, "見せたくないウィンドウが、開いているので、画面には、切り替えられません。閉じるか、「プライバシー」のルールから外してください"
            if self._live_monitor == idx:
                return True, "すでに、この画面を映しています"
            prev_hwnd, prev_monitor = wc.hwnd, self._live_monitor
            try:
                wc.retarget_monitor(idx, mw, mh)
            except (RuntimeError, OSError) as e:
                log.warning("画面に切り替えられません: %s", e)
                return False, str(e) if isinstance(e, RuntimeError) else "取り込みを始められませんでした"
            if not self._verify_capturing(wc):
                if not self._still_this_stream(wc, fol):
                    return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
                self._rollback_capture(wc, prev_hwnd, prev_monitor)
                return False, "この画面を、取り込めませんでした。元の映像に戻ります"
            if not self._still_this_stream(wc, fol):
                return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
            fol.unpin()
            self._live_monitor, self._live_monitor_dim = idx, (mw, mh)
            self._cap_restarts = []
            self._follow_info = {"title": self._monitor_label(idx), "exe": "", "waiting": False}
            self.warnings.pop("follow", None)
            self._log(f"配信する画面を、選び直しました: ディスプレイ {idx + 1} {mw}×{mh}")
            return True, f"ディスプレイ {idx + 1} に切り替えました(音声は、そのままです)"

    @staticmethod
    def _capture_dead(wc) -> bool:
        """取り込みが、止まっているか。取り込みを作り直している最中(重ねる窓の追加・解除など)は、止まったとみなさない。"""
        ctl = getattr(wc, "_ctl", None)
        if ctl is not None:
            if not ctl.acquire(blocking=False):
                return False
            try:
                return not wc.alive
            finally:
                ctl.release()
        return not wc.alive

    def _pip_view(self) -> Optional[dict]:
        wc = self._wincap
        h = getattr(wc, "pip_hwnd", 0) if wc is not None else 0
        cam = getattr(wc, "pip_camera", "") if wc is not None else ""
        if not h and not cam:
            return None
        return {"hwnd": int(h), "camera": cam, "title": self._pip_title, "corner": wc.pip_corner, "size": int(round(wc.pip_scale * 100))}

    def _is_phone_active(self, wc: Optional[WindowCapture] = None) -> bool:
        w = wc if wc is not None else self._wincap
        return (self.phase in ("starting", "live") and w is not None and not self._hidden
                and (getattr(w, "phone_main", False) or getattr(w, "pip_camera", "") == phonecam.PHONE_CAMERA_ID))

    def _sync_proxy_phone(self) -> None:
        """スマホカメラ(単体または PiP)が有効な間だけ HlsProxy でスマホ送信エンドポイントを開く。
        A3: 隠す/ブラックアウト中は固定端末 cid を外さず phone_paused=True で一時停止し、乗っ取りを防ぐ。"""
        proxy, wc = self._proxy, self._wincap
        if proxy is None:
            return
        configured = (self.phase in ("starting", "live") and wc is not None and bool(self._phone_token)
                      and (getattr(wc, "phone_main", False) or getattr(wc, "pip_camera", "") == phonecam.PHONE_CAMERA_ID))
        if configured and wc is not None:
            if proxy.phone_token != self._phone_token:
                proxy.reset_phone_client()
            proxy.phone_token = self._phone_token
            proxy.phone_paused = bool(self._hidden)
            proxy.on_phone_frame = wc.push_phone_frame
            proxy.on_phone_stop = wc.clear_phone_frame
        else:
            proxy.phone_token = ""
            proxy.phone_paused = False
            proxy.reset_phone_client()
            proxy.on_phone_frame = None
            proxy.on_phone_stop = None

    def _phonecam_view(self) -> dict:
        wc = self._wincap
        active = self.phase == "live" and self._is_phone_active(wc)
        mode = "main" if (active and getattr(wc, "phone_main", False)) else ("pip" if active else "")
        tunnel_ok = bool(self._tunnel_base and self.tunnel_state == "ok")
        url = f"{self._tunnel_base}/{self._phone_token}/phonecam" if (active and tunnel_ok and self._phone_token) else ""
        last_rx = getattr(wc, "_phone_last_rx", 0.0) if active else 0.0
        connected = bool(active and last_rx > 0.0 and (time.monotonic() - last_rx) < 5.0)
        return {
            "active": active,
            "mode": mode,
            "url": url,
            "tunnel_on": bool(self.settings and self.settings.tunnel),
            "tunnel_ok": tunnel_ok,
            "connected": connected,
            "fps": int(getattr(wc, "_phone_fps", 0)) if connected else 0,
        }

    def rotate_phone_token(self) -> tuple[bool, str]:
        """スマホカメラの QR URL を作り直す(古いスマホ接続を即座に切断する)。"""
        with self._follow_lock:
            wc = self._wincap
            if self.phase != "live" or not self._is_phone_active(wc) or wc is None:
                return False, "スマホカメラ配信中だけ使えます"
            self._phone_token = secrets.token_urlsafe(16)
            wc.clear_phone_frame()
            self._sync_proxy_phone()
            self._log("スマホカメラの接続 URL を作り直しました")
            return True, "スマホカメラの QR コードを作り直しました"

    def _drop_pip(self, wc: WindowCapture, why: str) -> None:
        try:
            wc.set_pip(0, wc.pip_corner, wc.pip_scale)
        except (RuntimeError, OSError) as e:
            log.warning("ピクチャ・イン・ピクチャを外せません: %s", e)
        self._pip_title = ""
        self._sync_proxy_phone()
        self.warnings["pip"] = why
        self._log("ピクチャ・イン・ピクチャを外しました")

    def _pip_watch(self, wc: WindowCapture) -> None:
        """重ねているウィンドウ・カメラが閉じた/切断されたら外す(取り込みが止まらないように)。"""
        h = getattr(wc, "pip_hwnd", 0)
        cam = getattr(wc, "pip_camera", "")
        if (not h and not cam) or wc.hold:
            return
        if cam:
            p = getattr(wc, "_pip_proc", None)
            launched = getattr(wc, "_pip_launched", 0.0)
            if p is not None and p.poll() is not None:
                self._drop_pip(wc, "カメラの取り込みが止まったため、重ね表示を外しました")
            elif cam != phonecam.PHONE_CAMERA_ID and launched and getattr(wc, "_pip_frames", 0) == 0 and time.monotonic() - launched > 12.0:
                self._drop_pip(wc, "カメラから映像が届かないため、重ね表示を外しました(仮想カメラが起動しているか確認してください)")
            return
        if wc.capturing and wc.target_frames == 0 and time.monotonic() - wc.launched > 9:
            self._drop_pip(wc, "ピクチャ・イン・ピクチャが、始まりませんでした(動きのないウィンドウは、重ねられないことがあります)。外しました")
            return
        win = next((w for w in list_window_infos(OWN_WINDOW_TITLES) if w["hwnd"] == h), None)
        if win is None:
            self._drop_pip(wc, "ピクチャ・イン・ピクチャの窓が、見えなくなったので、外しました")
        elif self.is_blackout_window(win):
            self._drop_pip(wc, "ピクチャ・イン・ピクチャの窓が、見せたくないウィンドウになったので、外しました")

    def set_pip(self, hwnd: int, corner: str = "br", size: int = 25, camera: str = "") -> tuple[bool, str]:
        """配信中に、2 つ目のウィンドウまたは Web カメラ/仮想カメラを映像の隅に小さく重ねる(hwnd=0 かつ camera='' で解除)。配信は止まらない。"""
        s, wc, fol = self.settings, self._wincap, self._follower
        if self.phase != "live" or s is None:
            return False, "配信中だけ、使えます"
        if wc is None:
            return False, self._no_switch_msg(s)
        if self._hidden:
            return False, "映像を隠している間は、変えられません。先に、映像を戻してください"
        if isinstance(hwnd, bool) or not isinstance(hwnd, int) or not 0 <= hwnd < 2 ** 63:
            return False, "ウィンドウを指定してください"
        if not isinstance(camera, str) or len(camera) > 160 or any(ord(ch) < 32 or ch == ":" for ch in camera):
            return False, "カメラ名が不正です"
        cam = camera.strip()
        if corner not in PIP_CORNERS or isinstance(size, bool) or not isinstance(size, int) or not 10 <= size <= 50:
            return False, "位置か大きさが、正しくありません"
        with self._follow_lock:
            if self.phase != "live" or self._wincap is not wc or self._hidden or wc.hold:
                return False, "配信の状態が変わりました。もう一度お試しください"
            if not hwnd and not cam:
                try:
                    wc.set_pip(0, corner, size / 100)
                except (RuntimeError, OSError) as e:
                    return False, str(e)
                self._pip_title = ""
                self._sync_proxy_phone()
                self.warnings.pop("pip", None)
                self._log("ピクチャ・イン・ピクチャを外しました")
                return True, "ピクチャ・イン・ピクチャを外しました"
            if not wc.hwnd and wc.monitor < 0:
                return False, "いま映すウィンドウがないので、重ねられません(ウィンドウが見つかってから、お試しください)"
            if cam == phonecam.PHONE_CAMERA_ID:
                prev = (wc.pip_hwnd, getattr(wc, "pip_camera", ""), wc.pip_corner, wc.pip_scale)
                try:
                    wc.set_pip(0, corner, size / 100, camera=cam)
                except (RuntimeError, OSError) as e:
                    return False, str(e)
                p = getattr(wc, "_pip_proc", None)
                time.sleep(0.15)
                if p is None or p.poll() is not None:
                    if self._still_this_stream(wc, fol):
                        try:
                            if prev[1]:
                                wc.set_pip(prev[0], prev[2], prev[3], camera=prev[1])
                            else:
                                wc.set_pip(prev[0], prev[2], prev[3])
                        except (RuntimeError, OSError):
                            wc.clear_pip()
                            self._pip_title = ""
                    elif not wc.hold:
                        wc.clear_pip()
                    self._sync_proxy_phone()
                    return False, "スマホカメラ受信の準備に失敗しました"
                if not self._phone_token:
                    self._phone_token = secrets.token_urlsafe(16)
                self._pip_title = "スマホカメラ (QR)"
                self._sync_proxy_phone()
                self.warnings.pop("pip", None)
                self._log("スマホカメラ (QR) の待機を開始しました")
                return True, "スマホカメラを待機中です。QR コードをスマホで読み取ってください"
            if cam:
                prev = (wc.pip_hwnd, getattr(wc, "pip_camera", ""), wc.pip_corner, wc.pip_scale)
                try:
                    wc.set_pip(0, corner, size / 100, camera=cam)
                except (RuntimeError, OSError) as e:
                    return False, str(e)
                p = getattr(wc, "_pip_proc", None)
                deadline = time.monotonic() + 1.2
                while p is not None and p.poll() is None and time.monotonic() < deadline:
                    if getattr(wc, "_pip_frames", 0) > 0:
                        break
                    time.sleep(0.1)
                if p is None or p.poll() is not None:
                    if self._still_this_stream(wc, fol):
                        try:
                            if prev[1]:
                                wc.set_pip(prev[0], prev[2], prev[3], camera=prev[1])
                            else:
                                wc.set_pip(prev[0], prev[2], prev[3])
                        except (RuntimeError, OSError):
                            wc.clear_pip()
                            self._pip_title = ""
                    elif not wc.hold:
                        wc.clear_pip()
                    self._sync_proxy_phone()
                    return False, f"カメラ「{cam}」を開けませんでした(ほかのアプリが使用中の可能性があります)"
                self._pip_title = f"カメラ: {self._safe_title(cam)}"
                self._sync_proxy_phone()
                self.warnings.pop("pip", None)
                self._log(f"カメラ PiP を重ねました: {cam}")
                return True, f"カメラ「{cam[:30]}」を重ねました"
            win = next((w for w in list_window_infos(OWN_WINDOW_TITLES)
                        if w["hwnd"] == hwnd and not any(w["title"].startswith(t) for t in OWN_WINDOW_TITLES)), None)
            if win is None:
                return False, "そのウィンドウは、見つかりません(閉じられたかもしれません)"
            if wc.hwnd == hwnd:
                return False, "いま映しているウィンドウと、同じです"
            if self.is_blackout_window(win):
                return False, "このウィンドウは、「プライバシー」で、見せたくないウィンドウに登録されているので、重ねられません"
            prev = (wc.pip_hwnd, getattr(wc, "pip_camera", ""), wc.pip_corner, wc.pip_scale)
            try:
                wc.set_pip(hwnd, corner, size / 100)
            except (RuntimeError, OSError) as e:
                return False, str(e)
            if not self._verify_capturing(wc):
                if self._still_this_stream(wc, fol):
                    try:
                        if prev[1]:
                            wc.set_pip(prev[0], prev[2], prev[3], camera=prev[1])
                        else:
                            wc.set_pip(prev[0], prev[2], prev[3])              # 元に戻す
                    except (RuntimeError, OSError):
                        wc.clear_pip()                                         # 戻せなかったら、重ねる窓を、残さない
                        self._pip_title = ""
                elif not wc.hold:
                    wc.clear_pip()
                return False, "このウィンドウは、重ねられませんでした(管理者権限のアプリ等は、取り込めません)"
            self._pip_title = self._safe_title(win["title"])
            self._sync_proxy_phone()
            self.warnings.pop("pip", None)
            self._log(f"ピクチャ・イン・ピクチャを重ねました: {win['exe']}")
            return True, f"「{self._pip_title[:30]}」を、重ねました(音は、重ねた窓のものは、入りません)"

    @staticmethod
    def _no_switch_msg(s: Settings) -> str:
        if s.source == "monitor":
            return "「配信中に、ウィンドウにも切り替える」をオンにして配信を始めると、配信中に切り替えられます"
        if s.source == "window":
            return "「ウィンドウを自動で追いかける」をオンにして配信すると、配信中に切り替えられます"
        return "この配信では、切り替えられません"

    def _verify_capturing(self, wc: WindowCapture, secs: float = 1.2) -> bool:
        """取り替えた取り込みが、すぐ止まっていないか(管理者権限のアプリ等は、取り込めない)。"""
        end = time.time() + secs
        while time.time() < end:
            if not wc.capturing:
                return False
            time.sleep(0.1)
        return wc.capturing

    @staticmethod
    def _safe_title(t) -> str:
        """ログ・画面に出すウィンドウのタイトル(改行などの制御文字を除き、長さを切る)。"""
        return follow._clean_text(t, 40)

    def switch_window(self, hwnd: int) -> tuple[bool, str]:
        """配信中に、映すウィンドウを、自分で選び直す(配信は止まらない)。hwnd が 0 なら、固定をやめて、自動の追従に戻る。
        選んだウィンドウは、閉じるまで(しばらく見えなくなるまで)、優先順位のルールより、優先される。画面を映していたときも、ウィンドウに切り替わる。"""
        s, wc, fol = self.settings, self._wincap, self._follower
        if self.phase != "live" or s is None:
            return False, "配信中だけ、切り替えられます"
        if wc is None or fol is None or not wc.follow:
            return False, self._no_switch_msg(s)
        if self._hidden:
            return False, "映像を隠している間は、変えられません。先に、映像を戻してください"
        if isinstance(hwnd, bool) or not isinstance(hwnd, int) or not 0 <= hwnd < 2 ** 63:
            return False, "ウィンドウを指定してください"
        audio_win = None
        with self._follow_lock:
            if not self._still_this_stream(wc, fol):
                return False, "配信の状態が変わりました。もう一度お試しください"      # 停止・隠す、と、重なった
            wins = [w for w in list_window_infos(OWN_WINDOW_TITLES) if not any(w["title"].startswith(t) for t in OWN_WINDOW_TITLES)]
            prev_hwnd, prev_monitor = wc.hwnd, self._live_monitor
            if not hwnd:
                if fol.pinned is None and self._live_monitor is None:
                    return True, "すでに、自動の追従です"
                now = time.monotonic()
                ok_wins = [w for w in wins if self._blocked.get(w["hwnd"], 0) <= now and not self.is_blackout_window(w)]       # 取り込めなかったもの・見せたくないものは、除く(見守りと同じ)
                cands = fol._candidates(ok_wins)
                if not cands:
                    return False, "自動で追いかけるウィンドウが、いま、開いていません。開いてから、戻してください"
                target = cands[0][1]
                if wc.hwnd != target["hwnd"] or self._live_monitor is not None:
                    try:
                        wc.retarget(target["hwnd"])
                    except (RuntimeError, OSError) as e:
                        log.warning("自動の追従に戻せません(%s): %s", target.get("exe") or "?", e)
                        return False, str(e) if isinstance(e, RuntimeError) else "取り込みを始められませんでした"
                    if not self._verify_capturing(wc):
                        if not self._still_this_stream(wc, fol):
                            return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
                        self._blocked[target["hwnd"]] = time.monotonic() + 10
                        self._rollback_capture(wc, prev_hwnd, prev_monitor)
                        return False, "自動で追いかけるウィンドウを、取り込めませんでした。元の映像に戻ります"
                if not self._still_this_stream(wc, fol):
                    return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
                fol.unpin()
                fol.adopt(target)
                self._live_monitor = None
                self._follow_info = {"title": target["title"], "exe": target["exe"], "waiting": False}
                self.warnings.pop("follow", None)
                self._cap_restarts = []
                self._log("映すものを、自動の追従に戻しました")
                audio_win = target
                result = (True, "自動の追従に戻しました")
            else:
                win = next((w for w in wins if w["hwnd"] == hwnd), None)
                if win is None:
                    return False, "そのウィンドウは、見つかりません(閉じられたかもしれません)"
                if self.is_blackout_window(win):
                    return False, "このウィンドウは、「プライバシー」で、見せたくないウィンドウに登録されているので、映せません"
                if wc.hwnd == hwnd and fol.pinned == hwnd and self._live_monitor is None:
                    return True, "すでに、このウィンドウを映しています"
                if not win.get("exe"):                                 # 作りたてのウィンドウは、プログラム名が、まだ一覧に出ないことがある: ここで、調べ直す
                    win = {**win, "exe": (window_process(hwnd)[1] or "").lower()}
                try:
                    if wc.hwnd != hwnd or self._live_monitor is not None:
                        wc.retarget(hwnd)
                except (RuntimeError, OSError) as e:
                    log.warning("ウィンドウを切り替えられません(%s): %s", win.get("exe") or "?", e)
                    return False, str(e) if isinstance(e, RuntimeError) else "取り込みを始められませんでした"
                if not self._verify_capturing(wc):
                    if not self._still_this_stream(wc, fol):
                        return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
                    self._blocked[hwnd] = time.monotonic() + 10
                    log.warning("ウィンドウの取り込みが、すぐに止まりました(%s)", win.get("exe") or "?")
                    self._rollback_capture(wc, prev_hwnd, prev_monitor)
                    return False, "このウィンドウは、取り込めませんでした(管理者権限のアプリ等は、取り込めません)。元の映像に戻ります"
                if not self._still_this_stream(wc, fol):
                    return False, "切り替えを、取りやめました(配信が止まったか、映像を隠しました)"
                fol.pin(win)
                self._live_monitor = None                              # 画面を映していた場合も、ここで、ウィンドウに切り替わる
                self._blocked.pop(hwnd, None)
                self._cap_restarts = []
                self._resize_since = 0.0
                self._follow_info = {"title": win["title"], "exe": win["exe"], "waiting": False}
                self.warnings.pop("follow", None)
                self._log(f"配信するウィンドウを、選び直しました: {win['exe']}")
                audio_win = win
                result = (True, f"「{self._safe_title(win['title'])[:30]}」に切り替えました")
        if audio_win is not None:
            self._follow_audio(audio_win)                              # 音の切り替えは、時間がかかることがある(配信の再起動)。見守りの鍵は、離してから
        return result

    def _follow_restart(self, wc: WindowCapture, win: dict) -> None:
        """同じウィンドウの取り込みが止まった(ffmpeg が落ちた等)。つなぎ直す。続けて止まるなら、そのウィンドウは、取り込めないとみなす。"""
        if getattr(wc, "pip_hwnd", 0) or getattr(wc, "pip_camera", ""):  # 重ねている窓/カメラが、原因かもしれない: 先に、外して、やり直す
            self._drop_pip(wc, "ピクチャ・イン・ピクチャの取り込みが止まったので、外しました")
            return
        now = time.monotonic()
        self._cap_restarts = [t for t in self._cap_restarts if now - t < 30] + [now]
        if len(self._cap_restarts) > FOLLOW_MAX_RESTARTS:
            self._blocked[win["hwnd"]] = now + 60
            self._cap_restarts = []
            wc.show_idle()
            self._follow_block_msg = "このウィンドウを取り込めません。別のウィンドウを開くか、「画面」を選んでください。"
            self.warnings["follow"] = self._follow_block_msg
            self._log(f"ウィンドウを取り込めません({win.get('exe') or '?'})。しばらく、候補から外します")
            return
        wc.restarts += 1
        self._follow_switch(wc, win, reset_restarts=False)         # 続けて止まる回数を数えるため、履歴は、消さない

    def _follow_resize(self, wc: WindowCapture, win: dict, now: float) -> None:
        """映しているウィンドウの大きさ・縦横比が、大きく変わったら、取り込みをやり直して、枠に収め直す(2 秒続いたとき)。"""
        w, h = win.get("w") or 0, win.get("h") or 0
        if w < 16 or h < 16 or wc.in_w <= 0 or wc.in_h <= 0:
            return
        aspect_changed = abs((w / h) - (wc.in_w / wc.in_h)) / (wc.in_w / wc.in_h) > 0.03
        size_changed = abs(w - wc.in_w) > max(32, wc.in_w * 0.25) or abs(h - wc.in_h) > max(32, wc.in_h * 0.25)
        if not (aspect_changed or size_changed):
            self._resize_since = 0.0
            return
        if not self._resize_since:
            self._resize_since = now
            return
        if now - self._resize_since >= 2.0:
            self._resize_since = 0.0
            self._log(f"ウィンドウの大きさが変わりました({wc.in_w}×{wc.in_h} → {w}×{h})。枠に収め直します")
            self._follow_switch(wc, win)

    def _follow_audio(self, win: dict) -> None:
        """追従先の、アプリが替わったら、取り込む音も、そのアプリに替える(音声が「自動」のとき)。"""
        exe = (win.get("exe") or "").lower()
        if not self._follow_audio_auto or not exe or exe == self._follow_exe or exe in NOT_AUDIO_APPS or not app_audio_supported():
            return
        ok, err = self.change_audio(APP_PREFIX + exe, _from_follow=True)
        with self._audio_lock:
            if self.settings is not None and self._follow_audio_auto:
                self._set_settings(audio_device=AUTO_AUDIO)                         # 「自動」のまま(次に替わったときも、追従する)
        if ok:
            self._follow_exe = exe
        else:
            log.warning("追従先のアプリの音に切り替えられません: %s", err)

    def _monitor_label(self, idx: int) -> str:
        return f"画面(ディスプレイ {idx + 1})"

    def _start_switchable_monitor(self, ffmpeg: str, s: Settings) -> None:
        """「画面」を、配信中にウィンドウへも切り替えられる形(ウィンドウ配信と同じ中継)で、始める。使えなければ、従来の方式のまま(切り替えは、できない)。"""
        try:
            mw, mh = monitor_size(ffmpeg, s.monitor_index)
        except (RuntimeError, OSError) as e:
            if "見つかりません" in str(e):
                # 従来の方式も同じ取り込み(ddagrab)なので、逃げても映せない(しかも「部品が悪い」と取り違える)。ここで、はっきり知らせる
                raise RuntimeError(f"選んだ画面(ディスプレイ {s.monitor_index + 1})が見つからないか、画面を取り込めません。"
                                   "PC の画面がロックされている間も、取り込めません。モニターの電源とつなぎ方を確かめるか、「映像」で画面を選び直してください。") from e
            mw = mh = 0
        try:
            if not mw:
                raise RuntimeError("画面の大きさを読めません")
            canvas = window_output_size(mw, mh, s.height)
            wc = WindowCapture(ffmpeg, 0, s.fps, s.height, canvas, self._render_idle(ffmpeg, canvas), monitor=s.monitor_index, monitor_dim=(mw, mh),
                               show_cursor=s.show_cursor)
            wc.screen_lookup = monitor_handle
            wc.start()
            self._track_owned(wc.stop)
        except (RuntimeError, OSError) as e:
            log.warning("切り替えられる画面の取り込みを始められません。従来の方式にします: %s", e)
            self.warnings["capture"] = "この画面は、配信中に切り替えられない方式で取り込みます。"
            return
        end = time.time() + 2.5
        try:
            while time.time() < end:
                self._check_cancel()
                if not wc.capturing:
                    break
                time.sleep(0.1)
        except BaseException:
            wc.stop()
            raise
        if not wc.capturing:
            log.warning("切り替えられる画面の取り込みが、すぐに止まりました。従来の方式にします: %s", " / ".join(list(wc.stderr_tail)[-2:]))
            wc.stop()
            self.warnings["capture"] = "この画面は、配信中に切り替えられない方式で取り込みます。"
            return
        self._wincap, self._follower = wc, follow.Follower([], "")          # ルールなし: 選んだウィンドウが閉じたら、元の画面に戻る
        self._live_monitor, self._live_monitor_dim, self._home_monitor, self._home_monitor_dim = s.monitor_index, (mw, mh), s.monitor_index, (mw, mh)
        self._follow_info = {"title": self._monitor_label(s.monitor_index), "exe": "", "waiting": False}
        self._log(f"画面の取り込み(配信中に切り替えられます): ディスプレイ {s.monitor_index + 1} {mw}×{mh} → 枠 {wc.w}×{wc.h}")

    def _start_window_capture(self, ffmpeg: str, s: Settings) -> None:
        if s.window_follow and self._start_follow_capture(ffmpeg, s):
            return
        hwnd = s.window_hwnd or self._fallback_hwnd                      # 選んでいなくて、ルールで見つけたウィンドウ
        if not hwnd:
            raise RuntimeError("選んだウィンドウが見つかりません。ウィンドウが閉じられていないか確認してください。")
        wc = WindowCapture(ffmpeg, hwnd, s.fps, s.height, show_cursor=s.show_cursor)       # 最小化中などは、ここで、分かりやすい例外
        wc.screen_lookup = monitor_handle
        wc.start()
        self._track_owned(wc.stop)
        end = time.time() + 2.5
        try:
            while time.time() < end:
                self._check_cancel()
                if not wc.alive:
                    break
                time.sleep(0.1)
        except BaseException:
            wc.stop()
            raise
        if not wc.alive:
            tail = " / ".join(list(wc.stderr_tail)[-2:])
            log.warning("Windows Graphics Capture を使えません。従来の方式に戻します: %s", tail)
            wc.stop()
            self.warnings["capture"] = "このウィンドウは、新しい方式で取り込めないため、従来の方式で取り込みます。黒く映るときは、「画面」を選んでください。"
            return
        self._wincap = wc
        self._log(f"ウィンドウの取り込み: Windows Graphics Capture({wc.in_w}×{wc.in_h} → {wc.w}×{wc.h})")

    def _start_mediamtx(self, s: Settings, mtx: Path) -> None:
        """MediaMTX を起動する。ポートが使えなかったとき(別のアプリが先に使っていた等)は、ポートを選び直して、3 回まで試す。

        「ポートに接続できた」だけでは、他のアプリのサーバーに接続しているだけかもしれない。
        自分が起動したプロセスが、起動後も生きていて、エラーを出していないことを確かめる。"""
        last = ""
        for attempt in range(3):
            self._check_cancel()
            self.ports = pick_ports(s.lan)
            # ローカル専用の内部 RTMP ポートを確保(ffmpeg → MediaMTX の映像/音声を単一タイムスタンプで同期させる)
            rtmp_p = _free_port()
            while rtmp_p in (self.ports.rtsp, self.ports.hls, self.ports.internal):
                rtmp_p = _free_port()
            self.ports.rtmp = rtmp_p
            self._log(f"ポート: RTSP {self.ports.rtsp} / HLS {self.ports.hls}")
            # 世代・試行ごとに別ファイル名にし、万一古い MediaMTX が残っていても設定自動リロードで新ポートを奪わないようにする
            cfg = paths.instance_dir() / f"mediamtx-{self._gen}-{attempt}.yml"
            cfg.write_text(mediamtx_config(s.lan, s.segment, self.ports, self._pub_pass), encoding="utf-8")
            mtail: deque[str] = deque(maxlen=10)
            p = self._popen("mediamtx", [str(mtx), str(cfg)])
            self._pump("mediamtx", p.stdout, lambda line: (mtail.append(line), log.info("[mediamtx] %s", line)))
            self._pump("mediamtx", p.stderr, lambda line: (mtail.append(line), log.info("[mediamtx] %s", line)))
            ok = False
            deadline = time.time() + 10
            while time.time() < deadline:
                self._check_cancel()
                if p.poll() is not None:
                    break
                try:
                    socket.create_connection(("127.0.0.1", self.ports.rtsp), timeout=0.3).close()
                    if self.ports.rtmp > 0:
                        socket.create_connection(("127.0.0.1", self.ports.rtmp), timeout=0.3).close()
                except OSError:
                    time.sleep(0.2)
                    continue
                time.sleep(0.7)   # 他のアプリのサーバーに接続できただけ(自分の起動は失敗)でないことを確かめる
                bind_error = any("ERR" in x and "listen" in x for x in mtail)
                if p.poll() is None and not bind_error:
                    ok = True
                break
            if ok:
                return
            last = (mtail[-1] if mtail else "")
            self._log(f"配信サーバーを起動できませんでした(試行 {attempt + 1}/3)。ポートを選び直します")
            proc = self._procs.pop("mediamtx", None)
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        if get_updater().active_dir("mediamtx"):
            get_updater().mark_bad("mediamtx")      # 更新した版が動かない: 以後は使わない(前の版か、同梱版に戻る)
            last = "更新した部品が動かなかったため、元の版に戻しました。もう一度、始めてください。 " + last
        raise RuntimeError("配信サーバーを起動できませんでした。ほかのアプリが同じ通信口を使っているか、ウイルス対策ソフトが止めている可能性があります。"
                           + (f" 詳細: {last}" if last else ""))

    def _start(self, req: Settings) -> None:
        s = req.effective()
        self.settings = s
        self._adaptive_base_kbps = s.bitrate_kbps
        self._adaptive_cur_kbps = s.bitrate_kbps
        self._adaptive_step = 0
        self._adaptive_bad_since = 0.0
        self._adaptive_good_since = 0.0
        self._adaptive_last_change = time.monotonic()
        self._adaptive_busy = False
        self._auto = AutoQuality(AUTO_START, time.monotonic()) if (req.preset == "auto" and s.source in ("monitor", "window")) else None
        self._perf_acc = None                              # 性能の記録は、配信ごとに数え直す
        self._perf_last = None
        self._tunnel_probe_at = time.monotonic()
        self._tunnel_probe_fails = 0
        self._tunnel_probing = False
        self._tunnel_ok_at = 0.0
        self._tunnel_event_kind = ""
        global _LOW_PRIORITY
        _LOW_PRIORITY = bool(s.low_priority)                        # 最初のプロセス(取り込み・配信サーバー)を起動する前に決める
        self._blackout_on, self._blackout_rules = bool(s.blackout and s.blackout_rules), list(s.blackout_rules)
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("ffmpeg が見つかりません。アプリの bin フォルダに ffmpeg.exe を置いてください。")
        mtx = component_exe("mediamtx")
        if not mtx.exists():
            raise RuntimeError("配信サーバー(mediamtx.exe)が見つかりません。アプリを再インストールしてください。")
        if s.source == "window":
            # 追従する配信は、ルールがあれば、ウィンドウがまだなくても始められる(待機の画像で待つ)
            if not (s.window_follow and s.window_rules) and (not s.window_hwnd or not window_exists(s.window_hwnd)):
                raise RuntimeError("選んだウィンドウが見つかりません。ウィンドウが閉じられていないか確認してください。")

        if s.source == "music":
            self.spotify_found, self.now_playing, self.music_app = False, "", ""
            self.now_title = self.now_artist = self.now_status = ""
            self._music_audio_auto, self._music_exe, self._music_retry_at = False, "", 0.0
            # ffmpeg が最初のフレームを描くまでに、表示用のファイルを用意しておく
            self._write_music_text("音楽を再生してください")
            self._write_lyric_text("", "")
            self._write_progress_text("")
            self._write_overlay("音楽を再生してください")
            self._lyrics_feed.reset()
            self._install_cover(None)
            mc = music_overlay.MusicCanvas(
                ffmpeg, fps=24, beat_fn=self._audio_beat,
                blur_bg=bool(s.music_blur_bg),
                visualizer=bool(s.music_visualizer),
                show_progress=bool(s.music_progress),
                show_lyrics=bool(s.lyrics),
                lyric_style=s.lyric_style,
                color_theme=bool(s.music_color_theme),
                beat_react=bool(s.music_beat_react),
                transition=bool(s.music_transition),
            )
            mc.start()
            self._track_owned(mc.stop)
            self._music_canvas = mc
            mw = MediaWatcher(paths.instance_dir(), prefer=s.music_source)
            mw.start()
            self._track_owned(mw.stop)
            self._media_watcher = mw
            if s.music_source in ("auto", "any"):
                # SMTC が現在再生中のアプリ(YouTube Music / Apple Music 等)を初回通知するまで最大 0.5 秒だけ待つ
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and self._media_watcher.latest() is None:
                    time.sleep(0.05)
        self.ports = pick_ports(s.lan)
        self._log(f"ポート: RTSP {self.ports.rtsp} / HLS {self.ports.hls}")

        s, loop_info = self._resolve_audio(s, ffmpeg)
        self._check_cancel()

        if s.encoder == "auto":
            self._log("エンコーダを確認中…")
            candidates = usable_encoders(ffmpeg)
            if not candidates:
                raise RuntimeError("この PC では映像のエンコーダを使えません。グラフィックスドライバーを最新にして、もう一度お試しください。")
        else:
            candidates = [s.encoder] + (["h264_mf"] if s.encoder != "h264_mf" else [])     # 手動で選んだものが使えないときの、最後の手段
        self._check_cancel()

        # 0) ウィンドウ / スマホ単体: WindowCapture で一定間隔フレームを中継する
        self._wincap = None
        if s.source == "window":
            self._start_window_capture(ffmpeg, s)
        elif s.source == "phone":
            canvas = window_output_size(1280, 720, s.height)
            wc = WindowCapture(ffmpeg, 0, s.fps, s.height, canvas=canvas, idle_frame=self._render_idle(ffmpeg, canvas),
                               phone_main=True)
            wc.start()
            self._track_owned(wc.stop)
            self._wincap = wc
            self._phone_token = secrets.token_urlsafe(16)
            self._log(f"スマホカメラ単体配信を準備中 ({wc.w}×{wc.h})")
        elif s.source == "monitor" and (s.live_switch or self._blackout_on):
            self._start_switchable_monitor(ffmpeg, s)             # 自動ブラックアウトにも、映像を差し替えられる中継が、要る
        self._require_protected_capture(s)
        if self._wincap is not None:
            self.warnings.pop("blackout", None)
            self._blackout_tick()                                  # 最初のフレームを出す前に、見せたくないウィンドウが開いていないか、確かめる
            threading.Thread(target=self._blackout_loop, args=(self._gen,), daemon=True).start()       # そのあとも、準備中から、見張り続ける

        # 1) MediaMTX(使用中のポートに当たったときは、別のポートでやり直す)
        self._start_mediamtx(s, mtx)

        # 1.5) HLS 中継(クッキー不要の HLS として公開する)
        # 短いセグメント(0.5s)でも再生リストが 3 秒以上になるよう下限を確保しつつ、
        # 1.0s/音楽モードでも 3 区間(3.0 秒窓)に絞って Cloudflare 経由の遅延を最小化する。
        hls_keep = (max(LOW_LATENCY_SEGMENTS, math.ceil(3.0 / max(0.25, s.segment)))
                    if s.low_latency else 0)
        self._link_token = secrets.token_urlsafe(12) if s.link_token else ""
        try:
            px = HlsProxy("0.0.0.0" if s.lan else "127.0.0.1", self.ports.hls, self.ports.internal,
                          hls_keep, token=self._link_token)
            self._track_owned(px.close)
            self._proxy = px
            self._sync_proxy_phone()
        except OSError as e:
            raise RuntimeError(f"HLS 用のポート {self.ports.hls} を開けません({e})") from e

        # 2) ffmpeg(GPU エンコーダが開けないときは、次の候補に自動で切り替える)
        f = None
        last_error = ""
        for i, enc in enumerate(candidates):
            self._check_cancel()
            f = self._spawn_ffmpeg(ffmpeg, s, enc, loop_info)
            time.sleep(1.5)  # 起動確認(すぐ落ちる = 入力・エンコーダの問題)
            if f.poll() is None:
                # 起動しても、映像が HLS として取得できない組み合わせがある(例: IDR を出さないエンコーダ)。実際に確かめる。
                if self._wait_hls_ready(f):
                    if i > 0:
                        self.warnings["encoder"] = f"エンコーダを {candidates[0]} から {enc} に切り替えました。"
                    break
                if f.poll() is None:
                    last_error = "映像を作れましたが、配信サーバーに届きませんでした。エンコーダとの相性かもしれません。"
                    self._log(f"エンコーダ {enc}: {last_error}")
                    self._kill_ffmpeg()
                    f = None
                    continue
            last_error = explain_ffmpeg_failure(list(self.tail), s)
            self._log(f"エンコーダ {enc} で失敗: {last_error}")
            self._kill_ffmpeg()
            f = None
            if "ウィンドウ" in last_error or "画面を取り込め" in last_error:
                break  # エンコーダを変えても直らない
        if f is None:
            if get_updater().active_dir("ffmpeg") and should_roll_back_ffmpeg(last_error, ffmpeg, candidates[0]):
                get_updater().mark_bad("ffmpeg")        # 更新した FFmpeg では、どのエンコーダも動かなかった: 元に戻す
                last_error = "更新した部品が動かなかったため、元の版に戻しました。もう一度、始めてください。 " + last_error
            raise RuntimeError(last_error or "配信を開始できませんでした。")
        self._ffmpeg_ctx = (ffmpeg, s, enc, loop_info)

        if s.source == "music":
            threading.Thread(target=self._music_guard, args=(self._gen,), daemon=True).start()

        # 3) URL
        ip = lan_ip()
        urls = {
            "local_rtsp": f"rtspt://127.0.0.1:{self.ports.rtsp}/{STREAM_PATH}",
            "local_hls": f"http://127.0.0.1:{self.ports.hls}/{self._hls_rel()}",
        }
        if s.lan:
            urls["lan_rtsp"] = f"rtspt://{ip}:{self.ports.rtsp}/{STREAM_PATH}"
            urls["lan_hls"] = f"http://{ip}:{self.ports.hls}/{self._hls_rel()}"
        self.urls = urls

        # 3.5) VRChat のワールド移動の見張り(任意。読むだけ)
        if s.world_watch:
            self._start_world_watch()

        # 4) Cloudflare Tunnel
        if s.tunnel:
            self._start_tunnel()

        # 5) Pinggy(RTSP・低遅延。任意)
        if s.rtsp_tunnel:
            self._start_rtsp_tunnel()

        # 6) TopazChat(任意)
        if s.topaz:
            self._start_topaz()

        # 7) 録画・リプレイバッファ(任意)
        if s.record or s.replay_seconds:
            self._start_recording(s)

    def _start_tunnel(self) -> Optional[subprocess.Popen]:
        cf = component_exe("cloudflared")
        if not cf.exists():
            self.tunnel_state = "failed"
            self.warnings["tunnel"] = "外部公開用のプログラム(cloudflared.exe)が見つかりません。"
            return None
        self._log("外部公開の接続を準備中…")
        self.tunnel_state = "connecting"
        self._tunnel_started = time.time()
        self._tunnel_candidate = ""
        self._tunnel_base = ""
        self._tunnel_seq += 1                                      # 古い公開の確認(前のトンネルのもの)が、あとから、書き込まないように
        self._tunnel_publishing = False
        p = self._popen("cloudflared", [
            str(cf), "tunnel", "--no-autoupdate", "--protocol", "http2",
            "--url", f"http://127.0.0.1:{self.ports.hls}"])

        gen = self._gen
        self._pump("cloudflared", p.stderr, lambda line: self._on_tunnel_line(line, gen))
        self._pump("cloudflared", p.stdout)
        return p

    def _on_tunnel_line(self, line: str, gen: int) -> None:
        """cloudflared の出力から、リンクの名前と「接続の確立」を読み取る。

        リンクの名前は、接続が確立する数秒前に出力される。その時点で共有すると、VRChat などが
        「530(トンネル未接続)」を受け取り、プレイヤーが数回の再試行で諦めてしまう(実機で確認)。
        そのため、接続が確立し、外部から実際に取得できると確かめてから、リンクを公開する。"""
        log.info("[cloudflared] %s", line)
        if " ERR " in line or "error" in line.lower():
            self._cf_errors.append(line[-300:])                   # 失敗の原因の分類に使う(S9)
        m = TRYCLOUDFLARE_RE.search(line)
        if m and not self._tunnel_candidate:
            self._tunnel_base = m.group(0)
            self._tunnel_candidate = f"{m.group(0)}/{self._hls_rel()}"
        if "Registered tunnel connection" in line and self._tunnel_candidate and not self._tunnel_publishing:
            self._tunnel_publishing = True
            threading.Thread(
                target=self._publish_tunnel, args=(self._tunnel_candidate, gen),
                kwargs={"seq": self._tunnel_seq, "dns_prewait": True}, daemon=True,
            ).start()

    def _start_world_watch(self) -> None:
        with self._world_lock:
            if self._world is not None:
                return
            try:
                w = vrcworld.WorldWatcher(self._on_world, folder=self._world_dir)
                w.count = self._world_count                         # 入れ直しても、回数は、続きから(画面の「知らせた回数」と、ずれないように)
                w.start()
            except Exception:  # noqa: BLE001  (読めなくても、配信は続ける)
                log.exception("ワールド移動の見張りを始められません")
                return
            self._track_owned(w.stop)
            self._world = w

    def _stop_world_watch(self) -> None:
        with self._world_lock:
            w, self._world = self._world, None
        if w is not None:
            w.stop()

    def _on_world(self) -> None:
        w = self._world
        if w is None:                                               # 止めたあとに、届いたもの
            return
        self._world_at = time.time()
        self._world_count = w.count
        self._log("ワールドが変わりました")                         # ワールドの名前は、記録しない

    def _world_view(self) -> dict:
        w = self._world
        return {"on": w is not None, "found": bool(w is not None and w.found), "count": self._world_count, "at": int(self._world_at)}

    def set_world_watch(self, enabled: bool) -> tuple[bool, str]:
        """ワールド移動の見張りを、入り切りする(配信中でも)。"""
        self._set_settings(world_watch=bool(enabled))
        if self.phase in ("starting", "live"):
            if enabled:
                self._start_world_watch()
            else:
                self._stop_world_watch()
        return True, ("ワールドの移動を、知らせます" if enabled else "ワールドの移動の見張りを、止めました")

    def _stream_procs(self) -> list:
        """配信のために、このアプリが起動して、動いているプロセス(ffmpeg・配信サーバー・外部公開・ウィンドウの取り込み)。"""
        out = []
        for p in list(self._procs.values()):
            if p is not None and p.poll() is None:
                out.append(p)
        wc = self._wincap
        proc = getattr(wc, "proc", None) if wc is not None else None
        if proc is not None and proc.poll() is None and all(proc is not q for q in out):
            out.append(proc)
        return out

    def _perf_view(self) -> dict:
        """配信が使っている CPU(PC 全体に対する割合)と、優先度の設定。2 秒以上あけて測り直す。"""
        low = bool(self.settings.low_priority) if self.settings is not None else False
        if self.phase != "live":
            self._cpu_last, self._cpu_at, self._cpu_pct = {}, 0.0, None
            return {"cpu_pct": None, "low_priority": low}
        now = time.monotonic()
        if now - self._cpu_at >= 2.0:
            cur: dict = {}
            for key, proc in [(os.getpid(), None)] + [(getattr(p, "pid", id(p)), p) for p in self._stream_procs()]:
                v = process_cpu_seconds(proc)
                if v is not None:
                    cur[key] = v
            if self._cpu_at and now > self._cpu_at:
                used = sum(max(0.0, v - self._cpu_last[pid]) for pid, v in cur.items() if pid in self._cpu_last)
                self._cpu_pct = round(min(100.0, used / (now - self._cpu_at) / max(1, os.cpu_count() or 1) * 100), 1)
            self._cpu_last, self._cpu_at = cur, now
        return {"cpu_pct": self._cpu_pct, "low_priority": low}

    def set_low_priority(self, enabled: bool) -> tuple[bool, str]:
        """配信用のプロセスの優先度を、通常 / 通常より低い、に切り替える(配信中でも)。次に起動するプロセスにも、引き継ぐ。"""
        global _LOW_PRIORITY
        _LOW_PRIORITY = bool(enabled)
        self._set_settings(low_priority=bool(enabled))
        n = 0
        if self.phase in ("starting", "live"):
            for p in self._stream_procs():
                if set_process_priority(p, bool(enabled)):
                    n += 1
        self._log("配信用のプロセスを、" + ("通常より低い優先度にしました" if enabled else "通常の優先度に戻しました"))
        return True, ("ゲームを優先します(配信用のプロセスを、低い優先度にしました)" if enabled else "通常の優先度に戻しました")

    def _hls_rel(self) -> str:
        """視聴リンクの、ホスト名より後ろ(合言葉つきなら、<合言葉>/live/index.m3u8)。"""
        return (f"{self._link_token}/" if self._link_token else "") + f"{STREAM_PATH}/index.m3u8"

    def rotate_link(self) -> tuple[bool, str]:
        """視聴リンクの合言葉を作り直す。古いリンクは、すぐに、見られなくなる(配信は、止まらない)。合言葉なしで始めた配信も、これで、つけられる。
        外部公開の名前(trycloudflare.com の部分)は、そのまま。Pinggy(低遅延)・TopazChat は、別のリンクなので、変わらない。"""
        with self._link_lock:
            proxy = self._proxy
            if self.phase != "live" or proxy is None:
                return False, "配信中だけ、使えます"
            tok = secrets.token_urlsafe(12)
            proxy.token = tok                                       # 先に切り替える(この瞬間から、古いリンクは、404)
            self._link_token = tok
            rel = self._hls_rel()
            with self._lock:
                urls = dict(self.urls)
                for k in ("local_hls", "lan_hls"):
                    m = re.match(r"(https?://[^/]+)/", urls.get(k, ""))
                    if m:
                        urls[k] = f"{m.group(1)}/{rel}"
                if self._tunnel_base:
                    self._tunnel_candidate = f"{self._tunnel_base}/{rel}"
                    if "public_hls" in urls:
                        urls["public_hls"] = self._tunnel_candidate
                self.urls = urls
                self.warnings["url_changed"] = "リンクを作り直しました。古いリンクは、使えません。新しいリンクを、共有し直してください。"
        self._log("視聴リンクを作り直しました")
        extra = "(低遅延の RTSP や TopazChat のリンクは、別なので、変わりません)" if (self.urls.get("public_rtsp") or self.urls.get("topaz_rtsp")) else ""
        return True, "リンクを作り直しました。古いリンクは、見られなくなりました" + extra

    @staticmethod
    def _flush_dns_cache() -> None:
        try:
            ctypes.windll.dnsapi.DnsFlushResolverCache()
        except Exception:  # noqa: BLE001
            pass

    def _wait_doh_ready(self, url: str, gen: int, seq: Optional[int], max_wait: float = 28.0) -> Optional[bool]:
        """trycloudflare.com の新規ホスト名が Cloudflare 権威 DNS(1.1.1.1 DoH) に反映されるまで待つ。
        反映前に OS/ルーターの DNS へ問い合わせると NXDOMAIN が 60 秒間ネガティブキャッシュされて
        外部公開の確認が失敗する現象を防ぐ。
        戻り値: True = 名前が見えた、False = 待つ間ずっと「名前がない」(Cloudflare 側で作られていない)、None = 分からない。"""
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
        if not host or not host.endswith(".trycloudflare.com"):
            return None
        missing = False
        deadline = time.monotonic() + max_wait
        doh_url = f"https://1.1.1.1/dns-query?name={urllib.parse.quote(host)}&type=A"
        while time.monotonic() < deadline:
            if self._gen != gen or self.phase not in ("starting", "live") or (seq is not None and seq != self._tunnel_seq):
                return None
            try:
                req = urllib.request.Request(doh_url, headers={"Accept": "application/dns-json", "User-Agent": "VRChatScreenShare/1.0"})
                with urllib.request.urlopen(req, timeout=3) as r:  # noqa: S310 (Cloudflare DoH 固定 IP)
                    data = json.loads(r.read(8192).decode("utf-8", "replace"))
                if data.get("Status") == 0 and data.get("Answer"):
                    time.sleep(0.5)
                    return True
                missing = missing or data.get("Status") == 3
            except Exception:  # noqa: BLE001
                time.sleep(3.0)
                return None
            time.sleep(0.8)
        return False if missing else None

    def _probe_public(self, url: str) -> bool:
        """外部から見たときと同じ経路(インターネット経由)で、プレイリストを取得できるか。"""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VRChatScreenShare/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 (自分が発行したリンクのみ)
                ok = r.status == 200 and r.read(16).startswith(b"#EXTM3U")
                if not ok:
                    self._last_probe_err = f"HTTP {r.status}"
                return ok
        except urllib.error.URLError as e:
            self._last_probe_err = f"{type(e.reason).__name__}: {e.reason}"
            if isinstance(e.reason, socket.gaierror):
                self._flush_dns_cache()
            return False
        except Exception as e:  # noqa: BLE001
            self._last_probe_err = f"{type(e).__name__}: {e}"
            return False

    def _publish_tunnel(self, url: str, gen: int, interval: float = 1.0, timeout: float = 68.0,
                        grace: float = 1.5, seq: Optional[int] = None, dns_prewait: bool = False) -> None:
        """リンクが外部から取得できるようになるまで待ち、取得できたら公開する(画面に出し、コピーできるようにする)。"""
        self._last_probe_err = ""
        end = time.time() + timeout
        if dns_prewait and self._wait_doh_ready(url, gen, seq) is False:
            # 実機(2026-12): 名前が、Cloudflare の権威 DNS に何分も載らないことがある。待っても無駄なので、すぐ作り直す
            self._last_probe_err = CF_NAME_MISSING
            end = 0.0
        while time.time() < end:
            if self._gen != gen or self.phase not in ("starting", "live") or (seq is not None and seq != self._tunnel_seq):
                return
            if self._tunnel_base and url.startswith(self._tunnel_base):
                url = f"{self._tunnel_base}/{self._hls_rel()}"        # 待っている間に、リンクを作り直したら、新しい方で確かめる
            if self._probe_public(url):
                time.sleep(grace)  # 世界中の Cloudflare の窓口に行き渡るのを少し待つ
                with self._lock:
                    if self._gen != gen or (seq is not None and seq != self._tunnel_seq):
                        return
                    if self._tunnel_base and url.startswith(self._tunnel_base):
                        url = f"{self._tunnel_base}/{self._hls_rel()}"
                    self.urls["public_hls"] = url
                    self.tunnel_state = "ok"
                    self._tunnel_probe_at = time.monotonic()
                    self._tunnel_ok_at = time.monotonic()
                    self._tunnel_probe_fails = 0
                    self.warnings.pop("tunnel", None)
                    if self._tunnel_restarts:
                        self.warnings["url_changed"] = "外部リンクが変わりました。新しいリンクを共有し直してください。"
                        self._emit_tunnel_event("recovered")
                self._log("外部リンクを確認しました")
                return
            time.sleep(interval)
        if self._gen == gen and (seq is None or seq == self._tunnel_seq):
            detail = f" ({self._last_probe_err})" if getattr(self, "_last_probe_err", "") else ""
            self._log(f"外部リンクを確認できませんでした{detail}")
            if dns_prewait and self.phase == "live" and self._tunnel_restarts < 2:
                self._log("新しい外部公開リンクで再試行します")
                self._restart_tunnel()
                return
            self.tunnel_state = "failed"
            self.tunnel_fail_kind, why = classify_tunnel_failure(list(self._cf_errors), getattr(self, "_last_probe_err", ""))
            self.warnings["tunnel"] = why + " 5 分ごとに、自動で再接続を試し続けます。"
            self._tunnel_slow_retry_at = time.time() + TUNNEL_SLOW_RETRY_SEC   # これが無いと、二度と試さなかった
            self._emit_tunnel_event("failed")

    # -- ホットキー・画面のボタンからの操作(mute / hide / replay) --
    def toggle_mute(self) -> tuple[bool, str]:
        """音のミュートの切り替え(取り込む音を、無音と、元の音の間で、入れ替える。配信は、止まらない)。"""
        with self._audio_lock:                                      # 2 つの操作(ホットキーとボタン等)が、重ならないように
            if self.phase != "live" or self.settings is None:
                return False, "配信中ではありません"
            if not self._muted:
                prev = self.settings.audio_device
                ok, err = self.change_audio("", _mute=True)
                if ok:
                    self._mute_prev, self._muted = prev, True
                return ok, ("ミュートしました" if ok else err)
            ok, err = self.change_audio(self._mute_prev, _mute=True)
            if ok:
                self._muted = False
            return ok, ("ミュートを解除しました" if ok else err)

    def _require_protected_capture(self, s: Settings) -> None:
        """自動ブラックアウトがオンなのに、映像を差し替えられない取り込み方式になったら、開始をやめる。"""
        if self._blackout_on and s.source in ("monitor", "window") and self._wincap is None:
            # 保護をオンにした人の画面を、保護なしで公開しない(fail-closed)
            raise RuntimeError("見せたくないウィンドウの自動ブラックアウトを使える取り込み方式で始められませんでした。"
                               "保護なしで配信しないよう、開始をやめました。別の画面・ウィンドウを選ぶか、"
                               "「プライバシー」の自動ブラックアウトをオフにしてから始めてください。")

    def _audio_hidden(self) -> bool:
        """映像を隠している間(手動・自動ブラックアウト)は、音も無音にする。"""
        return self._hidden

    def toggle_hide(self) -> tuple[bool, str]:
        """ウィンドウ配信の映像を、待機の画像(なければ黒)に、隠す/戻す。見せたくないものが映りそうなときの、緊急用。"""
        wc = self._wincap
        if self.phase != "live" or wc is None:
            return False, "「隠す」は、ウィンドウ配信か、「配信中に切り替えられるようにする」をオンにした画面配信のときだけ使えます"
        if not self._hidden:
            return self._do_hide(wc)
        if self._blackout_on and self._blackout_hit_now(wc) is not None:       # 手動で隠している間に、見せたくないウィンドウが開いていても、同じ(戻した瞬間に、映ってしまう)
            return False, "見せたくないウィンドウが、まだ開いているので、映像を戻せません。閉じるか、「プライバシー」のルールから外してください"
        return self._do_unhide(wc)

    def _do_hide(self, wc: WindowCapture, auto: bool = False) -> tuple[bool, str]:
        hwnd = wc.hwnd
        scope_all = self._live_monitor is not None or _on_monitor(wc)
        self._hide_epoch += 1                                     # 戻している最中の処理が、「隠す」と重なったことに、気づけるように
        self._hidden = True                                       # 先に、旗を立てる(見守りと、取り替えは、これを見て、何もしない)
        wc.hold = True
        try:
            if getattr(wc, "pip_hwnd", 0) or getattr(wc, "pip_camera", ""):  # 重ねている窓/カメラは、外す(隠している間は、見守りが止まり、戻すときに、見せたくない窓やカメラが、映りかねない)
                was_phone_pip = getattr(wc, "pip_camera", "") == phonecam.PHONE_CAMERA_ID
                wc.clear_pip()
                self._pip_title = ""
                if was_phone_pip and not getattr(wc, "phone_main", False):
                    # A3: スマホ PiP を解除した場合は次回再開時に新しい QR トークンを発行し、古いトークンの再利用を防ぐ
                    self._phone_token = ""
                self.warnings["pip"] = "映像を隠したので、ピクチャ・イン・ピクチャを外しました"
            self._sync_proxy_phone()
            wc.show_idle()
        except Exception:  # noqa: BLE001
            log.exception("映像を隠せません")
            self._hidden, wc.hold = False, False
            return False, "映像を隠せませんでした"
        self._hidden_hwnd = hwnd or self._hidden_hwnd
        self._blackout_all = scope_all
        if auto:
            self._auto_hidden = True
        else:
            self._manual_hide = True                              # 手動で隠した: 見せたくないウィンドウが閉じても、自動では、戻さない
        if auto and self._follow_info:
            self._follow_info = {"title": "", "exe": "", "waiting": False}      # 隠した、見せたくないウィンドウの、タイトルを、画面に残さない
        return True, "映像を隠しました"

    def _do_unhide(self, wc: WindowCapture) -> tuple[bool, str]:
        """隠していた映像を、戻す。戻す前に、見せたくないウィンドウが、まだ開いていないか確かめ、戻している最中に、「隠す」が重なったら、隠したままにする。"""
        with self._hide_lock:
            if not self._hidden:
                return True, "映像を戻しました"
            epoch = self._hide_epoch                                  # 先に控える(確認の間に、「隠す」・見せたくないウィンドウの検出が、あれば、わかるように)
            lm = self._live_monitor
            dim = self._probe_monitor(lm, self._live_monitor_dim) if lm is not None else None       # 時間がかかる確認は、隠したまま、先に済ませる
            if self._blackout_on and self._blackout_hit_now(wc) is not None:
                return False, "見せたくないウィンドウが、まだ開いています"
            wc.hold = False
            try:
                if lm is not None:
                    wc.retarget_monitor(lm, *dim)
                elif getattr(wc, "phone_main", False):
                    wc._launch()
                elif self._follower is None and self._hidden_hwnd:           # 追従なし: 元のウィンドウに戻す(追従あり: 次の見守りで、戻る)
                    try:
                        wc.retarget(self._hidden_hwnd)
                    except (RuntimeError, OSError):
                        if window_exists(self._hidden_hwnd):
                            raise
                        if self._hide_epoch != epoch:
                            wc.hold = True
                            return False, "映像を、隠したままにしました"
                        # 元のウィンドウが、閉じられた: 隠す旗を下ろして、ふつうの「ウィンドウが閉じた」の扱いにする(見守りが、配信を止める)
                        self._hidden, self._auto_hidden, self._manual_hide, self._hidden_hwnd = False, False, False, 0
                        return True, "元のウィンドウは、閉じられました"
            except (RuntimeError, OSError):
                wc.hold = True
                return False, "元の画面を取り込めませんでした" if lm is not None else "元のウィンドウを取り込めませんでした"
            if self._hide_epoch != epoch or (self._blackout_on and self._blackout_hit_now(wc) is not None):
                # 戻している最中に、「隠す」が重なった・見せたくないウィンドウが、開いた: 隠したままにする(取り込みを、また止める)
                wc.hold = True
                try:
                    wc.show_idle()
                except Exception:  # noqa: BLE001
                    log.exception("映像を隠し直せません")
                return False, "映像を、隠したままにしました"
            if lm is not None:
                self._follow_info = {"title": self._monitor_label(lm), "exe": "", "waiting": False}        # 隠していた間、空にしていた表示を、戻す
            self._hidden, self._auto_hidden, self._manual_hide, self._hidden_hwnd = False, False, False, 0           # 戻し終えてから、旗を下ろす
            self._sync_proxy_phone()
            return True, "映像を戻しました"

    # -- 見せたくないウィンドウの、自動ブラックアウト --
    def set_blackout(self, enabled: bool, rules: list) -> bool:
        """配信中にも、ルールを、変えられる(「あ、これ映ってしまう」と思ったときに、すぐ、足せるように)。
        いまの取り込みが、映像を差し替えられない方式(従来の画面の取り込みなど)なら、効かない: False を返す(次の配信から、効く)。"""
        self._blackout_rules = list(rules)
        self._blackout_on = bool(enabled and rules)
        self._set_settings(blackout=bool(enabled), blackout_rules=list(rules))
        running = self.phase in ("starting", "live")
        usable = (self._wincap is not None or not running or self.phase == "starting"          # 準備中は、これから、取り込みが、作られる
                  or (self.settings is not None and self.settings.source not in ("monitor", "window")))
        if self._blackout_on and not usable:
            self.warnings["blackout"] = "この配信は、映像を差し替えられない方式で始めたので、いまは、自動ブラックアウトを使えません。次の配信から、使えます。"
        else:
            self.warnings.pop("blackout", None)                    # 使える・切った: 前の警告を、残さない
        if running and self._wincap is not None:
            try:
                self._blackout_tick()
            except Exception:  # noqa: BLE001
                log.exception("自動ブラックアウトの確認に失敗")
        return usable

    def is_blackout_window(self, win: dict) -> bool:
        """見せたくないウィンドウか(映してはいけない)。"""
        return self._blackout_on and any(follow.matches_loose(r, win) for r in self._blackout_rules)

    def _blackout_hit(self, wins: list, wc: WindowCapture) -> Optional[dict]:
        """いま、隠すべきウィンドウ(見せたくないウィンドウのうち、映ってしまうもの)。
        画面を映しているときは、画面のどこかに開いていれば(どのディスプレイかは、見分けず、安全側に)。
        ウィンドウを映しているときは、映しているウィンドウが、それに当たるときだけ(ほかのウィンドウは、映らない)。"""
        if self._hidden:
            scope_all, targets = self._blackout_all, {self._hidden_hwnd}
        else:
            scope_all = self._live_monitor is not None or _on_monitor(wc)
            targets = {wc.hwnd, getattr(wc, "pip_hwnd", 0) or 0}                  # 重ねている窓(ピクチャ・イン・ピクチャ)も、映る
        for w in wins:
            if (scope_all or w["hwnd"] in targets) and self.is_blackout_window(w):
                return w
        return None

    def _blackout_hit_now(self, wc: WindowCapture) -> Optional[dict]:
        """いま、この瞬間の、一覧で確かめる(手動で戻す・画面を切り替えるなど、すぐ判断が要るとき)。"""
        return self._blackout_hit(list_window_infos(OWN_WINDOW_TITLES, relaxed=True), wc)

    def _forbidden_visible(self) -> bool:
        """見せたくないウィンドウが、画面のどこかに開いているか(画面を映す前の確認)。"""
        return self._blackout_on and any(self.is_blackout_window(w) for w in list_window_infos(OWN_WINDOW_TITLES, relaxed=True))

    @staticmethod
    def _rule_label(rule: dict) -> str:
        """画面・ログに出す、ルールの名前。タイトルの一部が、名前に入っていたら、出さない(タイトルそのものが、見せたくない内容かもしれない)。"""
        if rule.get("title"):                                        # タイトルで指定したルールは、名前に、タイトルの一部が、入っているかもしれない(以前の保存を含む): 一般の名前だけ
            stem = follow._clean_text(str(rule.get("exe") or "").removesuffix(".exe"), 20)
            return f"{stem or 'ウィンドウ'}(タイトルで指定)"
        return follow._clean_text(rule.get("label") or rule.get("exe") or "", 30) or "ウィンドウ"

    def _blackout_tick(self) -> None:
        wc = self._wincap
        if wc is None:
            return
        if not self._blackout_on:
            if self._auto_hidden and not self._manual_hide:        # 機能を切ったら、自動で隠していたものを、戻す(戻せなければ、自動で隠している印のまま)
                ok, _msg = self._do_unhide(wc)
                if ok:
                    self._log("自動ブラックアウトを切ったので、映像を戻しました")
            return
        wins = list_window_infos(OWN_WINDOW_TITLES, relaxed=True)     # 小さなポップアップ・ツールウィンドウ・タイトルのないウィンドウも、含める
        hit = self._blackout_hit(wins, wc)
        now = time.monotonic()
        if hit is not None:
            self._blackout_seen = now
            if self._hidden:
                self._hide_epoch += 1                              # 隠している間に、見つけた: 「戻す」の途中なら、それが、気づけるように
            if not self._hidden:
                rule = next((r for r in self._blackout_rules if follow.matches_loose(r, hit)), {})
                self._blackout_label = self._rule_label(rule)
                ok, _msg = self._do_hide(wc, auto=True)
                self._log("見せたくないウィンドウが開いたので、映像を隠しました" if ok else "映像を隠せませんでした")
        elif self._auto_hidden and not self._manual_hide and self._hidden and now - self._blackout_seen >= BLACKOUT_CLEAR_SEC:
            ok, _msg = self._do_unhide(wc)
            if ok:
                self._log("見せたくないウィンドウが閉じたので、映像を戻しました")

    def _blackout_loop(self, gen: int) -> None:
        while self._gen == gen and self.phase in ("starting", "live"):          # 配信の準備中も、見張る(最初の映像が出る前に、開かれても、間に合うように)
            try:
                self._blackout_tick()
                if self._blackout_fails:
                    self._blackout_fails = 0
                    self.warnings.pop("blackout_error", None)
            except Exception:  # noqa: BLE001  (確認の失敗で、配信を止めない)
                self._throttled_exception("blackout", "自動ブラックアウトの確認で例外")
                self._blackout_fails += 1
                if self._blackout_fails >= 5 and self._blackout_on:
                    self.warnings["blackout_error"] = ("自動ブラックアウトが動いていません。見せたくないウィンドウを開く前に、"
                                                       "「映像を隠す」を押すか、配信を止めてください。")
            time.sleep(BLACKOUT_POLL_SEC if self._blackout_on else 0.5)

    def _blackout_view(self) -> dict:
        return {"on": self._blackout_on, "active": bool(self._auto_hidden and self._hidden), "label": self._blackout_label,
                "rules": len(self._blackout_rules)}

    def _quiet_target(self) -> str:
        """「PC では鳴らさない」の対象: いま音を取り込んでいるアプリ(アプリ単位で取り込んでいるときだけ)。"""
        fd = self._feeder
        return fd.exe if isinstance(fd, ProcessFeeder) and self.phase == "live" else ""

    def set_quiet(self, mode: str, device: Optional[str] = None) -> None:
        """「PC では鳴らさない」を変える。配信中なら、すぐ見直す。"""
        kw: dict = {"quiet_local": mode}
        if device is not None:
            kw["quiet_device"] = device
        self._set_settings(**kw)
        if self.phase == "live":
            s = self.settings
            threading.Thread(target=lambda: self._quiet.tick(s.quiet_local, self._quiet_target(), s.quiet_device),
                             daemon=True).start()

    def quiet_view(self) -> dict:
        return {"mode": self.settings.quiet_local if self.settings else "auto", **self._quiet.status}

    def control(self, action: str) -> tuple[bool, str]:
        if action == "mute":
            return self.toggle_mute()
        if action == "hide":
            return self.toggle_hide()
        if action == "replay":
            ok, why = self.save_replay()
            return ok, ("リプレイを保存しています…" if ok else why)
        if action in ("lyrics_earlier", "lyrics_later"):
            return self.nudge_lyrics(-LYRIC_NUDGE_SEC if action == "lyrics_earlier" else LYRIC_NUDGE_SEC)
        return False, "不明な操作です"

    # -- 録画・リプレイバッファ(OBS の「録画」「リプレイバッファ」に相当) --
    def _rec_wanted(self) -> bool:
        return self.phase in ("starting", "live") and not self._cancel

    def _start_recording(self, s: Settings) -> None:
        out_dir = recorder.videos_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.warnings["rec"] = f"録画の保存先を作れません({e.__class__.__name__})。録画は、しません。"
            return
        if recorder.free_bytes(out_dir) < recorder.MIN_FREE_BYTES:
            self.warnings["rec"] = "ビデオフォルダの空きが、1 GB 未満です。録画は、しません。"
            return
        if s.replay_seconds:
            self._replay_dir = paths.instance_dir() / "replay"
            shutil.rmtree(self._replay_dir, ignore_errors=True)
            self._replay_dir.mkdir(parents=True, exist_ok=True)
            threading.Thread(target=self._replay_housekeeping, args=(self._gen, s.replay_seconds), daemon=True).start()
        self._rec_started_at = time.time()
        self._rec.start()

    def _spawn_recorder(self):
        ctx, s = self._ffmpeg_ctx, self.settings
        if ctx is None or s is None:
            raise OSError("本体の配信が、まだありません")
        out = None
        if s.record:
            suffix = f"-{self._rec_parts + 1}" if self._rec_parts else ""
            out = recorder.record_path(recorder.videos_dir(), suffix=suffix)
            self._rec_file = out.name
        ring = self._replay_dir if s.replay_seconds else None
        args = recorder.build_args(ctx[0], self.ports.rtsp, out, ring)
        log.info("recorder: %s", " ".join(args[1:]))
        p = self._popen("recorder", args, cwd=str(ring) if ring else None)
        self._pump("recorder", p.stderr, lambda line: log.info("[recorder] %s", line[:300]))
        self._pump("recorder", p.stdout)
        return p

    def _rec_tick(self) -> None:
        ev = self._rec.tick(self.phase == "live")
        if ev == "ok":
            self.warnings.pop("rec", None)
            self._log("録画を始めました: " + (self._rec_file if self.settings and self.settings.record else "リプレイバッファのみ"))
        elif ev == "down":
            self._rec_parts += 1                         # 続きは、新しいファイルに書く(前のファイルは、そのまま残る)
            self.warnings["rec"] = "録画が途切れたため、続きを新しいファイルに書きます…"
        elif ev == "failed":
            self.warnings["rec"] = "録画を続けられません。ビデオフォルダの空き・書き込みの権限を確認してください。配信は、続いています。"

    def _replay_housekeeping(self, gen: int, seconds: int) -> None:
        """リプレイの輪の、古いファイルを消す(2 秒ごとに、保存したい秒数 + 余裕より古いものを消す)。"""
        d = self._replay_dir
        while d is not None and self._gen == gen and self.phase in ("starting", "live"):
            recorder.prune(d, seconds)
            time.sleep(2.0)

    def save_replay(self) -> tuple[bool, str]:
        """いまの、直近 N 秒を、MP4 に保存する(再エンコードなし)。戻り値: (受け付けた, 理由)。保存は、裏で行う。"""
        s = self.settings
        if self.phase != "live" or s is None or not s.replay_seconds or self._replay_dir is None:
            return False, "リプレイバッファが、オンではありません(「設定」の「録画」で、秒数を選んでください)"
        if self._rec.state != "ok":
            return False, "録画の準備が、まだ、できていません"
        with self._lock:                                            # ホットキーの連打・ボタンと、重ならないように(検査と、印を付けるのを、一度に)
            if self._replay_busy:
                return False, "保存中です"
            files = recorder.select_replay(recorder.ring_files(self._replay_dir), s.replay_seconds)
            if not files:
                return False, "保存できる映像が、まだ、ありません"
            self._replay_busy = True
            gen = self._gen
        threading.Thread(target=self._save_replay_worker, args=(files, gen), daemon=True).start()
        return True, ""

    def _save_replay_worker(self, files: list, gen: Optional[int] = None) -> None:
        ctx = self._ffmpeg_ctx
        gen = self._gen if gen is None else gen
        lst = None
        try:
            out_dir = recorder.videos_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            if ctx is None or recorder.free_bytes(out_dir) < recorder.MIN_FREE_BYTES:
                raise OSError("空きが足りません")
            lst = paths.instance_dir() / f"replay_list_{threading.get_ident()}_{time.time_ns()}.txt"     # 保存ごとに、別の名前
            lst.write_text(recorder.concat_list_text(files), encoding="utf-8")
            out = recorder.replay_path(out_dir)
            r = subprocess.run(recorder.concat_args(ctx[0], lst, out), capture_output=True, timeout=120, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
                raise OSError(r.stderr.decode("utf-8", "replace")[-120:] or "ffmpeg が失敗しました")
            if self._gen == gen:                                    # 保存している間に、配信が止まって、次の配信が始まっていたら、その状態は、書き換えない
                self._replay_last = out.name
                self._replay_error = ""
                self._replay_saved += 1
            self._log(f"リプレイを保存しました: {out.name}")
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            log.exception("リプレイの保存に失敗")
            if self._gen == gen:
                self._replay_error = "保存できませんでした。ビデオフォルダの空きと、書き込みの権限を確認してください。"
            self._log(f"リプレイを保存できませんでした: {e.__class__.__name__}")
        finally:
            if lst is not None:
                try:
                    lst.unlink()
                except OSError:
                    pass
            if self._gen == gen:
                self._replay_busy = False

    def _rec_view(self) -> dict:
        s = self.settings
        on = bool(s and (s.record or s.replay_seconds))
        return {"on": on, "state": self._rec.state if on else "off", "recording": bool(s and s.record and self._rec.state == "ok"),
                "file": self._rec_file if (s and s.record) else "", "elapsed": int(time.time() - self._rec_started_at) if (on and self._rec.state == "ok") else 0,
                "replay": s.replay_seconds if s else 0, "saving": self._replay_busy, "saved": self._replay_saved, "last": self._replay_last,
                "error": self._replay_error}

    # -- TopazChat(VRChat 向けの低遅延サービス。720p まで) --
    def _topaz_key(self) -> str:
        key = topaz.clean_key(self.settings.topaz_key) if self.settings else ""
        if key:
            return key
        if not self._topaz_auto_key:                                # キーが空なら、この配信だけの、推測されにくいキー
            self._topaz_auto_key = "vrcss" + secrets.token_hex(8)
        return self._topaz_auto_key

    def _topaz_fallback_tick(self, s: "Settings") -> None:
        """外部公開(Cloudflare)のリンクが、TOPAZ_FALLBACK_SEC 秒、出ないままなら、代わりに TopazChat で配信する。
        実機(2026-12): Cloudflare の一時公開の名前が、何分も DNS に載らず、リンクが出なかった。
        あとでリンクが出ても、TopazChat は止めない(そのリンクを貼った人が、見られなくならないように)。"""
        if s.topaz or self._topaz_auto:
            return
        if self.tunnel_state == "ok":
            self._tunnel_down_since = 0.0
            return
        now = time.time()
        if not self._tunnel_down_since:
            self._tunnel_down_since = now
            return
        if now - self._tunnel_down_since < TOPAZ_FALLBACK_SEC:
            return
        self._topaz_auto = True
        self._log("外部公開のリンクが出ないため、代わりに TopazChat で配信します")
        self.warnings["topaz"] = "外部公開のリンクが出ないため、代わりに TopazChat のリンク(720p)を用意しています…"
        self._start_topaz()

    def _start_topaz(self) -> None:
        """本体の配信(ローカルの MediaMTX)を、別の ffmpeg で読み、720p・2 Mbps 以下にして、TopazChat へ送る。"""
        key, ctx = self._topaz_key(), self._ffmpeg_ctx
        if self.phase not in ("starting", "live"):
            return                                                  # 停止したあとに、始めない
        if not key:
            self.topaz_state = "failed"
            self._tp_fails = MAX_TOPAZ_FAILS
            self.warnings["topaz"] = "TopazChat の配信キーが、空か、使えない文字を含んでいます(使えるのは、英数字・_・- の 64 文字まで)。「設定」の「公開」で入力してください。"
            return
        if ctx is None:
            return
        ffmpeg, _s, enc, _loop = ctx
        with self._lock:
            if self.phase not in ("starting", "live"):
                return
            self._tp_gen += 1
            tg, gen = self._tp_gen, self._gen
            self.topaz_state = "connecting"
            self._tp_started = time.time()
            self._tp_ok_at = 0.0
            self.urls.pop("topaz_rtsp", None)
        args = topaz.build_args(ffmpeg, enc, self.ports.rtsp, key)
        self._log("TopazChat への送信を準備中…")
        log.info("topaz: %s", scrub_secret(" ".join(args[1:]), key))
        try:
            p = self._popen("topaz", args)
        except OSError as e:
            log.exception("TopazChat 用の ffmpeg を起動できません")
            with self._lock:
                if self._gen == gen:                                 # 起動している間に、配信が止まっていたら、状態は、書かない
                    self.topaz_state = "failed"
                    self._tp_fails = MAX_TOPAZ_FAILS
                    self.warnings["topaz"] = f"TopazChat への送信を始められませんでした({e.__class__.__name__})。ほかのリンクは、そのまま使えます。"
            return
        with self._lock:
            stale = self._gen != gen or self.phase not in ("starting", "live")
        if stale:
            self._stop_topaz_proc()
            return
        self._pump("topaz", p.stderr, lambda line: self._on_topaz_line(line, gen, tg, key))
        self._pump("topaz", p.stdout)

    def _on_topaz_line(self, line: str, gen: int, tg: int, key: str) -> None:
        line = scrub_secret(line[:4096], key)[:500]               # 配信キーは、ログに残さない(切り詰める前に伏せる。境界をまたぐキーが、半端に残らないように)
        log.info("[topaz] %s", line)
        if self._gen == gen and self._tp_gen == tg:
            self._tp_tail.append(line)

    def _stop_topaz_proc(self) -> None:
        self._tp_gen += 1
        old = self._procs.pop("topaz", None)
        if old is not None:
            if old.poll() is None:
                try:
                    old.kill()
                except Exception:
                    pass
            _close_pipes(old)

    def _watch_topaz(self) -> None:
        """TopazChat への送信を見守る。切れたら、つなぎ直す(本体の配信が、音の切り替えなどで、やり直されたときも、これで戻る)。"""
        if self.phase != "live":
            return                                                  # 停止中・停止後は、何も書き換えない
        now = time.time()
        if self._tp_retry_at:
            if now >= self._tp_retry_at:
                self._tp_retry_at = 0.0
                self._start_topaz()
            return
        if self.topaz_state == "failed" and self._tp_fails >= MAX_TOPAZ_FAILS:
            return
        p = self._procs.get("topaz")
        if p is None:
            return
        if p.poll() is None:
            if self.topaz_state == "connecting" and now - self._tp_started >= TOPAZ_OK_SEC:
                key = self._topaz_key()
                self._tp_ok_at = now
                self.topaz_state = "ok"
                self.urls["topaz_rtsp"] = topaz.rtsp_url(key)
                self.warnings.pop("topaz", None)
                self._log("TopazChat へ送信中です")
            elif self.topaz_state == "ok" and self._tp_fails and now - self._tp_ok_at >= TOPAZ_STABLE_SEC:
                self._tp_fails = 0
            return
        worked = self.topaz_state == "ok" and now - self._tp_ok_at >= TOPAZ_STABLE_SEC
        self._log("TopazChat への送信が止まりました" + (f"({' / '.join(self._tp_tail)})" if self._tp_tail else ""))
        self._stop_topaz_proc()
        self.urls.pop("topaz_rtsp", None)
        if worked:
            self._tp_fails = 0
            delay = 2.0
            self.warnings["topaz"] = "TopazChat への送信が切れました。つなぎ直しています…"
        else:
            self._tp_fails += 1
            if self._tp_fails >= MAX_TOPAZ_FAILS:
                self.topaz_state = "failed"
                self.warnings["topaz"] = ("TopazChat に送れません。配信キーと、インターネット接続を確認してください"
                                          "(TopazChat 側で、映像の配信が止まっていることもあります)。ほかのリンクは、そのまま使えます。")
                return
            delay = min(3.0 * self._tp_fails, 15.0)
            self.warnings["topaz"] = "TopazChat に接続しています…"
        self.topaz_state = "connecting"
        self._tp_retry_at = now + delay

    # -- Pinggy(RTSP・低遅延の外部公開) --
    def _start_rtsp_tunnel(self) -> None:
        ssh = pinggy.find_ssh()
        if not ssh:
            self.rtsp_state = "failed"
            self._rt_fails = MAX_RTSP_TUNNEL_FAILS
            self.warnings["rtsp_tunnel"] = ("低遅延の外部公開には、Windows の「OpenSSH クライアント」が必要です。"
                                            "「設定」→「システム」→「オプション機能」で追加してください。")
            return
        self._rt_gen += 1
        rg, gen = self._rt_gen, self._gen
        self.urls.pop("public_rtsp", None)             # 古い接続のリンクを、残さない
        self.rtsp_state = "connecting"
        self._rt_started = time.time()
        self._rt_expires = 0.0
        self._rt_life = pinggy.LIFETIME_SEC
        self._rt_publishing = False
        self._log("低遅延の外部公開(Pinggy)を準備中…")
        try:
            kh, askpass = pinggy.write_support_files(paths.instance_dir())
            p = self._popen("pinggy", pinggy.build_command(ssh, kh, self.ports.rtsp), env=pinggy.build_env(askpass))
        except OSError as e:
            # 起動できなかった(権限・ディスク・ウイルス対策ソフト等)。配信そのものは続ける
            log.exception("ssh を起動できません")
            self.rtsp_state = "failed"
            self._rt_fails = MAX_RTSP_TUNNEL_FAILS
            self.warnings["rtsp_tunnel"] = f"低遅延の外部公開を始められませんでした({e.__class__.__name__})。ほかのリンクは、そのまま使えます。"
            return
        with self._lock:
            if self._gen != gen or self.phase not in ("starting", "live"):    # 起動している間に、配信が止まった
                stale = True
            else:
                stale = False
        if stale:
            self._stop_rtsp_proc()
            return
        handler = lambda line: self._on_rtsp_line(line, gen, rg)  # noqa: E731
        self._pump("pinggy", p.stdout, handler)
        self._pump("pinggy", p.stderr, handler)

    def _on_rtsp_line(self, line: str, gen: int, rg: int) -> None:
        line = line[:500]                         # 出力は、相手のサーバーが書く。長さを制限する(ログ・メモリを埋められないように)
        log.info("[pinggy] %s", line)
        if self._gen != gen or self._rt_gen != rg:
            return
        self._rt_tail.append(line)
        # 鍵の不一致は、接続の途中でだけ起きる。つながったあとに同じ文言が届いても(相手のサーバーが書ける)、動いている接続は切らない
        if self.rtsp_state == "connecting" and pinggy.HOSTKEY_FAIL_RE.search(line):
            # 鍵が合わない相手には、つながない(なりすましの可能性)。再試行もしない
            self._rt_fails = MAX_RTSP_TUNNEL_FAILS
            self.rtsp_state = "failed"
            # M18: 鍵は、Pinggy が正規に入れ替えたときも変わる(そのときは、アプリの更新で新しい鍵を入れる)
            self.warnings["rtsp_tunnel"] = ("Pinggy のサーバーの鍵が、想定と違います。安全のため、接続しませんでした。"
                                            "Pinggy が鍵を正規に変えた可能性もあります。アプリを最新にしてください。"
                                            "最新でも直らないときは、ネットワークの途中で通信が書き換えられている恐れがあります。")
            self._stop_rtsp_proc()
            return
        life = pinggy.parse_lifetime(line)
        if life and 300 <= life <= 24 * 3600:      # 出力は、相手のサーバーが書く。極端な値は、信用しない
            self._rt_life = life
        hp = pinggy.parse_url(line) if self.rtsp_state == "connecting" else None
        if hp:
            with self._lock:                      # 標準出力と標準エラーの、2 つの読み取りが、同時に同じリンクを見ても、公開は 1 回
                if self._rt_publishing:
                    return
                self._rt_publishing = True
            threading.Thread(target=self._publish_rtsp, args=(hp, gen, rg), daemon=True).start()

    def _probe_rtsp(self, host: str, port: int) -> bool:
        """外から見たときと同じ経路で、RTSP のサーバー(MediaMTX)に届くか。"""
        try:
            with socket.create_connection((host, port), timeout=6) as c:
                c.settimeout(6)
                c.sendall(f"OPTIONS rtsp://{host}:{port}/{STREAM_PATH} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
                return c.recv(64).startswith(b"RTSP/1.0 200")
        except OSError:
            return False

    def _publish_rtsp(self, hp: tuple[str, int], gen: int, rg: int, interval: float = 1.0, timeout: float = 30.0) -> None:
        """リンクが、外から実際につながるようになるまで待ち、つながったら公開する。"""
        host, port = hp
        end = time.time() + timeout
        while time.time() < end:
            if self._gen != gen or self._rt_gen != rg or self.phase not in ("starting", "live"):
                return
            if self._probe_rtsp(host, port):
                with self._lock:
                    if self._gen != gen or self._rt_gen != rg or self.rtsp_state != "connecting":
                        return
                    self.urls["public_rtsp"] = pinggy.rtsp_url(host, port, STREAM_PATH)
                    self.rtsp_state = "ok"
                    self._rt_ok_at = time.time()
                    self._rt_expires = self._rt_ok_at + self._rt_life
                    self._rt_changes += 1
                    self.warnings.pop("rtsp_tunnel", None)
                    if self._rt_published_once:
                        self.warnings["rtsp_url_changed"] = ("低遅延リンクが変わりました。見ている人に、新しいリンクを伝えてください。")
                    self._rt_published_once = True
                self._log("低遅延リンクを確認しました(Pinggy)")
                return
            time.sleep(interval)
        # 公開できなかった: 監視(_watch_rtsp)が、つなぎ直す

    def _stop_rtsp_proc(self) -> None:
        self._rt_gen += 1                          # この接続の、遅れて届く出力・公開を、無効にする
        old = self._procs.pop("pinggy", None)
        if old is not None:
            if old.poll() is None:
                try:
                    old.kill()
                except Exception:
                    pass
            _close_pipes(old)

    def _watch_rtsp(self) -> None:
        """Pinggy の接続を見守る。無料枠は 60 分で切れるので、切れたら、つなぎ直す(リンクは変わる)。"""
        now = time.time()
        if self._rt_retry_at:
            if now >= self._rt_retry_at:
                self._rt_retry_at = 0.0
                if self.phase == "live":
                    self._start_rtsp_tunnel()
            return
        if self.rtsp_state == "failed" and self._rt_fails >= MAX_RTSP_TUNNEL_FAILS:
            return
        p = self._procs.get("pinggy")
        if p is None:
            return
        # 公開できたあとの切れ(60 分ごと)は、失敗に数えない。ただし、公開してすぐ切れる(つながっては切れる)ときは、失敗に数えて、待つ時間を延ばす
        worked = self._rt_expires > 0 and now - self._rt_ok_at >= RTSP_STABLE_SEC
        if p.poll() is not None:
            why = "exit"
        elif self._rt_expires > 0 and now >= self._rt_expires:
            why = "expired"
            worked = True                      # 期限まで続いた = 正常(60 分ごとの切れ)
        elif self.rtsp_state == "connecting" and now - self._rt_started > RTSP_TUNNEL_TIMEOUT_SEC:
            why = "timeout"
        else:
            return
        self._log(f"低遅延の外部公開: {why}" + (f"({' / '.join(self._rt_tail)})" if why != "expired" and self._rt_tail else ""))
        self._stop_rtsp_proc()
        self.urls.pop("public_rtsp", None)
        self._rt_expires = 0.0
        if worked:
            self._rt_fails = 0
            delay = 1.0
            self.warnings["rtsp_tunnel"] = "低遅延リンクが切れました。つなぎ直しています…(新しいリンクに変わります)"
        else:
            self._rt_fails += 1
            if self._rt_fails >= MAX_RTSP_TUNNEL_FAILS:
                self.rtsp_state = "failed"
                self.warnings["rtsp_tunnel"] = ("低遅延の外部公開に接続できません。インターネット接続を確認してください。"
                                                "ほかのリンクは、そのまま使えます。")
                return
            delay = min(3.0 * self._rt_fails, 10.0)
            self.warnings["rtsp_tunnel"] = "低遅延の外部公開に接続しています…"
        self.rtsp_state = "connecting"
        self._rt_retry_at = now + delay

    def _on_progress(self, line: str) -> None:
        if "=" in line:
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip()
            self.stats[k] = v
            if k == "out_time_us" and v.isdigit():
                now, val = time.time(), int(v) / 1e6
                self._out_samples.append((now, val))
                if val > self._out_last_val:
                    self._out_last_val, self._out_advanced_at = val, now

    def _throttled_exception(self, key: str, msg: str) -> None:
        """M12: 例外を記録する。同じ key は 60 秒に 1 回だけ(残りは debug)。except の中で呼ぶ。"""
        now = time.monotonic()
        if now - self._exc_log_at.get(key, -1e9) >= 60.0:
            self._exc_log_at[key] = now
            log.exception(msg)
        else:
            log.debug(msg, exc_info=True)

    def _output_stalled(self, now: Optional[float] = None) -> bool:
        """出力済みの長さが FFMPEG_STALL_SEC 秒以上増えていないか。作り直し・再開の途中は、見ない。"""
        if self._resync_busy or "restart" in self.warnings or not self._out_advanced_at:
            return False
        return (now if now is not None else time.time()) - self._out_advanced_at > FFMPEG_STALL_SEC

    def _instant_speed(self, window: float = 8.0) -> Optional[float]:
        """直近 window 秒の処理速度(1.0 = 実時間どおり)。十分なデータがなければ None。

        ffmpeg の speed= は、起動からの累積の平均なので、起動時に遅れる(音声の待ち、最初のフレームなど)と、
        その後ずっと 1 未満に見える(誤って「負荷が高い」と判断してしまう)。そのため、直近の増え方で測る。"""
        samples = list(self._out_samples)
        if len(samples) < 6:
            return None
        t_end = samples[-1][0]
        recent = [x for x in samples if t_end - x[0] <= window]
        if len(recent) < 6 or recent[-1][0] - recent[0][0] < window * 0.6:
            return None
        dt = recent[-1][0] - recent[0][0]
        return (recent[-1][1] - recent[0][1]) / dt if dt > 0 else None

    # -- 監視 --
    def _watch(self, gen: int) -> None:
        """監視を続ける。思わぬ例外で監視が止まると、ffmpeg が止まっても、だれも気づかない(配信中のまま)ので、受け止めて続ける。"""
        while self._gen == gen and self.phase == "live":
            try:
                self._watch_loop(gen)
                return
            except Exception:  # noqa: BLE001
                self._throttled_exception("watch", "配信の監視で例外(監視を続けます)")
                time.sleep(0.7)

    def _browser_policy_tick(self, wc) -> None:
        """映している窓(重ねている窓も)が Chrome・Edge・Brave なら、隠れても描き続ける設定を入れる(アプリを閉じるときに戻す)。"""
        s, bp = self.settings, getattr(self, "_browser_policy", None)
        if s is None or not s.browser_keep_drawing or bp is None or bp.declined:
            return
        seen = getattr(self, "_policy_seen", None)
        if seen is None:
            seen = self._policy_seen = set()
        main = getattr(wc, "hwnd", 0) if getattr(wc, "monitor", -1) < 0 else 0
        for hwnd in (main, getattr(wc, "pip_hwnd", 0)):
            if not hwnd or hwnd in seen:
                continue
            exe = window_process(hwnd)[1].lower()
            if not exe:
                continue                                       # プログラム名が、まだわからない: 次の見回りで、もう一度調べる
            seen.add(hwnd)
            if exe in browserpolicy.BROWSERS:
                threading.Thread(target=self._apply_browser_policy, args=(exe,), daemon=True).start()
        self._recheck_browser_policy(bp)

    POLICY_RECHECK_SEC = 15.0

    def _recheck_browser_policy(self, bp) -> None:
        """入れた設定が、配信中に戻っていたら(閉じたばかりの古い方のアプリの確認に、あとから「はい」が押された等)、
        ブラウザごとに 1 度だけ入れ直す(何度も戻されるときに、確認を出し続けない)。"""
        ok = getattr(self, "_policy_ok", {})
        now = time.monotonic()
        if not ok or now < getattr(self, "_policy_check_at", 0.0):
            return
        self._policy_check_at = now + self.POLICY_RECHECK_SEC
        for exe, redone in list(ok.items()):
            if not redone and not bp.applied(exe):
                ok[exe] = True
                log.info("ブラウザの設定が、配信中に戻されたため、入れ直します: %s", exe)
                threading.Thread(target=self._apply_browser_policy, args=(exe,), daemon=True).start()

    BROWSER_ASK_MSG = ("ブラウザが隠れても映像が止まらないよう、Windows の確認を出しています。"
                       "タスクバーで点滅しているときは、開いて「はい」を押してください(アプリを閉じるときに、元に戻します)。")

    def _apply_browser_policy(self, exe: str) -> None:
        self.warnings["browser"] = self.BROWSER_ASK_MSG
        try:
            r = self._browser_policy.ensure(exe)
        except Exception:  # noqa: BLE001
            log.exception("ブラウザの設定を入れられません")
            r = "failed"
        if r == "busy":
            return                                            # 先に出した確認の答えを待っている(その結果で、知らせを書き換える)
        self.warnings.pop("browser", None)
        if r in ("applied", "already"):
            getattr(self, "_policy_ok", {}).setdefault(exe, False)   # 配信中に戻されていないか、見回りで確かめる
        if r == "applied":
            self._log("ブラウザが隠れても止まらないよう、設定を入れました(アプリを閉じるときに、元に戻します)")
        elif r == "declined":
            self.warnings["browser"] = "許可されなかったため、ブラウザが、ほかの窓に完全に隠れると、映像が止まります(次の配信で、もう一度聞きます)。"
        elif r == "failed":
            self.warnings["browser"] = "ブラウザが隠れても止まらない設定を、入れられませんでした。ブラウザが完全に隠れると、映像が止まります。"

    def set_browser_keep_drawing(self, enabled: bool) -> tuple[bool, str]:
        """隠れたブラウザも描き続ける設定を、使うかどうか(配信中でも)。オフにしても、入れた分は、アプリを閉じるときに戻す。"""
        self._set_settings(browser_keep_drawing=bool(enabled))
        if enabled:
            self._policy_seen = set()                         # いま映しているブラウザにも、すぐ入れる
            return True, "ブラウザが隠れても、映し続けます"
        self.warnings.pop("browser", None)
        return True, "オフにしました(入れた設定は、アプリを閉じるときに元に戻します)"

    def tidy_browser_policy(self) -> None:
        """起動のときに、戻し終えた控えを片付ける(確認は出さない)。"""
        self._browser_policy.tidy()

    def restore_browser_policy(self) -> bool:
        """アプリを閉じるときに、ブラウザの設定を元に戻す(入れていなければ、何もしない)。"""
        return self._browser_policy.restore()

    def _watch_audio_device(self) -> None:
        """M11: PC の出力デバイスの音を取り込んでいて、そのデバイスが無くなった(抜いた・切り替えた)ら、知らせて、取り直す。"""
        fd = self._feeder
        if type(fd) is not LoopbackFeeder or fd._stream is None:
            return
        try:
            active = bool(fd._stream.is_active())
        except Exception:  # noqa: BLE001
            active = False
        if active or time.monotonic() - self._audio_lost_at < 30.0:
            return
        self._audio_lost_at = time.monotonic()
        self.warnings["audio"] = "音を取り込んでいた出力デバイスが使えなくなりました。いまの既定のデバイスで取り直しています…"
        self._log("音声デバイスが使えなくなったため、取り直します")
        threading.Thread(target=self.change_audio, args=(AUTO_AUDIO,), daemon=True).start()

    PERF_SAMPLE_SEC = 5.0
    PERF_LOG_SEC = 30.0

    def _perf_tick(self, speed: Optional[float], flush: bool = False) -> None:
        """診断レポート用: 5 秒ごとに、速さ・CPU・GPU・上りを測り、30 秒ごとに「性能:」の 1 行をログに残す(report.format_perf)。
        flush=True(「カクついた」を押したとき)は、その時点までの分を、すぐに 1 行にする(カクついた瞬間の前後を、細かく見られるように)。"""
        with self._perf_lock:
            now = time.monotonic()
            if not flush and now - self._perf_sample_at < self.PERF_SAMPLE_SEC:
                return
            self._perf_sample_at = now
            if self._sysload is None:
                self._sysload = report.SystemLoad()
            load = self._sysload.sample(exclude_pids=[os.getpid()] + [p.pid for p in self._stream_procs()])
            px, wc = self._proxy, self._wincap
            st = self.stats

            def num(k: str) -> int:
                try:
                    return int(float(st.get(k, "0")))
                except (ValueError, TypeError, OverflowError):
                    return 0
            cur = (getattr(px, "sent_bytes", 0), getattr(px, "seg_reqs", 0), getattr(wc, "drops", 0) if wc is not None else 0,
                   getattr(wc, "frames", 0) if wc is not None else 0, num("drop_frames"), num("dup_frames"))
            new = {"t0": now, "base": cur, "speed": [], "cpu": [], "app": [], "gpu": [], "enc": []}
            a = self._perf_acc
            if a is None:
                self._perf_acc = new
                return
            for k, v in (("speed", speed), ("cpu", load.get("cpu")), ("app", self._perf_view().get("cpu_pct")),
                         ("gpu", load.get("gpu")), ("enc", load.get("gpu_enc"))):
                if v is not None:
                    a[k].append(v)
            dt = now - a["t0"]
            if dt < (3.0 if flush else self.PERF_LOG_SEC):
                return
            d = [c - b if c >= b else c for c, b in zip(cur, a["base"])]    # 中継・取り込み・圧縮を作り直すと、0 から数え直しになる
            ctx = self._ffmpeg_ctx
            s = ctx[1] if ctx else self.settings
            seg = max(0.5, float(getattr(s, "segment", 1.0) or 1.0))
            avg = lambda xs: sum(xs) / len(xs) if xs else None                # noqa: E731
            e = {"speed": avg(a["speed"]), "speed_min": min(a["speed"]) if a["speed"] else None, "cpu": avg(a["cpu"]),
                 "cpu_app": avg(a["app"]), "gpu": avg(a["gpu"]), "gpu_enc": avg(a["enc"]),
                 "up_mbps": d[0] * 8 / dt / 1e6, "viewers": round(d[1] / (dt / seg)), "drops": d[2],
                 "cap_fps": (d[3] / dt) if wc is not None else None, "enc_drop": d[4], "enc_dup": d[5],
                 "quality": f"{s.height}p{s.fps} {s.bitrate_kbps}k" if s else "- -", "enc": ctx[2] if ctx else "-"}
            self._log(report.format_perf(e))
            self._perf_last = {"viewers": e["viewers"], "up_mbps": round(e["up_mbps"], 1)}
            self._perf_acc = new

    def mark_stutter(self) -> bool:
        """使う人が「カクついた」を押した: 印をログに残し、その時点までの記録を、すぐに 1 行にする(診断レポートが、この前後を調べる)。"""
        if self.phase != "live":
            return False
        self._log(report.STUTTER_MARK)
        try:
            self._perf_tick(self._instant_speed(), flush=True)
        except Exception:  # noqa: BLE001
            self._throttled_exception("stutter", "カクつきの印で例外")
        return True

    def _watch_loop(self, gen: int) -> None:
        """ffmpeg / MediaMTX の異常終了、外部公開の切断、PC の負荷を監視する。"""
        while self._gen == gen and self.phase == "live":
            mt = self._procs.get("mediamtx")
            if mt is not None and mt.poll() is not None:
                self.error = "配信サーバーが停止したため、配信を終了しました。"
                self._log(self.error)
                threading.Thread(target=self.stop, daemon=True).start()
                return

            wc = self._wincap
            if wc is not None and self._follower is not None:
                try:
                    self._follow_tick()
                except Exception:  # noqa: BLE001  (追従の不具合で、配信の監視を止めない)
                    self._throttled_exception("watch1", "ウィンドウの追従で例外")
            elif wc is not None and (getattr(wc, "pip_hwnd", 0) or getattr(wc, "pip_camera", "")) and not self._hidden:
                try:
                    with self._follow_lock:                          # 追従しないときも、重ねている窓の見守りは、する
                        if self.phase == "live" and self._wincap is wc and not self._hidden and not wc.hold:
                            if not wc.capturing:                     # 重ねる窓が原因で、取り込みが止まったかもしれない: 先に外して、主を救う
                                self._drop_pip(wc, "ピクチャ・イン・ピクチャの取り込みが止まったので、外しました")
                            else:
                                self._pip_watch(wc)
                except Exception:  # noqa: BLE001
                    self._throttled_exception("watch2", "ピクチャ・イン・ピクチャの見守りで例外")
            if wc is not None:
                try:
                    self._browser_policy_tick(wc)
                except Exception:  # noqa: BLE001  (設定を入れられなくても、配信の監視は止めない)
                    self._throttled_exception("watch4b", "ブラウザの設定で例外")
            if getattr(wc, "phone_main", False) and not self._hidden and not wc.capturing:
                try:
                    wc._launch()
                except Exception:  # noqa: BLE001
                    self._throttled_exception("watch3", "スマホカメラ受信デコーダの再起動に失敗")
            if self._follower is None and wc is not None and not getattr(wc, "phone_main", False) and not self._hidden and self._capture_dead(wc):
                self.error = "配信が止まりました。選んだウィンドウが閉じられたか、取り込めなくなりました。ウィンドウを開き直して、もう一度始めてください。"
                self._log(self.error)
                threading.Thread(target=self.stop, daemon=True).start()
                return
            ff = self._procs.get("ffmpeg")
            if ff is not None and ff.poll() is not None and not self._resync_busy:
                msg = explain_ffmpeg_failure(list(self.tail), self.settings or Settings())
                if self._try_restart_ffmpeg(gen, msg):
                    continue
                self.error = "配信が止まりました。" + msg
                self._log(self.error)
                threading.Thread(target=self.stop, daemon=True).start()
                return
            if ff is not None and ff.poll() is None and self._output_stalled():
                # S3: ffmpeg は生きているのに、映像を出さなくなった(画面は「配信中」のまま、視聴者だけ止まる)
                if self._try_restart_ffmpeg(gen, f"映像の出力が {FFMPEG_STALL_SEC:.0f} 秒以上止まっていました"):
                    continue
                self.error = "配信が止まりました。映像の出力が止まったまま、再開できませんでした。もう一度始めてください。"
                self._log(self.error)
                threading.Thread(target=self.stop, daemon=True).start()
                return
            s = self.settings
            if s and s.tunnel:
                cf = self._procs.get("cloudflared")
                if cf is not None and cf.poll() is not None and not getattr(self, "_tunnel_restarting", False):
                    self._restart_tunnel(async_wait=True)
                elif (self.tunnel_state == "connecting" and time.time() - self._tunnel_started > TUNNEL_TIMEOUT_SEC
                      and not getattr(self, "_tunnel_restarting", False)):
                    # M17: 「接続中」のまま固まったら、失敗として止めず、つなぎ直す(回数の上限のあとは、5 分ごと)
                    err = getattr(self, "_last_probe_err", "")
                    self._log("外部公開の接続が終わらないため、つなぎ直します" + (f" ({err})" if err else ""))
                    self._restart_tunnel(async_wait=True)
                elif (self.tunnel_state == "failed" and time.time() >= getattr(self, "_tunnel_slow_retry_at", float("inf"))
                      and not getattr(self, "_tunnel_restarting", False)):
                    self._tunnel_slow_retry_at = float("inf")
                    self._tunnel_restarts = MAX_TUNNEL_RESTARTS - 1         # 1 回だけ試す(失敗すれば、また 5 分後)
                    self._restart_tunnel(async_wait=True)
                else:
                    try:
                        self._watch_tunnel_health(gen)
                    except Exception:  # noqa: BLE001
                        self._throttled_exception("watch4", "外部公開の死活監視で例外")

            if s and (s.record or s.replay_seconds):
                try:
                    self._rec_tick()
                except Exception:  # noqa: BLE001
                    self._throttled_exception("watch5", "録画の監視で例外")
            if s and s.tunnel:
                try:
                    self._topaz_fallback_tick(s)
                except Exception:  # noqa: BLE001
                    self._throttled_exception("watch6b", "TopazChat への切り替えで例外")
            if s and (s.topaz or self._topaz_auto):
                try:
                    self._watch_topaz()
                except Exception:  # noqa: BLE001
                    self._throttled_exception("watch6", "TopazChat の監視で例外")
            if s and s.rtsp_tunnel:
                try:
                    self._watch_rtsp()
                except Exception:  # noqa: BLE001  (低遅延リンクの不具合で、配信の監視(ffmpeg の自動再開など)を止めない)
                    self._throttled_exception("watch7", "低遅延の外部公開の監視で例外")

            speed = self._instant_speed()
            if speed is not None and speed < 0.85:
                self.warnings["load"] = "PC の負荷が高く、映像が遅れています。「設定」の「画質」を「自動」にするか、画質を下げてください。原因は「診断」の「診断レポート」で見分けられます。"
            else:
                self.warnings.pop("load", None)
            try:
                self._watch_adaptive_bitrate(gen, speed)
            except Exception:  # noqa: BLE001
                self._throttled_exception("watch8", "自動ビットレート調整で例外")
            try:
                self._watch_auto_quality(gen, speed)
            except Exception:  # noqa: BLE001
                self._throttled_exception("watch8b", "画質の自動調整で例外")
            try:
                self._perf_tick(speed)
            except Exception:  # noqa: BLE001  (記録の不具合で、配信の監視を止めない)
                self._throttled_exception("watch8c", "性能の記録で例外")
            try:
                self._watch_audio_device()
            except Exception:  # noqa: BLE001
                self._throttled_exception("audio_device", "音声デバイスの監視で例外")
            try:
                self._watch_av_sync(gen)
            except Exception:  # noqa: BLE001
                self._throttled_exception("watch9", "音ズレ監視で例外")
            time.sleep(0.7)

    def _emit_tunnel_event(self, kind: str) -> None:
        with self._lock:
            self._tunnel_event_seq += 1
            self._tunnel_event_kind = kind

    def _probe_local_hls(self) -> bool:
        """ローカルの HLS 中継(127.0.0.1)が正常に応答しているか(ffmpeg 再起動中の誤検知を防ぐ)。"""
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.ports.hls, timeout=2.0)
            try:
                c.request("GET", "/" + self._hls_rel())
                r = c.getresponse()
                body = r.read(16)
                return r.status == 200 and body.startswith(b"#EXTM3U")
            finally:
                c.close()
        except OSError:
            return False

    def _run_tunnel_probe(self, gen: int, pub: str) -> None:
        try:
            if self._gen != gen or self.phase != "live" or self.tunnel_state != "ok":
                return
            if self._probe_public(pub):
                self._tunnel_probe_fails = 0
                return
            if self._gen != gen or self.phase != "live" or self._resync_busy or "restart" in self.warnings:
                return
            if not self._probe_local_hls():
                # ローカル側が一時的に応答していないだけなので、トンネルを切って URL を変えない
                return
            self._tunnel_probe_fails += 1
            if self._tunnel_probe_fails >= 2:
                self._tunnel_probe_fails = 0
                self._log("外部公開の応答が途絶えたため、自動でつなぎ直します")
                self._restart_tunnel()
        finally:
            self._tunnel_probing = False

    def _watch_tunnel_health(self, gen: int) -> None:
        """cloudflared が生きたまま無応答(ゾンビ状態)になっていないか 45 秒ごとに非同期確認し、2 回連続失敗で自動復帰する。"""
        if self.tunnel_state != "ok" or self._gen != gen or self.phase != "live":
            return
        now = time.monotonic()
        if self._tunnel_ok_at and self._tunnel_restarts > 0 and now - self._tunnel_ok_at >= 300.0:
            self._tunnel_restarts = 0  # 5 分以上安定稼働したら再接続カウンタをリセット
        if self._tunnel_probing or self._resync_busy or "restart" in self.warnings:
            return
        pub = self.urls.get("public_hls", "")
        if not pub:
            return
        if now - self._tunnel_probe_at < 45.0:
            return
        self._tunnel_probe_at = now
        self._tunnel_probing = True
        threading.Thread(target=self._run_tunnel_probe, args=(gen, pub), daemon=True).start()

    def _adaptive_target_kbps(self, step: int) -> int:
        base = max(1200, self._adaptive_base_kbps or (self.settings.bitrate_kbps if self.settings else 4000))
        if step <= 0:
            return base
        if step == 1:
            return max(1500, int((base * 0.65) // 100) * 100)
        return max(1200, int((base * 0.42) // 100) * 100)

    def _watch_adaptive_bitrate(self, gen: int, speed: Optional[float]) -> None:
        """継続的な高負荷(15 秒連続 speed < 0.78)でビットレートを自動で下げ、3 分以上安定したら元へ戻す。
        一時的なゲームロード等の瞬断で ffmpeg を再起動して VRChat プレイヤーを止めないよう慎重に判定する。"""
        s = self.settings
        if not s or not s.adaptive_bitrate or s.preset == "auto" or s.source in ("music", "test") or self._gen != gen or self.phase != "live":
            return
        if self._resync_busy or self._adaptive_busy or self._ffmpeg_ctx is None or speed is None:
            return
        now = time.monotonic()
        if now - self._adaptive_last_change < 60.0:
            return
        if speed < 0.78:
            self._adaptive_good_since = 0.0
            if self._adaptive_bad_since == 0.0:
                self._adaptive_bad_since = now
            elif now - self._adaptive_bad_since >= 15.0 and self._adaptive_step < 2 and now >= self._adaptive_no_drop_until:
                nxt = self._adaptive_step + 1
                target = self._adaptive_target_kbps(nxt)
                if target < self._adaptive_cur_kbps - 200:
                    self._adaptive_bad_since = 0.0
                    self._adaptive_busy = True
                    threading.Thread(target=self._apply_adaptive_bitrate, args=(gen, nxt, target), daemon=True).start()
        elif speed >= 0.98 and self._adaptive_step > 0:
            self._adaptive_bad_since = 0.0
            if self._adaptive_good_since == 0.0:
                self._adaptive_good_since = now
            elif now - self._adaptive_good_since >= 180.0:
                nxt = self._adaptive_step - 1
                target = self._adaptive_target_kbps(nxt)
                self._adaptive_good_since = 0.0
                self._adaptive_no_drop_until = now + 1800.0
                self._adaptive_busy = True
                threading.Thread(target=self._apply_adaptive_bitrate, args=(gen, nxt, target), daemon=True).start()
        else:
            self._adaptive_bad_since = 0.0
            self._adaptive_good_since = 0.0

    def _watch_auto_quality(self, gen: int, speed: Optional[float]) -> None:
        """画質の「自動」: 重さを見て段階を上下する。ほかの作り直しで段階がずれたら、そちらに合わせる。"""
        aq = getattr(self, "_auto", None)
        ctx = self._ffmpeg_ctx
        if aq is None or ctx is None or self._gen != gen or self.phase != "live" or self._resync_busy or self._adaptive_busy:
            return
        now = time.monotonic()
        wc = self._wincap
        cur = auto_level_of(ctx[1])
        if cur is not None and cur != aq.level:
            aq.applied(cur, now)
        if wc is not None and wc.fps != ctx[1].fps:
            wc.set_fps(ctx[1].fps)                           # 取り込みと圧縮の fps を、そろえ直す
        nxt = aq.feed(now, speed, wc.drops if wc is not None else 0)
        if nxt is not None:
            self._adaptive_busy = True
            threading.Thread(target=self._apply_auto_quality, args=(gen, nxt), daemon=True).start()

    def _apply_auto_quality(self, gen: int, level: int) -> bool:
        try:
            with self._audio_lock:
                ctx = self._ffmpeg_ctx
                aq = getattr(self, "_auto", None)
                if self.phase != "live" or self._gen != gen or ctx is None or self._resync_busy or aq is None:
                    return False
                ffmpeg, s_ctx, enc, info_ctx = ctx
                if isinstance(self._feeder, MixFeeder) and isinstance(info_ctx, dict):
                    info_ctx = dict(info_ctx)
                    info_ctx["gains"] = {k: {"vol": v[0], "mute": v[1]} for k, v in self._feeder.gains.items()}
                lv = AUTO_LADDER[level]
                s_new = replace(s_ctx, **lv)
                label = f"{lv['height']}p・{lv['fps']}fps"
                down = level > aq.level
                action = "下げています" if down else "上げています"
                self._resync_busy = True
                self.warnings["restart"] = f"PC の重さに合わせて、画質を {label} に{action}…(1〜2 秒)"
                self._log(f"画質の自動調整: {label}・{lv['bitrate_kbps'] / 1000:.1f} Mbps に{'下げ' if down else '上げ'}ます")
                wc = self._wincap
                ok = False
                try:
                    self._kill_ffmpeg()
                    if self._proxy is not None:
                        self._proxy._cookie = ""
                    if wc is not None:
                        wc.set_fps(lv["fps"])
                    time.sleep(0.5)
                    nf = self._spawn_ffmpeg(ffmpeg, s_new, enc, info_ctx)
                    if self._gen != gen or self.phase != "live":
                        self._kill_ffmpeg()
                        return False
                    time.sleep(0.8)
                    ok = nf.poll() is None and self._wait_hls_ready(nf, timeout=6.0)
                except Cancelled:
                    return False
                finally:
                    self._resync_busy = False
                    self.warnings.pop("restart", None)
                if ok:
                    self._ffmpeg_ctx = (ffmpeg, s_new, enc, info_ctx)
                    aq.applied(level, time.monotonic())
                else:
                    if wc is not None:
                        wc.set_fps(s_ctx.fps)
                    aq.applied(aq.level, time.monotonic())        # 失敗: 段階はそのまま(しばらく様子を見る)
                    self._log("画質の自動調整に失敗したため、元の画質のままにします")
                return ok
        finally:
            self._adaptive_busy = False

    def _auto_view(self) -> dict:
        aq = getattr(self, "_auto", None)
        if aq is None or self.phase != "live":
            return {"on": False}
        lv = AUTO_LADDER[aq.level]
        return {"on": True, "level": aq.level, "height": lv["height"], "fps": lv["fps"], "kbps": lv["bitrate_kbps"]}

    def _apply_adaptive_bitrate(self, gen: int, new_step: int, new_kbps: int) -> bool:
        try:
            with self._audio_lock:
                ctx = self._ffmpeg_ctx
                if self.phase != "live" or self._gen != gen or ctx is None or self._resync_busy:
                    return False
                ffmpeg, s_ctx, enc, info_ctx = ctx
                if isinstance(self._feeder, MixFeeder) and isinstance(info_ctx, dict):
                    info_ctx = dict(info_ctx)
                    info_ctx["gains"] = {k: {"vol": v[0], "mute": v[1]} for k, v in self._feeder.gains.items()}
                prev_step, prev_kbps, prev_ctx = self._adaptive_step, self._adaptive_cur_kbps, ctx
                s_new = replace(s_ctx, bitrate_kbps=new_kbps)
                self._resync_busy = True
                self.warnings["restart"] = f"画質を {new_kbps / 1000:.1f} Mbps に自動調整しています…"
                action = "下げました" if new_step > prev_step else "元に戻しました"
                self._log(f"混雑に合わせて画質(ビットレート)を {new_kbps / 1000:.1f} Mbps に{action}")
                ok = False
                try:
                    self._kill_ffmpeg()
                    if self._proxy is not None:
                        self._proxy._cookie = ""
                    time.sleep(0.5)
                    nf = self._spawn_ffmpeg(ffmpeg, s_new, enc, info_ctx)
                    if self._gen != gen or self.phase != "live":
                        self._kill_ffmpeg()
                        return False
                    time.sleep(0.8)
                    ok = nf.poll() is None and self._wait_hls_ready(nf, timeout=6.0)
                except Cancelled:
                    return False
                finally:
                    self._resync_busy = False
                    self.warnings.pop("restart", None)
                self._adaptive_last_change = time.monotonic()
                if ok:
                    self._ffmpeg_ctx = (ffmpeg, s_new, enc, info_ctx)
                    self._set_settings(bitrate_kbps=new_kbps)
                    self._adaptive_step = new_step
                    self._adaptive_cur_kbps = new_kbps
                    if new_step > 0:
                        self.warnings["adaptive"] = f"混雑を検知したため、ビットレートを {new_kbps / 1000:.1f} Mbps に自動調整しています(安定すると戻ります)。"
                    else:
                        self.warnings.pop("adaptive", None)
                else:
                    self._ffmpeg_ctx = prev_ctx
                    self._adaptive_step = prev_step
                    self._adaptive_cur_kbps = prev_kbps
                    self._log("ビットレートの自動調整に失敗したため、元の設定を維持します")
                return ok
        finally:
            self._adaptive_busy = False

    def _watch_av_sync(self, gen: int) -> None:
        """15 秒ごとに最新 HLS セグメントの映像/音声 PTS 差を軽量計測し、250ms 以上が 2 回連続したら自動で同期を合わせ直す。"""
        now = time.monotonic()
        if self._resync_busy or now - self._av_last_check < 15.0:
            return
        s = self.settings
        if not s or self.phase != "live" or self._gen != gen or not self._ffmpeg_ctx:
            return
        if not self._ffmpeg_ctx[3]:                          # 音声パイプなし
            return
        self._av_last_check = now
        drift = self._probe_local_ts_drift()
        if drift is None:
            return
        self._av_drift_ms = round(drift, 1)
        if abs(drift) >= 250.0:
            self._av_drift_bad += 1
            if self._av_drift_bad >= 2 and now - self._av_last_resync >= 60.0:
                self._log(f"音ズレ(約 {drift:+.0f} ms)を検知したため、自動で同期を合わせ直します")
                # M26: 合わせ直しは数秒かかり、_audio_lock を持つ。監視(配信サーバーの停止・トンネルの死活)を止めないよう、別のスレッドで
                self._av_drift_bad = 0
                threading.Thread(target=self.resync_av, kwargs={"auto": True}, daemon=True, name="av-resync").start()
        else:
            self._av_drift_bad = 0

    def _probe_local_ts_drift(self) -> Optional[float]:
        """ローカル MediaMTX の最新 .ts セグメント先頭(最大 128KB)から映像と音声の PTS 差(ms)を算出する。"""
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.ports.internal, timeout=2.0)
            try:
                c.request("GET", f"/{STREAM_PATH}/index.m3u8?cookieCheck=1", headers={"Cookie": "cookieCheck=1"})
                r = c.getresponse()
                body = r.read().decode("utf-8", "replace")
                if r.status != 200 or not body.startswith("#EXTM3U"):
                    return None
                cookie = ""
                for sc in r.msg.get_all("Set-Cookie") or []:
                    m = re.match(r"hlsSession=([^;\s,]+)", sc)
                    if m:
                        cookie = f"hlsSession={m.group(1)}; cookieCheck=1"
                        break
                child = next((ln.strip() for ln in body.splitlines() if ln.strip() and not ln.startswith("#")), "")
                if not child:
                    return None
                c.request("GET", f"/{STREAM_PATH}/{child}", headers={"Cookie": cookie} if cookie else {})
                r2 = c.getresponse()
                pl = r2.read().decode("utf-8", "replace")
                if r2.status != 200 or not pl.startswith("#EXTM3U"):
                    return None
                segs = [ln.strip() for ln in pl.splitlines() if ln.strip() and not ln.startswith("#") and ln.strip().endswith(".ts")]
                if not segs:
                    return None
                c.request("GET", f"/{STREAM_PATH}/{segs[-1]}", headers={"Cookie": cookie} if cookie else {})
                r3 = c.getresponse()
                if r3.status != 200:
                    r3.read()
                    return None
                chunk = r3.read(131072)
            finally:
                c.close()
            return _ts_av_drift_ms(chunk)
        except OSError:
            return None

    def resync_av(self, auto: bool = False) -> tuple[bool, str]:
        """配信のリンクやビデオプレイヤーの再生を止めずに音声・映像のバッファを再同期し、音ズレを解消する。
        パイプ音声(音楽モード・画面・ウィンドウ配信)では ffmpeg を落とさず音声取り込みのみをその場で入れ替えるため、
        MediaMTX の HLS muxer が途切れず VRChat 側のビデオプレイヤーが停止しない。"""
        with self._audio_lock:
            ctx = self._ffmpeg_ctx
            if self.phase != "live" or ctx is None or self.settings is None:
                return False, "配信中ではありません"
            if self._resync_busy:
                return False, "いま同期を合わせ直しています"
            ffmpeg, s_ctx, enc, info_ctx = ctx
            gen = self._gen
            # ミキサーの最新音量・ミュート状態を引き継ぐ
            if isinstance(self._feeder, MixFeeder) and isinstance(info_ctx, dict):
                info_ctx = dict(info_ctx)
                info_ctx["gains"] = {k: {"vol": v[0], "mute": v[1]} for k, v in self._feeder.gains.items()}
                self._ffmpeg_ctx = (ffmpeg, s_ctx, enc, info_ctx)
            self._resync_busy = True
            f = self._procs.get("ffmpeg")
            can_hot_swap = pipe_format(info_ctx) is not None and f is not None and f.poll() is None and f.stdin is not None
            try:
                wc = self._wincap
                if wc is not None:
                    with wc._lock:
                        q = getattr(wc, "_q", None)
                        if q is not None:
                            q.clear()
                if can_hot_swap:
                    old = self._feeder
                    if old is not None:
                        old.close_out = False          # ffmpeg の標準入力は閉じない(HLS を途切れさせない)
                        old.stop()
                    new = make_feeder(info_ctx, getattr(f.stdin, "buffer", f.stdin), gate=self._audio_hidden)
                    new.start()
                    self._feeder = new
                    ok = f.poll() is None
                else:
                    self.warnings["restart"] = "映像と音声の同期を合わせ直しています…(1〜2 秒)"
                    self._kill_ffmpeg()
                    if self._proxy is not None:
                        self._proxy._cookie = ""
                    time.sleep(0.6)
                    nf = self._spawn_ffmpeg(ffmpeg, s_ctx, enc, info_ctx)
                    if self._gen != gen or self.phase != "live":
                        self._kill_ffmpeg()
                        return False, "配信が止められました"
                    time.sleep(1.0)
                    ok = nf.poll() is None and self._wait_hls_ready(nf, timeout=6.0)
            except Cancelled:
                return False, "配信が止められました"
            finally:
                self._resync_busy = False
                self.warnings.pop("restart", None)
            if not ok:
                return False, "同期を合わせ直せませんでした"
            self._av_resyncs += 1
            self._av_drift_bad = 0
            self._av_drift_ms = 0.0
            self._av_last_resync = time.monotonic()
            self._av_last_check = time.monotonic()
            self._log("映像と音声の同期を合わせ直しました" + ("(自動)" if auto else ""))
            return True, "映像と音声の同期を合わせ直しました"

    MUSIC_LOOK = {"lyric_style": "lyric_style", "music_blur_bg": "blur_bg", "music_visualizer": "visualizer",
                  "music_progress": "show_progress", "music_color_theme": "color_theme",
                  "music_beat_react": "beat_react", "music_transition": "transition"}

    def set_music_look(self, **look: Any) -> None:
        """音楽の画面の見た目(デザイン・演出)を、配信中に変える。次のコマから映る(配信は止まらない)。"""
        look = {k: v for k, v in look.items() if k in self.MUSIC_LOOK}
        self._set_settings(**look)                        # 再生バーのオン・オフは、音楽の見張りも読む
        mc = self._music_canvas
        if mc is not None:
            mc.set_look(**{self.MUSIC_LOOK[k]: v for k, v in look.items()})

    def _set_settings(self, **kw: Any) -> None:
        """M26: settings の一部の値を、ほかの差し替えと取り違えないよう、まとめて書き換える。"""
        with self._settings_lock:
            if self.settings is not None:
                self.settings = replace(self.settings, **kw)

    def set_mix(self, exe: str, vol: Optional[int] = None, mute: Optional[bool] = None) -> bool:
        """配信中に、アプリごとの音量・ミュートを変える。ミキサーで取り込んでいないときは、何もしない(False)。"""
        key = exe.lower()
        with self._settings_lock:
            if self.settings is not None:               # 切り替えや、自動再開のあとも、同じ音量で続けるため
                m = dict(self.settings.mix)
                cur = dict(m.get(key, {"vol": 100, "mute": key in MIX_DEFAULT_MUTED}))
                if vol is not None:
                    cur["vol"] = max(0, min(int(vol), 150))
                if mute is not None:
                    cur["mute"] = bool(mute)
                m[key] = cur
                self.settings = replace(self.settings, mix=m)
        fd = self._feeder
        if isinstance(fd, MixFeeder):
            fd.set_gain(exe, vol, mute)
            return True
        return False

    def change_audio(self, device: str, _from_follow: bool = False, _mute: bool = False) -> tuple[bool, str]:
        """配信中に、取り込む音を切り替える。
        同じ形式の音(アプリ・ミキサー・無音)どうしは、ffmpeg を止めずに、その場で取り替える(映像も音も途切れない)。
        形式が違う(PC の出力デバイス・マイク等)ときだけ、ffmpeg を、数秒、立ち上げ直す。"""
        with self._audio_lock:
            ctx = self._ffmpeg_ctx
            if self.phase != "live" or ctx is None or self.settings is None:
                return False, "配信中ではありません"
            if not _from_follow and not _mute:
                self._muted = False                    # 画面の「音声」で、ユーザーが選び直した: 「ミュート中」では、なくなる
            if not _from_follow:
                self._follow_audio_auto = False        # ユーザーが選んだ音は、追従で、勝手に替えない(「自動」を選べば、_resolve_audio が、また、追従にする)
                if not _mute:
                    self._music_audio_auto = False     # 音楽モードでも手動変更時は SMTC 自動追従を止める(「自動」再選択で復活)
            if self.settings.source == "test":
                return False, "テスト映像では、変えられません"
            ffmpeg, s_old, enc, info_old = ctx
            gen = self._gen
            self._set_settings(audio_device=device)
            req = self.settings
            self.warnings.pop("audio", None)
            s_new, info_new = self._resolve_audio(req, ffmpeg)
            f = self._procs.get("ffmpeg")
            same_pipe = pipe_format(info_old) is not None and pipe_format(info_old) == pipe_format(info_new)
            if same_pipe and f is not None and f.poll() is None:
                old = self._feeder
                if old is not None:
                    old.close_out = False          # 出力(ffmpeg の入力)は、閉じない
                    old.stop()
                new = make_feeder(info_new, f.stdin.buffer, gate=self._audio_hidden)
                new.start()
                self._feeder = new
                self._ffmpeg_ctx = (ffmpeg, s_new, enc, info_new)
                self._log(f"取り込む音を切り替えました: {self.audio_device or 'なし'}")
                return True, ""
            # 形式が違う: ffmpeg を立ち上げ直す
            self._ffmpeg_ctx = (ffmpeg, s_new, enc, info_new)
            self.warnings["restart"] = "取り込む音を切り替えています…(数秒、映像が止まります)"
            try:
                self._kill_ffmpeg()
                time.sleep(1.0)
                nf = self._spawn_ffmpeg(ffmpeg, s_new, enc, info_new)
                if self._gen != gen or self.phase != "live":
                    self._kill_ffmpeg()
                    return False, "配信が止められました"
                time.sleep(1.5)
                ok = nf.poll() is None and self._wait_hls_ready(nf)
            except Cancelled:
                return False, "配信が止められました"
            finally:
                self.warnings.pop("restart", None)
            if not ok:
                return False, "取り込む音を切り替えられませんでした"
            self._log(f"取り込む音を切り替えました(ffmpeg を再開): {self.audio_device or 'なし'}")
            return True, ""

    def _try_restart_ffmpeg(self, gen: int, reason: str) -> bool:
        """配信の途中で ffmpeg だけが止まったとき(一時的な不具合など)、同じ条件で、自動で立ち上げ直す。
        5 分間に 3 回までで、それ以上は、あきらめて、止める。取り込み元が無くなった場合(ウィンドウを閉じた等)は、再開しない。"""
        ctx = self._ffmpeg_ctx
        now = time.time()
        self._ff_restart_times = [t for t in self._ff_restart_times if now - t < 300]
        if ctx is None or len(self._ff_restart_times) >= 3 or "ウィンドウ" in reason or "画面を取り込め" in reason:
            return False
        self._ff_restart_times.append(now)
        n = len(self._ff_restart_times)
        self._log(f"映像の作成が止まったため、自動で再開します({n}/3): {reason}")
        self.warnings["restart"] = "映像が一時的に止まったため、再開しています…"
        ffmpeg, s, enc, loop_info = ctx
        try:
            self._kill_ffmpeg()
            time.sleep(1.0)               # 配信サーバーが、前の配信元の切断に気づくのを待つ
            f = self._spawn_ffmpeg(ffmpeg, s, enc, loop_info)
            if self._gen != gen or self.phase != "live":
                self._kill_ffmpeg()       # 再開している間に、止める操作があった
                return True
            time.sleep(1.5)
            ok = f.poll() is None and self._wait_hls_ready(f)
        except Cancelled:
            return True
        except Exception:  # noqa: BLE001
            log.exception("ffmpeg の自動再開に失敗")
            return False
        if self._gen != gen or self.phase != "live":
            self._kill_ffmpeg()
            return True
        if not ok:
            # 立ち上がらなかった(または、まだ配信サーバーに届かない)。止まったプロセスは、監視の対象に残してあるので、
            # 次の巡回で、もう一度(回数の上限まで)試す。上限に達すれば、止めて、エラーを出す
            self._log("再開した映像が、まだ配信サーバーに届いていません")
            # 「再開しています」を残すと、止まりの見張り・自動の調整が、休んだままになる。外して、見張りに任せる
            # (出力が進まないままなら、止まりの見張りが、回数の上限まで、もう一度再開する)
            self.warnings.pop("restart", None)
            return True
        self.warnings.pop("restart", None)
        self._log("映像を再開しました")
        return True

    def _restart_tunnel(self, async_wait: bool = False) -> None:
        if getattr(self, "_tunnel_restarting", False):
            return
        self._tunnel_restarting = True
        gen = self._gen
        old = self._procs.pop("cloudflared", None)
        if old and old.poll() is None:
            try:
                old.kill()
            except Exception:
                pass
        with self._lock:                                           # 「リンクを作り直す」と、重ならないように
            urls = dict(self.urls)
            urls.pop("public_hls", None)
            self.urls = urls
            self._tunnel_base = ""
        if self._tunnel_restarts >= MAX_TUNNEL_RESTARTS:
            self.tunnel_state = "failed"
            self.tunnel_fail_kind, why = classify_tunnel_failure(list(self._cf_errors), getattr(self, "_last_probe_err", ""))
            self.warnings["tunnel"] = why + " 5 分ごとに、自動で再接続を試し続けます。"
            self._tunnel_slow_retry_at = time.time() + TUNNEL_SLOW_RETRY_SEC
            self._emit_tunnel_event("failed")
            self._tunnel_restarting = False
            return
        self._tunnel_restarts += 1
        self.warnings["tunnel"] = ("Cloudflare 側でリンクの名前ができないため、新しいリンクで作り直しています…"
                                   if getattr(self, "_last_probe_err", "") == CF_NAME_MISSING else "外部公開が切れたため、再接続しています…")
        self._emit_tunnel_event("reconnecting")
        self._log(f"外部公開を再接続します({self._tunnel_restarts}/{MAX_TUNNEL_RESTARTS})")
        # M17: 間隔を倍々に広げる(2, 4, 8, 16, 30 秒…)。短い間隔で叩き続けると、相手の制限を悪化させる
        wait_sec = min(2 ** self._tunnel_restarts, 30)

        def finish() -> None:
            try:
                time.sleep(wait_sec)
                if self.phase == "live" and self._gen == gen:
                    p = self._start_tunnel()
                    # A5: 起動直後に stop() で世代が進んだ場合は残った cloudflared を確実に終了させる
                    if p is not None and (self.phase != "live" or self._gen != gen):
                        try:
                            if p.poll() is None:
                                p.terminate()
                                try:
                                    p.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    p.kill()
                        except Exception:  # noqa: BLE001
                            pass
                        if self._procs.get("cloudflared") is p:
                            self._procs.pop("cloudflared", None)
            finally:
                self._tunnel_restarting = False

        if async_wait:
            threading.Thread(target=finish, daemon=True, name="tunnel-restart").start()
        else:
            finish()

    # -- 停止 --
    def _teardown(self) -> None:
        def safe(what: str, fn: Callable[[], object]) -> None:
            # 1 つが失敗しても、残りのプロセス(ffmpeg・cloudflared など)は必ず止める(止まらないと、配信が続いてしまう)
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("停止処理で例外(%s)。続けます", what)

        if self._media_watcher:
            safe("曲名の取得", self._media_watcher.stop)
            self._media_watcher = None
        safe("PC では鳴らさない(元に戻す)", self._quiet.stop)
        safe("ffmpeg", self._kill_ffmpeg)
        if self._wincap:
            safe("取り込み", self._wincap.stop)
            self._wincap = None
        if self._music_canvas:
            safe("音楽の画面", self._music_canvas.stop)
            self._music_canvas = None
        safe("録画", self._rec.reset)
        self._follower = None
        self._follow_info = None
        self._live_monitor, self._live_monitor_dim, self._home_monitor, self._home_monitor_dim = None, (0, 0), None, (0, 0)
        self._hidden, self._hidden_hwnd, self._muted = False, 0, False
        self._auto_hidden, self._blackout_seen, self._blackout_label, self._blackout_all = False, 0.0, "", False
        self._manual_hide = False
        for name, p in list(self._procs.items()):
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=3)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            _close_pipes(p)
        self._procs.clear()
        for yml in paths.instance_dir().glob("mediamtx-*.yml"):
            try:
                yml.unlink()
            except OSError:
                pass
        if self._replay_dir is not None:                           # リプレイの一時ファイルを、消す(ディスクを使い続けない)
            shutil.rmtree(self._replay_dir, ignore_errors=True)
            self._replay_dir = None
        if self._proxy:
            safe("HLS 中継", self._proxy.close)
            self._proxy = None
        self._link_token, self._tunnel_base = "", ""
        safe("ワールドの見張り", self._stop_world_watch)
        self._world_count, self._world_at = 0, 0.0
        self.urls = {}
        self.tunnel_state = "off"
        self.rtsp_state = "off"
        self._rt_expires = self._rt_retry_at = 0.0
        self.topaz_state = "off"
        self._tp_retry_at = 0.0

    def stop(self) -> None:
        with self._lock:
            if self.phase in ("idle", "stopping"):
                return
            was_starting = self.phase == "starting"
            self.phase = "stopping"
            self._cancel = True
            self._gen += 1
        self._teardown()
        with self._lock:
            self.phase = "idle"
            if was_starting:
                self.error = ""


# --------------------------------------------------------------------------
# 単体テスト用 CLI
# --------------------------------------------------------------------------
def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(description="配信エンジン(CLI)")
    ap.add_argument("--source", choices=["monitor", "window", "test"], default="test")
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--hwnd", type=int, default=0)
    ap.add_argument("--preset", default="compat")
    ap.add_argument("--audio", default="")
    ap.add_argument("--lan", action="store_true")
    ap.add_argument("--no-tunnel", action="store_true")
    ap.add_argument("--seconds", type=int, default=0, help="0 = Ctrl+C まで")
    ns = ap.parse_args()

    s = Settings.from_dict({"source": ns.source, "monitor_index": ns.monitor, "window_hwnd": ns.hwnd,
                            "preset": ns.preset, "audio_device": ns.audio, "lan": ns.lan,
                            "tunnel": not ns.no_tunnel})
    st = Streamer(log_fn=lambda m: print(m, flush=True))
    st.start(s)
    printed: set[str] = set()
    try:
        t0 = time.time()
        while st.phase == "live" and (ns.seconds == 0 or time.time() - t0 < ns.seconds):
            for k, v in list(st.urls.items()):
                if k not in printed:
                    print(f"URL {k}: {v}", flush=True)
                    printed.add(k)
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    st.stop()
    return 0


if __name__ == "__main__":
    sys.exit(_main())
