"""音楽モード用の多言語テキスト・再生バー・歌詞オーバーレイおよび 24fps リアルタイム演出合成器。

Windows 標準の GDI (DrawTextW + AlphaBlend + システムの FontLink / Uniscribe) を使うため、
日本語・韓国語(ハングル)・中国語(簡体字/繁体字)・キリル文字・タイ語・アラビア語・欧文が
同じ 1 行に混在していても文字化け(豆腐化)せず、追加ライブラリなしで高速に描画できる。

配信の画面(MusicCanvas)は、Apple Music・Spotify・テレビ向けの音楽画面の要素を取り入れたデザイン(下の説明を参照)。
追加演出(すべて個別オン/オフ可能):
- ジャケット代表色テーマ(背景・波形・再生バー・「再生中」の色へ反映、曲間で滑らかに補間)
- ビート連動演出(低音の拍で、ジャケットの後ろの光が明滅し、波形が動く)
- 曲切り替え演出(背景とジャケットのクロスフェード・曲名のスライドイン・「NEXT」の札・歌詞の行が上へ流れる)
render_overlay_png / cover_layout は、MusicCanvas を使えないときの予備の経路(ffmpeg のフィルター)用。
"""
from __future__ import annotations

import array
import colorsys
import ctypes
import ctypes.wintypes as wt
import logging
import math
import socket
import struct
import subprocess
import threading
import time
import zlib
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("vrcshare.music_overlay")

W, H = 1280, 720
BG_W, BG_H = 64, 36
COVER_PX = 480
LYRIC_STYLES = ("standard", "large", "karaoke", "side")
RGB = tuple[int, int, int]
Palette = tuple[RGB, RGB, RGB]  # (bg_dark, accent_primary, accent_secondary)

DEFAULT_PALETTE: Palette = ((15, 16, 22), (110, 175, 255), (190, 130, 255))
NEUTRAL_PALETTE: Palette = ((15, 15, 18), (240, 240, 245), (180, 185, 195))

_DT_LEFT = 0x00000000
_DT_CENTER = 0x00000001
_DT_VCENTER = 0x00000004
_DT_SINGLELINE = 0x00000020
_DT_CALCRECT = 0x00000400
_DT_NOPREFIX = 0x00000800
_DT_END_ELLIPSIS = 0x00008000
_DT_WORDBREAK = 0x00000010

_ANTIALIASED_QUALITY = 4
_DEFAULT_CHARSET = 1
_TRANSPARENT = 1
_NULL_PEN = 8
_SRCCOPY = 0x00CC0020
_HALFTONE = 4
_CREATE_NO_WINDOW = 0x08000000


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


_GDI_LOCK = threading.Lock()
_GDI32: Optional[ctypes.WinDLL] = None
_USER32: Optional[ctypes.WinDLL] = None
_MSIMG32: Optional[ctypes.WinDLL] = None

# L8: GDI が黒背景上にアンチエイリアス描画した RGB(プリマルチプライド相当)をストレート RGBA へ戻す高速テーブル
_UNPREMUL: tuple[bytes, ...] = tuple(
    bytes(min(255, (c * 255 + (a >> 1)) // a) for c in range(256)) if 0 < a < 255 else bytes(range(256))
    for a in range(256)
)


def _init_win32() -> tuple:
    global _GDI32, _USER32, _MSIMG32
    if _GDI32 is None or _USER32 is None or _MSIMG32 is None:
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        msimg32 = ctypes.WinDLL("msimg32", use_last_error=True)
        gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
        gdi32.CreateCompatibleDC.restype = wt.HDC
        gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
        gdi32.CreateDIBSection.restype = wt.HBITMAP
        gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        gdi32.SelectObject.restype = wt.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wt.HDC]
        gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
        gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
        gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wt.DWORD] * 8 + [wt.LPCWSTR]
        gdi32.CreateFontW.restype = wt.HFONT
        gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
        gdi32.CreateSolidBrush.restype = wt.HBRUSH
        gdi32.GetStockObject.argtypes = [ctypes.c_int]
        gdi32.GetStockObject.restype = wt.HGDIOBJ
        gdi32.RoundRect.argtypes = [wt.HDC] + [ctypes.c_int] * 6
        gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
        gdi32.SetStretchBltMode.restype = ctypes.c_int
        gdi32.SetBrushOrgEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
        gdi32.BitBlt.restype = wt.BOOL
        gdi32.StretchBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD]
        gdi32.StretchBlt.restype = wt.BOOL
        gdi32.SetTextCharacterExtra.argtypes = [wt.HDC, ctypes.c_int]
        gdi32.GetTextExtentPoint32W.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.SIZE)]
        user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
        user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
        msimg32.AlphaBlend.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD]
        msimg32.AlphaBlend.restype = wt.BOOL
        _GDI32, _USER32, _MSIMG32 = gdi32, user32, msimg32
    return _GDI32, _USER32


def _blend_fn(alpha: int = 255, src_alpha: bool = False) -> int:
    """BLENDFUNCTION (AC_SRC_OVER=0, flags=0, SourceConstantAlpha, AlphaFormat) を uint32 へ詰める。"""
    a = max(0, min(255, int(alpha)))
    fmt = 1 if src_alpha else 0
    return (fmt << 24) | (a << 16)


def _colorref(rgb: RGB) -> int:
    r, g, b = rgb
    return (int(b) << 16) | (int(g) << 8) | int(r)


def _make_dib(gdi32, w: int, h: int) -> tuple[int, int, int, ctypes.c_void_p]:
    hdc = gdi32.CreateCompatibleDC(None)
    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(hdc, hbmp)
    gdi32.SetBkMode(hdc, _TRANSPARENT)
    return hdc, hbmp, old, bits


def _free_dib(gdi32, hdc: int, hbmp: int, old: int) -> None:
    if hdc and old:
        gdi32.SelectObject(hdc, old)
    if hbmp:
        gdi32.DeleteObject(hbmp)
    if hdc:
        gdi32.DeleteDC(hdc)


def _encode_png_rgba(w: int, h: int, rgba: bytearray) -> bytes:
    """RGBA bytearray から透過 PNG を高速にエンコードする(zlib level=1)。"""
    stride = w * 4
    rows = bytearray((stride + 1) * h)
    mv_src = memoryview(rgba)
    mv_dst = memoryview(rows)
    row_out = stride + 1
    for y in range(h):
        off = y * row_out
        mv_dst[off] = 0
        mv_dst[off + 1:off + row_out] = mv_src[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(rows), 1))
        + chunk(b"IEND", b"")
    )


def make_empty_overlay_png(w: int = W, h: int = H) -> bytes:
    """完全透明のオーバーレイ PNG(起動時の初期ファイル・フォールバック用)。"""
    return _encode_png_rgba(w, h, bytearray(w * h * 4))


def _mmss(sec: float) -> str:
    t = max(0, int(sec))
    return f"{t // 60}:{t % 60:02d}"


def _clamp8(v: float) -> int:
    return 0 if v < 0 else (255 if v > 255 else int(round(v)))


def lerp_rgb(c1: RGB, c2: RGB, t: float) -> RGB:
    k = max(0.0, min(1.0, float(t)))
    return (
        _clamp8(c1[0] + (c2[0] - c1[0]) * k),
        _clamp8(c1[1] + (c2[1] - c1[1]) * k),
        _clamp8(c1[2] + (c2[2] - c1[2]) * k),
    )


def lerp_palette(p1: Palette, p2: Palette, t: float) -> Palette:
    return (lerp_rgb(p1[0], p2[0], t), lerp_rgb(p1[1], p2[1], t), lerp_rgb(p1[2], p2[2], t))


def _ease_out_cubic(t: float) -> float:
    x = max(0.0, min(1.0, float(t)))
    inv = 1.0 - x
    return 1.0 - inv * inv * inv


def _hsv_to_rgb8(h: float, s: float, v: float) -> RGB:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, v)))
    return _clamp8(r * 255.0), _clamp8(g * 255.0), _clamp8(b * 255.0)


def extract_cover_palette(bgra: Optional[bytes], w: int, h: int) -> Palette:
    """ジャケットの BGRA 画像から代表色 3 色 (bg_dark, accent_primary, accent_secondary) を高速抽出する。"""
    if not bgra or w <= 0 or h <= 0 or len(bgra) < w * h * 4:
        return DEFAULT_PALETTE
    total_px = w * h
    step = max(1, total_px // 1024)
    bins_w = [0.0] * 12
    bins_r = [0.0] * 12
    bins_g = [0.0] * 12
    bins_b = [0.0] * 12
    sum_r = sum_g = sum_b = 0.0
    n_samples = 0

    for px in range(0, total_px, step):
        off = px * 4
        b = bgra[off] / 255.0
        g = bgra[off + 1] / 255.0
        r = bgra[off + 2] / 255.0
        sum_r += r
        sum_g += g
        sum_b += b
        n_samples += 1
        hh, ss, vv = colorsys.rgb_to_hsv(r, g, b)
        if vv < 0.08 or ss < 0.14:
            continue
        wt_val = (ss ** 1.5) * (0.25 + 0.75 * vv)
        bi = int(hh * 12.0) % 12
        bins_w[bi] += wt_val
        bins_r[bi] += r * wt_val
        bins_g[bi] += g * wt_val
        bins_b[bi] += b * wt_val

    best_idx = max(range(12), key=lambda i: bins_w[i])
    if bins_w[best_idx] < 1.2:
        # モノクロや無地のジャケットは落ち着いた既定テーマ(わずかに平均色味を反映)にする
        if n_samples > 0:
            ar, ag, ab = sum_r / n_samples, sum_g / n_samples, sum_b / n_samples
            hh, ss, _ = colorsys.rgb_to_hsv(ar, ag, ab)
            if ss > 0.06:
                return (
                    _hsv_to_rgb8(hh, min(0.45, ss * 1.4), 0.13),
                    _hsv_to_rgb8(hh, min(0.65, ss * 2.2 + 0.2), 0.88),
                    _hsv_to_rgb8(hh + 0.10, min(0.55, ss * 1.8 + 0.15), 0.76),
                )
        return DEFAULT_PALETTE

    w1 = bins_w[best_idx]
    h1, s1, v1 = colorsys.rgb_to_hsv(bins_r[best_idx] / w1, bins_g[best_idx] / w1, bins_b[best_idx] / w1)
    accent1 = _hsv_to_rgb8(h1, max(0.55, min(0.92, s1 * 1.15)), max(0.80, min(1.0, v1 * 1.15 + 0.15)))
    bg_dark = _hsv_to_rgb8(h1, max(0.35, min(0.68, s1 * 0.9)), 0.14)

    # 2 番目の代表色は主色から色相が 60 度以上離れた最大クラスタを選ぶ(無ければ +40 度ずらす)
    sec_candidates = [i for i in range(12) if min((i - best_idx) % 12, (best_idx - i) % 12) >= 2 and bins_w[i] > w1 * 0.16]
    if sec_candidates:
        sec_idx = max(sec_candidates, key=lambda i: bins_w[i])
        w2 = bins_w[sec_idx]
        h2, s2, v2 = colorsys.rgb_to_hsv(bins_r[sec_idx] / w2, bins_g[sec_idx] / w2, bins_b[sec_idx] / w2)
        accent2 = _hsv_to_rgb8(h2, max(0.48, min(0.90, s2 * 1.1)), max(0.72, min(0.98, v2 * 1.1 + 0.15)))
    else:
        accent2 = _hsv_to_rgb8(h1 + 0.11, max(0.48, min(0.86, s1)), 0.86)
    return bg_dark, accent1, accent2


class BeatAnalyzer:
    """48kHz PCM から低音 RMS・拍の立ち上がり・16 バンド波形レベルを軽量計算する(CPU < 0.2%)。"""

    def __init__(self, rate: int = 48000, n_bars: int = 16) -> None:
        self.rate = max(8000, int(rate))
        self.n_bars = max(4, int(n_bars))
        self._lock = threading.Lock()
        self._lp1 = 0.0
        self._lp2 = 0.0
        self._mid_lp = 0.0
        self._avg_bass = 0.02
        self._beat = 0.0
        self._bass = 0.0
        self._bars = [0.0] * self.n_bars
        self._last_kick = 0.0
        self._last_feed = 0.0
        self._phase = 0.0

    def feed(self, pcm: bytes, sample_bytes: int = 2, ch: int = 2, headroom: float = 1.0,
             now: Optional[float] = None) -> None:
        if not pcm or sample_bytes not in (2, 4) or ch < 1:
            return
        usable = len(pcm) - (len(pcm) % sample_bytes)
        if usable < sample_bytes * ch:
            return
        arr = array.array("i" if sample_bytes == 4 else "h")
        arr.frombytes(pcm[:usable])
        # 8 フレームおきに間引き(48kHz → 6kHz 実効)。140Hz 低音の検出に十分かつ超軽量
        stride = ch * 8
        samples = arr[::stride]
        if not samples:
            return
        full = (2147483648.0 * headroom) if sample_bytes == 4 else 32768.0
        inv_full = 1.0 / max(1.0, full)
        ts = time.monotonic() if now is None else float(now)

        with self._lock:
            lp1, lp2, mid_lp = self._lp1, self._lp2, self._mid_lp
            bass_sq = mid_sq = hi_sq = 0.0
            for raw in samples:
                x = raw * inv_full
                lp1 += 0.14 * (x - lp1)
                lp2 += 0.14 * (lp1 - lp2)
                mid_lp += 0.55 * (x - mid_lp)
                mid = mid_lp - lp2
                hi = x - mid_lp
                bass_sq += lp2 * lp2
                mid_sq += mid * mid
                hi_sq += hi * hi
            self._lp1, self._lp2, self._mid_lp = lp1, lp2, mid_lp

            inv_n = 1.0 / len(samples)
            bass_rms = math.sqrt(bass_sq * inv_n)
            mid_rms = math.sqrt(mid_sq * inv_n)
            hi_rms = math.sqrt(hi_sq * inv_n)

            # 移動平均を更新し、低音が平均より鋭く跳ねた瞬間を拍(キック)として検出
            self._avg_bass = self._avg_bass * 0.92 + bass_rms * 0.08
            thresh = max(0.018, self._avg_bass * 1.28)
            dt = max(0.0, ts - self._last_feed) if self._last_feed > 0.0 else 0.02
            decay_beat = math.exp(-dt / 0.14) if dt < 2.0 else 0.0
            self._beat *= decay_beat
            if bass_rms > thresh and (ts - self._last_kick) >= 0.15:
                ratio = bass_rms / max(self._avg_bass, 0.012)
                kick = max(0.28, min(1.0, (ratio - 1.0) * 1.15))
                if kick > self._beat:
                    self._beat = kick
                self._last_kick = ts

            bass_norm = min(1.0, bass_rms * 5.2)
            mid_norm = min(1.0, mid_rms * 4.8)
            hi_norm = min(1.0, hi_rms * 5.8)
            self._bass = self._bass * 0.65 + bass_norm * 0.35

            # 16 本の帯域バーを低音・中音・高音＋位相変化で音楽的に動かす
            self._phase = (self._phase + dt * 7.5) % (math.tau * 100.0)
            n = self.n_bars
            for i in range(n):
                u = i / max(1, n - 1)  # 0=低音側, 1=高音側
                if u < 0.35:
                    w = u / 0.35
                    target = bass_norm * (1.0 - 0.35 * w) + mid_norm * (0.35 * w) + self._beat * 0.25 * (1.0 - w)
                elif u < 0.72:
                    w = (u - 0.35) / 0.37
                    target = mid_norm * (1.0 - 0.25 * w) + hi_norm * (0.35 * w) + bass_norm * 0.15
                else:
                    w = (u - 0.72) / 0.28
                    target = hi_norm * (0.9 + 0.1 * w) + mid_norm * (0.25 * (1.0 - w))
                mod = 0.82 + 0.18 * math.sin(self._phase * (0.7 + u * 1.6) + i * 1.15)
                val = min(1.0, max(0.0, target * mod))
                prev = self._bars[i]
                self._bars[i] = val if val > prev else (prev * 0.78 + val * 0.22)
            self._last_feed = ts

    def reset(self) -> None:
        with self._lock:
            self._lp1 = self._lp2 = self._mid_lp = 0.0
            self._avg_bass = 0.02
            self._beat = self._bass = 0.0
            self._bars = [0.0] * self.n_bars
            self._last_feed = 0.0

    def snapshot(self, now: Optional[float] = None) -> tuple[float, float, list[float]]:
        """現在の (beat_pulse[0..1], bass_level[0..1], bars[0..1]) を減衰込みで返す。"""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if self._last_feed <= 0.0:
                return 0.0, 0.0, [0.0] * self.n_bars
            age = max(0.0, ts - self._last_feed)
            if age > 1.2:
                return 0.0, 0.0, [0.0] * self.n_bars
            d_beat = math.exp(-age / 0.14)
            d_bar = math.exp(-age / 0.22)
            return self._beat * d_beat, self._bass * d_bar, [v * d_bar for v in self._bars]


def _draw_round_rect(gdi32, hdc_col: int, hdc_alp: int, x1: int, y1: int, x2: int, y2: int,
                     rad: int, rgb: RGB, alpha: int) -> None:
    null_pen = gdi32.GetStockObject(_NULL_PEN)
    for hdc, col in ((hdc_col, _colorref(rgb)), (hdc_alp, _colorref((alpha, alpha, alpha)))):
        br = gdi32.CreateSolidBrush(col)
        old_b = gdi32.SelectObject(hdc, br)
        old_p = gdi32.SelectObject(hdc, null_pen)
        gdi32.RoundRect(hdc, x1, y1, x2 + 1, y2 + 1, rad, rad)
        gdi32.SelectObject(hdc, old_p)
        gdi32.SelectObject(hdc, old_b)
        gdi32.DeleteObject(br)


def _draw_solid_round_rect(gdi32, hdc: int, x1: int, y1: int, x2: int, y2: int, rad: int, rgb: RGB) -> None:
    null_pen = gdi32.GetStockObject(_NULL_PEN)
    br = gdi32.CreateSolidBrush(_colorref(rgb))
    old_b = gdi32.SelectObject(hdc, br)
    old_p = gdi32.SelectObject(hdc, null_pen)
    gdi32.RoundRect(hdc, x1, y1, x2 + 1, y2 + 1, rad, rad)
    gdi32.SelectObject(hdc, old_p)
    gdi32.SelectObject(hdc, old_b)
    gdi32.DeleteObject(br)


def _draw_text(gdi32, user32, hdc_col: int, hdc_alp: int, text: str,
               x: int, y: int, w: int, h: int, size: int,
               rgb: RGB, weight: int = 700, align: str = "center",
               shadow: bool = True, shadow_alpha: int = 185, shadow_rgb: RGB = (0, 0, 0),
               box_rgb: Optional[RGB] = None, box_alpha: int = 120) -> None:
    if not text or not text.strip():
        return
    hfont = gdi32.CreateFontW(-int(size), 0, 0, 0, weight, 0, 0, 0, _DEFAULT_CHARSET, 0, 0, _ANTIALIASED_QUALITY, 0, "Yu Gothic UI")
    old_c = gdi32.SelectObject(hdc_col, hfont)
    old_a = gdi32.SelectObject(hdc_alp, hfont)
    try:
        flags = (_DT_CENTER if align == "center" else _DT_LEFT) | _DT_VCENTER | _DT_SINGLELINE | _DT_NOPREFIX | _DT_END_ELLIPSIS
        if box_rgb is not None:
            rc_m = wt.RECT(0, 0, w, h)
            user32.DrawTextW(hdc_col, text, -1, ctypes.byref(rc_m), _DT_SINGLELINE | _DT_NOPREFIX | _DT_CALCRECT)
            tw = min(w, rc_m.right - rc_m.left)
            th = min(h, max(size + 8, rc_m.bottom - rc_m.top))
            px, py = 20, 7
            if align == "center":
                bx1 = max(x - px, x + (w - tw) // 2 - px)
                bx2 = min(x + w + px, bx1 + tw + px * 2)
            else:
                bx1 = max(0, x - px)
                bx2 = min(W - 20, bx1 + tw + px * 2)
            by1 = max(0, y + (h - th) // 2 - py)
            by2 = min(H - 4, by1 + th + py * 2)
            _draw_round_rect(gdi32, hdc_col, hdc_alp, bx1, by1, bx2, by2, 16, box_rgb, box_alpha)
        if shadow:
            sh_col = _colorref((shadow_alpha, shadow_alpha, shadow_alpha))
            sh_rgb_col = _colorref(shadow_rgb)
            gdi32.SetTextColor(hdc_alp, sh_col)
            gdi32.SetTextColor(hdc_col, sh_rgb_col)
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (1, 3)):
                rc = wt.RECT(x + dx, y + dy, x + w + dx, y + h + dy)
                user32.DrawTextW(hdc_alp, text, -1, ctypes.byref(rc), flags)
                user32.DrawTextW(hdc_col, text, -1, ctypes.byref(rc), flags)
        gdi32.SetTextColor(hdc_alp, 0x00FFFFFF)
        gdi32.SetTextColor(hdc_col, _colorref(rgb))
        rc = wt.RECT(x, y, x + w, y + h)
        user32.DrawTextW(hdc_alp, text, -1, ctypes.byref(rc), flags)
        user32.DrawTextW(hdc_col, text, -1, ctypes.byref(rc), flags)
    finally:
        gdi32.SelectObject(hdc_col, old_c)
        gdi32.SelectObject(hdc_alp, old_a)
        gdi32.DeleteObject(hfont)


def _draw_progress_bar(gdi32, user32, hdc_col: int, hdc_alp: int,
                       pos: Optional[float], end: float,
                       x: int, y: int, bar_w: int, align: str = "center",
                       fill_rgb: RGB = (255, 255, 255)) -> None:
    if pos is None or end <= 1.0:
        return
    p = max(0.0, min(float(pos), float(end)))
    ratio = p / float(end)
    t_cur = _mmss(p)
    t_end = _mmss(end)
    time_w = 78
    gap = 14
    total_w = time_w + gap + bar_w + gap + time_w
    left = (W - total_w) // 2 if align == "center" else x
    bx = left + time_w + gap
    by = y + 12
    bh = 8
    _draw_round_rect(gdi32, hdc_col, hdc_alp, bx, by, bx + bar_w, by + bh, 8, (180, 180, 195), 85)
    fill_w = max(8, int(round(bar_w * ratio))) if ratio > 0.005 else 0
    if fill_w > 0:
        _draw_round_rect(gdi32, hdc_col, hdc_alp, bx, by, bx + min(bar_w, fill_w), by + bh, 8, fill_rgb, 240)
    _draw_text(gdi32, user32, hdc_col, hdc_alp, t_cur, left, y, time_w, 32, 22, (235, 235, 240), weight=600, align="center", shadow=True, shadow_alpha=150)
    _draw_text(gdi32, user32, hdc_col, hdc_alp, t_end, bx + bar_w + gap, y, time_w, 32, 22, (205, 205, 215), weight=600, align="center", shadow=True, shadow_alpha=150)


def cover_layout(lyric_style: str = "standard", has_extras: bool = True) -> tuple[int, int, int]:
    """スタイルに応じたジャケットの (size, x, y)。build_music_filter と共有して配置を完全一致させる。"""
    style = lyric_style if lyric_style in LYRIC_STYLES else "standard"
    cov_size = 248 if style == "large" else (276 if style == "side" else (284 if has_extras else 312))
    cov_x = 64 if style == "side" else (W - cov_size) // 2
    cov_y = 62 if style == "side" else (20 if style == "large" else 28)
    return cov_size, cov_x, cov_y


def _draw_music_text_into(
    gdi32, user32, hdc_col: int, hdc_alp: int,
    title: str, artist: str, lyric1: str, lyric2: str,
    pos: Optional[float], end: float,
    show_progress: bool, show_lyrics: bool, style: str, has_extras: bool,
    app_label: str, part: str = "all",
    accent_rgb: Optional[RGB] = None, next_badge: bool = False,
) -> None:
    """part: 'all' | 'header'(バッジ・曲名・アーティスト) | 'body'(再生バー・歌詞)。"""
    draw_head = part in ("all", "header")
    draw_body = part in ("all", "body")
    acc = accent_rgb or (255, 255, 255)
    # 歌詞の縁取りに代表色を薄く馴染ませ、視認性を保ちながら曲の雰囲気を反映する
    lyric_shadow_rgb: RGB = (acc[0] // 5, acc[1] // 5, acc[2] // 5) if accent_rgb else (0, 0, 0)
    karaoke_rgb: RGB = lerp_rgb((255, 232, 130), acc, 0.55) if accent_rgb else (255, 214, 10)
    fill_rgb: RGB = lerp_rgb((255, 255, 255), acc, 0.72) if accent_rgb else (255, 255, 255)

    if next_badge:
        badge = f"NEXT · {app_label.upper()}" if app_label else "NEXT TRACK"
        badge_rgb: RGB = (18, 18, 24) if (0.299 * acc[0] + 0.587 * acc[1] + 0.114 * acc[2]) > 145 else (255, 255, 255)
        badge_box: Optional[RGB] = acc
        badge_box_alpha = 230
        badge_shadow = False
    else:
        badge = f"NOW PLAYING · {app_label.upper()}" if app_label else "NOW PLAYING"
        badge_rgb = lerp_rgb((195, 195, 205), acc, 0.45) if accent_rgb else (190, 190, 200)
        badge_box = None
        badge_box_alpha = 0
        badge_shadow = True

    if style == "side":
        tx, tw = 376, W - 376 - 56
        if draw_head:
            _draw_text(gdi32, user32, hdc_col, hdc_alp, badge, tx, 70, tw, 30, 20, badge_rgb, weight=700 if next_badge else 600,
                       align="left", shadow=badge_shadow, box_rgb=badge_box, box_alpha=badge_box_alpha)
            _draw_text(gdi32, user32, hdc_col, hdc_alp, title, tx, 108, tw, 64, 46, (255, 255, 255), weight=700, align="left")
            _draw_text(gdi32, user32, hdc_col, hdc_alp, artist, tx, 180, tw, 44, 30, (215, 215, 222), weight=500, align="left")
        if draw_body:
            if show_progress:
                _draw_progress_bar(gdi32, user32, hdc_col, hdc_alp, pos, end, tx, 248, 460, align="left", fill_rgb=fill_rgb)
            if show_lyrics:
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric1, 56, 412, W - 112, 74, 52, (255, 255, 255), weight=700,
                           align="center", shadow_rgb=lyric_shadow_rgb)
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric2, 72, 500, W - 144, 52, 32, (205, 205, 215), weight=500, align="center")
    elif style == "large":
        if draw_head:
            _draw_text(gdi32, user32, hdc_col, hdc_alp, badge, 60, 276, W - 120, 28, 20, badge_rgb, weight=700 if next_badge else 600,
                       align="center", shadow=badge_shadow, box_rgb=badge_box, box_alpha=badge_box_alpha)
            _draw_text(gdi32, user32, hdc_col, hdc_alp, title, 56, 306, W - 112, 56, 42, (255, 255, 255), weight=700, align="center")
            _draw_text(gdi32, user32, hdc_col, hdc_alp, artist, 80, 362, W - 160, 38, 26, (215, 215, 222), weight=500, align="center")
        if draw_body:
            if show_progress:
                _draw_progress_bar(gdi32, user32, hdc_col, hdc_alp, pos, end, 0, 404, 460, align="center", fill_rgb=fill_rgb)
            if show_lyrics:
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric1, 44, 462, W - 88, 82, 58, (255, 255, 255), weight=700,
                           align="center", shadow_alpha=215, shadow_rgb=lyric_shadow_rgb)
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric2, 64, 554, W - 128, 52, 34, (205, 205, 215), weight=500, align="center")
    elif style == "karaoke":
        if draw_head:
            _draw_text(gdi32, user32, hdc_col, hdc_alp, badge, 60, 322, W - 120, 28, 20, badge_rgb, weight=700 if next_badge else 600,
                       align="center", shadow=badge_shadow, box_rgb=badge_box, box_alpha=badge_box_alpha)
            _draw_text(gdi32, user32, hdc_col, hdc_alp, title, 56, 352, W - 112, 56, 42, (255, 255, 255), weight=700, align="center")
            _draw_text(gdi32, user32, hdc_col, hdc_alp, artist, 80, 408, W - 160, 38, 26, (215, 215, 222), weight=500, align="center")
        if draw_body:
            if show_progress:
                _draw_progress_bar(gdi32, user32, hdc_col, hdc_alp, pos, end, 0, 448, 460, align="center", fill_rgb=fill_rgb)
            if show_lyrics:
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric1, 56, 498, W - 112, 74, 50, karaoke_rgb, weight=700, align="center",
                           shadow_alpha=215, shadow_rgb=lyric_shadow_rgb, box_rgb=(0, 0, 0), box_alpha=125)
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric2, 72, 586, W - 144, 48, 30, (210, 210, 218), weight=500, align="center")
    else:  # standard
        y_off = -24 if has_extras else 0
        if draw_head:
            _draw_text(gdi32, user32, hdc_col, hdc_alp, badge, 60, 348 + y_off, W - 120, 28, 20, badge_rgb, weight=700 if next_badge else 600,
                       align="center", shadow=badge_shadow, box_rgb=badge_box, box_alpha=badge_box_alpha)
            _draw_text(gdi32, user32, hdc_col, hdc_alp, title, 56, 378 + y_off, W - 112, 58, 44, (255, 255, 255), weight=700, align="center")
            _draw_text(gdi32, user32, hdc_col, hdc_alp, artist, 80, 438 + y_off, W - 160, 40, 28, (200, 200, 210), weight=500, align="center")
        if draw_body:
            if show_progress:
                _draw_progress_bar(gdi32, user32, hdc_col, hdc_alp, pos, end, 0, 458, 460, align="center", fill_rgb=fill_rgb)
            if show_lyrics:
                y1 = 508 if has_extras else 536
                y2 = 582 if has_extras else 612
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric1, 56, y1, W - 112, 64, 44, (255, 255, 255), weight=700,
                           align="center", shadow=True, shadow_rgb=lyric_shadow_rgb)
                _draw_text(gdi32, user32, hdc_col, hdc_alp, lyric2, 72, y2, W - 144, 46, 28, (185, 185, 195), weight=500, align="center", shadow=True)


def render_overlay_png(
    title: str,
    artist: str = "",
    lyric1: str = "",
    lyric2: str = "",
    pos: Optional[float] = None,
    end: float = 0.0,
    show_progress: bool = True,
    show_lyrics: bool = True,
    lyric_style: str = "standard",
    blur_bg: bool = True,
    visualizer: bool = True,
    app_label: str = "",
    accent_rgb: Optional[RGB] = None,
    next_badge: bool = False,
) -> bytes:
    """音楽モードのテキスト・再生バー・多言語歌詞を 1280×720 透過 RGBA PNG に描画して返す。"""
    style = lyric_style if lyric_style in LYRIC_STYLES else "standard"
    has_extras = bool(show_progress or visualizer)
    try:
        with _GDI_LOCK:
            gdi32, user32 = _init_win32()
            hdc_col, bmp_col, old_col, bits_col = _make_dib(gdi32, W, H)
            hdc_alp, bmp_alp, old_alp, bits_alp = _make_dib(gdi32, W, H)
            try:
                _draw_music_text_into(
                    gdi32, user32, hdc_col, hdc_alp,
                    title=title, artist=artist, lyric1=lyric1, lyric2=lyric2,
                    pos=pos, end=end, show_progress=show_progress, show_lyrics=show_lyrics,
                    style=style, has_extras=has_extras, app_label=app_label, part="all",
                    accent_rgb=accent_rgb, next_badge=next_badge,
                )
                n = W * H * 4
                raw_col = bytes((ctypes.c_ubyte * n).from_address(bits_col.value))
                raw_alp = bytes((ctypes.c_ubyte * n).from_address(bits_alp.value))
                rgba = bytearray(n)
                rgba[0::4] = raw_col[2::4]  # R
                rgba[1::4] = raw_col[1::4]  # G
                rgba[2::4] = raw_col[0::4]  # B
                alp = raw_alp[0::4]
                rgba[3::4] = alp  # A
                # L8: 半透明ピクセル(0 < a < 255)のみアンプリマルチプライして縁の暗化を防ぐ
                lut = _UNPREMUL
                for idx, a in enumerate(alp):
                    if 0 < a < 255:
                        tbl = lut[a]
                        p = idx * 4
                        rgba[p] = tbl[rgba[p]]
                        rgba[p + 1] = tbl[rgba[p + 1]]
                        rgba[p + 2] = tbl[rgba[p + 2]]
                return _encode_png_rgba(W, H, rgba)
            finally:
                _free_dib(gdi32, hdc_col, bmp_col, old_col)
                _free_dib(gdi32, hdc_alp, bmp_alp, old_alp)
    except Exception:
        log.exception("音楽オーバーレイの描画に失敗しました")
        return make_empty_overlay_png(W, H)


def load_cover_bgra(src_path: Path, ffmpeg: str, size: int = COVER_PX) -> Optional[bytes]:
    """任意のジャケット画像(PNG/JPEG/WebP 等)を ffmpeg で size×size の BGRA 生バイト列へ変換する。"""
    if not ffmpeg or not src_path or not Path(src_path).is_file():
        return None
    vf = (f"scale={size}:{size}:force_original_aspect_ratio=decrease:flags=bicubic,"
          f"pad={size}:{size}:(ow-iw)/2:(oh-ih)/2:color=0x2c2c2e,format=bgra")
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(src_path),
             "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgra", "pipe:1"],
            capture_output=True, timeout=6, creationflags=_CREATE_NO_WINDOW,
        )
        expected = size * size * 4
        if r.returncode == 0 and len(r.stdout) == expected:
            return r.stdout
    except Exception:  # noqa: BLE001
        log.debug("ジャケット BGRA 読込失敗", exc_info=True)
    return None


def make_placeholder_bgra(size: int = COVER_PX, rgb: RGB = (52, 52, 60)) -> bytes:
    """ジャケットが無いときの画像(上が少し明るい、落ち着いたグラデーション)。音符は描画時に重ねる。"""
    buf = bytearray(size * size * 4)
    r0, g0, b0 = rgb
    for y in range(size):
        k = 1.12 - 0.42 * (y / max(1, size - 1))
        buf[y * size * 4:(y + 1) * size * 4] = bytes((_clamp8(b0 * k), _clamp8(g0 * k), _clamp8(r0 * k), 255)) * size
    return bytes(buf)


# ======================================================================
# 音楽モードの画面(MusicCanvas)
# 取り入れた要素:
#   Apple Music     : ジャケットを大きくぼかした背景が、ゆっくり動く / 角丸と柔らかい影の大きなジャケット /
#                     今の歌詞は白く太く、次の行は薄く / 再生バーの下に経過時間と「-残り時間」/ 歌詞の行が上へ流れる
#   Spotify         : 歌詞を、ジャケットの色のカードに大きく出す(カラオケ風)/ 次の行は暗い色 / 「再生中」の小さなイコライザー
#   テレビ向けの画面: 左にジャケット、右に大きな曲名(VR の遠いスクリーンでも読める)
# 配信の画質(720p・低いビットレート)でも崩れないよう、細い線・細かい模様・強い縁取りは使わない。
# ======================================================================
PAN_X, PAN_Y = 32, 18                       # 背景をゆっくり動かす幅
BGF_W, BGF_H = W + PAN_X * 2, H + PAN_Y * 2
_UI_FONT = "Yu Gothic UI"
_DT_RIGHT = 0x00000002
_EQ_W = 18                                  # 「再生中」のイコライザーの幅(文字の左)
_SMALL_BG = (96, 54)                        # 代表色の背景は小さく作り、ffmpeg でなめらかに広げる


def _pm(rgb: RGB, alpha: int) -> RGB:
    """プリマルチプライドの色(AlphaBlend の AC_SRC_ALPHA 用)。"""
    a = max(0, min(255, int(alpha)))
    return (rgb[0] * a // 255, rgb[1] * a // 255, rgb[2] * a // 255)


def _luma(rgb: RGB) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _measure(user32, hdc: int, text: str, w: int, multi: bool) -> tuple[int, int]:
    rc = wt.RECT(0, 0, max(1, int(w)), 0)
    fl = _DT_CALCRECT | _DT_NOPREFIX | (_DT_WORDBREAK if multi else _DT_SINGLELINE)
    user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), fl)
    return rc.right - rc.left, rc.bottom - rc.top


def _make_font(gdi32, size: int, weight: int) -> int:
    return gdi32.CreateFontW(-int(size), 0, 0, 0, int(weight), 0, 0, 0, _DEFAULT_CHARSET, 0, 0,
                             _ANTIALIASED_QUALITY, 0, _UI_FONT)


def _text_width(gdi32, user32, hdc: int, text: str, size: int, weight: int, tracking: int = 0) -> int:
    hfont = _make_font(gdi32, size, weight)
    old = gdi32.SelectObject(hdc, hfont)
    gdi32.SetTextCharacterExtra(hdc, tracking)
    try:
        sz = wt.SIZE()
        gdi32.GetTextExtentPoint32W(hdc, text, len(text), ctypes.byref(sz))   # 字間(SetTextCharacterExtra)も含む
        return int(sz.cx)
    finally:
        gdi32.SetTextCharacterExtra(hdc, 0)
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(hfont)


def _pm_text(gdi32, user32, hc: int, ha: int, text: str, x: int, y: int, w: int, h: int, size: int,
             rgb: RGB, alpha: int = 255, weight: int = 700, align: str = "left", lines: int = 1,
             min_size: int = 0, shadow: int = 0, tracking: int = 0, valign: str = "top") -> tuple[int, int, int, int]:
    """文字を、色(プリマルチプライド)と不透明度の 2 枚の DC に描く。入りきらないときは小さくし、最後は「…」。

    描いた範囲 (x1, y1, x2, y2) を返す。何も描かないときは (x, y, x, y)。
    """
    text = (text or "").strip()
    if not text or w <= 0 or h <= 0:
        return (x, y, x, y)
    size = int(size)
    floor = int(min_size or size)
    multi = lines > 1
    while True:
        hfont = _make_font(gdi32, size, weight)
        old_c = gdi32.SelectObject(hc, hfont)
        old_a = gdi32.SelectObject(ha, hfont)
        gdi32.SetTextCharacterExtra(hc, tracking)
        gdi32.SetTextCharacterExtra(ha, tracking)
        lh = _measure(user32, ha, "Ag", 10000, False)[1]
        tw, th = _measure(user32, ha, text, w, multi)
        fits = (th <= lh * lines + 1) if multi else (tw <= w)
        if fits or size <= floor:
            break
        gdi32.SelectObject(hc, old_c)
        gdi32.SelectObject(ha, old_a)
        gdi32.DeleteObject(hfont)
        size = max(floor, int(size * 0.92))
    try:
        box_h = min(th, lh * lines) if multi else lh
        tw = min(tw, w)
        top = y + ((h - box_h) // 2 if valign == "center" else 0)
        left = x + ((w - tw) // 2 if align == "center" else (w - tw if align == "right" else 0))
        fl = _DT_NOPREFIX | _DT_END_ELLIPSIS | {"center": _DT_CENTER, "right": _DT_RIGHT}.get(align, _DT_LEFT)
        fl |= _DT_WORDBREAK if multi else _DT_SINGLELINE
        if shadow > 0:
            # 黒い縁取りではなく、下に落ちる薄い影(明るいジャケットの上でも読める)
            gdi32.SetTextColor(hc, 0)
            gdi32.SetTextColor(ha, _colorref((shadow, shadow, shadow)))
            for dx, dy in ((0, 2), (1, 2), (-1, 2), (0, 3)):
                for hdc in (hc, ha):
                    rc = wt.RECT(x + dx, top + dy, x + w + dx, top + box_h + dy)
                    user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), fl)
        gdi32.SetTextColor(hc, _colorref(_pm(rgb, alpha)))
        gdi32.SetTextColor(ha, _colorref((alpha, alpha, alpha)))
        for hdc in (hc, ha):
            rc = wt.RECT(x, top, x + w, top + box_h)
            user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), fl)
        return (left, top, left + tw, top + box_h)
    finally:
        gdi32.SetTextCharacterExtra(hc, 0)
        gdi32.SetTextCharacterExtra(ha, 0)
        gdi32.SelectObject(hc, old_c)
        gdi32.SelectObject(ha, old_a)
        gdi32.DeleteObject(hfont)


def _direct_text(gdi32, user32, hdc: int, text: str, x: int, y: int, w: int, h: int, size: int,
                 rgb: RGB, weight: int = 600, align: str = "left") -> None:
    """不透明な画面へ直接描く(毎フレーム変わる小さな文字用)。"""
    if not text:
        return
    hfont = _make_font(gdi32, size, weight)
    old = gdi32.SelectObject(hdc, hfont)
    try:
        gdi32.SetTextColor(hdc, _colorref(rgb))
        rc = wt.RECT(x, y, x + w, y + h)
        fl = _DT_NOPREFIX | _DT_SINGLELINE | _DT_VCENTER | {"center": _DT_CENTER, "right": _DT_RIGHT}.get(align, _DT_LEFT)
        user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), fl)
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(hfont)


def _render_layer(gdi32, w: int, h: int, draw: Callable[[int, int], None]) -> bytes:
    """w×h のプリマルチプライド BGRA を作る。draw(hdc_color, hdc_alpha) が中身を描く。"""
    hc, bc, oc, bits_c = _make_dib(gdi32, w, h)
    ha, ba, oa, bits_a = _make_dib(gdi32, w, h)
    try:
        draw(hc, ha)
        n = w * h * 4
        out = bytearray((ctypes.c_ubyte * n).from_address(bits_c.value))
        out[3::4] = bytes((ctypes.c_ubyte * n).from_address(bits_a.value))[0::4]
        return bytes(out)
    finally:
        _free_dib(gdi32, hc, bc, oc)
        _free_dib(gdi32, ha, ba, oa)


def _resize_bgra(gdi32, src: bytes, sw: int, sh: int, dw: int, dh: int) -> bytearray:
    """GDI の HALFTONE でなめらかに拡大・縮小する。"""
    shdc, sbmp, sold, sbits = _make_dib(gdi32, sw, sh)
    dhdc, dbmp, dold, dbits = _make_dib(gdi32, dw, dh)
    try:
        ctypes.memmove(sbits.value, src, sw * sh * 4)
        gdi32.SetStretchBltMode(dhdc, _HALFTONE)
        gdi32.SetBrushOrgEx(dhdc, 0, 0, None)
        gdi32.StretchBlt(dhdc, 0, 0, dw, dh, shdc, 0, 0, sw, sh, _SRCCOPY)
        return bytearray((ctypes.c_ubyte * (dw * dh * 4)).from_address(dbits.value))
    finally:
        _free_dib(gdi32, shdc, sbmp, sold)
        _free_dib(gdi32, dhdc, dbmp, dold)


def _ffmpeg_bgra(ffmpeg: str, src: bytes, sw: int, sh: int, vf: str, ow: int, oh: int) -> Optional[bytes]:
    """BGRA の生データを ffmpeg のフィルターに通して、ow×oh の BGRA を 1 枚受け取る。"""
    if not ffmpeg or not Path(ffmpeg).is_file():
        return None
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error",
             "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{sw}x{sh}", "-i", "pipe:0",
             "-vf", f"{vf},format=bgra", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgra", "pipe:1"],
            input=src, capture_output=True, timeout=8, creationflags=_CREATE_NO_WINDOW,
        )
        if r.returncode == 0 and len(r.stdout) == ow * oh * 4:
            return r.stdout
    except Exception:  # noqa: BLE001
        log.debug("背景の生成に失敗しました", exc_info=True)
    return None


def _mean_rgb(bgra: bytes, step_px: int = 997) -> RGB:
    n = len(bgra) // 4
    if n <= 0:
        return (0, 0, 0)
    sr = sg = sb = cnt = 0
    for p in range(0, n, max(1, step_px)):
        o = p * 4
        sb += bgra[o]
        sg += bgra[o + 1]
        sr += bgra[o + 2]
        cnt += 1
    return (sr // cnt, sg // cnt, sb // cnt)


def _small_bg(palette: Palette, mode: str) -> bytes:
    """代表色の小さな背景(mesh: 色の光が 2〜3 か所にじむ / card: 歌詞のカード)。"""
    sw, sh = _SMALL_BG
    bg_dark, acc1, acc2 = palette
    if mode == "card":
        cands = [colorsys.rgb_to_hsv(c[0] / 255.0, c[1] / 255.0, c[2] / 255.0) for c in (acc1, acc2)]
        cands = [c for c in cands if c[1] >= 0.12]
        if not cands:
            top, bottom = (62, 62, 70), (40, 40, 47)
        else:
            # 暗くした黄・橙は茶色に見える(Spotify のカードの鮮やかさが出ない)ので、もう一方の色を優先する
            pick = next((c for c in cands if not (0.04 <= c[0] <= 0.18)), None)
            h1, s1, _ = pick or cands[0]
            v = 0.52 if pick else 0.62
            top = _hsv_to_rgb8(h1, max(0.50, min(0.80, s1)), v)
            bottom = _hsv_to_rgb8(h1 + 0.02, max(0.55, min(0.85, s1 * 1.05)), v - 0.14)
        blobs = ((0.88, 0.85, 0.75, acc2, 0.12),)
    else:
        top = bottom = lerp_rgb(bg_dark, (0, 0, 0), 0.25)
        blobs = ((0.18, 0.22, 0.70, acc1, 0.40), (0.86, 0.82, 0.75, acc2, 0.34), (0.70, 0.12, 0.45, acc1, 0.16))
    buf = bytearray(sw * sh * 4)
    for y in range(sh):
        vy = y / (sh - 1)
        base = lerp_rgb(top, bottom, vy)
        for x in range(sw):
            vx = x / (sw - 1)
            r, g, b = float(base[0]), float(base[1]), float(base[2])
            for bx, by, rad, col, k in blobs:
                d = math.hypot((vx - bx) * 1.78, vy - by) / rad
                if d < 1.0:
                    t = (1.0 - d) ** 2 * k
                    r += (col[0] - r) * t
                    g += (col[1] - g) * t
                    b += (col[2] - b) * t
            o = (y * sw + x) * 4
            buf[o], buf[o + 1], buf[o + 2], buf[o + 3] = _clamp8(b), _clamp8(g), _clamp8(r), 255
    return bytes(buf)


def make_canvas_bg(ffmpeg: str, cover: Optional[bytes], palette: Palette, mode: str) -> bytes:
    """BGF_W×BGF_H の背景 BGRA。mode: blur(ジャケットをぼかす)/ mesh(代表色の光)/ card(歌詞のカード)。"""
    if mode == "blur" and cover and len(cover) >= COVER_PX * COVER_PX * 4:
        # 明るいジャケットほど暗くして、白い文字が読める明るさにそろえる
        lum = _luma(_mean_rgb(cover, 211)) / 255.0
        k = max(0.26, min(0.62, 0.30 / max(lum, 0.05)))
        vf = (f"scale=336:189:force_original_aspect_ratio=increase:flags=bicubic,crop=336:189,"
              f"gblur=sigma=14:steps=3,scale={BGF_W}:{BGF_H}:flags=bicubic,hue=s=1.35,"
              f"colorchannelmixer=rr={k:.3f}:gg={k:.3f}:bb={k:.3f},vignette=angle=0.5")
        out = _ffmpeg_bgra(ffmpeg, cover[:COVER_PX * COVER_PX * 4], COVER_PX, COVER_PX, vf, BGF_W, BGF_H)
        if out is not None:
            return out
        mode = "mesh"
    small = _small_bg(palette, "card" if mode == "card" else "mesh")
    sw, sh = _SMALL_BG
    out = _ffmpeg_bgra(ffmpeg, small, sw, sh, f"scale={BGF_W}:{BGF_H}:flags=bicubic,gblur=sigma=18", BGF_W, BGF_H)
    if out is not None:
        return out
    with _GDI_LOCK:
        gdi32, _ = _init_win32()
        return bytes(_resize_bgra(gdi32, small, sw, sh, BGF_W, BGF_H))


def _soft_rect_bgra(size: int, margin: int, rgb: RGB, amax: int) -> tuple[bytes, int]:
    """角の丸いジャケットの下に敷く、柔らかい影・光(半分の大きさで作り、描くときに 2 倍にする)。"""
    s2 = (size + margin * 2) // 2
    m2 = max(1, margin // 2)
    inner = s2 - m2 * 2
    prof = []
    for i in range(s2):
        d = max(m2 - i, i - (m2 + inner - 1), 0) / m2
        prof.append(1.0 if d <= 0 else max(0.0, 1.0 - d) ** 2.4)
    buf = bytearray(s2 * s2 * 4)
    r, g, b = rgb
    for y in range(s2):
        fy = prof[y] * amax
        if fy <= 0.5:
            continue
        al = [int(fy * p) for p in prof]
        o = y * s2 * 4
        buf[o + 3:o + s2 * 4:4] = bytes(al)
        if r or g or b:
            buf[o:o + s2 * 4:4] = bytes(b * a // 255 for a in al)
            buf[o + 1:o + s2 * 4:4] = bytes(g * a // 255 for a in al)
            buf[o + 2:o + s2 * 4:4] = bytes(r * a // 255 for a in al)
    return bytes(buf), s2


def _make_art_bgra(gdi32, user32, cover: bytes, real: bool, size: int, radius: int, note_rgb: RGB) -> bytes:
    """ジャケットを size×size に縮め、角を丸めたプリマルチプライド BGRA(縁はなめらか)。無いときは音符を描く。"""
    img = _resize_bgra(gdi32, cover, COVER_PX, COVER_PX, size, size)
    if not real:
        hdc, hbmp, old, bits = _make_dib(gdi32, size, size)
        try:
            ctypes.memmove(bits.value, bytes(img), size * size * 4)
            _direct_text(gdi32, user32, hdc, "♪", 0, 0, size, size, int(size * 0.42),
                         lerp_rgb((70, 70, 80), note_rgb, 0.35), weight=400, align="center")
            img = bytearray((ctypes.c_ubyte * (size * size * 4)).from_address(bits.value))
        finally:
            _free_dib(gdi32, hdc, hbmp, old)
    img[3::4] = b"\xff" * (size * size)
    r = max(1, min(radius, size // 2))
    for cy in range(r):
        for cx in range(r):
            d = math.hypot(r - cx - 0.5, r - cy - 0.5)
            cov = r - d + 0.5
            if cov >= 1.0:
                continue
            a = max(0, int(round(cov * 255)))
            for px, py in ((cx, cy), (size - 1 - cx, cy), (cx, size - 1 - cy), (size - 1 - cx, size - 1 - cy)):
                o = (py * size + px) * 4
                img[o] = img[o] * a // 255
                img[o + 1] = img[o + 1] * a // 255
                img[o + 2] = img[o + 2] * a // 255
                img[o + 3] = a
    return bytes(img)


# 見出し(「再生中」・曲名・アーティスト)の行: (y, 高さ, 文字の大きさ[, 最小の大きさ])
_HEAD_BIG = {"chip": (0, 28, 17), "title": (38, 62, 50, 30), "artist": (104, 40, 28), "h": 144}
_HEAD_MID = {"chip": (0, 26, 16), "title": (34, 58, 44, 28), "artist": (94, 36, 26), "h": 130}
_HEAD_SMALL = {"chip": (2, 24, 15), "title": (30, 44, 32, 22), "artist": (76, 32, 22), "h": 110}


def canvas_layout(style: str, has_lyrics: bool, show_progress: bool, visualizer: bool) -> dict:
    """スタイルごとの配置(1280×720)。

    standard: 左にジャケット、右に曲名と歌詞(Apple Music・テレビ向けの画面)
    large   : 小さな見出しと、画面いっぱいの大きな歌詞(Apple Music の歌詞の画面。VR の遠いスクリーン向け)
    karaoke : large と同じ配置で、背景をジャケットの色のカードにする(Spotify の歌詞)
    side    : ジャケットを中央に置き、下に曲名と歌詞
    歌詞が無いときの large / karaoke は、standard の配置にする(ジャケットと曲名を大きく見せる)。
    """
    style = style if style in LYRIC_STYLES else "standard"
    if style in ("large", "karaoke") and not has_lyrics:
        style = "standard"
    L: dict = {"style": style, "prog": None, "lyr": None, "vis": None}
    if style == "standard":
        art = 400
        ax, ay = 96, (136 if visualizer else 160)
        cx = ax + art + 72
        cw = W - cx - 88
        head = _HEAD_BIG
        prog_h = 66 if show_progress else 0
        lyr_h = 196 if has_lyrics else 0
        top = ay + art // 2 - (head["h"] + prog_h + lyr_h) // 2
        L.update(art=(ax, ay, art), radius=22, align="left", head=(cx, top, cw, head["h"]), hs=head)
        if show_progress:
            L["prog"] = (cx, top + head["h"] + 26, cw)
        if has_lyrics:
            L.update(lyr=(cx, top + head["h"] + prog_h + 38, cw, 158), lyr_size=40, lyr_lines=2, next_size=28, next_lines=1)
        if visualizer:
            L["vis"] = ("row", ax, ay + art + 58, art, 30)
    elif style in ("large", "karaoke"):
        art = 112
        ax, ay = 64, 52
        hx = ax + art + 26
        L.update(art=(ax, ay, art), radius=12, align="left",
                 head=(hx, ay, W - hx - 64 - (300 if visualizer else 0), _HEAD_SMALL["h"]), hs=_HEAD_SMALL,
                 lyr=(64, 196, W - 128, 420), lyr_size=72, lyr_lines=2, next_size=44, next_lines=2, lyr_center=True)
        if show_progress:
            L["prog"] = (64, 652, W - 128)
        if visualizer:
            L["vis"] = ("row", W - 64 - 264, ay + art // 2, 264, 28)
    else:  # side: ジャケットを中央に
        art = 280 if has_lyrics else 336
        head = _HEAD_MID
        total = art + 26 + head["h"] + (62 if show_progress else 0) + (150 if has_lyrics else 0)
        ay = max(32, (H - total) // 2)
        ax = (W - art) // 2
        y = ay + art + 26
        L.update(art=(ax, ay, art), radius=20, align="center", head=(96, y, W - 192, head["h"]), hs=head)
        y += head["h"]
        if show_progress:
            L["prog"] = ((W - 560) // 2, y + 18, 560)
            y += 62
        if has_lyrics:
            L.update(lyr=(96, y + 14, W - 192, 136), lyr_size=36, lyr_lines=2, next_size=24, next_lines=1)
        if visualizer:
            L["vis"] = ("flank", ax, ay + art // 2, art, 50)
    return L


def _bg_mode_for(style: str, blur_bg: bool) -> str:
    """背景の種類: カラオケ風はジャケットの色のカード、それ以外はぼかしたジャケット(オフなら色の光)。"""
    return "card" if style == "karaoke" else ("blur" if blur_bg else "mesh")


class MusicCanvas:
    """音楽モード用の 24fps リアルタイム GDI 合成器＋ローカル TCP rawvideo 配信サーバー。

    - ジャケットの代表色テーマ(曲間で 1.0 秒かけて色を補間)・ぼかし背景はゆっくり動く
    - 低音のビートで、ジャケットの後ろの光が明滅・波形が動く
    - 曲の切り替え(背景とジャケットのクロスフェード・曲名のスライドイン・1.5 秒の「NEXT」)と、歌詞の行が上へ流れる動き
    """

    def __init__(
        self,
        ffmpeg: str,
        fps: int = 24,
        beat_fn: Optional[Callable[[], tuple[float, float, list[float]]]] = None,
        blur_bg: bool = True,
        visualizer: bool = True,
        show_progress: bool = True,
        show_lyrics: bool = True,
        lyric_style: str = "standard",
        color_theme: bool = True,
        beat_react: bool = True,
        transition: bool = True,
    ) -> None:
        self.ffmpeg = ffmpeg
        self.w, self.h = W, H
        self.fps = max(10, min(30, int(fps)))
        self._beat_fn = beat_fn
        self.blur_bg = bool(blur_bg)
        self.visualizer = bool(visualizer)
        self.show_progress = bool(show_progress)
        self.show_lyrics = bool(show_lyrics)
        self.lyric_style = lyric_style if lyric_style in LYRIC_STYLES else "standard"
        self.color_theme = bool(color_theme)
        self.beat_react = bool(beat_react)
        self.transition = bool(transition)
        # karaoke は色のカード。ほかは、ぼかし背景(オフなら代表色の光)
        self._bg_mode = _bg_mode_for(self.lyric_style, self.blur_bg)

        self.port = 0
        self.frames = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._render_failed = False                      # 描けなかったことを、記録に一度だけ残す
        self._srv: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._ids = iter(range(1, 1 << 62))

        # 状態(スレッドセーフに更新)
        self._title = "音楽を再生してください"
        self._artist = ""
        self._lyric1 = ""
        self._lyric2 = ""
        self._pos: Optional[float] = None
        self._pos_at = 0.0
        self._end = 0.0
        self._app_label = ""
        self._track_key = ""
        self._trans_at = -10.0

        self._cur_cover: bytes = make_placeholder_bgra(COVER_PX)
        self._cur_real = False
        self._cur_cover_id = next(self._ids)
        self._prev_cover: Optional[bytes] = None
        self._prev_real = False
        self._prev_cover_id = 0
        self._cover_ver = 1
        self._cur_palette: Palette = DEFAULT_PALETTE if self.color_theme else NEUTRAL_PALETTE
        self._prev_palette: Palette = self._cur_palette
        self._palette_at = -10.0
        self._cur_bg: bytes = make_canvas_bg(ffmpeg, None, self._cur_palette, self._bg_mode)
        self._cur_bg_id = next(self._ids)
        self._cur_bg_mean = _mean_rgb(self._cur_bg)
        self._prev_bg: Optional[bytes] = None
        self._prev_bg_id = 0

        # 描画スレッド専用のキャッシュ(_GDI_LOCK の中だけで触る)
        self._dibs: dict[str, tuple] = {}
        self._art_cache: dict[tuple, bytes] = {}
        self._soft_cache: dict[tuple, tuple[bytes, int]] = {}
        self._head: Optional[tuple] = None        # (key, bgra, (x, y, w, h), eq の位置 or None, id)
        self._lyr: Optional[tuple] = None         # (key, bgra, (x, y, w, h), id)
        self._lyr_prev: Optional[tuple] = None
        self._lyr_at = -10.0

    @property
    def current_palette(self) -> Palette:
        with self._lock:
            return self._cur_palette

    def update_state(
        self,
        title: str,
        artist: str = "",
        lyric1: str = "",
        lyric2: str = "",
        pos: Optional[float] = None,
        end: float = 0.0,
        app_label: str = "",
        track_key: str = "",
        now: Optional[float] = None,
    ) -> None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if track_key and self._track_key and track_key != self._track_key and self.transition:
                # すでに直前に update_cover() で旧ジャケット/旧パレットを退避済みなら上書きしない
                if (ts - self._palette_at) > 1.3 or self._prev_cover is None:
                    self._prev_cover, self._prev_real, self._prev_cover_id = self._cur_cover, self._cur_real, self._cur_cover_id
                    self._prev_bg, self._prev_bg_id = self._cur_bg, self._cur_bg_id
                    self._prev_palette = self._cur_palette
                self._trans_at = ts
                self._palette_at = ts
            if track_key:
                self._track_key = track_key
            self._title = title
            self._artist = artist
            self._lyric1 = lyric1
            self._lyric2 = lyric2
            if pos != self._pos:
                self._pos_at = ts
            self._pos = pos
            self._end = float(end or 0.0)
            self._app_label = app_label

    def update_cover(self, cover_path: Optional[Path], bgra_override: Optional[bytes] = None,
                     now: Optional[float] = None) -> Palette:
        """ジャケット画像を読み込み、代表色の抽出と背景の作り直しを行う。"""
        ts = time.monotonic() if now is None else float(now)
        if bgra_override is not None and len(bgra_override) == COVER_PX * COVER_PX * 4:
            cov = bgra_override
            has_real = True
        elif cover_path is not None:
            loaded = load_cover_bgra(cover_path, self.ffmpeg, COVER_PX)
            cov = loaded if loaded is not None else make_placeholder_bgra(COVER_PX)
            has_real = loaded is not None
        else:
            cov = make_placeholder_bgra(COVER_PX)
            has_real = False

        pal = extract_cover_palette(cov, COVER_PX, COVER_PX) if (self.color_theme and has_real) else (
            DEFAULT_PALETTE if self.color_theme else NEUTRAL_PALETTE
        )
        new_bg = make_canvas_bg(self.ffmpeg, cov if has_real else None, pal, self._bg_mode)
        bg_mean = _mean_rgb(new_bg)
        with self._lock:
            # 進行中の曲切替でなければ旧ジャケット/旧背景を退避し、旧パレットは常に保持して色補間する
            if self._prev_cover is None or (ts - self._trans_at) > 1.3:
                self._prev_cover, self._prev_real, self._prev_cover_id = self._cur_cover, self._cur_real, self._cur_cover_id
                self._prev_bg, self._prev_bg_id = self._cur_bg, self._cur_bg_id
            if (ts - self._palette_at) > 1.3:
                self._prev_palette = self._cur_palette
            self._cur_cover, self._cur_real, self._cur_cover_id = cov, has_real, next(self._ids)
            self._cur_palette = pal
            self._cur_bg, self._cur_bg_id, self._cur_bg_mean = new_bg, next(self._ids), bg_mean
            self._cover_ver += 1
            self._palette_at = ts
            if self.transition and self._track_key and (ts - self._trans_at) > 1.3:
                # カバーだけ遅れて到着した直後も滑らかにクロスフェードする
                self._trans_at = ts
        return pal

    def set_look(self, lyric_style: Optional[str] = None, **flags: bool) -> None:
        """配信中に、見た目(デザイン・演出)を変える。次のコマから映る。
        flags: blur_bg / visualizer / show_progress / color_theme / beat_react / transition。
        背景の種類か、色のテーマが変わるときは、いまのジャケットから、背景と色を作り直す(0.2 秒ほど。呼んだスレッドで)。"""
        before = (self._bg_mode, self.color_theme)
        for k in ("blur_bg", "visualizer", "show_progress", "color_theme", "beat_react", "transition"):
            if k in flags:
                setattr(self, k, bool(flags[k]))
        if lyric_style in LYRIC_STYLES:
            self.lyric_style = lyric_style
        self._bg_mode = _bg_mode_for(self.lyric_style, self.blur_bg)
        if (self._bg_mode, self.color_theme) == before:
            return
        with self._lock:
            cov, real, ver = self._cur_cover, self._cur_real, self._cover_ver
        pal = extract_cover_palette(cov, COVER_PX, COVER_PX) if (self.color_theme and real) else (
            DEFAULT_PALETTE if self.color_theme else NEUTRAL_PALETTE
        )
        bg = make_canvas_bg(self.ffmpeg, cov if real else None, pal, self._bg_mode)
        with self._lock:
            if self._cover_ver != ver:
                return          # その間に曲が変わった(新しい曲の背景は、新しい設定で作られている)
            self._prev_palette, self._cur_palette, self._palette_at = self._cur_palette, pal, time.monotonic()
            self._cur_bg, self._cur_bg_id, self._cur_bg_mean = bg, next(self._ids), _mean_rgb(bg)

    def _effective_palette(self, ts: float, prev_p: Palette, cur_p: Palette, pal_at: float) -> Palette:
        if not self.color_theme:
            return NEUTRAL_PALETTE
        dt = ts - pal_at
        if 0.0 <= dt < 1.0:
            return lerp_palette(prev_p, cur_p, _ease_out_cubic(dt / 1.0))
        return cur_p

    # ---- 描画スレッド専用のキャッシュ ----
    def _dib(self, gdi32, name: str, key, data: bytes, w: int, h: int) -> int:
        ent = self._dibs.get(name)
        if ent is not None and ent[0] == key:
            return ent[1]
        if ent is not None:
            _free_dib(gdi32, ent[1], ent[2], ent[3])
        hdc, hbmp, old, bits = _make_dib(gdi32, w, h)
        ctypes.memmove(bits.value, data, w * h * 4)
        self._dibs[name] = (key, hdc, hbmp, old)
        return hdc

    def _free_dibs(self) -> None:
        with _GDI_LOCK:
            gdi32, _ = _init_win32()
            for ent in self._dibs.values():
                _free_dib(gdi32, ent[1], ent[2], ent[3])
            self._dibs.clear()

    def _art(self, gdi32, user32, cover_id: int, cover: bytes, real: bool, size: int, radius: int, note_rgb: RGB) -> bytes:
        key = (cover_id, size, radius)
        art = self._art_cache.get(key)
        if art is None:
            art = _make_art_bgra(gdi32, user32, cover, real, size, radius, note_rgb)
            while len(self._art_cache) >= 4:
                self._art_cache.pop(next(iter(self._art_cache)))
            self._art_cache[key] = art
        return art

    def _soft(self, size: int, margin: int, rgb: RGB, amax: int) -> tuple[bytes, int]:
        key = (size, margin, rgb, amax)
        got = self._soft_cache.get(key)
        if got is None:
            got = _soft_rect_bgra(size, margin, rgb, amax)
            while len(self._soft_cache) >= 4:
                self._soft_cache.pop(next(iter(self._soft_cache)))
            self._soft_cache[key] = got
        return got

    def _build_head(self, gdi32, user32, L: dict, title: str, artist: str, app_label: str,
                    chip_rgb: RGB, acc: RGB, next_badge: bool) -> tuple[bytes, Optional[tuple[int, int]]]:
        hx, hy, hw, hh = L["head"]
        hs = L["hs"]
        align = L["align"]
        cy, ch, cs = hs["chip"]
        ty, th, tsz, tmin = hs["title"]
        ay, ah, asz = hs["artist"]
        eq_at: list[Optional[tuple[int, int]]] = [None]

        def draw(hc: int, ha: int) -> None:
            if app_label or next_badge:
                label = (f"NEXT · {app_label}" if app_label else "NEXT TRACK") if next_badge else f"NOW PLAYING · {app_label}"
                label = label.upper()
                tw = min(hw - _EQ_W - 40, _text_width(gdi32, user32, ha, label, cs, 600, 2))
                if next_badge:
                    # 曲が変わった直後は、代表色の札にする
                    pad = 14
                    bx = (hw - tw - pad * 2) // 2 if align == "center" else 0
                    _draw_round_rect(gdi32, hc, ha, bx, cy - 2, bx + tw + pad * 2, cy + ch + 2, ch + 4, _pm(acc, 235), 235)
                    ink = (16, 16, 22) if _luma(acc) > 150 else (255, 255, 255)
                    _pm_text(gdi32, user32, hc, ha, label, bx + pad, cy, hw - bx - pad, ch, cs, ink, 255, 700,
                             "left", tracking=2, valign="center")
                else:
                    total = _EQ_W + 10 + tw
                    bx = (hw - total) // 2 if align == "center" else 0
                    eq_at[0] = (bx, cy + ch // 2)
                    _pm_text(gdi32, user32, hc, ha, label, bx + _EQ_W + 10, cy, hw - bx - _EQ_W - 10, ch, cs, chip_rgb, 225, 600,
                             "left", tracking=2, valign="center")
            _pm_text(gdi32, user32, hc, ha, title, 0, ty, hw, th, tsz, (255, 255, 255), 255, 700, align,
                     min_size=tmin, shadow=70, valign="center")
            _pm_text(gdi32, user32, hc, ha, artist, 0, ay, hw, ah, asz, (255, 255, 255), 180, 400, align,
                     min_size=max(16, asz - 6), shadow=50, valign="center")

        return _render_layer(gdi32, hw, hh, draw), eq_at[0]

    def _build_lyrics(self, gdi32, user32, L: dict, lyric1: str, lyric2: str) -> tuple[bytes, int]:
        """歌詞の層と、中身の高さを返す。"""
        lx, ly, lw, lh = L["lyr"]
        card = L["style"] == "karaoke"
        bottom = [0]

        def draw(hc: int, ha: int) -> None:
            s1 = L["lyr_size"]
            r = _pm_text(gdi32, user32, hc, ha, lyric1, 0, 0, lw, lh, s1, (255, 255, 255), 255, 700, L["align"],
                         lines=L["lyr_lines"], min_size=int(s1 * 0.72), shadow=40 if card else 70)
            bottom[0] = r[3]
            y2 = (r[3] + max(8, s1 // 4)) if lyric1.strip() else 0
            if lyric2.strip() and y2 < lh:
                s2 = L["next_size"]
                # 次の行: カードの上は暗い色(Spotify)、ぼかし背景の上は薄い白(Apple Music)
                rgb, alpha = ((0, 0, 0), 125) if card else ((255, 255, 255), 105)
                r2 = _pm_text(gdi32, user32, hc, ha, lyric2, 0, y2, lw, lh - y2, s2, rgb, alpha, 600, L["align"],
                              lines=L["next_lines"], min_size=int(s2 * 0.75))
                bottom[0] = max(bottom[0], r2[3])

        data = _render_layer(gdi32, lw, lh, draw)
        return data, bottom[0]

    def _blend(self, msimg32, dst: int, src: int, x: int, y: int, w: int, h: int, alpha: int,
               sw: int = 0, sh: int = 0, src_alpha: bool = True) -> None:
        if alpha <= 0:
            return
        msimg32.AlphaBlend(dst, x, y, w, h, src, 0, 0, sw or w, sh or h, _blend_fn(alpha, src_alpha))

    def render_frame_bgra(self, now: Optional[float] = None) -> bytes:
        """現在時刻の 1280×720 BGRA 合成フレームを 1 枚生成して返す(テスト・配信共用)。"""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            title, artist = self._title, self._artist
            lyric1, lyric2 = self._lyric1, self._lyric2
            pos, pos_at, end, app_label = self._pos, self._pos_at, self._end, self._app_label
            cur_cov, cur_real, cur_cid = self._cur_cover, self._cur_real, self._cur_cover_id
            prev_cov, prev_real, prev_cid = self._prev_cover, self._prev_real, self._prev_cover_id
            cur_bg, cur_bid, bg_mean = self._cur_bg, self._cur_bg_id, self._cur_bg_mean
            prev_bg, prev_bid = self._prev_bg, self._prev_bg_id
            cur_pal, prev_pal = self._cur_palette, self._prev_palette
            trans_at, pal_at = self._trans_at, self._palette_at

        beat, bars = 0.0, [0.0] * 16
        if self._beat_fn is not None:
            try:
                beat, _bass, bars = self._beat_fn()
            except Exception:  # noqa: BLE001
                pass
        bars = list(bars) or [0.0]
        if not self.beat_react:
            beat = 0.0

        eff_pal = self._effective_palette(ts, prev_pal, cur_pal, pal_at)
        acc1 = eff_pal[1]
        acc_q: RGB = ((acc1[0] & ~7), (acc1[1] & ~7), (acc1[2] & ~7)) if self.color_theme else (235, 235, 242)
        light = lerp_rgb((255, 255, 255), acc1, 0.28) if self.color_theme else (240, 240, 245)
        chip_rgb = lerp_rgb((255, 255, 255), acc_q, 0.35) if self.color_theme else (225, 225, 232)

        trans_dt = ts - trans_at
        in_trans = self.transition and (0.0 <= trans_dt < 1.6)
        next_badge = bool(self.transition and (0.0 <= trans_dt < 1.5))
        has_lyr = self.show_lyrics and bool((lyric1 or "").strip() or (lyric2 or "").strip())
        lkey = (self.lyric_style, has_lyr, self.show_progress, self.visualizer)
        L = canvas_layout(*lkey)

        with _GDI_LOCK:
            gdi32, user32 = _init_win32()
            msimg32 = _MSIMG32
            hdc, hbmp, old, bits = _make_dib(gdi32, W, H)
            gdi32.SetStretchBltMode(hdc, _HALFTONE)
            gdi32.SetBrushOrgEx(hdc, 0, 0, None)
            try:
                # 1) 背景(ゆっくり動く。曲の切り替えでは、旧→新をクロスフェード)
                if self._bg_mode == "card":
                    ox, oy = PAN_X, PAN_Y
                else:
                    ox = PAN_X + int(round(PAN_X * 0.9 * math.sin(ts * math.tau / 47.0)))
                    oy = PAN_Y + int(round(PAN_Y * 0.9 * math.sin(ts * math.tau / 61.0 + 1.3)))
                bg_dc = self._dib(gdi32, "bg", cur_bid, cur_bg, BGF_W, BGF_H)
                if in_trans and prev_bg is not None and trans_dt < 1.2:
                    pdc = self._dib(gdi32, "bg_prev", prev_bid, prev_bg, BGF_W, BGF_H)
                    gdi32.BitBlt(hdc, 0, 0, W, H, pdc, ox, oy, _SRCCOPY)
                    a = _clamp8(255.0 * _ease_out_cubic(trans_dt / 1.2))
                    msimg32.AlphaBlend(hdc, 0, 0, W, H, bg_dc, ox, oy, W, H, _blend_fn(a, False))
                else:
                    gdi32.BitBlt(hdc, 0, 0, W, H, bg_dc, ox, oy, _SRCCOPY)

                # 2) ジャケット(柔らかい影 + ビートで光る + 角丸)
                ax, ay, asz = L["art"]
                margin = max(18, asz // 6)
                sh, s2 = self._soft(asz, margin, (0, 0, 0), 150)
                sdc = self._dib(gdi32, "shadow", (asz, margin), sh, s2, s2)
                self._blend(msimg32, hdc, sdc, ax - margin, ay - margin + max(4, asz // 26), s2 * 2, s2 * 2, 255, s2, s2)
                if self.beat_react and beat > 0.02:
                    glow_rgb = ((cur_pal[1][0] & ~15), (cur_pal[1][1] & ~15), (cur_pal[1][2] & ~15)) if self.color_theme else (200, 210, 255)
                    gl, g2 = self._soft(asz, margin, glow_rgb, 170)
                    gdc = self._dib(gdi32, "glow", (asz, margin, glow_rgb), gl, g2, g2)
                    self._blend(msimg32, hdc, gdc, ax - margin, ay - margin, g2 * 2, g2 * 2, _clamp8(min(1.0, beat) * 190), g2, g2)
                rad = L["radius"]
                art = self._art(gdi32, user32, cur_cid, cur_cov, cur_real, asz, rad, light)
                adc = self._dib(gdi32, "art", (cur_cid, asz, rad), art, asz, asz)
                if in_trans and prev_cov is not None and trans_dt < 0.9:
                    part = self._art(gdi32, user32, prev_cid, prev_cov, prev_real, asz, rad, light)
                    pdc = self._dib(gdi32, "art_prev", (prev_cid, asz, rad), part, asz, asz)
                    self._blend(msimg32, hdc, pdc, ax, ay, asz, asz, 255)
                    self._blend(msimg32, hdc, adc, ax, ay, asz, asz, _clamp8(255.0 * _ease_out_cubic(trans_dt / 0.9)))
                else:
                    self._blend(msimg32, hdc, adc, ax, ay, asz, asz, 255)

                # 3) 波形(半透明に見える色で、上下に伸びる細い棒)
                if L["vis"] is not None:
                    self._draw_visualizer(gdi32, hdc, L["vis"], bars, beat, light, bg_mean)

                # 4) 再生バー(毎フレーム、なめらかに進む)と、その下の時間
                if L["prog"] is not None and pos is not None and end > 1.0:
                    shown = min(end, pos + min(1.1, max(0.0, ts - pos_at)))
                    self._draw_progress(gdi32, user32, hdc, L["prog"], pos, shown, end, light, bg_mean)

                # 5) 歌詞(行が変わると、上へ流れる)
                if L["lyr"] is not None:
                    key = (lyric1, lyric2, lkey)
                    if self._lyr is None or self._lyr[0] != key:
                        if self._lyr is not None and self.transition and self._lyr[0][2] == lkey:   # デザインを変えたときは、流さない
                            self._lyr_prev, self._lyr_at = self._lyr, ts
                        data, used = self._build_lyrics(gdi32, user32, L, lyric1, lyric2)
                        x, y, w, h = L["lyr"]
                        if L.get("lyr_center"):
                            y += max(0, (h - used) // 2)          # 今の行を、画面の中ほどに(Apple Music の歌詞)
                        self._lyr = (key, data, (x, y, w, h), next(self._ids))
                elif self._lyr is not None:
                    if self.transition:
                        self._lyr_prev, self._lyr_at = self._lyr, ts
                    self._lyr = None
                # 古い行は 0.16 秒で上へ消え、少し遅れて新しい行が下から入る(重なって読みにくくならないように)
                dt = ts - self._lyr_at
                moving = self.transition and 0.0 <= dt < 0.40
                if moving and self._lyr_prev is not None and dt < 0.16:
                    e_out = _ease_out_cubic(dt / 0.16)
                    _k, data, (x, y, w, h), lid = self._lyr_prev
                    ldc = self._dib(gdi32, "lyr_prev", lid, data, w, h)
                    self._blend(msimg32, hdc, ldc, x, y - int(round(14 * e_out)), w, h, _clamp8(255.0 * (1.0 - e_out)))
                if self._lyr is not None:
                    e_in = _ease_out_cubic(max(0.0, dt - 0.10) / 0.30) if moving else 1.0
                    _k, data, (x, y, w, h), lid = self._lyr
                    ldc = self._dib(gdi32, "lyr", lid, data, w, h)
                    self._blend(msimg32, hdc, ldc, x, y + int(round(18 * (1.0 - e_in))), w, h, _clamp8(255.0 * e_in))

                # 6) 見出し(切り替え直後は、下からスライドイン)
                hkey = (title, artist, app_label, next_badge, acc_q, lkey)
                if self._head is None or self._head[0] != hkey:
                    data, eq_at = self._build_head(gdi32, user32, L, title, artist, app_label, chip_rgb, acc_q, next_badge)
                    self._head = (hkey, data, L["head"], eq_at, next(self._ids))
                _k, data, (x, y, w, h), eq_at, hid = self._head
                slide, ha = 0, 255
                if in_trans and trans_dt < 0.6:
                    slide = int(round(24.0 * (1.0 - _ease_out_cubic(trans_dt / 0.6))))
                    ha = _clamp8(255.0 * min(1.0, trans_dt / 0.4))
                hdc_head = self._dib(gdi32, "head", hid, data, w, h)
                self._blend(msimg32, hdc, hdc_head, x, y + slide, w, h, ha)
                if eq_at is not None and not next_badge:
                    self._draw_eq_icon(gdi32, hdc, x + eq_at[0], y + slide + eq_at[1], bars, light, bg_mean)

                n = W * H * 4
                return bytes((ctypes.c_ubyte * n).from_address(bits.value))
            finally:
                _free_dib(gdi32, hdc, hbmp, old)

    @staticmethod
    def _draw_eq_icon(gdi32, hdc: int, x: int, cy: int, bars: list[float], light: RGB, bg_mean: RGB) -> None:
        """「再生中」の左の、3 本の小さなイコライザー(Spotify・Apple Music の再生中の印)。"""
        n = len(bars)
        col = lerp_rgb(bg_mean, light, 0.92)
        for k, (idx, rest) in enumerate(((1, 7), (n // 2, 12), (n - 3, 9))):
            v = bars[max(0, min(n - 1, idx))]
            hh = max(rest if v < 0.04 else 4, 4 + int(round(min(1.0, v * 1.4) * 12)))   # 無音でも「…」に見えない高さ
            bx = x + k * 7
            _draw_solid_round_rect(gdi32, hdc, bx, cy + 8 - hh, bx + 4, cy + 8, 3, col)

    def _draw_visualizer(self, gdi32, hdc: int, vis: tuple, bars: list[float], beat: float,
                         light: RGB, bg_mean: RGB) -> None:
        mode, x, cy, w, half = vis
        n_in = len(bars)
        bw = 6

        def one(bx: int, u: float) -> None:
            lv = bars[min(n_in - 1, int(u * n_in))]
            hh = 3 + int(round(lv * (half - 3) + (beat * 6.0 * (1.0 - u) if self.beat_react else 0.0)))
            hh = min(half, hh)
            # 背景になじむ半透明風の色。音が大きい棒ほど明るい
            col = lerp_rgb(bg_mean, light, 0.26 + 0.50 * min(1.0, lv * 1.2 + 0.08))
            _draw_solid_round_rect(gdi32, hdc, bx, cy - hh, bx + bw, cy + hh, bw, col)

        if mode == "row":
            gap = 5
            n = max(2, (w + gap) // (bw + gap))
            x0 = x + (w - (n * (bw + gap) - gap)) // 2
            mid = (n - 1) / 2.0
            for i in range(n):
                one(x0 + i * (bw + gap), abs(i - mid) / mid)      # 中央が低音、外側が高音
        else:  # flank: ジャケットの左右に、低音がジャケットの近く
            art = w
            gap = 6
            span = min(330, x - 72)
            n = max(2, (span + gap) // (bw + gap))
            for i in range(n):
                u = i / (n - 1)
                one(x - 40 - bw - i * (bw + gap), u)
                one(x + art + 40 + i * (bw + gap), u)

    @staticmethod
    def _draw_progress(gdi32, user32, hdc: int, prog: tuple, pos: float, shown: float, end: float,
                       light: RGB, bg_mean: RGB) -> None:
        """Apple Music と同じ、細いバーの下に「経過時間」と「-残り時間」。"""
        px, py, pw = prog
        track = lerp_rgb(bg_mean, (255, 255, 255), 0.24)
        fill = lerp_rgb(bg_mean, light, 0.94)
        _draw_solid_round_rect(gdi32, hdc, px, py, px + pw, py + 6, 6, track)
        fw = int(round(pw * max(0.0, min(1.0, shown / end))))
        if fw >= 6:
            _draw_solid_round_rect(gdi32, hdc, px, py, px + fw, py + 6, 6, fill)
        tcol = lerp_rgb(bg_mean, (255, 255, 255), 0.66)
        p = max(0.0, min(pos, end))
        _direct_text(gdi32, user32, hdc, _mmss(p), px, py + 14, 140, 26, 18, tcol, 600, "left")
        _direct_text(gdi32, user32, hdc, "-" + _mmss(end - int(p)), px + pw - 140, py + 14, 140, 26, 18, tcol, 600, "right")

    def start(self) -> int:
        """ローカル TCP サーバーと 24fps レンダリングスレッドを開始し、待ち受けポートを返す。"""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        srv.settimeout(0.5)
        self._srv = srv
        self.port = srv.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True, name="music-canvas")
        self._thread.start()
        return self.port

    def _serve_loop(self) -> None:
        step = 1.0 / self.fps
        while not self._stop.is_set():
            srv = self._srv
            if srv is None:
                return
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.settimeout(2.0)
                with self._lock:
                    self._conn = conn
                nxt = time.monotonic()
                last: Optional[bytes] = None
                while not self._stop.is_set():
                    try:
                        frame = last = self.render_frame_bgra()
                    except Exception:  # noqa: BLE001  (描けなくても、直前の絵を送り続ける: 止めると、配信の映像が止まる)
                        if not self._render_failed:
                            log.exception("音楽の画面を描けません(直前の絵を送ります)")
                        self._render_failed = True
                        frame = last if last is not None else bytes(W * H * 4)
                    conn.sendall(frame)
                    self.frames += 1
                    nxt += step
                    delay = nxt - time.monotonic()
                    if delay > 0:
                        if self._stop.wait(delay):
                            break
                    elif delay < -1.0:
                        nxt = time.monotonic()
            except OSError:
                pass
            finally:
                with self._lock:
                    if self._conn is conn:
                        self._conn = None
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        srv, self._srv = self._srv, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        th, self._thread = self._thread, None
        if th is not None:
            th.join(2.5)
        if th is None or not th.is_alive():
            self._free_dibs()      # 描画スレッドが止まってから、GDI の画像を返す
