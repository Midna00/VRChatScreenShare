"""スマホブラウザから QR コード読み込みだけでカメラ映像を送る機能(外部ライブラリ不要)。

1. ISO/IEC 18004 準拠の軽量 QR コードエンコーダ(Version 1〜10・誤り訂正レベル M・Byte モード)。
2. Android Chrome / iOS Safari でアプリ不要で動作するモバイルカメラ送信ページ HTML。
"""
from __future__ import annotations

import html

PHONE_CAMERA_ID = "__phone__"
MAX_FRAME_BYTES = 600_000  # 1 フレーム JPEG 上限(600 KB: 720p 高画質対応)

# --------------------------------------------------------------------------
# QR コードエンコーダ (ISO/IEC 18004, Error Correction Level M, Version 1..10)
# --------------------------------------------------------------------------
# (total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data, alignment_coords)
_QR_VER_M: dict[int, tuple[int, int, int, int, int, int, tuple[int, ...]]] = {
    1:  (26,  10, 1, 16, 0, 0,  ()),
    2:  (44,  16, 1, 28, 0, 0,  (6, 18)),
    3:  (70,  26, 1, 44, 0, 0,  (6, 22)),
    4:  (100, 18, 2, 32, 0, 0,  (6, 26)),
    5:  (134, 24, 2, 43, 0, 0,  (6, 30)),
    6:  (172, 16, 4, 27, 0, 0,  (6, 34)),
    7:  (196, 18, 4, 31, 0, 0,  (6, 22, 38)),
    8:  (242, 22, 2, 38, 2, 39, (6, 24, 42)),
    9:  (292, 22, 3, 36, 2, 37, (6, 26, 46)),
    10: (346, 26, 4, 43, 1, 44, (6, 28, 50)),
}

# Version 7..10 の 18bit バージョン情報(ISO/IEC 18004 Annex D)
_QR_VER_INFO: dict[int, int] = {
    7: 0x07C94, 8: 0x085BC, 9: 0x09A99, 10: 0x0A4D3,
}

# EC Level M (= 00) のマスク 0..7 用 15bit フォーマット情報(BCH + 0x5412 マスク済)
_QR_FMT_M: tuple[int, ...] = (
    0x5412, 0x5125, 0x5E7C, 0x5B4B, 0x45F9, 0x40CE, 0x4F97, 0x4AA0,
)

# GF(256) テーブル (primitive polynomial 0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _pick_version(n_bytes: int) -> int:
    for v in range(1, 11):
        _, _, g1b, g1d, g2b, g2d, _ = _QR_VER_M[v]
        cap_bytes = g1b * g1d + g2b * g2d
        # mode(4) + count(8 for v<=9, 16 for v>=10) + data(8*n) + term(<=4)
        hdr_bits = 4 + (8 if v <= 9 else 16)
        if hdr_bits + n_bytes * 8 <= cap_bytes * 8:
            return v
    raise ValueError("QR code text too long (max ~210 bytes)")


def _make_codewords(payload: bytes, ver: int) -> list[int]:
    _, ec_len, g1b, g1d, g2b, g2d, _ = _QR_VER_M[ver]
    data_cap = g1b * g1d + g2b * g2d
    bits: list[int] = []

    def push(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), 8 if ver <= 9 else 16)
    for b in payload:
        push(b, 8)
    # Terminator (最大 4 bit)
    rem_bits = data_cap * 8 - len(bits)
    push(0, min(4, rem_bits))
    # Byte align
    if len(bits) % 8:
        push(0, 8 - (len(bits) % 8))
    data_cw = [0] * (len(bits) // 8)
    for i in range(len(data_cw)):
        v = 0
        for b in bits[i * 8:(i + 1) * 8]:
            v = (v << 1) | b
        data_cw[i] = v
    pad = (0xEC, 0x11)
    pi = 0
    while len(data_cw) < data_cap:
        data_cw.append(pad[pi & 1])
        pi += 1

    # ブロック分割と RS 誤り訂正
    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    off = 0
    for count, size in ((g1b, g1d), (g2b, g2d)):
        for _ in range(count):
            blk = data_cw[off:off + size]
            off += size
            blocks_data.append(blk)
            blocks_ec.append(_rs_encode(blk, ec_len))

    # インターリーブ
    out: list[int] = []
    max_d = max(len(b) for b in blocks_data)
    for i in range(max_d):
        for b in blocks_data:
            if i < len(b):
                out.append(b[i])
    for i in range(ec_len):
        for e in blocks_ec:
            out.append(e[i])
    return out


def _penalty(grid: list[list[int]]) -> int:
    n = len(grid)
    score = 0
    # Rule 1: 5+ consecutive same color
    for r in range(n):
        run = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(n):
        run = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        row0, row1 = grid[r], grid[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3
    # Rule 3: finder-like patterns
    p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            sl = row[c:c + 11]
            if sl == p1 or sl == p2:
                score += 40
    for c in range(n):
        col = [grid[r][c] for r in range(n)]
        for r in range(n - 10):
            sl = col[r:r + 11]
            if sl == p1 or sl == p2:
                score += 40
    # Rule 4: dark ratio
    dark = sum(sum(row) for row in grid)
    pct = (dark * 100) // (n * n)
    k = abs(pct - 50) // 5
    score += k * 10
    return score


def _mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _write_format_and_version(grid: list[list[int]], ver: int, mask: int) -> None:
    n = len(grid)
    fmt = _QR_FMT_M[mask]
    # Top-left around finder
    coords_a = (
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    )
    coords_b = (
        (n - 1, 8), (n - 2, 8), (n - 3, 8), (n - 4, 8), (n - 5, 8), (n - 6, 8), (n - 7, 8),
        (8, n - 8), (8, n - 7), (8, n - 6), (8, n - 5), (8, n - 4), (8, n - 3), (8, n - 2), (8, n - 1),
    )
    for i in range(15):
        bit = (fmt >> (14 - i)) & 1
        ra, ca = coords_a[i]
        rb, cb = coords_b[i]
        grid[ra][ca] = bit
        grid[rb][cb] = bit
    if ver in _QR_VER_INFO:
        vi = _QR_VER_INFO[ver]
        for i in range(18):
            bit = (vi >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            grid[r][c] = bit
            grid[c][r] = bit


def qr_matrix(text: str) -> list[list[int]]:
    """UTF-8 文字列から QR コードの 2 次元ビット行列(0=白, 1=黒、quiet zone なし)を返す。"""
    payload = text.encode("utf-8")
    ver = _pick_version(len(payload))
    n = 17 + 4 * ver
    grid = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            grid[r][c] = val
            func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < n and 0 <= c < n:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_core = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, 1 if (in_outer and (on_border or in_core)) else 0)

    # Alignment patterns
    aligns = _QR_VER_M[ver][6]
    for ar in aligns:
        for ac in aligns:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (max(abs(dr), abs(dc)) in (0, 2)) else 0
                    set_func(ar + dr, ac + dc, val)

    # Timing patterns
    for i in range(8, n - 8):
        val = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_func(6, i, val)
        if not func[i][6]:
            set_func(i, 6, val)

    # Dark module + format info reservation
    set_func(4 * ver + 9, 8, 1)
    for i in range(9):
        if not func[8][i]:
            func[8][i] = True
        if not func[i][8]:
            func[i][8] = True
    for i in range(8):
        func[8][n - 1 - i] = True
        func[n - 1 - i][8] = True
    if ver >= 7:
        for r in range(6):
            for c in range(n - 11, n - 8):
                func[r][c] = True
                func[c][r] = True

    # Place data bits
    cw = _make_codewords(payload, ver)
    bits: list[int] = []
    for b in cw:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)
    bi = 0
    up = True
    col = n - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if up else range(n)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    grid[r][c] = bits[bi] if bi < len(bits) else 0
                    bi += 1
        up = not up
        col -= 2

    # Choose optimal mask (0..7)
    best_grid = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in grid]
        for r in range(n):
            for c in range(n):
                if not func[r][c] and _mask_cond(mask, r, c):
                    cand[r][c] ^= 1
        _write_format_and_version(cand, ver, mask)
        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_grid = cand
    return best_grid  # type: ignore[return-value]


# --------------------------------------------------------------------------
# スマホブラウザ向けカメラ送信ページ (Android Chrome / iOS Safari 対応)
# --------------------------------------------------------------------------
def render_phone_page(token: str) -> bytes:
    """スマホで QR を開いたときに表示するカメラ送信ページ(HTML UTF-8)。"""
    safe_tok = html.escape(token, quote=True)
    doc = f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>VRChat 画面配信 · スマホカメラ</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: system-ui, -apple-system, sans-serif;
    background: #0d0f14; color: #f2f4f8; min-height: 100dvh;
    display: flex; flex-direction: column; align-items: center; padding: 16px;
  }}
  .wrap {{ width: 100%; max-width: 480px; display: flex; flex-direction: column; gap: 14px; }}
  h1 {{ margin: 0; font-size: 18px; font-weight: 700; display: flex; align-items: center; gap: 8px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; background: #64748b; display: inline-block; }}
  .dot.live {{ background: #22c55e; box-shadow: 0 0 10px #22c55e; }}
  .dot.err {{ background: #ef4444; }}
  .stage {{
    position: relative; width: 100%; aspect-ratio: 16 / 9; background: #161a23;
    border-radius: 14px; overflow: hidden; border: 1px solid #262c3a;
  }}
  video {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  video.mirror {{ transform: scaleX(-1); }}
  .status {{
    font-size: 14px; color: #cbd5e1; background: #161a23;
    border: 1px solid #262c3a; border-radius: 10px; padding: 10px 12px;
    line-height: 1.45;
  }}
  .row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
  .row3 {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; }}
  button {{
    border: 0; border-radius: 12px; padding: 14px 12px; font-size: 15px; font-weight: 600;
    color: #fff; background: #2563eb; cursor: pointer; touch-action: manipulation;
  }}
  button.sub {{ background: #232a38; color: #e2e8f0; }}
  button.qbtn {{ background: #1a202c; color: #cbd5e1; padding: 10px 6px; font-size: 13px; border: 1px solid #2d3648; }}
  button.qbtn.on {{ background: #1d4ed8; color: #fff; border-color: #3b82f6; }}
  button.danger {{ background: #dc2626; }}
  button:disabled {{ opacity: 0.45; }}
  .note {{ font-size: 12px; color: #94a3b8; line-height: 1.5; }}
</style>
</head>
<body>
<div class="wrap">
  <h1><span class="dot" id="dot"></span>スマホカメラ送信</h1>
  <div class="stage"><video id="vid" playsinline autoplay muted></video></div>
  <div class="status" id="st">下の「カメラを開始」を押すと、外カメラ（背面）で PC の VRChat 配信に小窓として映ります。</div>
  <button id="btn-toggle" type="button">カメラを開始（外カメラ）</button>
  <div class="row3" role="group" aria-label="画質とフレームレート">
    <button id="q-low" class="qbtn" type="button">軽量<br>360p 20fps</button>
    <button id="q-std" class="qbtn on" type="button">高画質<br>540p 30fps</button>
    <button id="q-hd" class="qbtn" type="button">超高画質<br>720p 30fps</button>
  </div>
  <div class="row">
    <button id="btn-flip" class="sub" type="button">内カメラに切替</button>
    <button id="btn-mirror" class="sub" type="button">左右反転: オフ</button>
  </div>
  <p class="note">・送信中は画面を消さないでください（自動でスリープ防止を有効にします）。<br>
  ・PC 側で「重ねる窓」を「なし」にするか配信を止めると、自動で送信終了します。</p>
</div>
<canvas id="cv" hidden></canvas>
<script>
(function() {{
  const TOK = "{safe_tok}";
  // 再読み込みしても同じ端末と分かるよう、タブの間は同じ ID を使う(変わると「別の端末が接続中」で締め出される)
  const CID = (function() {{
    const key = 'vrc_cid_' + TOK;
    try {{
      const saved = window.sessionStorage.getItem(key);
      if (saved && /^[A-Za-z0-9_-]{{8,64}}$/.test(saved)) return saved;
    }} catch (_e) {{}}
    const made = (window.crypto && typeof window.crypto.randomUUID === 'function')
      ? window.crypto.randomUUID().replace(/-/g, '')
      : (Math.random().toString(36).slice(2) + Date.now().toString(36) + '00000000').slice(0, 24);
    try {{ window.sessionStorage.setItem(key, made); }} catch (_e) {{}}
    return made;
  }})();
  const vid = document.getElementById('vid');
  const cv = document.getElementById('cv');
  const ctx = cv.getContext('2d', {{ alpha: false, desynchronized: true }});
  const st = document.getElementById('st');
  const dot = document.getElementById('dot');
  const btnToggle = document.getElementById('btn-toggle');
  const btnFlip = document.getElementById('btn-flip');
  const btnMirror = document.getElementById('btn-mirror');
  const PRESETS = {{
    low: {{ maxSide: 640, fps: 20, quality: 0.74, maxFlight: 2, label: '軽量' }},
    std: {{ maxSide: 960, fps: 30, quality: 0.82, maxFlight: 3, label: '高画質' }},
    hd:  {{ maxSide: 1280, fps: 30, quality: 0.85, maxFlight: 3, label: '超高画質' }},
  }};

  let presetKey = 'std';
  let stream = null;
  let running = false;
  let facing = 'environment';
  let mirror = false;
  let wakeLock = null;
  let sentCount = 0;
  let fpsTimer = 0;
  let inFlight = 0;
  let seq = 0;
  let fails = 0;
  let encoding = false;
  let lastCapture = 0;
  let timerId = 0;

  function setStatus(msg, cls) {{
    st.textContent = msg;
    dot.className = 'dot' + (cls ? ' ' + cls : '');
  }}

  function syncMirror() {{
    vid.classList.toggle('mirror', mirror);
    btnMirror.textContent = '左右反転: ' + (mirror ? 'オン' : 'オフ');
    btnFlip.textContent = (facing === 'user') ? '外カメラに戻す' : '内カメラに切替';
    if (!running) {{
      btnToggle.textContent = (facing === 'user') ? 'カメラを開始（内カメラ）' : 'カメラを開始（外カメラ）';
    }}
  }}

  function setPreset(key) {{
    if (!PRESETS[key]) return;
    presetKey = key;
    document.getElementById('q-low').classList.toggle('on', key === 'low');
    document.getElementById('q-std').classList.toggle('on', key === 'std');
    document.getElementById('q-hd').classList.toggle('on', key === 'hd');
  }}

  async function reqWakeLock() {{
    try {{
      if ('wakeLock' in navigator) wakeLock = await navigator.wakeLock.request('screen');
    }} catch (_e) {{}}
  }}
  function freeWakeLock() {{
    if (wakeLock) {{ try {{ wakeLock.release(); }} catch (_e) {{}} wakeLock = null; }}
  }}

  async function openCameraStream(wantFacing) {{
    const base = {{
      width: {{ ideal: 1280 }},
      height: {{ ideal: 720 }},
      frameRate: {{ ideal: 30, max: 60 }}
    }};
    if (wantFacing === 'environment') {{
      try {{
        return await navigator.mediaDevices.getUserMedia({{
          video: Object.assign({{ facingMode: {{ exact: 'environment' }} }}, base),
          audio: false
        }});
      }} catch (err) {{
        if (err && (err.name === 'OverconstrainedError' || err.name === 'NotFoundError')) {{
          const ok = window.confirm('外カメラ（背面）が見つかりませんでした。\\n内カメラ（インカメラ）に切り替えて開始しますか？（顔が映る可能性があります）');
          if (!ok) return null;
          facing = 'user';
          mirror = true;
          syncMirror();
          return await navigator.mediaDevices.getUserMedia({{
            video: Object.assign({{ facingMode: {{ ideal: 'user' }} }}, base),
            audio: false
          }});
        }}
        throw err;
      }}
    }}
    return await navigator.mediaDevices.getUserMedia({{
      video: Object.assign({{ facingMode: {{ ideal: wantFacing }} }}, base),
      audio: false
    }});
  }}

  async function startCam() {{
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
      setStatus('このブラウザはカメラ取得に対応していないか、HTTPS 接続ではありません。', 'err');
      return;
    }}
    stopCam(false);
    setStatus('カメラを準備しています…', '');
    try {{
      const gotStream = await openCameraStream(facing);
      if (!gotStream) {{
        setStatus('カメラの開始をキャンセルしました。', '');
        return;
      }}
      const vtrack = gotStream.getVideoTracks()[0];
      const actualFacing = (vtrack && typeof vtrack.getSettings === 'function') ? (vtrack.getSettings().facingMode || '') : '';
      if (facing === 'environment' && actualFacing === 'user') {{
        const ok = window.confirm('内カメラ（インカメラ）が開かれました。\\nこのまま配信を開始しますか？（顔が映る可能性があります）');
        if (!ok) {{
          gotStream.getTracks().forEach(t => t.stop());
          setStatus('内カメラへの切替をキャンセルしました。', '');
          return;
        }}
        facing = 'user';
        mirror = true;
        syncMirror();
      }}
      stream = gotStream;
      vid.srcObject = stream;
      await vid.play();
      running = true;
      inFlight = 0;
      encoding = false;
      fails = 0;
      sentCount = 0;
      lastCapture = 0;
      fpsTimer = performance.now();
      btnToggle.textContent = '送信を止める';
      btnToggle.className = 'danger';
      reqWakeLock();
      setStatus('送信を開始しました…', 'live');
      scheduleTick();
    }} catch (e) {{
      if (e && (e.name === 'NotAllowedError' || e.name === 'SecurityError')) {{
        setStatus('カメラの使用が許可されていません。ブラウザのアドレス欄の設定でカメラを「許可」にして、このページを再読み込みしてください。', 'err');
      }} else if (e && e.name === 'NotFoundError') {{
        setStatus('カメラが見つかりません。ほかのアプリがカメラを使っていないか確かめてください。', 'err');
      }} else {{
        setStatus('カメラを開けません: ' + (e && e.message ? e.message : String(e)), 'err');
      }}
    }}
  }}

  function stopCam(notify) {{
    running = false;
    if (timerId) {{ clearTimeout(timerId); timerId = 0; }}
    freeWakeLock();
    if (stream) {{
      stream.getTracks().forEach(t => t.stop());
      stream = null;
    }}
    vid.srcObject = null;
    btnToggle.className = '';
    syncMirror();
    if (notify) {{
      try {{ navigator.sendBeacon('/' + TOK + '/stop?cid=' + encodeURIComponent(CID)); }} catch (_e) {{}}
      setStatus('送信を止めました。もう一度送るには「カメラを開始」を押してください。', '');
    }}
  }}

  function grabBlob(preset) {{
    return new Promise(resolve => {{
      const vw = vid.videoWidth || 1280;
      const vh = vid.videoHeight || 720;
      const scale = Math.min(1, preset.maxSide / Math.max(vw, vh));
      const tw = Math.max(160, Math.round((vw * scale) / 2) * 2);
      const th = Math.max(90, Math.round((vh * scale) / 2) * 2);
      if (cv.width !== tw || cv.height !== th) {{ cv.width = tw; cv.height = th; }}
      ctx.save();
      if (mirror) {{ ctx.translate(tw, 0); ctx.scale(-1, 1); }}
      ctx.drawImage(vid, 0, 0, tw, th);
      ctx.restore();
      cv.toBlob(b => resolve(b), 'image/jpeg', preset.quality);
    }});
  }}

  function sendBlob(blob, mySeq) {{
    inFlight++;
    fetch('/' + TOK + '/frame?seq=' + mySeq + '&cid=' + encodeURIComponent(CID), {{
      method: 'POST',
      headers: {{ 'Content-Type': 'image/jpeg' }},
      body: blob,
      cache: 'no-store'
    }}).then(r => {{
      inFlight = Math.max(0, inFlight - 1);
      if (!running) return;
      if (r.status === 403) {{
        stopCam(false);
        setStatus('別の端末がすでに接続中のため拒否されました。切り替えるには PC 側で「QRを作り直す」を押してください。', 'err');
        return;
      }}
      if (r.status === 410 || r.status === 404) {{
        stopCam(false);
        setStatus('PC 側でカメラ配信が終了したか、URL が更新されました。', 'err');
        return;
      }}
      if (r.status === 429) {{
        lastCapture = performance.now() + 150;
        return;
      }}
      if (!r.ok) throw new Error('HTTP ' + r.status);
      fails = 0;
      sentCount++;
      const now = performance.now();
      if (now - fpsTimer >= 1000) {{
        const fps = Math.round((sentCount * 1000) / (now - fpsTimer));
        setStatus('配信中 · ' + fps + ' fps (' + cv.width + '×' + cv.height + ')', 'live');
        sentCount = 0;
        fpsTimer = now;
      }}
    }}).catch(() => {{
      inFlight = Math.max(0, inFlight - 1);
      if (!running) return;
      fails++;
      if (fails >= 10) {{
        setStatus('PC との接続が不安定です。再試行しています…', 'err');
      }}
    }});
  }}

  async function pumpOnce() {{
    if (!running || encoding) return;
    const preset = PRESETS[presetKey] || PRESETS.std;
    const now = performance.now();
    const minGap = 1000 / preset.fps;
    if (vid.readyState < 2 || inFlight >= preset.maxFlight || (now - lastCapture) < minGap * 0.9) return;
    lastCapture = now;
    encoding = true;
    try {{
      const blob = await grabBlob(preset);
      if (running && blob && blob.size > 0) {{
        seq++;
        sendBlob(blob, seq);
      }}
    }} finally {{
      encoding = false;
    }}
  }}

  function scheduleTick() {{
    if (!running) return;
    if (typeof vid.requestVideoFrameCallback === 'function') {{
      vid.requestVideoFrameCallback(() => {{
        pumpOnce();
        scheduleTick();
      }});
    }} else {{
      timerId = setTimeout(() => {{
        pumpOnce();
        scheduleTick();
      }}, 16);
    }}
  }}

  btnToggle.addEventListener('click', () => {{ if (running) stopCam(true); else startCam(); }});
  document.getElementById('q-low').addEventListener('click', () => setPreset('low'));
  document.getElementById('q-std').addEventListener('click', () => setPreset('std'));
  document.getElementById('q-hd').addEventListener('click', () => setPreset('hd'));
  btnFlip.addEventListener('click', () => {{
    const nextFacing = (facing === 'user') ? 'environment' : 'user';
    if (nextFacing === 'user') {{
      const ok = window.confirm('内カメラ（インカメラ）に切り替えますか？\\n顔が配信に映る可能性があります。');
      if (!ok) return;
    }}
    facing = nextFacing;
    mirror = (facing === 'user');
    syncMirror();
    if (running) startCam();
  }});
  btnMirror.addEventListener('click', () => {{ mirror = !mirror; syncMirror(); }});
  window.addEventListener('pagehide', () => {{ if (running) stopCam(true); }});
  document.addEventListener('visibilitychange', () => {{ if (document.visibilityState === 'visible' && running) reqWakeLock(); }});
  syncMirror();
}})();
</script>
</body>
</html>
"""
    return doc.encode("utf-8")
