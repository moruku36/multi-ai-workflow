# Multi-AI Workflow

[English](README.md) · [日本語](README.ja.md)

人の判断を前提とするAIレビュー用ツール、GitHub Actions、設定例、構成資料です。単一のインストール型orchestrationサービスではなく、役割ごとに分かれたツールとworkflowをまとめています。

## 概要

| 領域 | 役割 | 状態と制約 |
|---|---|---|
| **同一repo内のPRレビュー** | 認証情報を持たないPR通知から、`main`上のtrusted controllerを起動します。バグレビューとセキュリティレビューを行い、人が判断するためのreceiptを公開します。 | 2026-11に実PRでの実行記録があります。これは経路が動いた証拠であり、**レビュー品質の受入を意味しません**。現在のruntime設定はsourceだけでは分かりません。 |
| **全repo向け中央review hub** | 条件を満たす公開repoのPRを中央controllerでレビューできます。別workflowで対象・保護状況の台帳と参考表示用の集約gateを扱います。 | 定期の有料実行にはruntime switchと別途の受入が必要です。2026-12-10時点でruntimeの有効化switchとcutoffは未設定でした。gateは参考表示だけで、merge時の強制は未実装です。 |
| **補助ツール** | offline check、review handoff／receipt補助、単独OpenCodeReview／MiMo接続probe、設定例、旧式Ollama→Claude CLIなど。 | 成熟度や動作はツールごとに異なります。利用前に[`tools/README.ja.md`](tools/README.ja.md)を確認してください。 |

### 日付付きの証拠（現在の稼働を保証するものではありません）

- **2026-11-30：** このrepoのPR #78・#79・#80・#83・#88に対する7件の予約で、両レビューlaneが完了しました。実PRで経路が動いた証拠ですが、レビュー品質や指摘の受入を示すものではありません。
- **2026-12-06：** 読み取り専用のlive台帳調査で、条件に合う公開repoを77件確認しました。署名付きone-target試運転では外部PR 1件に対して1予約・providerへの4試行で両laneが完了し、試運転用の鍵は廃止されました。
- **2026-12-10：** 中央hubの有料実行に関するchecked-in gateは#91以降`true`でしたが、runtime有効化switchとcutoffは未設定で、定期実行は受入前でした。

これらは日付時点の観測です。source上の設定、成功したworkflow、GitHub Appの導入だけでは、現在の有効化・全repoの網羅・レビュー品質・merge保護の証明になりません。[運用状況と証拠](docs/review-operations.ja.md)を参照してください。

## 構成

### 2つのレビュー経路と独立した制御

```mermaid
flowchart LR
    subgraph PR["同一repo内のPRレビュー"]
        P["main宛てPR"] --> S["認証情報を持たない<br/>通知"]
        S --> C["main上のtrusted<br/>controller"]
        C --> B["バグレビュー<br/>Xiaomi / MiMo"]
        B --> Q["セキュリティレビュー<br/>OpenAI + Cloudflare guidance"]
        Q --> R["base/headに紐づく<br/>receiptとCheck"]
        R --> H["人が指摘を判断"]
    end

    subgraph HUB["全repo向けhub — 別途ゲート"]
        REPOS["App導入済みの<br/>公開repo"] -. "runtime switch" .-> CH["中央source review<br/>有料"]
        REPOS --> INV["対象台帳・<br/>保護状況の監査"]
        CH --> GATE["shadow集約gate<br/>参考表示のみ"]
    end

    H --> M["mergeは毎回<br/>人が判断"]
    GATE -. "merge権限は与えない" .-> M

    classDef trusted fill:#e8f1ff,stroke:#2563eb,color:#172554
    classDef paid fill:#fff4d6,stroke:#d97706,color:#713f12
    classDef human fill:#e8f7ec,stroke:#15803d,color:#14532d
    class C,B,Q,R trusted
    class CH paid
    class H,M human
```

2つのlaneは、手法と実行providerが異なります。バグ側はAlibaba OpenCodeReviewをXiaomi／MiMoで実行し、セキュリティ側はCloudflareのguidanceをOpenAIで実行します。**Cloudflareは手法の出典であり、model providerではありません。** 中央hubは別の有効化条件と上限を持つ独立した仕組みです。

### PR 1件の流れ

```mermaid
flowchart TD
    E["PR作成・更新・再open<br/>またはReady化"] --> A{"対象条件と<br/>各種上限を満たす？"}
    A -- いいえ --> X["停止<br/>provider呼出しなし"]
    A -- はい --> V["PRの対応付け・base/head・<br/>日次上限を再確認"]
    V -->|有効| RES["base/headの組を予約<br/>予約自体はprovider課金ではない"]
    V -->|無効| X
    RES --> B["バグレビューlane<br/>Xiaomi / MiMo"]
    B --> C["対応付けとUTC日付を再確認"]
    C -->|有効| Q["セキュリティreview lane<br/>OpenAI + Cloudflare guidance"]
    C -->|無効| ST["未完了またはstaleとして記録"]
    Q --> R["receiptとCheckを公開"]
    R --> H{"人が指摘・不足を確認"}
    H -->|修正してpush| E
    H -->|受け入れる| M["人がmergeを判断"]

    classDef gate fill:#fff4d6,stroke:#d97706,color:#713f12
    classDef review fill:#e8f1ff,stroke:#2563eb,color:#172554
    classDef human fill:#e8f7ec,stroke:#15803d,color:#14532d
    class A,V,RES,C gate
    class B,Q,R review
    class H,M human
```

予約はimmutableなbase/headにレビューを結び付け、自動replayを防ぎます。予約枠は消費しますが、それ自体は課金ではありません。失敗・中断した試行を含め、providerへの各試行は課金される可能性があります。対象条件、サイズ上限、再試行上限、stale時の扱いは[自動review手順](docs/automatic-dual-review.ja.md)を参照してください。providerの応答がPRを承認・mergeすることはありません。

### 信頼境界

```mermaid
flowchart LR
    subgraph UNTRUSTED["Pull request"]
        TEXT["変更されたテキスト<br/>データとして扱う"]
        CODE["PRのコード"]
    end

    subgraph TRUSTED["trusted workflow"]
        CTRL["main上のcontroller<br/>review対象を読むが<br/>PRコードは実行しない"]
        CI["offline CI<br/>PRコードを実行<br/>provider鍵なし"]
        OUT["検証済みreceipt<br/>とrepoから見えるCheck"]
    end

    subgraph EXT["外部review provider"]
        XIAOMI["Xiaomi / MiMo"]
        OPENAI["OpenAI"]
    end

    HUMAN["人のreviewer<br/>mergeの判断者"]

    TEXT --> CTRL
    CTRL <-- "上限付きのreview入力／指摘" --> XIAOMI
    CTRL <-- "上限付きのreview入力／指摘" --> OPENAI
    CTRL --> OUT --> HUMAN
    CODE --> CI --> HUMAN
```

review controllerは上限付きのsource情報を読み、PRのコード実行・依存関係の導入・hookの起動はしません。offline CIは別経路でPRのコードを実行しますが、provider鍵は持ちません。receiptやCheckはrepoを見られる人に公開されるため、指摘の扱いには人の確認が必要です。provider呼出しは課金される場合があります。金額の強制上限はありません。

## リポジトリ構成

| Path | 役割 |
|---|---|
| [`tools/`](tools/README.ja.md) | review controller、adapter、policy／receipt補助、診断、旧式ツール。 |
| [`tests/`](tests/) | 決定論的なoffline／regression test。`hub-offline` workflowはproviderを呼びません。 |
| [`.github/workflows/`](.github/workflows/) | PR通知・controller、中央reviewとobserve／gate、offline test。 |
| [`config/`](config/) | 中央hubのactivation／trustとreview policy。 |
| [`configs/`](configs/) | ツール別の再利用可能な設定例。中央runtime policyとは別です。 |
| [`docs/`](docs/) | 設計、運用契約、設定手順、日付付き証拠、archive。 |
| [`.agents/skills/security-audit/`](.agents/skills/security-audit/) | repo内に固定したsecurity review guidanceと検証資料。 |
| [`assets/`](assets/) | 補足図と日付付きの構成スナップショット。 |

PR review controllerは役割ごとに分割しています。`automatic_dual_review.py`が全体を調整し、`review_admission.py`が予約の可否を判定、`review_lane_worker.py`がlane実行を分離し、`review_response.py`がprovider応答を再構成します。OCRの失敗情報は`ocr_review_diagnostics.py`と`ocr_failure_diagnostics.py`へ分け、許可リストにある上限付き診断だけを失敗境界の外へ渡します。全repo向けの経路も別で、`central_review_hub.py`が有料source review、`central_review_observe.py`が無料の台帳と参考表示gateを担当します。

## 次に読む資料

- **設計とroadmap：** [全repoレビュー設計](docs/global-review-design.ja.md) · [PR reviewの契約](docs/pr-review-pipeline.ja.md)
- **既存のPR reviewer：** [自動reviewの上限と設定](docs/automatic-dual-review.ja.md) · [ツール一覧](tools/README.ja.md)
- **全repo向けhub：** [運用状況と証拠](docs/review-operations.ja.md) · [hubの設計と制限](docs/central-review-hub.ja.md) · [one-target試運転](docs/central-one-shot.ja.md)
- **チーム役割とrouting：** [AIチーム](docs/ai-team.ja.md) · [routing guide](docs/routing-guide.ja.md) · [handoff template](docs/handoff-templates.ja.md)
- **過去の記録：** [archive索引](docs/archive/README.ja.md) · [変更履歴](CHANGELOG.ja.md)

設定や文書は、課金・source共有・GitHub書込み・workflow有効化・merge権限を許可しません。日付付きの証拠と現在のruntime状態を区別し、レビュー指摘を解消したうえで、mergeは毎回人が判断します。
