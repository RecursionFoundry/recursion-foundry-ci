"""Tests for the read-only CI and tracker discovery helpers (REC-100)."""

from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci.discovery import (
    CiDiscovery,
    TrackerState,
    discover_ci,
    discover_jira,
    discover_linear,
)
from recursion_foundry_ci.jira import JiraAPIError, JiraAuthError, UrllibJiraClient
from recursion_foundry_ci.linear import (
    LinearAPIError,
    UrllibLinearClient,
    _normalize_linear_comment,
)

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent


def _discover(tmp_path: Path, *workflows: str, **kwargs: Any) -> CiDiscovery:
    directory = tmp_path / ".github" / "workflows"
    directory.mkdir(parents=True, exist_ok=True)
    for index, text in enumerate(workflows):
        (directory / f"w{index}.yml").write_text(text, encoding="utf-8")
    return discover_ci(tmp_path, **kwargs)


def _names(result: CiDiscovery) -> list[str]:
    return [check.name for check in result.checks]


def _job(body: str, *, on: str = "on: pull_request") -> str:
    return f"name: CI\n{on}\njobs:\n  test:\n{body}"


# ---------------------------------------------------------------------------
# Workflow files
# ---------------------------------------------------------------------------


def test_this_repository() -> None:
    result = discover_ci(ROOT)
    assert result.workflow_names == ("CI",)
    # W1-W6 and the release workflow do not run on `pull_request`.
    assert {check.workflow_file for check in result.checks} == {"ci.yml"}
    assert _names(result) == ["Lint & Security Audit", "Guardrails", "Secret Scan"]
    (matrix,) = result.unresolved
    assert (matrix.workflow_file, matrix.job_id) == ("ci.yml", "tests")
    assert "matrix" in matrix.reason


@pytest.mark.parametrize(
    "path",
    [
        *sorted((ROOT / ".github/workflows").glob("*.yml")),
        *sorted((ROOT / "examples/caller-workflows").glob("*/*.yml")),
    ],
    ids=lambda path: f"{path.parent.name}/{path.name}",
)
def test_real_workflows_read_like_pyyaml(tmp_path: Path, path: Path) -> None:
    """Run every shipped workflow as if it were PR CI, and compare with a full YAML parser."""
    text = path.read_text(encoding="utf-8")
    parsed = yaml.load(text, Loader=yaml.BaseLoader)
    lines = text.split("\n")
    start = lines.index("on:")
    end = next(i for i in range(start + 1, len(lines)) if lines[i] and lines[i][0] not in " #")
    result = _discover(tmp_path, "\n".join([*lines[:start], "on: pull_request", *lines[end:]]))

    assert result.workflow_names == (parsed["name"],)
    expected = {
        job_id: job.get("name", job_id)
        for job_id, job in parsed["jobs"].items()
        if "uses" not in job
        and "matrix" not in job.get("strategy", {})
        and "${{" not in job.get("name", "")
    }
    assert {check.job_id: check.name for check in result.checks} == expected
    assert {item.job_id for item in result.unresolved} == set(parsed["jobs"]) - set(expected)


def test_names_come_from_name_or_job_id(tmp_path: Path) -> None:
    result = _discover(
        tmp_path,
        """\
---  # start
# comment
"name": 'It''s CI'   # comment
'on':
  pull_request:
jobs:
    build: # comment
        runs-on: ubuntu-latest
        steps:
        - run: |
            jobs:
              fake:
                name: Fake
    fake_name: &anchor
        steps:
          - name: Step name
            run: echo
        name: R&D C# tests # comment
    "quoted":
        name: "Unit: \\"fast\\" #1"
    script:
        if: >-
          always() &&
          name: not a key
        env: {name: Fake, "a": [b, c]}
        needs: [
          build,   # comment ]
        ]
        name: Script
""",
    )
    assert result.unresolved == ()
    assert result.workflow_names == ("It's CI",)
    assert _names(result) == ["build", "R&D C# tests", 'Unit: "fast" #1', "Script"]


@pytest.mark.parametrize(
    "on",
    [
        "on: pull_request",
        "on: [push, pull_request]",
        "on: [\n    push, # comment\n    'pull_request',\n  ]",
        "on:\n- push\n- pull_request # comment",
        "on:\n  - pull_request",
        "on:\n  push:\n    branches: [main]\n  pull_request: {}",
        "on:\n  pull_request:\n    branches: [main, 'release/**']",
        "on:\n  pull_request:\n    branches:\n    - '*'",
        "on:\n  pull_request:\n    types: [opened, synchronize, labeled]",
    ],
)
def test_triggers_that_cover_every_pr(tmp_path: Path, on: str) -> None:
    result = _discover(tmp_path, _job("    runs-on: x\n", on=on))
    assert (result.workflow_names, _names(result), result.unresolved) == (("CI",), ["test"], ())


@pytest.mark.parametrize(
    ("on", "reason"),
    [
        ("on:\n  pull_request:\n    paths: ['src/**']", "`paths` filter"),
        ("on:\n  pull_request:\n    paths-ignore: [docs]", "`paths-ignore` filter"),
        ("on:\n  pull_request:\n    branches: [develop]", "`branches` filter"),
        ("on:\n  pull_request:\n    branches: ['**', '!main']", "`branches` filter"),
        ("on:\n  pull_request:\n    branches-ignore: [main]", "`branches-ignore` filter"),
        ("on:\n  pull_request:\n    types: [labeled]", "`types` filter"),
        ("on:\n  pull_request:\n    types: [opened]", "`types` filter"),
        ("on:\n  pull_request:\n    types: [synchronize]", "`types` filter"),
        ("on: push", "runs on `push`"),
        ("on: [push, pull_request_target]", "runs on `push`"),
        ("on:\n  push:\n    paths: [src]", "runs on `push`"),
        ("on:\n  push:\n    branches-ignore: [main]", "runs on `push`"),
        ("on:\n  push:\n    branches-ignore: [x]\n    tags: [v1]", "runs on `push`"),
        ("on:\n  push:\n    branches: [main, 'agent/**']", "runs on `push`"),
        ("on:\n  push:\n    branches: ['release-[0-9]']", "runs on `push`"),
        ("on: *events", "unsupported YAML"),
        ("on: {pull_request: {branches: [main]}}", "unsupported YAML"),
        ("on: [pull_request", "unsupported YAML"),
        ("on: [[pull_request]]", "unsupported YAML"),
        ("on: pull_request\non: push", "duplicate YAML key"),
        ("on: pull_request\n\tname: x", "unsupported YAML"),
        ("# no trigger", "`on` or `jobs` is missing"),
    ],
)
def test_workflows_not_known_to_run_on_every_pr(tmp_path: Path, on: str, reason: str) -> None:
    result = _discover(tmp_path, _job("    runs-on: x\n", on=on))
    assert (result.workflow_names, result.checks) == ((), ())
    (item,) = result.unresolved
    assert (item.workflow_file, item.job_id) == ("w0.yml", "")
    assert reason in item.reason


@pytest.mark.parametrize(
    "on",
    [
        "on: workflow_call",
        "on: [pull_request_target, schedule]",
        "on:\n  push:\n    branches: [main]",
        "on:\n  push:\n    branches: [main, develop]\n    tags: ['v*']",
        "on:\n  push:\n    tags:\n      - v*",
    ],
)
def test_workflows_that_are_not_pr_ci_are_ignored(tmp_path: Path, on: str) -> None:
    assert _discover(tmp_path, _job("    runs-on: x\n", on=on)) == CiDiscovery((), (), ())


def test_branches_filter_uses_the_default_branch(tmp_path: Path) -> None:
    workflow = _job("    runs-on: x\n", on="on:\n  pull_request:\n    branches: [trunk]")
    assert _names(_discover(tmp_path, workflow, default_branch="trunk")) == ["test"]
    # `*` does not match a slash.
    workflow = workflow.replace("trunk", "'*'")
    assert _names(_discover(tmp_path, workflow, default_branch="release/1")) == []


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("    strategy:\n      matrix:\n        os: [a, b]\n", "matrix"),
        ("    name: Tests\n    strategy:\n      matrix: ${{ fromJSON(x) }}\n", "matrix"),
        ("    strategy: {matrix: {os: [a]}}\n", "unsupported YAML"),
        ("    name: Test ${{ github.ref }}\n", "expression"),
        ("    uses: ./.github/workflows/x.yml\n", "caller / callee"),
        ("    name: >-\n      Folded\n", "several lines"),
        ("    name: Two\n      lines\n", "several lines"),
        ('    name: "Two\n      lines"\n', "unsupported YAML"),
        ("    name: *alias\n", "unsupported YAML"),
        ("    name: !!str x\n", "unsupported YAML"),
        ("    name: 3.10\n", "unsupported YAML"),
        ("    name: true\n", "unsupported YAML"),
        ("    name:\n", "unsupported YAML"),
        ('    name: ""\n', "empty"),
        ('    name: "\\x41"\n', "unsupported YAML"),
        ("    name: a: b\n", "unsupported YAML"),
        ("    <<: *defaults\n    name: x\n", "unsupported YAML"),
        ("    name: a\n    name: b\n", "duplicate YAML key"),
        # Read line by line, the second line would look like the job's name.
        ("    env: {A: 1,\n    name: Fake\n    }\n", "unsupported YAML"),
        ("    env: {A: 1,\n    name: Fake}\n", "unsupported YAML"),
        ('    if: "a\n    name: Fake"\n', "unsupported YAML"),
    ],
)
def test_job_names_that_are_not_guessed(tmp_path: Path, body: str, reason: str) -> None:
    result = _discover(tmp_path, _job(body + "  other:\n    runs-on: x\n"))
    # The other jobs of the workflow are still found.
    assert _names(result) == ["other"]
    (item,) = result.unresolved
    assert item.job_id == "test"
    assert reason in item.reason


def test_unnamed_workflow_still_yields_checks(tmp_path: Path) -> None:
    result = _discover(tmp_path, _job("    runs-on: x\n").removeprefix("name: CI\n"))
    assert result.workflow_names == ()
    assert _names(result) == ["test"]
    assert "no `name`" in result.unresolved[0].reason


def test_checks_with_the_same_name_are_not_offered(tmp_path: Path) -> None:
    workflow = _job("    name: Build\n  lint:\n    runs-on: x\n")
    result = _discover(tmp_path, workflow, _job("    name: Build\n"))
    assert result.workflow_names == ("CI",)
    assert _names(result) == ["lint"]
    assert [(item.workflow_file, item.job_id) for item in result.unresolved] == [
        ("w0.yml", "test"),
        ("w1.yml", "test"),
    ]
    assert result.unresolved[0].reason == (
        "2 jobs can report a check named 'Build': w0.yml, w1.yml"
    )


@pytest.mark.parametrize(
    ("on", "shared"),
    [
        ("on:\n  pull_request:\n    paths: [docs]", True),
        ("on:\n  pull_request:\n    types: [labeled]", True),
        # Not readable, so it may run on PRs.
        ("on: {pull_request: {branches: [main]}}", True),
        ("on: pull_request_target", True),
        ("on:\n  pull_request_review:\n    types: [submitted]", True),
        ("on: push", True),
        ("on:\n  push:\n    branches: ['**']", True),
        ("on:\n  push:\n    branches-ignore: [main]", True),
        ("on:\n  push:\n    branches: [main]", False),
        ("on:\n  push:\n    tags: ['v*']", False),
        ("on:\n  push:\n    tags-ignore: ['v*']", False),
        ("on: deployment", True),
        ("on: deployment_status", True),
        ("on: create", True),
        ("on: registry_package", True),
        ("on: [schedule, workflow_dispatch, workflow_run, merge_group, release]", False),
    ],
)
@pytest.mark.parametrize(
    "other_job",
    [
        "  test:\n    runs-on: x\n",
        "  other:\n    name: test\n",
        # These report their plain name when they are skipped.
        "  test:\n    strategy:\n      matrix:\n        os: [a]\n",
        "  test:\n    uses: ./.github/workflows/x.yml\n",
    ],
)
def test_names_shared_with_workflows_that_are_not_ci(
    tmp_path: Path, on: str, shared: bool, other_job: str
) -> None:
    ci = _job("    runs-on: x\n  lint:\n    runs-on: x\n")
    # The second job's name cannot be read, which must not hide the first one.
    other = f"name: Other\n{on}\njobs:\n  bad:\n    name: ${{{{ x }}}}\n{other_job}"
    result = _discover(tmp_path, ci, other)
    assert _names(result) == (["lint"] if shared else ["test", "lint"])
    assert result.workflow_names == ("CI",)
    reasons = [item.reason for item in result.unresolved if item.workflow_file == "w0.yml"]
    assert reasons == (["2 jobs can report a check named 'test': w0.yml, w1.yml"] if shared else [])


PUSH_AND_PR = "on: [push, pull_request]"


@pytest.mark.parametrize(
    ("on", "condition", "offered"),
    [
        (PUSH_AND_PR, "github.event_name == 'push'", False),
        (PUSH_AND_PR, "${{ github.event.pull_request.draft == false }}", False),
        (PUSH_AND_PR, "always() && startsWith(github.ref_name, 'x')", False),
        (PUSH_AND_PR, "github.head_ref == ''", False),
        (PUSH_AND_PR, "github.base_ref == 'main'", False),
        (PUSH_AND_PR, "GitHub.Event_Name == 'push'", False),
        (PUSH_AND_PR, "github['event_name'] == 'push'", False),
        (PUSH_AND_PR, "'github[ ''ref'' ] == null'", False),
        (PUSH_AND_PR, ">-\n      always() &&\n      github.event_name == 'push'", False),
        (PUSH_AND_PR, "*condition", False),
        (PUSH_AND_PR, "github.repository == 'a/b'", True),
        (PUSH_AND_PR, "always()", True),
        # Any other event that reports on PRs has the same effect.
        ("on: [pull_request, pull_request_target]", "github.event_name == 'x'", False),
        ("on:\n  push:\n    branches: ['**']\n  pull_request:", "github.ref == 'x'", False),
        # Whether this `push` runs on PR branches cannot be read.
        ("on:\n  push: {branches: [main]}\n  pull_request:", "github.ref == 'x'", False),
        # These run only once per PR commit.
        ("on: pull_request", "github.event_name == 'x'", True),
        ("on: [pull_request, schedule, merge_group]", "github.event_name == 'x'", True),
        ("on:\n  push:\n    branches: [main]\n  pull_request:", "github.ref == 'x'", True),
        ("on:\n  push:\n    tags: ['v*']\n  pull_request:", "github.ref == 'x'", True),
    ],
)
def test_jobs_that_one_of_two_runs_can_skip(
    tmp_path: Path, on: str, condition: str, offered: bool
) -> None:
    result = _discover(tmp_path, _job(f"    if: {condition}\n  lint:\n    x: y\n", on=on))
    assert result.workflow_names == ("CI",)
    assert _names(result) == (["test", "lint"] if offered else ["lint"])
    reasons = [(item.job_id, "may skip one" in item.reason) for item in result.unresolved]
    assert reasons == ([] if offered else [("test", True)])


@pytest.mark.parametrize("char", ["\u00a0", "\x85", "\u2028", "\x0b", "\x0c", "\u3000"])
def test_unusual_whitespace_is_not_interpreted(tmp_path: Path, char: str) -> None:
    result = _discover(tmp_path, _job(f"    name: a{char}b\n  lint:\n    x: y\n"))
    assert (result.workflow_names, result.checks) == ((), ())
    (item,) = result.unresolved
    assert (item.job_id, "whitespace" in item.reason) == ("", True)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("    runs-on: x\n", False),
        ("    needs: lint\n", True),
        ("    needs: lint\n    if: always()\n", False),
        ("    needs: lint\n    if: ${{ always() }}\n", False),
        ("    if: github.event_name == 'push'\n", True),
        ("    if: always()\n      && github.event_name == 'push'\n", True),
    ],
)
def test_checks_that_a_skipped_job_can_turn_green(
    tmp_path: Path, body: str, expected: bool
) -> None:
    (check,) = _discover(tmp_path, _job(body)).checks
    assert check.may_be_skipped is expected


def test_files_that_are_not_workflows(tmp_path: Path) -> None:
    assert discover_ci(tmp_path) == CiDiscovery((), (), ())
    directory = tmp_path / ".github" / "workflows"
    (directory / "nested.yml").mkdir(parents=True)
    (directory / "README.md").write_text("on: pull_request", encoding="utf-8")
    (directory / "bom.yaml").write_bytes(b"\xef\xbb\xbf" + _job("    x: y\n").encode())
    (directory / "crlf.yml").write_bytes(_job("    name: Win\n").replace("\n", "\r\n").encode())
    (directory / "latin.yml").write_bytes(b"name: \xe9")
    result = discover_ci(tmp_path)
    assert _names(result) == ["test", "Win"]
    assert [item.workflow_file for item in result.unresolved] == ["latin.yml"]


# ---------------------------------------------------------------------------
# Trackers
# ---------------------------------------------------------------------------

USER_ID = "00000000-0000-4000-8000-000000000001"
SECRET = "lin_api_secret"


class _Response(io.BytesIO):
    status = 200


def _fake_linear(
    monkeypatch: pytest.MonkeyPatch, viewer: Any, states: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    monkeypatch.setenv("LINEAR_API_KEY", SECRET)
    monkeypatch.delenv("LINEAR_API_URL", raising=False)
    calls: list[dict[str, Any]] = []

    def fake_open(self: UrllibLinearClient, req: Any) -> _Response:
        payload = json.loads(req.data)
        calls.append(payload)
        # Like the real API, answer only with the fields the query asks for.
        requested = set(re.findall(r"^\s*(\w+)$", payload["query"], re.MULTILINE))

        def select(node: Any) -> Any:
            return node and {key: value for key, value in node.items() if key in requested}

        if "viewer" in payload["query"]:
            data: dict[str, Any] = {"viewer": select(viewer)}
        else:
            nodes = [select(state) for state in states]
            data = {"workflowStates": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}
        return _Response(json.dumps({"data": data}).encode())

    monkeypatch.setattr(UrllibLinearClient, "_open", fake_open)
    return calls


LINEAR_STATES = [
    {"id": "1", "name": "Todo", "type": "unstarted"},
    {"id": "2", "name": "In Progress", "type": "started"},
]


@pytest.mark.parametrize("app", [False, True])
def test_discover_linear(monkeypatch: pytest.MonkeyPatch, app: bool) -> None:
    viewer = {"id": USER_ID, "name": "Worker", "email": "worker@example.com", "app": app}
    calls = _fake_linear(monkeypatch, viewer, LINEAR_STATES)
    result = discover_linear(team_key="REC")

    assert result.account_id == USER_ID
    assert result.states == (
        TrackerState("Todo", "unstarted"),
        TrackerState("In Progress", "started"),
    )
    # The value must match the author that the marker check sees on the worker's comments.
    comment = {"botActor": {"name": "Worker"}, "user": None} if app else {"user": viewer}
    assert result.worker_author == _normalize_linear_comment(comment)["user"]["login"]
    assert result.worker_author == ("Worker" if app else "worker@example.com")

    assert calls[1]["variables"]["filter"] == {"team": {"key": {"eq": "REC"}}}
    assert not any("mutation" in call["query"] for call in calls)


@pytest.mark.parametrize(
    ("viewer", "states"),
    [
        (None, LINEAR_STATES),
        ({"id": "", "email": "a@example.com"}, LINEAR_STATES),
        ({"id": USER_ID, "name": "", "app": True}, LINEAR_STATES),
        # An unknown team key yields no states and no error.
        ({"id": USER_ID}, []),
        ({"id": USER_ID}, [{"id": "1", "name": "Todo"}]),
    ],
)
def test_discover_linear_fails_closed(
    monkeypatch: pytest.MonkeyPatch, viewer: Any, states: list[dict[str, Any]]
) -> None:
    _fake_linear(monkeypatch, viewer, states)
    with pytest.raises(LinearAPIError) as excinfo:
        discover_linear(team_key="REC")
    assert SECRET not in str(excinfo.value)


def _fake_jira(monkeypatch: pytest.MonkeyPatch, statuses: Any, *, myself: int = 200) -> list[str]:
    monkeypatch.setenv("JIRA_EMAIL", "worker@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", SECRET)
    calls: list[str] = []

    def fake_open(self: UrllibJiraClient, req: Any) -> _Response:
        calls.append(f"{req.get_method()} {req.full_url}")
        if not req.full_url.endswith("/myself"):
            return _Response(json.dumps(statuses).encode())
        if myself != 200:
            raise urllib.error.HTTPError(req.full_url, myself, "no", {}, io.BytesIO(b""))  # type: ignore[arg-type]
        return _Response(b'{"accountId": "712020:abc"}')

    monkeypatch.setattr(UrllibJiraClient, "_open", fake_open)
    return calls


def _status(name: str, category: str) -> dict[str, Any]:
    return {"name": name, "statusCategory": {"key": category}}


def _discover_jira() -> Any:
    return discover_jira(base_url="https://jira.example.com", project_key="PROJ")


def test_discover_jira(monkeypatch: pytest.MonkeyPatch) -> None:
    todo, doing = _status("To Do", "new"), _status("In Progress", "indeterminate")
    calls = _fake_jira(monkeypatch, [{"statuses": [todo, doing]}, {"statuses": [todo]}])
    result = _discover_jira()
    assert result.account_id == result.worker_author == "712020:abc"
    # Issue types share statuses, so each is listed once.
    assert result.states == (
        TrackerState("To Do", "new"),
        TrackerState("In Progress", "indeterminate"),
    )
    assert calls == [
        "GET https://jira.example.com/rest/api/3/myself",
        "GET https://jira.example.com/rest/api/3/project/PROJ/statuses",
    ]


def test_discover_jira_stops_on_a_rejected_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_jira(monkeypatch, [], myself=401)
    with pytest.raises(JiraAuthError) as excinfo:
        _discover_jira()
    assert len(calls) == 1
    encoded = base64.b64encode(f"worker@example.com:{SECRET}".encode()).decode()
    assert SECRET not in str(excinfo.value) and encoded not in str(excinfo.value)


@pytest.mark.parametrize(
    "statuses",
    [
        {},
        [],
        ["x"],
        [{"statuses": None}],
        [{"statuses": [{"name": "To Do"}]}],
        [{"statuses": [_status("", "new")]}],
    ],
)
def test_discover_jira_fails_closed(monkeypatch: pytest.MonkeyPatch, statuses: Any) -> None:
    _fake_jira(monkeypatch, statuses)
    with pytest.raises(JiraAPIError):
        _discover_jira()
