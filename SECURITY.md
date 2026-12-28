# Security Policy

`recursion-foundry-ci` is a fail-closed foundry harness (outer loop) that orchestrates autonomous AI coding and review agents (inner-loop agent harnesses) inside GitHub Actions with repository write access. Because agent runs execute untrusted text (issues, PR diffs, review comments, third-party dependencies) alongside privileged repository tokens and LLM credentials, this project treats **fail-closed security boundaries** as a primary architectural invariant rather than an afterthought.

For the full STRIDE analysis, trust-boundary matrix, runner isolation trade-offs, and secret exposure model, read [`docs/threat-model.md`](docs/threat-model.md).

---

## Supported Versions

| Version | Supported |
| --- | --- |
| Latest release, `main` | Yes |

Security fixes are released on `main` and tagged as minor/patch releases. Pin reusable workflows and GitHub Actions to **immutable 40-character commit SHAs** rather than mutable branch names or major tags.

---

## Reporting a Vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Please report suspected vulnerabilities privately using **GitHub Private Vulnerability Reporting** on this repository:

- Navigate to **Security -> Advisories -> Report a vulnerability** to open a private security advisory directly with the maintainers.

Include:
- Affected component (`rf-ci` CLI module, workflow `W1`–`W6`, composite action, or a reference deployment under `deploy/`)
- Reproduction steps or proof-of-concept payload (e.g., crafted PR branch, label sequence, prompt injection vector, or workflow trigger)
- Impact assessment (privilege escalation, workflow recursion, token leakage, protected-path bypass, etc.)

### Response Targets

- **Acknowledgment:** within 48 hours
- **Initial triage & severity assessment:** within 5 business days
- **Coordinated disclosure:** we will work with you on a fix and advisory timeline before public disclosure

---

## Non-Negotiable Security Invariants

Deployers operating `recursion-foundry-ci` in production MUST preserve the following invariants:

### 1. Dual GitHub App Identity Separation
Never collapse the Worker App and Reviewer App into a single identity or reuse a personal access token (PAT). A review-only install (W2, W4 and W6) has just the Reviewer App; never give that App the Worker's permissions to add fixes later:
- **Worker App (`bots.worker_login`):** writes code, opens PRs with `ai-pr` (W1), pushes commits (W1/W3/W5), and adds `ai-review-requested` on green CI (W5) or no-op round reclaim (W3). Must **never** hold `workflows: write` permission. Grant `actions: write` only if you use the tracker poller, which needs it to start W1; otherwise `actions: read` is enough (see [`docs/threat-model.md`](docs/threat-model.md#worker-app-actions-permission)).
- **Reviewer App (`bots.reviewer_login`):** submits `APPROVE` / `REQUEST_CHANGES` reviews and triggers W3/W4. Must **never** push code or hold `contents: write`.
- **`GITHUB_TOKEN` (default workflow token):** used for non-triggering housekeeping (`needs-human`, `ai-review-pending`, escalation comments) so GitHub's built-in non-recursion rule guarantees a workflow cannot trigger itself.

### 2. Same-Repo Fork-PR Gate (`allow_fork_prs = false`)
By default, `[repo].allow_fork_prs = false` enforces `head.repo.full_name == base.repo.full_name` in `rf-ci preflight-pr` (and fails closed if `head.repo` is null/deleted).
- **Self-hosted runners on `runc` + privileged `dind` MUST NEVER enable `allow_fork_prs = true` or accept untrusted fork PRs.** Container breakout from privileged `dind` onto the host kernel is a well-known risk without hardware virtualization (see [`docs/threat-model.md`](docs/threat-model.md#6-runner-isolation-analysis) and [`docs/sandboxing-and-networking-lessons.md`](docs/sandboxing-and-networking-lessons.md)).
- Never add a `pull_request_target` workflow that executes untrusted PR code. W2 uses this event for same-repo PRs only, runs the default branch's workflow, and tells the reviewer to treat the PR checkout as data. Where GitHub or your organization blocks the event, [allow it for `pr-auto-review.yml` only](docs/architecture.md#allow-pull_request_target).

### 3. Trusted Control-Plane Checkout
Workflow orchestration scripts, `rf-ci`, `.agentic-ci.toml`, and prompt templates MUST always be loaded from the trusted default branch (`repo.default_branch`), never from an untrusted PR head checkout. The PR branch is treated strictly as data / target workspace.

### 4. Protected Control-Plane Path Enforcement
The default `[security].protected_paths` regexes block autonomous modifications to:
- `^.github/`
- `^.opencode/`
- `^.agentic-ci.toml$`

Both `rf-ci preflight-pr` (checks `workflow-changes` label on PR and linked issue) and `rf-ci scan-protected-paths` (inspects paginated PR files and compare diffs, including `previous_filename` on renames) fail closed on API errors and escalate immediately to `needs-human`.

### 5. Secret & Prompt Injection Hygiene
- **Assume agent shell commands can read process environment variables.** Any LLM API key passed into the agent container (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `LITELLM_API_KEY`, etc.) is reachable by prompt-injected tool calls. Use **virtual, spend-capped, model-scoped gateway keys** (e.g., LiteLLM proxy virtual keys) or proxy-side credential injection rather than root provider keys.
- **Never pass secrets to `rf-ci render-prompt`.** Prompt rendering uses strict single-pass allowlisted `${VAR}` substitution (`--allow` / `--require`) so substituted untrusted issue/PR text cannot expand other variables.
- **Keep CI supply-chain scanners active:** `actionlint`, `zizmor`, `gitleaks --redact`, and SHA-pinned GitHub Actions.

---

## Hardening Checklist for Production Deployments

- [ ] Two distinct GitHub Apps installed with least-privilege permissions (no `workflows: write` on either App; `actions: write` on the Worker App only with the tracker poller). For review-only, just the Reviewer App.
- [ ] `pull_request_target` allowed for `pr-auto-review.yml` only, not for all workflows.
- [ ] Branch protection / rulesets on `main` requiring human review or signed approvals before merge (W4 labels `ai-approved`; autonomous merge is opt-out by default).
- [ ] `[repo].allow_fork_prs = false` verified in `.agentic-ci.toml`.
- [ ] All third-party GitHub Actions pinned to full 40-char commit SHAs.
- [ ] LLM credentials scoped via spend-capped virtual gateway keys (never org-admin provider keys).
- [ ] For self-hosted ARC runners: default-deny Kubernetes `NetworkPolicy` blocking RFC1918 + `169.254.0.0/16` metadata (`deploy/arc/networkpolicy-runners.yaml`), PSA labels (`deploy/arc/psa-labels.sh`), and strict fork-PR prohibition unless hardware micro-VM isolation is verified end-to-end.
