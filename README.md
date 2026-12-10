# Multi-AI Workflow

[English](README.md) · [日本語](README.ja.md)

Practical architecture, source-only PR review tools and configuration templates for a human-led AI development team.

> **Next development entry point: [Global PR review — detailed design](docs/global-review-design.md)**
> Japanese engineering specification: [全リポジトリPR品質ゲート](docs/global-review-design.ja.md).
> Implementation was planned from **2026-11-18 JST**. This documentation does not activate anything.
>
> **2026-11-30:** P0 reconciliation, the P1 aggregate gate and the P2 ledger/protection audit are in source (all gates off, no real workflow accepted). [Operations and activation order](docs/review-operations.md)

## What exists / what is next

On 2026-12-06 the central inventory completed a live read-only scan and found 77 eligible public repositories.
The signed pilot completed both review lanes on [an external PR](https://github.com/moruku36/japanese-stock-data-app/pull/8), with one reservation and four provider attempts. The diagrams below describe the 2026-11-30 snapshot.
See the [scan](https://github.com/moruku36/multi-ai-workflow/actions/runs/47599536516), [pilot run](https://github.com/moruku36/multi-ai-workflow/actions/runs/47600177647) and [rollout procedure](docs/review-operations.md).

| Area | Source and evidence on 2026-11-30 | Next step at that date |
|---|---|---|
| PR review | The bug lane (Alibaba OpenCodeReview) uses Xiaomi `mimo-v2.6-pro`; from the 2026-11-30 source the security lane (Cloudflare-guided) uses OpenAI `gpt-6.1-terra`. On 2026-11-30 (as of #88) all seven reservations, on #78, #79, #80, #83 and #88, completed both lanes, each with findings or gaps for a human. That shows the wiring works on real PRs; review quality is not accepted. | Measure review quality. PRs that delete or move files can fail after being paid for. At least one reviewer provider must differ from the builder. |
| Central hub | Polling controller, reservations, signed one-target, unpaid coverage/protection ledger and shadow aggregate gate source exist. Checked-in recurring config gates are false; runtime variables are unset (2026-11-30). Fixes to the gate and hub from independent reviews are in source (#85, #86), with a [known limitation](docs/review-operations.md#findings-from-the-post-merge-review). | Accept on real workflows [in order](docs/review-operations.md#4-activation-order-owner-actions). Webhook ingress is not implemented. |
| Merge protection / repairs | Human merge policy exists; all-repository enforcement and bounded repair automation are not accepted as live. | One-repository no-write gate first; repository enrollment/protection next; human-approved fixes before automation. |

Source baseline, historical discrepancies and outstanding acceptance are in the [reconciliation matrix](docs/global-review-design.ja.md#2-現状の照合sourceとliveを分ける). Neither an App installation nor a green lane alone proves every PR is protected.

## Architecture

### What is running

```mermaid
flowchart LR
    P["Pull request in this repository"] --> R["RUNNING<br/>Automatic review"]
    P --> C["RUNNING<br/>Offline CI"]
    R --> M["Human decides the merge"]
    C --> M
    Q["Other public repositories<br/>with the App installed"] -.-> H["OFF<br/>Central hub"]
    Q -.-> B["OFF<br/>Coverage ledger and protection audit"]
    Q -. "enrolled only" .-> G["OFF<br/>Shadow gate (advisory)"]
    H -. "receipts" .-> G
    G -.-> M
    E["NOT BUILT<br/>Webhook"] -.-> H
    L["NOT BUILT<br/>Merge-time enforcement"] -.-> M
    R -.-> F["NOT BUILT<br/>Automatic fix handoff"]
    classDef live fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef off fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef none fill:#f3f4f6,stroke:#6b7280,color:#374151,stroke-dasharray:4 3
    class R,C live
    class H,B,G off
    class E,L,F none
```

Text version: the automatic review and the offline CI run for this repository. Three parts for other public repositories exist in source but are off, each with its own scope. The central hub would review ready pull requests from the same repository to the default branch that were opened after its cutoff. The coverage ledger and protection audit would list the installation, audit the eligible repositories and classify their open pull requests, including those the hub excludes. The shadow gate would look only at explicitly enrolled repositories, publish on same-repository pull requests to the default branch, and read hub receipts as evidence, reporting when there is none. The webhook, merge-time enforcement and automatic fix handoff are not built. A human decides every merge by policy. State as of 2026-11-30.

### One pull request, step by step

```mermaid
flowchart TD
    P["PR opened, pushed,<br/>reopened or marked ready"] --> S{{"Human author, ready,<br/>this repository, base main?"}}
    S -- no --> N["Not reviewed<br/>no provider call"]
    S -- yes --> V{{"Switch on, signal, keys,<br/>paths and sizes valid,<br/>PR binding still matches,<br/>recorded base is<br/>the tip of main,<br/>daily limit not reached?"}}
    V -- no --> X["Stopped<br/>no provider call"]
    V -- yes --> B["Reserve this base and head<br/>not itself a charge"]
    B -- "re-check PR binding and day" --> A["First: bug lane<br/>Xiaomi, at most 8 attempts<br/>may be billed"]
    A -- "re-check PR binding and day" --> T["Then: security lane<br/>OpenAI, at most 1 attempt<br/>may be billed"]
    T --> K["dual-review-receipt Check"]
    K --> H{{"Human judges findings"}}
    H -- "fix and push" --> P
    H -- accept --> M["Human authorizes the merge"]
```

Text version: only a ready pull request by a human account in this repository, against `main`, is considered. Before reserving, the run checks the switch, the first-attempt signal, the pinned CLI and skill, the keys, the paths, the source and request sizes, that the PR is still open with the same repository, target branch, base and head, that its recorded base is the current tip of `main`, and the daily limit. The recorded base does not prove that the head contains that tip; the review covers the changes since the merge base. One reservation, never replayed, is then made for that exact base and head. A reservation is a Check and a ledger entry. It uses one of the day's 30 places but is not itself a charge; every provider attempt may be billed, even a failed one. The lanes run one after the other. Before each, that binding and the UTC day are checked again, and a lane whose check fails is not started. A failure of the first lane does not itself stop the second. A failed, unstarted or stale lane makes the result a failure. A new push can start another billable review if it is admitted. [Limits in full](docs/automatic-dual-review.md#resource-and-retry-limits).

### Where code and keys go

```mermaid
flowchart LR
    subgraph U["PR, untrusted"]
        D["Changed text files"]
    end
    subgraph T["Runs code from main"]
        C["Review controller<br/>reads files,<br/>never runs them"]
        K["Both provider keys<br/>each lane worker keeps one"]
        O["Checks and receipt<br/>repository-visible"]
    end
    subgraph Y["Runs the PR code"]
        I["Offline CI<br/>no provider keys"]
    end
    subgraph X["External providers"]
        XA["Xiaomi MiMo"]
        XB["OpenAI"]
    end
    D --> C
    D --> I
    K --> C
    C <-- "changed files /<br/>findings" --> XA
    C <-- "diff, changed files, guidance /<br/>findings, gaps" --> XB
    C --> O
    O --> H["Human<br/>judges findings,<br/>authorizes the merge"]
    I --> H
```

Text version: the review controller comes from `main`, reads the changed files as data and never runs them. Xiaomi receives bounded requests that the pinned CLI builds from before and after snapshots of the changed files. OpenAI receives the diff, the snapshots and the pinned guidance, and returns findings and validation gaps. The controller step holds both provider keys; each lane worker removes the other key and the GitHub token from its environment, and the CLI gets only a loopback token. Offline CI does run the pull request's code, with a read-only token and no provider keys. Neither provider nor the workflow can approve or merge. Anyone who can write to this repository is trusted; the limits guard against accidents and outsiders.

## Choose a reading path

- **Build next:** [design guide](docs/global-review-design.md), with P0–P3 units and proposed acceptance cases.
- **Use existing tooling:** [tools](tools/README.md), [dual review](docs/dual-review.md), [automatic review setup](docs/automatic-dual-review.md), [central hub setup and limits](docs/central-review-hub.md), [signed one-target draft](docs/central-one-shot.md).
- **Understand the team:** [AI team](docs/ai-team.md), [routing](docs/routing-guide.md), [handoffs](docs/handoff-templates.md), [role/topology reference](docs/network-topology-2026-11-08.md).
- **Configure / contribute:** [configs](configs/), [templates](templates/), [review policy](docs/pr-review-pipeline.md), [repository guidance](AGENTS.md). Use short-lived `docs/*`, `feat/*` or `fix/*` branches and PRs into `main`.
- **Historical evidence:** [previous landing page](docs/archive/landing-before-global-review.md), [archive index](docs/archive/README.md), [changelog](CHANGELOG.md). Dated observations are history, not proof of present runtime state.

Documentation grants no API spending, source export, write authority, workflow activation or merge permission. Coding tools are chosen per authorized task; historical model trials are not global defaults.
