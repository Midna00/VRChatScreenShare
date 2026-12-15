"""待機の画像: ウィンドウがない間(閉じた・まだ開いていない)に、映す画像。設定しなければ、黒。

画像は、ユーザーが選んだファイル(信用できない入力として扱う):
  - 大きさは 10 MB まで。先頭のバイトで、画像の形式(PNG・JPEG・WebP・BMP・GIF)だと確かめてから、その形式の「画像のデコーダ」だけを指定して、ffmpeg で読む。
    ファイル名は、ffmpeg に渡さない(標準入力・標準出力を使う)ので、ネットワーク・連番・ほかの形式を、使わせない。
  - 画素数は、約 6700 万画素まで(小さなファイルで、巨大な画像を作る攻撃で、メモリを使い切らせない)。
  - 読めたら、1920×1080 に収まる大きさの PNG に作り直して、データフォルダに保存する(元のファイルの、メタデータ・動きは、残さない)。
  - 配信の枠に合わせて、縦横比を保って、中央に置く(余白は黒)。透明な部分も、黒になる。
"""
from __future__ import annotations

import base64
import logging
import os
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

log = logging.getLogger("vrcshare.idleimage")

MAX_UPLOAD = 10_000_000
MAX_W, MAX_H = 1920, 1080
MAX_PIXELS = 67_108_864
CREATE_NO_WINDOW = 0x08000000
DECODERS = {"png": "png", "jpeg": "mjpeg", "bmp": "bmp", "webp": "webp", "gif": "gif"}


def sniff(data: bytes) -> Optional[str]:
    """先頭のバイトから、画像の形式。画像でなければ None。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:2] == b"BM":
        return "bmp"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def png_size_of(head: bytes) -> Optional[tuple[int, int]]:
    """PNG の先頭のバイトから、幅と高さ。"""
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR" or len(head) < 24:
        return None
    w, h = struct.unpack(">II", head[16:24])
    return (w, h) if 0 < w <= 20000 and 0 < h <= 20000 else None


def png_size(path: Path) -> Optional[tuple[int, int]]:
    try:
        with open(path, "rb") as f:
            return png_size_of(f.read(24))
    except OSError:
        return None


def _ffmpeg(ffmpeg: str, decoder: str, data: bytes, filter_args: list[str], out_args: list[str], timeout: int = 30,
            filter_complex: bool = False) -> subprocess.CompletedProcess:
    """データを標準入力で渡し、結果を標準出力で受け取る(ファイル名は、使わない)。"""
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-max_pixels", str(MAX_PIXELS), "-f", "image2pipe", "-c:v", decoder, "-i", "pipe:0",
           "-frames:v", "1", "-an", "-sn", *filter_args, *out_args, "pipe:1"]
    return subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)


def normalize(ffmpeg: str, data: bytes, out_path: Path) -> tuple[bool, str]:
    """アップロードされた画像を検査して、安全な PNG にして、out_path に保存する。戻り値: (成功, 失敗の理由)。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return False, "画像が空です。"
    if len(data) > MAX_UPLOAD:
        return False, f"画像が大きすぎます({MAX_UPLOAD // 1_000_000} MB まで)。"
    kind = sniff(bytes(data[:16]))
    if kind is None:
        return False, "画像(PNG・JPEG・WebP・BMP・GIF)を選んでください。"
    vf = f"scale=w='min({MAX_W},iw)':h='min({MAX_H},ih)':force_original_aspect_ratio=decrease:flags=lanczos"
    try:
        r = _ffmpeg(ffmpeg, DECODERS[kind], bytes(data), ["-vf", vf], ["-f", "image2pipe", "-c:v", "png"])
    except (OSError, subprocess.SubprocessError) as e:
        log.exception("待機の画像の変換に失敗")
        return False, f"画像を変換できませんでした({e.__class__.__name__})。"
    if r.returncode != 0 or png_size_of(r.stdout[:24]) is None:
        log.warning("待機の画像を読めません: %s", r.stderr.decode("utf-8", "replace")[-200:])
        return False, "この画像を読めませんでした。別の画像をお試しください。"
    tmp = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="idle-", suffix=".tmp", dir=str(out_path.parent))
        with os.fdopen(fd, "wb") as f:
            f.write(r.stdout)
        os.replace(tmp, out_path)                              # 一度に差し替える(途中の状態を、読ませない)
        tmp = None
        return True, ""
    except OSError as e:
        log.exception("待機の画像を保存できません")
        return False, f"画像を保存できませんでした({e.__class__.__name__})。"
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _read_png(png: Path) -> Optional[bytes]:
    try:
        data = png.read_bytes()
    except OSError:
        return None
    return data if sniff(data[:16]) == "png" and len(data) <= MAX_UPLOAD else None


def render_frame(ffmpeg: str, png: Path, w: int, h: int) -> Optional[bytes]:
    """配信の枠(w×h)に収めた、1 フレーム(yuv420p)。画像を、縦横比を保って中央に置き、余白と透明な部分は、黒。失敗したら None(黒を使う)。"""
    data = _read_png(png)
    if data is None:
        return None
    # 黒い背景に、画像を重ねる(透明な部分は、黒になる)
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-max_pixels", str(MAX_PIXELS), "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r=1",
           "-f", "image2pipe", "-c:v", "png", "-i", "pipe:0", "-filter_complex",
           f"[1:v]scale=w={w}:h={h}:force_original_aspect_ratio=decrease:flags=lanczos,format=rgba[f];[0:v][f]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1,format=yuv420p",
           "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and len(r.stdout) == w * h * 3 // 2 else None


def thumbnail_data_url(ffmpeg: str, png: Path, width: int = 320) -> str:
    """画面の確認用の、小さな画像(data: URL)。"""
    data = _read_png(png)
    if data is None:
        return ""
    try:
        r = _ffmpeg(ffmpeg, "png", data, ["-vf", f"scale=w={width}:h=-2:flags=bicubic,format=yuvj420p"], ["-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5"], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0 or not r.stdout.startswith(b"\xff\xd8"):
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(r.stdout).decode("ascii")
