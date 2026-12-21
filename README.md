# Multi-AI Workflow

[English](README.md) · [日本語](README.ja.md)

Human-governed AI review tooling, GitHub workflows, configuration examples and architecture notes. This repository is a set of focused tools and workflows—not a single install-and-run orchestration service.

## At a glance

| Area | What it does | Status and limits |
|---|---|---|
| **Same-repository PR review** | A credential-free PR signal queues a trusted controller from `main`. It runs a bug-review lane and a security-review lane, then publishes a receipt for people to assess. | Real runs were recorded on this repository in 2026-11. That is evidence the route ran, **not** acceptance of review quality. Current runtime settings are not represented by source files alone. |
| **Cross-repository review hub** | A central controller can review eligible public-repository PRs. Separate workflows build a coverage/protection inventory and publish an advisory aggregate gate. | Recurring paid execution requires runtime switches and separate acceptance. As of the 2026-12-10 operations record, the runtime enable switch and cutoff were unset. The gate is advisory; merge-time enforcement is not implemented. |
| **Supporting tools** | Offline checks, review handoff/receipt helpers, a standalone OpenCodeReview/MiMo connection probe, configuration examples and a retained legacy Ollama→Claude CLI. | These are distinct tools with different maturity. See [`tools/README.md`](tools/README.md) before using one. |

### Dated evidence—not a promise of current runtime state

- **2026-11-30:** seven reservations across PRs #78, #79, #80, #83 and #88 completed both review lanes on this repository. This demonstrates execution on real PRs, not review quality or finding acceptance.
- **2026-12-06:** a live read-only inventory scan found 77 eligible public repositories. A signed one-target pilot completed both lanes on one external PR with one reservation and four provider attempts; its temporary key was retired.
- **2026-12-10:** the checked-in central-hub paid gates had been set to `true` since #91, while the runtime enable switch and cutoff remained unset and recurring execution was not accepted.

Treat these as dated observations. A source setting, successful workflow, or installed GitHub App by itself does not establish current activation, full coverage, review quality, or merge protection. See [operations and evidence](docs/review-operations.md).

## Architecture

### Two review paths, separate controls

```mermaid
flowchart LR
    subgraph PR["Same-repository PR review"]
        P["PR to main"] --> S["Credential-free<br/>signal"]
        S --> C["Trusted controller<br/>from main"]
        C --> B["Bug review<br/>Xiaomi / MiMo"]
        B --> Q["Security review<br/>OpenAI + Cloudflare guidance"]
        Q --> R["Bound receipt<br/>and Checks"]
        R --> H["Human assesses<br/>findings"]
    end

    subgraph HUB["Cross-repository hub — separately gated"]
        REPOS["Installed public<br/>repositories"] -. "runtime switch" .-> CH["Central source<br/>review · paid"]
        REPOS --> INV["Coverage inventory<br/>and protection audit"]
        CH --> GATE["Shadow aggregate gate<br/>advisory only"]
    end

    H --> M["Human decides<br/>every merge"]
    GATE -. "never grants merge authority" .-> M

    classDef trusted fill:#e8f1ff,stroke:#2563eb,color:#172554
    classDef paid fill:#fff4d6,stroke:#d97706,color:#713f12
    classDef human fill:#e8f7ec,stroke:#15803d,color:#14532d
    class C,B,Q,R trusted
    class CH paid
    class H,M human
```

The two lanes use different methods and execution providers: Alibaba OpenCodeReview through Xiaomi/MiMo for bug review, and Cloudflare security guidance executed by OpenAI. **Cloudflare provides the guidance, not the model provider.** The central hub is a separate system with its own activation gates and limits.

### One PR, from signal to human decision

```mermaid
flowchart TD
    E["PR opened, updated, reopened<br/>or marked ready"] --> A{"Eligible and within<br/>the configured bounds?"}
    A -- no --> X["Stop<br/>no provider call"]
    A -- yes --> V["Re-check PR identity,<br/>base/head and daily limit"]
    V -->|valid| RES["Reserve this base/head pair<br/>reservation itself is not a provider charge"]
    V -->|invalid| X
    RES --> B["Bug-review lane<br/>Xiaomi / MiMo"]
    B --> C["Re-check binding and UTC day"]
    C -->|valid| Q["Security-review lane<br/>OpenAI + Cloudflare guidance"]
    C -->|invalid| ST["Mark incomplete or stale"]
    Q --> R["Publish receipt and Checks"]
    R --> H{"Human resolves<br/>findings and gaps"}
    H -->|fix and push| E
    H -->|accept| M["Human decides whether to merge"]

    classDef gate fill:#fff4d6,stroke:#d97706,color:#713f12
    classDef review fill:#e8f1ff,stroke:#2563eb,color:#172554
    classDef human fill:#e8f7ec,stroke:#15803d,color:#14532d
    class A,V,RES,C gate
    class B,Q,R review
    class H,M human
```

A reservation binds a review to an immutable base/head pair and prevents automatic replay. It consumes a reservation slot, but provider attempts—including failed or interrupted attempts—may be billable. Exact eligibility, size limits, retry ceilings and stale-result behavior are documented in the [automatic review guide](docs/automatic-dual-review.md). No provider result approves or merges a PR.

### Trust boundaries

```mermaid
flowchart LR
    subgraph UNTRUSTED["Pull request"]
        TEXT["Changed text<br/>treated as data"]
        CODE["PR code"]
    end

    subgraph TRUSTED["Trusted workflow"]
        CTRL["Controller from main<br/>reads review input;<br/>does not run PR code"]
        CI["Offline CI<br/>runs PR code;<br/>no provider keys"]
        OUT["Validated receipt<br/>and repository-visible Checks"]
    end

    subgraph EXT["External review providers"]
        XIAOMI["Xiaomi / MiMo"]
        OPENAI["OpenAI"]
    end

    HUMAN["Human reviewer<br/>and merge authority"]

    TEXT --> CTRL
    CTRL <-- "bounded review input / findings" --> XIAOMI
    CTRL <-- "bounded review input / findings" --> OPENAI
    CTRL --> OUT --> HUMAN
    CODE --> CI --> HUMAN
```

The review controller reads bounded source material; it does not execute PR code, install its dependencies, or run its hooks. Offline CI is separate and has no provider credentials. Receipts and Checks are visible to repository readers, so findings still require human handling. Provider calls may incur costs; there is no enforced dollar cap.

## Repository map

| Path | Purpose |
|---|---|
| [`tools/`](tools/README.md) | Review controllers, adapters, policy/receipt helpers, diagnostics and retained legacy tools. |
| [`tests/`](tests/) | Deterministic offline and regression tests; the `hub-offline` workflow does not call providers. |
| [`.github/workflows/`](.github/workflows/) | PR signal/controller, central review and observe/gate workflows, plus offline checks. |
| [`config/`](config/) | Central hub activation/trust and review-policy files. |
| [`configs/`](configs/) | Reusable, tool-specific setup examples; distinct from the central runtime policy. |
| [`docs/`](docs/) | Design, operating contracts, setup instructions, dated evidence and archives. |
| [`.agents/skills/security-audit/`](.agents/skills/security-audit/) | Repository-local security-review guidance and validation material. |
| [`assets/`](assets/) | Supporting diagrams and dated visual snapshots. |

The PR-review controller is split into focused modules: `automatic_dual_review.py` coordinates a run, `review_admission.py` controls reservation eligibility, `review_lane_worker.py` isolates lane execution, and `review_response.py` rebuilds provider replies. OCR failure reporting is separated into `ocr_review_diagnostics.py` and `ocr_failure_diagnostics.py` so only bounded, allowlisted diagnostics cross the failure boundary. The cross-repository path is separate: `central_review_hub.py` handles paid source review, while `central_review_observe.py` handles the unpaid inventory and advisory gate.

## Where to go next

- **Understand the design and roadmap:** [global review design](docs/global-review-design.md) · [PR review contract](docs/pr-review-pipeline.md)
- **Use the existing PR reviewer:** [automatic review limits and setup](docs/automatic-dual-review.md) · [review tools](tools/README.md)
- **Understand the cross-repository hub:** [operations and evidence](docs/review-operations.md) · [hub design and limits](docs/central-review-hub.md) · [one-target pilot](docs/central-one-shot.md)
- **Explore team roles and routing:** [AI team](docs/ai-team.md) · [routing guide](docs/routing-guide.md) · [handoff templates](docs/handoff-templates.md)
- **Review historical records:** [archive index](docs/archive/README.md) · [changelog](CHANGELOG.md)

Configuration and documentation do not grant spending authority, source-sharing permission, GitHub write access, workflow activation, or merge authority. Keep dated evidence separate from current runtime state, resolve review findings, and retain a human decision for every merge.
