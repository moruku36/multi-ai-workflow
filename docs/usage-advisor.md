## Local usage advisor

### Use a Watch v1 export

Export JSON from the browser with the intended observations; manual edits can be browser-local. Keep both files private outside Git. No login, sync, dashboard writes or dispatch. Without local policy, only status is reported. Supply permissions, builder and run events only through local policy in the schema below with empty `quota`. Watch totals are not per-task events.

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

- `version: 1`, `items` array. Only the ID pairs above count, never API balances, names or notes. Each `kind: quota` row requires an integer `value` from 0 to 100, `direction` (`remaining` or `used`) and `observed` (ISO timestamp with seconds and timezone). A non-null `reset` must be a future timestamp.
- Both windows must be valid and at most one hour old. Missing or invalid means `unknown`; old or future means `stale`. Exporting does not refresh an observation. Confirm the source separately. Duplicate keys or recognized IDs, invalid policy or unsupported version: exit 2. Each file is limited to 256 KiB.

### Manual snapshot

Run `python3 -IB tools/usage_advisor.py < snapshot.json` from the repository root. Keep the input journal outside Git and restrict access. Supply anonymous labels and numbers only, never credentials, logs or prompts. The tool reads stdin only; it neither polls accounts nor stores events. Append each completed run to your own `events` array once. The report only covers supplied events.

Synthetic example (POSIX shell; use actual observation times for real snapshots):

```sh
python3 -IB tools/usage_advisor.py <<EOF
{"allowed":["claude","codex","gemini"],"builder":"claude",
 "quota":[{"provider":"claude","observed":$(date +%s),"windows":{"session":62,"week":35}},
          {"provider":"codex","observed":$(date +%s),"windows":{"week":20}},
          {"provider":"gemini","observed":$(date +%s),"windows":{"day":54}}],
 "events":[{"id":"run1","task":"demo","provider":"claude","input":120,"output":30}]}
EOF
```

Expect `develop=claude`, `review=gemini`, a `low` warning for Codex and 150 tokens for `demo`. These are suggestions, not approvals. `auto_switch` and `paid` are always false: no dispatch, paid fallback, billing calculation or control over other tools.

- `allowed`: ordered, unique subscription candidates already approved for this task; use `[]` if none. A named `builder` pins development even if blocked (`develop=null`). With `builder=null`, suggest the highest eligible remainder. Review excludes the named or suggested builder. Ties follow list order. If no candidate qualifies, return `null`.
- `quota`: at most one observation per provider. Use Unix seconds and integer **remaining** percentages (0–100) for all applicable windows measured together. Never refresh a timestamp without rechecking. Omit incomplete observations. Missing (`unknown`), future or older than 3600 seconds (`stale`), zero (`exhausted`) and 1–20% (`low`) are ineligible. The minimum across windows controls eligibility. Percentages do not measure comparable work capacity.
- `events`: unique run IDs across the snapshot, grouped by task and provider. Count normalized non-overlapping input and output tokens once; do not infer quota or price from totals. Use unsigned 64-bit integers for counts and timestamps. IDs, tasks and window labels match `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`. Use exactly the example fields. Invalid UTF-8 JSON, repeated keys, extra fields or more than 256 KiB fail with exit 2 and `invalid snapshot`.
