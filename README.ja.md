# Multi-AI Workflow

[English](README.md) · [日本語](README.ja.md)

人が判断するAI開発チームの構成、source-only PRレビューツール、設定テンプレートをまとめています。

> **次の開発の入口：[全リポジトリPR品質ゲート・詳細設計](docs/global-review-design.ja.md)**
> 実装開始予定は **2026-11-18 JST**。当初の更新は文書のみでした。
>
> **2026-11-30：** P0照合・P1集約gate・P2台帳／保護監査をsourceに追加（全ゲート無効、実workflow未受入）。[運用手順と有効化の順序](docs/review-operations.ja.md)

## 現在あるもの / 次に作るもの

| 項目 | 現source・証拠 | 次の段階 |
|---|---|---|
| PRレビュー | バグ側（Alibaba OpenCodeReview）はXiaomi `mimo-v2.6-pro`、セキュリティ側（Cloudflare手法）は2026-11-30のsourceからOpenAI `gpt-6.1-terra`。同日（#88まで）の予約7件（#78・#79・#80・#83・#88）は全て両laneが完了し、いずれも人の判断が要る指摘または不足があった。実PRで接続が動くことは示すが、レビュー品質は未受入。 | レビュー品質の測定。ファイルを削除・移動するPRは課金後に失敗し得る。実装者と別providerのレビュアーを1社以上確認する。 |
| 中央hub | poll、予約、署名one-target、無料の対象台帳・保護監査、shadow集約gateのsourceあり。checked-in recurring configはfalse、runtime variableは未設定（2026-11-30）。独立レビューを受けたgateとhubの修正をsourceに反映し（#85・#86）、[既知の制限](docs/review-operations.ja.md#事後レビューの指摘)がある。 | [順序どおり](docs/review-operations.ja.md#4-有効化の順序所有者の操作)実workflowで受入。webhookは未実装。 |
| merge保護・修正 | 人のmerge方針あり。全repo強制とbounded修正自動化はlive受入済みではない。 | 1repoのno-write gate → 既存/新repo登録・保護 → 人承認の修正handoffから段階導入。 |

基準SHA、過去記録の不一致、残る受入は[現状照合表](docs/global-review-design.ja.md#2-現状の照合sourceとliveを分ける)へ。Appの導入やlaneの緑だけでは、全PR保護の証明になりません。

## 構成

### 何が動いているか

```mermaid
flowchart LR
    P["このrepoのPR"] --> R["稼働中<br/>自動レビュー"]
    P --> C["稼働中<br/>offline CI"]
    R --> M["人がmergeを判断"]
    C --> M
    Q["ほかのrepoのPR"] -.-> H["停止中<br/>中央hub"]
    Q -.-> B["停止中<br/>対象台帳・保護監査"]
    H -.-> G["停止中<br/>shadow gate（参考表示）"]
    G -.-> M
    E["未実装<br/>webhook"] -.-> H
    L["未実装<br/>merge時の強制"] -.-> M
    R -.-> F["未実装<br/>自動の修正handoff"]
    classDef live fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef off fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef none fill:#f3f4f6,stroke:#6b7280,color:#374151,stroke-dasharray:4 3
    class R,C live
    class H,B,G off
    class E,L,F none
```

テキスト版：このrepoで動いているのは自動レビューとoffline CIです。中央hub、対象台帳・保護監査、shadow gateはsourceがありますが停止中です。webhook、merge時の強制、自動の修正handoffは未実装です。mergeは方針として必ず人が判断します。2026-11-30時点の状態です。

### PR 1件の流れ

```mermaid
flowchart TD
    P["PRを作成・push・再open<br/>またはReadyにする"] --> S{{"人のアカウント、Ready、<br/>同じrepo、base main？"}}
    S -- いいえ --> N["レビューしない<br/>provider呼出しなし"]
    S -- はい --> V{{"スイッチon、mainに追従、<br/>path・サイズが対応範囲、<br/>1日の上限に未到達？"}}
    V -- いいえ --> X["dual-review-runが失敗<br/>provider呼出しなし"]
    V -- はい --> B["baseとheadを予約<br/>ここから有料"]
    B --> A["先：バグ側<br/>Xiaomi、最大8試行"]
    A --> T["後：セキュリティ側<br/>OpenAI、最大1試行"]
    T --> K["dual-review-receipt Check"]
    K --> H{{"人が指摘を判断"}}
    H -- "直してpush（再課金）" --> P
    H -- 受け入れる --> M["人がmergeを許可"]
```

テキスト版：対象は、人のアカウントがこのrepo内から`main`へ出したReadyのPRだけです。課金の前に、スイッチ、mainへの追従、path、サイズ、1日の上限を確認します。その後、そのbaseとheadだけの予約を1件作り（再実行しません）、2系統を順番に動かして、結果をCheckに表示します。片方が失敗しても、もう片方は動き、結果は失敗になります。pushするたびに新しい有料レビューになります。[上限の全文](docs/automatic-dual-review.ja.md#呼出し上限と再試行)。

### コードと鍵の行き先

```mermaid
flowchart LR
    subgraph U["PR（信頼しない）"]
        D["変更された<br/>テキストファイル"]
    end
    subgraph T["mainのコードが動く"]
        C["レビューのcontroller<br/>読むだけで、<br/>実行しない"]
        K["providerの鍵<br/>lane workerごとに1つ"]
        O["Checkとreceipt<br/>repoを見られる人に公開"]
    end
    subgraph Y["PRのコードが動く"]
        I["offline CI<br/>providerの鍵なし"]
    end
    subgraph X["外部provider"]
        XA["Xiaomi MiMo"]
        XB["OpenAI"]
    end
    D --> C
    D --> I
    K --> C
    C <-- "source／指摘" --> XA
    C <-- "source／指摘" --> XB
    C --> O
    O --> H["人<br/>指摘を判断し、<br/>mergeを許可"]
    I --> H
```

テキスト版：レビューのcontrollerは`main`のもので、変更ファイルをデータとして読み、実行しません。変更されたsourceは外部の2社へ送られ、返るのは指摘だけです。offline CIは、読取り専用tokenで、providerの鍵なしにPRのコードを実行します。providerもworkflowも承認やmergeはできません。このrepoへ書き込める人は信頼する前提で、上限は事故と外部の人に備えるものです。

## 読み方

- **次の実装を進める：** [詳細設計](docs/global-review-design.ja.md)のP0–P3、未実行の受入ケース、停止条件。
- **既存ツールを使う：** [ツール](tools/README.ja.md)、[2系統レビュー](docs/dual-review.ja.md)、[自動レビュー設定](docs/automatic-dual-review.ja.md)、[中央hub設定と制限](docs/central-review-hub.ja.md)、[署名one-target草案](docs/central-one-shot.ja.md)。
- **チームを理解する：** [AIチーム](docs/ai-team.ja.md)、[routing](docs/routing-guide.ja.md)、[handoff](docs/handoff-templates.ja.md)、[役割・構成参考](docs/network-topology-2026-11-08.ja.md)。
- **設定・貢献：** [configs](configs/)、[templates](templates/)、[レビュー方針](docs/pr-review-pipeline.ja.md)、[repo方針](AGENTS.md)。`docs/*`、`feat/*`、`fix/*`等の短命branchから`main`へPRを作ります。
- **履歴を確認する：** [以前の入口](docs/archive/landing-before-global-review.ja.md)、[archive索引](docs/archive/README.ja.md)、[変更履歴](CHANGELOG.ja.md)。日付付き観測は現在のruntimeの証明ではありません。

文書はAPI課金・source外部送信・書込み権限・workflow有効化・mergeを許可しません。開発workerは承認された案件ごとに選び、過去のmodel試行を全環境のdefaultと解釈しません。
