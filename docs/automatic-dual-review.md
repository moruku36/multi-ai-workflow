# Automatic Alibaba + Cloudflare-guided PR review

[日本語](automatic-dual-review.ja.md)

> **2026-11-30 update (source, not accepted):** the security lane now executes on OpenAI `gpt-6.1-terra`. It also
> needs the `OPENAI_API_KEY` secret; if either key is missing, the run stops before reserving.
> [Reviewer contract](review-operations.md#reviewer-contract). Same-provider and MiMo statements below are dated records.
>
> **Later on 2026-11-30:** this version was activated. As of #88, all seven reservations of that day completed both
> lanes, each with findings or gaps. Review quality, the daily stop and the deadline kill are not accepted live.
>
> **2026-12-30 (source, not accepted live):** both this controller and the central hub now use one bounded route.
> The descriptions below of the CLI's review loop, `local_replies`, the 64 KiB before/after source limit and the
> rejection of all of `.github/` record the earlier route. See [Bounded route](#bounded-route).

## Bounded route

- The pinned CLI no longer runs a review. It only names the rule for each changed path (`delegate rule`), in an
  empty repository. A missing, repeated or extra path stops the run.
- MiMo gets fixed batches without tools: each file's rule, its full diff and a few nearby lines. One request per
  batch, no retry and no fallback to the earlier loop. Each reply must list exactly the paths of its batch.
- Batches keep related code, tests and docs (including translations) together where possible, using file names and
  changed paths cited in changed lines. This is best effort: it never adds a request or changes a limit, and
  path order is kept when grouping does not help.
- The prompt asks MiMo to check shown tests, docs and error handling, give evidence, omit claims it refutes and put
  uncertainty in `unresolved`. This is guidance, not a guarantee: findings and gaps in an accepted reply are not
  filtered by quality, so they still need human review.
- The prompt also states the reply format: one JSON object without Markdown and with exactly four fields. These are the
  batch's exact `batch_id`, every path once in `reviewed_paths` (deleted files too), `findings` and `unresolved`, with
  `[]` when either of the last two is empty. The `batch_id` is our own digest and the only value that varies in the
  system message; paths, diffs and context stay in the user message as untrusted data.
- If a MiMo reply fails validation, the lane stops before the next batch, with no retry and no repair of the reply. At
  `failure_stage: output_coverage` only, its diagnostics can add one fixed `coverage_reason`:
  - Response: `envelope_json`, `envelope_shape`, `model`, `choices`, `finish_reason`, `message`, `refusal`, `tools`,
    `content`
  - Report: `report_json`, `report_shape`, `report_keys`, `batch_id`
  - Paths: `paths_type`, `paths_duplicate`, `paths_extra`, `paths_missing`
  - Items: `gaps`, `findings`
  - All batches together: `reply_count`, `plan_coverage`, `findings_limit`, `gaps_limit`

  It names the first check that failed, not the cause, and holds no reply text or paths. Replies rejected earlier, by
  the relay, stop at another stage without it. The security lane never has it. The prompt format and these codes are for
  offline checks so far; no live run has shown that they reduce failures.
- Path, size, attempt and time limits of both lanes are checked before any provider call. At 30 seconds per request,
  this controller can plan at most 5 batches; the ceiling of 8 attempts is unchanged. A file whose diff does not fit in
  one request blocks the review; nothing is cut.
- Large files with a small diff are reviewable, because whole files are neither read nor sent. The limits of 20
  paths and 64 KiB of original diff remain.
- Files directly in `.github/workflows/` are reviewed as data, never used as configuration. Other control paths,
  binaries, symlinks, submodules and executable files are still rejected.
- The receipt records `review_mode`, the manifest of the original blobs and the covered paths. Coverage is what was
  sent and what the model says it reviewed. It is not proof of review quality.
- GitHub can deliver a signal without its PR. The controller then reads that same signal run once more, by its id. It
  continues only if the run's identity is unchanged and it names exactly one PR, which must pass every usual live
  check and still be on the signal's branch. It never searches by branch or commit and never retries. The PR, base
  and head verified first are pinned for the rest of the job; if they move, the run stops. This recovery is checked
  offline only and is not accepted live.
- Two early stops print a fixed line in the run log. `Review not started: signal_unbound` means that no single PR could
  be bound to the signal, even after that read; the controller does not guess one. `Review not started: pr_closed`
  means that the matched PR was already closed. Neither is an approval, and neither stop writes a receipt.
- Merging early can cause either stop, and recovery does not review a closed PR. A successful
  `Dual review PR signal` run only means that the notification was sent; it is not a review. Before merging, wait until
  `dual-review-receipt` is completed for the current base and head, then finish the human checks: resolve its findings
  and gaps, and confirm independence and acceptance. A missing or unfinished receipt means not reviewed. This is a
  working rule: the controller does not block a merge.
- If a changed control path is rejected, the receipt stays `PREFLIGHT_REJECTED` and adds `source_reason: control_path`
  and `next_action: separate_independent_review`. Arrange a separate independent review of the same base and head.
  It is not started automatically, and this is not a retry. Files directly in `.github/workflows/` remain reviewable.
- If a reservation step fails, the receipt stays `RESERVATION_FAILED_OR_UNKNOWN` and adds `reservation_stage`:
  `receipt_lookup`, `receipt_create`, `receipt_readback`, `ledger_create` or `ledger_readback`. This names the step
  that stopped, not the cause, and holds no error text. The Check or ledger entry may still exist, so reconcile by
  hand. No provider is called, and the reservation is neither completed nor replayed automatically.
- Only one GitHub read is retried on failure: reading back the receipt Check that this run just created. If it times
  out, or returns 404, the same id is read once more; only a 404 waits 1 second first. Both cases share one limit of
  2 reads in total. A 404 here does not prove a propagation delay. A 403, any other error, a mismatch or a failed
  second read stops the run. Writes, other reads, provider calls and the workflow are never retried.
- Only if that readback fails, the receipt also adds `receipt_readback`: `attempts` (reads made, 1 or 2), `reason` (why
  the last read failed) and, only after a second read, `first` (why the first one failed). The codes are fixed:
  `http_401`, `http_403`, `http_404`, `http_429`, `http_5xx`, `http_other`, `timeout`, `transport` (connection failure),
  `invalid_response` (unreadable reply), `mismatch` (the reply is not the expected reservation) and `unexpected`. They
  classify what was observed, not the root cause, and hold no error text, headers or reply values. A readback that
  succeeds on the second read is not recorded. The retry and these codes are checked offline only, not accepted live.

## Current state — 2026-11-12

The implementation is on main and repository PR review is activated. A
[bounded smoke run](https://github.com/moruku36/multi-ai-workflow/actions/runs/43008525402)
succeeded, but the later reviews for [#49](https://github.com/moruku36/multi-ai-workflow/pull/49)
and [#50](https://github.com/moruku36/multi-ai-workflow/pull/50) recorded
`INCOMPLETE`, with both lanes `FAILED_OR_UNKNOWN`. Merging those PRs did not
turn failed reviews into successful evidence or activate the
[central review hub](central-review-hub.md), whose two config gates were false on 2026-11-12. The recurring rollout enables both in source. Operators set a fresh UTC cutoff and then enable `CENTRAL_REVIEW_ENABLED` as described in [operations](review-operations.md).

## What runs

Opening, updating, reopening, or marking a same-repository PR by a human account ready against main runs, whether or not the review is activated, a signal with no checkout, credentials, artifacts or cache. Its successful first attempt queues the trusted default-branch reviewer via `workflow_run`. The reviewer re-reads the PR from GitHub; an absent (after the single recovery read [above](#bounded-route)), ambiguous, stale, draft, fork or bot (such as Dependabot) association stops before provider calls. The existing review cap, deduplication and GitHub Check are unchanged. This trigger migration requires a hosted test after merge; an offline test cannot establish GitHub delivery behavior.

Historical lane description (see the provider update above):

1. Pinned Alibaba OpenCodeReview v1.13.7, using MiMo mimo-v2.6-pro through the
   existing bounded relay, with only task_done/code_comment tools enabled.
2. A separate MiMo source-only reviewer supplied the pinned Cloudflare
   security-audit SKILL, ATTACK-CLASSES and VALIDATION-AND-REPORTING companions.
   This executes the OSS guidance, not the full six-phase audit. No tools,
   independent verifier, target execution or full-coverage claim.

Both receive the actual merge-base/head change, not synthetic fixture results.
Both use Xiaomi/MiMo; they are two methodologies, NOT independent providers.
The receipt binds original diff hash and immutable revisions. Alibaba inspects a
disposable before/after source snapshot of the changed regular text blobs;
commit metadata and unchanged repository context are outside its coverage.
Deletion-only, executable-mode, binary, symlink, submodule, oversized or unsupported
changes can be blocked rather than silently accepted. Limits are 20 paths,
64 KiB original diff and 64 KiB cumulative before/after source. Any path part that
starts with a dot, contains `opencodereview`, or is `config.json` / `rule.json` is
rejected, because the pinned CLI loads project rules from the reviewed tree. This
includes `.github/`: such PRs need another independent review.

## Setup and revalidation

As of 2026-11-30 this version is not activated here; the activation described above
was of the earlier version. Live acceptance of this version remains outstanding.
(Written before the activation noted at the top.)

1. Review and merge the implementation. The workflow uses the version on main;
   it cannot validate itself on its installation PR.
2. Set the repository Actions secrets MIMO_API_KEY and OPENAI_API_KEY using
   GitHub Settings → Secrets and variables → Actions. Do not commit them.
3. Set repository variable AUTOMATIC_REVIEW_ENABLED to true after accepting the
   recurring-call limits below. No authentication or variable settings are
   changed by these instructions.
4. Open/update a small PR and inspect both lane receipts and the check on its
   exact head. A single successful smoke run does not establish general
   coverage or recovery from later failures.

Once a signal is delivered, every run adds a `dual-review-run` Check to the PR's head: in progress
at the start, then success, failure or cancelled. Missing activation or secrets, rejections and
crashes therefore show on the PR. It is execution status only; the result is `dual-review-receipt`.
No such Check appears if GitHub never delivers the signal, if a newer run replaces one that was
still waiting, or if creating the Check fails: treat its absence as not reviewed. Drafts
are not reviewed until they are marked ready. Fork PRs are skipped and never spend:
only same-repository heads, which already required write access, are reviewed. PRs to other base branches and
local uncommitted edits are not covered. No schedules, push trigger or auto-merge.

## Resource and retry limits

Per eligible event: Alibaba at most 8 HTTP attempts (including failures), 64 KiB
request body, 2,048 output tokens/request; Cloudflare at most 1 HTTP attempt,
192 KiB request body, 16,384 completion tokens including reasoning. Socket timeouts
are 30s (MiMo) and 180s (Terra), the Alibaba process 150s, the entire job 10min. The pinned CLI would ask the model how to group
four or more files and could spend the eight attempts on many small groups; the relay answers that
grouping question itself, by size only, and skips the separate plan when there is more than one
group. Both are recognized by the exact pinned prompt, are not sent or charged, and are counted as
`local_replies` in the receipt. A comment the CLI cannot locate still costs an extra attempt. Each
lane runs in a worker that removes the GitHub token and the other provider key from its
environment (a fork does not isolate memory) and is killed with its children after
175s (MiMo) or 185s (Terra). A request already sent when a worker dies may still be billed.
No upstream retries or redirect following. The security request size is checked before
reserving. At most 30 reservations are made per UTC day (raised from 6 by the owner on 2026-11-30;
the central hub keeps its own limit), in a ledger of Checks on a fixed
commit of main; an incomplete listing stops the run. Principals with Checks write access
could alter that ledger, so it is a guard against accidents and outsiders, not against
repository writers. There is NO enforced dollar cap. Repository
activation explicitly enables recurring paid calls; use provider billing limits
for a monetary ceiling. Stop activation by setting AUTOMATIC_REVIEW_ENABLED=false. Keep the earlier
`DUAL_REVIEW_ENABLED` false: GitHub can rerun older runs with their original code, which
lacks these guards, for 30 days. No reservation is made in the last 15 minutes of a UTC day.

A durable check-run reservation precedes any model call. The repository-wide
concurrency group serializes reservations. Same base-tip/head is never
automatically replayed, even after partial failure. Reruns of this version never spend, and
the marker is read back before any call. The PR is read again before reserving and
before each lane; if it moved, closed or fell behind main, unsent lanes are `NOT_STARTED`.
These are point-in-time reads: a change after the last one is found only at the end, and
the result is `STALE`. "Behind main" means that the base recorded in the PR is not the current tip of main. Such a PR
stops before spending; update it first. The check does not prove that the head contains that tip. The
no-replay guarantee lasts as long as GitHub retains the Check and lists it. A lost
reservation response, interruption or unknown model result requires manual
reconciliation; do not erase the marker or blindly rerun. A new head/base pair
gets its own reservation if admitted; only provider attempts may be billed. GitHub may coalesce pending concurrency jobs during
rapid updates; only the latest surviving head is guaranteed to be scheduled,
not every transient commit. Base-only branch movement does not itself trigger
a run; update the PR to obtain a fresh binding.

## Results and trust

The Check is completed only after its receipt is uploaded; if that fails it stays in
progress. It is point-in-time evidence: main or the PR can move right after the last read, so
compare base and head again before relying on it. The dual-review-receipt check is failure for partial/stale results, action_required
for findings or validation gaps, and success only for two completed source-only
reviews with no recorded findings/gaps. Success is NOT quality acceptance,
independence verification, finding adjudication or merge authority.
The workflow itself also fails when execution is incomplete.
An always-attempted, seven-day Actions artifact holds the JSON receipt; no raw
model text is printed to CI logs or posted as comments. Artifacts inherit repo
Actions visibility: findings are repository-visible, not private host reports.
No private local reports are uploaded. No branch-protection policy is changed.

The controller, skill and dependencies come from the running workflow's own revision
on main, not from the PR's recorded base, which may predate these guards; PR blobs are fetched and read with Git object APIs only. No PR checkout,
hooks, custom tools, dependencies, tests or builds run. The controller holds both
provider keys and each lane worker uses its own; the CLI receives neither, only a one-run loopback bearer token and
a small environment allowlist. Model-directed filesystem/search tools are
disabled. Provider errors and arbitrary model content are not echoed.

## Verification state

Four earlier selected offline cases passed: real-diff extraction,
unsupported-input rejection, the pinned CLI loopback path and duplicate/unknown
reservation refusal. The central coordinator separately has five passing mocked
offline cases. These are not evidence of live provider quality or cross-repository
durability, and were not rerun for this documentation update.

The smoke run above succeeded at head
`5606fbdc13025ed6b816470f6c64d0419f7ce7e4`. Later
[core](https://github.com/moruku36/multi-ai-workflow/actions/runs/43075852872)
and [workflow/docs](https://github.com/moruku36/multi-ai-workflow/actions/runs/43075924119)
runs failed at their own immutable heads. Their failed-lane receipts do not
establish the precise failure cause, actual HTTP count or bill. Do not infer
zero cost or retry the reserved pairs. The existing Alibaba adapter's unsupported
Markdown handling is still unresolved on main.

The 2026-11-12 plan was to preserve failed receipts, diagnose the actual lane failures, review and
verify the repair, and perform bounded current-revision acceptance. The plan kept central
recurring execution disabled until its separate policy and live acceptance gates
were satisfied.
