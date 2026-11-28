# recursion-foundry-ci

**Fail-closed 6-workflow autonomous PR state machine & zero-dependency Python engine for GitHub Actions — dual GitHub App trust boundaries, trusted control-plane checkout, pluggable agent runtimes, and hardened self-hosted ARC reference.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Zero Runtime Dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen.svg)](pyproject.toml)

---

## Why `recursion-foundry-ci`?

Most autonomous coding-agent demos break down the moment they meet real GitHub Actions edge cases: `GITHUB_TOKEN` non-recursion deadlocks, silent LLM stream drops with exit code `0`, stale `APPROVED` reviews landing after new commits, `workflow_run` blind spots in watchdogs, TOCTOU webhook races, and "pwn request" supply-chain exposure.

`recursion-foundry-ci` solves these problems with two clean layers:
1. **A zero-dependency Python 3.11+ state-machine engine (`rf-ci`)** built strictly on the standard library (`tomllib`, `urllib`, `json`, `re`, `argparse`, `dataclasses`, `datetime`) with automatic `Link: rel="next"` pagination, fail-closed error handling, and 100% offline-testable pure decision functions.
2. **A 6-workflow (`W1`–`W6`) dual-App GitHub Actions architecture** that runs out of the box on GitHub-hosted `ubuntu-latest` VMs — plus a battle-tested self-hosted Kubernetes ARC reference (`deploy/arc/`) hardened with default-deny NetworkPolicies and Pod Security Admission.

---

## State Machine (`W1`–`W6`)

Workflow transitions deliberately split identities: **Worker App** and **Reviewer App** emit cross-workflow triggers, while **`GITHUB_TOKEN`** handles non-triggering housekeeping and escalations so infinite recursion is structurally impossible.

```mermaid
stateDiagram-v2
    [*] --> IssueReady : Human adds "Ready for work"

    state "W1: Issue Worker (Worker App)" as W1
    state "W2: PR Reviewer (Reviewer App)" as W2
    state "W3: Review Responder (Worker App)" as W3
    state "W4: Approval Gate (Reviewer App)" as W4
    state "W5: CI Bridge & Fixer (Worker App)" as W5
    state "W6: Flag-Only Watchdog (GITHUB_TOKEN)" as W6

    IssueReady --> W1 : preflight-issue passes
    IssueReady --> NeedsHuman : container label / workflow-changes

    W1 --> W5 : pushes branch + opens PR<br>[ai-pr] -> triggers CI<br>(Worker App)
    W1 --> NeedsHuman : protected-path violation<br>or worker escalation<br>(GITHUB_TOKEN)

    ReviewRequested --> W2 : PR labeled ai-review-requested
    W2 --> W2 : Tier 1 free in-job retry<br>(exit 0 + no verdict)
    W2 --> ReviewRequested : Tier 2 re-trigger<br>(<= review_no_verdict_retries)<br>(App token)
    W2 --> W4 : submits APPROVED<br>(Reviewer App)
    W2 --> W3 : submits CHANGES_REQUESTED<br>(Reviewer App)
    W2 --> NeedsHuman : retry budget exhausted /<br>workflow-changes<br>(GITHUB_TOKEN)

    W3 --> W5 : pushes fix commits<br>-> CI runs<br>(Worker App)
    W3 --> ReviewRequested : no-op bot round + CI green<br>reclaim (Worker App)
    W3 --> NeedsHuman : round_limit_reached /<br>protected-path violation /<br>no-op CI red (GITHUB_TOKEN)

    W5 --> ReviewRequested : CI green<br>(adds ai-review-requested)<br>(Worker App)
    W5 --> W5 : CI red -> auto-fix push<br>(<= ci_fix_retries)<br>(Worker App)
    W5 --> NeedsHuman : ci_fix_retries exhausted /<br>unchanged SHA<br>(GITHUB_TOKEN)

    W4 --> Approved : live_head_sha == review_commit_id<br>adds [ai-approved]
    W4 --> ReviewRequested : stale approval auto-dismissed<br>(newer commit pushed)

    Approved --> W5 : new commit invalidates<br>ai-approved (timestamp check)
    Approved --> [*] : Human merges PR

    W6 --> NeedsHuman : silent dead-end > grace window<br>(flag-only, never re-triggers)<br>(GITHUB_TOKEN)
    NeedsHuman --> [*] : Human takeover
```

**Core state labels** (all configurable in `.agentic-ci.toml`):
`Ready for work` · `ai-pr` · `ai-review-requested` · `ai-review-pending` · `ai-approved` · `needs-human` · `workflow-changes`

---

## 10 Production Edge Cases Solved

Every row below is implemented in `src/recursion_foundry_ci/`, verified offline by `pytest`, and documented in depth in [`docs/architecture.md`](docs/architecture.md):

| # | Production Edge Case | How `recursion-foundry-ci` Solves It |
| --- | --- | --- |
| **1** | **Dual-App vs. `GITHUB_TOKEN` non-recursion** | Worker App and Reviewer App perform cross-workflow transitions (`ai-review-requested`, reviews, pushes); `GITHUB_TOKEN` performs non-recursive housekeeping (`ai-review-pending`, `needs-human`, W6 flags) so workflows can never self-trigger. |
| **2** | **Two-tier stream-drop no-verdict recovery (W2)** | `rf-ci decide-no-verdict` runs one free in-job retry when the reviewer exits `0` without submitting a verdict (Tier 1), then falls back to marker-budgeted whole-run label re-triggers without burning budget if no retry token is available (Tier 2). |
| **3** | **Bookkeeping-only no-op bot round recovery (W3)** | When the worker resolves bot review threads without pushing a new commit (`live_head_sha == before_sha`), `rf-ci decide-noop-round` reclaims the loop if required checks are green or escalates to `needs-human` if checks are not green. |
| **4** | **W4 stale-approval auto-dismiss** | `rf-ci review-state --review-commit-id` validates exact SHA equality against the **live** PR head (`live_head_sha == review_commit_id`). Stale approvals from an older commit are dismissed instead of applying `ai-approved`. |
| **5** | **W5 `ai-approved` UTC timestamp staleness** | `rf-ci review-state --check-stale-approved` compares the latest bot `APPROVED` `submitted_at` against the head commit timestamp in UTC ISO-8601, failing closed if either timestamp is missing or the commit is newer. |
| **6** | **W6 flag-only watchdog (`workflow_run` blind spots + `COMMENTED` hygiene)** | `rf-ci watchdog-scan` ignores `COMMENTED` inline thread-hygiene reviews, uses check-run recency as the proxy for `workflow_run` (W5) activity, never re-triggers loops, re-notifies only on newer `CHANGES_REQUESTED` verdicts, and fails loudly if every PR fetch errors. |
| **7** | **Live-API TOCTOU label & fork-PR guards** | `rf-ci preflight-issue` and `rf-ci preflight-pr` re-read live labels and PR metadata instead of trusting stale webhook payloads — enforcing `allow_fork_prs = false`, container-label skips, terminal label skips, and PR + linked-issue `workflow-changes` checks. |
| **8** | **Partial-PR `Part of #N` with spoofing protection (W1)** | `rf-ci decide-pr-body` prevents premature issue closure on crashes or deferred protected-path work by switching to `Part of #N` — trusting `<!-- ai-deferred-workflows -->` strictly when authored by `bots.worker_login`. |
| **9** | **Composite-action `vars`/`secrets` load-time guard & safe prompt rendering** | Composite actions receive explicit inputs (never referencing `secrets.*`/`vars.*` directly), and `rf-ci render-prompt` performs single-pass allowlisted `${VAR}` substitution so shell `$VAR`, GraphQL `$owner`, and untrusted text cannot expand arbitrary variables. |
| **10** | **Process-group `timeout -k 30s` & trusted control-plane checkout** | Bounded process-group timeouts prevent orphaned agent subshells from skipping post-run recovery, while orchestration scripts, `.agentic-ci.toml`, and prompts always execute from `repo.default_branch` — never an untrusted PR checkout. |

---

## Security Model Summary

The design goal is that every autonomous action fails **closed**: when a guard cannot prove the action is safe, the workflow escalates to `needs-human` instead of proceeding.

- **Tri-identity trust boundaries** — the Worker App and Reviewer App emit cross-workflow triggers; `GITHUB_TOKEN` performs only non-triggering housekeeping, so the loop is structurally incapable of self-recursion.
- **Fail-closed preflight guards** — `rf-ci preflight-issue` / `preflight-pr` re-read live labels and PR metadata at run time (never trusting stale webhook payloads) and skip or escalate on container labels, terminal labels, fork PRs, and `workflow-changes`.
- **Protected paths** — orchestration scripts, prompts, and `.agentic-ci.toml` are always read from the default branch, never an untrusted PR checkout; workflow-file changes route straight to a human.
- **Pwn-request hardening** — composite actions take explicit inputs (never raw `secrets.*`/`vars.*` interpolation), prompt rendering uses single-pass allowlisted `${VAR}` substitution, and process-group `timeout -k` bounds every agent run.

Full analysis — STRIDE, App permission matrix, runner-isolation trade-offs, and honest residual risk — lives in [`docs/threat-model.md`](docs/threat-model.md), with the non-negotiable invariants and hardening checklist in [`SECURITY.md`](SECURITY.md).

---

## Quickstart (GitHub-Hosted `ubuntu-latest` — Zero Infrastructure)

You do **not** need Kubernetes or self-hosted runners to use `recursion-foundry-ci`. GitHub-hosted `ubuntu-latest` VMs provide strong per-job hypervisor isolation out of the box.

### 1. Install the Engine

```bash
pip install -e .
rf-ci --help
```

*(Zero third-party runtime dependencies — Python 3.11+ standard library only.)*

### 2. Create `.agentic-ci.toml`

```bash
cp .agentic-ci.example.toml .agentic-ci.toml
```

Edit `.agentic-ci.toml` to match your repository's default branch, required check-run names (`[checks].required`), bot logins (`[bots]`), and HITL backend (`github_comment`, `telegram`, `webhook`, or `noop`), then validate:

```bash
rf-ci validate-config
```

### 3. Provision Two Least-Privilege GitHub Apps

Create and install two dedicated GitHub Apps on your repository (exact permission matrix in [`docs/threat-model.md`](docs/threat-model.md#3-tri-identity-github-app-permission-matrix)):
- **Worker App (`bots.worker_login`):** `contents: write`, `pull_requests: write`, `issues: write`, `checks: read` (**no `workflows: write`**). The installation may also grant `actions: read`, but the composite action mints it only when explicitly requested (`permission-actions: read`, used by the W5 CI-fix agent to fetch failing run logs).
- **Reviewer App (`bots.reviewer_login`):** `pull_requests: write`, `issues: read`, `contents: read`, `checks: read` (**no `contents: write`, no `workflows: write`**). The token minted for W2 review sessions grants `pull_requests: write` + `issues: read`; W4 dismissal uses the same Reviewer App token.

Store their App IDs and private keys in GitHub Actions secrets, alongside a **spend-capped, model-scoped LLM API key** (see [`SECURITY.md`](SECURITY.md)).

### 4. Create the State Labels

Create the labels configured under `[labels]` in `.agentic-ci.toml`:
`Ready for work`, `ai-pr`, `ai-review-requested`, `ai-review-pending`, `ai-approved`, `needs-human`, `workflow-changes`.

### 5. Run the Offline Verification Suite

```bash
pip install -e ".[dev]"
pytest -v
ruff check src tests
```

### Optional: Self-Hosted Kubernetes ARC Runners

If you need self-hosted runners (for an internal LLM gateway, private registry, or high-RAM test jobs), see the hardened reference deployment in [`deploy/arc/README.md`](deploy/arc/README.md) — including `values-runner-scale-set.example.yaml`, default-deny `networkpolicy-runners.yaml`, and `psa-labels.sh`.

---

## Documentation Map

| Document | Audience & Scope |
| --- | --- |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting, non-negotiable security invariants, and production hardening checklist. |
| [`docs/threat-model.md`](docs/threat-model.md) | Full STRIDE analysis, trust-boundary diagram, tri-identity App permission matrix, pwn-request prevention, runner isolation trade-offs, and honest prompt-injection / secret-exposure posture. |
| [`docs/architecture.md`](docs/architecture.md) | Deep dive on the 10 production edge cases, `.agentic-ci.toml` schema, HTML state markers, and full `rf-ci` CLI reference. |
| [`docs/sandboxing-and-networking-lessons.md`](docs/sandboxing-and-networking-lessons.md) | Field engineering notes on Kata Containers (`kata-qemu-runtime-rs`) + privileged DinD rollback/re-adoption gates and `kube-router` post-DNAT `ECONNREFUSED` egress debugging. |
| [`deploy/arc/README.md`](deploy/arc/README.md) | Hardened self-hosted Kubernetes Actions Runner Controller (ARC) reference manifests. |

---

## License

MIT License — see [`LICENSE`](LICENSE).
