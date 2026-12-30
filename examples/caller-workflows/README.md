# Consumer Caller Templates

Thin, SHA-pinned caller stubs that run the `recursion-foundry-ci` foundry
harness (`W1`–`W6` + the tracker intake poller) **from this upstream
repository** via `workflow_call` — no vendored workflow YAML, no copied
composite actions, no copied prompts. Each stub is ~60–120 lines of
trigger/permission/concurrency wiring plus one `uses:` call.

See the main [README migration guide](../../README.md#migrating-from-vendored-workflows)
for the full adoption and upgrade story.

## Template sets

| Directory | Workflows | GitHub Apps | For |
| --- | --- | --- | --- |
| [`review-only/`](review-only/) | W2, W4, W6 | Reviewer | Reviews of PRs from any agent or person. The author makes the fixes. Start here. |
| [`standalone-review/`](standalone-review/) | W2, W3, W4, W5, W6 | Reviewer, Worker | The same, plus automatic fixes for failing CI and review comments. No W1, no tracker intake. |
| [`full/`](full/) | W1, poller, W2, W3, W4, W5, W6 | Reviewer, Worker | The complete issue → reviewed-PR loop with Linear, Jira or GitHub Issues intake. |

Use the files of one set only. `pr-auto-review.yml` differs: in `review-only/` it
starts the reviews itself (`auto-start`), in the other two sets W5 requests them.
Next to W5, the `review-only/` file would review PRs twice.

## Adoption checklist

`rf-ci init` does steps 1 to 4 with you and lists what is left (see the
[Quickstart](../../README.md#quickstart)). By hand, in short
([all steps](../../README.md#set-up-by-hand)):

1. Copy the chosen set into your repository's `.github/workflows/`
   **keeping the public filenames** (`tracker-intake-poll.yml` dispatches
   `issue-to-pr.yml` by name, and W6 looks for the files of W3, W4 and W5). In
   `ci-review-gate.yml`, change `workflows: [CI]` to the `name:` of your CI
   workflow. GitHub reads it as a pattern: put a `\` before each of
   `\ * ? + ! [ ]` in the name, and quote it, as in `['C/C\+\+ CI']`.
2. Check the pin. Every file names one upstream commit twice: the
   `uses: …reusable-*.yml@<SHA>` ref and the matching `control-plane-ref: <SHA>`
   input. Keep both equal, and the same in all files. The templates need
   **v0.5.0 or newer**. If you copy them from the tag of a
   [release](https://github.com/RecursionFoundry/recursion-foundry-ci/releases), they
   still pin the one before, because a commit cannot contain its own hash. Then set both
   to the commit of that tag.
3. Create the GitHub Apps of your set and store their keys as
   `REVIEWER_APP_PRIVATE_KEY` and, except for `review-only/`,
   `WORKER_APP_PRIVATE_KEY`. The Worker App needs `actions: read`, or
   `actions: write` if you use the poller. The default OpenCode runtime also needs
   `LLM_API_KEY`, and `[tracker]` with Linear or Jira needs that tracker's keys.
   Other secrets are optional: what they enable stays off while they are unset. The
   main README lists [all of them](../../README.md#5-set-secrets-and-variables).
4. Add `.agentic-ci.toml` (schema in
   [`.agentic-ci.example.toml`](../../.agentic-ci.example.toml)) to your
   default branch — it is the trusted control plane the reusable workflows
   check out from **your** repository. Optional prompt overrides live in your
   `.github/prompts/`; everything else (engine, composite actions, bundled
   defaults) comes from the pinned upstream revision. An `.opencode/` folder in
   your repository replaces the bundled one as a whole.
5. Choose which PRs are reviewed with `[pr_admission]`. By default that is only
   PRs labelled `ai-pr`; the other modes also need the repository variable
   `RF_CI_REVIEW_UNLABELED_PRS`. Read "PR admission" in
   [`docs/architecture.md`](../../docs/architecture.md) before changing it.
6. In a public repository, or if your organization blocks it,
   [allow `pull_request_target`](../../docs/architecture.md#allow-pull_request_target)
   for `pr-auto-review.yml`. Otherwise no review starts.

## Upgrade flow (single-SHA)

Bump the SHA in both places of every caller to upgrade the whole harness:

- **Dependabot** (`github-actions` ecosystem) updates the `uses:` refs
  automatically but does **not** touch `with: control-plane-ref:` — sync the
  two in the Dependabot PR (a one-line edit per workflow). Until both are equal, the
  engine and the agent step stay at the old release, often without an error.
- **Renovate** can manage both with a `customManagers` regex matching the
  `reusable-*.yml@<SHA>` / `control-plane-ref: <SHA>` pair.
- **Upgrading from v0.4.0 or older: do it now.** These versions have a
  [security hole](https://github.com/RecursionFoundry/recursion-foundry-ci/security/advisories/GHSA-rp94-63v8-7fhj).
  The [notes of v0.5.0](https://github.com/RecursionFoundry/recursion-foundry-ci/releases/tag/v0.5.0) have commands for
  every step, and say which older notes to follow first.
- **Upgrading to v0.5.0:** set both pins in every file. For `review-only/`, that is all. In the
  other sets, change the W5 caller (`ci-review-gate.yml`) in the same pull request. The
  [notes of v0.5.0](https://github.com/RecursionFoundry/recursion-foundry-ci/releases/tag/v0.5.0) have a
  patch for it. Or copy the file of your set again, and put your own changes back, such as the
  name of your CI workflow. This is new in it:
  - `on:` also has `pull_request` with `types: [ready_for_review]`, and the `if:` and the
    `group:` handle that event. So a draft that is marked ready gets its review
    ([details](../../docs/architecture.md#drafts-marked-ready-w5)). If your CI skips drafts, start it on
    `ready_for_review` too, or the bot can approve code that CI never tested.
  - `cancel-in-progress: false`. So further CI events no longer cancel a CI fix
    ([why](../../docs/architecture.md#overlapping-ci-events-w5)).

  Do not change only one of the two:
  - **New pins with the old caller** work, but each further CI event still cancels a CI fix.
    After more than `ci_fix_retries` of those, they count as attempts, and the PR can get
    `needs-human`. A draft that is marked ready gets no review until CI runs again.
  - **The new caller with old pins** can lose the run for the newest commit, which then gets
    no review. A draft that is marked ready gets none either.
- **Upgrading from v0.3.0 or older:** with the `opencode` runtime, the agents now need a model
  and its provider, see [OpenCode runtime notes](../../README.md#opencode-runtime-notes).
- **Upgrading from v0.2.1 or older:** do these three steps in one pull request.
  1. Copy the W2–W5 callers of your set again, and put your own changes back, such as
     the name of your CI workflow in W5 (`ci-review-gate.yml`). The W2–W4 callers from
     v0.2.1 and earlier skip every PR without `ai-pr`, whatever `[pr_admission]` says.
  2. Add `actions: read` to the job `permissions:` of any W2–W5 caller you did not copy. From v0.3.0
     the reusable workflows request it ([what it exposes](../../docs/threat-model.md#what-actions-read-exposes)).
     GitHub does not start a run whose caller grants less: it ends as
     `startup_failure`, without any job. Dependabot does not add the line.
  3. Set both pins to the same release commit in every file, also in those you
     just copied.
- Re-pin to a **release SHA** (tagged `vX.Y.Z`), never a branch — refs must be
  immutable and auditable.

## Security notes

- `secrets:` are always passed **explicitly** — never `secrets: inherit` — so
  each workflow receives only the credentials its steps use, and tracker
  credentials never reach the agent runtime.
- `CONTROL_PLANE_TOKEN` is only needed when you pin a **private fork** of the
  upstream repository; the public upstream checkouts work with your
  repository's own `GITHUB_TOKEN`.
- The job `permissions:` blocks are downgrade-only caps on the reusable
  workflow's `GITHUB_TOKEN`; keep them exactly as shipped. If one grants less than
  the reusable workflow requests, the run does not start.
