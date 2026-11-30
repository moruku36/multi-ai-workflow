# Tools: Legacy Ollama + Claude Review CLI

[English](README.md) | [日本語](README.ja.md)

> **Legacy:** the Ollama→Claude API pipeline is not a normal path in the current workflow. This page documents retained code, not an active orchestration service.

`pipeline.py` can draft with local Ollama and send a review request through the Claude API. It is retained for legacy/reference use.

## New standalone connection entry point

`ocr_mimo_connection.py` probes a pinned OpenCodeReview CLI/MiMo connection. A real-CLI local mock round trip is verified; live connectivity, actual code review and quality acceptance are not. See [instructions and limits](../docs/ocr-mimo-standalone.md). The legacy pipeline is unchanged.

## Two-review handoff (not automatic execution)

`dual_review.py` prepares a same-base/head Alibaba + Cloudflare handoff and checks recorded lane status. The complete pinned Cloudflare skill is repository-local. This tool invokes neither reviewer. See [setup, limitations and remaining adapters](../docs/dual-review.md).

## Automatic review

`automatic_dual_review.py` is the PR controller. `review_admission.py` decides who may spend and keeps the daily ledger, `ocr_local_replies.py` answers the CLI's question of how to group files without a model call (`ocr_` stands for OpenCodeReview), `review_response.py` rebuilds provider replies before the CLI sees them, and `review_lane_worker.py` runs each lane in a process that is killed at its deadline. See [limits and activation](../docs/automatic-dual-review.md).

## Central hub

`central_review_hub.py` (paid review) and `central_review_observe.py` (unpaid ledger and shadow gate) are off by default. See [operations](../docs/review-operations.md).

## Current routing context

- For code changes, select an appropriate Codex, Claude Code, or Antigravity route per the [routing guide](../docs/routing-guide.md).
- For local text, Windows Open WebUI/Ollama has had a user-operated response check; a Mac local setup has also returned responses. These checks do not establish automatic orchestration.
- Dottie, AI Governance Control, and AIteamBridge have different PM, handoff/evidence, and local capacity/router/transport responsibilities. Bridge live quota retrieval and autonomous dispatch remain unverified.
- Independent review uses a tool different from the builder when warranted. Claude Code commonly uses Sonnet 5.5; Opus 5.5 is for hard work.

## Legacy CLI modes

1. `chain`: draft locally with Ollama, then request a Claude API review.
2. `clean`: draft locally with Ollama only.
3. `review`: request Claude API review only.

The historical review model configured by this legacy script may not match current product availability or operating choices. Verify before use; do not infer a subscription entitlement from API configuration.

```bash
export ANTHROPIC_API_KEY="your-api-key"
python tools/pipeline.py proposal.md --mode review -o review_report.md
```

Only use the Ollama setup when intentionally using this legacy path; see [`configs/level1-ollama/`](../configs/level1-ollama/).
