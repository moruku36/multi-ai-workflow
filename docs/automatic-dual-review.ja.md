# Alibaba＋Cloudflare手法の自動PRレビュー

[English](automatic-dual-review.md)

> **2026-11-30更新（source、未受入）：** セキュリティ側の実行providerをOpenAI `gpt-6.1-terra`へ変更。secret `OPENAI_API_KEY`が
> 追加で必要で、どちらかの鍵が無ければ予約前に停止します。[レビュアーの契約](review-operations.ja.md#レビュアーの契約)
> 以下の同一provider・MiMoの記述は当時の記録です。
>
> **2026-11-30追記：** その後、この版を有効化しました。#88までの同日の予約7件は全て両laneが完了し、いずれも指摘または不足が
> ありました。レビュー品質、1日の上限での停止、期限での強制終了は、liveで受け入れていません。
>
> **2026-12-30（source、live未受入）：** このcontrollerと中央hubは、上限を固定した同じ経路を使うようになりました。
> 以下にあるCLIのレビューループ、`local_replies`、before/after合計64KiBの上限、`.github/`全体の拒否は、
> 以前の経路の記録です。[上限を固定した経路](#上限を固定した経路)を参照してください。

## 上限を固定した経路

- 固定版CLIはレビューを実行しません。空のリポジトリで、変更パスごとの規則を答えるだけです（`delegate rule`）。
  パスの欠落・重複・余分があれば停止します。
- MiMoには、ツールなしの固定バッチを送ります。内容は各ファイルの規則、差分全体、近くの数行です。1バッチにつき
  1要求で、再試行も以前のループへの切替えもしません。各応答は、そのバッチのパスを過不足なく列挙する必要があります。
- 関連するコード・テスト・文書（翻訳版を含む）は、ファイル名と、変更行に書かれた変更対象のパスを手掛かりに、
  できるだけ同じバッチにまとめます。これは最善努力で、要求数を増やさず、上限も変えません。まとめる効果がなければ
  パス順のままです。
- promptではMiMoに、提示されたテスト・文書・エラー処理との照合、根拠の提示、自ら否定した主張の除外、不確かな点の
  `unresolved`への記載を求めます。これは指示であり保証ではありません。受理した応答の指摘と不足は品質で選別しないため、
  引き続き人による確認が必要です。
- promptでは応答形式も指定します。Markdownなしの1つのJSON objectで、項目はちょうど4つです。そのバッチの正確な`batch_id`、
  全パスを1回ずつ（削除ファイルも含む）列挙する`reviewed_paths`、`findings`、`unresolved`で、最後の2つは空なら`[]`と
  します。`batch_id`はこちらで計算したdigestで、system messageの中で変わる値はこれだけです。パス・差分・周辺行は、
  信頼しないデータとしてuser messageに残します。
- MiMoの応答が検証に通らなければ、次のバッチを送る前にlaneを止めます。再試行も応答の補正もしません。
  `failure_stage: output_coverage`の場合に限り、診断に固定の`coverage_reason`を1つ追加することがあります。
  - 応答全体：`envelope_json`、`envelope_shape`、`model`、`choices`、`finish_reason`、`message`、`refusal`、`tools`、
    `content`
  - レポート：`report_json`、`report_shape`、`report_keys`、`batch_id`
  - パス：`paths_type`、`paths_duplicate`、`paths_extra`、`paths_missing`
  - 各項目：`gaps`、`findings`
  - 全バッチの合計：`reply_count`、`plan_coverage`、`findings_limit`、`gaps_limit`

  これは最初に通らなかった検査を示すもので、原因ではなく、応答の本文やパスも含みません。それより前にrelayが拒否した
  応答は別の段階で止まり、この値は付きません。セキュリティ側のlaneには付きません。応答形式の指定とこれらの値は
  オフラインでの確認だけが対象で、失敗が減ることをliveで確認してはいません。
- 両laneのパス・サイズ・試行回数・時間の上限は、provider呼出しの前に確認します。1要求30秒のため、このcontrollerで
  計画できるのは最大5バッチです。最大8回の試行上限は変わりません。差分が1要求に収まらないファイルがあれば
  レビューを止め、切り詰めません。
- ファイル全体は読まず送らないため、大きなファイルの小さな差分もレビューできます。20パス、元差分64KiBの上限は
  変わりません。
- `.github/workflows/`直下のファイルはデータとしてレビューし、設定としては使いません。その他の制御用パス、binary、
  symlink、submodule、実行権限付きファイルは引き続き拒否します。
- receiptには`review_mode`、元blobのmanifest、対象にしたパスを記録します。対象範囲は、送信した内容と、モデルが
  レビューしたと答えた内容です。レビュー品質の証明ではありません。
- GitHubの通知にPRが含まれないことがあります。その場合controllerは、同じ通知用実行をidで1回だけ読み直します。
  実行の同一性が変わらず、PRがちょうど1件示された場合だけ続行し、そのPRは通常のlive確認を全て通り、通知時と同じ
  ブランチである必要があります。ブランチやcommitからの検索も再試行もしません。最初に確認したPR・base・headは
  そのjobの間固定し、動いていれば停止します。この復旧はオフラインでの確認だけで、liveでは受け入れていません。
- 次の2つの早期停止では、実行ログに固定の1行を出します。`Review not started: signal_unbound`は、この読み直しの後も
  通知を1件のPRに対応付けられなかったことを示し、controllerはPRを推測しません。`Review not started: pr_closed`は、
  対応するPRが既にclose済みだったことを示します。どちらも承認ではなく、この停止ではreceiptを作りません。
- 早すぎるマージはどちらの停止の原因にもなり、復旧してもclose済みのPRはレビューしません。`Dual review PR signal`の
  成功は通知を送ったことだけを示し、レビューではありません。マージ前に、現在のbaseとheadに対する
  `dual-review-receipt`の完了を待ち、その後、人による確認（指摘と不足の解消、独立性の確認、受入）を終えてください。
  receiptが無い、または未完了なら未レビューです。これは運用上の決まりで、controllerはマージを阻止しません。
- 変更された制御用パスを拒否した場合、receiptは`PREFLIGHT_REJECTED`のまま、`source_reason: control_path`と
  `next_action: separate_independent_review`を追加します。同じbase/headに対する別の独立レビューを手配してください。
  自動では始まらず、再試行でもありません。`.github/workflows/`直下のファイルは引き続きレビューできます。
- 予約の途中で失敗した場合、receiptは`RESERVATION_FAILED_OR_UNKNOWN`のまま、`reservation_stage`を追加します。値は
  `receipt_lookup`、`receipt_create`、`receipt_readback`、`ledger_create`、`ledger_readback`のいずれかです。これは
  停止した段階を示すもので、原因ではなく、エラー本文も含みません。Checkや台帳の記録は残っている可能性があるため、
  人が照合してください。providerは呼び出さず、予約の自動完了も自動再実行もしません。
- 失敗時に再試行するGitHubの読取りは、この実行が作成した直後のreceipt Checkの読み直しだけです。timeoutまたは404の場合に
  限り、同じidをもう1回だけ読みます。1秒待つのは404の後だけです。どちらの場合も、読取りは合計2回が上限です。ここでの404は、
  反映の遅れを証明するものではありません。403、その他のエラー、不一致、2回目の読取りの失敗では停止します。書込み、他の
  読取り、provider呼出し、workflowは再試行しません。
- この読み直しが失敗した場合だけ、receiptに`receipt_readback`も追加します。`attempts`は読取り回数（1または2）、`reason`は
  最後の読取りが失敗した理由、`first`は1回目が失敗した理由で、2回目を読んだ場合だけ付きます。値は固定で、`http_401`、
  `http_403`、`http_404`、`http_429`、`http_5xx`、`http_other`、`timeout`、`transport`（接続の失敗）、`invalid_response`
  （解釈できない応答）、`mismatch`（期待した予約と異なる応答）、`unexpected`のいずれかです。観測した結果の分類であり、
  根本原因ではありません。エラー本文、header、応答の値は含みません。2回目で成功した場合は記録しません。この再試行と
  分類はオフラインでの確認だけで、liveでは受け入れていません。

## 現在の状態 — 2026-11-12

実装はmainへ入り、このリポジトリのPRレビューは有効化済みです。
[限定的な疎通用実行](https://github.com/moruku36/multi-ai-workflow/actions/runs/43008525402)は
成功しましたが、その後の[#49](https://github.com/moruku36/multi-ai-workflow/pull/49)・
[#50](https://github.com/moruku36/multi-ai-workflow/pull/50)のレビューは
`INCOMPLETE`、両laneとも`FAILED_OR_UNKNOWN`でした。
これらのPRをマージしても、失敗が成功の根拠に変わるわけではありません。
[中央レビューhub](central-review-hub.ja.md)の両configゲートは2026-11-12時点でfalseでした。定期実行の導入で両方を有効にしました。運用時は新しいUTC開始時刻を設定してから `CENTRAL_REVIEW_ENABLED` を有効にします。[運用手順](review-operations.ja.md)

## 動作

人のアカウントによる同一リポジトリのmain向けPRの作成・更新・再オープン・Ready化で、有効化の有無にかかわらず、チェックアウト・認証情報・成果物・キャッシュを使わない通知用workflowが動きます。初回が正常終了すると、既定ブランチのレビューが `workflow_run` で起動します。GitHubからPRを読み直し、[上記](#上限を固定した経路)の1回の読み直しの後も関連付けを一意に確認できない場合、古いコミット、Draft、fork、bot（Dependabotなど）は外部API呼び出し前に停止します。既存の利用上限・重複防止・GitHub Checkは変更しません。GitHub上のイベント連携はマージ後に確認が必要で、オフライン試験だけでは確認できません。

以下は当時の2系統の構成です（現行providerは冒頭を参照）。

1. 固定版Alibaba OpenCodeReview v1.13.7＋MiMo mimo-v2.6-pro。
   既存の上限制御relayを使い、モデルのツールは結果登録と終了だけに限定します。
2. 固定版Cloudflare security-auditのSKILL・ATTACK-CLASSES・
   VALIDATION-AND-REPORTINGを読み込む別のMiMoレビュー役。
   OSSのguidance modeを実行します。全6段階監査・独立検証役・コード実行はありません。

合成サンプルではなく、実PRのmerge-base/head差分を使用します。
両方ともXiaomi/MiMoなので、異なる手法であり別providerの独立レビューではありません。
元差分hashと固定SHAを記録。Alibabaには変更された通常テキストのbefore/afterを
一時Gitリポジトリに再構成して渡します。コミットmetadata・未変更コードは対象外です。
削除だけの変更・実行権限変更・binary・symlink・submoduleなどは未対応として
失敗し得ます。最大20パス、元差分64KiB、before/after合計64KiBです。
パスの一部が「.」で始まる、`opencodereview`を含む、`config.json`／`rule.json`である場合も拒否します。
固定版CLIがレビュー対象のtreeからproject ruleを読み込むためです。`.github/`も含まれるため、
その変更には別の独立レビューが必要です。

## 設定と再確認

2026-11-30時点で、この版は有効化していません。上記の有効化は以前の版の記録です。
この版のliveでの受入は残っています。（冒頭に追記した有効化より前の記述です。）

1. 実装をレビューしてmainへマージします。main上の版を動かすため、
   導入PR自身では新workflowの自己検証はできません。
2. GitHub Settings → Secrets and variables → Actionsで
   MIMO_API_KEYとOPENAI_API_KEYをSecretとして設定します。コードには保存しません。
3. 下記の継続呼出し上限を確認し、repository variable
   AUTOMATIC_REVIEW_ENABLED=trueを設定します。この手順の記載で設定・認証は変更しません。
4. 小さいPRを作成／更新し、固定headの両系統receiptを確認します。
   1回の疎通用実行の成功だけで、一般的な対応範囲や後続の失敗からの復旧を証明しません。

通知が届くと、実行ごとにPRのheadへ`dual-review-run` Checkを付けます。開始時は進行中、終了時は成功・失敗・
取消です。そのため有効化・Secretの不足、拒否、異常終了はPRに表示されます。これは実行状態だけを示し、
結果は`dual-review-receipt`です。GitHubから通知が届かない、待機中の実行が新しい実行に置き換わった、
Checkの作成に失敗した場合は付かないため、無い場合は未レビューとして扱ってください。DraftはReadyにするまでレビューしません。forkのPRはskipし、課金しません。
書込み権限が必要な、同じリポジトリ内のheadだけを対象とします。main以外のPR・ローカル未コミット変更は
対象外です。schedule・push起動・自動マージは追加しません。

## 呼出し上限と再試行

1イベントにつきAlibabaは失敗込み最大8HTTP、1要求64KiB・出力2,048tokens、
Cloudflareは最大1HTTP、1要求192KiB・完了16,384tokens（推論分を含む）です。
socket timeoutはMiMo 30秒・Terra 180秒、Alibaba process 150秒、job全体10分。
固定版CLIは4ファイル以上の分け方をモデルに尋ね、小さなグループに分かれると8回を使い切り得ます。そのため分け方は
relayがサイズだけで答え、グループが複数なら個別の計画も省きます。どちらも固定版のpromptと完全一致した場合だけで、
送信も課金もせず、receiptの`local_replies`に数えます。CLIが位置を特定できない指摘は、追加で1回を使います。
各laneは、GitHub tokenと他方のprovider keyを環境変数から除いたworkerで動き（forkはメモリを隔離しません）、MiMo 175秒・Terra 185秒で子processごと
強制終了します。終了時に送信済みの要求は課金され得ます。上流への自動再試行・redirect追従はありません。
セキュリティ側の要求サイズは予約前に確認します。予約はUTCの1日あたり最大30件です
（2026-11-30に所有者が6件から変更。中央Hubの上限は別）。
mainの固定commit上のCheckを台帳とし、完全に列挙できなければ停止します。Checksの書込み権限を持つ主体は
台帳を変更できるため、事故と外部者への防護であり、リポジトリの書込み権限者への防護ではありません。
ドル建ての強制上限はありません。有効化は継続課金の開始です。
金額上限はprovider側でも設定してください。停止はAUTOMATIC_REVIEW_ENABLED=falseです。
以前の`DUAL_REVIEW_ENABLED`はfalseのままにしてください。GitHubは過去の実行を30日間、元のコードで
rerunでき、そのコードにはこれらの防護がありません。UTCの日付が変わる前の15分間は予約しません。

モデル呼出し前にcheck-runで実行予約し、repository単位のconcurrencyで直列化。
同じbase-tip/headは失敗を含め自動再実行しません。この版のworkflowのrerunでは課金しません。
予約は呼出し前に読み直して照合します。PRは予約前と各laneの前に再取得し、移動・close済み、
またはmainより古ければ、未送信のlaneを`NOT_STARTED`にします。いずれもその時点の読取りであり、
最後の読取り後の変更は終了時に検出して`STALE`とします。「mainより古い」とは、PRに記録されたbaseが現在のmainの先頭と
違うことです。headがその先頭を含むことまでは確認しません。mainより古いPRは課金前に止まるため、
先に更新してください。再実行防止の保証は、GitHubがCheckを保持・列挙する期間に限ります。
予約応答喪失・中断・結果不明は人による照合が必要です。予約を消して再試行しないでください。
新しいhead/baseは、受け付けられれば別の予約になります。課金され得るのはproviderへの試行だけです。GitHubのconcurrency仕様により連続更新時の
pending jobが置き換わる場合があるため、全ての瞬間的commitではなく最新headが対象です。
baseブランチだけの移動では起動しません。PR更新で新しいbindingを取得します。

## 結果と境界

Checkはreceiptのupload後にだけ完了し、uploadに失敗すれば進行中のまま残ります。
これはその時点の証拠です。最後の読取り直後にmainやPRが動き得るため、使う前にbaseとheadを再確認してください。
dual-review-receipt checkは、不完全・古い結果でfailure、
指摘／検証残件ありでaction_required、両系統完了かつ記録された指摘・残件なしでsuccess。
successでも品質合格・独立性確認・人手判定・マージ許可にはなりません。
実行不完了ならworkflow自身も失敗します。
JSON receiptは7日間のActions artifactへ保存を試みます。任意のモデル本文は
CIログやコメントに出しません。artifactはrepositoryのActions公開範囲に従います。
私的なローカル報告を送信しません。branch protectionは変更しません。

controller・skill・依存コードは、実行中のworkflow自身のmain上のrevisionから使用します。
PRに記録されたbaseは防護より古いことがあるため使いません。
PRはGit object APIで読み取るだけです。PRコード・hooks・custom tools・
依存インストール・tests・buildは実行しません。
provider keyはcontrollerが2つを保持し、各lane workerは自分の鍵を使います。CLIには鍵を渡さず、使い捨てloopback tokenと
allowlist環境だけを渡します。モデルからのファイル探索ツールは無効です。

## 検証状態

先行するオフライン4ケースは成功しています。対象は実差分抽出、非対応入力拒否、
固定CLIのloopback経路、重複・結果不明の予約停止です。
中央コントローラーには、別にmockを使ったオフライン5ケースの成功があります。
いずれも実providerの品質やリポジトリ間の永続化の証明ではなく、この文書更新のための
再実行もしていません。

上記の疎通用実行はhead
`5606fbdc13025ed6b816470f6c64d0419f7ce7e4`で成功しました。その後の
[本体](https://github.com/moruku36/multi-ai-workflow/actions/runs/43075852872)と
[workflow・手順](https://github.com/moruku36/multi-ai-workflow/actions/runs/43075924119)の
実行は、それぞれの固定headで失敗しました。失敗laneのreceiptだけでは、
正確な原因・HTTP実数・実課金額は分かりません。費用ゼロと推測したり、予約済みの組を
再送したりしないでください。既存Alibaba adapterのMarkdown未対応もmain上では未解消です。

2026-11-12時点の計画では、失敗receiptを保全し、実際の失敗原因を診断して、修正のレビュー・検証と現在revisionの
限定的な受入を行う予定でした。中央の定期実行は、別の方針確認と実連携受入を満たすまで
無効にする方針でした。
