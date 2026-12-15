# 11 ビルド・導入・運用

## ビルド(release.ps1)
```powershell
cd <プロジェクトのフォルダ>
powershell -NoProfile -ExecutionPolicy Bypass -Command "& .\release.ps1 -Version 1.2.3 -DeployDir ''"
```
順に次を行い、どれかに失敗したら止まる。
1. 版の固定の確認: `requirements.lock` と、入っている PyInstaller などの版が一致するか(`tools\release_checks.py lock`)。
2. 同梱部品の確認: `bin\` の各ファイルが `bin\SHA256.txt` と一致するか(`tools\release_checks.py bin`)。部品を入れ替えたときは、中身を確かめてから `python tools\release_checks.py bin --write` で作り直し、`bin\SHA256.txt` をコミットする。
3. **全テスト**(`unittest discover`。約 3 分)。決め打ちの一覧には戻さない(v1.2.2 の不具合は、一覧の外のテストで見つかった)。
4. PyInstaller → `build\stage\VRChatScreenShare\`。
5. 署名(許可リストの証明書のみ。タイムスタンプが取れなければ止まる)→ 全ファイルのカタログ → 自己検証。
6. **起動試験**: 作った exe を、データの置き場を一時フォルダに向けて起動し、`instance.json` が出るまで待つ(`tools\release_checks.py smoke`)。
7. ZIP と `SHA256SUMS.txt`。`-NoSign` / `-SkipTests` を付けたときは、名前に `-UNSIGNED` / `-UNTESTED` が付く(**公開しない**。自動更新はこの名前を拾わない)。
8. `-DeployDir`(名前が `_new` で終わるフォルダのみ)へ `/MIR`。`''` を渡すと配置しない。

- 署名は、**自己署名**(Windows が信頼しないため、`UnknownError` と出る。改ざんの検出には、使える。SmartScreen の警告は、消えない)。
- 新しい `*.py` は、PyInstaller が、import から、自動で見つける(一覧を、書き足す必要は、ない)。

## 署名証明書の入れ替え(期限切れ・紛失・商用 CA への移行)
自動更新は、`app_updater.ALLOWED_SIGNER_THUMBPRINTS` に載っている証明書で署名された版しか受け付けない。
**新しい証明書だけで署名した版を、いきなり公開すると、既存の利用者は全員、自動更新できなくなる。** 必ず 2 段階で移す。

1. 新しい証明書を用意し、`Cert:\CurrentUser\My` に入れる(商用 CA なら EV / OV のコード署名証明書)。
2. **橋渡しの版(N)**: `ALLOWED_SIGNER_THUMBPRINTS` に、**古いものと新しいものの両方**を書く。
   この版は**古い証明書**で署名する: `release.ps1 -CertThumbprint <古いもの>`。公開する。
3. 利用者の大半が版 N に上がるまで待つ(目安: 1〜2 か月。GitHub のダウンロード数で見る)。
4. **移行後の版(N+1)**: **新しい証明書**で署名する: `release.ps1 -CertThumbprint <新しいもの>`。
   版 N は両方を許可しているので、N+1 を受け付ける。
5. さらに次の版で、古い Thumbprint を許可リストから外す。
6. 版 N より前のままの利用者は、自動更新できない。README とリリースノートに「手動で ZIP を入れ直す」手順を書く。

- 証明書を**紛失**した(古い鍵で署名できない)ときは、橋渡しの版を作れない。全員に手動での入れ直しを案内するしかない。鍵(.pfx)は、パスワード付きで、別の場所にも保管しておく。
- `release.ps1` は、許可リストの証明書が 2 枚入っていると、`-CertThumbprint` を求めて止まる(どちらで署名したか、取り違えないため)。
- 期限の 180 日前から、`release.ps1` が警告を出す。いまの証明書(CN=VRCStream)の期限は 2031/11/29。

## 導入(この PC)
導入先: `C:\APP\VRChatScreenShare_new`。**アプリが動いていないとき**に、上書きする。
```powershell
Get-Process VRChatScreenShare -ErrorAction SilentlyContinue         # 何も出ないこと
robocopy "<dist>\VRChatScreenShare" "C:\APP\VRChatScreenShare_new" /MIR /NFL /NDL /NJH /NJS /NP
# 終了コード 1 = コピーした(0〜7 は成功)。ハッシュを比べる
(Get-FileHash "C:\APP\VRChatScreenShare_new\VRChatScreenShare.exe").Hash
```
- **Git Bash から、robocopy の `/MIR` を呼ばない**(`/` が、パスに、変換される)。PowerShell で、実行する。
- 利用者のデータ(設定・ログ・待機の画像)は、`%LOCALAPPDATA%\VRChatScreenShare`。導入では、触れない。

## 導入後の確認
```powershell
python tests\tools\smoke_exe.py "C:\APP\VRChatScreenShare_new\VRChatScreenShare.exe"    # 17 項目
```
一時のデータ領域で、起動 → 配信 → 確認 → 停止。終わったら、`%TEMP%\VRChatScreenShare\instance.json`(多重起動の印)が、残るので、**消す**(次の確認が、中止される)。
画面の確認: `instance.json` の `port` と `token` で、`http://127.0.0.1:<port>/?t=<token>` を、ブラウザで開く。

## 運用の手順の、つまずき
- ポートの衝突: 実機の試験や、別のアプリが、8554・8888・8889 を使っていると、配信の開始に、失敗する。`Get-Process ffmpeg,mediamtx,cloudflared` で、残りを確認。
- Git Bash の heredoc に、日本語の「 」を含む長い文を、入れると、構文エラーになる。**ファイルを、書き出して、実行する**。
- `libx264` が、同梱の ffmpeg に、無い。CPU のエンコードの試験は、できない(`Unknown encoder 'libx264'`)。
- VRChat のログ: `%USERPROFILE%\AppData\LocalLow\VRChat\VRChat\output_log_*.txt`(最新)。動画プレイヤーの動きは、`[Video Playback]` `[AVProVideo]` を探す(12)。

## リリースの記録
README の「構成」「必要なもの」を、更新する。版は `server.VERSION`(1.0.0)。
