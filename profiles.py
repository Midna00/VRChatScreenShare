"""名前付きの設定セット(「ゲーム」「映画」「音楽」など)。画質・音声・公開の設定を、名前をつけて保存し、ワンタップで切り替える。

保存するのは、配信の設定だけ。選んだウィンドウ(配信ごとに変わる)・部品の自動更新・テスト映像などは、含めない。
保存先: 設定ファイルと同じフォルダの profiles.json(壊れていたら、退避して、空で続ける)。
適用するときは、必ず Settings.from_dict を通す(壊れた値・手で書き換えた値でも、安全な範囲に直る)。
"""
from __future__ import annotations

import json
import logging
import threading
import unicodedata
from dataclasses import asdict
from pathlib import Path
from typing import Optional

log = logging.getLogger("vrcshare.profiles")

MAX_PROFILES = 20
MAX_NAME = 24
# 保存する項目(選んだウィンドウ・window_title・auto_update は含めない)
FIELDS = ("preset", "height", "fps", "bitrate_kbps", "segment", "profile", "encoder", "audio_device", "mix", "audio_delay_ms",
          "audio_compress", "audio_level", "audio_eq_preset", "audio_eq_bands", "low_latency", "lan", "tunnel", "rtsp_tunnel", "topaz", "topaz_key", "lyrics", "monitor_index",
          "window_follow", "window_rules", "fx_brightness", "fx_contrast", "fx_saturation", "fx_gamma", "fx_sharpen", "record", "replay_seconds", "hotkeys",
          "music_source", "music_blur_bg", "music_visualizer", "music_progress", "music_color_theme", "music_beat_react", "music_transition", "lyric_style", "show_cursor", "adaptive_bitrate", "notify_sound")
SOURCES = ("monitor", "music", "phone")      # 画面・音楽・スマホカメラ(ウィンドウ・テスト映像は、保存しない)


def clean_name(v) -> str:
    """名前を、安全な形にそろえる。制御文字・書式文字(向きを変える文字など)は、取り除く。空・長すぎるものは、空。"""
    if not isinstance(v, str):
        return ""
    v = unicodedata.normalize("NFKC", v)
    v = v.translate({9: " ", 10: " ", 11: " ", 12: " ", 13: " "})        # 改行・タブは、空白として扱う(単語が、くっつかないように)
    v = "".join(ch for ch in v if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))
    v = " ".join(v.split())
    return v if 0 < len(v) <= MAX_NAME else ""


def key_of(name: str) -> str:
    return clean_name(name).casefold()


def extract(settings) -> dict:
    """いまの設定から、保存する項目だけを取り出す。"""
    d = asdict(settings)
    out = {k: d[k] for k in FIELDS if k in d}
    if d.get("source") in SOURCES:
        out["source"] = d["source"]
    return out


def _filter(data: dict) -> dict:
    """保存・読み込みで通す項目だけ(手で書き換えた・壊れたファイルから、ウィンドウの指定などが紛れ込まないように)。"""
    out = {k: v for k, v in data.items() if k in FIELDS}
    if data.get("source") in SOURCES:
        out["source"] = data["source"]
    return out


def summarize(d: dict) -> str:
    """一覧に出す、短い説明。"""
    if d.get("source") == "music":
        return "音楽モード"
    if d.get("source") == "phone":
        return "スマホカメラ"
    names = {"recommended": "標準(1080p)", "compat": "互換性優先", "quality": "高画質"}
    preset = d.get("preset", "compat")
    if not isinstance(preset, str):
        preset = "compat"                                        # 壊れた値でも、一覧を壊さない
    if preset == "custom":
        def num(k, default):
            v = d.get(k, default)
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else default
        h = int(num("height", 1080))
        q = f"{h if h else '元'}p {int(num('fps', 30))}fps · {num('bitrate_kbps', 6000) / 1000:g}Mbps"
    else:
        q = names.get(preset, "おすすめ")
    share = []
    if d.get("tunnel"):
        share.append("インターネット")
    if d.get("rtsp_tunnel"):
        share.append("低遅延")
    if d.get("topaz"):
        share.append("TopazChat")
    if d.get("lan"):
        share.append("LAN")
    return f"{q} / {'+'.join(share) if share else 'この PC のみ'}"


class ProfileStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    # -- 読み書き --
    def _read(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception:  # noqa: BLE001  壊れたファイルは退避して、空で続ける
            log.exception("設定セットのファイルを読めません。退避して、空で続けます")
            try:
                self.path.replace(self.path.with_suffix(".bak"))
            except OSError:
                pass
            return {}
        items = raw.get("profiles") if isinstance(raw, dict) else None
        out: dict[str, dict] = {}
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                name = clean_name(it.get("name"))
                data = it.get("settings")
                if name and isinstance(data, dict) and key_of(name) not in {key_of(n) for n in out} and len(out) < MAX_PROFILES:
                    out[name] = _filter(data)
        return out

    def _write(self, profiles: dict[str, dict]) -> bool:
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({"version": 1, "profiles": [{"name": n, "settings": d} for n, d in profiles.items()]},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
            return True
        except OSError:
            log.exception("設定セットを保存できませんでした")
            return False

    # -- 操作 --
    def list(self) -> list[dict]:
        with self._lock:
            return [{"name": n, "summary": summarize(d)} for n, d in self._read().items()]

    def get(self, name: str) -> Optional[dict]:
        k = key_of(name)
        with self._lock:
            for n, d in self._read().items():
                if key_of(n) == k:
                    return dict(d)
        return None

    def save(self, name: str, data: dict) -> tuple[bool, str]:
        """保存する。同じ名前(大文字小文字・全角半角の違いは、同じとみなす)があれば、上書き。"""
        nm = clean_name(name)
        if not nm:
            return False, f"名前は、1〜{MAX_NAME} 文字で入力してください。"
        with self._lock:
            cur = self._read()
            same = next((n for n in cur if key_of(n) == key_of(nm)), None)
            if same is None and len(cur) >= MAX_PROFILES:
                return False, f"設定セットは、{MAX_PROFILES} 個までです。使わないものを削除してください。"
            if same is not None:
                del cur[same]
            cur[nm] = _filter(data)
            return (True, "") if self._write(cur) else (False, "保存できませんでした。")

    def delete(self, name: str) -> bool:
        k = key_of(name)
        with self._lock:
            cur = self._read()
            hit = next((n for n in cur if key_of(n) == k), None)
            if hit is None:
                return False
            del cur[hit]
            return self._write(cur)
