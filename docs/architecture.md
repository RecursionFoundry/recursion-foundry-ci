# Architecture, Production Edge Cases & `rf-ci` CLI Reference

`recursion-foundry-ci` is a **fail-closed foundry harness** (outer loop) for autonomous software factories. It separates **orchestration plumbing** (thin, SHA-pinned GitHub Actions workflows `W1`–`W6` that invoke your inner-loop agent harness) from **deterministic state-machine logic** (the zero-dependency Python 3.11+ engine `rf-ci`).

Every complex condition — pagination, timestamp staleness, review-round counting, protected-path diff scanning, recovery budgets, and watchdog silence detection — lives in pure, unit-tested Python modules (`src/recursion_foundry_ci/`) rather than brittle inline `jq`/`bash` snippets.

---

## 1. The 6-Workflow State Machine (`W1`–`W6`)

| Workflow | Trigger | Identity Used | Primary Responsibility |
| --- | --- | --- | --- |
| **W1 — Issue Worker** | Issue labeled `Ready for work` | Worker App (`bots.worker_login`) | Preflight guards (skip containers & `workflow-changes`), run coding agent on `<branch_prefix><N>`, scan protected paths, push branch, open PR with `ai-pr` (stripping any stray `ai-review-requested` so `CI` runs first and W5 gates W2) and smart `Part of #N` vs `Closes #N` body. |
| **W2 — PR Reviewer** | PR labeled `ai-review-requested` (`pull_request_target: labeled`, so the event still fires while the PR is CONFLICTING; plus `workflow_dispatch` with a `pr_number` input for manual re-trigger). With `auto-start`, also PR opened, reopened, marked ready, pushed to, or labeled `ai-pr` | Reviewer App (`bots.reviewer_login`) + `GITHUB_TOKEN` | Preflight guards (fork-PR gate, terminal labels, `workflow-changes`), explicit CONFLICTING guard (bounded `mergeable` poll before the CI wait; unmergeable PR escalates to `needs-human` with re-arm instructions instead of stranding), add `ai-review-pending`, wait for required CI checks (`evaluate-checks --wait`), run review agent, enforce 2-tier no-verdict recovery (`decide-no-verdict`, counting only verdicts posted by this run). `ai-review-pending` is removed if there is no verdict; after a verdict, W3 or W4 removes it (without W3, the next W2 run does). Without a Worker App, clear an outdated `ai-approved` first, which W5 does otherwise. |
| **W3 — Review Responder** | `pull_request_review` submitted (`changes_requested`) | Worker App + `GITHUB_TOKEN` | Preflight guards, enforce `review_round_limit`, run worker agent to address review feedback (not on review-only PRs, see `[pr_admission]`), scan protected paths, recover bookkeeping-only no-op rounds (`decide-noop-round`), push commits (triggers CI + W5). |
| **W4 — Approval Gate** | `pull_request_review` submitted (`approved` by `bots.reviewer_login`) | Reviewer App + Worker App (optional) + `GITHUB_TOKEN` | Verify `live_head_sha == review_commit_id` (`review-state --review-commit-id`). If fresh: remove `ai-review-pending` via `GITHUB_TOKEN` (non-triggering), check at apply time that no CI fix by W5 left an unreported protected-path change, re-verify live head + required checks and that `needs-human` is not on, and stamp `ai-approved` via a Worker App token (`issues: write` + `pull-requests: write`) so downstream merge policies listening for `pull_request: [labeled]` fire (via `GITHUB_TOKEN` without a Worker App, which fires none). If stale: auto-dismiss stale approval and do not label `ai-approved`. (Human merge or a downstream merge policy remains the merge boundary; W4 does not send separate HITL notifications.) |
| **W5 — CI Bridge & Auto-Fix** | `workflow_run` completed on PR head (or CI checks green/red), or a draft marked ready | Worker App + `GITHUB_TOKEN` | Clear `ai-approved` if it is stale (`decide-ci-gate`), then wait for required checks that are still running (`evaluate-checks --wait`). On green CI after W1 PR creation or W3 fix push, scan protected paths if W5 has started a fix on the PR before, then add `ai-review-requested` via Worker App token to trigger W2; if a check failed, run bounded CI-fix agent up to `ci_fix_retries` and escalate on budget exhaustion or unchanged SHA (review-only PRs get no CI fixes, see `[pr_admission]`). Runs for a PR branch never overlap, see [Overlapping CI events](#overlapping-ci-events-w5). If nothing failed but a check is missing or unfinished, W5 only logs a notice. W6 flags the PR after the grace window if the check is missing, and after 24 hours if it is unfinished. |
| **W6 — Silent Dead-End Watchdog** | Scheduled cron (every 30 minutes) | `GITHUB_TOKEN` (flag-only) | Scan open PRs admitted by `[pr_admission]` (`watchdog-scan`; `ai-pr` PRs by default). Flags a PR with `needs-human` + evidence comment + HITL notification when it has had no loop activity past the grace window and: (1) the latest bot verdict is `CHANGES_REQUESTED`; (2) there is no live bot verdict (W2 wait-timeout/`fail_no_token`/job timeout); (3) the latest approval is for an older commit; (4) if W4 is installed (`pr-approved.yml` is active and on the default branch), the current head is approved but `ai-approved` is missing (W4 never ran or didn't finish, or the label was removed); or (5) `ai-approved` is present but the latest verdict is not an approval. Only `needs-human` always hides a PR. A review-only PR is not flagged while it waits for its author; if neither W3 nor W5 is installed (`address-feedback.yml` and `ci-review-gate.yml`, active and on the default branch), that goes for every PR except the worker's own. A leftover `ai-review-pending` hides one only in an install without W3, after a finished review of the current head. **Never** re-adds trigger labels or attempts automated recovery. |

### `ai-approved` label trigger rules (downstream merge policies)

- **Only App-token stamps trigger downstream workflows.** GitHub suppresses workflow-triggering events emitted by `secrets.GITHUB_TOKEN`. W4 therefore mints a scoped Worker App token (`permission-issues: write` + `permission-pull-requests: write` — GitHub requires `pull_requests: write` for App-token label writes on PRs) and uses it to `POST` `ai-approved`, while leaving label removals (`DELETE`) and comments on `GITHUB_TOKEN`.
- **Gate downstream merge policies on sender + state.** Downstream auto-merge or merge-queue workflows listening on `pull_request: [labeled]` for `ai-approved` should verify the label actor matches `bots.worker_login` (or an explicit allowlist of trusted identities), re-check PR head SHA / branch shape / required checks, and treat the event as edge-triggered: re-`POST`ing a label a PR already carries is idempotent on GitHub and emits **no** new `labeled` event.
- **Without a Worker App, `ai-approved` triggers nothing.** W4 then adds it with `GITHUB_TOKEN`, so a merge policy cannot start on the label event. Start it some other way, for example on a schedule, and re-check that the approval is for the PR head.

### Review-only install (W2, W4 and W6 with only the Reviewer App)

For teams that want automated reviews but no automated fixes. `rf-ci init` sets it up, see the [Quickstart](../README.md#quickstart). Its workflows are those of [`examples/caller-workflows/review-only/`](../examples/caller-workflows/review-only/), which leave out `WORKER_APP_PRIVATE_KEY`. W1, W3 and W5 need that key.

What you give up with a single App: GitHub starts no workflow for a label added with `GITHUB_TOKEN`.

- W5 cannot request reviews. The W2 caller in this set turns on `auto-start` instead, which also reviews a PR when it is opened, reopened, marked ready, pushed to or labeled `ai-pr`. Its job gate is longer than in the other sets: without the whole condition, adding any label would cancel a running review.
- W4 can add `ai-approved`, but [no merge workflow starts from it](#ai-approved-label-trigger-rules-downstream-merge-policies).
- W2 cannot request another review after one without a verdict. It gives the PR `needs-human`.

What to expect:

- W2 occupies a runner while it waits for the required checks. If they fail or take longer than `checks.poll_timeout_seconds`, W2 says so on the PR. With `auto-start`, the next push starts a new review. Otherwise, or after only re-running the checks, add `ai-review-requested`.
- With `auto-start`, a push cancels the review of the older commit and starts a new one. A push made with `GITHUB_TOKEN` does not start W2, and GitHub holds its `pull_request` CI runs until someone approves them. Approve them, then add `ai-review-requested`.
- A review without a verdict, also after the retry in the same job, gets `needs-human`. So does a PR with a merge conflict. W2 does not review the PR again until someone removes that label.
- After `limits.review_round_limit` reviews that requested changes, `auto-start` stops and the PR gets `needs-human`. For one more review, remove that label, then add `ai-review-requested`.
- W4 dismisses an approval of an older commit. If commits are pushed after `ai-approved` was added, the label stays until the next review starts. W6 flags the PR if none does, but does not remove the label.

### Allow `pull_request_target`

W2 starts on `pull_request_target`. Since December 2, 2026, GitHub [blocks that event by default in public repositories](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target). W2 runs then end as `startup_failure`, and the PR shows nothing. Private and internal repositories are not affected, but an organization or enterprise policy can block the event there too.

A repository admin can allow it for the W2 file only, under **Settings → Actions → Policies** or with:

```bash
gh api repos/{owner}/{repo}/actions/policies --input - <<'JSON'
{
  "name": "Allow pull_request_target for W2",
  "enforcement": "active",
  "conditions": {
    "workflow_path": {"include": [".github/workflows/pr-auto-review.yml"], "exclude": []}
  },
  "rules": [
    {
      "type": "restrict_action_events",
      "parameters": {"allowed_events": ["pull_request_target", "workflow_dispatch"]}
    }
  ]
}
JSON
```

The list holds every event that may start this file, so keep both. Policies add up: if your organization or enterprise blocks the event, a repository policy does not lift that, and an owner has to allow it there. [Section 4 of the threat model](threat-model.md#4-public-oss-pwn-request-prevention) explains why W2 uses the event and what protects it.

### Manual-session review hygiene (skipped-run fan-out)

Interactive/manual sessions bypass the W2/W3 gates, so their GitHub review
activity hits the same `pull_request_review.submitted` triggers directly. Two
rules keep manual sessions from polluting the loop (full protocol ships in
`.opencode/skills/pr-review/SKILL.md`, *"Session hygiene"*, via #16):

1. **Identity-collision abort:** before reviewing, compare the session identity
   (`gh api user --jq .login`) against the PR author. On collision, abort — a
   bare `COMMENT` fallback review still emits one `pull_request_review.submitted`
   event that fans out into **two skipped runs** (W3 gates on
   `changes_requested`, W4 on `approved`; both fire and both immediately skip).
2. **No per-thread replies from manual worker sessions:** each in-thread reply
   creates a `COMMENTED` review object and fires both W3 and W4 again. Address
   feedback with `THUMBS_UP` reactions (no review events) plus a single
   top-level `gh pr comment` round summary; batch genuinely-needed inline
   replies into one atomic review submission.

Protected-path work (`.github/`, `.opencode/`, `.gitleaks.toml`,
`.agentic-ci.toml`) is intentionally kept out of the agentic loop — W1 defers
it, and W3/W5 re-scan live PR files for protected-path diffs as a safety net —
so those changes ship through human-reviewed PRs without `ai-pr`. In `same_repo`
mode such PRs are still reviewed, but the worker does not push to them.

The W5 worker pushes while its run is still going. If that run is cancelled or
crashes before it can scan, nobody has looked at the push. So once W5 has started a
fix on a PR, it scans the PR at every green CI run before it requests a review, and
W4 scans it before it adds `ai-approved`. If the scan fails, neither happens. The
scan covers the whole PR, so it also flags protected-path changes that its author
made.

To let a PR go on after W5 has flagged it, remove `needs-human` (from the linked
issue too, if set there), then add `ai-review-requested`. If CI has failed, re-run it
as well, so that W5 can fix it. Re-running CI alone may request no review, because
`ai-review-pending` can still be on. W4 and W5 do not scan the PR again until W5
starts another fix. A flag from W3 does not count here, so W5 may report the same
changes once more.

### Overlapping CI events (W5)

One commit can start W5 several times: when each of the listed workflows ends, and
again after a re-run. The end of CI for an older commit can also come late. What
follows holds from v0.5.0 on.

- **One run at a time.** The caller's `concurrency` group is the PR branch. With
  `cancel-in-progress: false`, a new run waits, without a runner, until the current
  one has ended. If several wait, GitHub keeps only the newest. That is enough,
  because each run acts on the PR's current commit, whichever commit started it. If
  the workflow that started it is still running for the current commit, it does
  nothing, because the end of that one starts W5 again.
- **A push ends what is outdated.** A run that waits for checks stops within about a
  minute after a push. A CI fix stops if somebody other than the worker has pushed; the
  worker's commits are recognised by their committer email
  (`[bots].commit_author_email`). The new commit gets its own run.
- **Green checks end a fix too.** If somebody re-runs a flaky check and all required checks
  turn green before the worker has pushed, the fix stops within about a minute, and the
  W5 run that waits requests the review. A workflow that starts no W5 run leaves none
  waiting: then add `ai-review-requested`.
- **`needs-human` after a fix** means that a required check of the PR's current commit has
  failed, and the worker failed or pushed nothing. If the checks are green, still running or
  missing by then, W5 leaves the PR to their next result, or to W6. A PR also gets
  `needs-human` if it changes protected paths, or if the worker adds it because it needs help.
- **A fix that was stopped before it pushed anything** does not count toward
  `limits.ci_fix_retries`, whether somebody pushed, the checks turned green or the run was
  cancelled. W5 says so on the PR. At most `ci_fix_retries` stopped fixes are free, so W5
  never starts more than twice that number per PR. If the runner was lost, the fix counts.
- **To stop W5 on a PR,** add `needs-human` first, then cancel the run. If you only cancel,
  a waiting run or the next CI event starts another fix.
- **Limits:** after its push, a worker that goes on working holds back the W5 run for its new
  commit until it ends. W5 looks for pushes and green checks with the agent's App token,
  which expires after an hour. After that, the agent runs on until it is done or times out,
  but cannot push any more either.

With `cancel-in-progress: true`, as in the example callers up to v0.4.1, each new CI
event cancels a running fix. The rest applies there too, so the PR no longer gets
`needs-human` after two cancelled fixes, but it can after four.

Keep `true` while your pins are at v0.4.1 or older. There, a cancelled fix counts like any
other, and a run for an older commit does nothing. With `false`, such a run could replace
the waiting run for the current commit, which then gets no review.

### Drafts marked ready (W5)

W5 does nothing for a draft, and CI usually does not run again when it is marked ready.
So from v0.5.0 on, W5 also starts on `ready_for_review`. If your W5 caller is older, it
needs [that trigger and a longer `if:`](../README.md#upgrade-flow-single-sha). Do not add them
while your pins are at v0.4.1 or older: they start no review there, and the skipped run can
replace a waiting one or cancel a CI fix.

- **It works as after the end of CI:** green checks start a review, red ones a fix, and W5
  waits for running ones.
- **One review per commit.** If CI also runs on `ready_for_review`, or the PR goes back to
  draft and is marked ready again, a commit that has its verdict, or whose review is running,
  gets no second one. Only a new commit, a re-run of CI on a PR that allows fixes, or
  `ai-review-requested` starts another. An approval counts only while it stands: W5 requests
  a new one if W4 dismissed it, as it does while the PR is a draft, or if `ai-approved` was
  removed since, for example because of a commit that you have reset.
- **If your CI skips drafts, also start it on `ready_for_review`.** Otherwise it does not run
  when the draft is marked ready, and W5 goes by the results of the draft. A skipped check
  counts as green, so the PR can get `ai-approved` for code that CI never tested. The same
  goes for `auto-start`.
- **The PR needs `ai-pr`,** or the variable `RF_CI_REVIEW_UNLABELED_PRS` and an author other
  than Dependabot or Renovate, as for W3 and W4: this event runs the PR's own workflow file.
- **Not covered:** GitHub starts no `pull_request` workflow while the PR has a merge conflict,
  or if a workflow marked it ready with `GITHUB_TOKEN`. And if the bot requested changes while
  the PR was a draft, W3 skipped them. Push a commit or add `ai-review-requested`; otherwise
  W6 flags the PR after the grace window.

### Linear/Jira issue-tracker intake (multi-trigger)

When `[tracker].backend` is `"linear"` or `"jira"`, W1 accepts three intake
triggers and every tracker-facing mutation (issue content fetch, labels,
comments, workflow states, outcome mirroring) is routed through the configured
tracker client instead of GitHub Issues:

1. **`issues: [labeled]`** — GitHub-issue intake remains wired, but on a
   `linear`/`jira` backend the event's numeric issue number fails closed at
   `rf-ci`'s identifier-grammar gate (`_validate_issue_id` in `cli.py`
   requires a canonical tracker identifier — `TEAM-N` for Linear, a
   letter-first `PROJ-123`-style key for Jira — so no tracker API call is
   ever made). The `preflight.py` raise for a raw `GitHubClient` on a
   non-GitHub tracker backend is the programmatic-caller guard behind the
   same rule.
2. **`repository_dispatch: [linear-issue-ready, jira-issue-ready]`** — an
   external webhook bridge fans the tracker's webhooks into GitHub. For
   Linear, [`deploy/linear-webhook-bridge/`](../deploy/linear-webhook-bridge/README.md)
   is a reference Cloudflare Worker. The payload carries **only** the issue
   identifier; everything else is re-fetched live:

   ```json
   {
     "event_type": "linear-issue-ready",
     "client_payload": { "issue_id": "REC-42" }
   }
   ```
   *(Jira backends dispatch `event_type: "jira-issue-ready"` with e.g.
   `"issue_id": "PROJ-42"`; W1 accepts both types.)*

   `rf-ci preflight-issue` re-validates the identifier against the
   backend-scoped config (`linear.team_key` / `jira.project_key`) and enforces
   the same label/state guards as the GitHub
   path, so a spoofed dispatch wastes at most one failed run. Trust-boundary
   requirements for the bridge (HMAC validation, replay rejection) are in
   [`threat-model.md` §8](threat-model.md).
3. **`workflow_dispatch` / scheduled poller** — `tracker-intake-poll.yml` runs
   on a best-effort 15-minute schedule (`7,22,37,52 * * * *`, off the
   quarter-hour peaks; hosted-runner crons can still be delayed or dropped)
   under a shared cancel-in-progress concurrency slot, re-checks open/merged-PR
   idempotency per candidate before dispatching, and dispatches W1 with a Worker
   App token, capped by the backend-selected
   `tracker_poller_max_dispatch` cap (`[linear].poller_max_dispatch` /
   `[jira].poller_max_dispatch`). A tick on the `github` backend — or with the
   backend's required credentials (`LINEAR_API_KEY` for Linear,
   `JIRA_EMAIL` + `JIRA_API_TOKEN` for Jira) unset — is a
   **successful no-op** that writes a step summary, never a page.

**From poller to bridge.** Start with the poller: it needs no infrastructure.
Add the bridge when its delays matter. Then slow the poller down, for example to
hourly, and keep it: it finds issues whose webhook was lost and changes the
bridge ignores, such as a blocking label being removed. Both can start W1 for
the same issue if a poll lands before W1 has claimed it. The newer run then
cancels the older one, so fewer polls are safer.

**Branch naming:** workers branch as `<branch_prefix><ID>` — `agent/issue-REC-42` on Linear (`<TEAM>-<N>`) and `agent/issue-PROJ-42` on Jira (`<PROJECT_KEY>-<N>`); `extract_linked_issue_id` matches the Linear team key / Jira project key case-insensitively, normalizes it uppercase, and rejects other teams'/projects' branches and non-canonical numbers (`REC-0`, `PROJ-007`) so unrelated branches never trigger tracker lookups. The Jira match is scoped strictly to the configured `[jira].project_key` (an empty or malformed key matches nothing, fail-closed).

**Jira Cloud v3 mapping & ADF.** The `UrllibJiraClient` adapter (`jira.py`) maps Jira's REST v3 shapes onto the shared `TrackerIssue`/comment contract:

- **Status categories, not state types.** Intake eligibility and open/closed classification read the coarse `statusCategory.key` (`new`/`indeterminate` = open, `done` = closed; an absent or unrecognized category fails closed as closed), mirroring how Linear reads state *types* — the same `resolve_tracker_state_config` dispatch point serves both backends for mirroring and the W6 orphan sweep.
- **ADF round-trip.** Jira stores every issue description and comment body in Atlassian Document Format; `text_to_adf` serializes posted text (paragraphs on blank lines, one `hardBreak` per newline) and `adf_to_text` flattens reads, so `<!-- ai-... -->` HTML state markers survive posting and reading verbatim — marker authentication (`decide_pr_body`) and marker counting (`tracker-mirror-outcome`, orphan sweep) therefore work unchanged on Jira comments.
- **Comment-author normalization.** Jira comments are normalized to the GitHub-shaped contract with `user.login = author.accountId` (the stable, immutable identity — the only one accepted) and `created_at = created`; that normalized shape is what `decide_pr_body` authenticates against `[jira].worker_author_id`.
- **Space-free label constraint.** Jira labels cannot contain spaces or exceed 255 characters. `rf-ci validate-config` reports such labels if the loop sends them to Jira. The client does not check them, so one that gets through surfaces as Jira's HTTP 400 on the atomic `update.labels` add/remove operation.
- **Write-path scope guard.** Jira REST v3 accepts `issueIdOrKey` on every endpoint and Jira API tokens are site-wide (not project-scoped), so unlike Linear there is no resolution step that implicitly scopes writes. Instead, **every** write (`post_issue_comment`, `add_labels`, `remove_label`, `set_workflow_state`, comment reads) routes through `get_issue`'s cross-project guard first — a foreign-project reference fails closed with a non-ignorable `JiraAPIError` rather than a silently skippable 404.

**Poller checkout trust:** the poller is not a PR workflow, so the fork gate
and `_control_plane` checkout of the PR workflows do not apply — its checkout
is trusted by construction (scheduled runs execute on the default branch, no
`ref:` override, `persist-credentials: false`), pinned as a structural-test
invariant (`test_poller_scheduled_intake_invariants`).

---

## 2. Deep Dive: The 10 Production Edge Cases ("Crown Jewels")

Each invariant below corresponds to a real failure mode encountered in autonomous multi-workflow GitHub Actions loops, with deterministic unit tests in `tests/`.

### Edge Case 1: Dual-App vs. `GITHUB_TOKEN` Non-Recursion
- **Problem:** GitHub Actions blocks workflows triggered by events emitted with `GITHUB_TOKEN` to stop infinite loops. Using a single PAT or App for *all* actions breaks that safety net, causing label updates or error comments to recursively re-trigger workflows.
- **Solution:** Separate actions strictly by intent:
  - Cross-workflow transitions (`ai-review-requested`, `ai-approved`, `APPROVE`, `REQUEST_CHANGES`, remediation pushes) use the **Worker App** or **Reviewer App** installation token. Exception: without a Worker App, W4 adds `ai-approved` with `GITHUB_TOKEN`, which starts no workflow.
  - Non-triggering housekeeping (`ai-review-pending`, `needs-human`, label removals, escalation comments, W6 watchdog flags) uses **`GITHUB_TOKEN`**.
- **Result:** Recursion is structurally impossible without disabling legitimate handoffs across W1 -> CI -> W5 -> W2 -> W3 -> CI -> W5 -> W2 -> W4.

### Edge Case 2: Two-Tier Stream-Drop No-Verdict Recovery (W2)
- **Problem:** LLM streaming APIs occasionally drop connections cleanly or finish a turn without executing the final `gh pr review` call — leaving the agent process exiting with code `0` and **no substantive verdict** on `head_sha`.
- **Solution (`decide_no_verdict_recovery` in `recovery.py`):**
  - **Tier 1 (free in-job retry):** If `not has_verdict`, `primary_exit_code == 0`, and `not in_job_retry_attempted`, run one immediate in-job retry without consuming retry budget or posting markers.
  - Only a verdict newer than the one recorded just before the agent started counts (`--after-review-id`). A re-review of an unchanged commit would otherwise be satisfied by its old verdict.
  - If the PR was closed, is no longer admitted, or gained `needs-human` or `ai-approved` during the run, there is nothing to retry (`none`): W4 dismisses approvals on such a PR. Without a Worker App, the same goes for a verdict that was dismissed during the run: the review was not dead, and W4 explains its dismissals on the PR.
  - **Tier 2 (whole-run label re-trigger):** If still no verdict (or non-zero exit), count `<!-- ai-review-attempt -->` markers against `limits.review_no_verdict_retries`. If budget remains and an App retry token is available, post a marker and re-add `ai-review-requested`. If the retry token is unavailable (`fail_no_token`), fail without burning budget. Once exhausted, escalate (`<!-- ai-review-escalated -->` + `needs-human`). Without a Worker App (`--no-worker-app`) there is no Tier 2: escalate right after Tier 1.
  - **Commits pushed during the review:** the reviewer exits without a verdict on purpose. W2 skips Tier 1 and re-adds `ai-review-requested` for the new commit, without using the budget or escalating, however often it happens. It still needs the retry token; without a Worker App, W2 only comments how to request the next review.
  - **Deliberate non-re-arm on CI wait timeout:** when required checks are not green at wait time, W2 defers to W5 (or to the author, without a Worker App) without re-adding the review-requested trigger label. Re-arming would loop (re-trigger → 35-minute wait → timeout → re-add) with no new information; a head whose CI never completes is caught by W6 after the grace window instead (as no verdict, or as an outdated approval if an older commit was approved). Do not "fix" this into a re-arm.

### Edge Case 3: Bookkeeping-Only ("No-Op") Bot Review Round Recovery (W3)
- **Problem:** Occasionally the bot reviewer requests changes that turn out to require only thread replies, documentation clarification, or verification — the W3 worker resolves the threads and exits cleanly **without pushing a new commit**. Because no new commit is pushed, CI never re-runs and W5 never fires, leaving the PR stranded forever.
- **Solution (`decide_noop_round_recovery` in `recovery.py`):**
  - Runs only for `reviewer_login == config.bots.reviewer_login` (human reviews preserve the human contract to re-review when ready).
  - If `live_head_sha == before_sha` and neither `needs-human`, `ai-review-requested`, nor `ai-review-pending` is set:
    - Live-check required CI checks (`evaluate_checks_live`).
    - If all required checks are green -> **`reclaim`**: post `<!-- ai-noop-round-recovery -->` and re-add `ai-review-requested`.
    - If checks are red/incomplete/missing -> **`stall_escalate`**: post `<!-- ai-noop-round-stalled -->` and add `needs-human`.

### Edge Case 4: W4 Stale-Approval Auto-Dismiss
- **Problem:** A commit pushed while W2 is reviewing can land milliseconds before R1 submits `APPROVED` against the *older* `commit_id`. Blindly adding `ai-approved` on `pull_request_review: approved` would rubber-stamp unreviewed code.
- **Solution (`validate_approval_freshness` in `reviews.py`):**
  - W4 fetches the **live** PR head SHA and requires exact string equality `live_head_sha == review_commit_id` (fail-closed if either is empty).
  - On mismatch, W4 refuses to apply `ai-approved` and dismisses the stale approval so the newer commit must pass review.

### Edge Case 5: W5 Timestamp Staleness of `ai-approved`
- **Problem:** A PR previously labeled `ai-approved` can receive new commits (human follow-up, rebase, or conflict resolution). Relying on label presence alone lets stale `ai-approved` labels persist across newer commits.
- **Solution (`is_approved_label_stale` in `reviews.py`):**
  - Fetches the latest `APPROVED` review from `bots.reviewer_login` and the head commit's UTC timestamp (`commit.committer.date`, fallback `commit.author.date`).
  - Parses both as timezone-aware UTC ISO-8601 timestamps and returns **stale (fail-closed)** if the approval timestamp is missing, commit timestamp is unparseable, or `approval_dt < head_dt`. It is also stale if it is not for exactly the head commit, or not the bot's last verdict.
  - Timestamps can be wrong, so W5 goes by them only after a re-run of the head's CI. Otherwise an approval of exactly the head stands (`approves_commit`).
  - W5 clears a stale label before it waits for running checks. Otherwise a commit that nobody reviewed could be labelled and green at the same time.

### Edge Case 6: W6 Flag-Only Watchdog Accounting for `workflow_run` Blind Spots & `COMMENTED` Thread Hygiene
- **Problem:** Two classic false-positive / false-negative bugs plague PR watchdogs:
  1. GitHub's `actions/runs?head_sha=<sha>` endpoint does not reliably surface `workflow_run` jobs (like W5) because `workflow_run` executes on the default branch context. Checking only workflow runs falsely flags active W5 remediation loops as stuck.
  2. GitHub creates a `COMMENTED` review object whenever a reviewer replies in an inline thread *after* submitting `APPROVED` or `CHANGES_REQUESTED`. Treating the latest review of *any* state as the verdict hides an earlier `CHANGES_REQUESTED` verdict.
- **Solution (`watchdog.py` + `reviews.py`):**
  - `latest_substantive_verdict` strictly ignores `COMMENTED`, `PENDING`, and `DISMISSED` reviews across the full paginated review list.
  - `ai-approved` does not hide an approval problem: the latest verdict must be an approval of the current head. Without W4, such an approval is healthy without the label. Reasons reported: `stuck_outdated_approval`, `stuck_approval_not_labelled`, `stuck_unbacked_approved_label`.
  - A leftover `ai-review-requested` (W2 died before consuming it) or `ai-review-pending` (W2, W3 or W4 died) does not hide a stuck PR. Adding either label counts as activity, so a new review gets the full window; W2 removes both when it starts, because re-adding a label that is already on creates no event. Exception: if W3 is not installed (`address-feedback.yml` is not active and on the default branch), nothing removes `ai-review-pending` after the bot requests changes. The PR then waits for its author (`waiting_without_w3`) until a commit is pushed or either label is added again. After a push, the usual rules apply, so W6 flags the PR if nobody requests a review. Not flagged: `ai-review-requested` on a current approval that needs no label, since the approval still stands.
  - W6 checks these activity signals against `limits.watchdog_grace_minutes`: (a) workflow runs on `head_sha` (with branch fallback), (b) **check-runs on `head_sha`** as the proxy for W5 `workflow_run` activity, (c) loop-label issue events (`labeled`/`unlabeled`), (d) the submission time of an approval, so W4 has time to run, (e) the start of a CI fix by W5, which may have waited for the previous one, and (f) for the three approval reasons only, the PR's `updated_at`, so a push or dismissal gets the full window before CI registers. Any other PR update, such as a comment, also restarts (f). An unfinished run or check counts as activity for 24 hours, so a longer job, or an approval that takes longer, no longer hides a stuck PR.
  - W6 is strictly **flag-only**: it ensures `needs-human`, posts an evidence comment (`<!-- ai-watchdog-flagged -->`), and re-notifies only if, after the last flag, a newer bot verdict arrived (`last_flag_dt < verdict_dt`) or a review was requested or started again, or, for the three approval reasons, if no earlier flag comment states the current problem. Flags for an approval problem do not count as earlier flags for the other two signatures. If *every* candidate PR fetch fails (`fetch_errors == scanned > 0`), it raises `WatchdogAllFetchesFailedError` so outages never fail silently.

### Edge Case 7: Live-API TOCTOU Preflight Guards
- **Problem:** GitHub Actions event payloads (`github.event.issue.labels`, `github.event.pull_request.labels`) are snapshots captured when the webhook was enqueued. By the time a queued runner starts, a human may have added `needs-human`, `workflow-changes`, or `epic`, or closed the PR.
- **Solution (`preflight.py`):**
  - Every workflow begins with `rf-ci preflight-issue` or `rf-ci preflight-pr`, querying the **live** GitHub API (never trusting stale webhook JSON).
  - `preflight-issue` blocks `container_labels` (e.g., `epic`, `initiative`) and `workflow_changes`.
  - `preflight-pr` always applies the `[pr_admission]` policy first (drafts, same-repo fork gate `head.repo.full_name == base.repo.full_name`, reviewer-authored PRs, excluded labels, admission mode), then terminal labels (`needs_human`, `approved`), and `workflow_changes` on **both** the PR and its linked issue parsed from `<branch_prefix><N>`.

### Edge Case 8: Partial-PR `Part of #N` vs. `Closes #N` with Spoofing Protection (W1)
- **Problem:** If a W1 worker times out, crashes after pushing partial commits, or explicitly defers protected workflow changes (`<!-- ai-deferred-workflows -->`), opening the PR with `Closes #N` would prematurely close the tracking issue upon merge. Conversely, trusting an unauthenticated comment marker would let any external commenter spoof the PR body.
- **Solution (`decide_pr_body` in `recovery.py`):**
  - Switches the PR body to `Part of #N` when either (a) a comment **authored strictly by the worker** contains `<!-- ai-deferred-workflows -->` (appending the post-marker disclosure section), OR (b) `worker_outcome != "success"`. The worker is `bots.worker_login` on GitHub, `[linear].worker_author_name` on Linear and `[jira].worker_author_id` on Jira.
  - Only emits `Closes #N` when the worker succeeded completely with no deferred-work marker.

### Edge Case 9: Composite-Action `vars`/`secrets` Load-Time Guard & Strict Prompt Rendering
- **Problem:** GitHub Actions rejects workflows at YAML parse/load time if a composite action references `secrets.*` or `vars.*` directly inside its `action.yml` instead of receiving explicit inputs. Separately, naive `envsubst` over prompt templates corrupts shell variables (`$GITHUB_OUTPUT`), GraphQL queries (`$owner`), or recursively expands untrusted issue text containing `${SECRET}`.
- **Solution:**
  - Composite actions declare explicit `inputs:` and receive values from the caller workflow — never referencing `secrets.*`/`vars.*` directly.
  - `rf-ci render-prompt` (`prompts.py`) performs single-pass substitution of **only** explicitly allowlisted `${VAR}` tokens (`--allow` / `--require`), failing closed on missing required variables and leaving all unbraced `$VAR` and non-allowlisted `${OTHER}` intact.

### Edge Case 10: Process-Group `timeout -k 30s` & Trusted Control-Plane Checkout
- **Problem:** Sending `SIGTERM` to only the immediate child process (or passing `--foreground` to `timeout`) allows orphaned agent subshells (language servers, test daemons, container wrappers) to stay alive and keep stdout pipes open until GitHub's 6-hour hard kill, preventing post-run recovery steps (`decide-pr-body`, `decide-no-verdict`, escalation) from ever executing. Simultaneously, checking out orchestration scripts from the PR head exposes the runner to pwn requests.
- **Solution:**
  - Agent invocations run with `timeout -k 30s <duration> ...` (deliberately omitting `--foreground` so `timeout` places the agent in its own process group and delivers `SIGTERM` — followed by `SIGKILL` after 30s — to the entire process tree, cleaning up orphaned children) with a budget strictly shorter than the workflow job timeout so cleanup, protected-path scans, and escalation steps always run deterministically.
  - All orchestration code (`rf-ci`, `.agentic-ci.toml`, prompts, composite actions) is checked out from `repo.default_branch` into a separate trusted path, never executed from the untrusted PR checkout.

### Duplicate check names
- **Problem:** One commit can have several check runs with the same name: a workflow that runs on both `push` and `pull_request`, a label event that starts a run whose jobs are skipped, or two workflows with a job of the same name. If only the newest run counted, a skipped or unrelated run could hide a failure. The loop adds labels right after a push, so this is common.
- **Solution (`evaluate_checks` in `checks.py`):** every result with the required name must be green, except results that no longer count:
  1. A re-run replaces the earlier attempt of the same job.
  2. A newer run of the same workflow and event replaces a failure, for example after closing and reopening the PR. The check is pending while that run has not reached the job yet.
  3. If the failure is in a cancelled run, any run of the same workflow replaces it that was still going when the cancelled one was created, or came later. `cancel-in-progress` works that way.
  4. A skipped result counts only if nothing else is left. A run that skipped the job does not replace a failure. It does replace a cancelled result, unless the whole run was skipped.
  5. A cancelled run replaces another only with a green result.
  6. If only skipped results are left, the check is pending while an unfinished run of the same workflow has not reached the job. If a run of the same workflow was cancelled or never allowed to start before it reached the job, the check is missing. That does not apply if a run that was not skipped as a whole took its place. W5 starts no fix for a missing check.
  7. A run that is being cancelled reports some jobs before it has finished, for example while an `always()` job still runs. If an unfinished run has a cancelled job, and rule 3 would replace a failure in it once it ends as cancelled, the check is pending until it has ended.
- **Cost:** one extra request for the commit's workflow runs, made only if a required check failed, or if all are green and one was skipped. Only the newest 100 runs are read; a failure from an older one stays.
- **Tokens without `actions: read`:** in a private repository, reading workflow runs needs this permission. W2–W5 request it for `GITHUB_TOKEN`, so they are not affected. It can be missing if you run `rf-ci` yourself, with an App token, or from your own copy of an older workflow. After that request is refused, `rf-ci` reads the check suites instead, which name neither workflow nor event. Runs that share a job name are then taken for the same workflow, and rule 2 replaces nothing. A skipped check also waits for any such run that is unfinished and has not reached the job, and is missing if any such run was cancelled before it did, even if that run belongs to another workflow. Re-running the linked run clears this too. A run that has no jobs yet, or was cancelled before it had any, cannot be linked to a workflow and is ignored. A cancelled check can count as green because a run of another workflow passed or skipped a job of the same name.
- **Compared with GitHub:** GitHub documents that a required check uses the latest check suite of each workflow. This rule does not let a skipped job, or a run for another event, replace a failure.

| What you see | Why | What to do |
| --- | --- | --- |
| A check stays red although a newer run passed or skipped it | The failure is from another event or workflow, or the newer run skipped the job | Re-run the run that the check details link. If its result depends on the PR title, body or labels, push a commit instead, because a re-run sees the old event |
| A check is pending although its job failed or was cancelled | Its run has a cancelled job and has not ended, and another run may take its place (rule 7) | Wait for the run to end, or cancel it if it is stuck |
| W5 stopped waiting, and no review starts when the checks turn green | The checks took longer than W5 waits. Up to v0.4.1 also: CI of an older commit finished later and replaced the waiting W5 run | Add `ai-review-requested`. If it happens often, let CI cancel its older runs |
| W2 or W5 waits, but the check it waits for does not start | Both need the same self-hosted runner | Add a runner, or run the loop elsewhere (`RUNNER_LABEL`) |
| CI is green after a re-run, but no review starts | When CI ends, W5 starts only if a `pull_request` event started that CI run | Add `ai-review-requested`, and remove `needs-human` if it was set |
| A check is missing, although it was skipped | A run was cancelled before it reached the job, for example by a label event, or it still needs approval | Re-run or approve the run that the check details link |
| A check counts as green although CI never ran | A run was cancelled, and the run that took its place skipped the job but not all jobs. This looks like a path filter | Handle label events in a workflow of their own, or with a concurrency group of their own |
| A job that hit `timeout-minutes` counts as green | GitHub reports it as cancelled, and a run of the same workflow that overlapped or came later passed or skipped the job | Re-run the cancelled run to see the real result |
| A check counts as green although another workflow has a job of the same name that has not reported | Until it reports, nothing shows that the other workflow has such a job | Give the jobs unique names |
| A required check counts as green although a job it `needs` failed | GitHub skips the required check | Require both jobs, or use `if: always()` as in this repository's `Guardrails` job |

A new workflow run briefly has no check runs, or only skipped ones, so a skipped result can look final for a moment. A check that passed stays green while another run of the same workflow has no result for it, whether that run is unfinished, was cancelled early, or failed because its workflow file is invalid. An invalid workflow file does not hold back a skipped check either. W4 checks again before it adds `ai-approved`.

---

## 3. Declarative Configuration (`.agentic-ci.toml`)

Copy `.agentic-ci.example.toml` to `.agentic-ci.toml` at your repository root and validate with `rf-ci validate-config`. Unknown sections or keys fail closed with `ConfigError`.

| Section | Key | Default | Description |
| --- | --- | --- | --- |
| `[repo]` | `default_branch` | `"main"` | Trusted control-plane & PR base branch |
| `[repo]` | `branch_prefix` | `"agent/issue-"` | Branch naming convention (`<prefix><issue_number>`) used to link PRs back to issues |
| `[repo]` | `allow_fork_prs` | `false` | Fail-closed fork-PR gate (`head.repo.full_name == base.repo.full_name`) |
| `[bots]` | `worker_login` | `"ci-worker[bot]"` | Exact GitHub login of the Worker App |
| `[bots]` | `reviewer_login` | `"ci-reviewer[bot]"` | Exact GitHub login of the Reviewer App; must differ from `worker_login` |
| `[bots]` | `commit_author_name` | `"agent-worker[bot]"` | Git commit author name for worker commits |
| `[bots]` | `commit_author_email` | `"agent-worker[bot]@users.noreply.github.com"` | Git commit author email |
| `[labels]` | `ready_for_work` | `"Ready for work"` | Issue label triggering W1 |
| `[labels]` | `ai_pr` | `"ai-pr"` | Membership label identifying autonomous PRs |
| `[labels]` | `review_requested` | `"ai-review-requested"` | PR label triggering W2 review |
| `[labels]` | `review_pending` | `"ai-review-pending"` | Review in progress. Stays on after a verdict until W3 or W4 removes it, or without W3 until the next review starts |
| `[labels]` | `approved` | `"ai-approved"` | Terminal approval label set by W4 |
| `[labels]` | `needs_human` | `"needs-human"` | Terminal human-escalation label |
| `[labels]` | `workflow_changes` | `"workflow-changes"` | Control-plane change block label (checked on issues and PRs) |
| `[labels]` | `container_labels` | `["epic", "initiative"]` | Parent/container issue labels skipped by W1 |
| `[pr_admission]` | `mode` | `"label"` | Which open PRs enter W2–W6: `label` (PR has `[labels].ai_pr`), `authors` (has that label **or** its author is in `allowed_authors`), or `same_repo` (every PR that passes the other admission checks, review-only unless it has that label). See the note below before changing it |
| `[pr_admission]` | `allowed_authors` | `[]` | Exact REST `user.login` values, compared case-insensitively. Required in `authors` mode; rejected in any other mode |
| `[pr_admission]` | `include_drafts` | `false` | Admit draft PRs |
| `[pr_admission]` | `exclude_labels` | `[]` | Label names (compared case-insensitively) that reject a PR in every mode, even if it carries `ai_pr`. Loop-state labels and `workflow_changes` from `[labels]` are not allowed here |
| `[checks]` | `required` | `[]` | Exact check-run names required to pass before review / recovery |
| `[checks]` | `green_conclusions` | `["success", "neutral", "skipped"]` | Completed check conclusions treated as green |
| `[checks]` | `poll_interval_seconds` | `15` | Polling interval for `evaluate-checks --wait` |
| `[checks]` | `poll_timeout_seconds` | `1800` | Maximum wait before `evaluate-checks --wait` returns `timed_out: true` |
| `[limits]` | `review_no_verdict_retries` | `2` | Max W2 Tier 2 whole-run re-triggers per PR |
| `[limits]` | `ci_fix_retries` | `2` | Max W5 automated CI-fix attempts per PR. From v0.5.0 on, as many again are free if they were stopped before they pushed anything, see [Overlapping CI events](#overlapping-ci-events-w5) |
| `[limits]` | `review_round_limit` | `7` | Max bot `CHANGES_REQUESTED` rounds before human escalation. Enforced by W3. Without a Worker App, W2 enforces it, but only for reviews started by `auto-start` |
| `[limits]` | `watchdog_grace_minutes` | `180` | Silence threshold before W6 flags a stuck loop. Keep it at 180 or higher: W5 can spend up to 150 minutes on a CI fix that W6 cannot see |
| `[limits]` | `watchdog_max_prs` | `25` | Max PRs inspected per W6 tick, oldest first. PRs that are not admitted, carry `needs-human`, have a bot approval of the current head and `ai-approved` (label not needed without W4), or wait for their author without W3 do not count |
| `[security]` | `protected_paths` | `["^.github/", "^.opencode/", "^.agentic-ci.toml$"]` | Regexes blocked from autonomous modification (checked on `filename` and `previous_filename`) |
| `[agent]` | `runtime` | `"opencode"` | Agent runtime identifier |
| `[agent]` | `model` | `""` | Optional model override string |
| `[agent]` | `timeout_minutes` | `120` | Agent execution timeout budget |
| `[hitl]` | `backend` | `"github_comment"` | One of `github_comment`, `slack`, `telegram`, `webhook`, `noop`. With a Linear or Jira tracker, `github_comment` cannot deliver W1's questions and notices; PR notices still arrive |
| `[hitl]` | `question_timeout_seconds` | `5400` | Blocking reply timeout for `hitl-ask` (supported by `slack`, `telegram`) |
| `[hitl]` | `slack_allowed_user_ids` | `[]` | Optional Slack sender allowlist (member IDs like `U012AB3CD`) enforced by the `slack` backend. When empty, `ask()` prints a stderr warning and any channel member can answer — set it for shared channels |
| `[hitl]` | `telegram_allowed_user_ids` | `[]` | Optional Telegram sender allowlist (integer Telegram user IDs) enforced by the `telegram` backend. When empty, any user replying in the configured chat can answer |
| `[tracker]` | `backend` | `"github"` | Issue-tracker adapter backing the `tracker-*` subcommands and multi-trigger issue intake: `github`, `linear`, or `jira`. Leaving out `[tracker]` selects `github`, which needs no Linear or Jira credentials and never runs the W6 orphan sweep |
| `[tracker]` | `mirror_pr_lifecycle` | `false` | REC-79: when `false` (the default), routine PR-lifecycle mirroring is delegated to the native Linear/Jira GitHub integrations — W1 skips the `state_in_progress` claim move, the `state_in_review` review move and its "opened PR" handoff comment, and W4's `approved` mirror returns `noop="mirror_disabled"` — while intake (`ready_for_work` removal + `ai_pr` label) and **all** `needs-human` escalations stay active. The lifecycle `state_*` names are still parsed (dormant) so existing configs do not break |
| `[linear]` | `team_key` | `""` | Linear team key (e.g. `"REC"`, must match `^[A-Z][A-Z0-9_-]*$`). **Required** when `[tracker].backend = "linear"` |
| `[linear]` | `api_url` | `"https://api.linear.app/graphql"` | Linear GraphQL endpoint (must use `https://`) |
| `[linear]` | `worker_author_name` | `""` | UUID of the user or app that `LINEAR_API_KEY` belongs to: the `id` from the Linear query `{ viewer { id } }`. The user's `email` also matches, but a user's `name`/`displayName` never does. Only for comments that Linear credits to a bot (`botActor`): the bot's exact name. **Required** when `[tracker].backend = "linear"`; matched against comment authors to authenticate `<!-- ai-deferred-workflows -->` (see README Security Posture) |
| `[linear]` | `state_in_progress` | `""` (no-op) | Linear state mirrored when the loop starts work (W1 dispatch); consumed only when `[tracker].mirror_pr_lifecycle = true` (dormant but still parsed otherwise) |
| `[linear]` | `state_in_review` | `""` (no-op) | Linear state mirrored when a PR enters review (W2); also the optional state transition of the W4 `approved` outcome mirror — both lifecycle consumers engage only when `[tracker].mirror_pr_lifecycle = true` |
| `[linear]` | `state_needs_human` | `""` (no-op) | Linear state mirrored on `needs-human` escalation (W2/W3/W5 escalation mirroring, W6 watchdog mirror + orphan-sweep escalation, and W1's own failure paths — full parity on every backend). **Never gated** by `[tracker].mirror_pr_lifecycle` |
| `[linear]` | `state_done` | `""` (no-op) | Linear state for merge/close completion. **Unconsumed today**: the value is only emitted as the `tracker_state_done` output of `rf-ci validate-config` — merge → Done transitions belong to the native Linear GitHub integration (`Closes REC-N` auto-close), not to any `rf-ci` mirror |
| `[linear]` | `state_ready` | `""` (no-op) | Dispatchable state the W6 orphan sweep restores when re-qualifying a stranded claim. W1's claim moves an issue to a started state and the poller only dispatches `intake_allowed_state_types`, so a re-queue without a state reset would strand the issue permanently — when this is unconfigured, the sweep **escalates to needs-human instead of re-queuing** any issue sitting in a non-intake state (fail-safe, never a silent strand) |
| `[linear]` | `intake_allowed_state_types` | `["backlog", "unstarted"]` | Linear state *types* from which a `Ready for work` issue is eligible for autonomous intake (the label state machine stays the primary gate; this narrows further). `"started"` is excluded by default: W1 claims an issue at dispatch by moving it in-progress, so a started issue must not re-qualify for the scheduled poller |
| `[linear]` | `poller_max_dispatch` | `5` | Max W1 dispatches per scheduled tracker intake poller tick (integer ≥ 1); bounds agent fan-out per 15-minute cycle (best-effort — hosted-runner cron schedules can be delayed or dropped). The poller consumes the backend-selected `tracker_poller_max_dispatch` output — `0` on the `github` backend (no poller dispatch), so the poller no-ops there |
| `[jira]` | `poller_max_dispatch` | `5` | Max W1 dispatches per scheduled tracker intake poller tick on the `jira` backend (integer ≥ 1); mirrors `[linear].poller_max_dispatch` and feeds the backend-selected `tracker_poller_max_dispatch` cap (`0` on `github`) |
| `[jira]` | `base_url` | `""` | Jira Cloud site origin (e.g. `"https://jira.example.com"` — a clean `https://` origin, no path/query/fragment/userinfo). **Required** when `[tracker].backend = "jira"`; normalized to the canonical `https://<host>` form at parse time (a single trailing `/` is dropped), and the REST v3 paths are interpolated against the normalized origin verbatim — `UrllibJiraClient`'s stricter constructor check rejects a trailing slash outright, so only a client built programmatically (bypassing `parse_config`) could ever carry one |
| `[jira]` | `project_key` | `""` | Jira project key (e.g. `"PROJ"`, must match `^[A-Z][A-Z0-9_]*$`; uppercase required directly, no auto-uppercasing). **Required** when `[tracker].backend = "jira"`. Scopes JQL intake searches, branch-to-issue parsing, and the client's cross-project write/read guard |
| `[jira]` | `worker_author_id` | `""` | Stable Atlassian `accountId` of the API-token identity — **Required** when `[tracker].backend = "jira"`; matched exactly against normalized comment authors (`author.accountId`) to authenticate `<!-- ai-deferred-workflows -->` (see README Security Posture). The raw `accountId` is the only identity read |
| `[jira]` | `state_in_progress` | `""` (no-op) | Jira status mirrored when the loop starts work (W1 dispatch), applied as a workflow transition resolved by `to.name`/`name` (case-insensitive); consumed only when `[tracker].mirror_pr_lifecycle = true` (dormant but still parsed otherwise) |
| `[jira]` | `state_in_review` | `""` (no-op) | Jira status mirrored when a PR enters review (W2); also the optional status transition of the W4 `approved` outcome mirror — both lifecycle consumers engage only when `[tracker].mirror_pr_lifecycle = true` |
| `[jira]` | `state_needs_human` | `""` (no-op) | Jira status mirrored on `needs-human` escalation (W2/W3/W5 escalation mirroring, W6 watchdog mirror + orphan-sweep escalation, and W1's own failure paths — full parity on every backend). **Never gated** by `[tracker].mirror_pr_lifecycle` |
| `[jira]` | `state_done` | `""` (no-op) | Jira status for merge/close completion. **Not consumed by any merge-triggered mirror today**: the value is only emitted as the `tracker_state_done` output of `rf-ci validate-config`, available to a future consumer — merge → Done transitions belong to the native Jira–GitHub integration (or a Jira Automation rule; see README), not to any `rf-ci` mirror |
| `[jira]` | `state_ready` | `""` (no-op) | Dispatchable status the W6 orphan sweep restores when re-qualifying a stranded claim (same fail-safe contract as `[linear].state_ready`: when unconfigured, the sweep **escalates to needs-human instead of re-queuing** any issue sitting in a non-intake category). The named status's *category* must be inside `intake_allowed_state_categories` — the sweep re-checks the category at runtime and escalates when the reset would not make the issue dispatchable |
| `[jira]` | `intake_allowed_state_categories` | `["new"]` | Jira status *categories* (`new` / `indeterminate` / `done` — the coarse Jira tri-state whose per-workspace mapping is JQL-configurable) from which a `Ready for work` issue is eligible for autonomous intake (the label state machine stays the primary gate; this narrows further). `"indeterminate"` is excluded by default: mid-flight/human-escalated states (including W1's claimed in-progress state) must not re-qualify for the scheduled poller, and `"done"` is closed outright; unknown categories fail closed as closed |

> **PR admission — who gets reviewed and who gets fixes.** Admission decides which PRs W2–W6 handle. W3 and W5 push commits only to PRs that opted in: those with `ai_pr`, or whose author is in `allowed_authors`. In `same_repo` mode every other PR is **review-only**: W5 requests a review when CI is green, W2 and W4 work as usual, and the author makes the fixes. Add `ai_pr` to a PR to allow fixes (remove it first if the reviewer bot added it); that takes effect from the next CI run or review. W6 treats a review-only PR as waiting for its author (`waiting_for_author`) once the bot has requested changes on the current head, or while a required check fails or a merge conflict keeps CI from running. It never flags such a PR for waiting too long. Re-running CI does not start a second review of a commit with requested changes. To get another review without pushing a commit, for example after answering the comments, add `ai-review-requested`.
>
> Dependabot and Renovate PRs enter the loop only with `ai_pr`, in every mode. W3 and W4 run on `pull_request_review`, and W5 also on `ready_for_review`. Both use the workflow files from the PR itself, so a PR that bumps an action would run the unmerged version with your App keys. Never add `ai_pr` to such a PR.
>
> Every mode also rejects forks (unless `[repo].allow_fork_prs = true`) and PRs authored by `[bots].reviewer_login`, because GitHub forbids approving your own PR; this applies in the default `label` mode too, so `[bots].worker_login` and `reviewer_login` must differ. When preflight rejects a PR, W2 and W3 clear its `ai-review-requested` / `ai-review-pending` labels, so after removing an exclude label, add `ai-review-requested` to restart the review. W4 dismisses a bot approval on a PR that left the loop during the review, and ignores one on a PR that was never in it. Both need the W3 or W4 job to start: without `RF_CI_REVIEW_UNLABELED_PRS`, they skip a PR whose `ai-pr` label is removed before the review is submitted. Its approval then stays, without `ai-approved`, and so does `ai-review-pending`. Dismiss and remove them by hand.
>
> Before switching to `authors` or `same_repo`:
> - Set the repository variable `RF_CI_REVIEW_UNLABELED_PRS` to `true`. The job gates run before the config can be read. Until it is set, W3, W4 and `auto-start` skip PRs without `ai_pr`, W5 skips them when they are marked ready, and a review requested with `ai-review-requested` fails with an error.
> - Copy the W2, W3 and W4 callers again if yours come from v0.2.1 or earlier. Those skip every PR without `ai-pr`, and Dependabot updates only their SHA.
> - Install W3 and W5, unless you want a [review-only install](#review-only-install-w2-w4-and-w6-with-only-the-reviewer-app). W5 starts the reviews. W3 clears `ai-review-pending`, without which W5 requests no second review, and enforces the review round limit, even where it pushes no fixes.
> - Make sure the required checks run on every admitted PR. W6 flags a PR whose checks never start, for example because of a `branches:` or `paths:` filter.
> - Open PRs whose CI already finished are not picked up until the next CI run (with `auto-start`, the next push), and W6 flags them after the grace window. Add `ai-review-requested` or an exclude label to them first. A draft that is marked ready is picked up, see [Drafts marked ready](#drafts-marked-ready-w5), but with W5 only from v0.5.0 on.
> - If another bot updates your dependencies, such as a self-hosted Renovate, do both: add its login next to `renovate[bot]` in the `if:` of every caller that has it (W3, W4, W5, and W2 with `auto-start`), and let the bot add a label from `exclude_labels` to its PRs. That label keeps them out of the whole loop, but is only read after W3, W4 or W5 has started, and those can run the PR's own workflow files. The `if:` alone does not stop W5 from requesting reviews or W6 from flagging the PRs.
> - W6 makes two or more API calls per admitted PR on every scan, which adds up in a repository with many open PRs.
>
> For `allowed_authors`, the Copilot coding agent's REST login is `Copilot`, not `copilot-swe-agent[bot]`; `claude[bot]`, `devin-ai-integration[bot]`, `chatgpt-codex-connector[bot]`, and `cursor[bot]` are correct as written. `rf-ci validate-config --github-output` emits the mode as `pr_admission_mode`. See [`threat-model.md`](threat-model.md) for what each mode trusts.

> **Label renames — what is wired and what is constrained.** `rf-ci validate-config --github-output` emits every configured label name (`label_ai_pr`, `label_needs_human`, …), and all step-level label mutations in W1–W5 consume those outputs, so renaming a label in `[labels]` propagates. Two documented platform constraints remain: (1) job-level `if:` expressions run **before checkout** and cannot read this file, so the job-level label filters (`ai-review-requested` in W2; `ai-pr` in W3, W4 and W5; `needs-human` and `ai-approved` in W3) keep the default literals — if you rename a loop label, update those job `if:` expressions too; (2) labels interpolated into REST URL paths (`DELETE …/labels/<name>`) must stay URL-safe (no spaces).

> **Slack polling scale limit:** each pending `slack` `ask()` makes 2 API calls (`conversations.replies` + `conversations.history`) per 15 s poll cycle under one bot token. Slack's tier-3 rate limits therefore support roughly 10–20 concurrent pending asks per token before 429 backoff (honored via `Retry-After`) kicks in; prefer the `telegram` backend or split channels/tokens for larger fan-out.

> **Note on custom `[labels]`:** If you rename any state label in `[labels]`, keep the static `if:` trigger expressions and label mutations in `.github/workflows/*.yml` (or matching repository variables such as `vars.LABEL_*`) synchronized with `.agentic-ci.toml`. Upper and lower case make no difference for labels on GitHub, but they do in Linear and Jira.

---

## 4. `rf-ci` CLI Reference

Global flags accepted before every subcommand:
- `--config <path>` — path to `.agentic-ci.toml` (default: `.agentic-ci.toml`)
- `--github-output <path>` — optional path to `$GITHUB_OUTPUT` for safe step output writing

Authentication for GitHub API commands reads `GH_TOKEN` (fallback: `GITHUB_TOKEN`) and optional `GITHUB_API_URL` (default: `https://api.github.com`). Every list call automatically follows `Link: rel="next"` pagination headers.

| Subcommand | Required / Key Flags | Exit Codes & Behavior |
| --- | --- | --- |
| `init` | `[--mode review-only\|standalone-review\|full]` `[--tracker github\|linear\|jira]` `[--dry-run \| --apply]` `[--json]` `[--variable NAME=VALUE]...`, and options that answer its questions (`rf-ci init --help`) | Sets up the repository in the current folder. In a terminal, it asks the open questions, shows a summary, and changes GitHub only after a "y". With `--apply` it never asks, and the option is the consent. Otherwise it only reads from GitHub, and writes `.agentic-ci.toml`, the workflow files, and agents that an `.opencode/` folder lacks, all or none; `--dry-run` writes nothing. It creates the Apps (a person confirms each in the browser), and missing labels and variables. Secrets are typed into `gh`, or left as commands. It never replaces anything. The logins, client IDs and permissions of new Apps are kept in `.git/rf-ci-init.json`, so that a second run goes on with the same Apps. Exit codes: `0` done, or plan complete, `1` error or no consent, `2` wrong usage, `3` open questions, nothing changed, `130` interrupted. `--json` prints only JSON on stdout: `applied` and `written` list what was done, `left` what is left, and `next_command` has the options for the open questions, with `<...>` where a value is missing. The workflows are pinned to the release that this `rf-ci` belongs to. |
| `validate-config` | *(none)* | Validates `.agentic-ci.toml` and prints parsed JSON (`0` valid, `1` error). Also reports labels that Jira refuses, and `github_comment` HITL with a Linear or Jira tracker (`RF_CI_HITL_BACKEND` overrides the file). Both are errors in a local run. In GitHub Actions they are only `::warning::` annotations, so they never stop a running loop, and the HITL check runs only if the step passes `RF_CI_HITL_BACKEND`. Other warnings never change the exit code. All warnings go to stderr. |
| `preflight-issue` | `--issue <N>` `[--repo owner/name]` | Live-API W1 issue guard: blocks `container_labels` and `workflow_changes`. Emits `{proceed, skip, reason, ...}`. |
| `preflight-pr` | `--pr <N>` `[--repo owner/name]` | Live-API PR guard: always applies `[pr_admission]` (a rejected PR is blocked without escalation, before any linked-issue lookup), then `needs_human`/`approved` skip and PR & linked-issue `workflow_changes` escalation. Emits `admitted`, and `fixes_allowed` (whether W3/W5 may push to the PR). |
| `scan-protected-paths` | `--pr <N>` `[--after-ci-fix]` **or** `--head <ref> [--base <ref>]` `[--repo owner/name]` | Scans paginated PR files or `base...head` compare diff (including renames). With `--after-ci-fix`, scans only if W5 has started a CI fix and no `<!-- ai-protected-paths-flagged -->` comment is newer; otherwise exits `0`. Exit `0` if clean, `2` if violations found, `1` on API error (fail-closed). |
| `evaluate-checks` | `--ref <sha>` `[--wait]` `[--pr <N>]` `[--repo owner/name]` | Evaluates the required checks. If several runs have the same name, see [Duplicate check names](#duplicate-check-names). `--wait` fast-fails on first failure and retries after network and server errors. With `--pr`, it also stops once `--ref` is no longer the head of that PR. Exit `0` if `all_green`, `1` if not, `2` if GitHub could not be read. |
| `review-state` | `--pr <N>` `[--head-sha <sha>]` `[--review-commit-id <sha>]` `[--check-stale-approved]` `[--repo owner/name]` | Returns paginated bot verdict state, `has_verdict_for_head`, `bot_changes_requested_rounds`, `round_limit_reached`, `latest_verdict_id` (including dismissed verdicts; `0` if none), W4 `approval_fresh`, and W5 `approved_label_stale`. |
| `decide-pr-body` | `--issue <N>` `[--worker-outcome <str>]` `[--repo owner/name]` | Computes W1 PR body (`Part of #N` vs `Closes #N`), authenticating `<!-- ai-deferred-workflows -->` strictly against the worker's identity in the tracker: `bots.worker_login` (GitHub), `[linear].worker_author_name` or `[jira].worker_author_id`. |
| `decide-no-verdict` | `--pr <N> --head-sha <sha>` `[--primary-exit-code <int>]` `[--after-review-id <id>]` `[--in-job-retry-attempted]` `[--retry-token-available]` `[--no-worker-app]` `[--repo owner/name]` | Computes W2 two-tier recovery action (`none`, `in_job_retry`, `retrigger`, `escalate`, `fail_no_token`). `--after-review-id` ignores verdicts up to that id; if empty, no verdict counts. With `--no-worker-app` it never returns `retrigger` or `fail_no_token`. |
| `decide-noop-round` | `--pr <N> --before-sha <sha> --reviewer <login>` `[--repo owner/name]` | Computes W3 no-op bot round recovery (`none`, `reclaim`, `stall_escalate`) using live PR head, labels, and check-runs. |
| `decide-ci-gate` | `--pr <N> --preflight-proceed <bool> --preflight-head-sha <sha> --preflight-labels <json>` `[--run-sha <sha>]` `[--workflow-id <id>]` `[--run-attempt <n>]` `[--preflight-reason <str>]` `[--preflight-fixes-allowed <bool>]` `[--repo owner/name]` | Computes the W5 gate decision after a completed `workflow_run`, or for a draft marked ready (no `--run-sha`): eligibility to act on this run, label flags, and `ai-approved` staleness state. If `--run-sha` is an older commit, `--workflow-id` makes it act on the head anyway, unless that workflow is still running there. Also `awaiting_fix`: the bot requested changes on this head and no newer review was requested or started. And `already_approved`: the bot's last verdict approves this head, and `ai-approved` was not removed since. After a re-run of this head's CI (`--run-attempt` is not `1`), `awaiting_fix` is set only for review-only PRs, and `already_approved` never. |
| `decide-ci-budget` | `--pr <N>` `[--repo owner/name]` | Decides the W5 pre-fix remediation budget (`run_fix` vs `escalate`) from `limits.ci_fix_retries` and prior `<!-- ai-test-fix-attempt -->` markers. Up to `ci_fix_retries` `<!-- ai-test-fix-interrupted -->` markers are subtracted. |
| `decide-ci-post-run` | `--pr <N> --before-sha <sha> --worker-outcome <outcome>` `[--job-status <status>]` `[--repo owner/name]` | Decides W5 post-fix escalation when the CI-fix worker failed or pushed no commits (budget/unchanged-SHA handling). Returns `interrupted` instead if somebody else pushed, the job was cancelled (`--job-status`), or the checks turned green, before the worker pushed anything. Escalates only if a required check of the head has failed. |
| `wait-for-push` | `--pr <N> --head-sha <sha>` `[--or-green]` `[--repo owner/name]` | Waits until somebody other than the worker has pushed to the PR, then exits `0`. With `--or-green`, also once the required checks of `--head-sha` are green, unless the worker has pushed. `run-agent` stops the W5 agent with it. |
| `watchdog-scan` | `[--dry-run]` `[--repo owner/name]` | Runs W6 flag-only scan over open PRs admitted by `[pr_admission]`; posts `needs-human`, evidence comment, and HITL notification unless `--dry-run`. On a Linear or Jira backend, additionally mirrors the needs-human outcome to the linked tracker issue (fail-loud on mirror failure) and runs the orphan sweep: `ai_pr`-claimed issues whose branch has **no open, merged, or closed PR** are re-qualified (restore the backend's `state_ready` — `[linear].state_ready` / `[jira].state_ready` — when needed, re-apply the ready label, marker comment, remove `ai_pr`); repeat detections, closed-PR situations, blocking labels, prior escalations, and non-dispatchable states escalate to needs-human instead. Fails loudly (`exit 1`) if every PR fetch errors or any mutation fails. |
| `render-prompt` | `--template <path>` `[--allow VAR]...` `[--require VAR]...` `[--var KEY=VAL]...` `[--output <path>]` | Strict single-pass allowlisted `${VAR}` prompt rendering (falls back to process env for `--var`). |
| `hitl-notify` | `<message>` `[--backend <name>]` `[--repo owner/name]` `[--issue <N>]` `[--target-url <url>]` | Sends a one-way notification via `github_comment`, `slack`, `telegram`, `webhook`, or `noop`. |
| `hitl-ask` | `<question>` `[--timeout <sec>]` `[--backend <name>]` `[--repo owner/name]` `[--issue <N>]` `[--target-url <url>]` | Asks a human a blocking question (supported synchronously by `slack` and `telegram` using thread replies or a 4-char confirmation code; both poll non-destructively so concurrent CI jobs never steal each other's replies). |
| `tracker-get-issue` | `--issue <id>` `[--repo owner/name]` | Fetches normalized issue metadata (title, state, labels, comments) from the configured `[tracker]` backend. Issue IDs are strings (`"42"` or `"TEAM-123"`). |
| `tracker-comment` | `--issue <id> (--body <text> \| --body-file <path>)` `[--repo owner/name]` | Posts a Markdown comment on a tracker issue (`-` reads either mode's body from stdin). |
| `tracker-label` | `--issue <id> [--add NAME]... [--remove NAME]...` `[--repo owner/name]` | Idempotent add/remove of tracker labels as separate mutations: re-running the same command converges after transient failures, while a deterministic failure (e.g. unknown label) fails identically on every retry. |
| `tracker-set-state` | `--issue <id> --state <name>` `[--repo owner/name]` | Transitions a tracker issue to a workflow state (empty string is a no-op when the target state is unconfigured). |
| `tracker-list-ready` | `[--limit <N>]` `[--repo owner/name]` | Lists open issues carrying `[labels].ready_for_work` (the scheduled poller's W1-dispatch input). `ai_pr` (work-already-attempted mirror label), `needs_human`, `workflow_changes`, and `[labels].container_labels` all block eligibility. |
| `tracker-mirror-outcome` | `--issue <id> --outcome <needs-human\|approved> --pr <N>` `[--pr-url <url>]` `[--reason <text>]` `[--repo owner/name]` | Mirrors a W2–W5 escalation or W4 approval outcome to the linked tracker issue (add-only label + optional backend-selected `state_*` transition (`[linear].state_*` / `[jira].state_*`) + marker-gated PR-link comment; comments post at most once per outcome). **Documented no-ops** (exit `0`): empty `--issue` (`noop="no_linked_issue"`), `[tracker].backend == "github"` (`noop="backend_not_linear"`), and `--outcome approved` when `[tracker].mirror_pr_lifecycle = false` (`noop="mirror_disabled"`, REC-79 — the native Linear/Jira GitHub integrations own routine lifecycle transitions; `needs-human` mirrors are never gated). Workflows call it unconditionally. Never removes labels and never re-applies `ready_for_work`. |

---

## 5. Hidden HTML State Markers

State transitions that need idempotent cross-run memory store machine-readable HTML comment markers on the issue/PR timeline (`src/recursion_foundry_ci/markers.py`):

| Marker | Owner | Purpose |
| --- | --- | --- |
| `<!-- ai-deferred-workflows -->` | W1 (only the worker's identity in the tracker, see `decide-pr-body`) | Forces `Part of #N` and appends deferred-work disclosure to PR body |
| `<!-- ai-review-attempt -->` | W2 | Tracks Tier 2 no-verdict whole-run re-trigger budget |
| `<!-- ai-review-escalated -->` | W2 | Prevents duplicate escalation comments after no-verdict budget exhaustion |
| `<!-- ai-test-fix-attempt -->` | W5 | Tracks automated CI-fix remediation attempts, and tells W4 and W5 to scan protected paths |
| `<!-- ai-test-fix-interrupted -->` | W5 | Records that a CI fix was stopped before it pushed anything, so that it does not count toward `ci_fix_retries` |
| `<!-- ai-protected-paths-flagged -->` | W5 | Records that W5 reported protected-path changes after adding `needs-human`. Ends the scans that W4 and W5 make because of earlier CI fixes |
| `<!-- ai-test-fix-escalated -->` | W5 | Prevents duplicate CI-fix escalation comments |
| `<!-- ai-noop-round-recovery -->` | W3 | Records bookkeeping-only round reclaim |
| `<!-- ai-noop-round-stalled -->` | W3 | Records bookkeeping-only round escalation when CI is not green |
| `<!-- ai-watchdog-flagged -->` | W6 | Records flag-only watchdog escalation and timestamp for re-flag gating |
