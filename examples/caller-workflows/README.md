# Consumer Caller Templates

Thin, SHA-pinned caller stubs that run the `recursion-foundry-ci` foundry
harness (`W1`–`W6` + the tracker intake poller) **from this upstream
repository** via `workflow_call` — no vendored workflow YAML, no copied
composite actions, no copied prompts. Each stub is ~60–100 lines of
trigger/permission/concurrency wiring plus one `uses:` call.

See the main [README migration guide](../../README.md#migrating-from-vendored-workflows)
for the full adoption and upgrade story.

## Template sets

| Directory | Workflows | For |
| --- | --- | --- |
| [`full/`](full/) | W1, poller, W2, W3, W4, W5, W6 | Repositories adopting the complete issue → reviewed-PR loop with Linear/Jira/GitHub-Issues intake. |
| [`standalone-review/`](standalone-review/) | W2, W3, W4, W5, W6 | Repositories that only want the verification & review harness on PRs opened by **any** agent (no W1, no tracker intake, no scheduled poller). A minimal review-only install is **W2 + W6**, where W6 accepts approved PRs without `ai-approved` and leaves PRs with requested changes to their author (add W4 for SHA-exact `ai-approved` stamping; without the Worker App key, the label triggers no other workflow). See "Review-only install" in [`docs/architecture.md`](../../docs/architecture.md) for how reviews start without W5. |

## Adoption checklist

1. Copy the chosen set into your repository's `.github/workflows/`
   **keeping the public filenames** (`tracker-intake-poll.yml` dispatches
   `issue-to-pr.yml` by name; W5's `workflow_run` filter names your CI
   workflow).
2. Replace the pinned SHA in **both** places in every file: the
   `uses: …reusable-*.yml@<SHA>` ref and the matching
   `control-plane-ref: <SHA>` input. Pin to the SHA of the latest
   [release](https://github.com/RecursionFoundry/recursion-foundry-ci/releases)
   (the templates ship pinned to a known-good revision — always re-pin before
   adopting).
3. Provision the two least-privilege GitHub Apps and set the secrets listed in
   the main README (`WORKER_APP_PRIVATE_KEY` / `REVIEWER_APP_PRIVATE_KEY` plus
   the optional HITL / tracker / LLM secrets you use). Only the secrets each
   workflow marks `required` are mandatory; every other line degrades to a
   documented no-op when unset.
4. Add `.agentic-ci.toml` (schema in
   [`.agentic-ci.example.toml`](../../.agentic-ci.example.toml)) to your
   default branch — it is the trusted control plane the reusable workflows
   check out from **your** repository. Optional prompt overrides live in your
   `.github/prompts/`; everything else (engine, composite actions, bundled
   defaults) comes from the pinned upstream revision.
5. Choose which PRs are reviewed with `[pr_admission]`. By default that is only
   PRs labelled `ai-pr`; the other modes also need the repository variable
   `RF_CI_REVIEW_UNLABELED_PRS`. Read "PR admission" in
   [`docs/architecture.md`](../../docs/architecture.md) before changing it.

## Upgrade flow (single-SHA)

Bump the SHA in both places of every caller to upgrade the whole harness:

- **Dependabot** (`github-actions` ecosystem) updates the `uses:` refs
  automatically but does **not** touch `with: control-plane-ref:` — sync the
  two in the Dependabot PR (a one-line edit per workflow).
- **Renovate** can manage both with a `customManagers` regex matching the
  `reusable-*.yml@<SHA>` / `control-plane-ref: <SHA>` pair.
- **Upgrading to v0.3.0:** first add `actions: read` to the job `permissions:` of
  your W2–W5 callers (`pr-auto-review.yml`, `address-feedback.yml`,
  `pr-approved.yml` and `ci-review-gate.yml`). From v0.3.0 the reusable workflows
  request it. GitHub does not start a run whose caller grants less than that: the
  run ends as `startup_failure`, without any job. Dependabot does not add the
  line. It is safe to add while you still pin an older version. See
  [what it exposes](../../docs/threat-model.md#what-actions-read-exposes).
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
