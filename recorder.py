"""録画とリプレイバッファ(OBS の「録画」「リプレイバッファ」に相当)。

配信と同時に、この PC のローカルの配信(MediaMTX の live)を、別の ffmpeg が読んで、再エンコードせずに(-c copy)、保存する。
  - 録画: クラッシュ・停電に強い、断片化 MP4(OBS の「ハイブリッド MP4」と同じ考え方。書いている途中でも、再生・復旧できる)。
  - リプレイバッファ: 2 秒ごとの小さなファイル(MPEG-TS)を、一時フォルダに、輪のように、書き続け、古いものを消す。
    「いまの N 秒を保存」で、直近の分を、つないで、MP4 にする(再エンコードなし。ほぼ一瞬)。
保存先: ビデオフォルダの「VRChat画面配信」。ファイル名は、日時から作る(ユーザーの入力は、パスに使わない)。
"""
from __future__ import annotations

import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

SEGMENT_SEC = 2
REPLAY_CHOICES = (0, 15, 30, 60, 120)
MIN_FREE_BYTES = 1_000_000_000          # 空きが 1 GB 未満なら、録画を始めない
RING_EXTRA_SEC = 12                      # 輪に、保存したい秒数より、余分に残す秒数
CREATE_NO_WINDOW = 0x08000000


def clean_replay_seconds(v) -> int:
    """リプレイバッファの秒数を、選べる値のどれかに、そろえる(不正な値は 0 = オフ)。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return 0
    return min(REPLAY_CHOICES, key=lambda c: (abs(c - v), c)) if 0 <= v <= 100000 else 0


def videos_dir() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home()) / "Videos" / "VRChat画面配信"


def stamp(now: Optional[float] = None) -> str:
    return datetime.fromtimestamp(now if now is not None else time.time()).strftime("%Y%m%d-%H%M%S")


def record_path(directory: Path, now: Optional[float] = None, suffix: str = "") -> Path:
    return directory / f"{stamp(now)}{suffix}.mp4"


def replay_path(directory: Path, now: Optional[float] = None) -> Path:
    return directory / f"replay-{stamp(now)}.mp4"


def free_bytes(path: Path) -> int:
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(str(p)).free
    except OSError:
        return 0


def build_args(ffmpeg: str, rtsp_port: int, out_mp4: Optional[Path], ring_dir: Optional[Path], stream_path: str = "live") -> list[str]:
    """ローカルの配信を読んで、録画(out_mp4)と、リプレイの輪(ring_dir)に、そのまま(再エンコードなし)書く。
    輪のファイル名は、相対パスで渡す(呼び出す側が、ring_dir を、作業フォルダにする)。ring_dir の名前に % があっても、壊れない。"""
    if out_mp4 is None and ring_dir is None:
        raise ValueError("録画もリプレイも、指定されていません")
    a = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-rtsp_transport", "tcp", "-i", f"rtsp://127.0.0.1:{rtsp_port}/{stream_path}"]
    if out_mp4 is not None:
        # -flush_packets 1: 1 パケットごとに、ディスクへ書く。ないと、動きの少ない画面(低いビットレート)では、数十秒分が、メモリに残ったままになり、
        # 途中で止まったとき(クラッシュ・停電)に、録画が空になる(実機で確認: 7 秒後も 28 バイトのまま → 指定すると、すぐ書かれる)
        a += ["-map", "0", "-c", "copy", "-f", "mp4", "-flush_packets", "1", "-movflags", "+frag_keyframe+empty_moov+default_base_moof", str(out_mp4)]
    if ring_dir is not None:
        a += ["-map", "0", "-c", "copy", "-f", "segment", "-segment_time", str(SEGMENT_SEC), "-segment_format", "mpegts", "-reset_timestamps", "1",
              "-strftime", "1", "rb_%Y%m%d-%H%M%S.ts"]
    return a


def ring_files(ring_dir: Path) -> list[tuple[float, Path]]:
    """輪の中のファイル(更新時刻, パス)。古い順。"""
    out = []
    try:
        for p in ring_dir.glob("rb_*.ts"):
            try:
                out.append((p.stat().st_mtime, p))
            except OSError:
                pass
    except OSError:
        return []
    return sorted(out)


def prune(ring_dir: Path, keep_seconds: float, now: Optional[float] = None) -> int:
    """保存したい秒数(+ 余裕)より古いファイルを、消す。消した数。"""
    now = time.time() if now is None else now
    n = 0
    for mt, p in ring_files(ring_dir):
        if now - mt > keep_seconds + RING_EXTRA_SEC:
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    return n


def select_replay(files: list[tuple[float, Path]], seconds: int, now: Optional[float] = None) -> list[Path]:
    """直近の seconds 秒を含む、ファイル(古い順)。書いている途中のいちばん新しいものも、含む。"""
    now = time.time() if now is None else now
    cutoff = now - seconds - SEGMENT_SEC
    return [p for mt, p in sorted(files) if mt >= cutoff]


def concat_list_text(files: list[Path]) -> str:
    """ffmpeg の concat 用の一覧。パスの ' は、エスケープする。パスは、/ にそろえる。"""
    lines = []
    for p in files:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in str(p)):
            raise ValueError("パスに、制御文字(改行など)が含まれています")      # concat の一覧に、別の行を、足されないように
        s = str(p).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{s}'")
    return "\n".join(lines) + "\n"


def concat_args(ffmpeg: str, list_file: Path, out_mp4: Path) -> list[str]:
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy",
            "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(out_mp4)]
