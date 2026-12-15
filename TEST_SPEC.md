# TEST_SPEC: VRCStream (YouTube の HD リンク) を組み込む

この仕様と `tests/test_youtube.py` が、完了の定義。テストファイルは変えない(変えたら不合格)。

## 目的
VRCStream(`HDUrlApp.py`)の機能を、この配信アプリに組み込む。YouTube の URL から、VRChat の動画プレイヤーで再生できる「音声付き 1080p(許せば 720p)の HLS リンク」を、ログイン・Cookie なしで作る。

元のコード(読むだけ。変更しない): VRCStream の `HDUrlApp.py`(場所は依頼文で渡す)

## 作るもの
1. `youtube.py`(新規)。公開する名前は、`tests/test_youtube.py` が使うものと同じにする。
   - `canonical_url`, `direct_expiry`, `quality_height`, `valid_record`, `choose_hls`, `audio_lang_score`, `extract_wheel_safe`, `update_engine`, `ClipboardMonitor`, `VrcLogWatcher`, `Service`, `ENGINE_PACKAGES`, `CACHE_TTL`, `EXPIRY_MARGIN`。
   - 変換の本体(`resolve`)は、元の `resolve` から移す。IPv4 を先に試す・`web_embedded`/`web_safari` の順・`choose_hls` で選ぶ・期限の確認、は保つ。
   - **持ち込まないもの**: Edge のセッション、Cookie ファイル、ブラウザーの Cookie(`cookiesfrombrowser`)、保存済みセッションの代替、`EdgeSession.py`。匿名だけにする。
   - VRChat 互換の確認は、HTTP で HLS の先頭(`#EXTM3U`)を確かめるだけ(VRChat の yt-dlp.exe は起動しない)。
   - 変換は、子プロセスで動かす(配信の処理と切り離すため。エンジンを更新したら、次の変換から新しいものが使われる)。凍結時は `VRChatScreenShare.exe --yt-worker <job_dir>`、開発時は `python main.py --yt-worker <job_dir>`。`main.py` がこの引数を受けたら、UI もサーバーも起動せず、変換だけして終わる。子プロセスは `CREATE_NO_WINDOW`。待ち時間の上限は 120 秒。
   - `Service(data_dir, runner=None)`: runner は `runner(watch_url, force, allow720) -> (direct, summary)`。None なら子プロセスで動かす既定の runner。
   - `Service` は runner を `self._runner` に持つ(テストが差し替える)。`submit(url, force=False, allow720=False) -> (ok, msg)`、`snapshot() -> {busy, message, error, result, history, engine}`。`result` は `{url, video_id, title, height, expires_unix}` か None。変換は 1 件ずつ(変換中の submit は断る)。期限内のキャッシュ(`valid_record`)があれば、force でない限り runner を呼ばない。
   - 履歴は `<data_dir>/history.json`。新しい順に最大 20 件。同じ動画は 1 件にまとめて先頭へ。項目は `{video_id, title, url(watch の URL), resolved_at}`。
   - `update_engine(data_dir, force=False, fetch_latest=None, download=None)`。overlay は `<data_dir>/yt-dlp-overlay`。一時フォルダの名前には `tmp`/`old` を含め、終わったら残さない。
2. エンジンの自動更新(`update_engine`): PyPI から `yt-dlp` と `yt-dlp-ejs` の `py3-none-any.whl` を取り、PyPI が出す SHA-256 と照合し、zip-slip を防いで `<data>/youtube/yt-dlp-overlay` に展開する。24 時間に 1 回、と、変換の失敗時。テストのため `fetch_latest(dist_name) -> (ver, url, sha256)` と `download(url) -> bytes` を差し替えられること。照合の失敗・展開の失敗では、今の overlay を壊さない。
3. 設定(`engine.Settings`): `yt_clipboard: bool = False`、`yt_vrclog: bool = False`、`yt_auto_update: bool = True`、`yt_allow720: bool = False`。配信中も変えられる(専用の受け口で)。
4. 見張り: `yt_clipboard` がオンなら、クリップボードの YouTube URL を見つけて変換し、できたリンクをコピーし直す。`yt_vrclog` がオンなら、VRChat のログの `[Video Playback] Attempting to resolve URL '...'` から YouTube の URL を見つけて変換する(コピーはしない。結果を画面に出す)。0.5〜1 秒ごと。クリップボードの読み取りは、`GetClipboardSequenceNumber` で変化を見てから、変化したときだけ読む。
5. 受け口(`server.py`。既存の token / Host / Origin / Content-Type の検査をそのまま通す):
   - `GET /api/yt` → `Service.snapshot()`
   - `POST /api/yt/resolve` `{url, force?, allow720?}` → 200 `{ok: true}` / 400(URL が不正)/ 409(変換中)
   - `POST /api/yt/copy` `{}` → 今の結果のリンクを `server.copy_to_clipboard` でコピー。結果がなければ 404。任意の文字列はコピーしない。
   - `POST /api/yt/engine-update` `{}` → 裏で更新を始める。202。
   - `POST /api/yt/settings` `{yt_clipboard?, yt_vrclog?, yt_auto_update?, yt_allow720?}` → bool 以外・ほかのキーだけなら 400。配信中でも 200。保存する。
   - `AppServer` は `self.yt`(`youtube.Service`)を持つ。データの置き場は `paths.data_dir() / "youtube"`。
6. 画面(`ui/index.html`, `ui/app.js`, `ui/app.css`): 横の一覧に「YouTube」(`data-route="youtube"`、`#/settings/youtube`)。URL の入力、「リンクを作る」、結果(題名・画質・残り時間)、「コピー」、履歴(新しい順 20 件。押すと入力に入る)、4 つの設定、エンジンの版と「今すぐ更新」。既存の決まり: インラインの `<script>`・`style="..."` は禁止。文言は日本語。
7. 同梱: `yt-dlp` と `yt-dlp-ejs`(`requirements.txt` と `requirements.lock` に版を固定)。`node.exe` は `bin/` に置き、`bin/SHA256.txt` を `python tools\release_checks.py bin --write` で更新する。`release.ps1` の PyInstaller に `--collect-all yt_dlp --collect-all yt_dlp_ejs`。**GPL の依存(mutagen など)は入れない**(`yt-dlp[default]` は使わない)。`THIRD_PARTY_NOTICES.md` と `licenses/` に yt-dlp・yt-dlp-ejs(中の JS ライブラリも)・Node.js を足す。`release.ps1` と `scripts/*.ps1` は BOM なしの ASCII だけ。
8. 文書: `README.md`(使い方)、`docs/04_API.md`(受け口)、`docs/05_SETTINGS_STATE.md`(設定と保存先)、`docs/08_SECURITY_PRIVACY.md`(YouTube と PyPI に送るもの。Cookie を使わないこと。外から取ったコードを動かすこと)。

## 守ること
- `tests/test_safety.py` の禁止 API を使わない(VRChat はログを読むだけ)。
- 履歴とキャッシュは `<data>/youtube/` の中だけ。履歴には、googlevideo のリンク(期限つき)を書かない。書き込みは一時ファイルから置き換え。
- ログに URL を出さない(元の `safe()` と同じく伏せる)。
- 個人のパス・メールアドレスをリポジトリに書かない。
- 既存のテストは、すべて通ったまま。

## 完了の確かめ方
```
python -X utf8 -B -W ignore -m unittest discover -s tests -t .
node --check ui/app.js
```
どちらも成功すること。`tests/test_youtube.py` と `TEST_SPEC.md` は変更しないこと。
