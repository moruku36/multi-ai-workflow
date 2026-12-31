## ローカル利用枠アドバイザー

### ウォッチの v1 出力を使う

手入力はブラウザーごとに異なる場合があります。対象のブラウザーで「JSONをダウンロード」を選び、両ファイルを Git 管理外で非公開に保管します。ログイン、同期、ウォッチの変更、モデル実行は行いません。ポリシーなしでは状態表示のみです。許可、開発担当、実行履歴は下記形式で `quota` を空にしたローカルポリシーだけから取得します。ウォッチの累計は案件別実績に含めません。

```sh
python3 -IB tools/watch_advisor.py < watch.json
python3 -IB tools/watch_advisor.py --policy policy.json < watch.json
```

`policy.json`:

```json
{"allowed":["claude"],"builder":"claude","quota":[],"events":[]}
```

| Provider | Week | Short |
|---|---|---|
| Claude Code | `claude-week` | `claude-session` |
| Codex | `codex-week` | `codex-short` |
| Antigravity Gemini | `antigravity-gemini-week` | `antigravity-gemini-short` |

- `version: 1`、`items` 配列。表のIDの組だけを使い、API残高、名称、メモは使いません。各 `kind: quota` 行には0～100の整数 `value`、`direction`（`remaining` または `used`）、`observed`（秒と時間帯を含むISO日時）が必要です。`reset` が null でなければ未来の日時が必要です。
- 両期間とも有効で観測から1時間以内が条件です。欠落・無効は `unknown`、古い観測・未来の観測は `stale`。再出力しても観測時刻は更新しません。出典は別途確認してください。キーや対象IDの重複、不正なポリシー、未対応バージョンは終了コード2。各ファイルは256 KiBまでです。

### 手動スナップショット

リポジトリ直下で `python3 -IB tools/usage_advisor.py < snapshot.json` を実行します。入力台帳は Git 管理外でアクセスを制限し、匿名ラベルと数値のみ記録してください。認証情報、ログ、プロンプトは含めません。標準入力を読むだけで、アカウント照会や履歴保存は行いません。完了した実行を手元の `events` 配列に一度ずつ追記します。入力した分のみ集計します。

架空の例（POSIX シェル。実データには実際の観測時刻を使用）：

```sh
python3 -IB tools/usage_advisor.py <<EOF
{"allowed":["claude","codex","gemini"],"builder":"claude",
 "quota":[{"provider":"claude","observed":$(date +%s),"windows":{"session":62,"week":35}},
          {"provider":"codex","observed":$(date +%s),"windows":{"week":20}},
          {"provider":"gemini","observed":$(date +%s),"windows":{"day":54}}],
 "events":[{"id":"run1","task":"demo","provider":"claude","input":120,"output":30}]}
EOF
```

結果は `develop=claude`、`review=gemini`、Codex は `low`、`demo` は150トークンです。推薦は承認ではありません。`auto_switch` と `paid` は常に false。実行、課金経路への切替、料金計算、他ツールの制御はしません。

- `allowed`：この案件で承認済みのサブスク候補を重複なしで優先順に指定。候補なしは `[]`。`builder` 指定時は開発担当を固定し、対象外なら `develop=null`。`builder=null` なら対象中で残率最大の候補を推薦します。レビューは指定または推薦した開発担当を除外。同率ならリスト順、該当なしは `null` です。
- `quota`：各社1観測まで。Unix 秒と、同時に確認した全対象期間の**残り**割合（整数0～100）を指定。再確認せず時刻を更新しないでください。不完全な観測は省略します。未観測（`unknown`）、未来または3600秒超（`stale`）、残り0（`exhausted`）、1～20%（`low`）は推薦しません。複数期間では最小残率を使います。会社間で同じ割合が同じ作業量を示すわけではありません。
- `events`：台帳全体で実行IDを一意にし、案件・会社別に集計。重複を除いた入出力トークンを一度だけ計上します。消費数から残枠・料金は推定しません。件数・時刻は符号なし64ビット整数。ID、案件、期間ラベルは `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`。項目は例と同一です。不正な UTF-8 JSON、キー重複、余分な項目、256 KiB 超過は `invalid snapshot` で終了コード2になります。
