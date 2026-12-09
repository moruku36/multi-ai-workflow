# 更新履歴

[English](CHANGELOG.md) | [日本語](CHANGELOG.ja.md)

## 2026-12-09

- `configs/openwebui-local-memory-0.11.4/backup_db.py`: コピー閉鎖前にjournal modeをDELETEへ切り替えることで、書き込み可能な`-shm`なしでも読み取り専用検証が通るようWALバックアップ検証を修正。
- `backup_db.py`: linkを利用した排他的配置により、バックアップ中の出力先競合出現に対する上書き防止を強化。
- `confirmed-memory-tool`: 非同期イベント生成をコルーチン実行時へ移し、Python 3.9〜3.13で`tools/check_quality.py`が決定論的にPASSするよう修正。
- `tools/check_review_inventory_ci.py`: docs更新に伴うピンハッシュ不整合を修正し、`tools/check_review_snapshot_ci.py`の`HELPER_SHA`を更新。
- `tools/_central_review_hub_support.py`: `preflight`で`APP_ID`の妥当性を検証し、未設定・不正時に予約前にfail-closedに停止するよう強化。
- READMEの探索対象説明を実装（cutoff後に作成されたPR）と整合させ、運用手順書内のHUB-R5対応状況を更新。

## 2026-11-30

- 中央ハブのlauncherを#71で検証したengineへ切替え、重複実装を削除。全ゲートは無効のまま。
- 実運用で必ず停止する条件を修正：OIDCの不変ID subject、`x5c`の無いJWKS鍵、baseが古いPR 1件による全体停止。
- 契約モジュール、shadow集約gate（P1）、無料の対象台帳・保護監査（P2の一部）、オフラインCIを追加。webhookと修正handoffは未実装。
- セキュリティ側の実行providerをOpenAI `gpt-6.1-terra`へ変更し、PRごとの実装者申告と独立レビュアー1社以上の判定を追加。
- OpenAI Codexの事後レビューを受け、再開前の自動レビューを強化：同一リポジトリのPRのみ、UTC 1日最大6予約、予約の完全な確認と読直し、control pathの拒否、provider応答の再構築、事前サイズ確認、強制終了できるlane worker。限界は手順書に記載し、liveでの受入はない。gateとhubの未解決の指摘を記録。
- 自動レビューの上限を、UTC 1日あたり6予約から30予約へ変更（所有者の決定）。
- 自動レビューの起動を`pull_request_target`から、認証情報を持たない通知とmain上の`workflow_run` controllerへ変更。届いた実行ごとにPRへ`dual-review-run`を表示し、Draftとbotはレビューしない。provider呼出しのない試運転で、イベントの到達、スイッチoff、予約前の拒否を観測。
- 複数ファイルのレビューが8回の呼出し内で終わるようにした：固定版CLIの分け方の質問にrelayが答える。実CLIと偽の応答で実測し、providerは呼んでいない。
- 署名済みone-shot envelopeをログから除き、フラグのない署名つき依頼が定期実行になるのを防ぎ、`dual-review-run`から実行ログへリンクした。
- shadow gateの証拠をworkflow・結論・identityへ結び付けた（#86）：`success`を出さず、GitHub ActionsのCIは常に人の確認とし、専用CI AppのCheckもpolicyがcommitの証明を宣言しない限り人の確認とし、実装者labelはheadごととし、workflowはtoken actionが出すinstallation IDを受け渡さない。IDは伏せ字用のsecretとしてだけ渡す。受け入れた制限が1件残る（HUB-R3A）。hubとgateはoffのまま。
- READMEの構成図を、稼働状況、PR 1件の流れ、コードと鍵の行き先の3枚に置き換え、自動レビューの稼働状況を更新した。
- [運用手順と検証記録](docs/review-operations.ja.md)を追加。有料呼出し・GitHubへの書込み・有効化・merge・保護設定変更なし。

## 2026-11-08

- 日英 README を大枠の役割分担・論理構成・参照先へ整理。
- 公開済みのプロジェクト記録だけに基づき、日英 Mermaid 原本と日付付きの構成説明を更新。内部の稼働状況、定期設定、試験結果、アカウント情報、セキュリティ設定の新規掲載なし。
- 旧概要全文と旧図の原本を固定 commit で辿れるアーカイブ索引を追加。既存の日付付き文書と過去画像は維持し、過去の詳細を新しいスナップショットへ重ねて転載しない。
- 文書のみ。実行構成・権限・認証・定期設定・送信上限・デプロイの変更、実機・モデルの追加試験なし。

## 2026-11-02（Asia/Tokyo）

- 日英READMEの「現在の構成」を2026-11-02の状態へ更新し、Mermaid図も合わせた：Muse（フワッチ）を指令・設計・レビュー・メディア担当として明記。ホームラボにMac mini（M4、2026-11-01到着）とOpenClawゲートウェイ、読み取り専用で開始するラボ運用エージェント「クロッチ」（日常の窓口はLINE、ラボ通知はDiscord）。OCIクラウド開発環境midorunでClaude Codeが稼働し、開発の軸はクラウド環境とホームラボのどちらもClaude Code（CLI）に決定。Antigravityは本人の端末の公式クライアントのみ（OCI／OpenClawへは入れない）。ドッチーはホームラボ構築・運用の主担当。フワッチのラウンジ状況シェアは2026-11-01から2時間ごと。
- 全体構成図（ネットワークトポロジ）のフルサイズPNGを2026-11-02の状態へ更新（[英](assets/network-topology-2026-11-02.png)／[日](assets/network-topology-2026-11-02.ja.png)、Mermaidソースは `tools/architecture/`）：Ghost in the Log のアプリノードを削除（全体構成とは無関係な単一アプリのため。Neon Postgres ノードも併せて削除）。midorun（OCI）を図の中の明示ノードとして追加。クロッチを3番目の常駐エージェントとして追加し、ホームラボ（Mac mini と Intel NUC）の統括と、Vercel上のアプリケーションの保守・運用を担当として記載。2026-10-30のPNGは旧スナップショットとして残置。
- **本リポジトリの変更は文書のみ。上記の判断と環境変更は2026-11-01〜02にリポジトリ外で実施されたもの。**

## 2026-10-16（Asia/Tokyo）

- 日英の[Daybreakと認可されたOSSセキュリティレビュー](docs/daybreak-authorized-oss-security-review.ja.md)を追加：OpenAI公開文書に基づくDaybreak Blue/Red、APIガイド記載のモデル、出典間の名称の違い（未解決）、認可されたOSSレビューの運用手順案。
- **文書のみ。アクセスは保有も主張もせず、Daybreakのリクエスト、スキャン、認証情報、モデル、権限、実行環境の変更はありません。** 定常のモデル選択とMiMoレビュー標準は変更しません。

## v2026.10.15-r2 — 2026-10-15（Asia/Tokyo）

- コード・検証・資料／設計書レビューの**今後の標準**をMiMo-V2.6-Pro APIに変更。Flashは軽量レビューの任意検証候補。
- RunPodはGPU・モデル起動などの技術検証専用とし、Qwen/RunPodによる定常レビュー計画を置き換え。
- 重大指摘の独立確認、機密性・費用・レビュー品質の事前評価を必須とする。文書のみ、実行・課金・設定変更なし。

## 2026-10-15（Asia/Tokyo）

- [日付付き運用判断](docs/operating-decisions-2026-10-15.ja.md)を追加。本人選択のGPT/Solで難題が停滞した場合の、Claude Opus 5.5 Mediumへの限定的な最終エスカレーション1回。本人の運用判断であり、Opusが客観的に最良／Solより常に優れるという主張ではない。
- 日英README、役割表、routing guide、handoffテンプレートへ規則を追加（証拠保存、残量・費用確認、指定とruntime観測の分離、承認、現在revisionのレビュー、通常モデルへの復帰）。
- 2026-10-13時点の「Phase 2はmock/offlineのみ」「Codexが最終エスカレーション」を日付付きsnapshotと明記。過去記録は保持。
- OpusによるRunPod Phase 2接続合格は**本人報告**。独立ログ、Pod終了、課金停止は未確認。A100レビュー品質・自動運用は未受入。Mattermostは難題の例示のみ。
- **文書のみ。GPU、モデル、TLS、権限、runtimeの変更なし。**

## 2026-10-14（Asia/Tokyo）

- Gemini 4 Argonの条件付き統合方針を追加。Antigravityで実利用と品質を確認した後、PoC・モックから通常実装・テスト・小規模修正へ担当拡大を検討。
- Claudeの難しい実装、GPT-6/Codexの設計・限定PRレビュー、DottieのPM、Qwenの専門調査と将来レビュー候補（未受入）を維持。
- README・ルーティングを日英で更新し、[導入手順と構成図](docs/gemini-4-argon-rollout.ja.md)を追加。**文書のみ。実行環境の設定変更なし。**

## 2026-10-13（Asia/Tokyo）

### 追加

- Codex Review / PR Review Pipelineの詳細、構成図、担当分離、再現可能な品質ゲート、修正ループ、リスク別マージ方針。
- PRレビュー証拠のhandoff、日英PRテンプレート、repo固有のCodexレビュー規則。
- 日付付きの運用判断記録。

### 更新

- 日英README、チーム役割、routing guide、handoff、repo保守手順を新しいレビュー手順へ統合。
- Codexに範囲限定PRレビューを追加。Codex実装時は別providerを選択。Qwenの未受入状態と通常OpenAI Medium 2択を維持。

### 状態

文書・テンプレートの更新。自動レビュー、scanner、必須CI、保護設定、自動マージのlive設定・検証は含まない。過去の運用判断記録は履歴として保持。

[詳細・構成図](docs/pr-review-pipeline.ja.md) | [運用記録](docs/operating-decisions-2026-10-13.ja.md)
