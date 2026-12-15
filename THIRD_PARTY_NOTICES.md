# 第三者のソフトウェア

このアプリは、次のソフトウェアを同梱・利用しています。ライセンスの全文は、配布物の `licenses/` フォルダにあります。

| ソフトウェア | 用途 | ライセンス | 全文 | 入手先 |
|---|---|---|---|---|
| MediaMTX v1.21.4 | 配信サーバー | MIT(Copyright (c) 2019 aler9) | `licenses/MediaMTX-LICENSE.txt` | https://github.com/bluenviron/mediamtx |
| cloudflared 2026.11.2 | 外部公開(Quick Tunnel) | Apache-2.0(NOTICE ファイルなし) | `licenses/Apache-2.0.txt` | https://github.com/cloudflare/cloudflared |
| FFmpeg n8.1.3 | 画面の取り込み・エンコード | LGPL-3.0-or-later(`--enable-version3`) | `licenses/FFmpeg-LGPL-3.0.txt`、`licenses/GPL-3.0.txt` | https://ffmpeg.org/ |
| PyAudioWPatch 0.2.12.9 | PC の出力音の取り込み | Apache-2.0(Copyright (c) 2022 S0D3S) | `licenses/PyAudioWPatch-LICENSE.txt`、`licenses/Apache-2.0.txt` | https://pypi.org/project/PyAudioWPatch/ |
| PortAudio(PyAudioWPatch に内蔵) | 音声の入出力 | MIT(Copyright (c) 1999-2006 Ross Bencina and Phil Burk) | `licenses/PortAudio-LICENSE.txt` | http://www.portaudio.com/ |
| Python 3.12(OpenSSL・libffi・bzip2・xz などの同梱物を含む) | 実行環境 | PSF License ほか | `licenses/Python-3.12-LICENSE.txt` | https://www.python.org/ |
| PyInstaller 6.22.3(起動部分) | exe の作成 | GPL-2.0 と、作った exe の配布を認める例外 | `licenses/PyInstaller-COPYING.txt` | https://pyinstaller.org/ |
| Node.js v24.19.0 | YouTube 形式の署名解析(JS ランタイム) | MIT License ほか同梱ライブラリ | `licenses/Node-LICENSE.txt` | https://nodejs.org/ |
| yt-dlp 2026.12.06 | YouTube 動画形式の取得 | The Unlicense | `licenses/yt-dlp-LICENSE.txt` | https://github.com/yt-dlp/yt-dlp |
| yt-dlp-ejs 0.9.0(内蔵 JS: astring 1.9.0 / meriyah 7.4.2) | yt-dlp 用 YouTube JS 解析 | The Unlicense / MIT(astring) / ISC(meriyah) | `licenses/yt-dlp-ejs-LICENSE.txt` | https://github.com/yt-dlp/ejs |

## 同梱している FFmpeg(LGPL)

このアプリは、**LGPL(`--enable-version3`、`--enable-gpl` なし)でビルドされた FFmpeg の共有ライブラリ版**を `bin/` に同梱しています。

- ビルド: FFmpeg n8.1.3(`n8.1.3-41-ga8029b6528-20261127`)。BtbN/FFmpeg-Builds の `ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip`
- 配布元: https://github.com/BtbN/FFmpeg-Builds (ビルドの設定とスクリプトも、ここで公開されています)
- ソースコード: FFmpeg のコミット `a8029b6528`(`n8.1.3` タグから 41 コミット後)。https://github.com/FFmpeg/FFmpeg/commit/a8029b6528 。
  BtbN のビルドの設定とスクリプトは https://github.com/BtbN/FFmpeg-Builds にあります(同梱したビルドの日付: 2026-11-27)。
  入手できないときは、作者に連絡いただければ、同じソースを提供します。
- ライセンス文: `licenses/FFmpeg-LGPL-3.0.txt`(LGPL-3.0)と、それが参照する `licenses/GPL-3.0.txt`(`bin/FFMPEG_LICENSE.txt` も同じ LGPL-3.0 の全文です)
- FFmpeg のライブラリ(`avcodec-*.dll` など)は、DLL として別ファイルのまま同梱しています。同じ名前・互換性のある DLL に差し替えて使うこともできます(LGPL の「再リンクの自由」)。
- エンコードには、GPU のエンコーダ(NVENC / AMF / QSV)か、Windows 標準の Media Foundation(h264_mf)を使います。libx264 などの GPL 部品は含まれません。
- アプリの自動更新は `_internal` フォルダを丸ごと置き換えるため、自分で差し替えた DLL は、更新のたびに元に戻ります(差し替え直してください)。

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

## YouTube 取得エンジン(yt-dlp / yt-dlp-ejs)の自動更新について

「YouTube」画面の「取得エンジンを自動で更新」が有効な場合(または「今すぐ更新」を押したとき)、PyPI(`pypi.org` / `files.pythonhosted.org`)から `yt-dlp` と `yt-dlp-ejs` の純粋 Python wheel(`py3-none-any.whl`)を取得し、PyPI の SHA-256 と照合したうえで `%LOCALAPPDATA%\VRChatScreenShare\youtube\yt-dlp-overlay` に展開します。GPL の追加依存(`mutagen` 等)は導入しません。
