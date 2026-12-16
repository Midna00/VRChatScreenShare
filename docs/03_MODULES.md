# 03 モジュール一覧

行数は、2026-12-15 時点(`engine.py` 7,208 / `server.py` 974 / `ui/app.js` 2,168 / `ui/index.html` 775 / `ui/app.css` 516)。
この一覧は、すべての機能を載せていない(`phonecam.py`・`app_updater.py`・`music_overlay.py`、音ずれ補正 `resync_av`、自動ビットレート、トンネルの死活、`MixFeeder`、`MusicCanvas` など)。**食い違うときは、コードを正とする。**

| ファイル | 責務 | 主なもの |
|---|---|---|
| `main.py` | 起動。多重起動の防止(`instance.json`)、ログ、UI の窓(Edge/Chrome のアプリ窓)、終了 | `main`, `existing_instance_url`, `open_app_window` |
| `server.py` | 画面用のローカル HTTP サーバー。API の検証と、`Streamer` への橋渡し。設定の保存 | `AppServer`(経路の表は、`AppServer` の中の dict)、`load_settings`/`save_settings`、`DeviceCache`、`LogBuffer` |
| `engine.py` | **配信の本体**(下に詳細) | `Settings`, `PRESETS`, `Streamer`, `WindowCapture`, `HlsProxy`, `*Feeder`, `build_ffmpeg_args` ほか |
| `browserpolicy.py` | 隠れたブラウザも描き続ける設定を、Windows の確認を出して入れ、閉じるときに戻す(元の状態を控えに残す) | `BrowserPolicy`, `plan_apply`, `plan_restore`, `clean_backup`, `run_elevated` |
| `follow.py` | ウィンドウの自動追従の、**純粋な判断**(ルール・優先順位・固定(pin)・猶予・一致判定) | `Follower`, `clean_rules`, `matches_loose`, `_fold` |
| `diagnose.py` | 映らないときの診断。**純粋な判定** `analyze(facts)` と、実際の映像の確認(再生リストが進むか・真っ黒か) | `analyze`, `probe_playlist`, `probe_luma` |
| `vrcworld.py` | VRChat のログの末尾を読み、ワールド移動を数える(名前は、読まない) | `WorldWatcher`, `newest_log` |
| `profiles.py` | 設定セット(名前をつけた設定の保存・適用・削除) | |
| `recorder.py` / `relay.py` | 録画・リプレイバッファの ffmpeg の組み立てと、見守り | |
| `topaz.py` / `pinggy.py` | TopazChat への送信 / Pinggy の ssh トンネル(コマンド・鍵の固定・出力の解釈) | |
| `speedtest.py` | 回線テスト(Cloudflare の速度テスト窓口。約 60 MB) → おすすめの画質・見られる人数の目安 | |
| `report.py` | 診断レポート。**純粋な判定** `analyze(facts)` / 30 秒の記録 1 行の見立て `why(p)`、`性能:` の行の読み書き、PC の構成・負荷(PDH)、個人の情報を消す `scrub`、GitHub の報告ページの URL | `analyze`, `why`, `format_perf`, `parse_perf`, `system_info`, `SystemLoad`, `scrub`, `issue_url` |
| `selftest.py` | 接続テスト(サーバー・VRChat と同じ手順・インターネットからの接続) | |
| `idleimage.py` | 待機の画像の検査と、安全な PNG への作り直し | |
| `hotkey.py` | グローバルホットキー(ミュート・隠す・リプレイ) | |
| `updater.py` | 部品の自動更新(ハッシュ照合・署名確認・動作確認・失敗時に戻す) | |
| `paths.py` | データの置き場(`%LOCALAPPDATA%\VRChatScreenShare`)・同梱の部品の場所 | |
| `ui/` | 画面(HTML/CSS/JS。ビルド不要。フレームワークなし) | |
| `tools/proccap.cs` | アプリごとの音の取り込み(Windows の「プロセス別ループバック」)の小さな実行ファイル。**他プロセスのハンドルを開かない**。音のアプリの一覧・出力先の状態は、起動したまま一定の間隔で出す形(`--watch`。`engine._ProccapWatch`)でも読む(毎回起動するより軽い) | |
| `scripts/smtc_watch.ps1` | 再生中の曲の情報(音楽モード) | |
| `build.ps1` | PyInstaller でビルド・署名・zip | |

## `engine.py` の構成(上から)
1. **定数・設定**: `Settings`(dataclass。`effective()` で、プリセットを反映)、`PRESETS`、`MUSIC_VIDEO`、`LEVELER`(自動音量)、`BLACKOUT_*`。
2. **Windows の補助**: `spawn_flags`/`set_process_priority`/`process_cpu_seconds`(自分の子だけ)、`list_window_infos`(ウィンドウの一覧。`relaxed` で、小さな窓も)、`process_exe_map`(プロセスの一覧から、名前を引く。**OpenProcess を使わない**)、`window_client_size`、`grab_window_bgra`(PrintWindow)。
3. **音**: `LoopbackFeeder`(既定の音)/ `ProcessFeeder`(1 アプリ)/ `MixFeeder`(アプリごとの音を混ぜる)/ `SilenceFeeder`。ミュートは、`change_audio("")`。
4. **`WindowCapture`**: 取り込みの子の ffmpeg の起動・停止・取り替え。`capture_args`(`gfxcapture`/`ddagrab` + `overlay`)、`pip_geometry`、`set_pip`、`retarget*`、`show_idle`、`clear_pip`、`_poke`(止まった画面の、最初のフレームを促す)、`_nudge_window`、`_first_picture`(PrintWindow)、`_serve`(定フレームレートの送出)。
5. **音楽モード**: `MediaWatcher`(再生中の曲)、`Lyrics`/`LyricsFeed`(lrclib)、`build_music_filter`。
6. **配信の組み立て**: `mediamtx_config`、`_encoder_args`(NVENC/AMF/QSV/libx264)、`fx_filter`、`build_ffmpeg_args`、`explain_ffmpeg_failure`。
7. **`HlsProxy`**: MediaMTX の HLS セッション(クッキー)を代理で持ち、合言葉つきの道筋だけを通す。低遅延のときは、再生リストの先頭の区間を、削る(`trim_playlist`)。
8. **`Streamer`**: 状態機械と、すべての機能。大きい(約 2,300 行)。節ごとに、下の表。

### `Streamer` の主な節
| 節 | 主なメソッド |
|---|---|
| 開始・停止 | `start`, `_start`, `stop`, `_teardown`, `_try_restart_ffmpeg` |
| 公開 | `_start_tunnel`, `_on_tunnel_line`, `_publish_tunnel`, `_restart_tunnel`, `rotate_link`, `_hls_rel`, Pinggy/Topaz |
| 追従・切り替え | `_follow_tick`, `_follow_switch`, `_follow_restart`, `switch_window`, `switch_monitor`, `_monitor_watch`, `_rollback_capture`, `_verify_capturing` |
| 隠す・ブラックアウト | `toggle_hide`, `_do_hide`, `_do_unhide`, `_blackout_loop`, `_blackout_tick`, `_blackout_hit(_now)`, `set_blackout`, `is_blackout_window` |
| PiP | `set_pip`, `_pip_watch`, `_drop_pip`, `_pip_view` |
| 音 | `change_audio`, `toggle_mute`、アプリごとの音量(`server._mixer` → 各 Feeder) |
| 優先度・負荷 | `set_low_priority`, `_perf_view`, `_stream_procs` |
| ワールド | `_start_world_watch`, `_on_world`, `set_world_watch`, `_world_view` |
| 録画 | `_start_recording`, `save_replay` |
| 状態 | `snapshot()`(画面に渡す、全部の状態) |
