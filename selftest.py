"""接続テスト。配信中の URL を、実際の視聴と同じ手順で確かめる。

VRChat は URL を内蔵の yt-dlp で解決し、その結果の URL(クッキーなし)をプレイヤーに渡す。
この手順を再現して確認することで、「ffmpeg では映るのに VRChat では映らない」を事前に見つける。
"""
from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import engine

CREATE_NO_WINDOW = 0x08000000


def vrchat_ytdlp() -> Optional[Path]:
    """VRChat が内蔵している yt-dlp(あれば)。"""
    home = os.environ.get("USERPROFILE")
    if not home:
        return None
    p = Path(home) / "AppData" / "LocalLow" / "VRChat" / "VRChat" / "Tools" / "yt-dlp.exe"
    return p if p.exists() else None


def _http_get(url: str, timeout: float = 15) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "VRChatScreenShare-selftest"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (自分が発行した URL のみ)
            return r.status, r.read(200_000)
    except urllib.error.HTTPError as e:
        return e.code, b""


def _step(name: str, ok: bool, detail: str, skipped: bool = False) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "skipped": skipped}


def check_server(local_hls: str) -> dict:
    try:
        code, body = _http_get(local_hls, 8)
    except Exception as e:  # noqa: BLE001
        return _step("配信サーバー", False, f"接続できません({e.__class__.__name__})")
    if code == 200 and body.startswith(b"#EXTM3U"):
        return _step("配信サーバー", True, "応答しています")
    return _step("配信サーバー", False, f"想定外の応答です(HTTP {code})")


def check_media(ffmpeg: str, local_hls: str) -> dict:
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-t", "2", "-i", local_hls, "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=CREATE_NO_WINDOW)
    except Exception as e:  # noqa: BLE001
        return _step("映像と音声", False, f"確認できません({e.__class__.__name__})")
    out = (r.stdout or "") + (r.stderr or "")
    v = re.search(r"Video: (\w+).*?(\d{3,5})x(\d{3,5})", out)
    a = re.search(r"Audio: (\w+)", out)
    if r.returncode != 0 or not v:
        return _step("映像と音声", False, "映像を読み取れませんでした")
    detail = f"映像 {v.group(1).upper()} {v.group(2)}×{v.group(3)}" + (f" / 音声 {a.group(1).upper()}" if a else " / 音声なし")
    return _step("映像と音声", True, detail)


def check_vrchat_resolution(target: str) -> dict:
    """VRChat と同じ手順(yt-dlp で URL を解決 → その URL をクッキーなしで取得)で確かめる。"""
    yt = vrchat_ytdlp()
    if not yt:
        return _step("VRChat での再生手順", True, "VRChat が見つからないため省略しました", skipped=True)
    try:
        r = subprocess.run([str(yt), "-g", target], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=45, creationflags=CREATE_NO_WINDOW)
    except Exception as e:  # noqa: BLE001
        return _step("VRChat での再生手順", False, f"URL を解決できません({e.__class__.__name__})")
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip().startswith("http")]
    if r.returncode != 0 or not lines:
        return _step("VRChat での再生手順", False, "VRChat の URL 解決に失敗しました")
    try:
        code, body = _http_get(lines[0], 15)
    except Exception as e:  # noqa: BLE001
        return _step("VRChat での再生手順", False, f"解決後の URL に接続できません({e.__class__.__name__})")
    if code == 200:
        return _step("VRChat での再生手順", True, "VRChat と同じ手順で取得できました")
    return _step("VRChat での再生手順", False, f"解決後の URL が取得できません(HTTP {code})")


def check_public(public_url: str) -> dict:
    try:
        code, body = _http_get(public_url, 20)
    except Exception as e:  # noqa: BLE001
        return _step("インターネットからの接続", False, f"接続できません({e.__class__.__name__})")
    if code == 200 and body.startswith(b"#EXTM3U"):
        return _step("インターネットからの接続", True, "外部から取得できました")
    return _step("インターネットからの接続", False, f"外部からの応答が想定外です(HTTP {code})")


def run_selftest(urls: dict[str, str], ffmpeg: Optional[str],
                 on_step: Callable[[dict], None]) -> list[dict]:
    """各ステップの結果を順に on_step へ渡し、全結果を返す。"""
    steps: list[dict] = []

    def add(s: dict) -> None:
        steps.append(s)
        on_step(s)

    local = urls.get("local_hls")
    if not local:
        add(_step("配信サーバー", False, "配信中ではありません"))
        return steps
    add(check_server(local))
    if ffmpeg:
        add(check_media(ffmpeg, local))
    public = urls.get("public_hls")
    add(check_vrchat_resolution(public or local))
    if public:
        add(check_public(public))
    return steps
