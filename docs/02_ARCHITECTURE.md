# 02 全体構成

## プロセス
```
VRChatScreenShare.exe (main.py, PyInstaller)           ← 1 つの Python プロセス
 ├─ server.py   AppServer   127.0.0.1:<port> の HTTP(API + 静的な画面)。トークン必須
 ├─ engine.py   Streamer    配信の本体(状態機械 + 見守りのスレッド群)
 │    ├─ WindowCapture      ウィンドウ/画面の取り込み(子の ffmpeg)→ 一定の fps で、生のフレームを、TCP で、本体の ffmpeg へ
 │    ├─ 本体の ffmpeg      映像 + 音 → H.264/AAC → RTSP で MediaMTX へ
 │    ├─ MediaMTX           RTSP を受け、HLS(MPEG-TS、0.5〜1 秒の区間)にして、内部ポートで出す
 │    ├─ HlsProxy           MediaMTX の HLS の前の中継。クッキー不要・合言葉つきで、公開する
 │    ├─ cloudflared        HlsProxy を、https://xxxx.trycloudflare.com で公開
 │    ├─ (任意) Pinggy      ssh で RTSP を公開 / (任意) TopazChat  別の ffmpeg で、720p にして RTMP で送る
 │    ├─ 音の取り込み        LoopbackFeeder / ProcessFeeder / MixFeeder(proccap.exe)→ 本体の ffmpeg の stdin
 │    └─ 録画・リプレイ      別の ffmpeg(recorder.py / relay.py)
 └─ UI: 既定のブラウザ(Edge/Chrome のアプリ窓)で、http://127.0.0.1:<port>/?t=... を開く
```
子プロセスは、Job Object(`_Job`)に入れ、親が落ちたら、道連れで終わる。

## データの流れ(ウィンドウ配信)
```
 ウィンドウ ──gfxcapture──▶ WindowCapture の ffmpeg(GPU で縮めて、pad で、枠に収める)
                               │ rawvideo yuv420p(固定サイズの枠)
                               ▼
                         WindowCapture._serve(定フレームレートで、最新のフレームを送る)
                               │ TCP(localhost)
                               ▼
 音(WASAPI)─▶ Feeder ─▶ 本体の ffmpeg ──RTSP(pub:<パスワード>)──▶ MediaMTX ──HLS──▶ HlsProxy ─┬─▶ 127.0.0.1:8888/<合言葉>/live/…
                                                                                              ├─▶ LAN
                                                                                              └─▶ cloudflared ─▶ https://….trycloudflare.com/<合言葉>/live/…
```
**枠(canvas)は、配信の間、固定**。ウィンドウが変わっても、本体の ffmpeg は、再起動しない。取り込み側(子の ffmpeg)だけを、作り直す(`retarget`・`retarget_monitor`・`set_pip`)。見えるウィンドウが無い間は、`show_idle`(待機の画像)。

`画面` を直接映す場合(切り替えなし)は、本体の ffmpeg が `ddagrab` で、直接取り込む。「配信中に、ウィンドウにも切り替える」(`live_switch`。既定でオン)をオンにすると、画面も、WindowCapture の経路(`monitor` モード)になる。この経路で画面を縮めるときは、Windows 11 なら、`gfxcapture`(`hmonitor`)で GPU で縮める(縮めないとき・Windows 10 などは `ddagrab` で、CPU で縮める)。

## 状態機械(`Streamer.phase`)
`idle → starting → live → stopping → idle`。`starting` の間に、`stop` が来たら、`Cancelled` で巻き戻す。`_gen`(世代番号)で、古いスレッドの書き込みを捨てる。

## ポート
RTSP 8554 / HLS(公開側。HlsProxy)8888 / 内部(MediaMTX の HLS)8889。使用中なら、別の値にする(`pick_ports`)。試験では、`engine.PREFERRED_PORTS` を、書き換えられる(ただし、使用中のアプリと、衝突しないとき、実際のポートは、さらに、変わることがある)。

## 見守りのスレッド(配信中)
| スレッド | 周期 | 役割 |
|---|---|---|
| `_watch` | 0.7 秒ごと | MediaMTX・ffmpeg の死活、追従(`_follow_tick`)、PiP の見守り、負荷の監視、再起動 |
| `_blackout_loop` | 0.15 秒ごと | 見せたくないウィンドウの検出と、隠す・戻す |
| `_monitor_watch` | `_watch` の中 | 画面の取り込みが、止まったときの、つなぎ直し |
| cloudflared の読み取り | 常時 | リンクの名前と、接続の確立を読む → `_publish_tunnel`(外部から取れると確かめてから、公開) |
| ワールドの見張り(`vrcworld`) | 1 秒 | VRChat のログの末尾を読む |
| 診断(`server._diagnose`) | 都度 | 事実の収集・実際の映像の確認(最大 約 1 分) |
| ホットキー(`hotkey.py`) | 常時 | RegisterHotKey のメッセージループ |

## 外部への通信先
Cloudflare(公開・回線テスト)、Pinggy(任意)、TopazChat(任意)、lrclib.net(歌詞)、GitHub(部品の更新)。詳細は、08。
