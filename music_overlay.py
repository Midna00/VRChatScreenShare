"""音楽モード用の多言語テキスト・再生バー・歌詞オーバーレイおよび 24fps リアルタイム演出合成器。

Windows 標準の GDI (DrawTextW + AlphaBlend + システムの FontLink / Uniscribe) を使うため、
日本語・韓国語(ハングル)・中国語(簡体字/繁体字)・キリル文字・タイ語・アラビア語・欧文が
同じ 1 行に混在していても文字化け(豆腐化)せず、追加ライブラリなしで高速に描画できる。

追加演出(すべて個別オン/オフ可能):
- ジャケット代表色テーマ(2〜3 色抽出・背景グラデーション・波形・再生バー・歌詞アクセントへ反映、曲間で滑らかに補間)
- ビート連動演出(48kHz PCM の低音 RMS / 拍検知でジャケットを少し拡大・背景を柔らかく明滅)
- 曲切り替え演出(ジャケットのクロスフェード・曲名のスライドイン・「NEXT」バッジ 1.5 秒表示)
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
COVER_PX = 320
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


def make_placeholder_bgra(size: int = COVER_PX, rgb: RGB = (44, 44, 48)) -> bytes:
    """ジャケット未取得時のプレースホルダ BGRA(暗めグラデーション＋音符シルエット風フレーム)。"""
    buf = bytearray(size * size * 4)
    r0, g0, b0 = rgb
    for y in range(size):
        k = 0.85 + 0.30 * (1.0 - y / max(1, size - 1))
        br, bg, bb = _clamp8(r0 * k), _clamp8(g0 * k), _clamp8(b0 * k)
        row = bytes((bb, bg, br, 255)) * size
        buf[y * size * 4:(y + 1) * size * 4] = row
    return bytes(buf)


def make_bg_bgra(cover_bgra: Optional[bytes], cov_size: int, palette: Palette,
                 use_blur: bool = True, use_theme: bool = True) -> bytes:
    """64×36 の背景 BGRA を生成する(GDI StretchBlt HALFTONE で 1280×720 へ滑らか拡大する)。"""
    bg_dark, acc1, acc2 = palette if use_theme else NEUTRAL_PALETTE
    # 1) テーマ色ベースの斜めグラデーションを作る
    base = bytearray(BG_W * BG_H * 4)
    c_tl = lerp_rgb(bg_dark, acc1, 0.24 if use_theme else 0.0)
    c_br = lerp_rgb(bg_dark, acc2, 0.22 if use_theme else 0.0)
    for y in range(BG_H):
        vy = y / max(1, BG_H - 1)
        for x in range(BG_W):
            vx = x / max(1, BG_W - 1)
            t = 0.5 * vx + 0.5 * vy
            r, g, b = lerp_rgb(c_tl, c_br, t)
            # 画面中央上部(ジャケット裏)に柔らかな放射グローを足す
            dx = (vx - 0.5) * 1.4
            dy = (vy - 0.32) * 1.6
            glow = max(0.0, 1.0 - math.hypot(dx, dy)) ** 2 * (0.20 if use_theme else 0.05)
            r = _clamp8(r + acc1[0] * glow)
            g = _clamp8(g + acc1[1] * glow)
            b = _clamp8(b + acc1[2] * glow)
            off = (y * BG_W + x) * 4
            base[off] = b
            base[off + 1] = g
            base[off + 2] = r
            base[off + 3] = 255

    if not use_blur or not cover_bgra or cov_size <= 0 or len(cover_bgra) < cov_size * cov_size * 4:
        return bytes(base)

    # 2) ジャケット中央 16:9 領域を 64×36 へ縮小し、2 パスの 3×3 ボックスぼかしを適用
    crop_h = max(1, int(cov_size * 9 / 16))
    y0 = max(0, (cov_size - crop_h) // 2)
    grid = [[(0.0, 0.0, 0.0)] * BG_W for _ in range(BG_H)]
    for y in range(BG_H):
        sy = min(cov_size - 1, y0 + int(y * crop_h / BG_H))
        for x in range(BG_W):
            sx = min(cov_size - 1, int(x * cov_size / BG_W))
            off = (sy * cov_size + sx) * 4
            grid[y][x] = (float(cover_bgra[off + 2]), float(cover_bgra[off + 1]), float(cover_bgra[off]))

    for _ in range(2):
        nxt = [[(0.0, 0.0, 0.0)] * BG_W for _ in range(BG_H)]
        for y in range(BG_H):
            y_lo = max(0, y - 1)
            y_hi = min(BG_H - 1, y + 1)
            for x in range(BG_W):
                x_lo = max(0, x - 1)
                x_hi = min(BG_W - 1, x + 1)
                sr = sg = sb = 0.0
                cnt = 0
                for yy in range(y_lo, y_hi + 1):
                    row = grid[yy]
                    for xx in range(x_lo, x_hi + 1):
                        cr, cg, cb = row[xx]
                        sr += cr
                        sg += cg
                        sb += cb
                        cnt += 1
                nxt[y][x] = (sr / cnt, sg / cnt, sb / cnt)
        grid = nxt

    # ぼかしたジャケット(暗め 42%)とテーマグラデーション(58% / 無テーマ時は暗め 100%)を合成
    blend_theme = 0.48 if use_theme else 0.15
    for y in range(BG_H):
        row = grid[y]
        for x in range(BG_W):
            cr, cg, cb = row[x]
            off = (y * BG_W + x) * 4
            br, bg, bb = base[off + 2], base[off + 1], base[off]
            # ジャケット自体は黒 58% で落ち着かせて白文字の可読性を確保
            dr, dg, db = cr * 0.42, cg * 0.42, cb * 0.42
            base[off + 2] = _clamp8(dr * (1.0 - blend_theme) + br * blend_theme)
            base[off + 1] = _clamp8(dg * (1.0 - blend_theme) + bg * blend_theme)
            base[off] = _clamp8(db * (1.0 - blend_theme) + bb * blend_theme)
            base[off + 3] = 255
    return bytes(base)


def _make_pulse_glow_bgra(rgb: RGB) -> bytes:
    """ビート連動で背景にふわっと重ねる 64×36 のプリマルチプライド放射グロー BGRA。"""
    r, g, b = rgb
    buf = bytearray(BG_W * BG_H * 4)
    for y in range(BG_H):
        vy = (y / max(1, BG_H - 1) - 0.36) * 1.5
        for x in range(BG_W):
            vx = (x / max(1, BG_W - 1) - 0.5) * 1.35
            d = math.hypot(vx, vy)
            a = max(0.0, 1.0 - d) ** 1.8
            a8 = _clamp8(a * 255.0)
            off = (y * BG_W + x) * 4
            buf[off] = (b * a8) // 255
            buf[off + 1] = (g * a8) // 255
            buf[off + 2] = (r * a8) // 255
            buf[off + 3] = a8
    return bytes(buf)


def _render_premul_text_bgra(
    gdi32, user32,
    title: str, artist: str, lyric1: str, lyric2: str,
    pos: Optional[float], end: float,
    show_progress: bool, show_lyrics: bool, style: str, has_extras: bool,
    app_label: str, part: str, accent_rgb: Optional[RGB], next_badge: bool,
) -> bytes:
    """指定パート('header' または 'body')を 1280×720 プリマルチプライド BGRA バイト列に描画する。"""
    hdc_col, bmp_col, old_col, bits_col = _make_dib(gdi32, W, H)
    hdc_alp, bmp_alp, old_alp, bits_alp = _make_dib(gdi32, W, H)
    try:
        _draw_music_text_into(
            gdi32, user32, hdc_col, hdc_alp,
            title=title, artist=artist, lyric1=lyric1, lyric2=lyric2,
            pos=pos, end=end, show_progress=show_progress, show_lyrics=show_lyrics,
            style=style, has_extras=has_extras, app_label=app_label, part=part,
            accent_rgb=accent_rgb, next_badge=next_badge,
        )
        n = W * H * 4
        out = bytearray((ctypes.c_ubyte * n).from_address(bits_col.value))
        raw_alp = bytes((ctypes.c_ubyte * n).from_address(bits_alp.value))
        out[3::4] = raw_alp[0::4]
        return bytes(out)
    finally:
        _free_dib(gdi32, hdc_col, bmp_col, old_col)
        _free_dib(gdi32, hdc_alp, bmp_alp, old_alp)


class MusicCanvas:
    """音楽モード用の 24fps リアルタイム GDI 合成器＋ローカル TCP rawvideo 配信サーバー。

    - ジャケット代表色テーマ(曲間で 1.0 秒かけて滑らかに色補間)
    - 低音ビート連動(ジャケット拡大＋背景の柔らかい明滅＋テーマ色 28 本イコライザーバー)
    - 曲切り替え演出(1.2 秒ジャケットクロスフェード・0.7 秒曲名スライドイン・1.5 秒「NEXT」バッジ)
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

        self.port = 0
        self.frames = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._srv: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

        # 状態(スレッドセーフに更新)
        self._title = "音楽を再生してください"
        self._artist = ""
        self._lyric1 = ""
        self._lyric2 = ""
        self._pos: Optional[float] = None
        self._end = 0.0
        self._app_label = ""
        self._track_key = ""
        self._trans_at = -10.0

        placeholder = make_placeholder_bgra(COVER_PX)
        self._cur_cover: bytes = placeholder
        self._prev_cover: Optional[bytes] = None
        self._cover_ver = 1
        self._cur_palette: Palette = DEFAULT_PALETTE if self.color_theme else NEUTRAL_PALETTE
        self._prev_palette: Palette = self._cur_palette
        self._palette_at = -10.0
        self._cur_bg: bytes = make_bg_bgra(None, 0, self._cur_palette, use_blur=self.blur_bg, use_theme=self.color_theme)
        self._prev_bg: Optional[bytes] = None

        # GDI キャッシュ(描画スレッド専用)
        self._head_key: Optional[tuple] = None
        self._body_key: Optional[tuple] = None
        self._head_bgra: Optional[bytes] = None
        self._body_bgra: Optional[bytes] = None
        self._glow_accent: Optional[RGB] = None
        self._glow_bgra: Optional[bytes] = None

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
                    self._prev_cover = self._cur_cover
                    self._prev_bg = self._cur_bg
                    self._prev_palette = self._cur_palette
                self._trans_at = ts
                self._palette_at = ts
            if track_key:
                self._track_key = track_key
            self._title = title
            self._artist = artist
            self._lyric1 = lyric1
            self._lyric2 = lyric2
            self._pos = pos
            self._end = float(end or 0.0)
            self._app_label = app_label

    def update_cover(self, cover_path: Optional[Path], bgra_override: Optional[bytes] = None,
                     now: Optional[float] = None) -> Palette:
        """ジャケット画像を読み込み、代表色抽出とぼかし背景更新を行う。"""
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
        new_bg = make_bg_bgra(cov if has_real else None, COVER_PX if has_real else 0,
                              pal, use_blur=self.blur_bg, use_theme=self.color_theme)
        with self._lock:
            # 進行中の曲切替でなければ旧ジャケット/旧背景を退避し、旧パレットは常に保持して色補間する
            if self._prev_cover is None or (ts - self._trans_at) > 1.3:
                self._prev_cover = self._cur_cover
                self._prev_bg = self._cur_bg
            if (ts - self._palette_at) > 1.3:
                self._prev_palette = self._cur_palette
            self._cur_cover = cov
            self._cur_palette = pal
            self._cur_bg = new_bg
            self._cover_ver += 1
            self._palette_at = ts
            if self.transition and self._track_key and (ts - self._trans_at) > 1.3:
                # カバーだけ遅れて到着した直後も滑らかにクロスフェードする
                self._trans_at = ts
        return pal

    def _effective_palette(self, ts: float, prev_p: Palette, cur_p: Palette, pal_at: float) -> Palette:
        if not self.color_theme:
            return NEUTRAL_PALETTE
        dt = ts - pal_at
        if 0.0 <= dt < 1.0:
            return lerp_palette(prev_p, cur_p, _ease_out_cubic(dt / 1.0))
        return cur_p

    def render_frame_bgra(self, now: Optional[float] = None) -> bytes:
        """現在時刻の 1280×720 BGRA 合成フレームを 1 枚生成して返す(テスト・配信共用)。"""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            title, artist = self._title, self._artist
            lyric1, lyric2 = self._lyric1, self._lyric2
            pos, end, app_label = self._pos, self._end, self._app_label
            cur_cov, prev_cov = self._cur_cover, self._prev_cover
            cur_bg, prev_bg = self._cur_bg, self._prev_bg
            cur_pal, prev_pal = self._cur_palette, self._prev_palette
            trans_at, pal_at = self._trans_at, self._palette_at

        beat, bass, bars = (0.0, 0.0, [0.0] * 16)
        if self._beat_fn is not None:
            try:
                beat, bass, bars = self._beat_fn()
            except Exception:  # noqa: BLE001
                pass
        if not self.beat_react:
            beat = 0.0

        eff_pal = self._effective_palette(ts, prev_pal, cur_pal, pal_at)
        acc1, acc2 = eff_pal[1], eff_pal[2]
        # テキストキャッシュの揺れを防ぐため、テキスト用アクセント色は量子化(8 刻み)して再描画頻度を抑える
        acc_q: Optional[RGB] = ((acc1[0] & ~7), (acc1[1] & ~7), (acc1[2] & ~7)) if self.color_theme else None

        trans_dt = ts - trans_at
        in_trans = self.transition and (0.0 <= trans_dt < 1.6)
        next_badge = bool(self.transition and (0.0 <= trans_dt < 1.5))
        has_extras = bool(self.show_progress or self.visualizer)
        pos_bucket = int(pos) if (self.show_progress and pos is not None and end > 1.0) else -1
        end_bucket = int(end) if (self.show_progress and end > 1.0) else 0

        head_key = (title, artist, app_label, self.lyric_style, has_extras, acc_q, next_badge)
        body_key = (lyric1, lyric2, pos_bucket, end_bucket, self.show_progress, self.show_lyrics, self.lyric_style, has_extras, acc_q)

        with _GDI_LOCK:
            gdi32, user32 = _init_win32()
            msimg32 = _MSIMG32
            if head_key != self._head_key or self._head_bgra is None:
                self._head_bgra = _render_premul_text_bgra(
                    gdi32, user32, title, artist, "", "", None, 0.0,
                    False, False, self.lyric_style, has_extras, app_label, "header", acc_q, next_badge,
                )
                self._head_key = head_key
            if body_key != self._body_key or self._body_bgra is None:
                self._body_bgra = _render_premul_text_bgra(
                    gdi32, user32, "", "", lyric1, lyric2,
                    pos=(pos if pos_bucket >= 0 else None), end=end,
                    show_progress=self.show_progress, show_lyrics=self.show_lyrics,
                    style=self.lyric_style, has_extras=has_extras, app_label="", part="body",
                    accent_rgb=acc_q, next_badge=False,
                )
                self._body_key = body_key
            if self.beat_react and (self._glow_accent != acc_q or self._glow_bgra is None):
                self._glow_bgra = _make_pulse_glow_bgra(acc_q or (160, 195, 255))
                self._glow_accent = acc_q

            hdc, hbmp, old, bits = _make_dib(gdi32, W, H)
            gdi32.SetStretchBltMode(hdc, _HALFTONE)
            gdi32.SetBrushOrgEx(hdc, 0, 0, None)
            try:
                # 1) 背景(曲切替中は旧背景→新背景をクロスフェード)
                bg_alpha = 255
                if in_trans and prev_bg is not None and trans_dt < 1.2:
                    bg_alpha = _clamp8(255.0 * _ease_out_cubic(trans_dt / 1.2))
                    self._blit_raw(gdi32, msimg32, hdc, prev_bg, BG_W, BG_H, 0, 0, W, H, 255, False)
                    if bg_alpha > 0:
                        self._blit_raw(gdi32, msimg32, hdc, cur_bg, BG_W, BG_H, 0, 0, W, H, bg_alpha, False)
                else:
                    self._blit_raw(gdi32, msimg32, hdc, cur_bg, BG_W, BG_H, 0, 0, W, H, 255, False)

                # 2) ビート連動の柔らかい背景明滅グロー
                if self.beat_react and beat > 0.015 and self._glow_bgra is not None:
                    glow_a = _clamp8(min(54.0, beat * 46.0 + bass * 10.0))
                    if glow_a > 1:
                        self._blit_raw(gdi32, msimg32, hdc, self._glow_bgra, BG_W, BG_H, 0, 0, W, H, glow_a, True)

                # 3) ジャケット(ビート拡大 + テーマ色フレーム + 曲切替クロスフェード)
                cov_size, cov_x, cov_y = cover_layout(self.lyric_style, has_extras)
                scale = 1.0 + (0.065 * beat if self.beat_react else 0.0)
                dw = max(32, int(round(cov_size * scale)))
                dh = dw
                dx = cov_x - (dw - cov_size) // 2
                dy = cov_y - (dh - cov_size) // 2

                # 枠のほんのりテーマ色ハロー
                pad = 4 + (int(round(beat * 4)) if self.beat_react else 0)
                frame_col = lerp_rgb((28, 28, 34), acc1, 0.35 + (0.35 * beat if self.beat_react else 0.0)) if self.color_theme else (42, 42, 48)
                _draw_solid_round_rect(gdi32, hdc, dx - pad, dy - pad, dx + dw + pad, dy + dh + pad, 14, frame_col)

                if in_trans and prev_cov is not None and trans_dt < 1.2:
                    cov_alpha = _clamp8(255.0 * _ease_out_cubic(trans_dt / 1.2))
                    self._blit_raw(gdi32, msimg32, hdc, prev_cov, COVER_PX, COVER_PX, dx, dy, dw, dh, 255, False)
                    if cov_alpha > 0:
                        self._blit_raw(gdi32, msimg32, hdc, cur_cov, COVER_PX, COVER_PX, dx, dy, dw, dh, cov_alpha, False)
                else:
                    self._blit_raw(gdi32, msimg32, hdc, cur_cov, COVER_PX, COVER_PX, dx, dy, dw, dh, 255, False)

                # 4) テーマ色イコライザー・ビジュアライザー(28 本対称バー)
                if self.visualizer:
                    self._draw_visualizer_bars(gdi32, hdc, bars, acc1, acc2, beat)

                # 5) 歌詞・再生バー(固定位置)
                if self._body_bgra is not None:
                    self._blit_raw(gdi32, msimg32, hdc, self._body_bgra, W, H, 0, 0, W, H, 255, True)

                # 6) 曲名・アーティスト・NEXT バッジ(切替直後 0.72 秒は下からスライドイン + フェードイン)
                if self._head_bgra is not None:
                    slide_y = 0
                    head_alpha = 255
                    if in_trans and trans_dt < 0.72:
                        e = _ease_out_cubic(trans_dt / 0.72)
                        slide_y = int(round(26.0 * (1.0 - e)))
                        head_alpha = _clamp8(255.0 * min(1.0, trans_dt / 0.42))
                    if head_alpha > 1:
                        self._blit_raw(gdi32, msimg32, hdc, self._head_bgra, W, H, 0, slide_y, W, H, head_alpha, True)

                n = W * H * 4
                return bytes((ctypes.c_ubyte * n).from_address(bits.value))
            finally:
                _free_dib(gdi32, hdc, hbmp, old)

    @staticmethod
    def _blit_raw(gdi32, msimg32, dst_hdc: int, src_bgra: bytes, sw: int, sh: int,
                  dx: int, dy: int, dw: int, dh: int, alpha: int, src_alpha: bool) -> None:
        shdc, sbmp, sold, sbits = _make_dib(gdi32, sw, sh)
        try:
            ctypes.memmove(sbits.value, src_bgra, sw * sh * 4)
            if alpha >= 255 and not src_alpha:
                if sw == dw and sh == dh:
                    gdi32.BitBlt(dst_hdc, dx, dy, dw, dh, shdc, 0, 0, _SRCCOPY)
                else:
                    gdi32.StretchBlt(dst_hdc, dx, dy, dw, dh, shdc, 0, 0, sw, sh, _SRCCOPY)
            else:
                msimg32.AlphaBlend(dst_hdc, dx, dy, dw, dh, shdc, 0, 0, sw, sh, _blend_fn(alpha, src_alpha))
        finally:
            _free_dib(gdi32, shdc, sbmp, sold)

    def _draw_visualizer_bars(self, gdi32, hdc: int, bars: list[float], acc1: RGB, acc2: RGB, beat: float) -> None:
        # 28 本の中央対称バー(低音が中央寄り・高音が外側へ広がるクラブ/チル風配置)
        half = 14
        total = half * 2
        bar_w = 18
        gap = 8
        span = total * bar_w + (total - 1) * gap
        x0 = (W - span) // 2
        base_y = H - 16
        max_h = 54
        n_in = max(1, len(bars))
        for i in range(total):
            dist = abs(i - (half - 0.5)) / half  # 0=中央(低音), 1=端(高音)
            bi = min(n_in - 1, int(dist * n_in))
            lv = bars[bi] if bi < len(bars) else 0.0
            bh = max(5, int(round(5 + lv * (max_h - 5) + (beat * 8.0 * (1.0 - dist) if self.beat_react else 0.0))))
            bh = min(max_h + 10, bh)
            col = lerp_rgb(acc1, acc2, dist) if self.color_theme else (235, 235, 242)
            # 音が出ていない静かなバーは落ち着いた明るさにする
            col = lerp_rgb((55, 58, 68), col, 0.35 + 0.65 * min(1.0, lv * 1.3 + 0.15))
            bx = x0 + i * (bar_w + gap)
            _draw_solid_round_rect(gdi32, hdc, bx, base_y - bh, bx + bar_w, base_y, 6, col)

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
                while not self._stop.is_set():
                    frame = self.render_frame_bgra()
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
