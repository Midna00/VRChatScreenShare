"""映らないときの自動診断。配信の状態・設定・実際の映像(サーバーが、いま出している映像)を調べて、「いちばんありそうな原因」と「どうすればよいか」を、重いものから順に返す。

判定の部分(analyze)は、集めた事実(辞書)だけを見る、純粋な関数(テストしやすい)。
事実の収集(probe_*)は、配信中のローカルの HLS を、実際に読む(外には、何も送らない)。

結果の 1 件: {"id", "level", "title", "detail", "fix", "page"}
  level: bad(これが原因の可能性が高い)/ warn(確認してください)/ info(知っておくと役に立つ)/ ok(問題なし)
  page: 直す場所(設定のページの名前。なければ空)
"""
from __future__ import annotations

import re
import subprocess
import time
import urllib.request
from typing import Callable, Optional

CREATE_NO_WINDOW = 0x08000000
LEVEL_ORDER = {"ok": -1, "bad": 0, "warn": 1, "info": 2}          # 問題がなければ、「問題なし」を、いちばん上に
PREFERRED_PORTS = (8554, 8888, 8889)
DARK_LUMA = 6.0            # 0〜255 の平均。これ以下は、ほぼ真っ黒


def _f(id_: str, level: str, title: str, detail: str = "", fix: str = "", page: str = "") -> dict:
    return {"id": id_, "level": level, "title": title, "detail": detail, "fix": fix, "page": page}


def _num(v, default=None):
    if isinstance(v, bool):
        return default                                            # True を 1.0 にしない
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


def analyze(facts: dict) -> list[dict]:
    """事実から、原因の候補を、重い順に並べて返す。

    facts の主なキー(なければ、わからないものとして、扱う):
      phase, source, test(bool), hidden, auto_hidden, blackout_label, muted, follow_waiting,
      video{fps, speed, drop}, audio{mode, level_db, app_state}, warnings{}, urls{},
      tunnel(want 'public' on), tunnel_state, rtsp_tunnel_want/state, topaz_want/state, lan, ports{rtsp, hls, internal},
      steps[{name, ok, detail, skipped}](接続テスト), probe{advancing, luma, error},
      encoder_fallback(bool), vrchat_running(bool|None), disk_free_gb(float|None), record_on(bool)"""
    facts = _d(facts)
    out: list[dict] = []
    add = out.append
    phase = facts.get("phase")
    if phase != "live":
        add(_f("not_live", "bad", "配信が、始まっていません", "いまは、配信中ではないので、映りません。", "「配信を始める」を押してください。"))
        return _sorted(out)

    # ---- 設定・操作の状態(いちばん多い原因) ----
    if facts.get("test"):
        add(_f("test_mode", "warn", "テスト映像モードになっています", "画面ではなく、カラーバーと時計を流しています。", "「映像」の「テスト映像を使う」をオフにして、もう一度、始めてください。", "video"))
    if facts.get("hidden"):
        if facts.get("auto_hidden"):
            label = facts.get("blackout_label") or "ウィンドウ"
            add(_f("blackout", "bad", f"見せたくないウィンドウ({label})が開いているので、映像を隠しています",
                   "自動ブラックアウトが、働いています。待機の画像(または黒)が、映っています。",
                   "そのウィンドウを閉じると、自動で戻ります。ルールは「プライバシー」で変えられます。", "privacy"))
        else:
            add(_f("hidden", "bad", "「映像を隠す」が、オンになっています", "待機の画像(または黒)が、映っています。", "ホームの「映像を隠し中(戻す)」を押してください。"))
    if facts.get("follow_waiting"):
        add(_f("waiting", "warn", "映すウィンドウを、待っています", "追いかけているウィンドウが、まだ(または、もう)開いていないので、待機の画像が映っています。",
               "映したいウィンドウを開いてください。映すものを変えるときは、ホームの「映すもの」で選べます。", "window"))
    if facts.get("muted"):
        add(_f("muted", "warn", "ミュートになっています", "音は、配信に入っていません。", "ホームの「ミュート中(解除する)」を押してください。"))

    # ---- 映像が作れているか ----
    v = _d(facts.get("video"))
    fps = _num(v.get("fps"))
    speed = _num(v.get("speed_now")) if v.get("speed_now") is not None else _num(str(v.get("speed", "")).rstrip("x"))     # 直近の速さ。なければ、起動からの平均
    elapsed = _num(facts.get("elapsed"), 0)
    if elapsed >= 10 and (fps is None or fps < 5) and not facts.get("hidden") and not facts.get("follow_waiting"):
        add(_f("no_video", "bad", "映像を作れていません", "配信の映像が、ほとんど出ていません(1 秒に 5 枚未満)。",
               "「診断」のログを確認してください。エンコーダを「CPU」に変えるか、画質を下げて、もう一度始めると、直ることがあります。", "video"))
    elif speed is not None and speed < 0.92 and elapsed >= (15 if v.get("speed_now") is not None else 90):       # 平均は、始めの遅れに、ずっと引きずられる: 長くたってからだけ
        add(_f("slow", "warn", "PC の処理が、追いついていません", f"映像を作る速さが、実際の時間の {speed:.2f} 倍です。見る人には、カクカク・遅れ・途切れとして見えます。",
               "「画質」を下げる(1080p → 720p、60fps → 30fps)か、ほかの重いアプリを閉じてください。", "quality"))

    # ---- 音 ----
    a = _d(facts.get("audio"))
    mode = a.get("mode")
    lv = _num(a.get("level_db"))
    if mode in ("app", "mix", "loopback") and not facts.get("muted") and elapsed >= 8:       # 音量を測れるものだけ(マイクなどの入力は、測れない)
        if a.get("app_state") == "waiting":
            add(_f("audio_app_waiting", "warn", "取り込む音のアプリが、まだ起動していません", "選んだアプリの音だけを取り込む設定ですが、そのアプリが見つかりません。", "アプリを起動して音を出すか、「音声」で別の取り込み方を選んでください。", "audio"))
        elif lv is None or lv < -60:
            add(_f("audio_silent", "info", "いま、配信に入る音が、ありません", "選んでいるアプリ・デバイスから、音が出ていないようです(無音のシーンなら、問題ありません)。",
                   "音が出るはずなら、「音声」で、ゲームの音を出しているアプリを選び直してください。VRChat と通話アプリは、既定でミュートです。", "audio"))
    elif mode == "none":
        add(_f("audio_none", "info", "音声なしで、配信しています", "", "音も流したいときは、「音声」で選んでください。", "audio"))

    # ---- 実際の映像(サーバーが、いま、出しているもの)----
    p = _d(facts.get("probe"))
    if p.get("error"):
        add(_f("probe_failed", "warn", "映像の確認を、できませんでした", str(p["error"])[:120], "配信サーバーが応答しているか、接続テストの結果を見てください。"))
    if p.get("advancing") is False:
        add(_f("stalled", "bad", "配信サーバーの映像が、更新されていません", "再生リストの内容が、数秒たっても、進んでいません。見ている人の映像は、止まります。",
               "いったん、配信を止めて、もう一度、始めてください。直らないときは、「診断」のログを確認してください。"))
    luma = _num(p.get("luma"))
    if luma is not None and luma <= DARK_LUMA and not facts.get("hidden") and not facts.get("follow_waiting") and not facts.get("test"):
        src = facts.get("source")
        if src == "window":
            add(_f("black_window", "warn", "映像が、ほぼ真っ黒です", "選んだウィンドウが、取り込めていない可能性があります(管理者権限のアプリ・DRM で保護された画面・ゲームの排他モード)。",
                   "ホームで「画面」を選んで、試してください。ウィンドウが最小化されていないかも確認してください。"))
        elif src == "monitor":
            add(_f("black_monitor", "warn", "映像が、ほぼ真っ黒です", "画面が、暗いだけ(黒い壁紙・暗い画面)かもしれません。スリープ・ロック画面・別のディスプレイを選んでいる可能性もあります。",
                   "「映像」で、ディスプレイの番号を確認してください。", "video"))
        else:
            add(_f("black", "warn", "映像が、ほぼ真っ黒です", "", "映すものを確認してください。"))

    # ---- 接続テストの結果(配信サーバー・VRChat の手順・外部)----
    for s in facts.get("steps") if isinstance(facts.get("steps"), list) else []:
        if not isinstance(s, dict) or s.get("skipped") or s.get("ok"):
            continue
        name = s.get("name", "")
        detail = str(s.get("detail", ""))[:120]
        if name == "配信サーバー":
            add(_f("step_server", "bad", "配信サーバーに、接続できません", detail, "配信を止めて、もう一度始めてください。ほかのアプリが同じポートを使っていないかも確認してください。"))
        elif name == "映像と音声":
            add(_f("step_media", "bad", "配信サーバーから、映像を読み取れません", detail, "配信を止めて、もう一度始めてください。エンコーダを「CPU」に変えると、直ることがあります。", "video"))
        elif name == "VRChat での再生手順":
            add(_f("step_vrchat", "bad", "VRChat と同じ手順で、リンクを開けません", detail, "リンクを作り直す(配信をもう一度始める)と、直ることがあります。VRChat を最新にしてください。"))
        elif name == "インターネットからの接続":
            add(_f("step_public", "bad", "インターネットから、リンクに届きません", detail, "ネットワーク(セキュリティソフト・会社や学校の回線)が、外部への接続を止めている可能性があります。「公開」で、LAN だけに切り替えて試すこともできます。", "share"))

    # ---- 公開(だれが見られるか)----
    urls = _d(facts.get("urls"))
    if facts.get("tunnel"):
        st = facts.get("tunnel_state")
        if st == "failed":
            why = str(_d(facts.get("warnings")).get("tunnel", ""))[:200]          # S9: 原因の種類に分けた文(engine.classify_tunnel_failure)
            add(_f("tunnel_failed", "bad", "インターネット向けのリンクを、作れませんでした", why or "Cloudflare のトンネルに、つながっていません。この PC の中・同じ LAN の人だけ、見られます。",
                   "インターネットの接続と、セキュリティソフトの設定を確認して、配信をもう一度始めてください。", "share"))
        elif not urls.get("public_hls"):
            add(_f("tunnel_pending", "info", "インターネット向けのリンクを、準備しています(またはつなぎ直しています)", "リンクが出るまで、10〜20 秒かかります。つながりが切れたときは、自動で、つなぎ直します。", "リンクが出てから、貼り付けてください。"))
    else:
        add(_f("lan_only", "info", "インターネットには、公開していません", "いまのリンクは、この PC か、同じ LAN の人だけが見られます。離れた場所の友人には、映りません。",
               "友人が離れた場所にいるときは、「公開」の「インターネットに公開」をオンにして、始め直してください。", "share"))
    if facts.get("lan"):
        add(_f("lan_firewall", "info", "同じ LAN の人が見られないときは", "初回は、Windows のファイアウォールが、通信の許可を求めます。「許可」にしないと、同じ LAN の人は、見られません。",
               "Windows の「ファイアウォールとネットワーク保護」で、このアプリを許可してください。", ""))
    if facts.get("rtsp_tunnel_want") and facts.get("rtsp_tunnel_state") == "failed":
        add(_f("rtsp_failed", "warn", "低遅延リンク(RTSP)を、作れませんでした", "Pinggy に、つながっていません。インターネットのリンクは、そのまま使えます。", "しばらくして、もう一度、始めてください。", "share"))
    if facts.get("topaz_want") and facts.get("topaz_state") == "failed":
        add(_f("topaz_failed", "warn", "TopazChat に、送れていません", "配信キーが違うか、サービスが止まっている可能性があります。ほかのリンクは、そのまま使えます。", "「公開」で、配信キーを確認してください。", "share"))

    # ---- 環境 ----
    ports = _d(facts.get("ports"))
    if ports and tuple(ports.get(k) for k in ("rtsp", "hls", "internal")) != PREFERRED_PORTS:
        add(_f("ports", "info", "別のポートで、起動しています", "いつもの通信口を、ほかのアプリが使っていたため、別の番号にしました(動作に、問題はありません)。", ""))
    if facts.get("encoder_fallback"):
        add(_f("encoder_cpu", "info", "CPU で映像を作っています", "GPU のエンコーダを、使えなかったため、CPU に切り替わっています。重いと感じたら、画質を下げてください。", "「画質」を下げてください。", "quality"))
    disk = _num(facts.get("disk_free_gb"))
    if facts.get("record_on") and disk is not None and disk < 2.0:
        add(_f("disk_low", "warn", "ビデオフォルダの空きが、少なくなっています", f"空き {disk:.1f} GB。録画が、止まることがあります。", "不要なファイルを消すか、録画をオフにしてください。", "record"))
    if facts.get("vrchat_running") is False:
        add(_f("vrchat_off", "info", "VRChat が、起動していないようです", "この PC では、VRChat が見つかりません(別の PC・Quest で見るなら、問題ありません)。", ""))

    # ---- 配信側の警告(そのまま)----
    for key, msg in _d(facts.get("warnings")).items():
        if key == "encoder" or (key == "follow" and facts.get("follow_waiting")) or (key == "tunnel" and facts.get("tunnel_state") == "failed"):
            continue                                              # 上で、別の言い方で、出している(「待っています」・CPU への切り替え)
        add(_f(f"warn_{key}", "warn", str(msg)[:140], "", ""))

    # ---- 見る側の注意(いつも、役に立つ)----
    problems = [x for x in out if x["level"] in ("bad", "warn")]
    if not problems:
        add(_f("all_good", "ok", "配信する側では、問題が見つかりませんでした", "映像・音声・サーバー・リンクを確かめて、異常は、ありませんでした。",
               "映らないときは、見る側(下の注意)を、確認してください。"))
    add(_f("viewer", "info", "見る側の確認", "VRChat のプレイヤーが「AVPro」であること、VRChat の設定で「信頼されていない URL を許可」がオンであること、リンクを配信のたびに貼り直していること、を確認してください。",
           "それでも映らないときは、見る人に、ワールドを入り直してもらってください。"))
    return _sorted(out)


def _sorted(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda x: LEVEL_ORDER.get(x["level"], 9))     # 同じ重さの中は、追加した順(sorted は、安定)


# ---------------------------------------------------------------- 実際の映像を調べる(ローカルのみ)
def _get(url: str, timeout: float = 6) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VRChatScreenShare-diagnose"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (自分が出した、ローカルの URL だけ)
        return r.read(300_000)


def playlist_progress(text: str) -> tuple[Optional[int], list[str]]:
    """再生リストの、(先頭の番号, 区間のファイル名の一覧)。LL-HLS の、部分(EXT-X-PART)も、含める。"""
    seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    parts = re.findall(r"^(?!#)(\S+)$", text, re.M) + re.findall(r'#EXT-X-PART:[^\n]*URI="([^"]+)"', text)
    return (int(seq.group(1)) if seq else None), parts


def media_playlist_url(url: str, text: str) -> Optional[str]:
    """マスターの再生リスト(#EXT-X-STREAM-INF を含む)なら、いちばん上の子の、再生リストの URL。メディアの再生リストなら、そのまま。"""
    if "#EXT-X-STREAM-INF" not in text:
        return url
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith("#EXT-X-STREAM-INF"):
            for nxt in lines[i + 1:]:
                nxt = nxt.strip()
                if nxt and not nxt.startswith("#"):
                    from urllib.parse import urljoin
                    return urljoin(url, nxt)
    return None


def probe_playlist(url: str, wait: float = 3.0, get: Callable[[str], bytes] = _get, sleep: Callable[[float], None] = time.sleep) -> Optional[bool]:
    """再生リストが、数秒のうちに、進むか。進む=True、止まっている=False、調べられない=None。
    MediaMTX の index.m3u8 は、マスター(映像の種類の一覧)なので、その中の、子の再生リストを、見る。"""
    try:
        first = get(url).decode("utf-8", "replace")
        media = media_playlist_url(url, first)
        if media is None:
            return None
        a = playlist_progress(first if media == url else get(media).decode("utf-8", "replace"))
        sleep(wait)
        b = playlist_progress(get(media).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    if a[0] is None or b[0] is None:
        return None
    return b[0] > a[0] or (b[0] == a[0] and b[1] != a[1])


def probe_luma(ffmpeg: str, url: str, timeout: float = 25) -> Optional[float]:
    """いま、サーバーが出している映像の、1 枚の、平均の明るさ(0〜255)。読めなければ None。"""
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-i", url, "-frames:v", "1", "-vf", "scale=32:18:flags=area,format=gray", "-f", "rawvideo", "pipe:1"],
                           capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    d = r.stdout
    if r.returncode != 0 or len(d) != 32 * 18:
        return None
    return sum(d) / len(d)
