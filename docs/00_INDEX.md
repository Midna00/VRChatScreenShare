# 設計書 目次(VRChat 画面配信)

最終更新: 2026-11-29 / 版: 1.0.0 / 対象: Windows 11、Python 3.12、同梱の ffmpeg・MediaMTX・cloudflared

このフォルダは、プロジェクトの設計書一式。実装(`*.py`、`ui/`)と、テスト(`tests/`)が、一次情報。この設計書は、それを読む人(次の担当者・Antigravity)が、早く全体をつかむための地図。
食い違いがあれば、**コードとテストが正しい**。直したら、この設計書も直す。

| # | 文書 | 内容 |
|---|---|---|
| 01 | [01_OVERVIEW.md](01_OVERVIEW.md) | 目的・要件・制約・やらないこと |
| 02 | [02_ARCHITECTURE.md](02_ARCHITECTURE.md) | 全体構成・データの流れ・プロセスとスレッド |
| 03 | [03_MODULES.md](03_MODULES.md) | ファイルごとの責務と、主なクラス・関数 |
| 04 | [04_API.md](04_API.md) | 画面用の HTTP API(経路・本文・検証・戻り値) |
| 05 | [05_SETTINGS_STATE.md](05_SETTINGS_STATE.md) | 設定の全項目・プリセット・状態(snapshot)の形 |
| 06 | [06_CONCURRENCY.md](06_CONCURRENCY.md) | ロック・スレッド・順序の約束・既知の競合 |
| 07 | [07_FEATURES.md](07_FEATURES.md) | 機能ごとの設計(追従・切り替え・ブラックアウト・診断・PiP・合言葉・優先度・ワールド検知・自動音量) |
| 08 | [08_SECURITY_PRIVACY.md](08_SECURITY_PRIVACY.md) | 守るもの・守り方・限界 |
| 09 | [09_UI.md](09_UI.md) | 画面の構成・制約(CSP・テストの約束)・簡素化の方針 |
| 10 | [10_TESTING.md](10_TESTING.md) | 単体テスト・実機の試験・基準点・実行方法 |
| 11 | [11_BUILD_OPS.md](11_BUILD_OPS.md) | ビルド・署名・導入・通し確認 |
| 12 | [12_OPEN_ISSUES.md](12_OPEN_ISSUES.md) | **未解決の問題と、次の作業(最重要)** |
| — | [HANDOFF_TO_ANTIGRAVITY.md](HANDOFF_TO_ANTIGRAVITY.md) | Antigravity への引き継ぎ書(作業の範囲・規則・完了条件) |
| — | [HANDOFF_TO_CLAUDE.md](HANDOFF_TO_CLAUDE.md) | **Claude への最新引き継ぎ書(v1.2.1 時点の全変更・テスト・残課題)** |
| — | [handoff/TASK.md](handoff/TASK.md) / [handoff/TEST_SPEC.md](handoff/TEST_SPEC.md) | 引き継ぎの作業依頼(T1〜T6)と、テストの契約 |

既存の文書: `README.md`(利用者向けの説明と、実測の記録)、`DESIGN.md`(画面デザインの方針)、`THIRD_PARTY_NOTICES.md`。
