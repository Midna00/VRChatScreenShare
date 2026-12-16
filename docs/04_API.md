# 04 画面用 HTTP API

実装: `server.py` の `AppServer`。画面(`ui/app.js`)だけが使う。外部に、公開しない。
この一覧は v1.0.0 時点のもので、すべてを載せていない(`/api/phonecam/*`・`/api/app-update*`・`/api/resync`・`/api/rotate-link` など)。**食い違うときは、`server.py` の経路の表(`_api`)を正とする。**

## 共通の守り
- `127.0.0.1` のみで待ち受け。ポートは、起動ごとに変わる。
- **すべての API は、トークン必須**(ヘッダ `X-Token`。起動のたびに、変わる。`hmac.compare_digest` で比べる)。画面は、`?token=` つきの URL で、開く。
- `Host` ヘッダは、`127.0.0.1:<port>` か `localhost:<port>` だけ(DNS リバインディング対策)。`Origin` がある場合は、自分のものだけ。POST は、`Content-Type: application/json`(待機の画像のアップロードだけ、画像の型)。本文は、64 KB まで。
- 戻り値は、JSON。成功は `{"ok": true, ...}`、失敗は `{"ok": false, "error": "<日本語の理由>"}`。状態の衝突は、**409**、入力の不正は、**400**。
- 配信中に変えられない設定は、`/api/settings` が 409 を返す(画面は、ロックの表示)。

## 経路
GET(`/api/` なしの静的: `/`, `/app.css`, `/app.js`, `/icon.svg`)と、次の API。

### 読み取り
| 経路 | 内容 |
|---|---|
| `GET /api/ping` | 生存確認 |
| `GET /api/state` | **画面が約 1 秒ごとに読む、全部の状態**(05 に形)。`Streamer.snapshot()` + 設定 + ログ(最新 120 行)+ 接続テスト・診断・回線テスト・ホットキーの状態 |
| `GET /api/devices` | 画面・ウィンドウ・音の入出力・エンコーダ・プリセット・見せたくないウィンドウの候補。デバイスの探索は、裏で(`DeviceCache`) |
| `GET /api/sessions` | 音を出しているアプリの一覧(ミキサー用) |
| `GET /api/components` | 部品(MediaMTX・cloudflared・ffmpeg)の版と、更新の状態 |
| `GET /api/profiles` | 設定セットの一覧 |
| `GET /api/idle-image` | 待機の画像の有無 |
| `GET /api/yt` | YouTube HD リンク変換の現在状態・結果・履歴・エンジン版(`youtube.Service.snapshot()`) |

### 配信の開始・停止・設定
| 経路 | 本文 | 内容 |
|---|---|---|
| `POST /api/start` | `{settings}` | 配信を始める(`Settings.from_dict` で、値を正規化)。idle 以外は 409。回線テスト中も 409 |
| `POST /api/stop` | — | 停止(202)。診断の実行中なら、世代を進めて、打ち切る |
| `POST /api/settings` | `{settings}` | 設定の保存。**配信中は 409** |
| `POST /api/quit` | — | アプリを終了 |

### 配信中の操作
| 経路 | 本文 | 検証・動作 |
|---|---|---|
| `POST /api/control` | `{action}` | `mute` / `hide` / `replay` / `lyrics_earlier` / `lyrics_later`(ホットキーと同じ。歌詞は 0.5 秒ずつ、曲ごとに `lyric_offsets.json` へ覚える)。不明な値は 400 |
| `POST /api/audio` | `{audio_device}` | 取り込む音を切り替え(同じ形式なら、配信は止まらない) |
| `POST /api/mixer` | `{exe, vol?, mute?}` | アプリごとの音量(0〜150)・ミュート |
| `POST /api/quiet` | `{mode?: auto\|always\|off, device?}` | PC では鳴らさない(VRChat の中で聞く)を変えて保存する。配信中でも、すぐ見直す |
| `GET /api/quiet/devices` | - | 音を移す先に選べる出力機器(既定の機器以外。`recommended` = 自動で選ぶ候補) |
| `POST /api/music-look` | `{lyric_style?, music_blur_bg?, music_visualizer?, music_progress?, music_color_theme?, music_beat_react?, music_transition?}` | 音楽の画面のデザインと演出を変えて保存する。配信中でも使え、配信中の画面に、すぐ映る |
| `POST /api/window` | `{hwnd}` か `{monitor}` | 映すウィンドウ・画面を、配信中に変える。`hwnd:0` は、自動の追従に戻す。型・範囲を検証(bool・文字列・負数・2^63 以上は 400) |
| `POST /api/pip` | `{hwnd, corner?, size?}` | ピクチャ・イン・ピクチャ。`hwnd:0` で外す。`corner` ∈ tl/tr/bl/br、`size` は 10〜50(整数。bool 不可)。成功時に、既定値として保存 |
| `POST /api/blackout` | `{enabled, rules}` | 見せたくないウィンドウのルール(最大 24 件)。配信中も、反映 |
| `POST /api/rotate-link` | — | リンクの合言葉を作り直す。配信中のみ(409) |
| `POST /api/low-priority` | `{enabled: bool}` | 配信用のプロセスの優先度。bool 以外は 400。保存もする |
| `POST /api/world` | `{watch?, autocopy?}` | ワールド移動の見張りの入り切りと、リンクの自動コピー(どちらも bool。両方 None は 400) |
| `POST /api/browser-draw` | `{on: bool}` | 隠れたブラウザも描き続ける設定を、使うかどうか。配信中でも使える。bool 以外は 400。保存もする |
| `POST /api/copy` | `{key}` | `urls[key]` を、クリップボードへ(`local_hls`/`lan_hls`/`public_hls`/`public_rtsp`/`topaz_rtsp` など) |
| `POST /api/dismiss` | `{key}` | 警告を消す(`warnings[key]`) |

### 調べる
| 経路 | 内容 |
|---|---|
| `POST /api/selftest` | 接続テスト(配信中のみ)。結果は `state.selftest` |
| `POST /api/diagnose` | 映らないときの診断(配信中のみ)。結果は `state.diagnosis`。世代番号(`_diag_id`)で、停止後の古い結果を捨てる |
| `POST /api/speedtest` | 回線テスト(**配信前のみ**)。約 60 MB を送る |
| `POST /api/report` | 診断レポートを作る(`{"bench": false}` で試しの圧縮を省く。試しの圧縮は、止まっているときだけ)。`findings` と、全文 `text` を返す |
| `POST /api/report/save` / `POST /api/report/github` | 最後のレポートを、ダウンロードのフォルダに保存 / GitHub の報告ページ(`report.ISSUES_URL` で始まる URL だけ)を、ブラウザで開く。どちらも、外には送らない |
| `POST /api/stutter` | 「カクついた」の印(**配信中のみ**。それ以外は 409)。印と、その時点までの性能の記録を、ログに残す |
| `POST /api/refresh` | デバイスの再探索(202) |
| `POST /api/open-sound-settings` / `POST /api/open-videos` | Windows の音量設定 / 録画の保存先を、エクスプローラで開く(開く先は、固定) |
| `POST /api/profiles/save|apply|delete` | 設定セット(`/api/profiles` 配下) |
| `POST /api/idle-image/upload` | 待機の画像のアップロード(画像のバイト列。検査して、安全な PNG に作り直す) |

### YouTube HD リンク作成(配信中でも使用可能)
| 経路 | 本文 | 検証・動作 |
|---|---|---|
| `POST /api/yt/resolve` | `{url, force?, allow720?}` | YouTube URL を正規化して変換を開始(200 `{"ok": true}`)。URL 不正は 400、変換中は 409 |
| `POST /api/yt/copy` | `{}` | 現在の変換結果のリンクを `copy_to_clipboard` でコピー。結果がなければ 404。任意の文字列はコピーしない |
| `POST /api/yt/engine-update` | `{}` | 裏で `yt-dlp` / `yt-dlp-ejs` の更新確認を始める(202) |
| `POST /api/yt/settings` | `{yt_clipboard?, yt_vrclog?, yt_auto_update?, yt_allow720?}` | YouTube 関連設定の更新・保存。bool 以外または該当キーなしは 400。配信中でも 200 |

## 追加するときの約束
1. 型を厳密に検証する(`bool` は `int` でもあるので、`isinstance(x, bool)` を先に弾く)。
2. 失敗は、理由つきの 4xx。例外で、500 を返さない。
3. 配信中に使えない操作は、409 と、理由。
4. 経路を足したら、`tests/test_*` に、**検証・トークン必須・失敗の 409** の 3 点を、書く。
