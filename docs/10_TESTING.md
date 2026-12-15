# 10 テスト

## 方針
1. **契約を先に**: 直す前に、失敗するテストを書き、**修正前に失敗することを確認する**(偶然の合格を、疑う)。
2. **実機で確かめる**: 単体テストの合格は、動作の証拠ではない。ウィンドウ・配信・外部公開は、実機の試験で、**実際の映像の画素**・実際の応答で、確かめる。
3. 合格の報告(人・agy)を、信じない。**自分で、再実行する**。
4. 競合は、実機でしか出ないものが、多い。決まった順序の再現(`test_live_switch_races.py`)と、実機の両方。

## 単体テスト(`tests/test_*.py`。908 件、約 150 秒)
```powershell
$env:PYTHONIOENCODING="utf-8"; $env:PYTHONUTF8="1"
python -W ignore -m unittest discover -s tests -t .        # 全部
python -W ignore -m unittest tests.test_pip tests.test_link_token   # 一部
```
| 領域 | ファイル |
|---|---|
| 配信の本体・公開 | `test_engine.py`(147)、`test_server.py`、`test_server3.py`、`test_main.py`、`test_safety.py` |
| 追従・切り替え | `test_follow.py`、`test_live_window.py`、`test_live_monitor.py`、`test_live_switch_races.py`、`test_idle_window.py` |
| 見せたくないウィンドウ・診断 | `test_blackout.py`、`test_diagnose.py`、`test_review_fixes.py`(agy のレビューの指摘の再現) |
| 新機能 | `test_pip.py`、`test_link_token.py`、`test_priority.py`、`test_vrcworld.py`、`test_autolevel.py` |
| 公開 | `test_pinggy.py`、`test_pinggy_adversarial.py`、`test_pinggy_agy.py`、`test_topaz.py` |
| そのほか | `test_obs_features.py`、`test_profiles.py`、`test_speedtest.py`、`test_updater.py`、`test_ui.py`、`test_ux_agy.py`(UX の契約)、`test_final*_agy.py` |

### 注意すべきテスト
- `test_safety.py`: ソースに、禁止の API(`OpenProcess` ほか)が、無いこと。**新機能で、最初に、疑う**。
- `test_obs_features.py` には、`engine.py` の**ソース文字列**を検査するものがある(例: `_watch` の条件)。その行を、書き換えたら、テストも、直す。
- `test_ui.py`・`test_ux_agy.py`: HTML・JS の、静的な検査(ID・順序・文言)。
- 偽物(`FakeCapture`・`make_streamer`)を使う。`WindowCapture` を、プロセスなしで試すには、`object.__new__` で、属性だけ、与える(`test_pip.py` の `real_capture`)。

## 実機の試験(`tests/*_real.py`。ウィンドウ・ffmpeg・ネットワークを使う)
```powershell
python tests/follow_real.py [scene...]    # 全 73 項目。scene: single nofollow follow_basic priority no_window idle_image resize minimize live_switch live_monitor live_switch_start pip pip_nofollow
python tests/blackout_real.py             # 24 項目
python tests/diag_real.py                 # 9 項目
python tests/obs_real.py                  # 18 項目
python tests/link_real.py [tunnel]        # 21 項目(tunnel つきで 25。外部リンク経由。インターネットが要る)
```
- 補助: `tests/_tkwin.py`(動きのない色つきの窓)、`tests/_tkanim.py`(動く窓)。映像は、RTSP/HLS から、**エンコード後**を録って、画素(格子の升目の色)を見る。
- そのほか: `e2e_real.py`、`soak_real.py`(長時間)、`latency_*.py`、`pinggy_real.py`、`topaz_real.py`、`mixer_real.py`、`handle_census.py`(他プロセスへのハンドルが、0 であること)。
- **注意**: 実機の試験は、ポート(8554・8888・8889)を使う。**使用中のアプリがあると、衝突する**。実行前に、アプリを止める。

## 補助の道具(`tests/tools/`)
- `smoke_exe.py <exe>`: **導入した exe** の通し確認(合言葉・作り直し・低い優先度・ワールド・PiP の拒否)。一時のデータ領域で動く。
- `mfprobe.ps1 -Url <URL>`: Windows の MediaFoundation(WinRT の MediaPlayer)で、URL を、再生してみる。**VRChat の AVPro の土台に近いが、同じではない。結果は、信頼しきれない**(12 の記録)。
- `mf_hold.py` / `mf_matrix.py`: 画質の組み合わせごとに、別のポートに配信を立てて、`mfprobe.ps1` に、かける。
- `prio_real.py`: 低い優先度の実測(CPU を使い切る負荷の下での、配信の速さ)。

## agy(Antigravity)によるクロスレビュー
隔離したコピー(スクラッチ)に、対象のファイルを、置き、`TASK.md`(観点・時間・出力の形)を、書き、`agy -p ... --model "Gemini 4 Neon (High)" --mode accept-edits --sandbox --output-format json --print-timeout 10m` で、`REVIEW.md` を、書かせる。**実行前に、全ファイルのハッシュを記録**し、後で、`sha256sum -c` で、**REVIEW.md 以外が、変わっていない**ことを、確かめる。指摘は、Claude が、判定し、再現のテストを、書いてから、直す。
