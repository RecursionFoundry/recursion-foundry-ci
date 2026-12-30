"""Tests for `rf-ci init` (REC-104). Offline: `gh`, the release tag and the trackers are fakes."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci import __version__, init
from recursion_foundry_ci.cli import run_cli
from recursion_foundry_ci.config import LabelsConfig, load_config
from recursion_foundry_ci.discovery import TrackerDiscovery, TrackerState
from recursion_foundry_ci.init import InitError, Options, find_release
from recursion_foundry_ci.linear import LinearAPIError
from tests import test_workflows_and_prompts as structure

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples" / "caller-workflows"
BUNDLED = ROOT / "src" / "recursion_foundry_ci" / "caller_templates"
CONFIG = ".agentic-ci.toml"
WORKFLOWS = ".github/workflows"
CI = "name: CI\non: pull_request\njobs:\n  test:\n    name: Tests\n    runs-on: ubuntu-latest\n"

REVIEWER = ["--reviewer-login", "acme-reviewer[bot]"]
WORKER = ["--worker-login", "acme-worker[bot]"]
LINEAR = ["--linear-team", "REC", "--worker-account", "u-1", "--state-ready", "Todo"]
JIRA = ["--jira-url", "https://acme.atlassian.net/", "--jira-project", "PROJ"]
JIRA += ["--worker-account", "712020:abc", "--state-ready", "To Do"]
# Complete answers for every mode and tracker.
SET_UPS = {
    "review-only": REVIEWER,
    "standalone-review": ["--mode", "standalone-review", *REVIEWER, *WORKER],
    "full-github": ["--mode", "full", *REVIEWER, *WORKER],
    "full-linear": ["--mode", "full", "--tracker", "linear", *REVIEWER, *WORKER, *LINEAR]
    + ["--hitl", "slack"],
    "full-jira": ["--mode", "full", "--tracker", "jira", *REVIEWER, *WORKER, *JIRA]
    + ["--hitl", "webhook"],
}


class FakeGitHub:
    """Stands in for `gh`. Fails on everything that is not a known read."""

    def __init__(self) -> None:
        self.repo: dict[str, Any] = {
            "full_name": "acme/widgets",
            "default_branch": "main",
            "private": False,
            "owner": {"login": "acme", "type": "Organization"},
            "permissions": {"admin": True},
        }
        self.disabled: list[str] = []
        self.variables: list[str] = []
        self.secrets: list[str] = []
        self.labels: list[str] = []
        self.error = ""

    def __call__(self, args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
        if self.error:
            return subprocess.CompletedProcess(args, 1, "", self.error)
        out: Any
        if args[:2] == ["api", "repos/acme/widgets"]:
            out = json.dumps(self.repo)
        elif args[:2] == ["api", "repos/acme/widgets/actions/workflows"]:
            assert "--paginate" in args
            out = "".join(f"{WORKFLOWS}/{name}\n" for name in self.disabled)
        elif args[:2] == ["api", "repos/acme/widgets/labels?per_page=100"]:
            assert "--paginate" in args
            out = "".join(f"{name}\n" for name in self.labels)
        elif args[1].startswith("repos/acme/widgets/actions/organization-"):
            out = ""
        elif args[0] == "api" and args[1].startswith(("apps/", "repos/acme/widgets/actions/var")):
            return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
        elif args[:2] in (["variable", "list"], ["secret", "list"]):
            names = self.variables if args[0] == "variable" else self.secrets
            out = json.dumps([{"name": name} for name in names])
        else:
            raise AssertionError(f"unexpected gh call: {args}")
        assert not stdin and not {"-X", "--method", "-f", "-F", "--input"} & set(args)
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(init, "run_gh", fake)
    for name in ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)

    # From the version bump until the templates pin the new release, every plan looks it up.
    monkeypatch.setattr(init, "_look_up_tag", lambda tag: "c" * 40)
    return fake


def _no_look_up(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(tag: str) -> str:
        raise InitError(f"Could not look up {tag}.")

    monkeypatch.setattr(init, "_look_up_tag", fail)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "widgets"
    (root / WORKFLOWS).mkdir(parents=True)
    (root / WORKFLOWS / "ci.yml").write_text(CI, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    monkeypatch.chdir(root)
    return root


def _git(root: Path, *args: str) -> None:
    config = ["user.name=t", "user.email=t@example.com", "commit.gpgsign=false"]
    options = [part for value in config for part in ("-c", value)]
    subprocess.run(["git", *options, *args], cwd=root, check=True, capture_output=True)


def _run(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["init", *args], stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _plan(*args: str, code: int = 0) -> dict[str, Any]:
    """Run with `--dry-run --json`. Its stdout must be JSON and nothing else."""
    got, out, err = _run("--dry-run", "--json", *args)
    assert (got, err) == (code, ""), out
    return json.loads(out)


def _error(*args: str) -> str:
    """The error message, which must be the same in both formats."""
    code, out, err = _run(*args)
    assert (code, out) == (1, "")
    assert _plan(*args, code=1) == {"schema": 1, "status": "error", "error": err[7:-1]}
    return err


def _open(plan: dict[str, Any]) -> list[str]:
    return [question["option"] for question in plan["questions"]]


def _tree(root: Path) -> dict[str, Any]:
    """Everything below `root` except `.git`: links, folders, and files with their content."""
    paths = (path for path in root.rglob("*") if ".git" not in path.relative_to(root).parts)
    return {
        str(path.relative_to(root)): os.readlink(path)
        if path.is_symlink()
        else path.read_bytes()
        if path.is_file()
        else None
        for path in paths
    }


# ---------------------------------------------------------------------------
# Templates and the pin
# ---------------------------------------------------------------------------


def test_bundled_templates_are_the_examples() -> None:
    def files(folder: Path) -> dict[str, bytes]:
        return {str(p.relative_to(folder)): p.read_bytes() for p in folder.glob("*/*")}

    assert files(BUNDLED) == files(EXAMPLES), (
        "Edit examples/caller-workflows/, then copy its folders to "
        "src/recursion_foundry_ci/caller_templates/"
    )
    assert {path.name for path in BUNDLED.iterdir()} == set(init.MODES)


def _template_with_pin(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    templates = init._templates
    monkeypatch.setattr(
        init,
        "_templates",
        lambda mode: {k: re.sub(r"# v\S+", f"# v{version}", v) for k, v in templates(mode).items()},
    )


def test_released_version_pins_its_own_tag(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The templates of a release pin the one before it, which may not accept them."""
    _template_with_pin(monkeypatch, "0.0.1")
    asked: list[str] = []
    monkeypatch.setattr(init, "_look_up_tag", lambda tag: asked.append(tag) or "a" * 40)
    plan = _plan(*SET_UPS["full-linear"])
    assert set(asked) == {f"v{__version__}"}
    assert plan["release"] == {"version": __version__, "commit": "a" * 40}
    callers = [file["content"] for file in plan["files"] if file["path"] != CONFIG]
    assert len(callers) == 7
    for content in callers:
        # Both pins, and no other commit is left.
        assert re.findall(r"\b[0-9a-f]{40}\b", content) == ["a" * 40] * 2
        assert f"@{'a' * 40} # v{__version__}\n" in content
        assert f"control-plane-ref: {'a' * 40} #" in content
    assert not any("development version" in note for note in plan["notes"])


def test_development_version_pins_the_last_release_and_says_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _template_with_pin(monkeypatch, __version__)
    _no_look_up(monkeypatch)
    plan = _plan(*REVIEWER)
    assert plan["release"]["commit"] in (EXAMPLES / "full" / "pr-approved.yml").read_text()
    assert any("development version" in note for note in plan["notes"])


def test_pin_without_a_look_up(monkeypatch: pytest.MonkeyPatch) -> None:
    _template_with_pin(monkeypatch, "0.0.1")
    _no_look_up(monkeypatch)
    with pytest.raises(InitError, match="--pin"):
        find_release()
    assert find_release("b" * 40).commit == "b" * 40
    for bad in ("main", "b" * 39, f"v{__version__}", "B" * 40):
        with pytest.raises(InitError, match="full commit SHA"):
            find_release(bad)
    # Another commit may not fit this engine, so it is refused where that is known.
    monkeypatch.setattr(init, "_look_up_tag", lambda tag: "a" * 40)
    with pytest.raises(InitError, match="must be the commit of"):
        find_release("b" * 40)


def test_tags_are_peeled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q")
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "one")
    _git(upstream, "-c", "tag.gpgSign=false", "tag", "-a", "v1.0.0", "-m", "annotated")
    _git(upstream, "-c", "tag.gpgSign=false", "tag", "v1.0.1")
    _git(upstream, "branch", "v1.0.2")
    monkeypatch.setattr(init, "UPSTREAM_URL", str(upstream))
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=upstream, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert init._look_up_tag("v1.0.0") == init._look_up_tag("v1.0.1") == head
    with pytest.raises(InitError, match="no release v1.0.2"):
        init._look_up_tag("v1.0.2")
    monkeypatch.setattr(init, "UPSTREAM_URL", str(tmp_path / "missing"))
    with pytest.raises(InitError, match="Could not look up v1.0.0"):
        init._look_up_tag("v1.0.0")


# ---------------------------------------------------------------------------
# Every set-up
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", SET_UPS)
def test_every_set_up(name: str, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _tree(repo)
    plan = _plan(*SET_UPS[name])
    assert plan["status"] == "ready"
    code, out, _ = _run("--dry-run", *SET_UPS[name])
    assert code == 0 and "uvx --from" in out.splitlines()[-2]
    assert _tree(repo) == before, "--dry-run changed files"

    code, out, _ = _run("--json", *SET_UPS[name])
    paths = [file["path"] for file in plan["files"]]
    assert (code, json.loads(out)["written"]) == (0, paths)
    after = _tree(repo)
    assert {path: after[path].decode() for path in after.keys() - before.keys()} == {
        file["path"]: file["content"] for file in plan["files"]
    }

    # The config: valid for `validate-config`, which also checks labels and chat.
    out_io, err_io = io.StringIO(), io.StringIO()
    assert run_cli(["validate-config"], stdout=out_io, stderr=err_io) == 0, err_io.getvalue()
    config = load_config(repo / CONFIG)
    assert config.checks.required == ("Tests",)
    assert config.bots.reviewer_login == "acme-reviewer[bot]"
    assert config.tracker.backend == plan["tracker"]
    if plan["mode"] != "review-only":
        assert config.bots.worker_login == "acme-worker[bot]"
    if name == "full-linear":
        linear = config.linear
        assert (linear.team_key, linear.worker_author_name) == ("REC", "u-1")
        assert (linear.state_ready, config.hitl.backend) == ("Todo", "slack")
    if name == "full-jira":
        assert 'base_url = "https://acme.atlassian.net"\n' in (repo / CONFIG).read_text()
        assert (config.jira.project_key, config.jira.worker_author_id) == ("PROJ", "712020:abc")
        assert (config.jira.state_ready, config.labels.ready_for_work) == (
            "To Do",
            "ready-for-work",
        )

    # The callers: the same checks as for the examples.
    poller = name in ("full-linear", "full-jira")
    names = [Path(path).name for path in paths[1:]]
    expected = set(structure.TEMPLATE_SETS[plan["mode"]])
    assert set(names) == (expected if poller else expected - {"tracker-intake-poll.yml"})
    generated = repo.parent / "generated"
    (generated / plan["mode"]).mkdir(parents=True)
    for file in names:
        (generated / plan["mode"] / file).write_bytes(after[f"{WORKFLOWS}/{file}"])
    monkeypatch.setattr(structure, "EXAMPLES_CALLER_DIR", generated)
    monkeypatch.setattr(structure, "TEMPLATE_SETS", {plan["mode"]: names})
    monkeypatch.setattr(structure, "REPO_ROOT", repo.parent)
    structure.test_consumer_caller_templates_pin_upstream_reusable_workflows()
    structure.test_consumer_caller_templates_mirror_dogfood_caller_contracts()
    for file in names:
        structure.test_callers_grant_every_permission_their_reusable_workflow_requests(file)

    # A second run has nothing to do.
    again = json.loads(_run("--json", *SET_UPS[name])[1])
    assert again["written"] == []
    assert {file["action"] for file in again["files"]} == {"unchanged"}
    assert _tree(repo) == after


@pytest.mark.parametrize("name", SET_UPS)
def test_steps_on_github(name: str, repo: Path) -> None:
    """The names in the plan are those that the workflows use."""
    plan = _plan(*SET_UPS[name])
    used = set()
    for file in plan["files"][1:]:
        reusable = f"reusable-{Path(file['path']).name}"
        text = file["content"] + (ROOT / WORKFLOWS / reusable).read_text(encoding="utf-8")
        used |= set(re.findall(r"\b(?:vars|secrets)\.[A-Z_]+", text))
    names = {f"vars.{v['name']}" for v in plan["variables"]}
    names |= {f"secrets.{s['name']}" for s in plan["secrets"]}
    assert names <= used
    needed = {"secrets.REVIEWER_APP_PRIVATE_KEY", "vars.REVIEWER_APP_CLIENT_ID"}
    needed |= {"secrets.LLM_API_KEY", "vars.LLM_BASE_URL", "vars.REVIEWER_MODEL"}
    has_worker = name != "review-only"
    assert needed <= names
    assert has_worker == ("secrets.WORKER_APP_PRIVATE_KEY" in names)
    assert (name == "full-linear") == ("secrets.LINEAR_API_KEY" in names)
    assert (name == "full-jira") == ({"secrets.JIRA_EMAIL", "secrets.JIRA_API_TOKEN"} <= names)
    assert (name == "full-linear") == ("secrets.SLACK_BOT_TOKEN" in names)

    apps = {app["role"]: app for app in plan["apps"]}
    assert set(apps) == ({"reviewer", "worker"} if has_worker else {"reviewer"})
    if has_worker:
        poller = name in ("full-linear", "full-jira")
        assert apps["worker"]["permissions"]["actions"] == ("write" if poller else "read")

    defaults = LabelsConfig()
    labels = {(label["where"], label["name"]) for label in plan["labels"]}
    on_github = set(defaults.loop_labels) | ({defaults.workflow_changes} if has_worker else set())
    on_github |= {defaults.ready_for_work} if name == "full-github" else set()
    assert {label for where, label in labels if where == "github"} == on_github
    if name == "full-jira":
        assert ("jira", "ready-for-work") in labels
        assert not any(" " in label for where, label in labels if where == "jira")
    if name == "full-linear":
        assert ("linear", "Ready for work") in labels


@pytest.mark.parametrize("name", SET_UPS)
def test_the_last_step_starts_the_loop(name: str, repo: Path) -> None:
    """By default, nothing happens to a PR or an issue without its label."""
    plan = _plan(*SET_UPS[name])
    ready = {"full-github": "Ready for work", "full-linear": "Ready for work"}
    ready["full-jira"] = "ready-for-work"
    expected = {"ai-pr"} | ({ready[name]} if name in ready else set())
    if name != "review-only":
        # There, `ai-pr` alone starts nothing before the next CI run.
        expected.add("ai-review-requested")
    assert set(re.findall("`(.+?)`", plan["after_merge"])) == expected
    assert expected <= {label["name"] for label in plan["labels"]}
    # With a worker, a review of a PR with failed checks would only be put off.
    assert ("checks have failed" in plan["after_merge"]) == (name != "review-only")
    # The poller skips an issue that is in progress.
    has_poller = name in ("full-linear", "full-jira")
    assert ("that is not started" in plan["after_merge"]) == has_poller
    assert ("run issue-to-pr.yml by hand" in plan["after_merge"]) == has_poller
    # With W5, that also starts the review. In review-only, `ai-pr` alone does.
    assert ("or when a draft is marked ready" in plan["after_merge"]) == (name != "review-only")
    code, out, _ = _run(*SET_UPS[name])
    assert code == 0
    last_step = out[out.index("After the files are merged") :].splitlines()[0]
    assert all(f"`{label}`" in last_step for label in expected)


def test_labels_are_those_of_the_readme() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pattern = r'^gh label create "(.+?)"\s+--force --color (\w+) --description "(.+)"$'
    documented = {(name, color, text) for name, color, text in re.findall(pattern, readme, re.M)}
    defaults = LabelsConfig()
    assert documented == {
        (getattr(defaults, field), color, text) for field, (color, text) in init._LABELS.items()
    }


def test_json_format(repo: Path) -> None:
    """The format that programs can rely on. After an incompatible change, raise `schema`."""
    plan = _plan(*SET_UPS["full-linear"])
    assert plan["schema"] == 1
    assert list(plan) == [
        "schema",
        "status",
        "questions",
        "next_command",
        "applied",
        "written",
        "repository",
        "directory",
        "default_branch",
        "mode",
        "tracker",
        "release",
        "files",
        "checks",
        "ci_workflows",
        "tracker_states",
        "apps",
        "labels",
        "variables",
        "secrets",
        "repository_settings",
        "after_merge",
        "left",
        "notes",
    ]
    assert plan["directory"] == str(repo.resolve())
    assert set(plan["files"][0]) == {"path", "action", "content"}
    assert plan["checks"] == {
        "required": ["Tests"],
        "found": [
            {"name": "Tests", "workflow_file": "ci.yml", "job_id": "test", "may_be_skipped": False}
        ],
        "unresolved": [],
    }
    app = {"role", "login", "permissions", "has_settings", "can_create", "suggested_name"}
    assert set(plan["apps"][0]) == app
    assert set(plan["labels"][0]) == {"name", "where", "color", "description", "exists"}
    assert set(plan["left"][0]) == {"kind", "name", "text", "command", "url"}
    assert set(plan["variables"][0]) == {"name", "purpose", "is_set"}
    assert set(plan["secrets"][0]) == {"name", "purpose", "is_set"}
    assert set(plan["repository_settings"][0]) == {"id", "text", "url"}

    questions = _plan(code=3)
    assert questions["status"] == "questions"
    assert set(questions["questions"][0]) == {"option", "text", "candidates"}
    assert list(questions) == list(plan)


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], ["--reviewer-login"]),
        (["--mode", "standalone-review"], ["--reviewer-login", "--worker-login"]),
        (["--mode", "full"], ["--reviewer-login", "--worker-login"]),
        (
            ["--mode", "full", "--tracker", "linear"],
            ["--reviewer-login", "--worker-login", "--linear-team", "--worker-account"]
            + ["--state-ready", "--hitl"],
        ),
        (
            ["--mode", "full", "--tracker", "jira"],
            ["--reviewer-login", "--worker-login", "--jira-url", "--jira-project"]
            + ["--worker-account", "--state-ready", "--hitl"],
        ),
    ],
)
def test_open_questions(repo: Path, args: list[str], expected: list[str]) -> None:
    before = _tree(repo)
    plan = _plan(*args, code=3)
    assert _open(plan) == expected
    # Without answers, `validate-config` would accept a config with made-up default logins.
    assert all(file["content"] is None for file in plan["files"])
    code, out, _ = _run(*args)
    assert code == 3 and "Nothing was written" in out
    assert "uvx --from" in out.splitlines()[-2]
    assert _tree(repo) == before

    # The command names every option, and its placeholders are no answers. The Apps do not
    # exist, so there is no login to fill in: init creates them.
    logins = {"--reviewer-login", "--worker-login"}
    command = shlex.split(plan["next_command"])
    assert command[:2] == ["rf-ci", "init"]
    assert set(expected) - logins <= set(command) and not logins & set(command)
    assert "--apply" not in command and "--pin" not in command
    assert out.endswith(" --dry-run\n" if set(expected) - logins else " --apply\n")
    if set(expected) - logins and "--hitl" not in expected:
        assert "Replace '<" in _error(*command[2:])


def test_what_init_does_is_no_step_for_the_person(repo: Path, github: FakeGitHub) -> None:
    """An agent once told the person to store the keys of Apps that init was about to create."""
    plan = _plan("--mode", "standalone-review", code=3)
    names = [app["suggested_name"] for app in plan["apps"]]
    assert names == ["acme-widgets-reviewer", "acme-widgets-worker"]
    steps = {(step["kind"], step["name"]): step["text"] for step in plan["left"]}
    assert [name for kind, name in steps if kind == "secret"] == ["LLM_API_KEY"]
    assert not any("CLIENT_ID" in name for _, name in steps)
    assert names[0] in steps["app", "reviewer"] and names[1] in steps["app", "worker"]
    assert all("init stores it" in secret["purpose"] for secret in plan["secrets"][:2])

    # The key of an App from before is for the person, and so is all if init may not do it.
    plan = _plan(*REVIEWER)
    assert plan["apps"][0]["suggested_name"] == ""
    assert "REVIEWER_APP_PRIVATE_KEY" in {step["name"] for step in plan["left"]}
    github.repo["permissions"] = {"admin": False}
    plan = _plan(code=3)
    assert "REVIEWER_APP_PRIVATE_KEY" in {step["name"] for step in plan["left"]}
    assert "--reviewer-login" in plan["next_command"]
    assert any("gh auth switch" in note for note in plan["notes"])


def test_every_option_is_a_field_and_every_question_an_option(repo: Path) -> None:
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sys.stdout", out)
        assert run_cli(["init", "--help"]) == 0
    options = set(re.findall(r"^  (--[a-z-]+)", out.getvalue(), re.M))
    assert options == {init._option(f.name) for f in fields(Options)} | {
        "--json",
        "--dry-run",
        "--apply",
    }


def _with_jobs(*jobs: str) -> str:
    return CI + "".join(jobs)


SKIPPED = "  deploy:\n    needs: test\n    runs-on: x\n"
MATRIX = "  unit:\n    strategy:\n      matrix:\n        v: [1, 2]\n    runs-on: x\n"


@pytest.mark.parametrize(
    ("ci", "candidates"),
    [
        (_with_jobs(SKIPPED), ["Tests", "deploy"]),
        (_with_jobs(MATRIX), ["Tests"]),
        (None, []),
        (CI.replace("on: pull_request", "on: push"), []),
        (CI.replace("on: pull_request", "on:\n  pull_request:\n    paths: [src]"), []),
    ],
)
def test_checks_are_not_guessed(repo: Path, ci: str | None, candidates: list[str]) -> None:
    file = repo / WORKFLOWS / "ci.yml"
    file.unlink() if ci is None else file.write_text(ci, encoding="utf-8")
    plan = _plan(*REVIEWER, code=3)
    assert _open(plan) == ["--check"]
    assert plan["questions"][0]["candidates"] == candidates
    assert plan["checks"]["required"] == []
    assert all(item["reason"] for item in plan["checks"]["unresolved"])
    # Names from elsewhere, such as commit statuses, would block every review.
    assert plan["questions"][0]["text"].endswith(LISTING)
    # A suggestion never contains a check that may be skipped, and never works as it is.
    command = shlex.split(plan["next_command"])
    assert "deploy" not in command
    assert "Replace '<" in _error(*command[2:])

    answered = _plan(*REVIEWER, "--check", "Tests", "--check", "unit (1)", "--check", "Tests")
    assert answered["checks"]["required"] == ["Tests", "unit (1)"]
    assert any("'unit (1)'" in n and n.endswith(LISTING) for n in answered["notes"])


LISTING = (
    " Not every name on a PR's page counts: commit statuses do not. This lists those of a "
    "recent PR that do: gh api --paginate 'repos/acme/widgets/commits/pull/<PR number>/head/check-runs' "
    "--jq '.check_runs[].name'"
)


def _question_and_notes(repo: Path, *checks: str) -> tuple[str, list[str]]:
    """The question about the checks, and the notes about them once they are chosen."""
    answers = [arg for name in checks for arg in ("--check", name)]
    notes = _plan(*REVIEWER, *answers)["notes"]
    return _plan(*REVIEWER, code=3)["questions"][0]["text"], [
        n.replace(LISTING, "") for n in notes if "check of these" in n or "Could not confirm" in n
    ]


def test_what_is_not_among_the_checks_is_named(repo: Path) -> None:
    """Nobody would notice otherwise that the tests are missing."""
    (repo / WORKFLOWS / "ci.yml").write_text(_with_jobs(MATRIX), encoding="utf-8")
    question, notes = _question_and_notes(repo, "Tests")
    assert "found: ci.yml (unit)." in question and "filter" not in question
    (note,) = notes
    assert note.startswith("No check of these") and note.endswith(" fail: ci.yml (unit)")
    # This can be the check of such a job, or not. The note is true for both.
    _, (unconfirmed, note) = _question_and_notes(repo, "Tests", "unit (1)", "DCO")
    assert "gets 'unit (1)', 'DCO'." in unconfirmed and "Only some PRs" not in unconfirmed
    assert note.startswith("Apart from 'unit (1)', 'DCO', no check of these is required")

    (repo / WORKFLOWS / "ci.yml").write_text(_with_jobs(SKIPPED), encoding="utf-8")
    question, notes = _question_and_notes(repo, "Tests")
    assert "Not among" not in question and notes == []


def test_workflows_that_only_some_prs_run(repo: Path) -> None:
    """A PR without a required check is never reviewed."""
    filtered = CI.replace("on: pull_request", "on:\n  pull_request:\n    paths: [src]")
    files = {
        "lint.yml": CI.replace("CI", "Lint").replace("Tests", "Lint"),
        "ci.yml": filtered,
        "push.yml": CI.replace("on: pull_request", "on: push").replace("Tests", "Push"),
        # Its checks are found all the same.
        "unnamed.yml": CI.removeprefix("name: CI\n").replace("Tests", "Unnamed"),
    }
    for name, text in files.items():
        (repo / WORKFLOWS / name).write_text(text, encoding="utf-8")
    question, (note,) = _question_and_notes(repo, "Lint")
    assert "found: ci.yml, push.yml." in question
    assert (
        "Do not name a check that only some PRs get" in question and "remove the filter" in question
    )
    assert note.endswith(" fail: ci.yml, push.yml")
    _, (unconfirmed, _) = _question_and_notes(repo, "Tests")
    assert unconfirmed.endswith("never reviewed. Only some PRs run ci.yml.")


def test_ci_workflow_names(repo: Path) -> None:
    standalone = SET_UPS["standalone-review"]
    (repo / WORKFLOWS / "lint.yml").write_text(
        CI.replace("CI", "'Lint: all'").replace("Tests", "Lint"), encoding="utf-8"
    )
    plan = _plan(*standalone)
    assert plan["ci_workflows"] == ["CI", "Lint: all"]
    assert _gate(plan)["workflows"] == ["CI", "Lint: all"]
    assert _gate(_plan(*standalone, "--ci-workflow", "CI"))["workflows"] == ["CI"]

    # Each run that ends can cancel a CI fix, so only the required checks count.
    assert _gate(_plan(*standalone, "--check", "Lint"))["workflows"] == ["Lint: all"]
    assert _open(_plan(*standalone, "--check", "from-an-app", code=3)) == ["--ci-workflow"]
    matrix = _with_jobs(MATRIX).replace("CI", "Matrix").replace("Tests", "Other")
    (repo / WORKFLOWS / "matrix.yml").write_text(matrix, encoding="utf-8")
    plan = _plan(*standalone, "--check", "Lint", "--check", "unit (1)")
    assert plan["ci_workflows"] == ["Lint: all", "Matrix"]
    # The checks decide about the workflows, so they come first.
    assert _open(_plan(*standalone, code=3)) == ["--check"]
    (repo / WORKFLOWS / "matrix.yml").unlink()

    for name in ("ci.yml", "lint.yml"):
        (repo / WORKFLOWS / name).unlink()
    assert _open(_plan(*standalone, "--check", "x", code=3)) == ["--ci-workflow"]


@pytest.mark.parametrize(
    ("ci", "expected"),
    [
        (CI.replace("on: pull_request", "on:\n  pull_request:\n    paths-ignore: [docs]"), ["CI"]),
        # W5 cannot start after these.
        (CI.replace("on: pull_request", "on: push"), []),
        (CI.removeprefix("name: CI\n"), []),
    ],
)
def test_another_workflow_does_not_stand_in_for_ci(
    repo: Path, ci: str, expected: list[str]
) -> None:
    labeler = CI.replace("CI", "Labeler").replace("Tests", "label")
    (repo / WORKFLOWS / "labeler.yml").write_text(labeler, encoding="utf-8")
    (repo / WORKFLOWS / "ci.yml").write_text(ci, encoding="utf-8")
    args = [*SET_UPS["standalone-review"], "--check", "Tests"]
    plan = _plan(*args, code=0 if expected else 3)
    assert plan["ci_workflows"] == expected
    assert _open(plan) == ([] if expected else ["--ci-workflow"])


def test_ci_workflow_that_is_not_in_the_files(repo: Path) -> None:
    def noted(name: str) -> bool:
        notes = _plan(*SET_UPS["standalone-review"], "--ci-workflow", name)["notes"]
        return any(repr(name) in note for note in notes)

    assert noted("Cl") and not noted("CI")


def _gate(plan: dict[str, Any]) -> dict[str, Any]:
    (text,) = (f["content"] for f in plan["files"] if f["path"].endswith("ci-review-gate.yml"))
    return structure._workflow_on(yaml.safe_load(text))["workflow_run"]


@pytest.mark.parametrize(
    "name",
    [
        'say "hi"',
        "it's",
        "a: b # c",
        "back\\slash",
        "Prüfung ✅ 日本",
        "[x], {y}",
        "- &a *b",
        "null",
        "C/C++ CI",
        "!Build? (#1)",
    ],
)
def test_unusual_names_survive(repo: Path, name: str) -> None:
    quoted = "'" + name.replace("'", "''") + "'"
    ci = CI.replace("name: CI", f"name: {quoted}").replace("name: Tests", f"name: {quoted}")
    (repo / WORKFLOWS / "ci.yml").write_text(ci, encoding="utf-8")
    plan = _plan(*SET_UPS["standalone-review"])
    # GitHub reads these as patterns, in which a backslash makes the next character literal.
    (pattern,) = _gate(plan)["workflows"]
    assert re.fullmatch(r"(\\[\\*?+!\[\]]|[^\\*?+!\[\]])+", pattern)
    assert re.sub(r"\\(.)", r"\1", pattern) == name
    assert plan["ci_workflows"] == [name]
    config = tomllib.loads(plan["files"][0]["content"])
    assert config["checks"]["required"] == [name]
    # Also as an answer, and in the text.
    assert _plan(*REVIEWER, "--check", name)["checks"]["required"] == [name]
    assert name in _run("--dry-run", *REVIEWER)[1]


def test_names_cannot_control_the_terminal(repo: Path) -> None:
    ci = CI.replace("Tests", '"\\u001b[2JTests\\u202e\\nQuestions"')
    (repo / WORKFLOWS / "ci.yml").write_text(ci, encoding="utf-8")
    (repo / WORKFLOWS / "a\x1b[2J.yml").write_text(CI.replace("CI", "x: y"), encoding="utf-8")
    out = _run("--dry-run", *REVIEWER)[1]
    assert not re.search("[\x1b\u202e]|^Questions", out, re.M)
    assert "\\u001b[2JTests\\u202e\\u000aQuestions (ci.yml)" in out and "a\\u001b[2J.yml" in out
    (repo / WORKFLOWS / "a\x1b[2J.yml").write_text(CI.replace("CI", "PR Approved (W4)"))
    assert "\x1b" not in _error(*REVIEWER, "--check", "x")


def test_output_that_is_not_utf_8(repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").write_text(CI.replace("Tests", "Tests ✅"), encoding="utf-8")
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="cp1252")
    assert run_cli(["init", *REVIEWER], stdout=out, stderr=io.StringIO()) == 0
    out.flush()
    assert b"Tests \\u2705 (ci.yml)" in raw.getvalue() and b"files are written" in raw.getvalue()
    assert load_config(repo / CONFIG).checks.required == ("Tests ✅",)


def test_files_that_cannot_be_read(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(13, "Permission denied", "ci.yml")

    monkeypatch.setattr(init, "discover_ci", refuse)
    assert "Permission denied" in _error(*REVIEWER)


def test_quote_escapes_what_toml_and_yaml_forbid() -> None:
    text = "".join(map(chr, [*range(0x20), 0x7F, 0x80, 0x85, 0x9F, 0x2028, 0x2029, 0x1F600]))
    quoted = init._quote(text)
    assert tomllib.loads(f"x = {quoted}")["x"] == text
    assert yaml.safe_load(quoted) == text


def test_disabled_workflows_are_left_out(repo: Path, github: FakeGitHub) -> None:
    # Its job has the same name, which would otherwise make the name useless.
    (repo / WORKFLOWS / "old.yml").write_text(CI.replace("CI", "Old"), encoding="utf-8")
    assert _open(_plan(*REVIEWER, code=3)) == ["--check"]
    github.disabled = ["old.yml", "deleted-long-ago.yml"]
    plan = _plan(*SET_UPS["standalone-review"])
    assert (plan["checks"]["required"], plan["ci_workflows"]) == (["Tests"], ["CI"])
    (note,) = (note for note in plan["notes"] if "disabled" in note)
    assert "old.yml" in note and "deleted-long-ago.yml" not in note


@pytest.mark.parametrize(
    "args",
    [
        ["--tracker", "linear"],
        ["--worker-login", "w[bot]"],
        ["--ci-workflow", "CI"],
        ["--mode", "full", "--linear-team", "REC"],
        ["--mode", "full", "--tracker", "linear", "--jira-url", "https://x.example"],
        ["--mode", "full", "--state-ready", "Todo"],
        ["--reviewer-login", "acme-reviewer"],
        ["--reviewer-login", "https://github.com/apps/acme"],
        ["--mode", "full", "--reviewer-login", "a[bot]", "--worker-login", "A[bot]"],
        ["--check", ""],
        ["--check", " Tests"],
        ["--check", "Te\nsts"],
        ["--mode", "full", "--tracker", "linear", "--linear-team", "rec"],
        ["--mode", "full", "--tracker", "jira", "--jira-url", "http://x.example"],
        ["--mode", "full", "--tracker", "linear", "--hitl", "github_comment"],
    ],
)
def test_wrong_options(repo: Path, args: list[str]) -> None:
    before = _tree(repo)
    _error(*args)
    assert _tree(repo) == before


def test_usage_errors_have_their_own_exit_code(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--mode", "everything")[0] == 2
    assert capsys.readouterr().out == ""
    for option in ("--config", "--github-output"):
        assert run_cli([option, "x", "init"], stdout=io.StringIO(), stderr=io.StringIO()) == 1
        out = io.StringIO()
        assert run_cli([option, "x", "init", "--json"], stdout=out) == 1
        assert json.loads(out.getvalue())["status"] == "error"


# ---------------------------------------------------------------------------
# Trackers
# ---------------------------------------------------------------------------

LINEAR_KEY = "lin_api_secret"
STATES = (
    TrackerState("Backlog", "backlog"),
    TrackerState("Todo", "unstarted"),
    TrackerState("Doing", "started"),
)
LINEAR_BASE = ["--mode", "full", "--tracker", "linear", *REVIEWER, *WORKER, "--hitl", "noop"]
LINEAR_BASE += ["--linear-team", "REC"]


def test_linear_look_up(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", LINEAR_KEY)
    states = STATES
    monkeypatch.setattr(
        init, "discover_linear", lambda team_key: TrackerDiscovery(f"user-{team_key}", states)
    )
    plan = _plan(*LINEAR_BASE, code=3)
    assert _open(plan) == ["--state-ready"]
    # Never a state from which the loop would not take the issue again.
    assert plan["questions"][0]["candidates"] == ["Backlog", "Todo"]
    assert len(plan["tracker_states"]) == 3
    assert LINEAR_KEY not in json.dumps(plan)

    _, out, _ = _run(*LINEAR_BASE, "--state-ready", "Todo")
    assert LINEAR_KEY not in out
    linear = load_config(repo / CONFIG).linear
    assert (linear.worker_author_name, linear.state_ready) == ("user-REC", "Todo")
    (repo / CONFIG).unlink()

    assert "Backlog, Todo" in _error(*LINEAR_BASE, "--state-ready", "Doing")
    # With another account, the loop would not recognize its own comments.
    assert "user-REC" in _error(*LINEAR_BASE, "--worker-account", "someone-else")

    # With a single possible state there is nothing to ask.
    states = STATES[1:]
    assert _run(*LINEAR_BASE)[0] == 0
    assert load_config(repo / CONFIG).linear.state_ready == "Todo"


def test_jira_look_up(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_EMAIL", "worker@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "jira-secret")
    asked = []

    def discover(**kwargs: str) -> TrackerDiscovery:
        asked.append(kwargs)
        states = (TrackerState("To Do", "new"), TrackerState("Doing", "indeterminate"))
        return TrackerDiscovery("712020:abc", states)

    monkeypatch.setattr(init, "discover_jira", discover)
    args = ["--mode", "full", "--tracker", "jira", *REVIEWER, *WORKER, "--hitl", "noop"]
    code, out, _ = _run(*args, "--jira-url", "https://x.example/", "--jira-project", "PROJ")
    assert code == 0
    assert "jira-secret" not in out and "worker@example.com" not in out
    assert asked == [{"base_url": "https://x.example", "project_key": "PROJ"}]
    jira = load_config(repo / CONFIG).jira
    assert (jira.worker_author_id, jira.state_ready) == ("712020:abc", "To Do")


def test_tracker_errors(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", LINEAR_KEY)

    def fail(team_key: str) -> TrackerDiscovery:
        raise LinearAPIError("no such team")

    monkeypatch.setattr(init, "discover_linear", fail)
    assert "no such team" in _error(*LINEAR_BASE)


def test_unchecked_account_is_noted(repo: Path) -> None:
    notes = _plan(*SET_UPS["full-linear"])["notes"]
    assert any("worker account was not checked" in note for note in notes)


# ---------------------------------------------------------------------------
# The repository and GitHub
# ---------------------------------------------------------------------------


def test_what_github_knows(repo: Path, github: FakeGitHub) -> None:
    github.repo["full_name"] = "acme/widgets"
    github.variables = ["REVIEWER_APP_CLIENT_ID"]
    github.secrets = ["REVIEWER_APP_PRIVATE_KEY"]
    plan = _plan(code=3)
    assert plan["variables"][0] | {"purpose": ""} == {
        "name": "REVIEWER_APP_CLIENT_ID",
        "purpose": "",
        "is_set": True,
    }
    assert {s["name"]: s["is_set"] for s in plan["secrets"]}["LLM_API_KEY"] is False
    assert plan["apps"][0]["has_settings"] is True
    # The App exists, but only the user knows its login.
    assert _open(plan) == ["--reviewer-login"]
    assert "set already" in plan["questions"][0]["text"]
    assert plan["repository_settings"][0]["id"] == "allow-pull-request-target"
    assert "organizations/acme/settings/apps" in plan["questions"][0]["text"]
    # A command for them would replace a value that works.
    out = _run("--dry-run")[1]
    assert "There already: REVIEWER_APP_CLIENT_ID, REVIEWER_APP_PRIVATE_KEY\n" in out
    assert "gh secret set LLM_API_KEY" in out and "set REVIEWER_APP" not in out

    assert plan["notes"][0].startswith("PRs from forks are never reviewed")
    assert "paid plan" not in plan["repository_settings"][-1]["text"]
    github.repo["private"] = True
    assert not any("PRs from forks" in note for note in _plan(*REVIEWER)["notes"])
    ids = [setting["id"] for setting in _plan(*REVIEWER)["repository_settings"]]
    assert ids == ["actions-policy", "branch-protection"]
    # GitHub Free protects no branches in private repositories.
    assert "paid plan" in _plan(*REVIEWER)["repository_settings"][-1]["text"]
    for name, has_poller in (("full-github", False), ("full-jira", True)):
        (note,) = (n for n in _plan(*SET_UPS[name])["notes"] if "bills" in n)
        assert "ai-review-watchdog.yml runs every 30 minutes" in note
        assert ("tracker-intake-poll.yml runs every 15 minutes" in note) == has_poller

    github.repo["permissions"] = {"admin": False}
    plan = _plan(*REVIEWER)
    assert plan["secrets"][0]["is_set"] is None
    assert any("not an admin" in note for note in plan["notes"])


@pytest.mark.parametrize("line", ["'0 */6 * * *'", '"0 */6 * * *"  # less', "0 */6 * * *"])
def test_note_has_the_schedule_of_the_file(repo: Path, github: FakeGitHub, line: str) -> None:
    github.repo["private"] = True
    assert _run(*REVIEWER)[0] == 0
    file = repo / WORKFLOWS / "ai-review-watchdog.yml"
    file.write_text(re.sub("- cron: .*", lambda _: f"- cron: {line}", file.read_text()))
    plan = _plan(*REVIEWER)
    # Users may change it, and init keeps that.
    assert {f["action"] for f in plan["files"]} == {"unchanged"}
    (note,) = (note for note in plan["notes"] if "bills" in note)
    assert "runs on the schedule `0 */6 * * *`." in note and "30 minutes" not in note


def test_private_repository_of_another_account(repo: Path, github: FakeGitHub) -> None:
    github.error = "gh: Not Found (HTTP 404)"
    assert "gh auth switch" in _error(*REVIEWER)
    github.error = "gh: Server Error (HTTP 502)"
    assert "gh auth switch" not in _error(*REVIEWER)


def test_fork(repo: Path, github: FakeGitHub) -> None:
    def notes() -> list[str]:
        return [note for note in _plan(*REVIEWER)["notes"] if "is a fork" in note]

    assert notes() == []
    github.repo |= {"fork": True, "parent": {"full_name": "upstream/widgets"}}
    (note,) = notes()
    assert "--repo upstream/widgets" in note


def test_each_app_has_its_own_key_file(repo: Path) -> None:
    out = _run("--dry-run", *SET_UPS["standalone-review"])[1]
    assert "Variables. A command without a value asks for it\n" in out
    assert "Secrets. The commands ask for the value, unless they read a file\n" in out
    files = dict(re.findall(r"gh secret set (\w+)_APP_PRIVATE_KEY .* < (\S+)", out))
    assert files == {
        "REVIEWER": "path/to/reviewer.private-key.pem",
        "WORKER": "path/to/worker.private-key.pem",
    }


@pytest.mark.parametrize("installed", [True, False])
def test_without_github(
    repo: Path, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, installed: bool
) -> None:
    if installed:
        github.error = "not logged in\nTry: gh auth login."
    else:

        def missing(args: list[str], stdin: str) -> None:
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(init, "run_gh", missing)
    error = _error(*REVIEWER)
    assert "--default-branch" in error and "Could not ask GitHub" in error
    plan = _plan(*REVIEWER, "--default-branch", "main")
    assert (plan["default_branch"], plan["secrets"][0]["is_set"]) == ("main", None)
    (note,) = (note for note in plan["notes"] if "Could not ask GitHub" in note)
    assert ".. " not in note
    assert "disabled" in note and "public" in note
    # It may also be private.
    assert "paid plan" in plan["repository_settings"][-1]["text"]
    # It may be public, so this comes first here too.
    assert plan["notes"][0].startswith("PRs from forks are never reviewed")
    # The text escapes line breaks that names bring along, but not those of `gh`.
    assert "u000a" not in _run("--dry-run", *REVIEWER, "--default-branch", "main")[1]
    assert plan["repository_settings"][0]["text"].startswith("If the repository is public")

    # A clone knows the default branch too.
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "one")
    _git(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
    assert _plan(*REVIEWER)["default_branch"] == "trunk"


def test_default_branch_is_used(repo: Path, github: FakeGitHub) -> None:
    github.repo["default_branch"] = "trunk"
    ci = CI.replace("on: pull_request", "on:\n  pull_request:\n    branches: [trunk]")
    (repo / WORKFLOWS / "ci.yml").write_text(ci, encoding="utf-8")
    plan = _plan(*REVIEWER)
    assert tomllib.loads(plan["files"][0]["content"])["repo"] == {"default_branch": "trunk"}
    assert "'trunk'" in _error(*REVIEWER, "--default-branch", "main")


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/widgets",
        "https://user:hunter2@github.com/acme/widgets.git",
        "git@github.com:acme/widgets.git",
        "ssh://git@github.com/acme/widgets.git",
        "ssh://git@github.com:22/acme/widgets/",
    ],
)
def test_github_remotes(repo: Path, url: str) -> None:
    _git(repo, "remote", "set-url", "origin", url)
    plan = _plan(*REVIEWER)
    assert plan["repository"] == "acme/widgets"
    assert "hunter2" not in json.dumps(plan)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:hunter2@gitlab.com/acme/widgets.git",
        "https://github.com.evil.example/acme/widgets",
        "https://evil.example/github.com/acme/widgets",
        "https://notgithub.com/acme/widgets",
        "/srv/git/widgets",
        "git@github.com:widgets",
    ],
)
def test_other_remotes(repo: Path, url: str) -> None:
    _git(repo, "remote", "set-url", "origin", url)
    error = _error(*REVIEWER)
    assert "--repo" in error and "hunter2" not in error
    assert _plan(*REVIEWER, "--repo", "acme/widgets")["repository"] == "acme/widgets"
    _git(repo, "remote", "remove", "origin")
    assert "--repo" in _error(*REVIEWER)
    assert "owner/name" in _error(*REVIEWER, "--repo", url)


def test_not_a_git_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(tmp_path)
    assert "not a git repository" in _error(*REVIEWER, "--repo", "acme/widgets")
    assert _tree(tmp_path) == {}


def test_subfolder_uses_the_root(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "src").mkdir()
    monkeypatch.chdir(repo / "src")
    assert _run(*REVIEWER)[0] == 0
    assert (repo / CONFIG).is_file() and not list((repo / "src").iterdir())


def test_workflows_that_differ_from_the_default_branch(repo: Path) -> None:
    def note() -> list[str]:
        return [n for n in _plan(*REVIEWER)["notes"] if "Not the same" in n]

    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert note() == []
    (repo / WORKFLOWS / "ci.yml").write_text(f"{CI}\n", encoding="utf-8")
    assert "ci.yml" in note()[0]
    # Our own files are new too, but the checks do not come from them.
    _git(repo, "checkout", "-q", ".")
    assert _run(*REVIEWER)[0] == 0
    assert note() == []

    # A new workflow on the default branch that this clone does not have yet.
    (repo / WORKFLOWS / "new.yml").write_text(CI, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "two")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / WORKFLOWS / "new.yml").unlink()
    # Our own file was deleted so that init writes it again.
    (repo / WORKFLOWS / "pr-approved.yml").unlink()
    assert "origin/main: new.yml." in note()[0]


def test_sparse_checkout(repo: Path) -> None:
    (repo / CONFIG).write_text("mine\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    # What a sparse checkout does with the files that it leaves out.
    _git(repo, "update-index", "--skip-worktree", CONFIG)
    assert "other content" in _error(*REVIEWER)
    (repo / CONFIG).unlink()
    assert f"leaves out {CONFIG}" in _error(*REVIEWER)
    # As our message about files in the way says: commit, delete, start again.
    _git(repo, "update-index", "--no-skip-worktree", CONFIG)
    assert _run(*REVIEWER)[0] == 0


REVIEWER_FILES = {".opencode/agents/reviewer.md", ".opencode/skills/pr-review/SKILL.md"}
WORKER_FILES = {".opencode/agents/worker.md", ".opencode/skills/batch-fix/SKILL.md"}


@pytest.mark.parametrize(
    ("commands", "review_only", "with_fixes"),
    [
        (":", set(), set()),
        # It is only for the user's own OpenCode, so the loop never sees it.
        ("mkdir .opencode", set(), set()),
        ("mkdir .opencode; touch .opencode/x; git add .", REVIEWER_FILES, WORKER_FILES),
        (
            'mkdir .opencode; echo \'{"provider": {"litellm": 0}}\' > $0',
            REVIEWER_FILES,
            WORKER_FILES,
        ),
        ("COPY; git add .", set(), set()),
        # On the way back to the built-in folder.
        ("COPY; git add .; rm -r .opencode", set(), set()),
        # Whatever the user has, it is not in the way.
        ("COPY; for f in .opencode/*/*.md .opencode/*/*/*.md; do echo > $f; done", set(), set()),
        ("COPY; rm -r .opencode/skills", {".opencode/skills/pr-review/SKILL.md"}, set()),
        (
            "COPY; echo > .opencode/skills/batch-fix/SKILL.md; rm .opencode/agents/worker.md",
            set(),
            {".opencode/agents/worker.md"},
        ),
        ("touch .opencode; git add .", set(), set()),
        # `run-agent` follows links to files of the repository.
        ("COPY; mv .opencode/skills mine; ln -s ../mine .opencode/skills", set(), set()),
        ("COPY; mv .opencode mine; ln -s mine .opencode", set(), set()),
        ("COPY; cd .opencode/agents; mv reviewer.md ..; ln -s ../reviewer.md .", set(), set()),
    ],
)
def test_what_the_opencode_folder_lacks(
    repo: Path, commands: str, review_only: set[str], with_fixes: set[str]
) -> None:
    """It replaces the built-in one as a whole, except for the template."""
    commands = commands.replace("COPY", f"cp -r {shlex.quote(str(ROOT / '.opencode'))} .")
    subprocess.run(["bash", "-ec", commands, init.OPENCODE_TEMPLATE], check=True)
    before = _tree(repo)
    for name, expected in (
        ("review-only", review_only),
        ("standalone-review", review_only | with_fixes),
    ):
        files = {file["path"]: file for file in _plan(*SET_UPS[name])["files"]}
        new = {path for path in files if path != CONFIG and WORKFLOWS not in path}
        assert new == expected
        for path in new:
            content = (ROOT / path).read_text(encoding="utf-8")
            assert files[path] == {"path": path, "action": "create", "content": content}
    assert _tree(repo) == before


@pytest.mark.parametrize(
    ("commands", "blocks"),
    [
        ("mkdir -p .opencode mine; ln -s ../mine .opencode/agents", ".opencode/agents"),
        (
            "COPY; mv .opencode/agents ../mine; ln -s ../../mine .opencode/agents",
            ".opencode/agents",
        ),
        ("mkdir -p .opencode; ln -s ../nowhere .opencode/agents", ".opencode/agents"),
        ('COPY; mv .opencode/agents mine; ln -s "$PWD/mine" .opencode/agents', ".opencode/agents"),
        ('COPY; mv .opencode mine; ln -s "$PWD/mine" .opencode', ".opencode"),
        (
            'COPY; cd .opencode/agents; mv reviewer.md ..; ln -s "$PWD/../reviewer.md" .',
            ".opencode/agents/reviewer.md",
        ),
        ("mkdir -p .opencode; touch .opencode/agents", ".opencode/agents"),
    ],
)
def test_opencode_folder_with_a_link(repo: Path, commands: str, blocks: str) -> None:
    """Init writes nothing behind a link, and `run-agent` stops at one to elsewhere."""
    commands = commands.replace("COPY", f"cp -r {shlex.quote(str(ROOT / '.opencode'))} .")
    subprocess.run(["bash", "-ec", commands], check=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    before = _tree(repo.parent)
    error = _error(*REVIEWER)
    reason = "a file, not a folder" if "touch" in commands else "a symbolic link, and init writes"
    assert f"\n  {blocks}: is {reason}" in error and _tree(repo.parent) == before
    (command,) = (line for line in error.splitlines() if "git rm" in line)
    assert command.endswith(f"git rm {blocks}")
    subprocess.run(command, shell=True, check=True, capture_output=True)
    assert _run(*REVIEWER)[0] == 0


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ('{"provider": {"a": {}}, "providers": {"b": {}}}', ("a", "b")),
        ('{"providers": {"a": {}, "b": {}}, "disabled_providers": ["a"]}', ("b",)),
        ('{"providers": {"a": {}}, "enabled_providers": ["c"]}', ("c",)),
        ('{"providers": {}}', "has no provider"),
        ("", "is broken"),
        ("[]", "is broken"),
        ('{"providers": 1}', "is broken"),
    ],
)
def test_providers_of_the_users_own_template(
    repo: Path, template: str, expected: str | tuple[str, ...]
) -> None:
    (repo / ".opencode").mkdir()
    (repo / init.OPENCODE_TEMPLATE).write_text(template)
    if isinstance(expected, tuple):
        assert init.model_providers(repo) == expected
    else:
        assert f"{init.OPENCODE_TEMPLATE} {expected}" in _error(*REVIEWER)


def test_the_built_in_opencode_folder() -> None:
    assert init.model_providers(ROOT) == (init.PROVIDER,)
    files = {path.relative_to(ROOT) for path in (ROOT / ".opencode").rglob("*") if path.is_file()}
    own = {path.as_posix() for path in files if "node_modules" not in path.parts}
    assert own == set(init.OPENCODE_FILES)
    bundled = ROOT / "src" / "recursion_foundry_ci" / "opencode"
    copies = {path.relative_to(bundled).as_posix(): path for path in bundled.rglob("*.md")}
    # Without the template, for which `run-agent` falls back to the built-in one.
    assert {f".opencode/{name}" for name in copies} == own - {init.OPENCODE_TEMPLATE}
    for name, path in copies.items():
        assert path.read_bytes() == (ROOT / ".opencode" / name).read_bytes(), (
            "Edit .opencode/, then copy its agents and skills to src/recursion_foundry_ci/opencode/"
        )


# ---------------------------------------------------------------------------
# Files that are there already
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [CONFIG, f"{WORKFLOWS}/pr-approved.yml"])
def test_other_content_is_never_replaced(repo: Path, path: str) -> None:
    (repo / path).write_text("mine\n", encoding="utf-8")
    before = _tree(repo)
    assert f"{path}: exists, with other content" in _error(*REVIEWER)
    assert _tree(repo) == before
    if path == CONFIG:
        # Also before there is an answer to every question.
        assert f"{path}: exists, with other content" in _error()


def test_missing_files_are_added(repo: Path) -> None:
    assert _run(*REVIEWER)[0] == 0
    complete = _tree(repo)
    (repo / CONFIG).unlink()
    # Git may write "\r\n" on Windows.
    caller = repo / WORKFLOWS / "pr-approved.yml"
    caller.write_bytes(caller.read_bytes().replace(b"\n", b"\r\n"))
    assert json.loads(_run("--json", *REVIEWER)[1])["written"] == [CONFIG]
    assert _tree(repo)[CONFIG] == complete[CONFIG]


@pytest.mark.parametrize("before", ["@", "control-plane-ref: "])
def test_callers_of_an_older_release_are_not_up_to_date(repo: Path, before: str) -> None:
    assert _run(*REVIEWER)[0] == 0
    callers = sorted((repo / WORKFLOWS).glob("*pr-*.yml"))
    for caller in callers:
        text, count = re.subn(f"{before}[0-9a-f]{{40}}", before + "0" * 40, caller.read_text())
        assert count == 1
        caller.write_text(text)
    error = _error(*REVIEWER)
    assert callers and all(f"{path.name}: exists, with other content" in error for path in callers)


@pytest.mark.parametrize(
    ("file", "text", "reason"),
    [
        ("review.yaml", CI.replace("name: CI", "name: PR Approved (W4)"), "same workflow name"),
        # Left over from another set: W5 would start every review a second time.
        ("ci-review-gate.yml", None, "does not have"),
        ("loop.yml", "x:\n  uses: " + init.UPSTREAM + "/.github/workflows/reusable-x.yml@y\n", ""),
    ],
)
def test_second_copy_of_the_loop(repo: Path, file: str, text: str | None, reason: str) -> None:
    text = text or (EXAMPLES / "full" / file).read_text(encoding="utf-8")
    (repo / WORKFLOWS / file).write_text(text, encoding="utf-8")
    before = _tree(repo)
    error = _error(*REVIEWER, "--check", "Tests")
    assert f"{WORKFLOWS}/{file}: " in error and reason in error
    assert _tree(repo) == before


@pytest.mark.parametrize("link", [CONFIG, f"{WORKFLOWS}/pr-approved.yml", WORKFLOWS, ".github"])
@pytest.mark.parametrize("dangling", [True, False])
def test_symbolic_links_are_not_followed(repo: Path, link: str, dangling: bool) -> None:
    outside = repo.parent / "outside"
    if (repo / link).is_dir():
        (repo / link).rename(outside)
        if dangling:
            subprocess.run(["rm", "-r", str(outside)], check=True)
    elif not dangling:
        outside.touch()
    (repo / link).symlink_to(outside)
    before = _tree(repo.parent)
    assert f"{link}: is a symbolic link" in _error(*REVIEWER, "--check", "Tests")
    assert _tree(repo.parent) == before


def test_folder_that_is_a_file(repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").unlink()
    (repo / WORKFLOWS).rmdir()
    (repo / WORKFLOWS).touch()
    assert f"{WORKFLOWS}: is a file, not a folder" in _error(*REVIEWER, "--check", "Tests")


@pytest.fixture
def ready(repo: Path) -> Iterator[init.Plan]:
    (repo / WORKFLOWS / "ci.yml").unlink()
    (repo / WORKFLOWS).rmdir()
    (repo / ".github").rmdir()
    options = Options(check=("Tests",), reviewer_login="r[bot]")
    yield init.make_plan(options, init.inspect_repo(options, repo), find_release())


@pytest.mark.parametrize("error", [OSError(28, "No space left"), KeyboardInterrupt()])
def test_all_files_or_none(
    repo: Path, ready: init.Plan, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    real_open = Path.open

    class Broken:
        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def __enter__(self) -> Broken:
            return self

        def __exit__(self, *args: Any) -> None:
            self.stream.close()

        def write(self, text: str) -> None:
            self.stream.write(text[:10])
            raise error

    def open_(path: Path, mode: str = "r", **kwargs: Any) -> Any:
        stream = real_open(path, mode, **kwargs)
        return Broken(stream) if mode == "x" and path.name == "pr-approved.yml" else stream

    monkeypatch.setattr(Path, "open", open_)
    with pytest.raises(InitError if isinstance(error, OSError) else KeyboardInterrupt):
        init.write_files(ready)
    assert _tree(repo) == {}


def test_changes_after_the_plan(
    repo: Path, ready: init.Plan, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / CONFIG).write_text("mine\n", encoding="utf-8")
    with pytest.raises(InitError, match="other content"):
        init.write_files(ready)
    # Even between the last comparison and writing.
    monkeypatch.setattr(init, "_compare", lambda root, contents: ready.files)
    with pytest.raises(InitError, match="none was kept"):
        init.write_files(ready)
    assert _tree(repo) == {CONFIG: b"mine\n"}


def test_open_questions_write_nothing(repo: Path) -> None:
    options = Options()
    plan = init.make_plan(options, init.inspect_repo(options, repo), find_release())
    before = _tree(repo)
    with pytest.raises(InitError, match="open questions"):
        init.write_files(plan)
    assert _tree(repo) == before
