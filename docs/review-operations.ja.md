# 中央ハブ運用手順とP0照合

[English](review-operations.md) · 設計：[全リポジトリ品質ゲート](global-review-design.ja.md) · [中央ハブ](central-review-hub.ja.md)

> **状態（2026-11-30）：sourceのみ。全ゲートは無効、実workflowでの受入は未実施。**
> この文書は課金・有効化・mergeを許可しません。
>
> **2026-12-10：** 取込み済みの定期設定ゲートは#91以降`true`、実行時スイッチは未設定のまま
> 定期実行の受入は未実施。2026-12-06の署名付き試運転は外部PR 1件で両系統が完了した。
> 上記の2026-11-30の文はその時点の記録。
>
> **レビュアー（所有者の決定、2026-11-30）：** バグ側はXiaomi `mimo-v2.6-pro`、セキュリティ側はOpenAI
> `gpt-6.1-terra`。PRごとに実装者を申告し、独立したレビュアーは1社以上を求める。

## 1. P0照合：source／live／証拠

2026-12-06の展開設定では、参考表示用gateに `japanese-stock-data-app` を登録し、
`.github/workflows/ci.yml` の `lint-and-test` を照合対象にしました。
有料の中央ハブはAppをインストールした公開リポジトリから対象を探索します。
下記のHUB-R5への対応として、定期探索は有効化後に作成されたPRに限ります。
署名付き試運転は対象PRで1予約・4試行で両系統が完了し、試運転用の鍵は廃止しました。
定期レビューは実行時スイッチと新しいUTC cutoffで有効化します。[試運転の受領書](https://github.com/moruku36/japanese-stock-data-app/runs/145926398016)

読取り専用のGitHub APIで2026-11-30に観測しました。

| 項目 | 観測 | 対応 |
|---|---|---|
| 中央ハブの稼働 | scheduleは起動するが全runがskip。runtime variableの`CENTRAL_REVIEW_ENABLED`／`SINCE`は未設定。台帳checkは0件 | 予約の消費なし。有効化は本書§4 |
| 起動間隔 | 30分指定に対し実起動は約5〜10時間間隔 | GitHub側の遅延。混雑する0分・30分を避けた。間隔は保証できない |
| OIDC subject | このrepoは不変ID形式（`owner@id/name@id`）。旧コードは名前だけの形式と完全一致を要求 | **定期・単発とも必ず停止していた。** 不変IDへ固定し、旧形式は拒否 |
| JWKS | 公開鍵4件中1件に`x5c`が無い。旧コードは必須扱い | JWKの`n`／`e`から公開鍵を構成。4件すべてで別実装の出力と一致 |
| baseが古いPR | GitHubはbaseが進んでも記録済みbase SHAを保持。実PR6件中2件が該当 | 旧コードは1件で全体停止。該当PRだけ保留し、予約を消費しない |
| 本番controller | #71で検証したengineが未接続 | launcherをengineへ切替え。重複実装を削除 |
| 保護 | installation相当の76公開repoを監査。集約gateを必須化したrepoは0、bypass actorは管理権限なしでは不明 | `protection_verified`は常にfalse。人がreadbackする |
| 単repoレビュー | 2026-11-25のrunは両lane記録、指摘3・gap 2で`action_required` | 経路の証拠。品質受入ではない |

## 2. 構成

| pass | 入口 | 権限 | 課金 | ゲート |
|---|---|---|---|---|
| review | `tools/central_review_hub.py` | Checks write＋provider鍵＋OIDC | あり | config両フラグ＋`CENTRAL_REVIEW_ENABLED`＋`CENTRAL_REVIEW_SINCE`、または署名envelope |
| observe | `tools/central_review_observe.py observe` | 読取りのみ | なし | `CENTRAL_REVIEW_OBSERVE=true` |
| gate | `tools/central_review_observe.py gate` | Checks write | なし | `CENTRAL_REVIEW_GATE=true`＋policyの`gate_mode: shadow`＋repo登録 |

observe／gateは[別workflow](../.github/workflows/central-review-observe.yml)で動き、provider鍵を持ちません。
鍵が環境に存在すれば停止します。sourceの取得や対象コードの実行もありません。
公開ログには件数と公開repo名だけを出し、private repoの名前・IDは出しません。

## 3. 集約gateの判定

Check名は`global-review/merge-gate`です。**`success`・`neutral`・`skipped`は出さない**ため、mergeの必須条件を満たせません。
次をすべて満たす場合だけ判定が`pass`になり、人が見るための`action_required`として表示します。

- 期待するAppのreceiptが、現在のbase先端・head・merge-base・policy・controllerに一致し、Checkの結論が本文と合い、
  生成側が記録したidentity（App・repo・PR・commit・policy・controller・engine・source）のdigestが評価対象と等しい。
  identity自体は公開しない。
- 両laneが完了し、identity（engine・source manifest）が揃い、指摘とgapが0件。
- 異なるreviewer providerがpolicyの数だけあり（既定2）、申告された実装者のどれとも異なるものが
  `minimum_independent_reviewers`（決定値1）以上ある。
- 必須CIがすべて期待Appからの明示的な`success`で、headが現在のbaseを含む。GitHub ActionsのCheckは、必須workflowが
  このheadで動かした`pull_request` runのjobでもあり、PRが`.github`を変更していないこと。そのworkflowが`.github`の外で
  実行するコードはPR自身のものである。このシステム自身のCheckとAppはCIとして数えない。
  **GitHubにはActionsのrunがどのPR・baseを試験したかの不変な記録がないため、ActionsのCIは常に`manual_required`の理由を加える。**
  専用AppのCheckも、policyで`commit_attestation`を設定しない限り同じ理由を加える。設定するのは、Checkがcommit自体を試験し、
  結果が起動元のPRやbaseに依存しない場合だけとする。gateはこの申告を検証しない。`pass`になり得るのはこのCheckだけ。
  Actionsでは、workflowが`pull_request`を既定branchだけに明示的に限定していない
  （`branches: [main]`、任意の`types`、path filterなし）、runがPRより古い、別PRに関連付いている、PRのbaseが変わった場合は、
  その理由も示す。これらは証拠を退けるためだけに使う。`.github`外の再利用workflowは検証しない。
- draftでなく、同じheadを別PRと共有せず、書込み直前の再照合でも変化がない。

実装者は、人がPRへ付けるlabel `builder:<provider>@<head SHAの先頭12桁>`で、headごとに申告します。値は`anthropic`、`google`、`openai`、
`xiaomi`、`human`で、共同実装なら複数付けます。未申告・未知の値は`manual_required`です。どのproviderが書いたかを
示さない`automation`も同じです。

| 実装者 | 独立したレビュアー | 判定（必要数1） |
|---|---|---|
| `anthropic`、`google`、`human` | Xiaomi、OpenAI | 条件を満たす |
| `openai`（Codexなど） | Xiaomiのみ | 条件を満たす |
| `xiaomi` | OpenAIのみ | 条件を満たす |
| `openai`と`xiaomi`の両方 | なし | `manual_required` |

labelは信頼して受け取る申告であって証明ではなく、PRを変更できる主体なら付けられます。有効な申告があって初めて独立性を
判定でき、申告されたproviderは独立レビュアーの数から除かれます。pushしてもlabelは残るため、以前のheadのlabelは無視し、新しいheadは人が付けるまで未申告です。

判定が変わった時だけ新しいCheckを追記し、過去の結果は編集しません。証拠を読めない場合に
以前の判定を`failure`で置き換えるのは、gateがPR一覧と自身の履歴を読める間だけです。
読めなければ以前の判定が表示され続けますが、それが`success`であることはありません。fork・非default宛てPRにはCheckを作りません。
`pass`は承認ではなく、mergeは人が決めます。

限界：再評価はpoll間隔に依存するため、判定は古いことがあります。mergeの必須条件にするには、merge時に現在の証拠を
再確認し、失敗時に閉じる強制が必要ですが未実装です。gateは助言だけです。webhook ingress（P2）と修正handoff（P3）は
host・予算・承認者が未決のため未実装です。

### レビュアーの契約

provider・model・鍵の対応は[`tools/review_providers.py`](../tools/review_providers.py)に固定し、環境変数・PR・policyでは
変えられません。片方が失敗してももう片方で代用せず、未完了として止めます。

| | バグ側 | セキュリティ側 |
|---|---|---|
| 手法 | Alibaba OpenCodeReview v1.13.7 | Cloudflare guidance（手法のみ。実行providerではない） |
| 実行 | Xiaomi `mimo-v2.6-pro`／`MIMO_API_KEY` | OpenAI `gpt-6.1-terra`／`OPENAI_API_KEY` |
| HTTP試行 | 最大8 | 最大1。再試行・redirectなし |
| 要求上限 | 65,536 bytes | 196,608 bytes |
| 出力上限 | 2,048 tokens | 16,384 tokens（推論分を含む。`reasoning_effort: medium`） |
| 応答model | 完全一致 | 完全一致、または`gpt-6.1-terra-YYYY-MM-DD` |

TerraはChat Completionsでのtool呼出しに対応しないため、tool不要のセキュリティ側だけに使います。
`store: false`とstrictなJSON schemaを指定し、refusal・打切り・content filterは完了にしません。
HTTPエラーは状態番号だけを`provider_http_status`へ残します。OpenAIは既定で、API入力を学習に使わず、
不正監視ログを最大30日保持します（[公式](https://developers.openai.com/api/docs/guides/your-data)、2026-11-30確認）。
対象は公開repoだけです。

費用の概算（単価は入力$1・出力$5／100万token、2026-11-30確認）：入力約3万・出力4千tokenで約$0.05。
要求上限いっぱい（入力を6.5万tokenと仮定）かつ出力上限で約$0.15。実測値ではなく、金額の強制上限でもありません。

### 事後レビューの指摘

OpenAI Codex（`gpt-6.2-sol`）による`73cd252..686c746`の事後レビューと、`9492908`の再確認（2026-11-30）。
再確認では最初の修正が不完全と判定された。`fd90d80`の3回目の確認ではF1〜F4が必須、F5・F6が任意とされた。
`3dfcc0d`の4回目の確認ではAR-R1（古いbaseから古いcontrollerを取り出し得る）が必須、AR-R2・R3が任意とされた。
自動レビューへの指摘（AR-1〜5、RECHECK-1〜6、F1〜F6、AR-R1〜R3）は、
[自動レビューの手順](automatic-dual-review.ja.md#呼出し上限と再試行)に記す限界つきでsourceで対応した。liveでの受入はない。
RECHECK-1の主張のうち1点は、このリポジトリの実測と一致しなかった（`pull_request_target`のrunの`head_sha`は
PRのhead）。以下の修正はいずれもliveで未受入で、hubとgateはoffのままとします。

- **GATE-R1（その修正へのレビュー、制限により解消）：** 別のPR・baseのrunが数えられ得て、GitHubの情報では否定できない。
  そのためActionsのCIは常に人の確認とする。
- **GATE-R2（sourceで修正済み）：** hub自身のreceiptをCIに設定でき、評価中のbase変更を見逃していた。
- **GATE-1（blocking、sourceで修正済み）：** App IDとCheck名だけでは、どのCIが動いたかを証明できなかった。ActionsのCheckは
  必須workflowのrunとjobまで照合し、`.github`の変更は人の確認とする。
- **実装者label（最終確認、sourceで修正済み）：** 別の実装者のpush後も申告が残っていた。headごとの申告に変更した。
- **GATE-2（blocking、設計から除去）：** 以前の`success`が証拠より長く残り得た。gateは`success`を出さない。
  merge時の強制は未実装のため、このCheckをmergeの必須条件にしない。
- **GATE-3（important、sourceで修正済み）：** receiptのCheckの結論は本文と一致しなければならない。生成側が正規のidentityを
  記録し、gateが照合する。`builder:automation`は未申告として扱う。
- **HUB-1（important、sourceで修正済み）：** 署名済みone-shot envelopeをstepの環境変数で渡しており、runnerがログへ
  出していた。event fileから読み、jobの条件には別のflagを使うよう変更した。

OpenAI Codex（`gpt-6.2-sol`）による#86の独立確認（2026-11-30、最後は`540c419`、SAFE AFTER FIXES）。
所有者はHUB-R3Aを受け入れ、そのrevisionをmergeした：

- **GATE-R4（sourceで修正済み）：** 専用CI Appの成功を名前・App・headだけで数えており、別のPRやbaseのものでもあり得た。
  policyの`commit_attestation`を必要とするよう変更した。
- **HUB-R3A（low、未解決、制限として受入）：** 形式は正しいが値が誤っている`APP_INSTALLATION_MASK`は検出できない。
  さらにtokenの要求が失敗すると、token actionが実際のinstallation IDをログへ出し得る。
- **HUB-R5（low、sourceで修正済み）：** 定期レビューの対象判定が`updated_at`のみを使っていた。外部の人のコメントで値が進むと、
  古いPRが予約を消費し得た。定期探索で`created_at > since`を必須とするよう変更した（#91）。実PR受入待ち。

## 4. 有効化の順序（所有者の操作）

各段階の結果を確認してから次へ進みます。前段の成功は次段の許可ではありません。

0. **鍵の登録**：Actions secret `OPENAI_API_KEY`を登録する（既存の`MIMO_API_KEY`は維持）。
   mergeより先に行う。単repoの自動レビューも同じlaneを使うため、未登録だと予約前に停止する。
1. PRのレビューとmerge。`hub-offline`がUbuntu上で成功することを確認する。
   `main`宛てPRの作成とpushは既存の自動レビュー（**有料**）を起動する。
2. **observe（無料）**：Actions variable `CENTRAL_REVIEW_OBSERVE=true`を設定し、手動dispatch。
   先にAppのinstallation IDをActions secret `APP_INSTALLATION_MASK`へ登録する。認証情報ではないが、token actionがログへ
   出し得るため、登録済みsecretを伏せるrunnerの機能を使う。未登録またはstep debugログ有効なら、3つのjobはtokenを要求する前に
   停止する。誤った値は検出できないため、installationの設定ページから写す。
   `status: COMPLETE`と件数を確認する。これでApp権限とinstallation範囲も確かめられる。
3. **単発レビュー（有料、最大9 HTTP試行）**：`config/central-one-shot-trust.json`へ公開鍵を登録し、
   [単発手順](central-one-shot.ja.md)の署名envelopeで小さいPR 1件を受け入れる。
   OIDC・JWKS・台帳の実受入はここで初めて成立する。
4. **gate（無料）**：AppへActionsの読取り権限を付け、`config/review-policy.json`に1 repoを登録し、`gate_mode: shadow`と
   `CENTRAL_REVIEW_GATE=true`を設定する。失敗・skip・別App・API作成のActions同名Checkをshadow evaluatorが通さないことを、実Checkで確認する。
   GitHub自身の必須Checkはskipを受け入れるため、その動作の確認にはならない。設定した専用AppのCheckは、
   `commit_attestation`がある場合だけ受け入れる。
5. **必須化しない**：このCheckは`success`を出さないため、必須にすると全てのmergeが止まる。
   merge時の強制は未実装。
6. **定期レビュー（有料、1日最大6予約）**：config両フラグをtrueにし、その時点のUTC時刻を
   `CENTRAL_REVIEW_SINCE`へ、最後に`CENTRAL_REVIEW_ENABLED=true`を設定する。

policyの1件の形（値は例。`app_id`は対象repoのCI Checkから確認する。`workflow_path`はGitHub Actions（15368）では必須、
ほかのAppでは`null`。`commit_attestation`はGitHub Actionsでは`false`に限る）：

```json
{"full_name": "moruku36/example", "repository_id": 1,
 "minimum_reviewer_providers": 2, "minimum_independent_reviewers": 1,
 "required_checks": [{"name": "check", "app_id": 15368, "workflow_path": ".github/workflows/ci.yml",
                      "commit_attestation": false}],
 "accepted_controller_revisions": []}
```

hubの`main`が進むと、以前のreceiptは`controller_changed`で失効します。受け入れ続けるrevisionは、
レビュー済みの`accepted_controller_revisions`に明記します。この一覧の変更はreceiptを失効させません。

## 5. 停止と診断

- 停止：該当する`CENTRAL_REVIEW_*` variableを`false`にする。既存Checkや台帳は消さない。
- hubの`blocked_stage`：`config`、`activation`、`controller_revision`、`launcher_provenance`、
  `controller_setup`。停止箇所であり根本原因ではない。対象名・本文は出さない。
- hubの`deferred`：baseが古い、close、draft化などで今回扱わなかったPR数。予約は消費していない。
- lockfileを含む更新PRは64 KiB上限を超えやすく、予約を1枠消費して
  `SOURCE_BLOCKED_OR_UNKNOWN`になる。上限は変更していない。

## 6. 検証記録（2026-11-30、ローカル）

- オフライン：新規50件を含むhub関連104件。POSIX Python 3.14で、OpenSSL 3を要求する2件を除き成功。
  その2件は、version確認だけを緩めた一時コピー（OpenSSL 4.1）で成功。この時点でUbuntu 24.04では未実行。
  その後`d971018`がUbuntuで104件すべて成功（2026-11-29 UTC）。
- 変異確認：判定・検証を1箇所ずつ壊した18通りを、すべてテストが検出。
- OpenAI側：通信を差し替え、実際のfork workerとreceipt変換まで動作。実APIは未呼出しで、応答のmodel名の形式、
  strict schemaの受理、所要時間、レビュー品質は未確認。
- 実GitHub読取り：observeは157 repo・156 GET・約54秒で完了。review／gateは書込みをメモリで捕捉し、
  実PRの取得・上限拒否・gate判定まで動作。provider呼出しとGitHubへの書込みは0件。
- 未検証：GitHub Actions上のOIDC、App tokenの実権限、Checksへの実書込み、有料lane、merge拒否。
