"""アプリのアイコン(assets/icon.ico)を、外部ライブラリなしで生成する。ui/icon.svg と同じ見た目。"""
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
SIZES = (256, 64, 48, 32, 16)


def lerp(a, b, t):
    return a + (b - a) * t


def sample(u: float, v: float):
    """単位正方形(0..1)上の点の色(RGBA)。角丸の四角 + 青のグラデーション + 画面と再生マーク。"""
    r = 15 / 64
    x, y = u, v
    # 角丸の内側判定
    cx = min(max(x, r), 1 - r)
    cy = min(max(y, r), 1 - r)
    if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return (0, 0, 0, 0)
    top, bottom = (0x4D, 0xA3, 0xFF), (0x0A, 0x6F, 0xE0)
    col = tuple(int(lerp(top[i], bottom[i], y)) for i in range(3))
    white = (255, 255, 255)

    def in_round_rect_stroke(x0, y0, x1, y1, rad, w):
        def inside(px, py, a, b, c, d, rr):
            qx = min(max(px, a + rr), c - rr)
            qy = min(max(py, b + rr), d - rr)
            return a <= px <= c and b <= py <= d and (px - qx) ** 2 + (py - qy) ** 2 <= rr * rr
        return inside(x, y, x0, y0, x1, y1, rad) and not inside(x, y, x0 + w, y0 + w, x1 - w, y1 - w, max(rad - w, 0))

    # 画面の枠
    if in_round_rect_stroke(12 / 64, 16 / 64, 52 / 64, 43 / 64, 5 / 64, 3.5 / 64):
        col = white
    # 再生マーク
    px, py = x * 64, y * 64
    if 28 <= px <= 37 and 24.5 <= py <= 35.5:
        t = (px - 28) / 9
        half = 5.5 * (1 - t)
        if abs(py - 30) <= half:
            col = white
    # スタンド
    if 24 <= px <= 40 and 47.25 <= py <= 50.75:
        col = white
    return col + (255,)


def render(size: int) -> bytes:
    ss = 3  # スーパーサンプリング
    rows = []
    for j in range(size):
        row = bytearray([0])  # PNG フィルタなし
        for i in range(size):
            acc = [0, 0, 0, 0]
            for sj in range(ss):
                for si in range(ss):
                    r, g, b, a = sample((i + (si + 0.5) / ss) / size, (j + (sj + 0.5) / ss) / size)
                    acc[0] += r * a
                    acc[1] += g * a
                    acc[2] += b * a
                    acc[3] += a
            n = ss * ss
            a = acc[3] / n
            if acc[3] > 0:
                row += bytes((int(acc[0] / acc[3]), int(acc[1] / acc[3]), int(acc[2] / acc[3]), int(a)))
            else:
                row += bytes((0, 0, 0, 0))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main() -> None:
    images = [(s, render(s)) for s in SIZES]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b"", b""
    for s, png in images:
        entries += struct.pack("<BBBBHHII", 0 if s >= 256 else s, 0 if s >= 256 else s, 0, 0, 1, 32, len(png), offset + len(blobs))
        blobs += png
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(header + entries + blobs)
    print("wrote", OUT, OUT.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
