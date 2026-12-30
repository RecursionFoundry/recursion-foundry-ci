# Threat Model

This document defines the threat model, trust boundaries, identity model, and honest security limitations for `recursion-foundry-ci`.

It is written for security engineers, infrastructure reviewers, and platform maintainers evaluating autonomous AI coding/review workflows in GitHub Actions.

---

## 1. System Overview & Assets

`recursion-foundry-ci` is a fail-closed foundry harness (outer loop) that runs a 6-workflow (`W1`–`W6`) autonomous issue-to-PR-to-review loop around your inner-loop agent harness, backed by a deterministic, zero-dependency Python 3.11+ state-machine engine (`rf-ci`).

### Protected Assets

| Asset | Confidentiality | Integrity | Availability | Blast Radius if Compromised |
| --- | --- | --- | --- | --- |
| **Default branch (`main`)** | Medium (public or private repo) | **Critical** | High | Arbitrary code execution in production/CI |
| **Control plane (`.github/**`, `.opencode/**`, `.agentic-ci.toml`)** | Low | **Critical** | High | Persistent backdoor / secret exfiltration across future runs |
| **Worker App & Reviewer App private keys** | **Critical** | **Critical** | Medium | Spoofed code pushes or spoofed `APPROVED` verdicts |
| **ARC Runner App private key (self-hosted only)** | **Critical** | High | High | Rogue runner registration capable of intercepting repository secrets |
| **LLM API / Gateway keys** | **High** | Medium | Medium | Unbounded inference spend or upstream data exfiltration |
| **HITL credentials (`SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID`, `TELEGRAM_BOT_TOKEN`, `HITL_WEBHOOK_URL`)** | High | Medium | Low | Spoofed human approvals or alert suppression |
| **`LINEAR_API_KEY` (Linear tracker backend)** | High | High | Medium | Workspace-scoped credential: issue content exfiltration, escalation-label/state tampering, and comment spoofing across **any team in the workspace** the key can reach (`rf-ci` enforces `[linear].team_key` client-side, but the key itself is not team-scoped) — **no code execution and no GitHub access** (never wired into `run-agent`) |
| **`JIRA_EMAIL` + `JIRA_API_TOKEN` (Jira tracker backend)** | High | High | Medium | Site-scoped basic-auth credential pair: issue content exfiltration, escalation-label/state tampering, and comment spoofing across **any project in the Jira site** the account can reach (`rf-ci` enforces `[jira].project_key` client-side, but the token itself is not project-scoped) — **no code execution and no GitHub access** (never wired into `run-agent`) |
| **Self-hosted Kubernetes node & internal services (ARC only)** | **Critical** | **Critical** | **Critical** | Lateral movement to cluster secrets, databases, or host kernel |

---

## 2. Trust Zones & Boundaries

```text
+-------------------------------------------------------------------------+
| Zone A: Untrusted / Attacker-Influenced Input                           |
|   - GitHub issue bodies & comments, PR diffs, review comments           |
|   - Third-party packages, build scripts, test fixtures                  |
|   - Indirect prompt injections embedded in source files or web fetches  |
+------------------------------------+------------------------------------+
                                     |
                         [Boundary 1: Trusted Control-Plane Checkout
                          & Same-Repo Fork-PR Gate (`allow_fork_prs=false`)]
                                     v
+-------------------------------------------------------------------------+
| Zone B: Ephemeral Runner Execution Environment                          |
|   - GitHub-hosted VM (`ubuntu-latest`) OR self-hosted ARC pod           |
|   - Runs `rf-ci` CLI from trusted default branch                        |
|   - Executes agent runtime (e.g., opencode) on PR checkout              |
|   - Holds short-lived App installation token & LLM virtual gateway key  |
+------------------------------------+------------------------------------+
                                     |
                         [Boundary 2: Tri-Identity GitHub App Scoping
                          & Protected-Path Diff Enforcement]
                                     v
+-------------------------------------------------------------------------+
| Zone C: Repository State & GitHub Control Plane                         |
|   - Branch protection / rulesets on `main`                              |
|   - Labels (`Ready for work`, `ai-pr`, `ai-review-requested`,           |
|     `ai-review-pending`, `ai-approved`, `needs-human`,                  |
|     `workflow-changes`)                                                 |
|   - Immutable workflow definitions on default branch                    |
+-------------------------------------------------------------------------+
```

---

## 3. Tri-Identity GitHub App Permission Matrix

GitHub Actions intentionally suppresses workflow triggers caused by `GITHUB_TOKEN` to prevent infinite recursion. `recursion-foundry-ci` turns this platform rule into a **cryptographic trust boundary** by splitting automation across three single-purpose GitHub Apps plus `GITHUB_TOKEN`:

| Identity | Config Key / Secret | Repository Permissions (Least Privilege) | Explicit Denials | Allowed State Transitions |
| --- | --- | --- | --- | --- |
| **Worker App** | `bots.worker_login` (e.g. `ci-worker[bot]`) | `contents: write`, `pull_requests: write`, `issues: write`, `checks: read`, and `actions: read`, or `actions: write` with the tracker poller (see [below](#worker-app-actions-permission)) | **NO `workflows: write`**, no repo admin, cannot approve own PRs. | W1: push branch, open PR with `ai-pr` (stripping any stray `ai-review-requested`, triggering CI); W5: add `ai-review-requested` on green CI to trigger W2, or push CI-fix commits; W3: push review-fix commits or reclaim no-op rounds with `ai-review-requested`; W4: stamp `ai-approved` (triggering downstream merge policies) or re-add `ai-review-requested` on stale approval. A review-only install has no Worker App: W4 then stamps `ai-approved` with `GITHUB_TOKEN`, which triggers nothing |
| **Reviewer App** | `bots.reviewer_login` (e.g. `ci-reviewer[bot]`) | `pull_requests: write`, `issues: read`, `contents: read`, `checks: read` | **NO `contents: write`**, **NO `workflows: write`** | W2: submit `APPROVE` / `REQUEST_CHANGES` verdicts (triggers W3/W4); W4: dismiss stale approvals |
| **ARC Runner App** *(self-hosted only)* | K8s Secret `arc-github-app` (mounted only in controller/listener, never runner pods) | Repo `administration: write` OR Org `self_hosted_runners: write` | **NO `contents`**, **NO `pull_requests`**, **NO `workflows`** | Ephemeral runner registration & autoscaling |
| **`GITHUB_TOKEN`** | Ephemeral per-job workflow token | Minimal per-job `permissions:` block (`issues: write`, `pull-requests: write`, `checks: read` as needed, and `actions: read` in W2–W6, see [Section 7](#what-actions-read-exposes)) | Never triggers downstream workflows | Non-recursive housekeeping: add/remove `ai-review-pending`, add `needs-human`, post escalation/watchdog comments (`W6`); in a review-only install, also add `ai-approved` (W4) |

**Why this matters:**
1. Even if a compromised Worker agent attempts to approve its own PR, GitHub rejects self-approval and W4 only trusts `bots.reviewer_login`.
2. Even if a compromised Worker agent attempts to push a modified `.github/workflows/*.yml`, GitHub's Git push gate rejects workflow modifications because the Worker App lacks `workflows: write` — **and** `rf-ci scan-protected-paths` scans both compare diffs and PR files (including renames) as a second defense-in-depth layer.
3. Because `W6` (Watchdog) and escalation steps act via `GITHUB_TOKEN` and never re-add `ai-review-requested`, they cannot accidentally trigger runaway loops.

### Worker App `actions` Permission

- **Without the poller: `actions: read`.** Only the W5 CI-fix agent gets a token with it, to read the logs of failed checks (`permission-actions` input of `run-agent`).
- **With the poller (`tracker-intake-poll.yml`): `actions: write`.** The poller starts W1 (`workflow_dispatch`) with a Worker App token. Only that job requests `actions: write`, and it runs no agent. The risk is the App's private key: whoever has it can then also start, cancel and re-run workflows and delete their logs. Do not grant it if you do not use the poller. The [Linear webhook bridge](../deploy/linear-webhook-bridge/README.md) needs its own App instead.

### Review-Only Installs

With only the Reviewer App, no credential in the review workflows can push code: the Reviewer App has `contents: read`, and so does `GITHUB_TOKEN`. The cost is that `ai-approved` comes from `GITHUB_TOKEN`, so it starts no merge workflow. A policy that looks for the label some other way must check who added it and that the approval is for the PR head, because anyone with the Triage role can add a label.

---

## 4. Public-OSS Pwn-Request Prevention

"Pwn requests" occur when a workflow triggered by an untrusted PR (often via `pull_request_target`, `workflow_run`, or `issue_comment`) checks out attacker-controlled code or workflow helpers while holding secrets or write tokens.

`recursion-foundry-ci` defends against pwn requests with six layered controls:

> In public repositories, GitHub blocks `pull_request_target` by default, and an organization or enterprise policy can block it anywhere. W2 needs it; allow it [for that one file only](architecture.md#allow-pull_request_target).
>
> W2 intentionally uses the `pull_request_target` `labeled` trigger (annotated `# zizmor: ignore[dangerous-triggers]`) so the review trigger still fires while a PR is CONFLICTING — plain `pull_request` events die on the missing merge ref and strand the loop silently. The trigger is protected by the same controls as W5's `workflow_run`: the job-level same-repo fork gate, `rf-ci preflight-pr` re-verification, the trusted default-branch control-plane checkout, and a fail-closed event-agnostic context step that re-derives the PR identity from the API under `workflow_dispatch` (never executing dispatch-input-controlled code or refs). With `auto-start`, opening a PR or pushing to it also starts W2, behind the same controls. Pushing needs write access, but organization members can open a PR from an existing branch of a public repository without it, and people with the Triage role can reopen or label one. PRs without `ai-pr` start W2 this way only if `RF_CI_REVIEW_UNLABELED_PRS` is `true`, and Dependabot and Renovate PRs still need `ai-pr`.

| Control | Mechanism | Enforcement Point |
| --- | --- | --- |
| **1. Same-repo fork-PR gate** | `[repo].allow_fork_prs = false` (default) verifies `head.repo.full_name == base.repo.full_name` via live GitHub API. Deleted/null `head.repo` fails closed as a fork. | `rf-ci preflight-pr` (`src/recursion_foundry_ci/preflight.py`) |
| **2. Trusted control-plane checkout** | Workflows check out `rf-ci`, `.agentic-ci.toml`, prompt templates, and helper actions from `repo.default_branch` (`main`), never from the PR head commit. | Workflow design (`W1`–`W6`) |
| **3. Protected-path diff enforcement** | Rejects any change matching `[security].protected_paths` (`^.github/`, `^.opencode/`, `^.agentic-ci.toml$`) across both `filename` and `previous_filename` (catching rename bypasses). Fails closed on missing API fields or HTTP errors. | `rf-ci scan-protected-paths` (`src/recursion_foundry_ci/protected_paths.py`) |
| **4. Linked-issue & PR `workflow-changes` guard** | Checks live labels on both the PR and its linked issue (`<branch_prefix><N>`) so an issue marked `workflow-changes` cannot be smuggled through W3/W5 by dropping a label on one side. | `rf-ci preflight-issue`, `rf-ci preflight-pr` |
| **5. Safe `$GITHUB_OUTPUT` & prompt rendering** | Multi-line outputs use randomized `RF_CI_EOF_<16-hex>` heredoc delimiters (`write_github_outputs`). Prompt rendering substitutes ONLY allowlisted `${VAR}` tokens in a single pass (`rf-ci render-prompt`), preventing recursive expansion or shell injection. | `cli.py`, `prompts.py` |
| **6. Static workflow supply-chain hygiene** | Workflows are linted with `actionlint`, audited for Actions security antipatterns with `zizmor`, scanned for leaked credentials with `gitleaks --redact`, and pin every third-party action to a 40-char commit SHA. | Repository CI + release checklist |

### Which PRs reach the agents (`[pr_admission]`)

Fork PRs stay blocked in every mode. Within the repository, the mode decides whose PRs reach the agents:

| Mode | Who can start a review | Where the worker may run and push (W3, W5) |
| --- | --- | --- |
| `label` (default) | Anyone who can label a PR (triage or higher) | The same PRs |
| `authors` | The same, plus every PR opened by a login in `allowed_authors` | The same PRs |
| `same_repo` | Anyone who can push a branch and open a PR | Only PRs that someone other than the reviewer bot labelled `ai-pr` |

- **The reviewer** reads the PR's text and diff while holding an LLM key and a `pull_requests: write` token. `same_repo` exposes it to more untrusted text and lets anyone with push access spend review budget. `exclude_labels` narrows this. That token can also add labels, so in `same_repo` mode `preflight-pr` ignores an `ai-pr` label that the reviewer bot added when it decides whether the worker may run. The token covers the whole repository, though, so a tricked reviewer could still label a different PR; `label` and `authors` mode do not check who added the label.
- **`REVIEWER_SETUP_COMMAND` runs inside the PR checkout** before the reviewer starts. If it installs dependencies, it runs code chosen by the PR. Do not install dependencies there in `same_repo` mode.
- **The worker** checks out the PR and runs its code while holding a `contents: write` token. Files of the PR can run code as soon as the worker's agent starts, before any request to the model. That is why `same_repo` alone never starts it. Adding a login to `allowed_authors` does: list only agents whose code you would run with that token.
- **W3 and W4 run the PR's own workflow files,** and so does W5 when a draft is marked ready. W3 and W4 start on `pull_request_review`, which takes the workflow from the PR's merge commit, as `pull_request` does, and a review by our reviewer App counts as a trusted actor even on a Dependabot PR. Anyone who can push workflow changes to the repository can already reach its secrets, but Dependabot normally cannot: GitHub withholds secrets from the runs it triggers. So the job gates skip Dependabot and Renovate PRs without `ai-pr`, and skip every PR without it unless an admin sets `RF_CI_REVIEW_UNLABELED_PRS`. Do not add `ai-pr` to a PR that bumps an action. GitHub also holds workflow runs on the Copilot coding agent's PRs until someone approves them, and a review, or marking the PR ready, may start W3, W4 or W5 without that approval, so check such a PR for `.github/` changes first.
- **Admission is not approval of the content.** The protected-path scans run only once W3 or W5 has started the worker on the PR. A PR that is approved without a fix round can carry its author's own changes to `.github/` or other protected paths and still get `ai-approved`. Do not auto-merge on that label alone; require human review of those paths with `CODEOWNERS` or rulesets.
- The job gates are only a first filter. `rf-ci preflight-pr` enforces admission against the live API before any agent starts.

---

## 5. STRIDE Threat Matrix

| Category | Concrete Threat | Mitigation in `recursion-foundry-ci` | Residual Risk / Operational Requirement |
| --- | --- | --- | --- |
| **Spoofing** | External user posts `<!-- ai-deferred-workflows -->` on an issue to prevent auto-close or inject text into the PR body | `decide_pr_body` strictly filters marker comments by `author_login == config.bots.worker_login` on GitHub and `author_login == config.linear.worker_author_name` on Linear (`markers.py`, `recovery.py`, `cli.py`). `UrllibLinearClient` recognizes a comment by a user, which can be a person or an installed app, by the user's UUID or email (in any letter case). It recognizes a comment credited to a bot (`botActor`) only by the bot's exact name. `user.name` and `user.displayName` are never used. Also, `parse_config` requires a non-empty `[linear].worker_author_name` when `[tracker].backend = "linear"`. On Jira, `decide_pr_body` filters by `author.accountId == config.jira.worker_author_id`: `UrllibJiraClient` normalizes comment authors to the raw `accountId` (stable, immutable), and `parse_config` requires a non-empty `[jira].worker_author_id` when `[tracker].backend = "jira"`. | Maintainer must keep `bots.worker_login` accurate on GitHub, and on Linear **must** set `[linear].worker_author_name` to the UUID of the user or app that `LINEAR_API_KEY` belongs to (or the user's email, or the bot's name if Linear credits the worker's comments to a `botActor`). A `user.name` or `displayName` never matches, because they can be changed. Bot names are not unique: a bot that has the configured value as its name is taken for the worker, so workspace admins must review the apps they install. On Jira, the operator **must** set `[jira].worker_author_id` to the API-token identity's own `accountId`; the bot-name risk is Linear-specific. **Residual risk (not implemented):** on Linear, no runtime check verifies that the configured value belongs to the API key's identity — offline config parsing cannot distinguish a display name from a bot name. This is operator discipline; misconfiguration fails open toward auto-close (the worker's own marker fails authentication → `decide_pr_body` emits `Closes TEAM-N` → Linear closes an issue with pending protected-path work). On Linear, prefer the UUID over the email, which keeps the worker's email out of `$GITHUB_OUTPUT` |
| **Spoofing** | Non-reviewer or human comment tries to satisfy bot verdict or count toward review rounds | `reviews.py` filters exclusively by `author_login == config.bots.reviewer_login` and ignores `COMMENTED` and `PENDING` reviews | Branch protection should still enforce human/required-reviewer merge gates |
| **Tampering** | Agent modifies `.github/workflows/`, `.opencode/`, or `.agentic-ci.toml` (or renames a file out of a protected path) | Worker App has no `workflows: write`; `scan-protected-paths` inspects both `filename` and `previous_filename` and escalates to `needs-human`. If a W5 run is cancelled or crashes before its scan, W5 scans before it requests a review, and W4 before it adds `ai-approved` | Repository admins should protect `.agentic-ci.toml` and `.github/` via `CODEOWNERS` / rulesets. See the limits of the scan in [Section 7](#same-uid-runner-boundary-honest-limitation) |
| **Tampering** | Race condition: commits pushed while W2 review is in flight, leaving a stale `APPROVED` verdict or stale `ai-approved` label | W4 validates `live_head_sha == review_commit_id` (`validate_approval_freshness`) and auto-dismisses stale approvals; W5 removes the label unless the bot's last verdict approves exactly the head commit. After a re-run of that commit's CI, it also removes it if the approval is older than the commit (`is_approved_label_stale`, UTC, fail-closed on missing timestamps) | Enable GitHub's native "Dismiss stale pull request approvals when new commits are pushed" as defense in depth |
| **Repudiation** | Silent dead-end or untraceable automated retries | Deterministic hidden HTML markers (`<!-- ai-review-attempt -->`, `<!-- ai-test-fix-attempt -->`, `<!-- ai-watchdog-flagged -->`) record every retry and escalation on the PR timeline; W6 posts evidence-rich flag-only comments | Retain GitHub Actions logs and optional LLM tracing |
| **Information Disclosure** | Prompt-injected agent runs `env` or `cat /proc/self/environ` to exfiltrate LLM keys or tokens | Documented honestly in Section 7: use spend-capped virtual gateway keys, short-lived installation tokens (1h), `gitleaks --redact`, and egress NetworkPolicies | **High-priority operational control:** never place root/admin provider keys or long-lived PATs in runner env |
| **Denial of Service** | Infinite CI/review loops burning runner minutes and LLM budget | Hard caps in `[limits]`: `review_round_limit` (7; in a review-only install it stops only `auto-start` reviews, not requested ones), `review_no_verdict_retries` (2), `ci_fix_retries` (2, plus at most 2 that were stopped before they pushed), `watchdog_max_prs` (25); process-group `timeout -k 30s`; W6 is strictly flag-only | Pair with per-key daily/monthly spend caps at your LLM gateway |
| **Elevation of Privilege** | Fork PR executes on self-hosted `runc` + privileged `dind` runner and escapes container to compromise cluster node | `allow_fork_prs = false` default; NetworkPolicy blocks RFC1918 + `169.254.0.0/16` metadata; `automountServiceAccountToken: false`; PSA `baseline` on controller namespace | **Hard rule:** never allow untrusted fork PRs on `runc` + privileged `dind` runners |

---

## 6. Runner Isolation Analysis

Choosing a runner substrate is the single largest infrastructure security decision when deploying autonomous agents.

| Runner Architecture | Kernel Isolation | Docker / Build Support | Safe for Untrusted Fork PRs? | Operational Complexity | Notes |
| --- | --- | --- | --- | --- | --- |
| **GitHub-hosted `ubuntu-latest`** *(recommended default)* | Ephemeral cloud VM per job (strong hypervisor boundary) | Native Docker | **Yes** (with GitHub's approval gate + `allow_fork_prs = false` for write workflows) | Zero | Best default for almost all repositories |
| **Self-hosted ARC (`runc`, No-DinD mode)** | Shared host Linux kernel (namespaces + cgroups + `RuntimeDefault` seccomp + PSA `baseline`) | None (or remote builder) | **No** (shared kernel + internal network proximity) | Low–Medium | Strongest `runc` posture when jobs don't need Docker |
| **Self-hosted ARC (`runc` + privileged `dind`)** | **Weak** — `privileged: true` disables container isolation for the `dind` sidecar | Full Docker | **NEVER** — untrusted fork PRs MUST be banned | Medium | Acceptable ONLY for private/trusted internal repos with strict compensating controls (fork-PR ban + default-deny egress NetPol + ephemeral `emptyDir`) |
| **Self-hosted ARC + Hardware Micro-VM (Kata Containers / Firecracker)** | Dedicated guest Linux kernel per pod via KVM | Requires validated DinD or decoupled rootless BuildKit | **Potentially** (only after stability + egress + secret-isolation gates pass) | High | See [`docs/sandboxing-and-networking-lessons.md`](sandboxing-and-networking-lessons.md) for real-world Kata + DinD stability findings and rollback gates |
| **Self-hosted ARC + Rootless BuildKit / Kaniko** | Shared host kernel, **no `privileged: true`** | OCI image builds (no arbitrary `docker run` integration services) | **No** without micro-VM, but eliminates privileged DinD host-escape path | Medium | Strong middle ground for image-building pipelines |

**Bottom line:** If you self-host ARC on `runc` with privileged `dind`, treat **fork-PR prohibition + default-deny egress NetworkPolicy + private/trusted-contributor scope** as mandatory compensating controls. Do not claim multi-tenant isolation without verified hardware virtualization.

> **Scope of the DinD escape path (important):** the fork-PR ban is NOT the boundary that protects this substrate. When the DinD sidecar's `docker.sock` is mounted into the runner container (`DOCKER_HOST=unix:///var/run/docker.sock`), **any prompt-injected tool call inside any agent run — including runs on fully trusted repos, where Zone A inputs (issue bodies, dependency code, fetched web content) reach the agent — can execute `docker run --privileged --pid=host` against the privileged daemon and compromise the node kernel.** NetworkPolicy cannot restrict a local unix socket, and `automountServiceAccountToken: false` does not help. This is why the ARC example defaults to **No-DinD**; enable DinD only for trusted-contributor repositories with an accepted, documented residual risk (and prefer rootless BuildKit for image builds).

---

## 7. Prompt Injection & Secret Exposure Posture (Honest Assessment)

Autonomous coding agents read repository files, issue text, dependency READMEs, compiler errors, and review comments — all of which can carry **indirect prompt injections** — and then execute shell commands inside the runner job.

### What Is Exposed Inside an Agent Step

Any secret injected into the agent process environment (for example, `LITELLM_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or a GitHub App installation token exported to `GH_TOKEN`) **is readable by any shell tool call the agent executes**. Prompt instructions ("do not print secrets") are not a security boundary.

### Which Model Provider Gets Your Code

The agent sends the prompt, the PR or issue text, and the files and command output it reads to its model provider.

- **`opencode`:** only to providers in the trusted template `opencode.ci.template.json`; the built-in one has `LLM_BASE_URL`. `run-agent` stops before the agent starts if no model is set or the template does not have its provider. It also denies OpenCode every other provider (`provider.use` policies), including OpenCode's own hosted models and providers that have a key on the runner. **v0.3.0 and older have neither check:** without a model, OpenCode chooses one itself, by default a free one hosted at `opencode.ai`.
- **`claude-code` and `codex`:** to the account that the CLI is signed in to on the runner. Without a model, the CLI uses its own default.

An explicit `allow` policy outranks this if it is in the template, in your trusted `.opencode/opencode.json`, in the OpenCode configuration of a self-hosted runner, or set by the OpenCode Console organization that the runner is signed in to. This is also no egress control: the agent has a shell, and OpenCode offers it web search and web fetch.

### Concrete Mitigations

1. **Virtual, spend-capped, model-scoped LLM gateway keys (strongly recommended):**
   Route agent inference through an LLM proxy (such as LiteLLM) and issue a dedicated virtual key scoped exclusively to the allowed model list with hard daily/monthly dollar budgets and rate limits. Even if exfiltrated, the blast radius is bounded to a single revocable key and small spend cap — never an organization admin key.
2. **Proxy-side credential injection (highest assurance):**
   On self-hosted ARC runners with egress allowlisting, configure an authenticating reverse proxy or gateway that injects upstream provider headers based on pod identity / NetworkPolicy-restricted source, removing raw provider keys from the runner pod environment altogether.
3. **Minimal token lifetime & scope separation:**
   Mint short-lived GitHub App installation tokens inside the workflow step that needs them and revoke or drop them from the environment before running untrusted build/test commands whenever feasible. Never export `WORKER_APP_PRIVATE_KEY` or `REVIEWER_APP_PRIVATE_KEY` into the agent's shell environment — only the derived installation token (scoped to least-privilege repo permissions) should exist during git/API operations.
   The same principle applies to HITL credentials: the `run-agent` composite action resolves the **effective** HITL backend (`RF_CI_HITL_BACKEND` override or `.agentic-ci.toml`) and unsets every HITL credential the active backend does not use (`SLACK_BOT_TOKEN`/`SLACK_CHANNEL_ID`, `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`, `HITL_WEBHOOK_URL`) from the agent's environment, so a repo that only uses Slack for watchdog notifications never hands chat:write + channels:history to an agent run.
4. **L3/L4 and L7 egress controls:**
   Block RFC1918 private networks and cloud metadata (`169.254.0.0/16`) at the CNI layer (`deploy/arc/networkpolicy-runners.yaml`). For higher-sensitivity repositories, place an L7 egress proxy (e.g., Squid / Envoy / Cilium L7 policy) in front of public internet access to restrict outbound domains to `api.github.com`, `github.com`, and required package registries, blocking arbitrary webhook exfiltration endpoints.
5. **Human-in-the-loop merge boundary:**
   `recursion-foundry-ci` stops at `ai-approved` by default. Keeping a human (or separate release policy) in control of merging to `main` ensures prompt injection cannot silently ship unreviewed code to production.
6. **HITL sender authorization (recommended configuration):**
   The interactive `ask()` backends match replies from anyone who can see the channel/chat by default: the confirmation code printed in the question is *not* authentication (any channel member can read and copy it), it only disambiguates concurrent jobs. To close the "spoofed human approval" risk, configure sender allowlists — `[hitl].slack_allowed_user_ids` (Slack member IDs) and/or `[hitl].telegram_allowed_user_ids` (Telegram user IDs) — especially for shared channels; `SlackBackend.ask()` prints a stderr warning when its allowlist is empty.

### What `actions: read` Exposes

W2–W5 request `actions: read` for `GITHUB_TOKEN`, because `rf-ci` needs to know which workflow a check belongs to (see "Duplicate check names" in [`architecture.md`](architecture.md#duplicate-check-names)). In a private repository, the token can then list all workflow runs and read their logs and artifacts, including those of release and deployment workflows. It cannot start, cancel or delete runs. In a public repository, everyone with a GitHub account can read these logs and artifacts anyway.

- **No agent is given this token.** `run-agent` sets both `GH_TOKEN` and `GITHUB_TOKEN` to an App token. W2 and W3 mint theirs without `actions: read`. The W5 agent's App token has always had it, to read the logs of failed checks. W4 runs no agent.
- **A compromised agent can still get it.** The agent, and any PR code it runs, shares the runner and the OS user with the rest of the job. A process it leaves behind can read `GITHUB_TOKEN` from the environment of a later step. In a private repository, this gives untrusted PR text a new way to reach CI logs and artifacts through W2 and W3. In W5 that was already possible. The token expires when the job ends, but what was read by then can be sent anywhere the runner can connect to.
- **What to do:** keep secrets out of artifacts, and do not rely on masking in logs. GitHub masks only exact matches of known secrets in logs, and does not guarantee it. Limit egress as described above.

### What a PR Can Still Tell the Reviewer

The reviewer works in the PR's checkout. Before it starts, `run-agent` replaces what agents load from its root:

- `.opencode/`, `.claude/`, `.agents/`, `.codex/` and `.mcp.json` come from the default branch.
- `opencode.json` and `.npmrc` are removed.
- `tsconfig.json` and `package.json` are placeholders, and `node_modules/` is moved away, also if your `REVIEWER_SETUP_COMMAND` made it. OpenCode would find code of the PR through them, because it imports optional packages that it does not contain. They are back after the review.
- **A plugin in `.opencode/` must bring its packages along,** in `.opencode/node_modules/` or as one bundled file.

**This protection is tested, not guaranteed, for each OpenCode version.** OpenCode can start to load other files. `tests/check_opencode_inputs.py` runs a real OpenCode in a checkout full of such files. It passed for the pinned version, 2.0.26, and for 2.6.6, both on Linux. If you set another `opencode-version`, run it with that one first.

Update from v0.4.0 and older, see the security advisory for v0.4.1. These limits remain:

- **`AGENTS.md` comes from the PR.** OpenCode adds the one in the root to the reviewer's system prompt, and one in a subfolder when the reviewer reads a file there. Claude Code does the same with `CLAUDE.md`, and Codex also reads `AGENTS.override.md`. A PR can therefore add instructions there, but not remove ours. The reviewer reads the PR's text anyway, so treat this like any other prompt injection, and look at changes to these files yourself.
- **Paths in your OpenCode configuration that lead out of `.opencode/` lead to the PR's version.** That applies to `{file:...}`, `skills`, `plugins`, `references` and the commands of MCP servers, in `opencode.json` and in `opencode.ci.template.json`. The same goes for scripts of the repository that a Claude Code hook calls. A plugin or a command from such a path is code from the PR that runs with the reviewer's token. Keep these files inside `.opencode/`.
- **Subfolders keep the PR's version.** Claude Code also loads the skills of a `.claude/` in a subfolder when it works on files there, and what a `CLAUDE.md` includes with `@path`. Treat these like `AGENTS.md`.
- **If you call `run-agent` yourself, `working-directory` must be the root of the PR's checkout,** and nothing above it may come from a PR. `run-agent` does not clean the folders above, where agents, Bun and npm look too. The reusable workflows take care of this.
- **Symbolic links** in these folders are fine if they lead to a file or folder of the repository: `run-agent` copies what the default branch has there. If a link leads nowhere, in a circle or out of the repository, `run-agent` stops when it is in `.opencode/`, for the worker too, and otherwise leaves it out with a warning. The protected-path scan does not know where your links lead, so add those paths to `[security].protected_paths`. Otherwise the worker can change the reviewer's instructions in a PR without the scan noticing, and they apply once it is merged.
- **Version managers can run code from the PR.** In CI, mise trusts the `mise.toml` and `.tool-versions` of the current folder, and these can name programs of the PR. On a self-hosted runner, do not let `python3`, `node`, `opencode`, `claude` or `codex` on the `PATH` be a shim of mise or a similar tool.
- **`REVIEWER_SETUP_COMMAND` and `custom-command` are yours.** `run-agent` cannot know what they load from the checkout.

### Persistent Runners

A runner that is not replaced after each job keeps the files of earlier jobs, such as a PR that your CI checked out and ran. Each reusable workflow therefore empties its workspace first. It does not clean the home directory, `/tmp` or processes that are still running, where a PR's CI run can leave something for the next job. Use ephemeral runners, or run the agents on runners that never run a PR's code in CI.

### Same-UID Runner Boundary (Honest Limitation)

All guard execution after the agent step — `scan-protected-paths`, `decide-*`, config reload — runs on the same runner job and, by default, under the **same OS user (UID) as the agent process**. A fully compromised agent process can therefore, in principle, tamper with anything that same UID can write: installed `rf-ci` modules in site-packages, the worktree, or (without mitigations) the runner's `GITHUB_ENV`/`GITHUB_PATH` state files. `chmod`-based read-only markers or hash manifests are **not** real boundaries under a single UID.

What the shipped implementation actually does (defense-in-depth, not isolation):

1. `GITHUB_ENV`, `GITHUB_OUTPUT`, `GITHUB_PATH`, `GITHUB_STEP_SUMMARY`, and `GITHUB_STATE` are **scrubbed from the agent's environment** before the runtime starts, so trivially redirecting post-agent verification requires actively locating runner state files instead of echoing into `$GITHUB_PATH`.
2. Untrusted PR-supplied agent configuration (`.opencode/`, `opencode.json*`, and for the reviewer also `.claude/`, `.agents/`, `.codex/`, `.mcp.json` and the root `tsconfig.json`, `package.json` and `node_modules/`) is **removed from the worktree and replaced with the trusted control-plane copy**, a placeholder or nothing before the agent starts. For the limits, see [What a PR Can Still Tell the Reviewer](#what-a-pr-can-still-tell-the-reviewer).
3. After the agent step, workflows empty the workspace, except that W1, W3 and W5 keep the worker's worktree. They **re-checkout the control plane from the server (fresh `actions/checkout` of the default branch) and force-reinstall `rf-ci`** before any post-agent guard. Because the re-checkout happens *after* the agent exited, it cannot have been influenced by the agent **through the workspace** — unlike a pre-agent snapshot (also same-UID writable) or the live `_control_plane` directory. This restores both the binary and the config that post-agent guards read. `$HOME`-scoped residue is scrubbed in the same sweep (global `~/.gitconfig` with a hostile `core.hooksPath` would otherwise execute inside the re-checkout's git operations) and `PYTHONNOUSERSITE=1` is set at job level so user-site Python packages cannot shadow the freshly reinstalled engine. A same-UID process could still theoretically tamper with runner-internal state outside the workspace; see the boundary statement below. **If the cleanup, a re-checkout or the reinstall fails, the later steps still run,** with their tokens and the `rf-ci` that was installed while the agent ran. Do not rely on the guards of a run in which one of these steps is red.
4. The worker App token's git credential (`http.extraheader`) is written **after** the caller setup hook and removed in an `if: always()` cleanup step, minimizing the window in which it sits in `.git/config`.
5. `scan-protected-paths` remains the detection layer for what actually lands on the branch; branch protection and the human merge gate remain the enforcement layers. Its limits:
   - W4 and W5 know from PR comments by `github-actions[bot]` whether a CI fix still needs a scan. People and other Apps cannot post as that account, but every workflow in the repository can, and the worker's token can edit and delete comments and add labels. The scan catches a worker that changes protected files, not one that also uses its token to hide it.
   - W3 scans only at the end of its own run. If CI and the review of its commit finish earlier, or if the W3 run crashes, W4 can add `ai-approved` before or without that scan.

**If you need stronger assurance**, move post-agent verification into a **separate workflow job** (fresh runner, `needs:` on the agent job) or run agents in micro-VMs — the workflow structure supports adding a verification job without engine changes. What does NOT work is pretending file-permission hardening inside the same UID is a security boundary.

---

## 8. Tracker Integration (W1 Intake)

W1 (`issue-to-pr.yml`) accepts three intake triggers: GitHub `issues: [labeled]`, `repository_dispatch: [linear-issue-ready, jira-issue-ready]` (a tracker webhook bridge), and `workflow_dispatch` (manual and scheduled-poller entry point). The `[tracker].backend` config selects which tracker the issue guards, comments, labels, and outcome mirroring address.

### Dispatch payload trust boundary

`repository_dispatch` payloads (`github.event.client_payload.*`) are attacker-writable free-form JSON. The workflow treats them accordingly:

1. **Only `issue_id` is consumed**, as an opaque string passed through a step `env:` — never interpolated into a `run:` block (no template injection surface).
2. `rf-ci` re-validates the identifier strictly against the configured backend (canonical GitHub issue number, team-key-scoped `TEAM-N` for Linear, or project-key-scoped `PROJ-123` for Jira) and fails closed on anything else.
3. Everything else about the issue is **re-fetched live** from the configured tracker by `preflight-issue`, which enforces the same label/state/blocking-label guards as the GitHub path. A spoofed dispatch can therefore never inject content, labels, or state into the run — at most it wastes a run that fails its preflight.

### `LINEAR_API_KEY` / Jira credential exposure posture

`LINEAR_API_KEY` is wired **only** to trusted steps that construct `rf-ci` tracker clients themselves: the identity/content resolution pre-step, `preflight-issue`, the W2–W5 `preflight-pr` guards (needed on a Linear backend to verify the linked issue's workflow-changes / needs-human state — the client is constructed lazily, so non-Linear-linked branches never touch Linear), and the trusted tracker-write steps (container guidance, safety-net escalation, branch-missing escalation, worker-failure escalation, cancellation breadcrumb, deferred-work posting, outcome mirroring). It is **never** passed to the `run-agent` composite action: the agent shell holds no tracker credentials on either backend, so a prompt-injected agent cannot read or mutate the tracker (on Linear it cannot even post the deferred-work marker directly).

The Jira backend follows the identical isolation pattern: `JIRA_EMAIL` and `JIRA_API_TOKEN` (the Atlassian basic-auth pair — `UrllibJiraClient` authenticates with `email:token`) are wired **only** to the same trusted `rf-ci` steps (intake fetch, `preflight-issue`, `preflight-pr`, tracker writes, mirroring, watchdog scan) and **never** to `run-agent`. The credential pair is site-scoped: `rf-ci` enforces `[jira].project_key` client-side for issue scoping, but the token can read/write any project the account can reach — store and rotate it accordingly (same posture as `LINEAR_API_KEY` above).

Mirrored outcome comments (`tracker-mirror-outcome`, REC-41) are gated by dedicated mirror markers counted over the tracker issue's existing comments **without author filtering** — distinct from the GitHub-side `<!-- ai-... -->` markers, which stay author-filtered to `github-actions[bot]`. The weaker tracker-side filter is a deliberate trade with bounded blast radius: any workspace member with comment access to the issue can post a marker and (a) permanently suppress future mirror **comments** (label and state mutations stay unconditional and idempotent, so an escalation can never be silenced) or (b) flip one orphan-sweep re-queue into a needs-human escalation (the more conservative outcome). Both effects are advisory and require interactive tracker write access; `count_marker`-based gating never gates a label or state mutation.

The worker prompt receives the issue title, description, and recent comments as `ISSUE_CONTENT`, fetched by the trusted pre-step via `rf-ci tracker-get-issue` and bounded (last 10 comments, 2 KB per comment, 16 KB total) before entering `$GITHUB_OUTPUT`. The prompt marks this content as untrusted data — it is attacker-writable input exactly like the issue body the GitHub path previously read via `gh issue view`.

### Deferred-work marker sentinel

The `<!-- ai-deferred-workflows -->` marker authorizes `decide_pr_body`'s `Part of` (no auto-close) decision, so **marker authorship is load-bearing**. Because the agent shell holds no tracker credentials, the worker writes the marker to a sentinel file (`${RUNNER_TEMP}/w1-deferred-work.md`, job-scoped and pre-cleared at run start) and a **trusted post-agent step** posts it:

| Backend | Posting identity | Why |
| --- | --- | --- |
| GitHub | Worker App installation token (`orchestration-token` step) | `decide_pr_body` filters marker comments by `bots.worker_login`; posting via `GITHUB_TOKEN` (`github-actions[bot]`) would fail the author filter and flip the PR body to `Closes #N`, auto-closing issues with pending protected-path work |
| Linear | `UrllibLinearClient` authenticated as the API-key identity | `decide_pr_body` filters by `[linear].worker_author_name`, which must name the API-key identity (see the Spoofing row in Section 5) |
| Jira | `UrllibJiraClient` authenticated as the API-key identity | `decide_pr_body` filters by `[jira].worker_author_id`, which must name the API-key identity (the Atlassian `accountId` — a stable, immutable identifier; see the Spoofing row in Section 5) |

The trusted step validates the sentinel's first line is exactly `<!-- ai-deferred-workflows -->` and refuses to post a malformed marker. Spoofing power is unchanged relative to the pre-Linear design: an agent could already post an issue comment under the worker identity via its GitHub App token; the sentinel just makes the Linear path (where the agent has no credentials at all) reach parity through a sanctioned channel.

### Scheduled poller checkout trust decision (REC-34)

The scheduled poller (`tracker-intake-poll.yml`, PR 3b) is **not** a PR workflow: the same-repo fork gate and the PR workflows' dedicated `_control_plane` checkout do not apply. Its checkout is trusted **by construction** — a scheduled run always executes against the default branch, the checkout step never overrides `ref:`, and it keeps `persist-credentials: false`. Pinning this property as a structural-test invariant (rather than adding a `_control_plane` copy) keeps the poller minimal without weakening the control-plane guarantee. A `ref:` override fails the invariant; the blind spot it does NOT cover is a workflow trigger that checks out a non-default ref *without* one (e.g. adding `push`, or a `workflow_dispatch` against a branch) — that change requires explicit trusted-ref treatment in the checkout.

### Tracker webhook bridge requirements (operational)

For Linear, [`deploy/linear-webhook-bridge/`](../deploy/linear-webhook-bridge/README.md) is a reference Cloudflare Worker that meets these requirements. There is none for Jira. A deployed bridge runs outside this repository's trust boundary and MUST, before dispatching:

1. Validate the tracker's webhook signature against a shared secret — Linear's `Linear-Signature` HMAC, or Atlassian's webhook signature/shared secret for Jira Cloud.
2. Reject replays: dedupe on the tracker-equivalent of (delivery ID, issue ID, status/label transition).
3. Pass **only** `issue_id` in `client_payload` (`"REC-42"` for Linear, `"PROJ-42"` for Jira) — never titles, descriptions, comments, or state, which would otherwise smuggle attacker-influenced content into the workflow context.

How the reference bridge does it:

| Threat | Control |
| --- | --- |
| Forged webhook | `crypto.subtle.verify` checks the HMAC over the raw bytes, before parsing. |
| Replay | The signed `webhookTimestamp` must be within 60 seconds. Dispatched changes are remembered for a day by delivery ID and by issue, action and `updatedAt`. The delivery ID header is not signed, so it is not enough alone. |
| Duplicate dispatch cancels a running worker | A Durable Object per issue lets one request claim a change. A failed dispatch releases the claim, so Linear's 1-minute retry can succeed. Changes older than 5 minutes are ignored, because the poller may have started W1 since. W1 can still start twice if a poll lands before W1 has claimed the issue, or if GitHub accepts a dispatch but its answer is lost. |
| Untrusted text in the workflow | Only an identifier that matches the grammar and the team key is sent. |
| Stolen installation token | It is limited to one repository and `contents: write`, and is never stored or logged. |
| Stolen App private key | It is not limited by the token's scope. Use an App for the bridge only, with one permission, installed on one repository, and protect the default branch. |

Without the bridge, the scheduled poller is the default intake and needs none of this. With it, keep the poller as the fallback. See [`architecture.md`](architecture.md#linearjira-issue-tracker-intake-multi-trigger) for the path from one to the other.

### Known limitation: `github_comment` HITL backend on Linear/Jira intake

`rf-ci hitl-notify` / `hitl-ask` calls carry `|| true` and the escalation comments/labels on the tracker are routed through `tracker-comment` / `tracker-label`, so nothing breaks — but the `github_comment` HITL backend cannot deliver on a Linear or Jira intake (a `TEAM-123` or `PROJ-123` identifier is not a GitHub issue number and fails closed). Repositories driving intake from Linear or Jira should configure a chat/webhook HITL backend (`[hitl].backend = slack|telegram|webhook`) to receive the out-of-band notification; the tracker itself always receives the label + comment escalation. `rf-ci validate-config` rejects the combination in a local run. It never stops a workflow over it: a step that passes `RF_CI_HITL_BACKEND` gets a warning, and one that does not (as in the shipped workflows) says nothing, because the `HITL_BACKEND` variable may override the file.

