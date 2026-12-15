# 12 未解決の問題と、次の作業(最重要)

## 12.1 【最優先】VRChat の AVPro で、1080p の設定(おすすめ・高画質)が、映らない

> v1.5.1: `recommended` の区間を 1.0 秒にした(どのプリセットも 1.0 秒。カスタムでも選べない)。下の H2(区間 0.5 秒)は、起きなくなった。

### 症状(2026-11-29、利用者の VRChat。ワールドのプレイヤー: VizVid / YamaStream / VillaHD)
- プリセット **`recommended`**(1080p・30fps・6000kbps・High・区間 0.5 秒)では、**Cloudflare の HLS も、Pinggy の RTSP も、映らない**。プレイヤーは「映像待機 / 0×0」。
- プリセット **`compat`**(720p・30fps・3000kbps・Main・区間 1.0 秒)にすると、**全部映った**(Cloudflare の HLS・Pinggy の RTSP・TopazChat)。
- TopazChat(720p・約 1.8 Mbps・High)は、`recommended` のときも、映っていた(ただし、あるとき、`Loading failed` も出た)。
- 利用者の要求: 「**Cloudflare だけでいい**。**すべての画質設定で映るように**」→ その後、「設定は、いらないので、隠して」。

### 暫定の対応(いま、入っている)
画質・Pinggy・TopazChat の設定を、画面から、隠し、`compat` に固定した(09)。**配信は、必ず、映る形になる**が、**1080p は、使えない**。

### VRChat のログから、分かったこと(`output_log_*.txt`)
- `Allow untrusted URLs: True`(原因ではない)。
- RTSP(Pinggy): `[AVProVideo] Opening rtspt://…` → 4 秒で `Using playback path: MF-MediaEngine-Hardware (1920x1080@30.00)`(つながった)→ しかし、プレイヤー(VillaHD)は `state=4 texture=0x0`(**映像が 0 枚**)。エラーなし。
- HLS: yt-dlp が、マスターを、子(`main_stream.m3u8`)に、解決(成功)→ `[AVProVideo] Opening https://…/main_stream.m3u8 (offset 0) with API MediaFoundation` → **その後、1 分以上、何も出ない**(再生経路の決定も、エラーも、無い)。
- TopazChat(720p): 3 秒で `Video play / ready / start`。
- AVPro の API は、**MediaFoundation**(`API MediaFoundation`)。

### 配信側の事実(インターネット側から、確認済み)
- 親・子の再生リスト・区間は、200 で返る。ffmpeg でも、RTSP を、読める。`recommended` の映像: H.264 **High**、`avc1.640028`(Level 4.0)、1920x1080、30fps、実測 約 5〜7 Mbps(上限は、平均の 1.5 倍)、IDR は 0.5 秒ごと(強制)、B フレームなし、AQ あり。`compat`: `avc1.4d401f`(Main、Level 3.1)、1280x720、約 1.2〜4.8 Mbps。
- 60fps は、原因ではない(30fps でも、映らなかった)。

### 仮説(**未検証**)
| # | 仮説 | 手がかり |
|---|---|---|
| H1 | 解像度 1080p(または、Level 4.0 / 高いビットレート)が、MF のハードウェア経路で、映像を出せない | RTSP で、0x0 のまま。Topaz の 720p は、映る |
| H2 | 区間 0.5 秒が、MF の HLS に、合わない(`TARGETDURATION:1`・`EXTINF:0.5`) | HLS で、何も出ない。ただし、RTSP でも、失敗しており、全部は、説明できない |
| H3 | High プロファイル(`compat` は Main) | Topaz は、High で、映る(720p)ので、単独では、弱い |
| H4 | ビットレート(6000 vs 3000)・VBR の山(1.5 倍)が、Pinggy・Cloudflare の経路で、届かない | 配信側の取得は、問題なし |
| H5 | NVENC の `-tune hq`・`-spatial-aq 1`・`-temporal-aq 1`・`-rc-lookahead 0` の組み合わせが、ストリームの形を、変えている | Topaz は AQ なし(`video_args`)で、映る |

### 次の作業(切り分けの計画)
**VRChat のログを、判定の基準にする**(実際の VRChat でしか、確かめられない)。1 回に、1 つだけ、変える。利用者に、新しいリンクを、貼ってもらい、ログに、`Using playback path` と、`Video ready`/`texture` の寸法が、出るかを、見る。
1. **D**: 1080p30・6000kbps・**High**・区間 **1.0 秒**(`preset=custom`)→ 映れば、H2(区間)が、原因。
2. **F**: 1080p30・6000kbps・**Main**・区間 0.5 秒 → 映れば、H3。
3. **G**: 720p30・3000kbps・**High**・区間 0.5 秒 → 映らなければ、H2/H3 のどちらか、映れば、H1(解像度)。
4. **E**: 720p30・3000kbps・Main・区間 0.5 秒 → 区間だけの影響。
5. 1080p・**4000kbps・Main・区間 1.0 秒**(H1 の下限を探る)。
6. NVENC を、Topaz と同じ(AQ なし)にして、1080p を試す(H5)。
原因が、分かったら、**`recommended` と `quality` を、映る形に直す**(例: 区間を、1.0 秒に。プロファイルを Main に。AQ を、止める)。その上で、UI の簡素化(09)を、戻すかを、利用者に、聞く。

### 試した、が、信頼できなかった方法
- `tests/tools/mfprobe.ps1`(WinRT の `MediaPlayer` で、HLS を再生)+ `mf_matrix.py`: **`compat` ですら、状態が Paused のまま、サイズ 1920x1080(実際は、1280x720)と出る**など、再現性がなく、VRChat の結果と、合わなかった。**判定には、使えない**。使うなら、まず、この道具が、`compat` で、確実に、再生できる状態に、直す(スクリプトの待ち方・イベントの登録・STA)。別案: Media Foundation の C# の小さな試験機を、作る。
- 利用者の VRChat を、判定に、使うのが、確実(上の計画)。

## 12.2 そのほかの未解決・未確認
| 項目 | 内容 | 重さ |
|---|---|---|
| Pinggy の遅延 | 利用者の観察: 「Cloudflare より、Pinggy の経路のほうが、遅延が大きい」(文面が崩れており、解釈は、推測)。無料のトンネルは、遠いサーバーを通る。**直せない**。Pinggy・Topaz は、隠した | 低 |
| 診断・接続テストの実行中に、リンクを作り直す | `urls` を、開始時に、写すため、古い URL で、404 → 誤診(`server._selftest`/`_diagnose`)。実行の直前に、`urls` を、読み直す | 低 |
| `_stream_procs` に、音の取り込み(proccap)が、無い | 優先度の切り替え・CPU の集計の対象外(起動時は、`spawn_flags()`) | 低 |
| `HlsProxy` にアクセスログが無い | VRChat からの要求が、サーバーに届いたかを、確認できない。**診断のために、(合言葉を伏せた)短い記録を、持つ価値がある**(12.1 の切り分けに、役立つ) | 中 |
| VRChat で、実際に、ワールドを移ったときの動作 | 合成ログと、実ログの形で、試験。実機は、未確認 | 低 |
| 実ゲーム(不正対策ソフト付き)での取り込み | 未実施(アカウントを、守るため) | — |
| 「ゲームを優先」の実効 | 全コアを使い切る負荷で、配信が 0.47 倍に。ふだんの、ゲームでの効果は、未測定 | 低 |
| ピクチャ・イン・ピクチャで、主が動きのない窓 | 重ねられない(9 秒で、自動で外れる) | 低 |
| 同梱 ffmpeg に libx264 が無い | GPU のないPC では、配信できない(`h264_qsv`・`h264_amf` もない場合) | 要確認 |
| `tests/tools/mfprobe.ps1` の信頼性 | 上の通り | 中 |
| 設計書の、`README.md` | 簡素化(画質・Pinggy・Topaz を隠した)の記述が、無い。直す | 低 |

## 12.3 直近の変更の履歴(2026-11-28〜29)
- UI/UX の見直し(agy も参画)、配信中の、ウィンドウ・画面の切り替え、見せたくないウィンドウの自動ブラックアウト、映らないときの自動診断、自動音量。
- 新機能 4 つ: ピクチャ・イン・ピクチャ、リンクの合言葉と作り直し、ゲームを優先、ワールド移動の検知。agy のレビュー(13 件)を、反映。
- VRChat での、実機の確認 → **1080p が、映らない**(12.1)→ 画質・Pinggy・Topaz を、隠し、`compat` に固定。
- 導入済み: `C:\APP\VRChatScreenShare_new`(ハッシュ `198EF864…ECC`)。単体テスト 908 件、実機の試験すべて合格。
