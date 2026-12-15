"""回線テスト: 上りの速さ(配信できる量の上限)と、インターネットまでの往復の時間を測り、画質のプリセットをおすすめする。

測り方: Cloudflare の、公開されている速度テスト用の窓口(speed.cloudflare.com の __up / __down)に、ランダムなデータを送る。
  - 送るのは、ランダムなデータだけ(この PC の情報は、送らない)。最大 約 60 MB・最長 約 6 秒。従量課金の回線では、ご注意ください。
  - 結果は、このアプリの中だけで使い、どこにも送らない。
  - 見るのは、自分で測った時間だけ。相手(サーバー)が返す内容は、信用も、使いもしない。
測れないもの: 見る人(友人)の下りの回線。配信の画質は、いちばん細い人の回線に合わせる必要がある。
"""
from __future__ import annotations

import os
import statistics
import threading
import time
import urllib.request
from typing import Callable, Optional

HOST = "speed.cloudflare.com"
UP_URL = f"https://{HOST}/__up"
DOWN_URL = f"https://{HOST}/__down?bytes=0"
UA = "VRChatScreenShare/1.0"
CHUNK = 1_000_000                 # 1 回に送る量
WORKERS = 2                       # 同時に送る本数(1 本だと、遠い相手では、回線を使い切れない)
MAX_SECONDS = 6.0                 # 測る時間の上限
MAX_BYTES = 60_000_000            # 送る量の上限(速い回線で、通信量を使いすぎない)
MIN_BYTES = 2_000_000             # これより少ないと、測れたとはいえない
HEADROOM = 0.6                    # 測った速さの、何割まで使うか(測定のばらつき・ほかの通信・再送への余裕)


def _get(url: str, timeout: float = 8.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (固定の https の窓口だけ)
        r.read(64)


def _post(url: str, data: bytes, timeout: float = 12.0) -> None:
    req = urllib.request.Request(url, data=data, method="POST", headers={"User-Agent": UA, "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        r.read(64)


def measure_rtt(get: Callable[[str], None] = _get, n: int = 5, now: Callable[[], float] = time.monotonic,
                cancel: Optional[threading.Event] = None) -> Optional[float]:
    """往復の時間(ミリ秒)。最初の 1 回(接続の確立を含む)を捨てて、中央値を取る。"""
    ts: list[float] = []
    for _ in range(n):
        if cancel is not None and cancel.is_set():
            break
        t0 = now()
        try:
            get(DOWN_URL)
        except Exception:  # noqa: BLE001
            continue
        dt = (now() - t0) * 1000
        if dt >= 0:                                  # 時計が逆戻りした測定は、捨てる
            ts.append(dt)
    ts = ts[1:] if len(ts) > 2 else ts
    return round(statistics.median(ts), 1) if ts else None


def measure_upload(post: Callable[[str, bytes], None] = _post, now: Callable[[], float] = time.monotonic,
                   cancel: Optional[threading.Event] = None, seconds: float = MAX_SECONDS, max_bytes: int = MAX_BYTES,
                   workers: int = WORKERS, chunk: int = CHUNK) -> tuple[Optional[float], int]:
    """上りの速さ(Mbps)と、送った量(バイト)。自分で測った、送り始めから、最後の送信の完了までの時間だけを使う。"""
    data = os.urandom(chunk)
    lock = threading.Lock()
    sent = [0]
    first = [None]
    last = [0.0]
    errors = [0]
    t_end = now() + seconds

    def work() -> None:
        while now() < t_end and not (cancel and cancel.is_set()):
            with lock:
                if sent[0] >= max_bytes:
                    return
                reserved = sent[0]
                sent[0] += chunk
            t0 = now()
            try:
                post(UP_URL, data)
            except Exception:  # noqa: BLE001
                with lock:
                    sent[0] -= chunk                          # 送れなかった分は、数えない
                    errors[0] += 1
                if errors[0] >= 3:
                    return
                continue
            t1 = now()
            with lock:
                if first[0] is None or t0 < first[0]:
                    first[0] = t0
                last[0] = max(last[0], t1)
            _ = reserved

    ts = [threading.Thread(target=work, daemon=True) for _ in range(workers)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    total = sent[0]
    if first[0] is None or total < MIN_BYTES or last[0] <= first[0]:
        return None, max(total, 0)
    return round(total * 8 / (last[0] - first[0]) / 1e6, 2), total


def run(cancel: Optional[threading.Event] = None, post: Callable[[str, bytes], None] = _post, get: Callable[[str], None] = _get,
        now: Callable[[], float] = time.monotonic) -> dict:
    """回線テストを実行する。結果: {"ok", "up_mbps", "rtt_ms", "bytes", "error"}。"""
    rtt = measure_rtt(get, now=now, cancel=cancel)
    if cancel is not None and cancel.is_set():
        return {"ok": False, "up_mbps": None, "rtt_ms": rtt, "bytes": 0, "error": "中止しました。"}
    if rtt is None:
        return {"ok": False, "up_mbps": None, "rtt_ms": None, "bytes": 0, "error": "インターネットに接続できませんでした。接続を確認してください。"}
    up, sent = measure_upload(post, now=now, cancel=cancel)
    if cancel is not None and cancel.is_set():
        return {"ok": False, "up_mbps": None, "rtt_ms": rtt, "bytes": sent, "error": "中止しました。"}
    if up is None:
        return {"ok": False, "up_mbps": None, "rtt_ms": rtt, "bytes": sent, "error": "上りの速さを測れませんでした。回線が不安定か、混んでいます。もう一度お試しください。"}
    return {"ok": True, "up_mbps": up, "rtt_ms": rtt, "bytes": sent, "error": ""}


# 画質のおすすめ(engine.PRESETS と同じ名前。大きい順)。bitrate は、engine.PRESETS の値と合わせる(tests が確かめる)
# S5: 「高画質」(1080p60・16 Mbps)は VRChat(AVPro)での再生が未確認なので、勧めない(選ぶことはできる)
LADDER = (("recommended", "標準(1080p)", 6000), ("compat", "互換性優先", 3000))
TOPAZ_KBPS = 2000
# 見る人 1 人に実際に送る量は、映像の設定値より多い(音声・配信の入れ物・映像の山)。実測: 3000k の設定で 3.4 Mbps(Cloudflare 経由・見る人 1〜6 人)
PER_VIEWER_OVERHEAD = 1.15


def recommend(up_mbps: float, tunnel: bool = True, rtsp_tunnel: bool = False, topaz: bool = False,
              rtt_ms: Optional[float] = None) -> dict:
    """測った上りの速さから、使えるプリセットを選ぶ。

    自宅から出ていく量: 本体の配信は、インターネットに出す経路の数だけ(Cloudflare・Pinggy でそれぞれ 1 本)。
    それに、TopazChat(約 2 Mbps)の分を足す。測った速さの 6 割までに収める。"""
    if up_mbps != up_mbps:                      # NaN
        up_mbps = 0.0
    copies = int(bool(tunnel)) + int(bool(rtsp_tunnel))
    extra = TOPAZ_KBPS if topaz else 0
    usable = up_mbps * 1000 * HEADROOM
    if copies == 0 and extra == 0:
        # インターネットに出さない(この PC・同じ LAN だけ)なら、上りの速さは、関係ない
        key, label, kbps = LADDER[0]
        return {"preset": key, "label": label, "level": "ok", "need_mbps": 0.0, "usable_mbps": round(usable / 1000, 1),
                "message": "インターネットには出さない設定なので、上りの速さは関係ありません。どの画質でも使えます。"}
    if copies == 0:
        # 本体は、インターネットに出さないが、TopazChat(720p・約 2 Mbps)だけは、インターネットへ出る。画質のプリセットは、TopazChat に関係しない
        key, label, kbps = LADDER[0]
        need = extra / 1000
        if extra > usable:
            return {"preset": key, "label": label, "level": "bad", "need_mbps": round(need, 1), "usable_mbps": round(usable / 1000, 1),
                    "message": f"TopazChat へ送るには、約 {need:.1f} Mbps 要りますが、上りが {up_mbps:.1f} Mbps で、安全に使えるのは約 {usable / 1000:.1f} Mbps です。足りません。"}
        return {"preset": key, "label": label, "level": "ok" if extra <= usable * 0.8 else "tight", "need_mbps": round(need, 1),
                "usable_mbps": round(usable / 1000, 1),
                "message": f"インターネットへ出るのは、TopazChat(約 {need:.1f} Mbps)だけです。上りは {up_mbps:.1f} Mbps で、足ります。この PC・同じ LAN の画質は、どれでも使えます。"}
    pick = None
    for key, label, kbps in LADDER:
        if kbps * copies + extra <= usable:
            pick = (key, label, kbps)
            break
    note = ""
    if rtt_ms is not None and rtt_ms > 150:
        note = f" インターネットまでの往復が {rtt_ms:.0f} ms と長めです。遅延が大きくなることがあります。"
    if pick is None:
        key, label, kbps = LADDER[-1]
        need = (kbps * copies + extra) / 1000
        return {"preset": key, "label": label, "level": "bad", "need_mbps": round(need, 1), "usable_mbps": round(usable / 1000, 1),
                "message": (f"上りが {up_mbps:.1f} Mbps で、安全に使えるのは約 {usable / 1000:.1f} Mbps です。「{label}」でも約 {need:.1f} Mbps 要るので、"
                            "足りません。止まるときは、LAN だけにするなど、送る量を減らしてください。" + note)}
    key, label, kbps = pick
    need = (kbps * copies + extra) / 1000
    level = "ok" if need <= usable / 1000 * 0.8 else "tight"
    msg = f"上りは {up_mbps:.1f} Mbps です。「{label}」(約 {need:.1f} Mbps)を使えます。"
    if key == "quality":
        msg += " ただし、見る人の回線にも、約 16 Mbps の余裕が要ります。細い人がいるときは、画質を下げてください。"
    elif level == "tight":
        msg += " 余裕は少なめです。ほかの通信(ダウンロードなど)を止めると、安定します。"
    # M16: 外へ出るリンクは、見る人 1 人ごとに、同じ量の上りを使う。この結果は 1 人分の目安
    def max_viewers(k: int) -> int:
        room = (usable * 0.8 - extra) / max(1.0, k * copies * PER_VIEWER_OVERHEAD)
        return int(max(0.0, min(999.0, room))) if room == room else 0      # 異常な値(inf・nan)でも落ちない
    per = kbps * copies * PER_VIEWER_OVERHEAD
    each = " / ".join(f"{lb} 約 {max_viewers(k)} 人" for _key, lb, k in LADDER)
    msg += (f" これは見る人 1 人分の目安です。1 人増えるごとに約 {per / 1000:.1f} Mbps 増えます。この上りで見られる人数の目安: {each}"
            "(VRChat では、同じインスタンスで動画を読み込んでいる全員が「見る人」です。人が多い集まりでは、互換性優先にしてください)。")
    return {"preset": key, "label": label, "level": level, "need_mbps": round(need, 1), "usable_mbps": round(usable / 1000, 1), "message": msg + note}
