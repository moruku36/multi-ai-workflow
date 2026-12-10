# Central hub operations and P0 reconciliation

[日本語](review-operations.ja.md) · Design: [global review gate](global-review-design.md) · [Central hub](central-review-hub.md)

> **Status (2026-11-30): source only. Every gate is off and no real workflow run is accepted.**
> This document authorizes no spending, activation or merge.
>
> **2026-12-10:** the checked-in recurring config gates are `true` since #91, while the runtime
> switches stay unset and no recurring run is accepted; the 2026-12-06 signed pilot completed
> both lanes on one external PR. The 2026-11-30 sentence above records the earlier state.
>
> **Reviewers (owner decision, 2026-11-30):** Xiaomi `mimo-v2.6-pro` for bugs and OpenAI `gpt-6.1-terra` for
> security. Builders are declared per PR, and at least one independent reviewer is required.

## 1. P0 reconciliation: source, live and evidence

The 2026-12-06 rollout configuration enrolls `japanese-stock-data-app` for the
advisory gate. Its CI job is `lint-and-test` in `.github/workflows/ci.yml`.
The paid hub discovers eligible public repositories through the App installation.
Recurring discovery requires a PR opened after activation, addressing HUB-R5
below. The signed pilot completed both lanes on the target PR with one reservation
and four provider attempts. Its temporary key is retired. Recurring review requires
an explicit runtime switch and a new UTC cutoff. [Pilot receipt](https://github.com/moruku36/japanese-stock-data-app/runs/145926398016)

Observed on 2026-11-30 through read-only GitHub API calls.

| Item | Observation | Response |
|---|---|---|
| Hub runs | The schedule fires but every run is skipped. `CENTRAL_REVIEW_ENABLED` / `SINCE` are unset. The ledger has no checks | No reservation consumed. Activation: §4 |
| Cadence | Every 30 minutes requested; actual starts are about 5–10 hours apart | GitHub delay. Moved off minutes 0/30; cadence cannot be guaranteed |
| OIDC subject | This repository uses immutable-ID subjects (`owner@id/name@id`); the code required the name-only form | **Recurring and one-shot runs could only block.** Pinned to the immutable IDs; the old form is rejected |
| JWKS | One of four published keys has no `x5c`, which the code required | Key built from JWK `n`/`e`; all four match an independent implementation |
| PRs behind base | GitHub keeps the recorded base SHA when the base moves; two of six sampled PRs | One such PR stopped the whole run. It is now deferred alone, consuming no reservation |
| Shipping controller | The engine qualified in #71 was not wired in | Launcher switched to it; the duplicate implementation is removed |
| Protection | 76 public repositories audited; none requires the aggregate gate. Bypass actors are unknown without administration access | `protection_verified` stays false; a human reads it back |
| Single-repo review | The 2026-11-25 run recorded both lanes: 3 findings, 2 gaps, `action_required` | Evidence of the route, not of review quality |

## 2. Structure

| Pass | Entry | Access | Paid | Gates |
|---|---|---|---|---|
| review | `tools/central_review_hub.py` | Checks write, provider key, OIDC | Yes | Both config flags + `CENTRAL_REVIEW_ENABLED` + `CENTRAL_REVIEW_SINCE`, or a signed envelope |
| observe | `tools/central_review_observe.py observe` | Read only | No | `CENTRAL_REVIEW_OBSERVE=true` |
| gate | `tools/central_review_observe.py gate` | Checks write | No | `CENTRAL_REVIEW_GATE=true` + policy `gate_mode: shadow` + an enrolled repository |

Observe and gate run in a [separate workflow](../.github/workflows/central-review-observe.yml)
without the provider key, and stop if that key is present. Neither fetches source or runs
target code. Public logs carry counts and public repository names only, never the names or
IDs of private repositories.

## 3. Aggregate gate decision

The Check is `global-review/merge-gate`. **It never reports `success`**, `neutral` or `skipped`, so it cannot
satisfy a merge requirement. Its decision is `pass`, shown for a human as `action_required`, only when all of
these hold:

- The expected App's receipt matches the current base tip, head, merge base, policy and controller, its Check
  conclusion agrees with its body, and the digest its producer recorded of the identity (App, repository,
  PR, commits, policy, controller, engines, sources) equals the one being evaluated. The identity itself is not published.
- Both lanes completed, identity (engines, source manifest) is whole, findings and gaps are zero.
- There are as many distinct reviewer providers as the policy requires (2), and at least
  `minimum_independent_reviewers` (decided: 1) of them differ from every declared builder.
- Every required CI Check is an explicit `success` from the expected App, and the head contains
  the current base. A GitHub Actions Check must also be a job of the required workflow's own `pull_request`
  run on this head, and the PR may not change anything under `.github`. What that workflow runs outside
  `.github` is still the PR's own code. This system's own Checks and App never
  count as CI. **GitHub offers no immutable record of which PR and base an Actions run tested, so Actions CI is
  never enough: it always adds a `manual_required` reason.** A dedicated App's Check adds it too, unless the policy sets
  `commit_attestation`. Set that only if the Check tests the commit itself and its result does not depend on the PR or
  base it was started for; the gate does not verify the declaration. Only such a Check can lead to `pass`. Further reasons are reported for Actions when the
  workflow does not plainly limit `pull_request` to the default branch (`branches: [main]`, optional `types`, no path
  filter), the run is older than the PR or associated with another one, or the PR changed its base. They can only
  reject evidence. Called reusable workflows outside `.github` are not verified.
- The PR is not a draft, shares its head with no other PR, and is unchanged in the final readback.

A human declares builders for one head with `builder:<provider>@<first 12 digits of the head SHA>` labels on
the PR: `anthropic`, `google`, `openai`,
`xiaomi` or `human`, several for joint work. Undeclared or unknown is `manual_required`; so is
`automation`, which does not say which provider wrote the change.

| Builder | Independent reviewers | Decision (1 required) |
|---|---|---|
| `anthropic`, `google`, `human` | Xiaomi, OpenAI | Satisfied |
| `openai` (such as Codex) | Xiaomi only | Satisfied |
| `xiaomi` | OpenAI only | Satisfied |
| Both `openai` and `xiaomi` | None | `manual_required` |

A label is a trusted declaration, not proof: anyone able to edit the PR can set one. A valid one is what lets
the independence rule be evaluated at all, and each named provider is then removed from the independent count. Labels survive a push, so a label for an earlier head is ignored and the
new head is undeclared until a human labels it.

A new Check is appended only when the decision changes; earlier results are never edited.
Unreadable evidence replaces an earlier decision with `failure` while the gate can still list the PR and
read its own history; otherwise the old decision stays visible, but it was never a `success`. Fork and non-default PRs get no
Check. `success` is not an approval: a human decides the merge.

Limits: re-evaluation depends on polling, so a decision can be out of date. Requiring it for merging would
need enforcement at merge time that re-checks current evidence and fails closed; that is not implemented,
so the gate is advisory only. Webhook
ingress (P2) and the fix handoff (P3) are not implemented: host, budget and approver are undecided.

### Reviewer contract

Provider, model and key are fixed in [`tools/review_providers.py`](../tools/review_providers.py); no environment
variable, PR or policy can change them. A failed lane is never replaced by the other provider.

| | Bug lane | Security lane |
|---|---|---|
| Method | Alibaba OpenCodeReview v1.13.7 | Cloudflare guidance (method only, not the executing provider) |
| Execution | Xiaomi `mimo-v2.6-pro` / `MIMO_API_KEY` | OpenAI `gpt-6.1-terra` / `OPENAI_API_KEY` |
| HTTP attempts | At most 8 | At most 1; no retry or redirect |
| Request limit | 65,536 bytes | 196,608 bytes |
| Output limit | 2,048 tokens | 16,384 tokens, reasoning included (`reasoning_effort: medium`) |
| Response model | Exact | Exact, or `gpt-6.1-terra-YYYY-MM-DD` |

Terra does not support tool calls on Chat Completions, so it serves only the tool-free security lane.
The request sets `store: false` and a strict JSON schema. A refusal, truncation or content filter never
completes the lane. HTTP errors leave only the status number, as `provider_http_status`. By default OpenAI
does not train on API input and keeps abuse-monitoring logs up to 30 days
([official](https://developers.openai.com/api/docs/guides/your-data), checked 2026-11-30). Only public
repositories are in scope.

Cost estimate ($1 input / $5 output per million tokens, checked 2026-11-30): about $0.05 for 30k input and
4k output; about $0.15 at the request limit (assumed 65k input tokens) and output limit. Neither is measured,
and neither is an enforced monetary cap.

### Findings from the post-merge review

Post-merge review of `73cd252..686c746` by OpenAI Codex (`gpt-6.2-sol`), 2026-11-30, and its re-check of
`9492908`, which found the first fix incomplete. A third check, of `fd90d80`, required F1 to F4 and suggested F5 and F6.
A fourth, of `3dfcc0d`, required AR-R1 (an older base could supply an older controller) and suggested AR-R2
and AR-R3. The automatic-review findings (AR-1 to AR-5, RECHECK-1 to RECHECK-6, F1 to F6, AR-R1 to AR-R3) are addressed in source, with the limits stated in the
[automatic review guide](automatic-dual-review.md#resource-and-retry-limits); nothing is accepted live.
One claim in RECHECK-1 did not match this repository: its `pull_request_target` runs report the PR head as
`head_sha`. None of the fixes below is accepted live, and the hub and gate stay off:

- **GATE-R1 (from the review of that fix), closed by restriction:** a run for another PR or base could count, and
  GitHub's data cannot rule that out. Actions CI therefore always needs a human.
- **GATE-R2, fixed in source:** the hub's own receipt could be configured as CI, and a base retarget during
  evaluation went unnoticed.
- **GATE-1 (blocking), fixed in source:** App ID and Check name did not prove which CI ran. Actions Checks are now
  traced to the required workflow's run and job, and changes under `.github` need a human.
- **Builder label (from the final check), fixed in source:** a declaration survived a push by another builder. It is
  now bound to one head.
- **GATE-2 (blocking), removed by design:** an earlier `success` could outlive its evidence. The gate no longer
  reports `success`. Merge-time enforcement remains unimplemented: do not require the Check for merging.
- **GATE-3 (important), fixed in source:** the receipt's Check conclusion must agree with its body, the producer
  records the canonical identity, the gate compares it, and `builder:automation` counts as undeclared.
- **HUB-1 (important), fixed in source:** the signed one-shot envelope was passed as a step environment value,
  which the runner logs. It is now read from the event file, and the job condition uses a separate flag.

Independent checks of #86 by OpenAI Codex (`gpt-6.2-sol`), 2026-11-30, the last at `540c419` (SAFE AFTER FIXES). The
owner accepted HUB-R3A and merged that revision:

- **GATE-R4, fixed in source:** a dedicated CI App's success counted by name, App and head alone, although it may
  belong to another PR or base. It now needs `commit_attestation` in the policy.
- **HUB-R3A (low), open, accepted as a limitation:** a well-formed but wrong `APP_INSTALLATION_MASK` is not
  detected. If the token request then also fails, the token action can log the real installation ID.
- **HUB-R5 (low), fixed in source:** recurring eligibility previously used only `updated_at`. If a comment by an outsider
  advanced it, an older PR could consume a reservation. It now requires `created_at > since` in recurring discovery (#91); live acceptance pending.

## 4. Activation order (owner actions)

Confirm each stage before the next. One stage's success does not authorize the next one.

0. **Register the key:** add Actions secret `OPENAI_API_KEY` and keep `MIMO_API_KEY`. Do this before
   merging: the single-repository automatic review uses the same lane and stops before reserving without it.
1. Review and merge the PR, with `hub-offline` passing on Ubuntu. Opening or pushing a PR to
   `main` starts the existing automatic review, which is **paid**.
2. **Observe (free):** set Actions variable `CENTRAL_REVIEW_OBSERVE=true` and dispatch manually.
   First register the App's installation ID as Actions secret `APP_INSTALLATION_MASK`. It is not a credential: the token
   action can log it, and the runner masks registered secrets. Without it, or with step debug logging, all three jobs stop
   before requesting a token. A wrong value is not detected, so copy it from the installation's settings page.
   Check for `status: COMPLETE` and the counts. This also confirms App access and installation scope.
3. **One-shot review (paid, at most 9 HTTP attempts):** register a public key in
   `config/central-one-shot-trust.json` and accept one small PR with a signed envelope, following
   the [one-shot guide](central-one-shot.md). Only this accepts live OIDC, JWKS and the ledger.
4. **Gate (free):** grant the App read access to Actions, enroll one repository in
   `config/review-policy.json`, then set `gate_mode: shadow` and `CENTRAL_REVIEW_GATE=true`. Confirm with real Checks
   that the shadow evaluator does not pass failed, skipped, other-App and API-created Actions Checks of the same name.
   This says nothing about GitHub's own required Checks, which accept skipped ones. A Check of the configured dedicated
   App is accepted only with `commit_attestation`.
5. **Do not require it:** the Check never reports `success`. Requiring it would block every merge, and
   enforcement at merge time is not implemented.
6. **Recurring review (paid, at most 6 reservations a day):** set both config flags true, set
   `CENTRAL_REVIEW_SINCE` to the current UTC time, and set `CENTRAL_REVIEW_ENABLED=true` last.

One policy entry (example values; read `app_id` from the target repository's CI Check; `workflow_path` is
required for GitHub Actions, 15368, and `null` for any other App; `commit_attestation` must be `false` for GitHub Actions):

```json
{"full_name": "moruku36/example", "repository_id": 1,
 "minimum_reviewer_providers": 2, "minimum_independent_reviewers": 1,
 "required_checks": [{"name": "check", "app_id": 15368, "workflow_path": ".github/workflows/ci.yml",
                      "commit_attestation": false}],
 "accepted_controller_revisions": []}
```

When the hub's `main` advances, earlier receipts become `controller_changed`. List the revisions
that stay acceptable in the reviewed `accepted_controller_revisions`; changing that list does not
invalidate receipts.

## 5. Stopping and diagnosis

- Stop: set the relevant `CENTRAL_REVIEW_*` variable to `false`. Keep existing Checks and the ledger.
- Hub `blocked_stage`: `config`, `activation`, `controller_revision`, `launcher_provenance`,
  `controller_setup`. It is where the run stopped, not why, and names no target.
- Hub `deferred`: PRs not handled this time (behind base, closed, drafted). No reservation consumed.
- Update PRs with a lockfile often exceed the 64 KiB limit; each consumes one reservation and ends
  `SOURCE_BLOCKED_OR_UNKNOWN`. The limits are unchanged.

## 6. Verification record (2026-11-30, local)

- Offline: 104 hub tests including 50 new cases. On POSIX Python 3.14 all passed except the two that
  require OpenSSL 3; those passed on a scratch copy relaxing only the version check (OpenSSL 4.1).
  Not run on Ubuntu 24.04 at that time; all 104 later passed there on `d971018` (2026-11-29 UTC).
- Mutation: 18 single-point breakages of decisions and checks were all caught by the tests.
- OpenAI lane: with transport replaced, the real forked worker and receipt projection ran. The live API was
  not called: the response model string, strict-schema acceptance, latency and review quality are unconfirmed.
- Live reads: observe completed over 157 repositories, 156 GETs, about 54 seconds. Review and gate
  ran with writes captured in memory, through real PR fetch, limit rejection and gate decision.
  No provider call and no GitHub write was made.
- Not verified: OIDC on GitHub Actions, real App token access, real Check writes, paid lanes and
  merge refusal.
