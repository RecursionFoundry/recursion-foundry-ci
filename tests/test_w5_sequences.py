"""What W5 does when CI events and marked drafts arrive, in a small model of GitHub's queue.

The model walks the steps of the real reusable workflow. Their `if:` and the decisions of
`rf-ci` are the real ones. It plays both values of `cancel-in-progress` that a caller can
have. Times are minutes.
"""

from __future__ import annotations

import contextlib
import heapq
import io
import itertools
import json
import random
import re
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any

import pytest

from recursion_foundry_ci.checks import evaluate_checks_live
from recursion_foundry_ci.cli import run_cli
from recursion_foundry_ci.config import load_config
from recursion_foundry_ci.markers import (
    MARKER_TEST_FIX_ATTEMPT,
    MARKER_TEST_FIX_ESCALATED,
    MARKER_TEST_FIX_INTERRUPTED,
)
from recursion_foundry_ci.pushes import read_pushes
from tests.conftest import FakeGitHubClient
from tests.test_workflows_and_prompts import (
    REPO_ROOT,
    REQUEST_REVIEW,
    WORKFLOWS_DIR,
    _eval_if,
    _load_yaml_if_available,
    _reusable_steps,
)

CONFIG_PATH = str(REPO_ROOT / ".agentic-ci.toml")
CONFIG = load_config(CONFIG_PATH)
WORKER = CONFIG.bots.commit_author_email
PERSON = "octocat@example.com"
STEPS = _reusable_steps("reusable-ci-review-gate.yml")
CALLERS = [
    WORKFLOWS_DIR / "ci-review-gate.yml",
    *sorted(REPO_ROOT.glob("examples/caller-workflows/*/ci-review-gate.yml")),
    *sorted(REPO_ROOT.glob("src/recursion_foundry_ci/caller_templates/*/ci-review-gate.yml")),
]
# The two required checks. By default, a workflow of its own reports each of them.
CI, EXTRA = 1, 2
CHECK = dict(zip((CI, EXTRA), CONFIG.checks.required, strict=True))
GREEN = {CI: (10, "success"), EXTRA: (10, "success")}
RED = {CI: (10, "failure"), EXTRA: (10, "success")}
RED_THEN_EXTRA = {CI: (10, "failure"), EXTRA: (20, "success")}

# `cancel-in-progress: false`, as in this repository's own caller, and `true`, as in the examples
# up to v0.4.1.
NEW, OLD = "new caller", "old caller"
RANDOM_SEQUENCES = 25


class Cancelled(Exception):
    pass


@dataclass
class Fix:
    """One worker run: how long it works, what it pushes, and how long it stays after that."""

    work: int = 30
    ci: dict[int, tuple[Any, ...]] | None = field(default_factory=lambda: dict(GREEN))
    linger: int = 5
    fails: bool = False
    when_stopped: str = "failure"  # some agents end with 0
    after: int = 2  # what the steps after the agent take


class Model:
    def __init__(
        self,
        cancel_in_progress: bool,
        *fixes: Fix,
        unlisted: tuple[int, ...] = (),
        verdict: str | None = None,
        w4: bool = False,
    ):
        self.cancel_in_progress = cancel_in_progress
        self.fixes = iter(fixes)
        # Workflows for the `push` event, or that the caller does not list: they do not start W5.
        self.unlisted = unlisted
        # What W2 says after 8 minutes. `None`: W2 does not even start.
        self.verdict = verdict
        self.w4 = w4
        self.reviews: list[dict[str, Any]] = []
        self.now = 0
        self.queue: list[tuple[int, int, Callable[[], None]]] = []
        self.order = itertools.count()
        self.commits: list[tuple[str, str]] = [("base", PERSON)]
        self.runs: dict[str, dict[int, dict[str, Any]]] = {}
        self.comments: list[dict[str, Any]] = []
        self.labels = ["ai-pr"]
        self.events: list[dict[str, Any]] = []
        self.dates: dict[str, str] = {}
        self.draft = False
        self.current: Generator[int, None, None] | None = None
        self.turn = 0
        self.cancelled = False
        self.stopped = ""
        self.after = 0
        self.pending: tuple[str, ...] | None = None
        self.log: list[str] = []
        self.runner_minutes = 0

    # --- GitHub -------------------------------------------------------------------------

    @property
    def head(self) -> str:
        return self.commits[-1][0]

    def at(self, time: int, action: Callable[..., None], *args: Any) -> None:
        heapq.heappush(self.queue, (time, next(self.order), lambda: action(*args)))

    def play(self) -> Model:
        while self.queue:
            self.now, _, action = heapq.heappop(self.queue)
            assert self.now < 5000, "endless loop"
            action()
        assert self.current is None and self.pending is None
        return self

    def push(self, sha: str, ci: dict[int, tuple[Any, ...]], by: str = PERSON) -> None:
        self.log.append(f"{self.now} push {sha}")
        self.commits.append((sha, by))
        self.dates.setdefault(sha, self.timestamp)
        # After a reset, the commit already has runs. CI starts new ones.
        old = len(self.runs.setdefault(sha, {}))
        for workflow, times in ci.items():
            self.start_ci(sha, workflow, *times, key=10 * old + workflow)

    def start_ci(
        self,
        sha: str,
        workflow: int,
        minutes: int,
        conclusion: str,
        rest: int = 0,
        *,
        key: int = 0,
        needs: bool = False,
    ) -> None:
        """Also a re-run: it replaces the earlier attempt, unless it has a `key` of its own.

        After the required check, other jobs of the workflow go on for `rest` minutes. If the
        check `needs` other jobs, GitHub does not list it before they are done.
        """
        key = key or workflow
        suite = 1000 * len(self.commits) + key
        run = {"id": suite, "workflow_id": workflow, "check_suite_id": suite, "head_sha": sha}
        run |= {"event": "push" if workflow in self.unlisted else "pull_request"}
        run |= {"run_attempt": self.runs[sha].get(key, {"run_attempt": 0})["run_attempt"] + 1}
        run |= {"created_at": self.timestamp, "status": "in_progress"}
        self.runs[sha][key] = {**run, "check": None, "is_listed": not needs}
        self.at(self.now + minutes, self.end_check, sha, key, conclusion)
        self.at(self.now + minutes + rest, self.end_ci, sha, key, conclusion)

    def end_check(self, sha: str, key: int, conclusion: str) -> None:
        self.runs[sha][key] |= {"check": conclusion, "is_listed": True}

    def end_ci(self, sha: str, key: int, conclusion: str) -> None:
        run = self.runs[sha][key]
        run |= {"status": "completed", "conclusion": conclusion}
        if run["workflow_id"] not in self.unlisted:
            self.start_w5(sha, str(run["workflow_id"]), str(run["run_attempt"]))

    def mark_ready(self, minutes: int = 0, conclusion: str = "success", **options: Any) -> None:
        """With `minutes`, CI also runs on `ready_for_review`."""
        self.draft = False
        self.log.append(f"{self.now} ready")
        self.start_w5("", "", "")
        if minutes:
            for workflow in (CI, EXTRA):
                key = 10 * len(self.runs[self.head]) + workflow
                self.start_ci(self.head, workflow, minutes, conclusion, key=key, **options)

    def convert_to_draft(self) -> None:
        self.draft = True

    def start_w5(self, *run: str) -> None:
        if self.current is None:
            self.begin(run)
            return
        # GitHub keeps one waiting run per group: the newest.
        self.pending = run
        if self.cancel_in_progress:
            self.cancel()

    def begin(self, run: tuple[str, ...]) -> None:
        self.cancelled = False
        self.current = self.job(*run)
        self.resume(self.turn)

    def resume(self, turn: int, cancel: bool = False) -> None:
        if turn != self.turn or self.current is None:
            return  # cancelled or lost in the meantime
        self.turn += 1
        job = self.current
        try:
            minutes = job.throw(Cancelled()) if cancel else next(job)
        except StopIteration:
            self.release()
        else:
            self.runner_minutes += minutes
            self.at(self.now + minutes, self.resume, self.turn)

    def release(self) -> None:
        self.current = None
        if self.pending:
            run, self.pending = self.pending, None
            self.begin(run)

    def cancel(self) -> None:
        if self.current and not self.cancelled:
            self.cancelled = True
            self.resume(self.turn, cancel=True)

    def lose_runner(self) -> None:
        assert self.current
        self.current.close()
        self.turn += 1
        self.release()

    @property
    def timestamp(self) -> str:
        return f"2026-12-{1 + self.now // 1440:02}T{self.now // 60 % 24:02}:{self.now % 60:02}:00Z"

    def comment(self, body: str) -> None:
        author = {"login": "github-actions[bot]"}
        self.comments.append({"body": body, "user": author, "created_at": self.timestamp})

    def add_label(self, name: str) -> None:
        self.labels.append(name)
        self.events.append({"event": "labeled", "label": {"name": name}})
        self.events[-1]["created_at"] = self.timestamp

    def remove_label(self, name: str) -> None:
        self.labels.remove(name)
        self.events.append({"event": "unlabeled", "label": {"name": name}})
        self.events[-1]["created_at"] = self.timestamp

    def start_w2(self) -> None:
        self.remove_label("ai-review-requested")
        if self.draft:
            return
        self.log.append(f"{self.now} reads {self.head}")
        self.add_label("ai-review-pending")
        self.at(self.now + 8, self.end_w2, self.head)

    def end_w2(self, sha: str) -> None:
        user = {"login": CONFIG.bots.reviewer_login}
        review = {"id": len(self.reviews), "user": user, "state": self.verdict, "commit_id": sha}
        self.reviews.append({**review, "submitted_at": self.timestamp})
        if self.w4 and self.verdict == "APPROVED":
            self.at(self.now + 2, self.end_w4, self.reviews[-1])
        else:
            self.remove_label("ai-review-pending")

    def end_w4(self, review: dict[str, Any]) -> None:
        self.remove_label("ai-review-pending")
        proceeds = self.rf_ci("preflight-pr", "--repo", "org/repo", "--pr", "1")["proceed"]
        is_green = self.checks(self.head)["all_green"]
        if proceeds and is_green and review["commit_id"] == self.head:
            self.add_label("ai-approved")
            return
        review["state"] = "DISMISSED"
        if proceeds and is_green:
            self.request_review()

    def request_review(self) -> None:
        self.add_label("ai-review-requested")
        self.log.append(f"{self.now} review {self.head}")
        if self.verdict:
            self.at(self.now + 1, self.start_w2)

    def needs_human(self) -> None:
        """A person has to take over only while a check of the current commit is red."""
        runs = self.runs[self.head].values()
        assert "failure" in {run["check"] for run in runs}, self.log
        self.labels.append("needs-human")

    def client(self) -> FakeGitHubClient:
        client = FakeGitHubClient(comments={1: self.comments}, reviews={1: self.reviews})
        client.issue_events[1] = self.events
        for sha, date in self.dates.items():
            client.commits[sha] = {"commit": {"committer": {"date": date}}}
        repo = {"repo": {"full_name": "org/repo"}}
        client.prs[1] = {
            "number": 1,
            "state": "open",
            "draft": self.draft,
            "user": {"login": "octocat"},
            "labels": [{"name": name} for name in self.labels],
            "head": {"ref": "feature/x", "sha": self.head, **repo},
            "base": {"ref": "main", **repo},
        }
        for sha, runs in self.runs.items():
            client.workflow_runs_by_sha[sha] = list(runs.values())
            client.check_runs[sha] = [
                {
                    "id": run["id"],
                    "name": CHECK[run["workflow_id"]],
                    "status": "completed" if run["check"] else "in_progress",
                    "conclusion": run["check"],
                    "check_suite": {"id": run["check_suite_id"]},
                }
                for run in runs.values()
                if run["is_listed"]
            ]
        shas = [sha for sha, _ in self.commits]
        for old, new in itertools.combinations(range(len(shas)), 2):
            is_reset = shas[new] in shas[: old + 1]
            client.compares[shas[old], shas[new]] = {
                "commits": [
                    {"sha": sha, "commit": {"committer": {"email": email}}}
                    for sha, email in self.commits[old + 1 : new + 1]
                    if not is_reset
                ]
            }
        return client

    # --- The job --------------------------------------------------------------------------

    def rf_ci(self, *args: str) -> dict[str, Any]:
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--config", CONFIG_PATH, *args], client=self.client(), stdout=out, stderr=err
        )
        assert code in (0, 1), err.getvalue()
        return json.loads(out.getvalue())

    def job(self, run_sha: str, workflow: str, attempt: str) -> Generator[int, None, None]:
        values: dict[str, Any] = {
            "steps.pr.outputs.run_sha": run_sha,
            "steps.pr.outputs.workflow_id": workflow,
            "steps.pr.outputs.run_attempt": attempt,
        }
        failed = False
        try:
            yield 1
        except Cancelled:
            return
        for step in STEPS:
            name = step.get("id") or step["name"]
            expression = str(step.get("if") or "")
            runs = not expression or _eval_if(expression, values, cancelled=self.cancelled)
            if not re.search(r"\b(always|cancelled|failure)\(", expression):
                runs = runs and not failed and not self.cancelled
            outcome = "skipped"
            if runs:
                handler = getattr(self, "step_" + re.sub(r"\W+", "_", name.lower()), None)
                try:
                    result = (yield from handler(step, values)) if handler else {}
                    outcome = result.pop("outcome", "success")
                    for key, value in result.items():
                        text = str(value).lower() if isinstance(value, bool) else value
                        values[f"steps.{name}.outputs.{key}"] = text
                except Cancelled:
                    outcome = "cancelled"
            values[f"steps.{name}.outcome"] = outcome
            failed = failed or (outcome == "failure" and not step.get("continue-on-error"))

    def gate(self, script: str, values: dict[str, Any]) -> dict[str, Any]:
        preflight = self.rf_ci("preflight-pr", "--repo", "org/repo", "--pr", "1")
        args = ["--run-sha", values["steps.pr.outputs.run_sha"]]
        if "--workflow-id" in script:
            args += ["--workflow-id", values["steps.pr.outputs.workflow_id"]]
        if "--run-attempt" in script:
            args += ["--run-attempt", values["steps.pr.outputs.run_attempt"]]
        args += ["--preflight-proceed", str(preflight["proceed"]).lower()]
        args += ["--preflight-reason", preflight["reason"]]
        args += ["--preflight-head-sha", preflight["head_sha"]]
        args += ["--preflight-labels", json.dumps(preflight["labels"])]
        return self.rf_ci("decide-ci-gate", "--repo", "org/repo", "--pr", "1", *args)

    def checks(self, sha: str) -> dict[str, Any]:
        return evaluate_checks_live(self.client(), "org/repo", sha, CONFIG.checks).to_dict()

    def step_wait_for_required_checks_that_are_still_running(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        script = step["run"]
        ref = self.head if '--ref "$HEAD_SHA"' in script else values["steps.pr.outputs.run_sha"]

        def is_settled() -> bool:
            checks = self.checks(ref)
            return checks["all_green"] or checks["any_failed"]

        if is_settled():
            return {}
        gate = self.gate(script, values)
        if not gate["process_ci"]:
            return {}
        if gate["has_approved"] and gate["approved_stale"]:
            self.remove_label("ai-approved")
        for _ in range(CONFIG.checks.poll_timeout_seconds // 60):
            yield 1
            if is_settled() or ('--wait --pr "$PR_NUMBER"' in script and ref != self.head):
                break
        return {}

    def step_preflight(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        return self.rf_ci("preflight-pr", "--repo", "org/repo", "--pr", "1")

    def step_gate_state(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        return self.gate(step["run"], values)

    def step_clear_stale_ai_approved_label(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        self.remove_label("ai-approved")
        return {}

    def step_ci(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        return self.checks(values["steps.preflight.outputs.head_sha"])

    def step_budget(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        return self.rf_ci("decide-ci-budget", "--repo", "org/repo", "--pr", "1")

    def step_escalate_when_ci_remediation_budget_is_exhausted(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        self.needs_human()
        self.log.append(f"{self.now} budget used up")
        return {}

    def step_attempt(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        self.comment(MARKER_TEST_FIX_ATTEMPT)
        return {}

    def step_worker(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        fix = next(self.fixes, Fix())
        before = values["steps.preflight.outputs.head_sha"]
        self.log.append(f"{self.now} fix {before}")
        base = self.head
        on_push, on_green = (f"stop-on-{x}" in step["with"] for x in ("push-to-pr", "green-checks"))

        self.stopped, self.after = "", fix.after

        def work(minutes: int) -> Generator[int, None, bool]:
            for _ in range(minutes):
                try:
                    yield 1
                except Cancelled:
                    self.stopped = "cancelled"
                    raise
                is_green = on_green and self.head == before and self.checks(before)["all_green"]
                if is_green or (on_push and self.pushes(before).superseded):
                    self.stopped = "green" if is_green else "push"
                    self.log.append(f"{self.now} stopped")
                    return False
            return True

        if not (yield from work(fix.work)):
            return {"outcome": fix.when_stopped}
        # GitHub rejects the push if somebody else was faster.
        if fix.ci is not None and base == self.head:
            self.push(f"fix{len(self.commits)}", fix.ci, by=WORKER)
        if not (yield from work(fix.linger)):
            return {"outcome": fix.when_stopped}
        self.log.append(f"{self.now} fix ended")
        return {"outcome": "failure"} if fix.fails else {}

    def pushes(self, before: str) -> Any:
        return read_pushes(self.client(), "org/repo", before, self.head, CONFIG)

    def step_reinstall_rf_ci_from_freshly_verified_checkout(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        """Stands for all steps between the agent and the scan."""
        assert "always()" in step["if"]
        for _ in range(self.after):
            # GitHub lets a step with `always()` go on after a cancellation.
            with contextlib.suppress(Cancelled):
                yield 1
        return {}

    def step_safety_net(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        self.log.append(f"{self.now} scan {self.head}")
        return {}

    def step_request_automated_review_when_required_checks_are_green(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        self.request_review()
        return {}

    def step_escalate_when_ci_remediation_failed_or_pushed_no_commits(
        self, step: dict[str, Any], values: dict[str, Any]
    ) -> Generator[int, None, dict[str, Any]]:
        yield from ()
        args = ["--before-sha", values["steps.preflight.outputs.head_sha"]]
        args += ["--worker-outcome", values["steps.worker.outcome"]]
        if "--job-status" in step["run"]:
            args += ["--job-status", "cancelled" if self.cancelled else "success"]
        decision = self.rf_ci("decide-ci-post-run", "--repo", "org/repo", "--pr", "1", *args)
        # A stopped fix does not count, unless somebody has re-run the green checks since then.
        before = values["steps.preflight.outputs.head_sha"]
        is_free = self.stopped and not self.pushes(before).by_worker
        # Whoever pushed may have gone back to the old commit already. Then it does count.
        is_free = is_free and not (self.stopped == "push" and self.head == before)
        if is_free and (self.stopped != "green" or self.checks(self.head)["all_green"]):
            assert decision["interrupted"], self.log
        if decision.get("interrupted"):
            self.comment(MARKER_TEST_FIX_INTERRUPTED)
            self.log.append(f"{self.now} not counted")
        if decision["escalate"]:
            self.comment(MARKER_TEST_FIX_ESCALATED)
            self.needs_human()
            self.log.append(f"{self.now} needs-human")
        return {}

    # --- What the tests look at ---------------------------------------------------------------

    def did(self, what: str) -> list[str]:
        """`did("fix A")` or `did("fix ")`, without the times."""
        entries = [entry.split(" ", 1)[1] for entry in self.log]
        return [entry for entry in entries if entry.startswith(what)]

    @property
    def starts(self) -> int:
        return len([e for e in self.did("fix ") if e != "fix ended"])

    @property
    def budget_used(self) -> int:
        return self.rf_ci("decide-ci-budget", "--repo", "org/repo", "--pr", "1")["prior_attempts"]


def model(caller: str, *fixes: Fix, **options: Any) -> Model:
    return Model(caller == OLD, *fixes, **options)


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: "/".join(p.parts[-3:-1]))
def test_every_caller_has_a_setting_that_the_model_plays(path: Any) -> None:
    (job,) = _load_yaml_if_available(path)["jobs"].values()
    cancel = job["concurrency"].pop("cancel-in-progress")
    # Not `queue: max`: actionlint and older GitHub Enterprise Servers do not know it.
    branches = ["github.event.workflow_run.head_branch", "github.event.pull_request.head.ref"]
    if path.parent != WORKFLOWS_DIR:
        # The examples follow with the release that their pins can point to.
        branches.pop()
        assert cancel in (True, False)
    else:
        assert cancel is False
    # A draft that is marked ready waits for the same branch as the end of CI.
    group = f"ci-review-gate-${{{{ {' || '.join(branches)} }}}}"
    assert job["concurrency"] == {"group": group}


def test_the_model_knows_every_step_it_acts_on() -> None:
    names = {re.sub(r"\W+", "_", (s.get("id") or s["name"]).lower()) for s in STEPS}
    handlers = {name.removeprefix("step_") for name in dir(Model) if name.startswith("step_")}
    assert handlers <= names
    assert REQUEST_REVIEW in {s.get("name") for s in STEPS}


def test_a_second_workflow_for_the_same_commit() -> None:
    m = model(NEW)
    m.at(0, m.push, "A", RED_THEN_EXTRA)
    m.play()
    assert m.log == [
        "0 push A",
        "11 fix A",
        "41 push fix2",
        "46 fix ended",
        "48 scan fix2",
        # The run for A's second workflow waited, and leaves the new commit to its own CI.
        "52 scan fix2",
        "52 review fix2",
        "53 scan fix2",
    ]
    assert m.budget_used == 1

    # A caller that still cancels starts the fix again, but the first one does not count.
    m = model(OLD)
    m.at(0, m.push, "A", RED_THEN_EXTRA)
    m.play()
    assert m.did("fix A") == ["fix A"] * 2 and m.did("review") == ["review fix2"]
    assert m.budget_used == 1


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_ci_is_run_again_during_a_fix(caller: str) -> None:
    m = model(caller)
    m.at(0, m.push, "A", RED)
    for time in (15, 21):
        m.at(time, m.start_ci, "A", CI, 5, "failure")
    m.play()
    assert m.starts == (1 if caller == NEW else 2)
    assert m.budget_used == 1
    assert m.did("review") == ["review fix2"] and "needs-human" not in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_a_late_event_for_an_older_commit_during_a_fix(caller: str) -> None:
    m = model(caller)
    m.at(0, m.push, "old", {CI: (30, "failure"), EXTRA: (30, "success")})
    m.at(5, m.push, "A", RED)
    m.play()
    # Whoever cancels a fix also takes it over.
    assert m.did("fix A") == ["fix A"] * (1 if caller == NEW else 2)
    assert not m.did("fix old") and m.budget_used == 1
    assert m.did("review") == ["review fix3"] and "needs-human" not in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_a_late_event_replaces_the_waiting_run_for_the_new_commit(caller: str) -> None:
    """GitHub keeps only the newest waiting run, even if it is for an older commit."""
    m = model(caller, Fix(work=60))
    m.at(0, m.push, "A", {CI: (10, "failure"), EXTRA: (40, "success")})
    m.at(38, m.push, "B", {CI: (1, "success"), EXTRA: (1, "success")})
    m.play()
    assert m.did("stopped") and m.did("review") == ["review B"]
    assert m.starts == 1


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("late", [15, 25])
def test_a_late_event_while_a_check_of_the_new_commit_is_running(caller: str, late: int) -> None:
    """The check comes from a workflow that starts no W5, so somebody has to wait for it."""
    m = model(caller, unlisted=(EXTRA,))
    m.at(0, m.push, "old", {CI: (late, "success"), EXTRA: (5, "success")})
    m.at(5, m.push, "A", {CI: (5, "success"), EXTRA: (30, "success")})
    m.play()
    assert m.did("review") == ["review A"]


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("when_stopped", ["failure", "success"])
def test_a_re_run_turns_the_checks_green_during_a_fix(caller: str, when_stopped: str) -> None:
    m = model(caller, Fix(work=90, when_stopped=when_stopped))
    m.at(0, m.push, "A", RED)
    m.at(15, m.start_ci, "A", CI, 5, "success")
    m.play()
    # The review starts right away, there is no needless commit, and the fix does not count.
    assert m.did("review") == ["review A"] and m.now <= 25
    assert len(m.commits) == 2 and m.budget_used == 0 and "needs-human" not in m.labels
    # Red once more: W5 fixes it.
    m.labels.remove("ai-review-requested")
    m.at(m.now + 5, m.start_ci, "A", CI, 5, "failure")
    m.play()
    assert m.starts == 2 and m.budget_used == 1 and m.did("review")[1:] == [f"review {m.head}"]


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("canceller", ["the end of CI", "a person"])
@pytest.mark.parametrize("when_stopped", ["failure", "success"])
def test_a_run_is_cancelled_after_green_checks_have_stopped_its_fix(
    caller: str, canceller: str, when_stopped: str
) -> None:
    m = model(caller, Fix(work=90, when_stopped=when_stopped, after=3))
    m.at(0, m.push, "A", RED)
    # The required check is green at 20, but another job of the workflow takes longer.
    by_ci = canceller == "the end of CI"
    m.at(15, m.start_ci, "A", CI, 5, "success", 2 if by_ci else 10)
    if not by_ci:
        m.at(22, m.cancel)
    m.play()
    assert m.did("stopped") and m.did("not counted") and m.budget_used == 0
    assert m.did("review") == ["review A"] and "needs-human" not in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_a_fix_ends_without_a_push_while_ci_runs_again(
    caller: str, fails: bool, conclusion: str
) -> None:
    m = model(caller, Fix(work=20, ci=None, fails=fails))
    m.at(0, m.push, "A", RED)
    m.at(25, m.start_ci, "A", CI, 20, conclusion)
    m.play()
    # The result of the re-run decides: a review, or another fix.
    assert "needs-human" not in m.labels and m.did("review") == [f"review {m.head}"]
    assert m.starts == m.budget_used == (1 if conclusion == "success" else 2)


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("ci", [GREEN, RED])
def test_a_worker_that_fails_after_its_push(caller: str, ci: dict[int, tuple[Any, ...]]) -> None:
    m = model(caller, Fix(ci=ci, linger=0, fails=True))
    m.at(0, m.push, "A", RED)
    m.play()
    # CI decides about the new commit.
    assert "needs-human" not in m.labels and m.did("review") == [f"review {m.head}"]
    assert m.starts == m.budget_used == (1 if ci == GREEN else 2)


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("fails", [False, True])
def test_a_fix_that_changes_nothing_needs_a_human(caller: str, fails: bool) -> None:
    m = model(caller, Fix(ci=None, fails=fails), unlisted=(EXTRA,))
    m.at(0, m.push, "A", RED)
    m.play()
    assert "needs-human" in m.labels and m.starts == 1


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_green_checks_of_a_workflow_that_starts_no_w5_end_a_fix_too(caller: str) -> None:
    m = model(caller, Fix(work=90), unlisted=(CI,))
    m.at(0, m.push, "A", {CI: (9, "failure"), EXTRA: (10, "success")})
    m.at(15, m.start_ci, "A", CI, 5, "success")
    m.play()
    # The comment about the stopped fix says how to get the review. W6 flags the PR if none comes.
    assert m.did("stopped") and m.did("not counted")
    assert "needs-human" not in m.labels and not m.did("review")


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("verdict", ["APPROVED", "CHANGES_REQUESTED"])
def test_a_late_event_for_an_older_commit_after_the_review(caller: str, verdict: str) -> None:
    m = model(caller, verdict=verdict)
    m.at(0, m.push, "A", {CI: (40, "success"), EXTRA: (1, "success")})
    m.at(5, m.push, "B", {CI: (6, "success"), EXTRA: (6, "success")})
    m.play()
    assert m.did("review") == ["review B"]


def drafted(caller: str, ci: dict[int, tuple[Any, ...]], *fixes: Fix, **options: Any) -> Model:
    m = model(caller, *fixes, **options)
    m.draft = True
    m.at(0, m.push, "A", ci)
    return m


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("verdict", ["APPROVED", "CHANGES_REQUESTED"])
def test_a_draft_with_green_ci_is_marked_ready(caller: str, verdict: str) -> None:
    """REC-138: CI does not run again, so nothing else starts the review."""
    m = drafted(caller, GREEN, verdict=verdict)
    m.at(500, m.mark_ready)
    m.play()
    assert m.log == ["0 push A", "500 ready", "501 scan A", "501 review A", "502 reads A"]


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("verdict", ["APPROVED", "CHANGES_REQUESTED"])
@pytest.mark.parametrize("needs", [False, True])
@pytest.mark.parametrize("minutes", [1, 2, 5, 9, 10, 11, 40])
def test_ci_also_runs_when_a_draft_is_marked_ready(
    caller: str, verdict: str, needs: bool, minutes: int
) -> None:
    """The review can end before that CI run. Without W4, no label says so."""
    m = drafted(caller, GREEN, verdict=verdict)
    m.at(500, lambda: m.mark_ready(minutes, needs=needs))
    m.play()
    assert m.did("reads") == ["reads A"]


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("minutes", [0, 20])
def test_a_draft_with_red_ci_is_marked_ready(caller: str, minutes: int) -> None:
    m = drafted(caller, RED, verdict="APPROVED")
    m.at(500, lambda: m.mark_ready(minutes, "failure"))
    m.play()
    assert m.did("fix A") and m.budget_used == 1
    assert m.did("reads") == [f"reads {m.head}"] and m.head != "A"
    assert "needs-human" not in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("ci", [GREEN, RED])
def test_a_draft_is_marked_ready_while_ci_is_running(
    caller: str, ci: dict[int, tuple[Any, ...]]
) -> None:
    m = drafted(caller, ci, verdict="APPROVED")
    m.at(5, m.mark_ready)
    m.play()
    assert m.did("reads") == [f"reads {m.head}"]
    assert m.starts == m.budget_used == (0 if ci == GREEN else 1)


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("verdict", ["APPROVED", "CHANGES_REQUESTED"])
@pytest.mark.parametrize("time", [12, 13, 16, 100])
def test_a_reviewed_pr_becomes_a_draft_and_ready_again(
    caller: str, verdict: str, time: int
) -> None:
    m = model(caller, verdict=verdict)
    m.at(0, m.push, "A", GREEN)
    for start in (time, time + 200):
        m.at(start, m.convert_to_draft)
        m.at(start + 1, m.mark_ready)
    m.play()
    # Not again for the same commit, whether the review has ended or not.
    assert m.did("reads") == ["reads A"]
    m.convert_to_draft()
    m.push("B", GREEN)
    m.at(m.now + 60, m.mark_ready)
    m.play()
    assert m.did("reads") == ["reads A", "reads B"]


@pytest.mark.parametrize("caller", [NEW, OLD])
# The review of a green B ends after the reset. Without W4, that is then the last word.
@pytest.mark.parametrize(
    ("w4", "ci"),
    [
        (False, RED),
        (True, RED),
        (True, GREEN),
        (True, {CI: (10, "success"), EXTRA: (30, "success")}),
    ],
)
@pytest.mark.parametrize("time", [105, 115])
def test_the_author_goes_back_to_the_approved_commit(
    caller: str, w4: bool, ci: dict[int, tuple[Any, ...]], time: int
) -> None:
    m = model(caller, verdict="APPROVED", w4=w4)
    m.at(0, m.push, "A", GREEN)
    m.at(100, m.push, "B", ci)
    m.at(time, m.push, "A", GREEN)
    for start in (200, 300):
        m.at(start, m.convert_to_draft)
        m.at(start + 1, m.mark_ready)
    m.play()
    # At 105, B's CI has not ended yet, so A still has the label. Without W4, there is none.
    lost_label = w4 and time == 115
    assert m.did("reads A") == ["reads A"] * (2 if lost_label else 1)
    assert ("ai-approved" in m.labels) is w4


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_the_author_goes_back_to_a_commit_with_requested_changes(caller: str) -> None:
    """They still have to be made. A second review would only say so again."""
    m = model(caller, verdict="CHANGES_REQUESTED")
    m.at(0, m.push, "A", GREEN)
    m.at(100, m.push, "B", RED)
    m.at(115, m.push, "A", GREEN)
    m.play()
    assert m.did("reads") == ["reads A"]


def test_a_draft_that_needs_a_human_is_marked_ready() -> None:
    m = drafted(NEW, GREEN)
    m.labels.append("needs-human")
    m.at(500, m.mark_ready)
    m.play()
    assert not m.did("review")


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_only_a_re_run_of_ci_asks_for_a_second_review(caller: str) -> None:
    m = model(caller, verdict="CHANGES_REQUESTED")
    m.at(0, m.push, "A", {CI: (10, "success"), EXTRA: (10, "success")})
    # A workflow with no required check ends after the review.
    m.at(11, lambda: m.start_ci("A", CI, 30, "success", key=31, needs=True))
    m.play()
    assert m.did("reads") == ["reads A"]
    m.start_ci("A", CI, 5, "success")
    m.play()
    assert m.did("reads") == ["reads A"] * 2


def test_no_run_waits_for_a_commit_whose_ci_starts_w5_anyway() -> None:
    """CI usually cancels its older run right after a push. That must not hold a runner."""
    m = model(NEW)
    m.at(0, m.push, "old", {CI: (6, "cancelled"), EXTRA: (6, "cancelled")})
    m.at(5, m.push, "A", {CI: (30, "success"), EXTRA: (30, "success")})
    m.play()
    assert m.did("review") == ["review A"]
    assert m.runner_minutes < 10


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_the_push_of_a_fix(caller: str) -> None:
    """REC-126: the new commit is scanned before its review, whether or not CI is faster."""
    fast = {CI: (2, "success"), EXTRA: (2, "success")}
    m = model(caller, Fix(ci=fast, linger=20))
    m.at(0, m.push, "A", RED)
    m.play()
    assert m.starts == 1 and m.budget_used == 1
    scan, review = m.did("scan fix2"), m.did("review")
    assert scan and review == ["review fix2"]
    assert m.log.index(next(e for e in m.log if "scan fix2" in e)) < m.log.index(
        next(e for e in m.log if "review" in e)
    )
    assert bool(m.did("fix ended")) is (caller == NEW)


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_two_fixes_that_do_not_help_use_up_the_budget(caller: str) -> None:
    m = model(caller, Fix(ci=RED), Fix(ci=RED), Fix())
    m.at(0, m.push, "A", RED)
    m.play()
    assert m.starts == 2 and m.did("budget used up") and "needs-human" in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize(
    ("time", "stage", "starts", "used"),
    [
        (5, "CI is running", 1, 1),
        (12, "early in the fix", 2, 1),
        (40, "just before the fix pushes", 2, 1),
        (43, "after the fix has pushed", 2, 2),
        (46, "in the minute in which the fix ends", 2, 2),
        (120, "after everything", 2, 2),
    ],
)
def test_a_person_pushes(caller: str, time: int, stage: str, starts: int, used: int) -> None:
    m = model(caller)
    m.at(0, m.push, "A", RED)
    m.at(time, m.push, "B", RED)
    if time == 120:
        m.at(119, m.labels.remove, "ai-review-requested")
    m.play()
    # The commit of the person gets a fix of its own, and nothing is pushed on top of it before.
    b = [sha for sha, _ in m.commits].index("B")
    assert m.did("fix B") == ["fix B"], stage
    assert m.commits[b + 1][1] == WORKER and len(m.commits) == b + 2
    assert m.starts == starts and m.budget_used == used
    assert m.did("review")[-1] == f"review {m.head}" and "needs-human" not in m.labels
    if stage in ("early in the fix", "just before the fix pushes"):
        assert m.did("stopped") and int(m.log[3].split()[0]) <= time + 1


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_a_push_ends_the_wait_for_the_older_commit(caller: str) -> None:
    m = model(caller, unlisted=(EXTRA,))
    m.at(0, m.push, "A", {CI: (5, "success"), EXTRA: (300, "success")})
    m.at(10, m.push, "B", {CI: (3, "success"), EXTRA: (3, "success")})
    m.play()
    assert m.did("review") == ["review B"]
    assert int(next(e for e in m.log if "review" in e).split()[0]) <= 15


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_a_person_cancels_the_run(caller: str) -> None:
    m = model(caller, unlisted=(EXTRA,))
    m.at(0, m.push, "A", RED)
    m.at(20, m.cancel)
    m.play()
    # No other run waits, so the PR rests, and the attempt is still there.
    assert m.starts == 1 and m.budget_used == 0 and "needs-human" not in m.labels
    m.at(m.now + 60, m.start_ci, "A", CI, 5, "failure")
    m.play()
    assert m.starts == 2 and m.budget_used == 1 and m.did("review")

    # A waiting run starts right away.
    m = model(NEW)
    m.at(0, m.push, "A", RED)
    m.at(20, m.cancel)
    assert m.play().did("fix A") == ["fix A"] * 2 and m.budget_used == 1


@pytest.mark.parametrize("minute", range(10, 60, 3))
def test_a_cancelled_run_asks_for_nothing(minute: int) -> None:
    m = model(NEW, Fix(linger=10), unlisted=(EXTRA,))
    m.at(0, m.push, "A", RED)
    m.at(minute, m.cancel)
    m.play()
    assert "needs-human" not in m.labels
    # Only the CI of a fix that had been pushed before asks for a review.
    assert not m.did("review") or m.did("push fix2")


def test_a_person_cancels_the_run_after_needs_human() -> None:
    m = model(NEW)
    m.at(0, m.push, "A", RED_THEN_EXTRA)
    m.at(24, m.labels.append, "needs-human")
    m.at(25, m.cancel)
    m.play()
    assert m.starts == 1


@pytest.mark.parametrize("after_push", [False, True])
def test_a_lost_runner_uses_up_the_attempt(after_push: bool) -> None:
    m = model(NEW, Fix(linger=20), unlisted=(EXTRA,))
    m.at(0, m.push, "A", RED)
    m.at(45 if after_push else 20, m.lose_runner)
    m.play()
    assert m.starts == 1 and m.budget_used == 1
    # REC-126: the scan of the next run covers the push.
    assert m.did("scan") == (["scan fix2"] if after_push else [])
    assert m.did("review") == (["review fix2"] if after_push else [])


@pytest.mark.parametrize("caller", [NEW, OLD])
@pytest.mark.parametrize("disturbance", ["rerun", "cancel", "push"])
def test_no_sequence_starts_more_than_twice_the_budget(caller: str, disturbance: str) -> None:
    m = model(caller, *(Fix(work=50, ci=RED) for _ in range(99)))
    m.at(0, m.push, "A", RED)
    for i in range(1, 60):
        if disturbance == "push":
            m.at(30 * i, m.push, f"P{i}", RED)
        else:
            m.at(30 * i, lambda: m.start_ci(m.head, CI, 1, "failure"))
        if disturbance == "cancel":
            m.at(30 * i + 20, m.cancel)
    m.play()
    assert m.starts <= 2 * CONFIG.limits.ci_fix_retries
    assert "needs-human" in m.labels


@pytest.mark.parametrize("caller", [NEW, OLD])
def test_random_sequences(caller: str) -> None:
    """The paid runs are bounded, and a PR that nobody has to look at gets its review.

    `Model.needs_human` checks that `needs-human` comes only while a check is red: either the
    budget is used up, or the worker failed or pushed nothing. Later events can still turn the
    checks green, so what counts is that moment and not the end. The step after a fix checks
    that a stopped one does not count.
    """
    for seed in range(RANDOM_SEQUENCES):
        rng = random.Random(seed)

        def ci(rng: random.Random = rng) -> dict[int, tuple[Any, ...]]:
            return {
                workflow: (
                    rng.randint(1, 30),
                    rng.choice(["success", "success", "failure"]),
                    rng.choice([0, 0, 1, 2, 5]),
                )
                for workflow in (CI, EXTRA)
            }

        fixes = [
            Fix(
                work=rng.randint(1, 90),
                ci=rng.choice([ci(), ci(), None]),
                linger=rng.randint(0, 30),
                fails=fails,
                when_stopped=rng.choice(["failure", "success"]),
                after=rng.randint(0, 5),
            )
            for fails in rng.choices([False, False, True], k=9)
        ]
        unlisted = rng.choice([(), (), (EXTRA,), (CI,)])
        verdict = rng.choice(["APPROVED", "CHANGES_REQUESTED"])
        m = model(caller, *fixes, unlisted=unlisted, verdict=verdict, w4=rng.random() < 0.5)
        m.at(0, m.push, "A", ci())
        cancelled = False
        for i in range(rng.randint(0, 8)):
            time = rng.randint(1, 300)
            kind = rng.choice(["push", "reset", "rerun", "rerun-old", "cancel", "draft"])
            if kind == "push":
                m.at(time, m.push, f"P{i}", ci())
            elif kind == "reset":
                again_ci = ci()

                def reset(m: Model = m, times: Any = again_ci) -> None:
                    if m.head != "A":
                        m.push("A", times)

                m.at(time, reset)
            elif kind == "cancel":
                m.at(time, m.cancel)
                cancelled = True
            elif kind == "draft":
                m.at(time, m.convert_to_draft)
                m.at(time + rng.randint(1, 30), m.mark_ready, rng.choice([0, 0, 5]))
            else:
                index = -1 if kind == "rerun" else 1
                minutes, conclusion = rng.randint(1, 30), rng.choice(["success", "failure"])
                again = (rng.choice([CI, EXTRA]), minutes, conclusion, rng.randint(0, 5))

                def rerun(m: Model = m, i: int = index, args: Any = again) -> None:
                    sha = m.commits[i][0]
                    if m.runs[sha][args[0]]["status"] == "completed":
                        m.start_ci(sha, *args)

                m.at(time, rerun)
        m.play()
        assert m.starts <= 2 * CONFIG.limits.ci_fix_retries, seed
        checks = m.checks(m.head)
        if not cancelled and "needs-human" not in m.labels:
            if checks["all_green"]:
                reviewed = f"review {m.head}" in m.did("review")
                if m.w4 and verdict == "APPROVED":
                    reviewed = "ai-approved" in m.labels
                assert reviewed or m.unlisted, (seed, m.log)
            else:
                # Only a check that ends after the wait, or without starting W5, stays red, or
                # one that was re-run after the approval.
                assert m.unlisted or "ai-approved" in m.labels, (seed, m.log)
