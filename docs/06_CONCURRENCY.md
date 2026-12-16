# 06 並行性: ロック・スレッド・約束

このアプリの、バグの大半は、**競合**だった(配信中の切り替え・隠す・戻す・見守りが、重なる)。変更の前に、必ず、ここを読む。

## ロック一覧(`Streamer` と、その周り)
| ロック | 種類 | 守るもの |
|---|---|---|
| `Streamer._lock` | RLock | `urls`・`warnings`・状態の書き込み(`snapshot` も取る) |
| `_follow_lock` | RLock | 追従の見守り(`_follow_tick`)と、画面からの切り替え(`switch_window`/`switch_monitor`/`set_pip`)を、1 つずつにする |
| `_hide_lock` | RLock | 「隠す」「戻す」(`_do_hide`/`_do_unhide`)を、重ねない |
| `_audio_lock` | RLock | 取り込む音の切り替えと、ミュート |
| `_link_lock` | Lock | `rotate_link`(中で `_lock` を短く取る: `_link_lock` → `_lock`) |
| `_settings_lock` | Lock | `settings` の「読む → `replace` → 代入」(`_set_settings`・`set_mix`)。**いちばん内側**: 持っている間に、ほかのロックを取らない |
| `_world_lock` | Lock | ワールドの見張りの、開始・停止 |
| `WindowCapture._ctl` | RLock | 子の ffmpeg の起動・停止・取り替え(`retarget*`/`set_pip`/`show_idle`/`clear_pip`/`stop`) |
| `WindowCapture._lock` | Lock | `_latest`(最新のフレーム)・フレーム数 |
| `HlsProxy._lock` | Lock | MediaMTX のセッション(クッキー)・プレイリストと区間の短い保存(`_cache`) |
| `HlsProxy._phone_lock` | Lock | スマホカメラの受け取り |
| `QuietHTTPServer` の接続数のロック | Lock | 同時接続の数(全体・相手ごと)。数えるだけ |
| `AppServer._diag_lock` / `_speed_lock` / `_hk_lock` | Lock | 診断の世代 / 回線テストと開始の排他 / ホットキー |
| `_ProccapWatch._cv` | Condition | 起動したままの proccap の、最新の一覧・プロセス。**いちばん内側**(中で、ほかのロックを取らない) |

## 順序の約束(デッドロックを避ける)
1. **外側 → 内側**: `_follow_lock` → `_hide_lock` → `_lock`(短く)→ `WindowCapture._ctl`。逆順で、取らない。
2. `_lock`(RLock)の中で、**重い処理(プロセスの起動・待機・通信)をしない**。`snapshot()` が、止まる。
3. `_follow_lock` を持ったまま、`_verify_capturing`(最大 1.2 秒)を呼んでよい(`set_pip`・`switch_*`)。ただし、**`_do_hide` は `_follow_lock` を取らない**(隠すのは、即時でなければ、漏れる)ので、確認の間に、隠されることがある。→ 確認のあとで、`_still_this_stream(wc, fol)` と `wc.hold` を、見直す。
4. `WindowCapture._ctl` を持つ間に、`Streamer` のロックを、取らない。
5. `_audio_lock` は、`_lock` より外側(`_audio_lock` → `_lock`)。`_audio_lock` の中では、ffmpeg の立て直しなど、数秒かかる処理をしてよいが、**監視スレッド(`_watch`)からは、直接呼ばない**(自動の音ずれ補正 `resync_av`・自動ビットレート `_apply_adaptive_bitrate` は、別のスレッドで動かす)。監視が止まると、配信サーバーの停止やトンネルの切断に、気づけない。
6. `settings` を書き換えるときは、`_set_settings(**kw)` を使う(直接 `self.settings = replace(...)` と書かない。別々のロックで書くと、ほかの変更を消す)。

## 「世代」で、古いスレッドを捨てる
- `Streamer._gen`: 配信の開始・停止ごとに増える。見守り・公開の確認などのスレッドは、自分の世代を持ち、ずれたら、何もせず、終わる。
- `WindowCapture._gen`: 取り込みの起動ごとに増える。`_read_frames`・`_poke` は、世代がずれたら、捨てる。
- `_tunnel_seq`: Cloudflare のトンネルを、作る・作り直すごとに増える。古い `_publish_tunnel` は、何も書かない。
- `_hide_epoch`: 「隠す」「見せたくないウィンドウの検出」のたびに増える。`_do_unhide` は、確認の間に、増えていたら、隠したままにする。
- `server._diag_id`: 診断。停止・新しい診断で、古い結果を捨てる。

## 旗の意味
- `_hidden`(隠している)・`wc.hold`(取り込みを、触らせない)・`_manual_hide`(手動で隠した。自動では、戻さない)・`_auto_hidden`。
- `_hidden` が真の間、見守り(`_follow_tick`・`_pip_watch`・`_monitor_watch`)は、**何も書き換えない**。
- 隠す → **PiP も外す**(`_do_hide`)。戻したとき、見せたくない窓が、取り残されて、映るのを防ぐ。

## 既知の弱点・未対応(低)
- 診断・接続テストの実行中に、リンクを作り直すと、古い URL で、404 になり、誤診する(`urls` を、開始時に、写すため)。
- `_stream_procs` は、音の取り込み(proccap)を含まない(優先度の切り替え・CPU の集計の対象外。起動時のフラグは、効く)。
- `HlsProxy` は、アクセスログを、持たない(VRChat からの要求の、有無を、サーバー側で、確認できない)。

## 試験
競合は、実機でしか、出ないものが多い。`tests/test_live_switch_races.py`・`tests/test_review_fixes.py` の、決まった順序の再現と、`tests/*_real.py` の実機で、確認する(10)。
