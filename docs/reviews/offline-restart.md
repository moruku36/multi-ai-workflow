# Offline restart trace / オフライン復旧テスト

> **Scope / 対象範囲** — The report below covers the original trace and YAML step at `c44febe1752db98982c78ebd8647ffc338f0de81` only. The comparison now lives in `tests/check_hub_operational.py` under the existing CI job. The previous verdict does not cover this port. Verify the historical hashes against the commit above, not the current working tree.
>
> 以下は移行前のトレースとYAMLに対する記録です。固定値の比較は既存CIが実行する `tests/check_hub_operational.py` に移しました。移行後の合格を意味しません。末尾のハッシュは上記コミットで照合してください。

**Functional review: PASS.** No blocking logic errors in the trace or the new CI step.
This is not the repository's two-provider PR review or permission to merge.

2026-12-30 JST · Antigravity CLI 1.6.5 · requested `gemini-4-neon-high` (high).
The CLI returned a verdict but did not echo the model identifier.

## What was checked

- HE and PE each record 13 observations. The old owner stops after an ingest error.
  A replacement retains the store identity. Incomplete evidence and a spent request
  keep it closed. Fresh evidence advances the generation before polling resumes.
- The CI step checks the exact stdout bytes against separate frozen digests for
  normal and `neg` modes. A child failure, identical outputs or either mismatch fails the step.
- In local execution both digests matched. Swapping the two modes in an isolated copy
  caused both comparisons to fail. The negative control changes the displayed token
  at HE step 8; it does not inject a duplicate reservation.

The test replaces an owner inside one process. It assumes the fixture interfaces and
spies remain valid. It does not simulate a machine restart or live GitHub traffic.

## Optional follow-ups

1. Retain a bounded, sanitized child diagnostic on failure without changing stdout.
2. Assert directly that the negative token substitution changed the observation.
3. Check recovery's return value against the expected closed state and document
   dependencies on private fields and header ordering.

## 日本語

独立機能レビューは合格。取込失敗後に停止し、同じ記録を使う後任が不十分な証拠や
使用済み要求では再開せず、新しい証拠で世代を進める過程を、HE・PE各13段階で確認した。
ローカルでは通常・負対照の出力が別々の固定値に一致し、両者を入れ替えた場合は拒否された。
負対照はHEの8段階目の表示だけを変更する。実際の二重予約やOS再起動の試験ではない。
任意の改善は、失敗時の診断情報の限定出力、負対照の置換確認、復旧の戻り値と依存条件の明示。
正式な2系統のPR審査とマージ判断は別に行う。

## Reviewed files / 対象ファイル (SHA-256)

From the repository root / リポジトリのルートから照合:

```text
6a895fa0a5839bab362de47aacdc923cdd61f9b3dac374a8f8ae2a1aa114cf43  tests/restart_trace.py
81cb7778fa9ac1a5e077176e03a5d8f53fce6c6cf66c01637027756bc1b8036f  .github/workflows/hub-offline.yml
```
