# 07 機能の設計

各機能の、**狙い・仕組み・決めたこと(理由)・限界・試験**。数値は、この PC(Windows 11・RTX 4070 SUPER・16 スレッド)での実測。

## 7.1 ウィンドウ配信と自動追従(`follow.py` + `Streamer._follow_*`)
- **狙い**: ゲームのウィンドウが、閉じて開き直されても、配信が、続く。
- **仕組み**: `Follower` が、0.7 秒ごとの、ウィンドウの一覧から、ルール(`window_rules`。exe・タイトル・クラスの一致。先に書いたものが優先)で、映すウィンドウを決める。`("keep" | "switch" | "idle", window)` を返す純粋な判断。`Streamer` が、`WindowCapture.retarget` で、取り替える。
- **決めたこと**: 切り替えは、すぐに、しない(`SWITCH_SEC`。ちらつき防止)。見えなくなってから `IDLE_SEC` で、待機の画像。最小化・小さすぎる窓(16px 未満)は、取り込めない。同じウィンドウの取り込みが、続けて止まる(`_follow_restart`)なら、そのウィンドウは、取り込めないとみなす。
- **枠は固定**: 最初のウィンドウの大きさで決めた枠(`canvas`)に、`scale + pad` で収める(縦横比を保つ)。
- **縮小は GPU で**: ウィンドウは、`gfxcapture` の `width`・`height`・`scale_mode=bicubic` で、枠に収める大きさまで GPU で縮める(`WindowCapture._gfx_graph`・`gpu_fit_size`)。半分より小さくする分は、CPU(`scale`)で仕上げる(GPU の bicubic は、それ以上縮めると、細かい文字がちらつく)。1 枚も出さずに止まったら、その取り込みの間は、元の方式(取り込んだ大きさのまま、CPU で縮める)に戻す(`_gpu_scale_failed`)。画面も、縮めるときは、`gfxcapture` の `hmonitor`(画面の識別子)で取り込み、同じように GPU で縮める(`WindowCapture._screen_hmonitor`)。識別子は、`monitor_handle` が DXGI で、`ddagrab` と同じ GPU・同じ番号の出力から読み、大きさが `ddagrab` で測ったものと同じときだけ使う(2 つ目の GPU にも画面があるときは、プロセスごとに GPU の順が違うことがあるので、使わない)。次のときは、元の方式(`ddagrab` で取り込み、CPU で縮める)のまま: 縮めないとき、Windows 10(画面全体に黄色い枠が出て、消せない)、テストなどで `screen_lookup` がないとき。始まらない・5 秒たっても最初のフレームが来ないときも、元の方式に戻す(`_poke`・`_gpu_scale_failed`)。`ddagrab` のまま GPU で縮める道は、ない(同梱の ffmpeg では、`scale_d3d11` が出力を作れず(0x80070057)、Vulkan・OpenCL へも渡せない。実測)。画面を直接映す経路(`live_switch` がオフ)は、`ddagrab` のまま(`gfxcapture` は、画面が止まるとフレームを出さず、本体の ffmpeg が止まるため)。実機の確認は `tests/gpu_scale_check.py`(ウィンドウと画面)。実測(RTX 4070 SUPER・2560×1440・60fps。取り込みの ffmpeg の CPU、利用者 + システム、元と GPU を交互に 3 回ずつの真ん中): 画面 8.1 → 4.2 ms/枚(コアの 47% → 24%)、ウィンドウ(2400×1300)11.7 → 5.6 ms/枚(66% → 32%)。PC の使い方で、1 回ごとの数は大きく揺れる。画質: 色の帯の明るさは同じ(差 0.05 未満)、画面の映像の差は SSIM 0.996。GPU の bicubic は少しやわらかく、ウィンドウの細い文字は、やや薄くなる(SSIM 0.91。差の多くは、1 ピクセルの縞の模様のずれ)。
- **止まった画面**: `gfxcapture` は、中身が変わらないと、フレームを出さない。`_poke`(RedrawWindow)→ 1.2 秒後に `_first_picture`(PrintWindow で 1 枚)。守られているゲーム(`ANTICHEAT_PROTECTED`)には、どちらも送らない。
- **試験**: `tests/test_follow.py`、実機 `tests/follow_real.py` の `single` `nofollow` `follow_basic` `priority` `no_window` `idle_image` `resize` `minimize`(全 73 項目)。

## 7.2 配信中の切り替え(`switch_window` / `switch_monitor`、`/api/window`)
- 配信中に、ウィンドウ・画面を、選び直す。選んだウィンドウは、**固定(pin)**され、優先順位のルールより、優先される。閉じて、猶予(`PIN_GRACE_SEC`)を過ぎたら、固定を外す。同じプログラムか(`_same_program`)で、別のアプリが、同じ hwnd を使い始めたものを、取り違えない(プログラム名が空の、作りたての窓は、許す)。
- 画面への切り替えは、`retarget_monitor`(`ddagrab`)。画面の構成が変わって、取り込みが止まったら、つなぎ直し、続けて止まるなら、待機の画像にして、知らせる(`_monitor_watch`)。
- **ロールバック**: 取り替えに失敗したら、元に戻す(`_rollback_capture`)。取り替えの確認は、`_verify_capturing`(1.2 秒)。
- 「配信中に、ウィンドウにも切り替える」(`live_switch`): 画面配信でも、WindowCapture の経路にする。CPU の増加は、実測で、小さい。

## 7.3 見せたくないウィンドウの自動ブラックアウト(`_blackout_loop`)
- **狙い**: パスワード管理・メール等が、映りそうな瞬間に、映像を、待機の画像に、切り替える。
- **仕組み**: 0.15 秒ごとに、ウィンドウの一覧(`relaxed`)を、ルール(exe・タイトルの一致。`follow.matches_loose`。見えない文字・空白をそろえる)と照らす。一致したら、`_do_hide(auto=True)`。消えて `BLACKOUT_CLEAR_SEC` たったら、`_do_unhide`。画面配信では、**画面のどこかに、一致するウィンドウが、あれば隠す**。
- **戻す前に、もう一度、確認する**(`_blackout_hit_now`)。確認の間に、「隠す」が重なったら、隠したまま(`_hide_epoch`)。手動で隠したものは、自動では、戻さない。
- **PiP**: 重ねている窓も、対象(`targets` に含める)。隠すとき、PiP を外す。
- **私的情報**: ルールのラベルは、タイトルを含まない一般名に丸める(`_rule_label`)。ログ・状態に、タイトルを出さない。
- **実測**: 赤い窓を開いたとき、配信の映像(エンコード後)を、1 フレームずつ数えて、漏れは 0〜1 フレーム(0.03 秒)。ブラックアウトなしでは、3.8 秒。
- **試験**: `tests/test_blackout.py`、`tests/test_review_fixes.py`、実機 `tests/blackout_real.py`(24 項目)。

## 7.4 映らないときの自動診断(`diagnose.py` + `server._diagnose`)
- 事実の収集(設定・状態・警告・ポート・公開の状態)→ `analyze(facts)` が、**重い順の原因の候補と、直し方**を返す(純粋な関数)。実際の映像の確認: MediaMTX の再生リスト(マスターから、子をたどる)が進むか(`probe_playlist(wait=5.0)`)、映像が真っ黒か(`probe_luma`)。接続テスト(`selftest`)も、足す。
- 結果は、`state.diagnosis`。停止・再実行では、世代(`_diag_id`)で、古い結果を捨てる。**外には、何も送らない**。
- 試験: `tests/test_diagnose.py`、実機 `tests/diag_real.py`(9 項目)。

## 7.5 ピクチャ・イン・ピクチャ(PiP)
- **狙い**: 2 つ目のウィンドウを、映像の隅に、小さく重ねる。
- **仕組み**: 取り込みの ffmpeg の filter で、`gfxcapture`(主)と `gfxcapture`(重ねる窓。カーソルなし)を、`overlay` で合成する(`capture_args`)。重ねる窓は、`scale` と白い細い枠(`drawbox`)。位置・大きさは、`pip_geometry`(枠の幅の 10〜50%、縦横比を保つ、枠の半分を超えない、余白は幅の 2%、偶数)。画面を主にしたときは、`ddagrab` の上に重ねる。
- **決めたこと**: 取り込みを作り直す(1〜2 秒)。音は、入れない。見せたくないウィンドウは、重ねられない。主と同じ窓は、重ねられない。主が、重ねている窓になったら、PiP を外す(`retarget`)。隠すときも、外す。
- **動きのない窓**: `overlay` は、両方の入力の最初のフレームが、要る。動きのない窓は、フレームを出さないので、**1.5 秒後に、1 度だけ、窓の幅を 1 ピクセル広げて、戻す**(`_nudge_window`。最大化・最小化には、しない)。それでも、取り込みが 9 秒、始まらなければ、PiP を外す(`_pip_watch`)。**主の窓が、動きのない窓のときは、重ねられない**(制約)。
- **試験**: `tests/test_pip.py`、実機 `tests/follow_real.py` の `pip`/`pip_nofollow`(各 11 項目。映像の画素で、位置を確かめる)。

## 7.6 視聴リンクの合言葉と作り直し
- **狙い**: リンクが、広まったときに、**古いリンクを、すぐ、使えなくする**。
- **仕組み**: `HlsProxy` が、`/<合言葉>/live/...` だけを、通す。最初の区切りを、`hmac.compare_digest` で比べ、一致しなければ、404(上流には、届かない)。合言葉は、配信ごとに、`secrets.token_urlsafe(12)`。`rotate_link` が、新しい合言葉に替え、`urls` と、Cloudflare の公開の URL を、作り直し、`warnings["url_changed"]` を出す。外部公開の名前(`…trycloudflare.com`)は、変わらない。
- **画面**: 「リンクを作り直す」は、2 回押したときだけ(古いリンクで見ている人が、見られなくなるため)。新しいリンクは、自動でコピー。
- **範囲外**: Pinggy・TopazChat は、別のしくみで、合言葉の対象外。
- **試験**: `tests/test_link_token.py`、実機 `tests/link_real.py`(外部リンク経由でも、古いリンクが 404)。

## 7.7 ゲームを優先する(低い優先度)
- 配信用のプロセス(ffmpeg・MediaMTX・cloudflared・取り込み)を、`BELOW_NORMAL_PRIORITY_CLASS` で起動し、配信中でも、`SetPriorityClass` で、切り替える(自分の子の `Popen._handle` だけ。**`OpenProcess` は、禁止**)。`_LOW_PRIORITY` は、`_start` の**最初の**プロセスを起動する前に、決める。
- 配信の CPU の割合: `GetProcessTimes` の差分(2 秒以上あけて測る)。
- **実測**: 全部の CPU を使い切る負荷の下で、オフ 1.00 倍 → オン 約 0.47 倍(配信がカクつく)。負荷側は 約 7% 速い。**初期値はオフ**。

## 7.8 VRChat のワールド移動の検知(`vrcworld.py`)
- VRChat のログ(`%USERPROFILE%\AppData\LocalLow\VRChat\VRChat\output_log_*.txt`)の末尾を、1 秒ごとに読み、`[Behaviour] Entering Room:` の行を数える。**名前は、読み取らない**。始めた時点までの行は、数えない。書きかけの行は、次に回す。ログの切り詰め・回転(新しいログ)に追従。始めたときに、すでにあったログが、あとから、一番新しくなっても、過去として扱う(`_known`)。一時的に読めなくても、読み位置を、残す。
- 画面: チップ(180 秒)と、トースト。「リンクを自動でコピー」(初期値はオフ)。
- **未確認**: VRChat で、実際に、ワールドを移ったときの動作(合成ログと、実ログの形で、試験)。

## 7.9 自動音量(`audio_level`)
- ffmpeg の `dynaudnorm`(`LEVELER`。`t=0.003`。0.01 では、効かなかった)。小さな音を持ち上げ、大きな音を、抑える。`audio_compress` と併用できる。試験: `tests/test_autolevel.py`(実際の音で、大小の差が縮まる)。

## 7.10 隠れたブラウザも描き続ける(`browserpolicy.py` + `Streamer._browser_policy_tick`)
- 配信の見張り(`_watch_loop`)で、映している窓と重ねている窓のプログラム名を、窓ごとに 1 回調べる。Chrome・Edge・Brave なら、裏で `BrowserPolicy.ensure` を呼ぶ(Windows の確認を待つ間も、配信は止めない)。
- 断られたら、その配信の間は、もう聞かない(次の配信で、もう一度聞く)。設定 `browser_keep_drawing`(`POST /api/browser-draw`。配信中も変えられる)でやめられる。
- 閉じるときに `main.restore_browser_policy` で戻す(更新のための終了では、戻さない)。起動のときに `tidy` で、戻し終えた控えを片付ける。
- 閉じた直後に起動し直すと、古い方の「元に戻す」確認に、あとから「はい」が押されることがある。古い方は、戻した鍵の分だけ控えから消す(新しい方が足した分は、残す)。新しい方は、配信の見張りで 15 秒ごとに、入れたブラウザの設定が残っているかを読み(`BrowserPolicy.applied`)、戻っていたら、ブラウザごとに 1 度だけ入れ直す(`Streamer._recheck_browser_policy`)。
- 試験: `tests/test_browserpolicy.py`(仮のレジストリ)。実機の確認(確認の画面・ブラウザが実際に描き続けるか)は、手で行う。

## 7.11 リンクが出ないときは TopazChat で(`Streamer._topaz_fallback_tick`)
- 外部公開(Cloudflare)のリンクが `TOPAZ_FALLBACK_SEC`(45 秒)出ないままなら、代わりに TopazChat(720p・約 2 Mbps)へも送り、そのリンク(`rtspt://topaz.chat/live/<キー>`)を、主のリンクとして画面に出す(`mainLink` の `topaz`)。設定(`topaz`)は変えない。
- キーは、設定の `topaz_key` があれば、それを使う。なければ、この配信だけの使い捨て(`vrcss` + 16 桁)。キーを知っている人は、誰でも見られる。
- あとで Cloudflare のリンクが出たら、主のリンクは、そちらに戻る。TopazChat は、配信を止めるまで送り続ける(そのリンクを貼った人が、見られなくならないように)。
- 実機の背景(2026-12): Cloudflare の一時公開の名前が、権威 DNS に何分も載らなかった(窓口は 530 / 1016)。名前が 28 秒載らなければ、すぐ作り直す(`_publish_tunnel`。`CF_NAME_MISSING`)。

## 7.12 そのほか(既存)
音楽モード(曲名・波形・歌詞。`MediaWatcher`・`LyricsFeed`)、アプリごとの音(`MixFeeder`・`proccap.exe`)、録画・リプレイバッファ、ホットキー、待機の画像、設定セット、回線テスト(`speedtest.py`)、接続テスト(`selftest.py`)、部品の自動更新(`updater.py`)。仕様は、`README.md`。
