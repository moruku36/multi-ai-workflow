# Multi-AI Workflow

[English](README.md) · [日本語](README.ja.md)

人が判断するAI開発チームの構成、source-only PRレビューツール、設定テンプレートをまとめています。

> **次の開発の入口：[全リポジトリPR品質ゲート・詳細設計](docs/global-review-design.ja.md)**
> 実装開始予定は **2026-11-18 JST**。当初の更新は文書のみでした。
>
> **2026-11-30：** P0照合・P1集約gate・P2台帳／保護監査をsourceに追加（全ゲート無効、実workflow未受入）。[運用手順と有効化の順序](docs/review-operations.ja.md)

## 現在あるもの / 次に作るもの

2026-12-06、中央ハブの読み取り専用の台帳調査が実際に完了し、対象条件を満たす公開リポジトリ77件を確認しました。
署名付き試運転では[外部PR](https://github.com/moruku36/japanese-stock-data-app/pull/8)を1件予約し、providerへの4試行で両レビューが完了しました。下の構成図は2026-11-30時点の記録です。
[調査結果](https://github.com/moruku36/multi-ai-workflow/actions/runs/47599536516)・[試運転](https://github.com/moruku36/multi-ai-workflow/actions/runs/47600177647)・[展開手順](docs/review-operations.ja.md)

| 項目 | 2026-11-30時点のsource・証拠 | 当時の次の段階 |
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
    Q["Appを入れた<br/>ほかの公開repo"] -.-> H["停止中<br/>中央hub"]
    Q -.-> B["停止中<br/>対象台帳・保護監査"]
    Q -. "登録したrepoだけ" .-> G["停止中<br/>shadow gate（参考表示）"]
    H -. "receipt" .-> G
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

テキスト版：このrepoで動いているのは自動レビューとoffline CIです。ほかの公開repo向けの3つはsourceがありますが停止中で、それぞれ対象が違います。中央hubは、同じrepoから既定branchへのReadyのPRのうち、cutoff後に更新されたものをレビューします。対象台帳・保護監査は、installationの一覧を作り、対象repoを監査し、hubが除くものも含めてopen PRを分類します。shadow gateは、明示的に登録したrepoだけを見て、同じrepoから既定branchへのPRに結果を表示します。hubのreceiptは証拠として読み、ない場合はその旨を示します。webhook、merge時の強制、自動の修正handoffは未実装です。mergeは方針として必ず人が判断します。2026-11-30時点の状態です。

### PR 1件の流れ

```mermaid
flowchart TD
    P["PRを作成・push・再open<br/>またはReadyにする"] --> S{{"人のアカウント、Ready、<br/>同じrepo、base main？"}}
    S -- いいえ --> N["レビューしない<br/>provider呼出しなし"]
    S -- はい --> V{{"スイッチon、通知・鍵・<br/>path・サイズが有効、<br/>PRの対応付けが一致、<br/>記録されたbaseが<br/>mainの先頭、<br/>1日の上限に未到達？"}}
    V -- いいえ --> X["停止<br/>provider呼出しなし"]
    V -- はい --> B["baseとheadを予約<br/>それ自体は課金ではない"]
    B -- "対応付けと日付を再確認" --> A["先：バグ側<br/>Xiaomi、最大8試行<br/>課金され得る"]
    A -- "対応付けと日付を再確認" --> T["後：セキュリティ側<br/>OpenAI、最大1試行<br/>課金され得る"]
    T --> K["dual-review-receipt Check"]
    K --> H{{"人が指摘を判断"}}
    H -- "直してpush" --> P
    H -- 受け入れる --> M["人がmergeを許可"]
```

テキスト版：対象は、人のアカウントがこのrepo内から`main`へ出したReadyのPRだけです。予約の前に、スイッチ、初回の通知であること、固定版のCLIとskill、鍵、path、sourceと要求のサイズ、PRがopenのままでrepo・対象branch・base・headが一致すること、記録されたbaseが現在の`main`の先頭であること、1日の上限を確認します。記録されたbaseは、headがその先頭を含むことまでは示しません。レビューするのはmerge-base以降の変更です。その後、そのbaseとheadだけの予約を1件作ります（再実行しません）。予約はCheckと台帳の記録です。1日30件の枠を1つ使いますが、それ自体は課金ではありません。課金され得るのはproviderへの各試行で、失敗した試行も含みます。2系統は順番に動きます。それぞれの前にこの対応付けとUTCの日付を再確認し、合わなければそのlaneを始めません。先のlaneの失敗だけでは、後のlaneは止まりません。失敗、未開始、古くなったlaneがあれば、結果は失敗です。新しいpushは、受け付けられれば、課金され得る別のレビューになります。[上限の全文](docs/automatic-dual-review.ja.md#呼出し上限と再試行)。

### コードと鍵の行き先

```mermaid
flowchart LR
    subgraph U["PR（信頼しない）"]
        D["変更された<br/>テキストファイル"]
    end
    subgraph T["mainのコードが動く"]
        C["レビューのcontroller<br/>読むだけで、<br/>実行しない"]
        K["2社の鍵<br/>各lane workerは<br/>1つだけ残す"]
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
    C <-- "変更ファイル／<br/>指摘" --> XA
    C <-- "差分・変更ファイル・guidance／<br/>指摘・不足" --> XB
    C --> O
    O --> H["人<br/>指摘を判断し、<br/>mergeを許可"]
    I --> H
```

テキスト版：レビューのcontrollerは`main`のもので、変更ファイルをデータとして読み、実行しません。Xiaomiへは、固定版CLIが変更ファイルの前後のsnapshotから作る、上限つきの要求を送ります。OpenAIへは、差分、snapshot、固定版のguidanceを送り、指摘と検証の不足が返ります。controllerのstepは2社の鍵を持ち、各lane workerは他方の鍵とGitHub tokenを環境変数から除きます。CLIが受け取るのはloopback用のtokenだけです。offline CIは、読取り専用tokenで、providerの鍵なしにPRのコードを実行します。providerもworkflowも承認やmergeはできません。このrepoへ書き込める人は信頼する前提で、上限は事故と外部の人に備えるものです。

## 読み方

- **次の実装を進める：** [詳細設計](docs/global-review-design.ja.md)のP0–P3、未実行の受入ケース、停止条件。
- **既存ツールを使う：** [ツール](tools/README.ja.md)、[2系統レビュー](docs/dual-review.ja.md)、[自動レビュー設定](docs/automatic-dual-review.ja.md)、[中央hub設定と制限](docs/central-review-hub.ja.md)、[署名one-target草案](docs/central-one-shot.ja.md)。
- **チームを理解する：** [AIチーム](docs/ai-team.ja.md)、[routing](docs/routing-guide.ja.md)、[handoff](docs/handoff-templates.ja.md)、[役割・構成参考](docs/network-topology-2026-11-08.ja.md)。
- **設定・貢献：** [configs](configs/)、[templates](templates/)、[レビュー方針](docs/pr-review-pipeline.ja.md)、[repo方針](AGENTS.md)。`docs/*`、`feat/*`、`fix/*`等の短命branchから`main`へPRを作ります。
- **履歴を確認する：** [以前の入口](docs/archive/landing-before-global-review.ja.md)、[archive索引](docs/archive/README.ja.md)、[変更履歴](CHANGELOG.ja.md)。日付付き観測は現在のruntimeの証明ではありません。

文書はAPI課金・source外部送信・書込み権限・workflow有効化・mergeを許可しません。開発workerは承認された案件ごとに選び、過去のmodel試行を全環境のdefaultと解釈しません。
