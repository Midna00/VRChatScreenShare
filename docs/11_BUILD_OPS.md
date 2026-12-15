# 11 ビルド・導入・運用

## ビルド
```powershell
cd <プロジェクトのフォルダ>
.\build.ps1 -Sign        # PyInstaller → dist\VRChatScreenShare\ → 自己署名 → zip(約 190 MB)
```
- 出力: `dist\VRChatScreenShare\VRChatScreenShare.exe` と `_internal\`(部品・UI を含む)、`dist\VRChatScreenShare-1.0.0-win64.zip`。
- 署名は、**自己署名**(Windows が信頼しないため、`UnknownError` と出る。改ざんの検出には、使える。SmartScreen の警告は、消えない)。
- 新しい `*.py` は、PyInstaller が、import から、自動で見つける(一覧を、書き足す必要は、ない)。
- ビルド前に、**全単体テストを、通す**(約 150 秒)。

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
