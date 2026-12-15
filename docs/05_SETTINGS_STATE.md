# 05 設定と状態

## 設定(`engine.Settings`、dataclass)
保存先: `%LOCALAPPDATA%\VRChatScreenShare\settings.json`(`server.save_settings`)。読み込み時に `Settings.from_dict` が、型と範囲を直す(壊れた値でも、落ちない)。

歌詞のタイミングの調整は、別のファイル `%LOCALAPPDATA%\VRChatScreenShare\lyric_offsets.json`(`{"歌手|曲名": 秒}`。正 = 遅らせる。±10 秒まで、300 曲まで。壊れていれば、空とみなす)。

YouTube HD リンク機能のデータは `%LOCALAPPDATA%\VRChatScreenShare\youtube\` に保存する(`history.json` 最大 20 件の変換履歴・googlevideo の期限付き URL は保存しない、`<video_id>-HD-url.txt` / `<video_id>-summary.json` 期限付きキャッシュ、`yt-dlp-overlay/` 更新用オーバーレイ)。

| 項目 | 型・既定 | 意味 |
|---|---|---|
| `source` | str | `monitor` / `window` / `music` / `test` |
| `monitor_index` / `window_hwnd` / `window_title` | | 映す画面 / ウィンドウ(保存した、最後の選択) |
| `preset` | `recommended` | **画質のプリセット**(下表)。`custom` のときだけ、次の 4 項目が効く |
| `height` / `fps` / `bitrate_kbps` / `profile` | | `custom` の値。**プリセットを選ぶと、無視される**(`effective()`) |
| `segment` | 1.0 | HLS の区間の秒数。画面では選べず、`effective()` で、どのプリセットでも 1.0 秒に固定(0.5 秒は Cloudflare への問い合わせが倍になり、映らないこともあった) |
| `encoder` | `auto` | `auto` / `h264_nvenc` / `h264_amf` / `h264_qsv` / `libx264`(同梱の ffmpeg には、libx264 が無い) |
| `audio_device` / `mix` / `audio_delay_ms` / `audio_level` / `audio_compress` | | 音。`audio_level` は、自動音量(dynaudnorm) |
| `low_latency` | True | 再生リストの先頭の区間を削る(遅れを、約 0.5 秒縮める) |
| `lan` / `tunnel` | | LAN 公開 / Cloudflare Tunnel |
| `link_token` | **True** | リンクに、合言葉を入れる |
| `rtsp_tunnel` / `topaz` / `topaz_key` | False | Pinggy(RTSP)/ TopazChat。**いまは、画面から隠し、いつも False にする**(09) |
| `fx_*` | | 映像の補正(明るさ・コントラスト・彩度・ガンマ・シャープ) |
| `record` / `replay_seconds` / `hotkeys` | | 録画・リプレイ・ホットキー |
| `window_follow` / `window_rules` | | ウィンドウの自動追従と、優先順位のルール |
| `live_switch` | | 画面配信でも、配信中に、ウィンドウに切り替えられる(WindowCapture の経路にする) |
| `blackout` / `blackout_rules` | False / [] | 見せたくないウィンドウの自動ブラックアウト |
| `pip_corner` / `pip_size` | br / 25 | PiP の、前回の位置と大きさ(10〜50 に丸める) |
| `low_priority` | **False** | 配信用のプロセスを、低い優先度にする |
| `world_watch` / `world_autocopy` | True / False | ワールド移動の検知 / 移動したら、リンクをコピー |
| `lyrics` / `auto_update` | | 音楽モードの歌詞 / 部品の自動更新 |
| `yt_clipboard` / `yt_vrclog` | False / False | YouTube: クリップボード自動変換コピー / VRChat ログ自動検知 |
| `yt_auto_update` / `yt_allow720` | True / False | YouTube: エンジンの自動更新 / 1080p がないときの 720p 許可 |

### プリセット(`PRESETS`)
| 名前 | 高さ | fps | kbps | 区間 | プロファイル | 想定 |
|---|---|---|---|---|---|---|
| `auto`(自動) | 1080 | 30 | 6000 | 1.0 s | high | 配信中に `AUTO_LADDER`(1080p60 8000 / 1080p30 6000 / 720p30 3000 / 720p30 2000)を、PC の重さ(速さ・取り込みの飛ばし)で上下する(`AutoQuality`)。画面・ウィンドウの配信だけ。表は始めの段階 |
| `recommended`(標準) | 1080 | 30 | 6000 | 1.0 s | high | 通常 |
| `compat`(互換性) | 720 | 30 | 3000 | 1.0 s | main | Quest・遅い回線・**VRChat で映ることを確かめた形** |
| `quality`(高画質) | 1080 | 60 | 16000 | 0.5 s | high | 上り回線に余裕があるとき |
| 音楽モード(`MUSIC_VIDEO`) | 720 | 15 | 700 | 1.0 s | main | 固定 |

> **重要(2026-11-29)**: VRChat の AVPro(MediaFoundation)で、`recommended` は映らず、`compat` は映った。原因は、未特定(12)。いまの UI は、`compat` に固定している。

## 状態(`GET /api/state` の主なキー)
`Streamer.snapshot()` が作る。画面は、約 1 秒ごとに、全部を、読む。

| キー | 内容 |
|---|---|
| `phase` / `error` / `warnings{}` | `idle`/`starting`/`live`/`stopping`、致命的な理由、続けられる警告(キーごと) |
| `urls{}` | `local_hls` `lan_hls` `public_hls` `local_rtsp` `lan_rtsp` `public_rtsp` `topaz_rtsp`。**HLS には、合言葉が入る** |
| `elapsed` / `fps` / `speed` / `video{fps,speed,drop,dup,speed_now}` | ffmpeg の統計 |
| `tunnel` / `rtsp_tunnel{state,changes,expires_in}` / `topaz{state}` | 公開の状態 |
| `audio{mode,device,level_db,app_state}` / `muted` / `hidden` | 音・隠している状態 |
| `follow{title,exe,waiting,pinned,hwnd,monitor,auto_ok}` | ウィンドウの追従 |
| `blackout{...}` / `can_hide` | ブラックアウトの状態 |
| `pip{hwnd,title,corner,size}` / `null` | PiP |
| `link_protected` / `perf{cpu_pct,low_priority}` / `world{on,found,count,at}` | 合言葉・負荷・ワールド |
| `perf_last{viewers,up_mbps}` / `null` | 直近 30 秒の、見る人のおよその数(区切りの要求の数 ÷ 区切りの数)と上り。配信中だけ |
| `rec` / `replay` | 録画・リプレイ |
| `settings` / `selftest` / `diagnosis` / `speedtest` / `hotkeys` / `logs` ほか | `server._state` が足す |

**状態に、秘密を入れない**: ワールドの名前、見せたくないウィンドウのタイトル(ラベルは、一般名に丸める)、Pinggy の鍵。例外は、`urls`(合言葉を含む。画面は、トークンで守られた、この PC 内)。

## PC では鳴らさない(VRChat の中で聞く)

- 設定: `quiet_local`(`auto` = VRChat の起動中だけ / `always` / `off`。既定 `auto`)、`quiet_device`(移す先の出力機器の ID。空 = 自動)。
- `%LOCALAPPDATA%\VRChatScreenShare\audio_quiet.json`: 出力先を移したアプリの名前・移した先の機器・自分でミュートしたか。変える前に書き、元に戻したら消す。落ちたあとは、次の起動で戻す(そのアプリが起動したときに戻せる)。
