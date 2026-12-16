# 08 セキュリティとプライバシー

詳細な記録(実測つき)は、`README.md` の「セキュリティ」。ここは、**守る約束の一覧**。

## 守るもの
1. **操作用の画面(API)**: 127.0.0.1 のみ。起動ごとに変わるトークン。Host / Origin / Content-Type の検証。64 KB の上限。
2. **配信の入口**: 配信(publish)は、この PC からだけ、かつ、配信のたびに作る、ランダムなパスワード(`publish_pass`)が要る(Pinggy 経由の接続は、「この PC から」に見えるため、パスワードが、必須)。
3. **視聴リンク**: ランダムな合言葉(7.6)。広まったら、作り直せる。**限界(M2)**: LAN 共有を有効にした場合の LAN RTSP(`rtspt://<LAN-IP>:<port>/live`)には合言葉が付かない(同じ LAN 内からのみ接続可。UI にも明示)。
4. **見せたくないもの**: ブラックアウト(7.3)。ルールの、タイトルを、ログ・状態に出さない。**限界(M1)**: 0.08 秒間隔のポーリング監視のため、ウィンドウ切替直後のごくわずかなフレーム(~0.1 秒)は映る可能性がある。UWP アプリはプロセス名が `ApplicationFrameHost.exe` になるためタイトル一致ルールを併用する。
5. **スマホカメラ(QR)**: 視聴リンクとは別の独立トークンを使い、QR コードは UI 上で既定非表示(表示ボタンから 60 秒または接続完了で自動非表示)。`/frame`・`/stop` ともに端末 ID(`cid`)を必須とし、最初に接続した 1 台へ固定する。別端末の送信は正規端末のレート枠を消費させず即 `403` で拒否し、ブラックアウト中も固定を維持する。
6. **ワールド名・合言葉・鍵**: ワールドの名前は、読まない・記録しない。合言葉は、ログに出さない(`/api/state` の `urls` だけ。画面は、トークンで、守られた、この PC 内)。Pinggy の鍵は、このアプリに、固定。配信キー(Topaz)は、ログに出ない。

## ゲームの不正対策ソフトとの共存(Vanguard・EAC 等)
- **注入・フック・メモリの読み書き・入力の偽装をしない**。`tests/test_safety.py` が、ソースに、`OpenProcess` `ReadProcessMemory` `WriteProcessMemory` `CreateRemoteThread` `SetWindowsHookEx` `SendInput` `PROCESS_VM_` `GetProcessById` ほかが、無いことを、**常に検査する**(コメント以外)。新しい機能で、プロセスの情報が要るときは、`process_exe_map`(プロセスの一覧)か、**自分が起動した子の `Popen` のハンドル**だけを使う。
- 取り込みは、Windows 標準の機能(`gfxcapture`・`ddagrab`・WASAPI のプロセス別ループバック)。守られている主なゲーム(`ANTICHEAT_PROTECTED`: VRChat・League of Legends・VALORANT など)には、**再描画の要求も、PrintWindow も、1 ピクセルの窓の変更(PiP の nudge)も、送らない**。
- 実測: 動作中に、他のプロセスへの `OpenProcess` は 0 回(`tests/handle_census.py`)。
- **未確認**: 実ゲームを起動しての試験は、していない(アカウントを守るため)。

## 外への通信(これだけ)
Cloudflare(公開・回線テスト約 60 MB)/ Pinggy(任意)/ TopazChat(任意)/ lrclib.net(歌詞。曲名・アーティスト・アルバム・長さ。見つからないときは、曲名だけでも検索)/ GitHub(アプリ本体と部品の更新の確認とダウンロード。アプリ名だけの User-Agent。設定「更新を、自動で確認する」をオフにすると、起動時には問い合わせない)/ YouTube(`youtube.com`・`googlevideo.com`: 動画形式の取得と HLS プレイリストの先頭応答確認のみ。匿名アクセスで、Cookie やブラウザーセッションは使わない)/ PyPI(`pypi.org`・`files.pythonhosted.org`: `yt-dlp`・`yt-dlp-ejs` の更新確認と取得。「取得エンジンを自動で更新」をオフにすると、自動では問い合わせない)。利用状況の送信・広告・アカウントは、無い。

## YouTube HD リンクの取得と外部コードの扱い(`youtube.py`)
- **Cookie・セッション不使用**: ブラウザーの Cookie(`cookiesfrombrowser`)・Cookie ファイル・保存済みセッションは一切使わず、匿名で形式を取得する。URL はログやエラーメッセージに出す前に伏せる(`safe()`)。履歴(`history.json`)には期限付きの `googlevideo.com` URL を書かない。
- **外部から取得したコードの実行**: `update_engine` は PyPI から `yt-dlp` と `yt-dlp-ejs` の `py3-none-any.whl` だけを取得し、PyPI が返す SHA-256 と一致し、zip-slip がなく、対象パッケージが含まれることを確認してから `%LOCALAPPDATA%\VRChatScreenShare\youtube\yt-dlp-overlay` に展開する(検証失敗時は既存の overlay を維持する)。展開したコードを含む YouTube 解析処理は本体サーバーと分離した子プロセス(`--yt-worker`)で実行し、JS 署名解析には同梱の `bin/node.exe` のみを使用する。

## アプリ本体の自動更新(`app_updater.py`)
取得先は公式 GitHub Releases のみ(HTTPS・許可ホストへのリダイレクトのみ)。ZIP の SHA-256 照合に加え、配布物全体(`_internal` の DLL・`.pyd`・同梱 exe・スクリプト・UI 含む)を覆う署名済みカタログ(`VRChatScreenShare.cat`)を `Test-FileCatalog` で検証し、許可済み証明書 Thumbprint との一致およびカタログ内 `release_manifest.json` のバージョン一致(巻き戻し攻撃防止)を確認してから適用する。適用前に旧版を退避し、コピー失敗時は自動ロールバックする。差し替え後は新しい版の起動を最大 60 秒待ち(新しい版が `update_ok.flag` を書く)、起動しなければ新しい版を止めて元の版に戻し、次の起動時に画面で知らせる。成功時は元の版を `%LOCALAPPDATA%\VRChatScreenShare\previous_version` に 1 世代だけ残す。

## 部品の自動更新(`updater.py`)
取得先は、公式のリリースだけ(HTTPS・許可したホストへのリダイレクトだけ)。SHA-256 を照合(示されないものは、使わない)。cloudflared は、署名も確認。別の場所に展開して、動作確認(MediaMTX は実際に起動、FFmpeg は、機能と符号化の試験)に、通ったものだけを、次の配信から使う。同梱の部品は、書き換えない。配信中は、置き換えない。**限界**: MediaMTX と FFmpeg は、配布元の署名が無く、リリースの乗っ取りは、検出できない(オフにできる)。

## 変更するときの禁止
- 他のプロセスのハンドルを、開かない。
- 画面の API に、トークンなしで、アクセスできる経路を、足さない。
- ワールド名・タイトル・合言葉・鍵を、ログ・状態・エラー文に出さない。
- GitHub の第三者のコード(スキル・プラグイン・スクリプト)を、取り込まない。

## PC では鳴らさない(VRChat の中で聞く)

- 共有しているアプリだけ、Windows のアプリごとの出力先(「音量ミキサー」と同じ、非公開の AudioPolicyConfig)を変え、移した先の出力機器をミュートする。外部には何も送らない。
- VRChat の出力先・音量・プロセスには触れない(どの機器で鳴っているかを、音のセッションの一覧で見るだけ)。ほかのプロセスは開かない(`tests/test_safety.py` の禁止 API なし)。
- ヘッドホン・VR ヘッドセットらしい機器と、ふだん使う既定の機器は、自動では選ばない。

## 隠れたブラウザも描き続ける(`browserpolicy.py`)

- ブラウザの管理用の設定 `WindowOcclusionEnabled=0` を、映しているブラウザ(Chrome・Edge・Brave)の分だけ、今のユーザー(`HKU\<SID>`、つまり HKCU)に書く。この PC のほかのユーザーと、HKLM には書かない。
- 書く場所(`Software\Policies`)は、利用者には読むことしかできない。Windows の確認(UAC)で、`System32` の `cmd.exe` から `reg.exe` を動かす。引数は、コードの中の定数(鍵の名前・数・SID の形の文字)だけで作る。`System32` の場所は、環境変数ではなく `GetSystemDirectoryW` で求める(`paths.system32`)。
- 書いたあと、同じ確認のなかで `gpupdate /target:computer /force /wait:0` を動かす(ブラウザは、グループポリシーの知らせか、定期の読み直しまで、書き換えを読まないため)。
- 書く前に、元の状態(鍵があったか・親の鍵があったか・元の値)を `browser_policy.json` に残す。閉じるとき(更新のときを除く)に元に戻し、作った鍵は、空なら消す。壊れた控えは、「値を消す・鍵は残す」の側に倒して読む。
- 確認の答えを待っている間に閉じたときは、控えを消さない(次に閉じるときに戻す)。閉じるときは、答えを 90 秒まで待つ。
- 外部には、何も送らない。ほかのプロセスは開かない。
- 残る心配: 管理者の権限でブラウザの管理用の設定を書くのは、ブラウザを乗っ取るソフトと同じ手口のため、ウイルス対策ソフトに疑われることがある(書くのは 1 つの値だけで、閉じると戻す)。
