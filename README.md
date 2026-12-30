<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/banner-dark.svg" />
    <img alt="recursion-foundry-ci — fail-closed foundry harness for autonomous software factories on your existing stack" src="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/banner-light.svg" width="880">
  </picture>
</p>

<p align="center">
  <strong>The fail-closed foundry harness for autonomous software factories on your existing stack.<br>
  Autonomous from <code>Ready for work</code> to <code>ai-approved</code> — failing closed to a human whenever safety can't be proved.</strong>
</p>

<p align="center">
  <a href="https://github.com/RecursionFoundry/recursion-foundry-ci/actions/workflows/ci.yml">
    <img alt="CI" src="https://img.shields.io/github/actions/workflow/status/RecursionFoundry/recursion-foundry-ci/ci.yml?branch=main&style=flat-square&label=CI">
  </a>
  <a href="https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/LICENSE">
    <img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-blue?style=flat-square">
  </a>
  <a href="https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/pyproject.toml">
    <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square">
  </a>
  <a href="https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/pyproject.toml">
    <img alt="Zero runtime dependencies" src="https://img.shields.io/badge/dependencies-zero-brightgreen?style=flat-square">
  </a>
</p>

<p align="center">
  <a href="#what-it-is">What it is</a> ·
  <a href="#choose-a-set-up">Set-ups</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#plugs-into-your-stack">Stack</a> ·
  <a href="#the-state-machine-w1w6">State machine</a> ·
  <a href="#why-fail-closed-matters">Why fail-closed</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#security-posture">Security</a> ·
  <a href="#documentation-map">Docs</a>
</p>

---

## What It Is

`recursion-foundry-ci` is a **fail-closed foundry harness**: GitHub Actions workflows (`W1`–`W6`) and a small engine (`rf-ci`) that run in your own repository. It is not a hosted service and not another coding agent.

It checks pull requests from **any agent**, and from people: Copilot, Claude Code, Codex, Devin, agents started from Linear or Jira (Rovo), or its own worker (`W1`). PRs from forks are skipped.

- It waits until your required CI checks are green.
- A separate reviewer agent reads the diff and approves or requests changes.
- An approval counts only for the exact commit that was reviewed.
- If a step cannot be proved safe, or a PR gets stuck, a person is asked to take over (`needs-human`).

With more set-up, it also fixes failing CI and review comments, and turns issues into PRs. It never merges.

---

## Choose a Set-Up

The [Quickstart](#quickstart) sets up any of these. Start with review-only. You can add the rest later: the App, its key and the labels stay as they are.

| | **Review-only** | **Standalone, with fixes** | **Full loop** |
| --- | --- | --- | --- |
| **What it does** | Reviews PRs. The author makes the fixes | Also fixes failing CI and review comments, on PRs you allow it for | Also turns issues into PRs |
| **Workflows** | W2, W4, W6 | W2–W6 | W1–W6, and a poller for Linear or Jira |
| **GitHub Apps** | 1: Reviewer | 2: Reviewer and Worker | 2: Reviewer and Worker |
| **Secrets** | `REVIEWER_APP_PRIVATE_KEY`, `LLM_API_KEY` | Also `WORKER_APP_PRIVATE_KEY` | Also `LINEAR_API_KEY`, or `JIRA_EMAIL` and `JIRA_API_TOKEN`, if you use that tracker |
| **Variables** | `REVIEWER_APP_CLIENT_ID`, `LLM_BASE_URL`, `REVIEWER_MODEL` | Also `WORKER_APP_CLIENT_ID`, `AGENT_MODEL` | Same |
| **Labels** | `ai-pr`, `ai-review-requested`, `ai-review-pending`, `ai-approved`, `needs-human` | Also `workflow-changes` | Also `Ready for work` |
| **Config** | Reviewer login, required checks | Also the worker login, and the name of your CI workflow in the W5 file | Also `[tracker]` for Linear or Jira |
| **LLM cost** | One review per push to a PR it covers, two if the first gives no verdict | One review per push with green CI, up to six if none gives a verdict. Also fixes: by default, at most 2 for CI (plus 2 that were stopped early) and 6 for the reviewer's comments per PR, and one each time a person requests changes | Also one worker run per issue |
| **Name in `rf-ci init`** | `review-only` | `standalone-review` | `full` |

**Runner time:** W2, and W5 if you use it, hold a runner while they wait for your CI, for up to 30 minutes by default. While a W5 run is busy with a PR, further ones for that PR wait without a runner. W6 runs every 30 minutes, about 1,440 times a month. In a private repository, GitHub bills each run on its own runners as at least one minute; change the `cron` in `ai-review-watchdog.yml` if that is too much. Standard GitHub-hosted runners are free in public repositories.

**What you give up with one App:** nothing can push fixes, and the `ai-approved` label cannot start a merge workflow, because GitHub starts no workflow for labels added with `GITHUB_TOKEN`.

---

## Quickstart

This works for all three [set-ups](#choose-a-set-up). You need:

- admin access to the repository, and the [`gh`](https://cli.github.com/) CLI, signed in. In an organization, you must also be an owner, or manage its GitHub Apps
- [`uv`](https://docs.astral.sh/uv/), or Python 3.11+ with `pip`
- an OpenAI-compatible LLM endpoint and a key for it, with a spending limit
- at least one GitHub Actions job that runs on every PR. Reviews start only after the checks you name are green

**1. Run this in your repository:**

```bash
uvx --from recursion-foundry-ci rf-ci init
```

It reads your CI workflows and asks what it cannot know, such as the set-up, the checks and the model. Then it shows what it will do. Nothing changes on GitHub before you agree.

If you have used `rf-ci` before, write `recursion-foundry-ci@latest`, because `uvx` may still have the old version. Without `uv`: `pip install --upgrade recursion-foundry-ci`, then `rf-ci init`.

**2. Create the Apps and enter the secrets.** `init` opens a page on your computer for each GitHub App. Sign in to GitHub as the owner of the repository, create the App, and install it on this repository. `init` stores the App's key itself. For the other secrets, `gh` asks you in the terminal, and `init` does not see them. It also creates the labels and variables, and writes the files.

If you stop, run it again later: it goes on where it stopped. It never replaces anything that exists.

**3. Do what it lists at the end.** Merge the files: reviews start only once they are on the default branch, so the set-up PR itself is not reviewed. In a public repository, also [allow the workflows to run](#7-allow-the-workflows-to-run).

**4. Add the label `ai-pr` to an open PR.** With fixes or the full loop, the review starts when CI has run again, or when a draft is marked ready. To start it at once, also add `ai-review-requested`. In the full loop, you can also give an issue the label `Ready for work` (with Jira, `ready-for-work`).

If the PR's checks have failed and your set-up has a worker, add only `ai-pr` and run CI again: then the worker fixes them first.

The run **PR Auto Review (W2)** appears in the Actions tab. With a worker, **CI Review Gate (W5)** comes first, when CI has ended. When your checks are green, your App reviews the PR. If it approves, the PR gets `ai-approved`. If it requests changes, push a fix, or let the worker do it if your set-up has one. Then the next review starts by itself.

To see the plan first, add `--dry-run`. To change the set-up later, run `init` again: it first gives you the command that removes the old files. It never changes a variable that is set, such as the model: use `gh variable set` for that. You can also do everything [by hand](#set-up-by-hand).

### With a Coding Agent

Your agent can run `init` for you. This installs the [instructions for it](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/skills/rf-ci-setup), with `gh` 2.91 or newer:

```bash
gh skill install RecursionFoundry/recursion-foundry-ci rf-ci-setup --scope user --agent claude-code
```

For OpenCode, write `--agent opencode`, for Copilot `--agent github-copilot`. `gh skill install --help` lists the others. `--scope user` keeps the skill out of your repository, where the agents of the loop would see it too. Or, without installing anything, tell your agent to read and follow [this file](https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/skills/rf-ci-setup/SKILL.md).

Then start the agent in your repository, on your own computer, and say: **"Set up recursion-foundry-ci here."**

- **You decide** the set-up and the model, agree to the plan, create and install the Apps in your browser, and merge.
- **Never give the agent a key.** You enter the secrets in your own terminal, where `gh` asks for them. `init` stores the keys of the Apps it creates.

For your own scripts:

- `--json` prints the plan, what was done and what is left. The plan has the options that answer its questions. Without a terminal, or with `--json`, `init` asks nothing. It writes only the files, and nothing on GitHub changes.
- `--apply` also changes GitHub, without asking. For each App, it prints an address on this computer and waits up to 30 minutes until a person has created the App there. It stores the App's key itself. Installing the Apps and storing the other secrets are left as steps for a person.
- `rf-ci init --help` lists all options and exit codes.

### If Something Goes Wrong

- **`init` says that files are in the way:** it does not update an existing set-up, see [Upgrade flow](#upgrade-flow-single-sha). If your workflows pin v0.4.0 or older, update them now, because these versions have a security hole.
- **No run appears, or it ends without any job:** [allow the workflows to run](#7-allow-the-workflows-to-run). GitHub may call a blocked run "a workflow file issue".
- **The run waits for a long time:** it waits for your checks. In a private repository, it may also wait for one of GitHub's runners, or your account has no Actions minutes left.
- **The PR gets `needs-human` and a comment about "no verdict":** open the linked run and look for the first error in **Run reviewer agent**. Usual causes are the App's key, permissions or installation, the model name or its endpoint, a model with lower limits that are [not declared](#4-choose-the-model), or a `reviewer_login` that is not the App's. Fix it, remove `needs-human`, then add `ai-review-requested`.
- **The PR gets a comment that checks are not green:** they failed, took too long, or a name in `required` matches no check.

### Review PRs Without a Label

By default, only PRs labelled `ai-pr` are reviewed. To cover others, add this to `.agentic-ci.toml`:

```toml
[pr_admission]
mode = "same_repo" # every PR from a branch of this repository, also by people
# Or only the PRs of some accounts:
# mode = "authors"
# allowed_authors = ["Copilot", "claude[bot]"]
```

Then run `gh variable set RF_CI_REVIEW_UNLABELED_PRS --body true`.

- **Read [PR admission](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md#which-prs-reach-the-agents-pr_admission) first.** The variable lets W4, and W3 and W5 if you use them, run a PR's own workflow files with your secrets.
- **To find an agent's login**, use `gh api repos/{owner}/{repo}/pulls/<PR number> --jq .user.login`. Some agents open PRs under the account of the person who started them.
- **Copilot:** by default, GitHub runs CI on its PRs only after someone clicks **Approve and run workflows**. Until then, the review waits, and gives up after 30 minutes.
- PRs from forks, Dependabot and Renovate are not covered. Drafts are, once they are marked ready.

What happens after that, and how to restart a review: [Review-only install](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md#review-only-install-w2-w4-and-w6-with-only-the-reviewer-app).

---

## How the Full Loop Works

The harness separates two layers:

- **Foundry harness (outer loop):** `recursion-foundry-ci` (`rf-ci` + `W1`–`W6`) — turns issues into CI-green, independently reviewed, merge-ready PRs, deterministically and fail-closed.
- **Agent harness (inner loop):** your coding agent runtime (`OpenCode`, `Claude Code`, `Codex`, or a custom CLI) — turns a prompt and repository checkout into code edits.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/architecture-dark.svg" />
    <img alt="Architecture: an issue tracker (GitHub Issues / Linear) syncs with the fail-closed foundry harness (outer loop, rf-ci + W1–W6), which exchanges Q&A and alerts with human-in-the-loop backends and drives GitHub PRs & GitHub Actions, where the agent harness (inner loop) turns prompts into code edits" src="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/architecture-light.svg" width="880">
  </picture>
</p>

**The 30-second lifecycle:** an issue is labeled `Ready for work` in your tracker (by a human, triage rule, or upstream agent), and the foundry harness takes over:

1. **Implement (`W1`)** — a worker agent implements the issue on `agent/issue-N` (or `agent/issue-TEAM-N` for Linear, `agent/issue-PROJECT_KEY-N` for Jira) and opens an `ai-pr` pull request.
2. **Verify (`W5`)** — required CI checks must be green; red CI gets an automated fix within a bounded retry budget before review is requested.
3. **Independent Review (`W2` → `W3` → `W4`)** — an independent reviewer agent reviews the diff, the worker addresses `CHANGES_REQUESTED` feedback, and an approval is only accepted if the reviewed SHA still equals the live PR head.
4. **Ready to Merge or Escalate** — the PR lands on `ai-approved` ready for your merge policy (human merge, merge queue, or auto-merge), or fails closed to `needs-human` (and notifies your HITL channel / mirrors back to your tracker) the moment any guard cannot prove the next step is safe.

> [!TIP]
> Runs out of the box on GitHub-hosted `ubuntu-latest` VMs — no Kubernetes or self-hosted runners required. The self-hosted ARC reference is strictly optional (see [Optional: Self-Hosted Kubernetes ARC Runners](#optional-self-hosted-kubernetes-arc-runners)).

---

## Plugs Into Your Stack

Keep your issue tracker, your chat tool, your inner-loop agent harness, and your models. Swap pieces via `.agentic-ci.toml` and repository variables without rewriting the outer-loop foundry harness:

| Layer | Supported Today | Planned / Adapter-Ready | Notes |
| --- | --- | --- | --- |
| **Issue Trackers** *(Intake & Mirroring)* | **GitHub Issues**, **Linear**, **Jira** | — | Clean `IssueTrackerClient` protocol in [`src/recursion_foundry_ci/tracker.py`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/src/recursion_foundry_ci/tracker.py). See [Optional: Linear Issue-Tracker Intake](#optional-linear-issue-tracker-intake) and [Optional: Jira Cloud Issue-Tracker Intake](#optional-jira-cloud-issue-tracker-intake). |
| **Human-in-the-Loop** *(Questions & Escalations)* | **Slack** *(interactive)*, **Telegram** *(interactive)*, **GitHub Comments**, **Generic Webhook** *(notify — works with Discord webhooks today)*, **Noop** | Native interactive **Discord** adapter | Configured via `[hitl].backend` in [Configuration](#configuration). |
| **Agent Harnesses (Inner Loop)** | **OpenCode**, **Claude Code**, **Codex**, **`custom-command`** *(built into `run-agent`; wire `custom-command:` in your workflow step to invoke any CLI harness today, including `pi` and `agy` / Antigravity CLI)* | Native runtime adapters for **`pi`** and **`agy`** *(Antigravity CLI)* | Built into [`.github/actions/run-agent/action.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/actions/run-agent/action.yml). Shipped `W1`–`W5` select runtime/model via `AGENT_RUNTIME` / `AGENT_MODEL` / `REVIEWER_MODEL` repo variables (`claude-code` and `codex` expect their CLIs on `PATH`). |
| **Models & Gateways** | **OpenAI-compatible gateways** (LiteLLM, direct providers, self-hosted) via `LLM_BASE_URL` / `LLM_API_KEY` on **OpenCode** (and `custom-command`); **CLI-native provider/auth** on **Claude Code** & **Codex** | — | Configured via `LLM_BASE_URL`, `LLM_API_KEY`, `AGENT_MODEL`, and `REVIEWER_MODEL` (or each CLI's own provider/auth config). |
| **Code Forge & CI Execution** | **GitHub PRs + GitHub Actions** (`ubuntu-latest` or self-hosted Kubernetes ARC) | — | The forge/CI layer is GitHub-native today while the decision engine (`rf-ci`) is decoupled. |

---

## The State Machine (`W1`–`W6`)

Workflow transitions deliberately split identities: **Worker App** and **Reviewer App** emit cross-workflow triggers, while **`GITHUB_TOKEN`** handles non-triggering housekeeping and escalations so infinite recursion is structurally impossible.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/state-machine-dark.svg" />
    <img alt="State machine: an issue labeled Ready for work becomes a pull request (W1), or another agent or a person opens one with the label ai-pr; once the required CI checks are green, if need be after a fix by W5, W5 requests a review. The reviewer agent (W2) requests changes, which W3 fixes before CI runs again, or approves, and W4 adds ai-approved only if the approved commit is still the newest and its checks are green. When a limit is reached, a step cannot be proved safe, or the watchdog (W6) finds a stuck pull request, it gets needs-human and a person takes over." src="https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/docs/assets/state-machine-light.svg" width="880">
  </picture>
</p>

**Identity key:** **Blue** = Worker App (implements, pushes fixes, requests reviews) · **Purple** = Reviewer App (reviews, approval gate; the Worker App adds `ai-approved`) · **Slate** = `GITHUB_TOKEN` (watchdog) · **Teal/Green/Red** = state labels (`ai-review-requested`, `ai-approved`, `needs-human`) · **Dark** = entry points and people · **Outlined** = your own CI · **Dashed red arrows** = fail-closed escalation, with `GITHUB_TOKEN`.

**Limits:** the chart shows the defaults of `ci_fix_retries` (2), `review_no_verdict_retries` (2), `review_round_limit` (7) and `watchdog_grace_minutes` (180) under `[limits]`. The label `workflow-changes`, on the PR or its issue, also stops W3 and W5.

**Review-only** has no W1, W3 or W5. The author makes the fixes, and each push starts the next review (`auto-start`), which also removes an outdated `ai-approved`. If a review and its free retry give no verdict, the PR gets `needs-human`.

**Core state labels** (all configurable in `.agentic-ci.toml`):
`Ready for work` · `ai-pr` · `ai-review-requested` · `ai-review-pending` · `ai-approved` · `needs-human` · `workflow-changes`

### Workflow Reference

Each box `W1`–`W6` in the diagram is a self-contained GitHub Actions workflow:

| Stage | Workflow File | Trigger | Identity | Responsibility |
| --- | --- | --- | --- | --- |
| **W1** | [`issue-to-pr.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/issue-to-pr.yml) | Issue labeled `Ready for work` | Worker App | Preflight, implement issue, push `agent/issue-N`, open `ai-pr` PR |
| **W5** | [`ci-review-gate.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/ci-review-gate.yml) | `workflow_run` (CI completed), or a draft marked ready | Worker App | Auto-fix red CI within budget; clear stale `ai-approved`; request review when green |
| **W2** | [`pr-auto-review.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/pr-auto-review.yml) | PR labeled `ai-review-requested`; with `auto-start` (review-only) also a PR opened or pushed to | Reviewer App | Wait for required checks, review diff; 1 free in-job retry, then marker-budgeted re-triggers |
| **W3** | [`address-feedback.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/address-feedback.yml) | Review submitted `CHANGES_REQUESTED` | Worker App | Push fix or reclaim bookkeeping-only no-op rounds |
| **W4** | [`pr-approved.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/pr-approved.yml) | Review submitted `APPROVED` | Reviewer App + Worker App (optional) | Verify approval SHA against live head; stamp `ai-approved` or dismiss. Without a Worker App, the label starts no other workflow |
| **W6** | [`ai-review-watchdog.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/ai-review-watchdog.yml) | Cron `*/30 * * * *` | `GITHUB_TOKEN` | Flag-only stall detection; escalate dead-ended loops to `needs-human` |

Consumer repositories don't copy these files: each workflow above is also
published as a `reusable-*.yml` (`workflow_call`) that thin, SHA-pinned caller
stubs invoke cross-repo — see [`examples/caller-workflows/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/examples/caller-workflows/)
and [Migrating from Vendored Workflows](#migrating-from-vendored-workflows).

---

## Why Fail-Closed Matters

Most software factory demos work in screenshots and fall over in production. The failure modes are well known and unglamorous: `GITHUB_TOKEN` non-recursion deadlocks, silent LLM stream drops that exit `0` without a verdict, stale `APPROVED` reviews landing after new commits, `workflow_run` blind spots in watchdogs, TOCTOU webhook races, and "pwn request" supply-chain exposure.

`recursion-foundry-ci` is engineered against exactly those failure modes — a fail-closed foundry harness by construction, not patched on after the fact — across two clean components:

1. **A zero-dependency Python 3.11+ state-machine engine (`rf-ci`)** built strictly on the standard library (`tomllib`, `urllib`, `json`, `re`, `argparse`, `dataclasses`, `datetime`) with automatic `Link: rel="next"` pagination, fail-closed error handling, and 100% offline-testable pure decision functions.
2. **A 6-workflow (`W1`–`W6`) dual-App GitHub Actions architecture** that runs out of the box on GitHub-hosted `ubuntu-latest` VMs — plus a battle-tested self-hosted Kubernetes ARC reference (`deploy/arc/`) hardened with default-deny NetworkPolicies and Pod Security Admission.

Every guard below is implemented in `src/recursion_foundry_ci/`, verified offline by `pytest`, and documented in depth in [`docs/architecture.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md). The five pillars:

- **Structural non-recursion** — Worker App and Reviewer App emit cross-workflow triggers; `GITHUB_TOKEN` performs only non-recursive housekeeping, so the loop cannot self-trigger by design.
- **Recovery, not blind retries** — two-tier no-verdict stream-drop recovery (W2), bookkeeping-only no-op round reclamation (W3), and budget-bounded CI auto-fix (W5) — each with explicit escalation when the budget is spent.
- **Staleness-proof approvals** — exact SHA equality against the live PR head, auto-dismissal of stale approvals, and a UTC timestamp check so post-approval commits invalidate `ai-approved`.
- **Fail-closed preflight** — `rf-ci preflight-issue` / `preflight-pr` re-read live labels and PR metadata at run time instead of trusting stale webhook payloads; fork PRs, container labels, terminal labels, and `workflow-changes` are gated.
- **Pwn-request hardening** — trusted default-branch control-plane checkout, explicit composite-action inputs (never raw `secrets.*`/`vars.*` interpolation), single-pass allowlisted `${VAR}` prompt substitution, post-agent tamper sweeps, and process-group `timeout -k` bounds on every agent run.

<details>
<summary><strong>All 11 edge cases — the full table</strong></summary>

| # | Production Edge Case | How `recursion-foundry-ci` Solves It |
| --- | --- | --- |
| **1** | **Dual-App vs. `GITHUB_TOKEN` non-recursion** | Worker App and Reviewer App perform cross-workflow transitions (`ai-review-requested`, `ai-approved`, reviews, pushes); `GITHUB_TOKEN` performs non-recursive housekeeping (`ai-review-pending`, `needs-human`, label removals, W6 flags) so workflows can never self-trigger. Because GitHub suppresses `labeled` events emitted by `GITHUB_TOKEN`, W4 stamps `ai-approved` with a Worker App token (`issues: write` + `pull-requests: write`) so downstream merge policies listening on `pull_request: [labeled]` fire reliably. A review-only install has no Worker App, so there the label starts nothing (note: re-POSTing an already-present label is idempotent and emits no new `labeled` event). |
| **2** | **Two-tier stream-drop no-verdict recovery (W2)** | `rf-ci decide-no-verdict` runs one free in-job retry when the reviewer exits `0` without submitting a verdict (Tier 1), then falls back to marker-budgeted whole-run label re-triggers without burning budget if no retry token is available (Tier 2). If commits were pushed during the review, W2 skips the in-job retry and requests a review of the new commit without using the budget. |
| **3** | **Bookkeeping-only no-op bot round recovery (W3)** | When the worker resolves bot review threads without pushing a new commit (`live_head_sha == before_sha`), `rf-ci decide-noop-round` reclaims the loop if required checks are green or escalates to `needs-human` if checks are not green. |
| **4** | **W4 stale-approval auto-dismiss** | `rf-ci review-state --review-commit-id` validates exact SHA equality against the **live** PR head (`live_head_sha == review_commit_id`). Stale approvals from an older commit are dismissed instead of applying `ai-approved`. |
| **5** | **W5 `ai-approved` UTC timestamp staleness** | `rf-ci review-state --check-stale-approved` compares the latest bot `APPROVED` `submitted_at` against the head commit timestamp in UTC ISO-8601, failing closed if either timestamp is missing or the commit is newer. |
| **6** | **W6 flag-only watchdog (`workflow_run` blind spots + `COMMENTED` hygiene)** | `rf-ci watchdog-scan` ignores `COMMENTED` inline thread-hygiene reviews, uses check-run recency as the proxy for `workflow_run` (W5) activity, never re-triggers loops, flags approvals that are outdated, unlabelled, or missing behind `ai-approved`, re-notifies only on a newer bot verdict, a restarted review, or a new approval problem, and fails loudly if every PR fetch errors. |
| **7** | **Live-API TOCTOU label & fork-PR guards** | `rf-ci preflight-issue` and `rf-ci preflight-pr` re-read live labels and PR metadata instead of trusting stale webhook payloads — enforcing `allow_fork_prs = false`, container-label skips, terminal label skips, and PR + linked-issue `workflow-changes` checks. |
| **8** | **Partial-PR `Part of #N` with spoofing protection (W1)** | `rf-ci decide-pr-body` prevents premature issue closure on crashes or deferred protected-path work by switching to `Part of #N` (`Part of TEAM-N` on Linear, `Part of PROJ-N` on Jira) — trusting `<!-- ai-deferred-workflows -->` strictly when authored by `bots.worker_login` (GitHub), `[linear].worker_author_name` (Linear), or `[jira].worker_author_id` (Jira). |
| **9** | **Composite-action `vars`/`secrets` load-time guard & safe prompt rendering** | Composite actions receive explicit inputs (never referencing `secrets.*`/`vars.*` directly), and `rf-ci render-prompt` performs single-pass allowlisted `${VAR}` substitution so shell `$VAR`, GraphQL `$owner`, and untrusted text cannot expand arbitrary variables. |
| **10** | **Process-group `timeout -k 30s` & trusted control-plane checkout** | Bounded process-group timeouts prevent orphaned agent subshells from skipping post-run recovery, while orchestration scripts, `.agentic-ci.toml`, and prompts always execute from `repo.default_branch` — never an untrusted PR checkout. |
| **11** | **Linear/Jira outcome mirroring & stranded-claim orphan sweep (W2–W6)** | Every `needs-human` escalation and the `ai-approved` path mirrors an add-only label, optional workflow state, and a marker-gated PR-link comment to the linked tracker issue (`rf-ci tracker-mirror-outcome`, unconditional call with a documented no-op off Linear/Jira); routine PR-lifecycle transitions are delegated to the native Linear/Jira GitHub integrations by default (`[tracker].mirror_pr_lifecycle = false`, so the approved mirror returns `noop="mirror_disabled"` and W1 skips the started/review state moves and its "opened PR" handoff comment) while `needs-human` escalations stay active; the W6 watchdog re-qualifies `ai-pr`-claimed tracker issues whose branch lost its PR — once, then escalates instead of looping — and never re-applies the intake label on an outcome mirror. |

</details>

---

## Configuration

Everything behavioral lives in one declarative file, `.agentic-ci.toml` (see [`.agentic-ci.example.toml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.agentic-ci.example.toml)). The knobs you will actually touch:

```toml
[agent]
# Note: shipped W1–W5 workflows currently select runtime/model via the
# AGENT_RUNTIME, AGENT_MODEL, and REVIEWER_MODEL repository variables
# (defaulting to "opencode"); these TOML fields are schema-validated defaults.
runtime = "opencode"         # opencode | claude-code | codex | custom-command
model   = ""                 # optional model override

[hitl]
backend = "github_comment"   # github_comment | slack | telegram | webhook | noop

[checks]
required = ["Tests", "Lint"] # names of the check-runs that must be green

[limits]
ci_fix_retries = 2           # W5 CI auto-fix budget
review_round_limit = 7       # W2→W3 review round cap
watchdog_grace_minutes = 180 # W6 escalation grace window

[security]
protected_paths = [            # regexes: agent may never touch these paths
  "^\\.github/",               # workflows, prompts, composite action
  "^\\.opencode/",
  "^\\.gitleaks\\.toml$",
  "^\\.agentic-ci\\.toml$",    # the config itself
]
```

The full schema — including `[labels]`, `[bots]`, `[tracker]`/`[linear]`/`[jira]`, and HITL timeouts — is documented in [`docs/architecture.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md).

#### OpenCode runtime notes

When using the OpenCode runtime (`AGENT_RUNTIME = "opencode"`, the default), the agent's OpenCode configuration is rendered from the trusted control-plane template `.opencode/opencode.ci.template.json` (`LLM_BASE_URL` / `LLM_API_KEY` supply the gateway endpoint and key). Two constraints learned during production bring-up:

- **Use a non-reserved provider id.** `openai-compatible` is an OpenCode-reserved id and yields an **empty model registry**; register your OpenAI-compatible gateway under a custom id such as `litellm`.
- **Gateway models must be declared.** Runtime `/models` discovery is unreliable in clean CI environments (it only works locally when your maintainer auth state masks the gap). v0.4.0 and newer declare the model that `AGENT_MODEL` / `REVIEWER_MODEL` names, if the template has its provider. With older releases, list it in the template's `providers.<id>.models` block. That block is also the place for a model's `limit`: without one, OpenCode assumes 200,000 tokens of context and 32,000 of output.

`AGENT_MODEL` / `REVIEWER_MODEL` must reference models provider-prefixed, e.g. `litellm/glm-5.3-flash`. Reviews use `REVIEWER_MODEL`, or `AGENT_MODEL` without it. Fixes and issues use only `AGENT_MODEL`.

- **v0.4.0 and newer** stop before the agent starts if no model is set, or if the template does not have its provider. A `model` in your own template counts as set. OpenCode may use only the providers in the template, also for session titles. To use another one, add it under `providers`, for example `"openai": {}`.
- **v0.3.0 and older do not stop.** Without a model in these variables, OpenCode can choose one itself, also if an agent's file names a model. It then sends your code to a free model hosted by OpenCode (`opencode.ai`), or to any provider that has a key on the runner. Set both variables. In the log of the agent step, the line `> reviewer · <model>` or `> worker · <model>` shows which model a run used.

---

<a id="set-up-fixes-and-the-full-loop"></a>

## Set Up by Hand

[`rf-ci init`](#quickstart) does all of this for you. Use this section to do it yourself, or to look something up. If you started with review-only and want more, you have the Reviewer App, its key and most labels already.

### 1. Create the GitHub Apps

Review-only needs the Reviewer App. The other set-ups also need the Worker App. Create each in the account that owns the repository. For an organization, open the organization's **Settings** (you must be an owner or manage its GitHub Apps); otherwise, your own. Then go to **Developer settings → GitHub Apps → New GitHub App**. Any homepage URL will do. Turn off **Webhook → Active**. Under **Repository permissions**, set:

| Permission | Reviewer App | Worker App |
| --- | --- | --- |
| Checks | Read-only | Read-only |
| Contents | Read-only | Read and write |
| Issues | Read-only | Read and write |
| Pull requests | Read and write | Read and write |
| Actions | No access | Read-only. With the poller for Linear or Jira: Read and write |

Give neither App access to **Workflows**. W5 needs Actions to read the logs of failed checks. The poller (`tracker-intake-poll.yml`) starts W1 with it. Only the poller requests a token that can write there, and it runs no agent. Why each permission is needed: [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md#3-tri-identity-github-app-permission-matrix).

Create the App, note its **Client ID**, generate a **private key** (a `.pem` file), and install the App on your repository.

### 2. Wire Into Your Repository

Consumer repositories do **not** copy workflow bodies. Add the thin, SHA-pinned
caller templates from [`examples/caller-workflows/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/examples/caller-workflows/).
Each has triggers, gates, permissions, explicit secrets, and one upstream `uses:` call,
which runs the workflow **from this upstream repository** via `workflow_call`.

In your repository, on a new branch:

```bash
git clone --depth 1 https://github.com/RecursionFoundry/recursion-foundry-ci ../recursion-foundry-ci
mkdir -p .github/workflows
cp ../recursion-foundry-ci/examples/caller-workflows/review-only/*.yml .github/workflows/
```

For fixes, copy `standalone-review/` instead (W2–W6, for PRs from any agent or
person), for the full loop `full/` (also W1 and the poller for Linear or Jira). If you started
with `review-only/`, replace its files: in the other sets, W5 requests the reviews, not W2
itself. The full set has these files:

```text
.github/workflows/
├── issue-to-pr.yml          # W1 caller
├── tracker-intake-poll.yml  # W1 scheduler caller (optional — tracker intake)
├── ci-review-gate.yml       # W5 caller
├── pr-auto-review.yml       # W2 caller
├── address-feedback.yml     # W3 caller
├── pr-approved.yml          # W4 caller
└── ai-review-watchdog.yml   # W6 caller
.agentic-ci.toml             # your trusted control-plane config (default branch)
```

Keep the file names. In `ci-review-gate.yml`, change `workflows: [CI]` to the `name:` of your
CI workflow. GitHub reads it as a pattern: put a `\` before each of
`\ * ? + ! [ ]` in the name, and quote it, as in `['C/C\+\+ CI']`.

Every file pins one upstream commit twice, in `uses:` and in
`control-plane-ref`. Keep both equal, and the same in all files. It must be v0.5.0 or
newer. Files copied from the tag of a release still pin the one before. The reusable
workflows install `rf-ci` themselves from the pinned upstream revision, so there
is nothing to vendor and nothing to install in your repository; your default
branch only supplies `.agentic-ci.toml` and any
optional prompt overrides. Existing users of the old copy-the-YAML approach:
see [Migrating from Vendored Workflows](#migrating-from-vendored-workflows).

### 3. Configure and Validate

Add `.agentic-ci.toml` in the root of your repository:

```toml
[repo]
default_branch = "main"

[bots]
reviewer_login = "acme-reviewer[bot]" # from the App's page, github.com/apps/acme-reviewer, plus [bot]
# worker_login = "acme-worker[bot]"   # with a Worker App

[checks]
required = ["Tests", "Lint"] # your own CI checks
```

`required` needs the exact check names. This lists those of the newest commit of a PR:

```bash
gh api --paginate "repos/{owner}/{repo}/commits/$(gh pr view <PR number> --json headRefOid --jq .headRefOid)/check-runs" --jq '.check_runs[].name' | sort -u
```

Name only checks that run on every PR. If your CI skips drafts, start it on `ready_for_review` too, because a skipped check counts as green. For Linear or Jira, also add the [tracker's settings](#optional-linear-issue-tracker-intake), and under `[hitl]` a `backend`: `slack`, `telegram`, `webhook`, or `noop` for no notices. The default, `github_comment`, does not work with them. Then check the file:

```bash
uvx --refresh --from ../recursion-foundry-ci rf-ci validate-config
```

Without `uv`: `pip install ../recursion-foundry-ci`, then `rf-ci validate-config`.

By default, only PRs labelled `ai-pr` are reviewed and fixed. W1 adds that label to its own PRs. For other agents' PRs, see [Review PRs Without a Label](#review-prs-without-a-label). In `same_repo` mode, PRs without the label are reviewed, but the worker does not push to them. In `authors` mode it does, so list only agents whose code you would run with the Worker App's token.

### 4. Choose the Model

You set the model in step 5. Skip this step unless one of these is true:

- **Your model has a context window under 200,000 tokens, or allows fewer than 32,000 output tokens.** OpenCode assumes these limits for every model, and your endpoint may reject its requests.
- **Your repository already has an `.opencode/` folder.** It replaces the built-in one, including the reviewer's instructions. `rf-ci init` adds the agents that it lacks. A plugin in it must bring its packages along, in `.opencode/node_modules/`.

**With `rf-ci init`,** you only need the template, and only for the limits. This gets it, unless you have one:

```bash
test -e .opencode/opencode.ci.template.json || curl -fsSL --create-dirs -o .opencode/opencode.ci.template.json \
  https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main/.opencode/opencode.ci.template.json
```

Change it as shown below, then run `init`, also if you have run it before: it adds the agents that the folder lacks. The limits apply once the folder is on your default branch.

**By hand,** copy the whole folder from the clone of step 2. This overwrites files of the same name, so do not repeat it after your changes:

```bash
cp -r ../recursion-foundry-ci/.opencode .
```

In `.opencode/opencode.ci.template.json`, replace `glm-5.3-flash` under `models` with the model name your endpoint uses. If its limits are lower, add them:

```json
"models": {
  "<your model>": { "limit": { "context": 128000, "output": 16384 } }
}
```

Keep the other files, because your folder replaces the built-in one as a whole.

### 5. Set Secrets and Variables

For review-only:

```bash
gh secret set REVIEWER_APP_PRIVATE_KEY < path/to/private-key.pem
gh variable set REVIEWER_APP_CLIENT_ID --body "<Client ID>"
gh variable set LLM_BASE_URL --body "https://llm.example.com/v1"
gh variable set REVIEWER_MODEL --body "litellm/glm-5.3-flash"
gh secret set LLM_API_KEY
```

If you use another model, write `litellm/<your model>` instead, also if its name has a slash, as in `litellm/zai-org/GLM-5.3-Flash`. The last command asks for the key. Afterwards, delete the `.pem` file. The other set-ups also need `WORKER_APP_PRIVATE_KEY`, `WORKER_APP_CLIENT_ID` and `AGENT_MODEL`, and Linear or Jira need their keys. All names:

| Name | Type | Required | Purpose |
| --- | --- | :---: | --- |
| `WORKER_APP_CLIENT_ID` | Variable | ✅ (not for review-only) | Worker GitHub App client ID |
| `WORKER_APP_PRIVATE_KEY` | Secret | ✅ (not for review-only) | Worker App private key (PEM) |
| `REVIEWER_APP_CLIENT_ID` | Variable | ✅ | Reviewer GitHub App client ID |
| `REVIEWER_APP_PRIVATE_KEY` | Secret | ✅ | Reviewer App private key (PEM) |
| `LLM_API_KEY` | Secret | ✅ (OpenCode) | Spend-capped, model-scoped LLM API key (required for OpenCode / OpenAI-compatible gateways; Claude Code & Codex use their own CLI auth — see [`SECURITY.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/SECURITY.md)) |
| `HITL_BACKEND` | Variable | — | Override HITL backend: `github_comment` / `slack` / `telegram` / `webhook` / `noop` |
| `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID` | Secrets | — | Slack HITL notifications + interactive `hitl-ask` (bot scopes: `chat:write`, `channels:history` / `groups:history`) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Secrets | — | Telegram HITL notifications + interactive `hitl-ask` |
| `HITL_WEBHOOK_URL` | Secret | — | Webhook HITL notifications |
| `LINEAR_API_KEY` | Secret | — | Linear API key (`[tracker].backend = "linear"` only; see [Optional: Linear Issue-Tracker Intake](#optional-linear-issue-tracker-intake)). Wired only to trusted `rf-ci` steps — never to the agent runtime |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | Secrets | — | Jira Cloud basic-auth credentials (`[tracker].backend = "jira"` only). Wired only to trusted `rf-ci` steps — never to the agent runtime |
| `LLM_BASE_URL` | Variable | ✅ (OpenCode) | OpenAI-compatible LLM gateway |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | Vars/Secrets | — | LLM tracing (Langfuse) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Variable | — | OTel tracing export |
| `AGENT_MODEL` | Variable | ✅ (OpenCode, not for review-only) | Model for W1, W3 and W5, such as `litellm/glm-5.3-flash`. W2 uses it too if `REVIEWER_MODEL` is not set |
| `REVIEWER_MODEL` | Variable | ✅ (OpenCode, unless `AGENT_MODEL` is set) | Model for W2 |
| `AGENT_RUNTIME` | Variable | — | `opencode` (default), `claude-code`, `codex` or `custom-command` |
| `RF_CI_CONFIG_PATH` | Variable | — | End-to-end config file selection (agent runtime **and** every trusted `rf-ci` orchestration step): names an `.agentic-ci.toml`-schema config inside the trusted control plane — W1–W5 agent runs + orchestration, W4, W6 watchdog, and the tracker intake poller (e.g. `.agentic-ci.qa.toml` for a Jira-backend QA tracker). Unset → `.agentic-ci.toml`. The value must be a **repo-relative path with no leading `/`** (it is joined under `_control_plane/` by control-plane-rooted workflows; an absolute path fails closed at `validate-config`). The file must exist in the **default-branch** checkout (fail-closed error otherwise), so merge the config file to `main` **before** setting the variable. `ci.yml` (this repo's own CI) always validates the shipped default config and is intentionally not switchable |
| `RF_CI_REVIEW_UNLABELED_PRS` | Variable | — | Set to `true` when `[pr_admission].mode` is `authors` or `same_repo`, so W3 and W4 also run on PRs without `ai-pr`, `auto-start` reviews them, and W5 starts when they are marked ready. Read [PR admission](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md) first |
| `RUNNER_LABEL`, `*_TIMEOUT_MINUTES`, `*_SETUP_COMMAND` | Variables | — | Runner and per-workflow tuning |
| `TAILSCALE_OAUTH_CLIENT_ID`, `TAILSCALE_OAUTH_SECRET` | Secrets | — | Optional Tailscale join for GitHub-hosted runners: the agent runtime joins your tailnet via SHA-pinned [`tailscale/github-action`](https://github.com/tailscale/github-action) (pinned to commit `064b10558093f38325e838ddea35486bdc6b1d5c`, v4.4.0). When unset, all Tailscale steps are skipped entirely (join and teardown). |
| `TAILSCALE_TAGS` | Variable | — | Comma-separated Tailscale tags for the ephemeral node (only used when both OAuth secrets above are set). |

When configured, the tailnet join runs **after** the optional `*_SETUP_COMMAND` hook (setup code never receives tailnet access) and an `if: always() && steps.tailscale-join.outcome != 'skipped'` teardown deregisters the ephemeral node on every exit path after a join was attempted (including agent failure), so persistent self-hosted runners' long-lived tailscale sessions are never touched.

### 6. Create the State Labels

Create the labels configured under `[labels]` in `.agentic-ci.toml`. Review-only needs neither `Ready for work` nor `workflow-changes`, and `standalone-review` does not need `Ready for work`. With Linear or Jira, create `Ready for work`, `ai-pr`, `needs-human` and `workflow-changes` there too. Jira labels cannot contain spaces, see [below](#optional-jira-cloud-issue-tracker-intake).

```bash
gh label create "Ready for work"             --force --color 0E8A16 --description "Issue is queued for the autonomous loop"
gh label create "ai-pr"                      --force --color 1D76DB --description "PR is handled by the loop"
gh label create "ai-review-requested"        --force --color 0F766E --description "Automated review requested (triggers W2)"
gh label create "ai-review-pending"          --force --color 5B616A --description "Automated review in progress"
gh label create "ai-approved"                --force --color 15803D --description "Bot approval verified against live head SHA"
gh label create "needs-human"                --force --color B91C1C --description "Fail-closed escalation: human takeover required"
gh label create "workflow-changes"           --force --color D93F0B --description "Requires workflow/protected-path changes"
```

*(Adjust names to match `[labels]` in your `.agentic-ci.toml`.)*

### 7. Allow the Workflows to Run

- **Public repository:** GitHub blocks `pull_request_target`, the event that starts reviews, by default. [Allow it for `pr-auto-review.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md#allow-pull_request_target).
- **Your organization restricts Actions:** its policy must allow `pull_request_target`, and the actions and reusable workflows of `RecursionFoundry/recursion-foundry-ci`, `actions/*` and `tailscale/github-action`.

### 8. Merge and Start

Merge the branch, then go on with step 4 of the [Quickstart](#quickstart).

### Install `rf-ci` Permanently

You need `rf-ci` on your own machine only for `init` and to check your configuration. To check it, use the version that your workflows pin. v0.2.1 and earlier reject `[pr_admission]`.

**From PyPI** (published automatically on `v*` tags via OIDC Trusted Publishing — no API token secret involved):

```bash
pip install recursion-foundry-ci
```

Or, without installing it into your environment:

```bash
uvx --from recursion-foundry-ci rf-ci --help
```

**Hash-verified GitHub Release wheel** (defense-in-depth alternative — download
`recursion_foundry_ci-<version>-py3-none-any.whl` and `SHA256SUMS.txt` from the
[GitHub Releases](https://github.com/RecursionFoundry/recursion-foundry-ci/releases)
page, then):

```bash
sha256sum --check --strict --ignore-missing SHA256SUMS.txt
pip install --no-deps ./recursion_foundry_ci-*.whl
rf-ci --help
```

**Editable dev install** (working from a clone of this repository):

```bash
pip install -e .
rf-ci --help
```

*(Zero third-party runtime dependencies — Python 3.11+ standard library only.)*

To run the offline test suite, in a clone of `recursion-foundry-ci`:

```bash
pip install -e ".[dev]"
pytest -v
ruff check src tests
```

### Optional: Linear Issue-Tracker Intake

By default the loop is driven by GitHub Issues. To instead drive intake from Linear (issues, labels, and workflow states live in Linear; the PR loop still runs on GitHub), enable the tracker backend in `.agentic-ci.toml`:

```toml
[tracker]
backend = "linear"                 # github (default) | linear
mirror_pr_lifecycle = false        # false (default): the native Linear GitHub
                                   # integration owns routine PR-lifecycle
                                   # transitions; true: rf-ci mirrors them

[linear]
team_key = "REC"                   # your Linear team key, e.g. "REC"
worker_author_name = "…"           # UUID of the user or app that LINEAR_API_KEY belongs
                                   # to: the `id` from the Linear query `{ viewer { id } }`
# Optional outcome-mirroring state names ("" = no-op). Needs-human escalations
# consume state_needs_human on every backend; the lifecycle states below are
# consumed only when mirror_pr_lifecycle = true (state_done is currently
# unconsumed — merge → Done belongs to the native Linear GitHub integration):
state_in_progress = "In Progress"
state_in_review = "In Review"
state_needs_human = "Needs Human"
state_ready = "Backlog"            # state the W6 orphan sweep restores on re-queue
```

**Secret:** set `LINEAR_API_KEY` (a Linear API key — these are **workspace**-scoped: `rf-ci` enforces the `[linear].team_key` scope client-side, but the credential itself can read/write any team in the workspace, so store and rotate it accordingly). It is wired **only** to trusted `rf-ci` steps — the agent runtime never receives it, so a prompt-injected agent cannot read or mutate the tracker (see [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md) §8).

**Native Linear GitHub integration (routine lifecycle transitions).** Linear's GitHub app links `Closes REC-42.` PRs to issues and drives the merge → Done transition natively, so `[tracker].mirror_pr_lifecycle` defaults to `false`: W1 claims the issue without moving it (intake still removes the `Ready for work` label and adds the tracker `ai-pr` label), W1's PR handoff comment is skipped (the PR body's `Closes`/`Part of` cross-reference already links the PR — this applies to GitHub Issues too, where native `Closes #N` / `Part of #N` cross-references link the PR without any mirror comment), and W4's approved mirror returns a successful no-op (`noop="mirror_disabled"`). Set `mirror_pr_lifecycle = true` only if you want `rf-ci` to move the started/review states itself (requires `state_in_progress`/`state_in_review` to be configured); leaving it `false` also reduces the Linear API key's write-scope needs — the token never performs routine lifecycle writes. `needs-human` escalations are never gated by this setting.

**Intake trigger — start with the poller, add the bridge when you need speed:**

- **Scheduled poller (default, zero infra).** [`tracker-intake-poll.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/tracker-intake-poll.yml) runs on a best-effort 15-minute schedule (hosted-runner crons can be delayed or dropped — treat the cadence as "at most every 15 minutes"), lists `Ready for work` issues in dispatchable state types via `rf-ci tracker-list-ready`, skips issues that already have an open/merged PR, and dispatches W1 (capped by the backend-selected `tracker_poller_max_dispatch` — `[linear].poller_max_dispatch` / `[jira].poller_max_dispatch`, default 5 per tick). On the `github` backend — or with the backend's required credentials (`LINEAR_API_KEY` for Linear, `JIRA_EMAIL` + `JIRA_API_TOKEN` for Jira) unset — the tick is a documented no-op that writes a step summary, never a page.
- **Webhook bridge (prompt intake).** GitHub can delay scheduled runs by hours. The reference Cloudflare Worker in [`deploy/linear-webhook-bridge/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/deploy/linear-webhook-bridge/) starts W1 as soon as an issue gets the ready label. Once it works, slow the poller down (for example to hourly) and keep it as the fallback for missed webhooks. If you write your own bridge, it must validate the `Linear-Signature` HMAC, reject replays, and pass **only** the issue identifier — strip titles/descriptions/comments/state from the Linear webhook payload before dispatching (they can arrive and would smuggle attacker-influenced content into the workflow context), exactly as [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md) §8 requires:

  ```json
  {
    "event_type": "linear-issue-ready",
    "client_payload": { "issue_id": "REC-42" }
  }
  ```
  *(On a Jira backend the bridge dispatches `event_type: "jira-issue-ready"` with e.g. `"issue_id": "PROJ-42"`; W1 accepts both types.)*

  W1 re-validates the identifier and re-fetches everything else live from the configured tracker, so a spoofed dispatch can at most waste a run that fails preflight.

**Branch naming:** workers branch as `<branch_prefix><TEAM>-<N>` — e.g. `agent/issue-REC-42` with the default `branch_prefix`. The `TEAM-N` identifier is parsed case-insensitively for the team key and scoped to `team_key`, so other teams' branches never trigger bogus lookups.

**Magic keywords:** the worker opens the PR with `Closes REC-42.` (Linear's GitHub integration auto-closes the issue on merge) or `Part of REC-42.` when work is partial — decided by `rf-ci decide-pr-body`, which switches to `Part of` when a `<!-- ai-deferred-workflows -->` marker comment authored by `worker_author_name` exists (posted through a sentinel file by a trusted step; the agent itself holds no tracker credentials) or when the worker run failed.

W2–W5 escalation and approval outcomes mirror back to the linked Linear issue through `rf-ci tracker-mirror-outcome` (add-only label + optional workflow state + marker-gated PR-link comment; W6's mirror runs inside `rf-ci watchdog-scan` via the same shared helper). With the default `mirror_pr_lifecycle = false`, the `ai-approved` path is a documented no-op (`noop="mirror_disabled"`) — the approval label on the PR and Linear's native PR link are the handoff — while every `needs-human` escalation still mirrors the `needs_human` label + `state_needs_human` transition + PR-link comment; W1's own failure escalations post a plain needs-human label + comment directly (plus a best-effort `state_needs_human` transition, so W1 has full state parity with the other workers on every backend), and the W6 watchdog re-qualifies or escalates stranded claims. Tracker-side `ai-approved` is not a preflight gate — the PR-side label is the authoritative terminal guard (W4 stamps the PR before mirroring, so the inverse state is unreachable via W4) — and the W6 orphan sweep additionally treats it as a blocking marker that stops re-qualification. `github_comment` HITL notifications cannot deliver on Linear intake — configure a chat/webhook HITL backend (`[hitl].backend = slack|telegram|webhook`).

### Optional: Jira Cloud Issue-Tracker Intake

To instead drive intake from Jira Cloud (issues, labels, and workflow statuses live in Jira; the PR loop still runs on GitHub), enable the Jira backend in `.agentic-ci.toml`:

```toml
[tracker]
backend = "jira"                   # github (default) | linear | jira
mirror_pr_lifecycle = false        # false (default): the native Jira GitHub
                                   # integration or a Jira Automation rule owns
                                   # routine PR-lifecycle transitions; true: rf-ci
                                   # mirrors them

[jira]
base_url = "https://jira.example.com"   # clean https:// origin, no path/query
project_key = "PROJ"                    # must match ^[A-Z][A-Z0-9_]*$
worker_author_id = "712020:abc123def456ghi789"
                                        # stable Atlassian accountId of the
                                        # API-token identity (REQUIRED)
# Optional outcome-mirroring status names ("" = no-op). Needs-human escalations
# consume state_needs_human on every backend; the lifecycle statuses below are
# consumed only when mirror_pr_lifecycle = true (state_done is currently
# unconsumed — merge → Done belongs to the native Jira GitHub integration or a
# Jira Automation rule):
state_in_progress = "In Progress"
state_in_review = "In Review"
state_needs_human = "Needs Human"
state_ready = "To Do"              # status the W6 orphan sweep restores on re-queue
```

> [!IMPORTANT]
> **Jira labels cannot contain spaces** (and cannot exceed 255 characters). When `backend = "jira"`, set `[labels].ready_for_work` to a name like `ready-for-work`, because the default `Ready for work` cannot exist in Jira. The same rule applies to the other labels the loop sends to Jira (`ai_pr`, `needs_human`, `workflow_changes`, and `approved` if `mirror_pr_lifecycle = true`). `rf-ci validate-config` fails on such a label in a local run, and only warns in GitHub Actions.

**Secret:** set `JIRA_EMAIL` + `JIRA_API_TOKEN` (the Atlassian basic-auth pair) — see the [secrets table](#5-set-secrets-and-variables). They are wired **only** to trusted `rf-ci` steps — the agent runtime never receives them, so a prompt-injected agent cannot read or mutate the tracker (see [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md) §8).

**Intake trigger — pick one:**

- **Scheduled poller (recommended, zero infra).** [`tracker-intake-poll.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/tracker-intake-poll.yml) runs on a best-effort 15-minute schedule, lists `ready_for_work`-labeled issues in allowed status categories via `rf-ci tracker-list-ready`, skips issues that already have an open/merged PR, and dispatches W1 (capped by `[jira].poller_max_dispatch`, default 5 per tick). With `JIRA_EMAIL`/`JIRA_API_TOKEN` unset, the tick is a documented no-op that writes a step summary, never a page.
- **Webhook bridge.** A small external service fans Atlassian webhooks into GitHub `repository_dispatch`, dispatching `jira-issue-ready` with **only** the issue identifier:

  ```json
  {
    "event_type": "jira-issue-ready",
    "client_payload": { "issue_id": "PROJ-42" }
  }
  ```

  W1 re-validates the identifier and re-fetches everything else live from Jira, so a spoofed dispatch can at most waste a run that fails preflight. Bridge hardening requirements are in [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md) §8.
- **Jira Cloud Automation rule (zero infra, no bridge service).** Jira Cloud's native Automation can fan an issue into the intake trigger directly — add a rule with the **Send web request** action:

  - **URL:** `https://api.github.com/repos/<owner>/<repo>/dispatches`
  - **Method:** `POST`
  - **Headers:** `Authorization: Bearer <fine-grained PAT with repository_dispatch>` and `Content-Type: application/json`
  - **Webhook body:**

    ```json
    {
      "event_type": "jira-issue-ready",
      "client_payload": { "issue_id": "{{issue.key}}" }
    }
    ```

  W1 re-validates the identifier and re-fetches everything else live from Jira, so the payload carries nothing else worth hardening. **Scope the trigger to issues the worker should claim:** W1's preflight re-checks the same allowlist the poller uses — `[jira].intake_allowed_state_categories` (default `["new"]`; dispatchable Jira categories are `new`/`indeterminate`/`done`) — so a dispatch for an issue outside the allowed categories fails closed at preflight and never claims it. But it still burns a run every time the rule fires, so fire the rule only on the statuses you want claimed, e.g. trigger on **Field value changed → Status → equals "To Do"** within the project.

**Branch naming:** workers branch as `<branch_prefix><PROJECT_KEY>-<N>` — e.g. `agent/issue-PROJ-42` with the default `branch_prefix`. The `PROJECT_KEY-N` identifier is parsed case-insensitively for the project key and scoped to `[jira].project_key`, so other projects' branches never trigger bogus lookups.

**Magic keywords:** the worker opens the PR with `Closes PROJ-42.` or `Part of PROJ-42.` when work is partial — decided by `rf-ci decide-pr-body`, which switches to `Part of` when a `<!-- ai-deferred-workflows -->` marker comment authored by `worker_author_id` exists (posted through a sentinel file by a trusted step) or when the worker run failed. The `Part of`/`Closes` semantics are identical to Linear's, **but completion is not**: Linear's GitHub integration auto-closes linked issues on merge, and Jira Cloud's [GitHub integration](https://support.atlassian.com/jira-cloud-administration/docs/integrate-jira-cloud-with-github/) also links `Closes PROJ-42.` PRs to issues and can auto-transition them on merge (configure the workflow transitions in the Jira–GitHub connection settings). This harness has **no merge-triggered mirroring today** — `[jira].state_done` (like `[linear].state_done`) is currently only emitted as the `tracker_state_done` output of `rf-ci validate-config` (available to a future consumer), never consumed. Closing or transitioning a Jira issue on merge belongs to the native integration or a Jira Automation rule, not to `rf-ci`.

**Native Jira GitHub integration (routine lifecycle transitions).** As with Linear, `[tracker].mirror_pr_lifecycle` defaults to `false`: W1 claims the issue without moving it (intake still removes the ready label and adds the tracker `ai-pr` label), the PR handoff comment is skipped (the PR body's `Closes`/`Part of` cross-reference links the PR), and W4's approved mirror returns a successful no-op (`noop="mirror_disabled"`). The native Jira–GitHub connection (or a Jira Automation rule mirroring the recipe above with `state_in_review`/`state_done` transitions keyed on PR events) owns the routine lifecycle; `needs-human` escalations are never gated by this setting.

W2–W5 escalation and approval outcomes mirror back to the linked Jira issue through `rf-ci tracker-mirror-outcome` with the same add-only, marker-gated parity as Linear (label + optional status transition + PR-link comment). With the default `mirror_pr_lifecycle = false`, the `ai-approved` path is a documented no-op (`noop="mirror_disabled"`) while every `needs-human` escalation still mirrors its flag; the W6 watchdog mirrors its needs-human flag and re-qualifies or escalates stranded claims. `github_comment` HITL notifications cannot deliver on Jira intake either — a `PROJ-123` identifier is not a GitHub issue number and fails closed — so configure a chat/webhook HITL backend (`[hitl].backend = slack|telegram|webhook`).

### Optional: Self-Hosted Kubernetes ARC Runners

If you need self-hosted runners (for an internal LLM gateway, private registry, or high-RAM test jobs), see the hardened reference deployment in [`deploy/arc/README.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/deploy/arc/README.md) — including `values-runner-scale-set.example.yaml`, default-deny `networkpolicy-runners.yaml`, and `psa-labels.sh`.

---

## Migrating from Vendored Workflows

Earlier versions of this guide told adopters to copy the workflow bodies, the
[`run-agent`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/.github/actions/run-agent/) composite action, and `.github/prompts/`
into their repositories (~3,500 lines, upgraded by hand). That path still works
for air-gapped forks, but the supported upgrade path is the **SHA-pinned
reusable workflow** form: every workflow now also ships as a
`reusable-*.yml` (`workflow_call`) that a thin caller stub invokes cross-repo.

### Why migrate

- **A fraction of the YAML, zero workflow logic to own** — each caller is
  triggers, job gates, permissions, concurrency, and explicit secrets
  (~60–120 lines including inline guidance); the reusable workflow owns the
  hundreds of lines of run steps.
- **Single-SHA upgrades** — bump one commit SHA to move the entire harness
  (engine, composite actions, prompts, workflow logic) to a new release.
- **Trust boundary preserved** — the reusable workflows check out **your**
  default branch as the trusted control plane (`.agentic-ci.toml` + optional
  prompt overrides) and execute engine + agent logic from the pinned upstream
  revision, never from a PR.

### How to migrate

1. Copy the matching set from [`examples/caller-workflows/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/examples/caller-workflows/)
   (`review-only/`, `standalone-review/` or `full/`) over your vendored workflows, keeping the
   public filenames (`tracker-intake-poll.yml` dispatches `issue-to-pr.yml` by
   name; W5's `workflow_run` filter must match your CI workflow's `name:`).
2. Pin **both** the `uses: …reusable-*.yml@<SHA>` ref and the
   `with: control-plane-ref: <SHA>` input to the same release SHA, v0.5.0 or
   newer. Templates copied from the tag of a release still pin the one before. Do **not** copy `github.sha` or `github.event.repository.default_branch` from this
   repository's own dogfood callers — cross-repo those contexts resolve against
   *your* repository, not the upstream foundry.
3. Delete the vendored `.github/actions/run-agent/`, `.github/prompts/*`
   (unless you keep deliberate overrides), and `.github/opencode-version` —
   the pinned upstream revision supplies them.
4. Keep your `.agentic-ci.toml`, labels, secrets, and variables as-is; the
   secrets contract is unchanged. `CONTROL_PLANE_TOKEN` stays optional when
   calling the public upstream repository and is only required for private
   forks.

### Upgrade flow (single-SHA)

- **Dependabot** (`github-actions` ecosystem) bumps the `uses:` refs
  automatically but does **not** update `with: control-plane-ref:` — sync the
  two in the Dependabot PR (one line per workflow), or use a Renovate
  `customManagers` regex that manages the pair together. Until both are equal, the
  engine and the agent step stay at the old release, often without an error.
- **Upgrading from v0.4.0 or older: do it now.** These versions have a
  [security hole](https://github.com/RecursionFoundry/recursion-foundry-ci/security/advisories/GHSA-rp94-63v8-7fhj).
  The [notes of v0.5.0](https://github.com/RecursionFoundry/recursion-foundry-ci/releases/tag/v0.5.0) have commands for
  every step, and say which older notes to follow first.
- **If your repository has an `.opencode/` folder,** its agents and skills stay as they are.
  Compare them with those of the new release. From v0.4.1, a plugin there must bring its
  packages along, in `.opencode/node_modules/`.
- **Upgrading to v0.5.0:** set both pins in every file. For `review-only/`, that is all. In the
  other sets, change the W5 caller (`ci-review-gate.yml`) in the same pull request. The
  [notes of v0.5.0](https://github.com/RecursionFoundry/recursion-foundry-ci/releases/tag/v0.5.0) have a
  patch for it. Or copy the file of your set again, and put your own changes back, such as the
  name of your CI workflow. This is new in it:
  - `on:` also has `pull_request` with `types: [ready_for_review]`, and the `if:` and the
    `group:` handle that event. So a draft that is marked ready gets its review
    ([details](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md#drafts-marked-ready-w5)). If your CI skips drafts, start it on
    `ready_for_review` too, or the bot can approve code that CI never tested.
  - `cancel-in-progress: false`. So further CI events no longer cancel a CI fix
    ([why](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md#overlapping-ci-events-w5)).

  Do not change only one of the two:
  - **New pins with the old caller** work, but each further CI event still cancels a CI fix.
    After more than `ci_fix_retries` of those, they count as attempts, and the PR can get
    `needs-human`. A draft that is marked ready gets no review until CI runs again.
  - **The new caller with old pins** can lose the run for the newest commit, which then gets
    no review. A draft that is marked ready gets none either.
- **Upgrading from v0.3.0 or older:** with the `opencode` runtime, the agents now need a model
  and its provider, see [OpenCode runtime notes](#opencode-runtime-notes).
- **Upgrading from v0.2.1 or older:** do these three steps in one pull request.
  1. Copy the W2–W5 callers of your set again, and put your own changes back, such as
     the name of your CI workflow in W5 (`ci-review-gate.yml`). The W2–W4 callers from
     v0.2.1 and earlier skip every PR without `ai-pr`, whatever `[pr_admission]` says.
  2. Add `actions: read` to the job `permissions:` of any W2–W5 caller you did not copy. From v0.3.0
     the reusable workflows request it ([what it exposes](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md#what-actions-read-exposes)).
     GitHub does not start a run whose caller grants less: it ends as
     `startup_failure`, without any job. Dependabot does not add the line.
  3. Set both pins to the same release commit in every file, also in those you
     just copied.
- Pin **release SHAs** (tagged `vX.Y.Z`), never branches — refs must be
  immutable and auditable. Release wheels + SHA-256 checksums are published on
  the [GitHub Releases](https://github.com/RecursionFoundry/recursion-foundry-ci/releases)
  page (see [`.github/workflows/release.yml`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/.github/workflows/release.yml)).

---

## Security Posture

The design goal is that every autonomous action fails **closed**: when a guard cannot prove the action is safe, the workflow escalates to `needs-human` instead of proceeding. The threat model is honest about what remains — prompt injection is treated as a *when*, not an *if*, and the architecture is built so a compromised agent still cannot escalate itself.

When `[tracker].backend = "linear"` is enabled, comment-marker authentication (`<!-- ai-deferred-workflows -->`) checks the Linear comment author against `[linear].worker_author_name`. Set it to the UUID of the user or app that `LINEAR_API_KEY` belongs to: run the query `{ viewer { id } }` with that key. An app token (`actor=app`) works the same way, because Linear gives each installed app its own user. A user's comment matches by UUID or email, in any letter case. Prefer the UUID: it never changes, and it keeps the worker's email out of `$GITHUB_OUTPUT`. A user's `name` and `displayName` never match, because they can be changed to impersonate the worker. If Linear credits the worker's comments to a bot (`botActor`) instead of a user, only the bot's exact name matches. Bot names are not unique, so review which apps your workspace installs.

When `[tracker].backend = "jira"` is enabled, the same authentication compares comment authors normalized by `UrllibJiraClient` to the raw `author.accountId` against `[jira].worker_author_id`. The Atlassian `accountId` is stable and immutable, so the bot-name risk above does not exist on Jira — but you must configure the **API-token identity's own accountId** (visible via the Jira REST API for the account backing `JIRA_EMAIL`); configuring a different user's accountId would fail authentication in the same fail-open direction as the Linear case.

> [!WARNING]
> Runtime verification of `[linear].worker_author_name` (an API check that the configured value belongs to the `LINEAR_API_KEY` identity) is **not implemented**. The offline config validation guarantees only format sanity — getting the identity wrong fails open toward auto-close (the worker's own marker fails authentication, flipping the PR body to `Closes TEAM-N` and closing issues with pending protected-path work). Compare the configured value with the `id` that `{ viewer { id } }` returns for `LINEAR_API_KEY`.

Full analysis — STRIDE, App permission matrix, runner-isolation trade-offs, and honest residual risk — lives in [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md), with the non-negotiable invariants and hardening checklist in [`SECURITY.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/SECURITY.md).

---

## Documentation Map

| Document | Audience & Scope |
| --- | --- |
| [`SECURITY.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/SECURITY.md) | Vulnerability reporting, non-negotiable security invariants, and production hardening checklist. |
| [`docs/threat-model.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/threat-model.md) | Full STRIDE analysis, trust-boundary diagram, tri-identity App permission matrix, pwn-request prevention, runner isolation trade-offs, and honest prompt-injection / secret-exposure posture. |
| [`docs/architecture.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/architecture.md) | Deep dive on the 10 production edge cases, `.agentic-ci.toml` schema, HTML state markers, and full `rf-ci` CLI reference. |
| [`docs/sandboxing-and-networking-lessons.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/docs/sandboxing-and-networking-lessons.md) | Field engineering notes on Kata Containers (`kata-qemu-runtime-rs`) + privileged DinD rollback/re-adoption gates, `kube-router` post-DNAT `ECONNREFUSED` egress debugging, and DNS-reliability lessons for CI runners reaching tailnet LLM gateways. |
| [`deploy/arc/README.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/deploy/arc/README.md) | Hardened self-hosted Kubernetes Actions Runner Controller (ARC) reference manifests. |
| [`deploy/linear-webhook-bridge/README.md`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/deploy/linear-webhook-bridge/README.md) | Reference Cloudflare Worker that turns Linear webhooks into W1 dispatches. |
| [`skills/rf-ci-setup/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/skills/rf-ci-setup) | Instructions for coding agents that set up the harness with `rf-ci init`. |
| [`examples/caller-workflows/`](https://github.com/RecursionFoundry/recursion-foundry-ci/tree/main/examples/caller-workflows/) | SHA-pinned thin caller templates (`review-only/`, `standalone-review/` and `full/` sets) for adopting the harness cross-repo without vendoring workflow YAML. |

---

## License

MIT License — see [`LICENSE`](https://github.com/RecursionFoundry/recursion-foundry-ci/blob/main/LICENSE).
