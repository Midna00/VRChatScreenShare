# 第三者のソフトウェア

このアプリは、次のソフトウェアを同梱・利用しています。配布するときは、それぞれのライセンス条件を守ってください。
下の表のライセンスは、各プロジェクトの公開情報に基づく概要です。配布前に、同梱するバージョンのライセンス文を必ず確認してください。

| ソフトウェア | 用途 | ライセンス(概要) | 入手先 |
|---|---|---|---|
| MediaMTX v1.21.4 | 配信サーバー | MIT | https://github.com/bluenviron/mediamtx |
| cloudflared 2026.11.2 | 外部公開(Quick Tunnel) | Apache-2.0 | https://github.com/cloudflare/cloudflared |
| FFmpeg | 画面の取り込み・エンコード | ビルドにより LGPL-2.1+ または GPL-2+/3+ | https://ffmpeg.org/ |
| PyAudioWPatch(PortAudio) | PC の出力音の取り込み | MIT 系 | https://pypi.org/project/PyAudioWPatch/ |
| Python | 実行環境 | PSF License | https://www.python.org/ |

## 同梱している FFmpeg(LGPL)

このアプリは、**LGPL(`--enable-version3`、`--enable-gpl` なし)でビルドされた FFmpeg の共有ライブラリ版**を `bin/` に同梱しています。

- ビルド: FFmpeg n8.1.3(`n8.1.3-41-ga8029b6528-20261127`)。BtbN/FFmpeg-Builds の `ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip`
- 配布元: https://github.com/BtbN/FFmpeg-Builds (ビルドの設定とスクリプトも、ここで公開されています)
- ソースコード: https://ffmpeg.org/download.html (`n8.1` ブランチ)
- ライセンス文: `bin/FFMPEG_LICENSE.txt`
- FFmpeg のライブラリ(`avcodec-*.dll` など)は、DLL として別ファイルのまま同梱しています。同じ名前・互換性のある DLL に差し替えて使うこともできます(LGPL の「再リンクの自由」)。
- 画面の取り込みとエンコードには、GPU のエンコーダ(NVENC / AMF / QSV)だけを使います。libx264 などの GPL 部品は含まれません。

FFmpeg を差し替えて配布する場合(GPL の full ビルドなど)は、そのビルドのライセンス条件(GPL ではソース提供の義務など)を満たしてください。

## Cloudflare Tunnel について

Quick Tunnel(`*.trycloudflare.com`)は、Cloudflare が無料で提供している機能で、提供や品質の保証はありません。
映像のような大きなデータを多人数に長時間配信する用途は、Cloudflare の利用規約で制限される場合があります。
利用者向けの案内に、この点を記載することをおすすめします。

## Pinggy について

「低遅延リンクも作る」を入れたときだけ、Pinggy(free.pinggy.io)の無料トンネルを、Windows 標準の OpenSSH クライアント(ssh.exe)で使います。
Pinggy の部品は、同梱していません。無料の枠は、提供や品質の保証がなく、60 分ごとに切れる仕様で、利用規約(Pinggy)が適用されます。

## 回線テストについて

「回線テスト」を押したときだけ、Cloudflare が公開している速度テストの窓口(speed.cloudflare.com の `__up` / `__down`)を使います。部品は、同梱していません。
ランダムなデータだけを、最大 約 60 MB 送り、結果は、このアプリの中だけで使います。窓口の提供や、継続の保証はありません。

## TopazChat について

「TopazChat にも送る」を入れたときだけ、TopazChat(topaz.chat。個人の「よしたか」さんが運営)に、映像(720p まで・2 Mbps 以下)と音を送ります。
TopazChat の部品は、同梱していません。映像の配信は試験運用で、予告なく停止することがあります。個人の利用は無償で、運営者が費用を負担しています(公式ページに、支援のお願いがあります)。

## 部品の自動更新について

「設定」の「部品の更新」で、MediaMTX・cloudflared・FFmpeg の自動更新を、有効にしている場合、各部品の公式のリリース(上の配布元)から、最新版を取得することがあります。FFmpeg は、LGPL でビルドされた共有ライブラリ版(`lgpl-shared`)だけを、取得します(GPL 版は、入れません)。取得した部品は、元のライセンスのまま、ユーザーのデータフォルダに置かれ、同梱の部品は、書き換えません。
