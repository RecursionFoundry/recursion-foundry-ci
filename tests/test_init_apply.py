"""Tests for the command `rf-ci init` (REC-104): its questions, and what it changes on GitHub.

`World` stands in for GitHub: for `gh`, for the browser, and for the API that hands out the
key of a new App. Only the loopback server between them is real. `Terminal` stands in for
the user.
"""

from __future__ import annotations

import functools
import io
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci import app_manifest, init, init_apply
from recursion_foundry_ci.cli import run_cli
from recursion_foundry_ci.config import load_config
from recursion_foundry_ci.init import InitError
from tests.test_app_manifest import _callback_url, _Form, _get
from tests.test_init import (
    CI,
    CONFIG,
    JIRA,
    MATRIX,
    REVIEWER,
    REVIEWER_FILES,
    ROOT,
    WORKER_FILES,
    WORKFLOWS,
    _git,
    _tree,
)

SECRET = "c2VjcmV0"  # Part of every value that must not show up anywhere.
APPS = {"reviewer": "acme-widgets-reviewer", "worker": "acme-widgets-worker"}
URL = "https://llm.example.com/v1"
VARIABLES = ["--variable", f"LLM_BASE_URL={URL}", "--variable", "REVIEWER_MODEL=litellm/x"]
MEMORY = ".git/rf-ci-init.json"


class World:
    """GitHub, with one repository. Counts the events at which something can go wrong."""

    def __init__(self) -> None:
        self.owner = {"login": "acme", "type": "Organization"}
        self.admin = True
        self.variables: dict[str, str] = {}
        self.secrets: dict[str, str] = {}
        self.labels: dict[str, tuple[str, str]] = {"bug": ("ff0000", "mine")}
        self.apps: dict[str, str] = {}  # Client IDs by slug.
        self.apps_created = 0
        self.writes: list[list[str]] = []
        self.opened: list[str] = []
        self.keys: dict[str, str] = {}
        self.new_slug = ""  # What the user renames an App to.
        self.failures: dict[str, list[str]] = {}
        self.events: list[str] = []
        self.interrupt_at = -1
        self.browser_works = True
        self.shared: list[str] = []  # Variables of the organization.
        self.prompt = "enabled"  # In the settings of `gh`.
        self.apps_error = ""

    def event(self, name: str) -> None:
        self.events.append(name)
        if len(self.events) - 1 == self.interrupt_at:
            raise KeyboardInterrupt

    def gh(self, args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
        def answer(out: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, out, "")

        def error(text: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 1, "", text)

        if args == ["config", "get", "prompt"]:
            return answer(f"{self.prompt}\n")
        if args[0] == "api":
            assert not {"-X", "--method", "-f", "-F", "--input"} & set(args)
            path = args[1].removeprefix("repos/acme/widgets")
            if path == "":
                repo = {"full_name": "acme/widgets", "default_branch": "main", "private": True}
                return answer(
                    json.dumps(repo | {"owner": self.owner, "permissions": {"admin": self.admin}})
                )
            if path == "/actions/workflows":
                return answer()
            if path.startswith("/labels"):
                return answer("".join(f"{name}\n" for name in self.labels))
            if path.startswith("/actions/organization-"):
                return answer("".join(f"{x}\n" for x in self.shared if path.endswith("variables")))
            if self.apps_error and path.startswith("apps/"):
                return error(self.apps_error)
            if (name := path.removeprefix("/actions/variables/")) in self.variables:
                return answer(self.variables[name] + "\n")
            if (slug := path.removeprefix("apps/")) in self.apps:
                return answer(self.apps[slug] + "\n")
            return error("gh: Not Found (HTTP 404)")
        if args[1] == "list":
            names = self.variables if args[0] == "variable" else self.secrets
            return answer(json.dumps([{"name": name} for name in names]))

        kind, verb, name = args[:3]
        assert args[3:5] == ["--repo", "github.com/acme/widgets"]
        self.event(f"before {kind} {name}")
        self.writes.append(args)
        if self.failures.get(name):
            return error(self.failures[name].pop(0))
        if (kind, verb) == ("variable", "set"):
            assert args[5] == "--body" and not stdin
            self.variables[name] = args[6]
        elif (kind, verb) == ("secret", "set"):
            assert len(args) == 5 and SECRET in stdin
            self.secrets[name] = stdin
        else:
            assert (kind, verb) == ("label", "create")
            assert (args[5], args[7]) == ("--color", "--description") and len(args) == 9
            if name.lower() in map(str.lower, self.labels):
                return error(f'label with name "{name}" already exists; use `--force` to update')
            self.labels[name] = (args[6], args[8])
        self.event(f"after {kind} {name}")
        return answer()

    def gh_on_terminal(self, args: list[str]) -> int:
        """`gh` asks the user itself, so only the command is known here."""
        kind, verb, name, *rest = args
        assert (kind, verb, rest) == ("secret", "set", ["--repo", "github.com/acme/widgets"])
        self.event(f"before secret {name}")
        self.writes.append(args)
        if self.failures.get(name):
            return int(self.failures[name].pop(0))
        self.secrets[name] = SECRET
        self.event(f"after secret {name}")
        return 0

    def open_browser(self, url: str) -> None:
        """Do what the user does in the browser: create the App, or nothing."""
        self.opened.append(url)
        if not url.startswith("http://127.0.0.1") or not self.browser_works:
            return
        form = _Form(_get(url)[2])
        slug = self.new_slug or form.manifest["name"].lower()
        self.apps_created += 1
        self.apps[slug] = f"Iv23app{self.apps_created}"
        self.keys[slug] = f"-----BEGIN KEY-----\n{SECRET}{self.apps_created}\n-----END KEY-----\n"
        _get(_callback_url(form, code=slug))

    def urlopen(self, request: urllib.request.Request, timeout: float) -> Any:
        if request.get_method() == "GET":
            return io.BytesIO(b"{}")
        slug = request.full_url.split("/")[-2]
        self.event(f"before key of {slug}")
        app = {"slug": slug, "client_id": self.apps[slug], "pem": self.keys[slug]}
        app |= {"owner": self.owner, "client_secret": SECRET, "webhook_secret": SECRET}
        self.event(f"after key of {slug}")
        return io.BytesIO(json.dumps(app).encode())


class Terminal(io.StringIO):
    """The user at a terminal. `answers` maps a part of the text to what they type.

    A list has the answers for several times. An exception is raised.
    """

    def __init__(self, world: World, answers: dict[str, Any]) -> None:
        super().__init__()
        self.world = world
        self.answers = {k: list(v) if isinstance(v, list) else v for k, v in answers.items()}
        self.seen = 0
        self.count = 0

    def isatty(self) -> bool:
        return True

    def readline(self, *args: Any) -> str:
        new = self.getvalue()[self.seen :]
        # The last one that fits is the closest to the prompt.
        fitting = [key for key in self.answers if key in new]
        assert fitting, f"unexpected prompt:\n{new}"
        key = max(fitting, key=new.rindex)
        answer = self.answers[key]
        self.count += 1
        assert self.count < 100, f"asked too often:\n{new}"
        if isinstance(answer, list):
            assert answer, f"asked too often:\n{new}"
            answer = answer.pop(0)
        self.world.event(f"prompt {key}")
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            return ""  # Ctrl-D
        self.write(f"{answer}\n")
        self.seen = len(self.getvalue())
        return f"{answer}\n"


CONSENT = "Change acme/widgets now?"
CLIENT_ID = "REVIEWER_APP_CLIENT_ID: "
INSTALLED = "Press Enter when that is done"
SET_SECRET = "Set it now?"
TRY_AGAIN = "Try again now?"
ANSWERS: dict[str, Any] = {
    "What should the loop do?": "",
    "a Reviewer App for this repository already?": "",
    "a Worker App for this repository already?": "",
    CLIENT_ID: "",
    "LLM_BASE_URL: ": URL,
    "REVIEWER_MODEL: ": "",
    "AGENT_MODEL: ": "",
    CONSENT: "y",
    INSTALLED: "",
    SET_SECRET: "y",
    TRY_AGAIN: "y",
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    _connect(world, monkeypatch)
    for name in ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN", "SSH_CONNECTION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app_manifest, "_RETRY_DELAYS_S", (0, 0))
    monkeypatch.setattr(init, "_look_up_tag", lambda tag: "a" * 40)
    return world


def _connect(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(init, "run_gh", world.gh)
    monkeypatch.setattr(init_apply, "gh_on_terminal", world.gh_on_terminal)
    monkeypatch.setattr(init_apply, "open_browser", world.open_browser)
    create = functools.partial(app_manifest.create_app, urlopen=world.urlopen, timeout_s=10)
    monkeypatch.setattr(init_apply, "create_app", create)


def _make_repo(root: Path) -> Path:
    (root / WORKFLOWS).mkdir(parents=True)
    (root / WORKFLOWS / "ci.yml").write_text(CI, encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = _make_repo(tmp_path / "widgets")
    monkeypatch.chdir(root)
    return root


def _check_no_secret(world: World, *texts: str) -> None:
    files = [
        path.read_bytes().decode(errors="replace")
        for path in Path.cwd().rglob("*")
        if path.is_file()
    ]
    for text in (*texts, *files, *(" ".join(args) for args in world.writes), *world.opened):
        assert SECRET not in text


def _talk(world: World, *args: str, answers: dict[str, Any] | None = None, code: int = 0) -> str:
    """Run in a terminal, and return everything on it."""
    terminal = Terminal(world, ANSWERS | (answers or {}))
    err = io.StringIO()
    got = run_cli(["init", *args], stdin=terminal, stdout=terminal, stderr=err)
    text = terminal.getvalue() + err.getvalue()
    assert got == code, text
    _check_no_secret(world, text)
    return text


def _agent(world: World, *args: str, code: int = 0) -> tuple[dict[str, Any], str]:
    """Run with `--json`, without a terminal. Return the JSON and the progress."""
    out, err = io.StringIO(), io.StringIO()
    got = run_cli(["init", "--json", *args], stdin=io.StringIO(), stdout=out, stderr=err)
    assert got == code, out.getvalue() + err.getvalue()
    _check_no_secret(world, out.getvalue(), err.getvalue())
    return json.loads(out.getvalue()), err.getvalue()


def _state(world: World) -> dict[str, Any]:
    return {
        "variables": dict(world.variables),
        "secrets": set(world.secrets),
        "labels": dict(world.labels),
        "apps": set(world.apps),
    }


# ---------------------------------------------------------------------------
# In a terminal
# ---------------------------------------------------------------------------

STANDALONE = {"What should the loop do?": "2"}
LINEAR_ANSWERS = {
    "What should the loop do?": "full",
    "Where are the issues?": "2",
    "What is the key of the Linear team?": "REC",
    "Which Linear account": "u-1",
    "Which Linear state": "Todo",
    "noop\nNumber:": "1",
}


@pytest.mark.parametrize(
    ("answers", "roles", "secrets"),
    [
        ({}, ["reviewer"], set()),
        (STANDALONE, ["reviewer", "worker"], set()),
        (
            LINEAR_ANSWERS,
            ["reviewer", "worker"],
            {"LINEAR_API_KEY", "SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID"},
        ),
    ],
)
def test_whole_set_up(
    world: World, repo: Path, answers: dict[str, Any], roles: list[str], secrets: set[str]
) -> None:
    text = _talk(world, answers=answers)
    names = {role.upper() for role in roles}
    ids = {f"{role.upper()}_APP_CLIENT_ID": f"Iv23app{n}" for n, role in enumerate(roles, 1)}
    models = {"REVIEWER_MODEL": "litellm/glm-5.3-flash"}
    if "worker" in roles:
        models["AGENT_MODEL"] = "litellm/glm-5.3-flash"
    assert world.variables == ids | models | {"LLM_BASE_URL": URL}
    assert set(world.secrets) == {f"{n}_APP_PRIVATE_KEY" for n in names} | secrets | {"LLM_API_KEY"}
    # Each App has its own key.
    for number, role in enumerate(roles, 1):
        assert f"{SECRET}{number}\n" in world.secrets[f"{role.upper()}_APP_PRIVATE_KEY"]
    config = load_config(repo / CONFIG)
    assert config.bots.reviewer_login == "acme-widgets-reviewer[bot]"
    if "worker" in roles:
        assert config.bots.worker_login == "acme-widgets-worker[bot]"
    assert "bug" in world.labels and "ai-pr" in world.labels
    assert not any("--force" in args for args in world.writes)
    for role in roles:
        assert f"https://github.com/apps/{APPS[role]}/installations/new" in world.opened
    # The consent comes after the summary, and the login is shown at once.
    assert text.index("On GitHub, in acme/widgets, init will") < text.index("Change acme/widgets")
    assert "Its login is acme-widgets-reviewer[bot]" in text
    # Only what a person has to do is left.
    left = text[text.index("What is left to do") :]
    for done in ("gh label", "gh variable", "gh secret", "Install the"):
        assert done not in left
    assert f"cd {repo} && git add .agentic-ci.toml" in left
    assert "After the files are merged: add the label" in left
    assert ("In Linear, create the labels" in left) == (answers is LINEAR_ANSWERS)
    for name in re.findall(r"Written: \.github/workflows/(\S+)", text):
        assert f"{name} (" in text  # What W1 to W6 are.

    # A second run in the same place has nothing to do.
    state, files, count = _state(world), _tree(repo), len(world.writes)
    # It proposes the same mode and tracker, and has the other answers from the config.
    text = _talk(world, answers={"What should the loop do?": "", "Where are the issues?": ""})
    assert "Change acme/widgets now?" not in text and "App for this repository" not in text
    assert "Install the" not in text and "Answer:" not in text
    assert (_state(world), _tree(repo), len(world.writes)) == (state, files, count)
    assert world.apps_created == len(roles)


def test_mode_and_tracker_can_be_given(world: World, repo: Path) -> None:
    text = _talk(
        world, "--mode", "review-only", *REVIEWER, *VARIABLES, answers={CONSENT: None}, code=130
    )
    assert "What should the loop do?" not in text and "LLM_BASE_URL: " not in text
    text = _talk(
        world, "--mode", "full", *REVIEWER, answers={"Where are the issues?": None}, code=130
    )
    assert "2. linear: Linear" in text and "Nothing was changed." in text
    assert world.writes == []


def test_wrong_answers_are_asked_again(world: World, repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").write_text(CI + MATRIX, encoding="utf-8")
    text = _talk(
        world,
        answers={
            "Number (Enter = review-only)": ["9", "everything", "0", "review-only"],
            "a Reviewer App for this repository already?": ["acme-reviewer", "acme-reviewer[bot]"],
            "or one name:": ["", "1,9", "1"],
            "One more": [" unit (1, x) ", ""],
            CLIENT_ID: ["has space", "Iv23abc"],
            "LLM_BASE_URL: ": ["llm.example.com", f"https://user:{SECRET[::-1]}@x.example", URL],
            "REVIEWER_MODEL: ": ["my model", "openai/other"],
            CONSENT: ["what", "Y"],
        },
    )
    assert world.variables == {
        "REVIEWER_APP_CLIENT_ID": "Iv23abc",
        "LLM_BASE_URL": URL,
        "REVIEWER_MODEL": "litellm/openai/other",
    }
    assert load_config(repo / CONFIG).checks.required == ("Tests", "unit (1, x)")
    assert text.count("That does not work: LLM_BASE_URL must be a URL") == 2
    assert text.count("Please enter numbers from 1 to 1.") == 1
    assert world.apps_created == 0
    # Of an App that init did not create, the key and the installation are left.
    left = text[text.index("What is left to do") :]
    assert "gh secret set REVIEWER_APP_PRIVATE_KEY" in left and "Install the Reviewer App" in left


def test_what_can_wait_is_left(world: World, repo: Path) -> None:
    text = _talk(world, answers={"LLM_BASE_URL: ": "", SET_SECRET: "", INSTALLED: "later"})
    left = text[text.index("What is left to do") :]
    assert "gh variable set LLM_BASE_URL --repo acme/widgets\n" in left
    assert "gh secret set LLM_API_KEY --repo acme/widgets\n" in left
    assert "https://github.com/apps/acme-widgets-reviewer/installations/new" in left
    assert set(world.secrets) == {"REVIEWER_APP_PRIVATE_KEY"}
    # The next run comes back to all three.
    text = _talk(world)
    assert text.count(INSTALLED) == 1
    assert world.variables["LLM_BASE_URL"] == URL and "LLM_API_KEY" in world.secrets
    assert world.apps_created == 1


# ---------------------------------------------------------------------------
# Consent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["", "n", "no", None, KeyboardInterrupt()])
def test_nothing_happens_without_a_yes(world: World, repo: Path, answer: Any) -> None:
    before = _tree(repo)
    code = 1 if isinstance(answer, str) else 130
    text = _talk(world, code=code, answers={CONSENT: answer})
    assert (world.writes, world.opened, _tree(repo)) == ([], [], before)
    assert not (repo / MEMORY).exists()
    if isinstance(answer, str):
        # The command in the message has all the answers.
        command = shlex.split(text.strip().splitlines()[-1])
        assert "Nothing was changed" in text
        text = _talk(world, *command[2:])
        assert "LLM_BASE_URL: " not in text and world.apps_created == 1


def test_only_files(world: World, repo: Path) -> None:
    text = _talk(world, *REVIEWER, answers={CONSENT: "f", CLIENT_ID: ""})
    assert world.writes == [] and (repo / CONFIG).is_file()
    assert "The files are written" in text and "gh label create ai-pr" in text


def test_only_files_needs_the_logins(world: World, repo: Path) -> None:
    text = _talk(world, answers={CONSENT: ["f", ""]}, code=1)
    assert "f = only" not in text and world.writes == [] and not (repo / CONFIG).exists()


@pytest.mark.parametrize("args", [[], REVIEWER, VARIABLES])
@pytest.mark.parametrize("how", ["--dry-run", "--json", "--dry-run --json", "pipe in", "pipe out"])
def test_only_apply_changes_github_without_a_question(
    world: World, repo: Path, args: list[str], how: str
) -> None:
    """The terminal has no answers, so every prompt fails the test."""
    terminal = Terminal(world, {})
    streams: dict[str, Any] = {"stdin": terminal, "stdout": terminal}
    if how == "pipe in":
        streams["stdin"] = io.StringIO("y\n" * 20)
    elif how == "pipe out":
        streams["stdout"] = io.StringIO()
    options = how.split() if how.startswith("--") else []
    code = run_cli(["init", *options, *args], stderr=io.StringIO(), **streams)
    assert code == (0 if args == REVIEWER else 3)
    assert (world.writes, world.opened, world.events) == ([], [], [])


def test_apply_excludes_dry_run(world: World, repo: Path, capsys: Any) -> None:
    assert run_cli(["init", "--apply", "--dry-run"]) == 2
    assert world.writes == []


def test_without_admin_rights_only_files(world: World, repo: Path) -> None:
    world.admin = False
    # The reason comes before all questions.
    before = _tree(repo)
    text = _talk(world, answers={"Go on?": ""}, code=1)
    assert "not an admin" in text and "Nothing was changed" in text and "ERROR" not in text
    assert "What should the loop do?" not in text and _tree(repo) == before
    text = _talk(world, answers={"Go on?": "f", "What is the login of the Reviewer": "r[bot]"})
    assert "Change acme/widgets now?" not in text
    assert world.writes == [] and (repo / CONFIG).is_file()
    (repo / CONFIG).unlink()
    data, _ = _agent(world, "--apply", *REVIEWER, code=1)
    assert data["status"] == "error" and "not an admin" in data["error"]
    assert world.writes == [] and not (repo / CONFIG).exists()


# ---------------------------------------------------------------------------
# As an agent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [[], ["--mode", "full", "--tracker", "jira", *JIRA]])
def test_apply(world: World, repo: Path, extra: list[str]) -> None:
    args = [*extra, *VARIABLES, *(["--hitl", "webhook"] if extra else [])]
    plan, _ = _agent(world, "--dry-run", *args, code=3)
    data, progress = _agent(world, "--apply", *args)
    assert list(data) == list(plan)  # The same format, see `test_json_format`.
    # The person gets the address and the time limit before anything waits for them.
    assert re.search(r"open http://127\.0\.0\.1:\d+/ in your browser", progress)
    assert "for up to" in progress
    assert data["status"] == "applied"
    assert {"kind": "app", "name": APPS["reviewer"]} in data["applied"]
    assert {"kind": "secret", "name": "REVIEWER_APP_PRIVATE_KEY"} in data["applied"]
    assert {"kind": "label", "name": "ai-pr"} in data["applied"]
    assert data["written"][0] == CONFIG and (repo / CONFIG).is_file()
    left = {(step["kind"], step["name"]): step for step in data["left"]}
    assert ("secret", "LLM_API_KEY") in left and ("app", "reviewer") in left
    assert left["app", "reviewer"]["url"].endswith("acme-widgets-reviewer/installations/new")
    assert "/apps/acme-widgets-reviewer/permissions. Then acc" in left["app", "reviewer"]["text"]
    assert left["secret", "LLM_API_KEY"]["command"].startswith("gh secret set LLM_API_KEY")
    assert not {("variable", "LLM_BASE_URL"), ("label", "ai-pr")} & left.keys()
    assert (("variable", "AGENT_MODEL") in left) == bool(extra)
    assert [step["kind"] for step in data["left"]][-2:] == ["files", "start"]
    # There is nothing more to apply. The command shows what is left for the person.
    assert data["next_command"].endswith(" --dry-run")

    count = len(world.writes)
    command = shlex.split(data["next_command"])[2:]
    for args in (command, [*command[:-1], "--apply"]):
        again, _ = _agent(world, *args)
        assert (again["applied"], again["written"], len(world.writes)) == ([], [], count)
        assert again["left"] == data["left"]
        # The values are those that were given.
        assert not any("set already" in note for note in again["notes"])


def test_apply_with_open_questions(world: World, repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").write_text(CI + MATRIX, encoding="utf-8")
    before = _tree(repo)
    data, _ = _agent(world, "--apply", code=3)
    # Not the login of the App: init would create it.
    assert [question["option"] for question in data["questions"]] == ["--check"]
    assert "--reviewer-login" not in data["next_command"]
    assert data["next_command"].endswith(" --apply")
    assert (data["status"], data["applied"], world.writes) == ("questions", [], [])
    assert _tree(repo) == before
    out = io.StringIO()
    assert run_cli(["init", "--apply"], stdin=io.StringIO(), stdout=out) == 3
    assert out.getvalue().endswith(" --apply\n") and world.writes == []


def test_apply_never_asks(world: World, repo: Path) -> None:
    terminal = Terminal(world, {})
    assert run_cli(["init", "--apply", *VARIABLES], stdin=terminal, stdout=terminal) == 0
    assert "gh secret set LLM_API_KEY" in terminal.getvalue()
    assert world.apps_created == 1 and "LLM_API_KEY" not in world.secrets


def test_nobody_creates_the_app(world: World, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world.browser_works = False
    create = functools.partial(app_manifest.create_app, urlopen=world.urlopen, timeout_s=0.2)
    monkeypatch.setattr(init_apply, "create_app", create)
    data, progress = _agent(world, "--apply", *VARIABLES, code=1)
    assert "No answer from GitHub" in data["error"] and "No answer from GitHub" in progress
    assert {"kind": "label", "name": "ai-pr"} in data["applied"]
    assert "app reviewer" in progress[progress.index("Not done") :]
    assert not (repo / CONFIG).exists()


@pytest.mark.parametrize(
    "value",
    [
        "LLM_API_KEY=" + SECRET,
        SECRET,
        "LLM_BASE_URL=" + SECRET,
        f"LLM_BASE_URL=https://x.example/?key={SECRET}",
        f"LLM_BASE_URL=https://user:{SECRET}@x.example",
        "REVIEWER_MODEL=" + SECRET,
        "REVIEWER_APP_CLIENT_ID=" + SECRET,
        f"REVIEWER_APP_CLIENT_ID=ghp_{SECRET}",
        f"REVIEWER_APP_CLIENT_ID=-----BEGIN KEY-----\n{SECRET}",
        "AGENT_MODEL=litellm/x",  # Not in this mode.
    ],
)
def test_variables_take_no_secret(world: World, repo: Path, value: str) -> None:
    data, _ = _agent(world, "--apply", "--variable", value, code=1)
    assert data["status"] == "error" and world.writes == []


# ---------------------------------------------------------------------------
# What exists is not changed
# ---------------------------------------------------------------------------


def test_existing_things_are_untouched(world: World, repo: Path) -> None:
    world.labels |= {"AI-PR": ("123456", "ours"), "needs-human": ("654321", "ours too")}
    world.variables = {"LLM_BASE_URL": "https://old.example"}
    world.secrets = {"LLM_API_KEY": "old"}
    before = _state(world)
    data, _ = _agent(world, "--apply", *VARIABLES)
    assert before["labels"].items() <= world.labels.items() and "ai-pr" not in world.labels
    assert world.variables["LLM_BASE_URL"] == "https://old.example"
    assert world.secrets["LLM_API_KEY"] == "old"
    touched = {args[2] for args in world.writes}
    assert not touched & {"ai-pr", "needs-human", "LLM_BASE_URL", "LLM_API_KEY"}
    # REVIEWER_MODEL was set by this run.
    (note,) = (note for note in data["notes"] if "set already" in note)
    assert note.startswith("LLM_BASE_URL is set already, to another value than the given one")
    assert note.endswith(f"gh variable set LLM_BASE_URL --repo acme/widgets --body {URL}")
    assert "old.example" not in note


def test_shared_value_cannot_be_compared(world: World, repo: Path) -> None:
    world.shared = ["LLM_BASE_URL"]
    data, _ = _agent(world, "--apply", *VARIABLES)
    (note,) = (note for note in data["notes"] if "set already" in note)
    assert note.startswith("LLM_BASE_URL is set") and "could not be compared" in note


def test_set_after_the_plan_was_made(world: World, repo: Path, monkeypatch: Any) -> None:
    summary = init_apply._summary

    def someone_is_faster(*args: Any) -> str:
        world.labels["Ai-Pr"] = ("123456", "theirs")
        world.variables["LLM_BASE_URL"] = "https://theirs.example"
        world.secrets["LLM_API_KEY"] = "theirs"
        return summary(*args)

    monkeypatch.setattr(init_apply, "_summary", someone_is_faster)
    text = _talk(world)
    for name in ("ai-pr", "LLM_BASE_URL", "LLM_API_KEY"):
        assert f"Done: label {name}\n" not in text and f" set {name} " not in text
    assert "gh label create" not in text
    assert world.labels["Ai-Pr"] == ("123456", "theirs") and "ai-pr" not in world.labels
    assert world.variables["LLM_BASE_URL"] == "https://theirs.example"
    assert world.secrets["LLM_API_KEY"] == "theirs"


@pytest.mark.parametrize("text", ["mine\n", "[bots]\nreviewer_login = 'mine[bot]'\n", "bots = 1"])
def test_config_of_the_user_stops_before_all_questions(world: World, repo: Path, text: str) -> None:
    """init could not write the login of a new App, so the App would be of no use."""
    (repo / CONFIG).write_text(text, encoding="utf-8")
    data, _ = _agent(world, "--apply", *VARIABLES, code=1)
    assert f"{CONFIG}: exists" in data["error"]
    # The terminal has no answer to any other question.
    terminal = Terminal(world, {"What should the loop do?": "2"})
    err = io.StringIO()
    assert run_cli(["init"], stdin=terminal, stdout=terminal, stderr=err) == 1
    assert f"git rm {CONFIG}\n" in err.getvalue()
    assert world.writes == [] and (repo / CONFIG).read_text() == text


def test_no_app_if_its_client_id_is_given(world: World, repo: Path) -> None:
    data, _ = _agent(world, "--apply", "--variable", "REVIEWER_APP_CLIENT_ID=Iv23mine", code=3)
    assert [question["option"] for question in data["questions"]] == ["--reviewer-login"]
    assert "REVIEWER_APP_CLIENT_ID=Iv23mine" in data["next_command"] and world.writes == []
    assert "with the permissions contents: read, " in data["questions"][0]["text"]


def test_what_the_organization_shares_is_there(world: World, repo: Path) -> None:
    world.shared = ["LLM_BASE_URL", "REVIEWER_MODEL"]
    text = _talk(world)
    assert "LLM_BASE_URL: " not in text and "REVIEWER_MODEL: " not in text
    assert world.variables.keys() == {"REVIEWER_APP_CLIENT_ID"}


@pytest.mark.parametrize("name", ["REVIEWER_APP_CLIENT_ID", "REVIEWER_APP_PRIVATE_KEY"])
def test_no_second_app_for_existing_settings(world: World, repo: Path, name: str) -> None:
    kind = world.variables if name.endswith("ID") else world.secrets
    kind[name] = "old"
    data, _ = _agent(world, "--apply", *VARIABLES, code=3)
    assert [question["option"] for question in data["questions"]] == ["--reviewer-login"]
    assert world.writes == []


# ---------------------------------------------------------------------------
# Interrupted, or partly failed
# ---------------------------------------------------------------------------


def _events_after_consent(world: World) -> list[int]:
    start = world.events.index(f"prompt {CONSENT}") + 1
    # One label stands for all of them.
    return [
        point
        for point, name in enumerate(world.events)
        if point >= start and ("label" not in name or "ai-pr" in name)
    ]


def test_ctrl_c_at_every_point(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before and after each change, and at each prompt. The second run completes the set-up."""
    monkeypatch.chdir(_make_repo(tmp_path / "whole"))
    _talk(world, answers=STANDALONE)
    points, expected = _events_after_consent(world), _state(world)
    files = _tree(Path.cwd())
    assert len(points) > 20
    for point in points:
        name = world.events[point]
        second = World()
        second.interrupt_at = point
        _connect(second, monkeypatch)
        monkeypatch.chdir(_make_repo(tmp_path / str(point)))
        # Ctrl-C while the key of a new App is stored leads to a question instead.
        is_key = re.fullmatch(r"(before|after) \w+ \w+_APP_\w+", name)
        text = _talk(
            second, code=0 if is_key else 130 if "key of" not in name else 1, answers=STANDALONE
        )
        assert second.events[point] == name
        if is_key:
            assert "interrupted" in text and "Try again now?" in text, name
        else:
            assert "Stopped: " in text and "To go on, run" in text, name
            stopped = text[text.index("Stopped: ") :]
            for change in second.writes:
                # Everything that was started is either done or named as unsure.
                assert f"{change[0]} {change[2]}" in stopped.split("Not done:")[0], name
        if "key of" in name:
            # The App exists, but its key never arrived. Only the user can delete it.
            assert "delete it there" in text
            second.apps.popitem()
            second.apps_created -= 1
        command = ["init"] if is_key else shlex.split(text.strip().splitlines()[-1])[1:]
        # Both the command in the message and the plain one go on.
        args = command[1:] if point % 2 else []
        _talk(second, *args, answers=STANDALONE)
        state = _state(second)
        if "key of" in name:  # The App that replaces the lost one has another client ID.
            assert state["variables"].keys() == expected["variables"].keys()
            state["variables"] = expected["variables"]
        assert state == expected, name
        assert second.apps_created == 2, name
        assert _tree(Path.cwd()) == files, name


def test_ctrl_c_while_waiting_for_the_app(
    world: World, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(init_apply, "create_app", interrupted)
        text = _talk(world, code=130)
    # Perhaps the user had just created it, so the message says where to look.
    page = "https://github.com/organizations/acme/settings/apps"
    assert f"If {page} lists a new Reviewer App, delete it there first" in text
    assert "app reviewer" not in text[text.index("Stopped: ") :]
    _talk(world)
    assert world.apps_created == 1


@pytest.mark.parametrize("answer", [KeyboardInterrupt(), None])
def test_ctrl_c_during_the_questions(world: World, repo: Path, answer: Any) -> None:
    answers = {"REVIEWER_MODEL: ": answer, CLIENT_ID: "Iv23abc"}
    text = _talk(world, *REVIEWER, answers=answers, code=130)
    assert "Nothing was changed." in text and world.writes == []
    command = shlex.split(text.strip().splitlines()[-1])
    assert command[2:] == ["--mode", "review-only", *REVIEWER] + [
        *("--variable", "REVIEWER_APP_CLIENT_ID=Iv23abc"),
        *("--variable", f"LLM_BASE_URL={URL}"),
    ]


def test_key_that_is_not_stored(world: World, repo: Path) -> None:
    """The dangerous gap: the App exists, and its key is lost."""
    world.failures["REVIEWER_APP_PRIVATE_KEY"] = ["HTTP 403"] * 3
    text = _talk(world, answers={TRY_AGAIN: "n"}, code=1)
    assert "app acme-widgets-reviewer" in text and "Not done: secret REVIEWER_APP_PRIV" in text
    assert "generate a new one" in text
    # The next run knows the App, stores its client ID, and says how to get a key.
    text = _talk(world)
    assert world.apps_created == 1
    assert world.variables["REVIEWER_APP_CLIENT_ID"] == "Iv23app1"
    left = text[text.index("What is left to do") :]
    page = "https://github.com/organizations/acme/settings/apps/acme-widgets-reviewer"
    assert f"generate a new one at {page}\n" in left
    assert load_config(repo / CONFIG).bots.reviewer_login == "acme-widgets-reviewer[bot]"


def test_key_that_is_stored_later(world: World, repo: Path) -> None:
    world.failures["REVIEWER_APP_PRIVATE_KEY"] = ["HTTP 403"] * 5
    _talk(world, answers={TRY_AGAIN: ["y"]})
    assert world.apps_created == 1 and SECRET in world.secrets["REVIEWER_APP_PRIVATE_KEY"]


def test_agent_with_a_key_that_is_not_stored(world: World, repo: Path) -> None:
    world.failures["REVIEWER_APP_PRIVATE_KEY"] = ["HTTP 403"] * 3
    data, _ = _agent(world, "--apply", *VARIABLES, code=1)
    assert "HTTP 403" in data["error"]
    assert {"kind": "app", "name": APPS["reviewer"]} in data["applied"]
    assert "--reviewer-login 'acme-widgets-reviewer[bot]'" in data["next_command"]
    assert "secret REVIEWER" not in str(data["applied"])
    assert ("secret", "REVIEWER_APP_PRIVATE_KEY") in {(s["kind"], s["name"]) for s in data["left"]}
    _agent(world, "--apply", *VARIABLES)
    assert world.apps_created == 1


def test_deleted_app_is_created_again(world: World, repo: Path) -> None:
    world.failures["REVIEWER_APP_PRIVATE_KEY"] = ["HTTP 403"] * 3
    _agent(world, "--apply", *VARIABLES, code=1)
    world.apps.clear()
    _agent(world, "--apply", *VARIABLES)
    assert world.apps_created == 2 and world.variables["REVIEWER_APP_CLIENT_ID"] == "Iv23app2"


def test_app_that_cannot_be_looked_up_is_not_created_again(world: World, repo: Path) -> None:
    world.failures["REVIEWER_APP_PRIVATE_KEY"] = ["HTTP 403"] * 3
    _agent(world, "--apply", *VARIABLES, code=1)
    world.apps_error = "gh: Server Error (HTTP 502)"
    _agent(world, "--apply", *VARIABLES)
    assert world.apps_created == 1 and world.variables["REVIEWER_APP_CLIENT_ID"] == "Iv23app1"


def _start_over(repo: Path) -> None:
    """Delete the files, as init says, to let it write others."""
    (repo / CONFIG).unlink()
    for path in (repo / WORKFLOWS).iterdir():
        if path.name != "ci.yml":
            path.unlink()


def test_worker_app_gets_the_permission_for_the_poller(world: World, repo: Path) -> None:
    _talk(world, answers=STANDALONE)
    _start_over(repo)
    answers = LINEAR_ANSWERS | {INSTALLED: "later"}
    page = "https://github.com/organizations/acme/settings/apps/acme-widgets-worker/permissions"
    text = _talk(world, answers=answers)
    assert "give the App more permissions: worker" in text and "to install the App" not in text
    assert f"The Worker App needs more permissions: open {page}\nSet actions: write, and" in text
    # Left for later, it is still among the steps, and the next run comes back to it.
    assert "actions: write" in text[text.index("What is left to do") :]
    _start_over(repo)
    text = _talk(world, answers=LINEAR_ANSWERS)
    assert text.count(INSTALLED) == 1 and world.opened[-1] == page
    assert "actions: write" not in text[text.index("What is left to do") :]
    # What an App has too much is no reason to come back.
    _start_over(repo)
    assert "more permissions" not in _talk(world, answers=STANDALONE)
    assert world.apps_created == 2


def test_replaced_app_has_to_be_installed(world: World, repo: Path) -> None:
    _talk(world)
    # With an App that init did not create.
    _start_over(repo)
    world.variables["REVIEWER_APP_CLIENT_ID"] = "Iv23mine"
    data, _ = _agent(world, "--apply", *REVIEWER)
    assert "Install the Reviewer App acme-reviewer on" in str(data["left"])
    # With a new one from init.
    _start_over(repo)
    world.variables.clear()
    world.secrets.clear()
    world.apps.clear()
    text = _talk(world, answers={INSTALLED: "later"})
    assert world.apps_created == 2
    assert "Install the Reviewer App acme-widgets-reviewer" in text[text.index("What is left") :]


@pytest.mark.parametrize("mode", list(init.MODES))
def test_second_run_proposes_the_same_mode(world: World, repo: Path, mode: str) -> None:
    _talk(world, "--mode", mode, answers={"Where are the issues?": ""})
    text = _talk(world, answers={"Where are the issues?": ""})
    assert f"Number (Enter = {mode}):" in text and "All files are there already" in text


def test_several_checks_in_one_answer(world: World, repo: Path) -> None:
    ci = CI + "  lint:\n    name: Lint\n    runs-on: x\n  e2e:\n    name: 1,2\n    runs-on: x\n"
    (repo / WORKFLOWS / "ci.yml").write_text(ci + MATRIX, encoding="utf-8")
    _talk(world, answers={"or one name:": "1, 3", "One more": ""})
    assert load_config(repo / CONFIG).checks.required == ("Tests", "1,2")


def test_a_number_can_be_the_name_of_a_check(world: World, repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").unlink()
    _talk(world, answers={"Name:": "18", "One more": ""})
    assert load_config(repo / CONFIG).checks.required == ("18",)


def _template(repo: Path, content: Any) -> None:
    (repo / ".opencode").mkdir(exist_ok=True)
    (repo / init.OPENCODE_TEMPLATE).write_text(json.dumps(content))


@pytest.mark.parametrize(
    ("template", "typed", "model"),
    [
        (None, ["openai/other"], "litellm/openai/other"),
        (None, ["litellm/other"], "litellm/other"),
        ({"providers": {"acme": {}}}, ["x"], "acme/x"),
        ({"providers": {"acme": {}}}, ["acme/x"], "acme/x"),
        ({"providers": {"acme": {}}}, [""], None),  # There is no default to propose.
        ({"providers": {"acme": {}, "litellm": {}}}, [""], "litellm/glm-5.3-flash"),
        ({"providers": {"acme": {}, "b": {}}}, ["x", "openai/x", "b/x"], "b/x"),
    ],
)
def test_provider_of_the_model(
    world: World, repo: Path, template: Any, typed: list[str], model: str | None
) -> None:
    """`run-agent` stops if the template does not have the provider."""
    if template:
        _template(repo, template)
    else:  # Then the built-in template counts, whatever else the folder has.
        (repo / ".opencode").mkdir()
    text = _talk(world, answers={"REVIEWER_MODEL: ": typed})
    assert world.variables.get("REVIEWER_MODEL") == model
    if len(typed) > 1:
        assert "as acme/<its name at your endpoint> or b/<its name at your endpoint>." in text
        assert "REVIEWER_MODEL must be <provider>/<model>" in text
        assert "REVIEWER_MODEL must start with acme/ or b/, because" in text


def test_provider_of_a_given_model(world: World, repo: Path) -> None:
    model = ["--variable", "REVIEWER_MODEL=openai/x"]
    data, _ = _agent(world, "--apply", *model, code=1)
    assert "must start with litellm/, because" in data["error"] and world.writes == []
    _template(repo, {"providers": {"openai": {}}})
    assert _agent(world, "--apply", *model)[0]["status"] == "applied"


@pytest.mark.parametrize(
    ("reviewer", "shared", "default"),
    [
        ("litellm/mine", [], "litellm/mine"),
        # A default that init refuses would come again and again.
        ("mine", [], None),
        ("openai/mine", [], None),
        ("litellm/mine#high", [], None),
        (None, ["REVIEWER_MODEL"], None),  # The value is not known.
    ],
)
def test_worker_gets_the_model_of_the_reviewer(
    world: World, repo: Path, reviewer: str | None, shared: list[str], default: str | None
) -> None:
    """When fixes are added to a review-only set-up, that model is only on GitHub."""
    world.shared = shared
    if reviewer:
        world.variables["REVIEWER_MODEL"] = reviewer
    text = _talk(world, answers=STANDALONE)
    assert world.variables.get("AGENT_MODEL") == default
    hint = f"{default}, if your endpoint has it" if default else "later"
    assert f"Value (Enter = {hint}):" in text[text.index("AGENT_MODEL: ") :]


def test_gh_after_ctrl_c_at_its_prompt(world: World, repo: Path) -> None:
    """It skips this secret. After an error, the question comes again."""
    world.failures = {"LLM_API_KEY": ["2"]}
    text = _talk(world, answers={SET_SECRET: ["y"]})
    assert text.index("press Ctrl-C") < text.index(SET_SECRET)
    assert "gh secret set LLM_API_KEY" in text[text.index("What is left to do") :]
    world.failures = {"LLM_API_KEY": ["1"]}
    _talk(world, answers={SET_SECRET: ["y", "yes"]})
    assert "LLM_API_KEY" in world.secrets


def test_gh_that_does_not_ask(world: World, repo: Path) -> None:
    """It would show the secret, and wait for more than Enter."""
    world.prompt = "disabled"
    world.secrets["LLM_API_KEY"] = "there"
    assert "gh config set" not in _talk(world)
    del world.secrets["LLM_API_KEY"]
    text = _talk(world)
    assert SET_SECRET not in text and "gh config set prompt enabled" in text
    assert "gh secret set LLM_API_KEY" in text[text.index("What is left to do") :]


@pytest.fixture
def origin(repo: Path, tmp_path: Path) -> Path:
    """A real remote, with the first commit of `repo`."""
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    _git(repo, "config", "remote.origin.pushurl", "../origin.git")
    for name in ("name", "email"):
        _git(repo, "config", f"user.{name}", "t@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "push", "-q", "origin", "main")
    return tmp_path / "origin.git"


def _paste(text: str, start: str, origin: Path, *, code: int = 0) -> None:
    """Run the command that init printed, in the current folder."""
    (command,) = {line.strip() for line in text.splitlines() if start in line}
    _git(Path.cwd(), "remote", "set-url", "origin", str(origin))
    assert subprocess.run(command, shell=True, capture_output=True).returncode == code
    _git(Path.cwd(), "remote", "set-url", "origin", "https://github.com/acme/widgets.git")


def _merge(origin: Path, branch: str) -> None:
    """What "Squash and merge" does on GitHub. The user's clone does not know about it yet."""
    clone = origin.with_name(f"merge-{branch}")
    _git(origin.parent, "clone", "-q", str(origin), str(clone))
    _git(clone, "merge", "-q", "--squash", f"origin/{branch}")
    _git(clone, "commit", "-q", "-m", branch)
    _git(clone, "push", "-q", "origin", "main")


def _files_step(world: World) -> Any:
    """The step about the files, or None."""
    steps = [step for step in _agent(world, "--apply")[0]["left"] if step["kind"] == "files"]
    return steps[0] if steps else None


def _on_main(origin: Path, path: str = "") -> str:
    """A file on the default branch of the remote, or the names of the files there."""
    args = ["show", f"main:{path}"] if path else ["ls-tree", "-r", "--name-only", "main"]
    result = subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True, text=True)
    return result.stdout


def _ship(text: str, origin: Path, branch: str, *, new: bool = True) -> None:
    """Do what the step says: add the files with the command, commit, and push."""
    _paste(text, "git add", origin)
    root = Path.cwd()
    if new:
        _git(root, "switch", "-q", "-c", branch)
    _git(root, "commit", "-q", "-m", "Set up the loop")
    _git(root, "push", "-q", "origin", branch)


def _pull(repo: Path, origin: Path) -> None:
    _git(repo, "switch", "-q", "main")
    _git(repo, "pull", "-q", "--ff-only", str(origin), "main:refs/remotes/origin/main")


def test_from_mode_to_mode(
    world: World, repo: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user follows every text literally, and works in a subfolder."""
    (repo / "docs").mkdir()
    monkeypatch.chdir(repo / "docs")
    rounds: list[tuple[str, dict[str, Any]]] = [
        ("review-only", {}),
        ("standalone-review", STANDALONE),
        ("full", LINEAR_ANSWERS),
        ("review-only", {"What should the loop do?": "1"}),
    ]
    for number, (mode, answers) in enumerate(rounds, 1):
        if number > 1:
            # It stops before any question but those about the mode, and lists all files.
            first = ("What should the loop do?", "Where are the issues?")
            terminal = Terminal(world, {k: v for k, v in answers.items() if k in first})
            err = io.StringIO()
            assert run_cli(["init"], stdin=terminal, stdout=terminal, stderr=err) == 1
            assert f"{CONFIG}: exists, with other content" in err.getvalue()
            _paste(err.getvalue(), "git rm", origin)
        text = _talk(world, answers=answers)
        # Settings that the user has added must not get lost.
        assert ("had settings of your own, put them back" in text) == (number > 1)
        # The second change comes while the pull request of the first one is open.
        branch = "one" if number < 3 else f"branch-{number}"
        _ship(text, origin, branch, new=number != 2)
        if number > 1:
            _merge(origin, branch)
            _pull(repo, origin)
            files = {f"{WORKFLOWS}/{name}" for name in init._templates(mode)}
            assert set(_on_main(origin).split()) == {CONFIG, f"{WORKFLOWS}/ci.yml"} | files
            assert _on_main(origin, CONFIG) == (repo / CONFIG).read_text()
    assert world.apps_created == 2


CALLER = f"{WORKFLOWS}/pr-approved.yml"
ADD, PUSH, NOTHING, ELSEWHERE = "git add", "are committed, but not on main", "", "has a set-up that"


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        ("", ADD),
        ("git add .", ADD),
        ("git add .; git switch -q -c x; git commit -qm x", PUSH),
        ("git add .; git switch -q -c x; git commit -qm x; git switch -q main", ELSEWHERE),
        ("git add .; git commit -qm x", PUSH),  # On the default branch.
        ("git add .; git switch -q --detach; git commit -qm x", PUSH),
        (f"git add {CONFIG}; git commit -qm x", ADD),
        ("SHIP", PUSH),
        ("SHIP; git switch -q main", ELSEWHERE),
        ("SHIP; git switch -q main; git branch -qD x", ELSEWHERE),  # Another clone.
        ("SHIP; git switch -q --detach HEAD~1", ELSEWHERE),
        ("SHIP; git reset -q HEAD~1", ADD),
        (f"echo > {WORKFLOWS}/issue-to-pr.yml; SHIP; git rm -q {WORKFLOWS}/issue-to-pr.yml", ADD),
        (f"echo > {WORKFLOWS}/issue-to-pr.yml; SHIP; rm {WORKFLOWS}/issue-to-pr.yml", ADD),
        (f"SHIP; echo '# mine' >> {CONFIG}", ADD),
        (f"SHIP; echo '# mine' >> {CONFIG}; git add .", ADD),
        ("SHIP; MERGE", PUSH),
        ("SHIP; MERGE; git switch -q main", ELSEWHERE),
        ("SHIP; MERGE; FETCH", NOTHING),
        ("SHIP; MERGE; FETCH; git switch -q main", ELSEWHERE),
        ("SHIP; MERGE; FETCH; git switch -q main; git merge -q origin/main", NOTHING),
        ("SHIP; MERGE; FETCH; git switch -q --detach origin/main", NOTHING),
        # Then the mode is changed, or the set-up is removed for good.
        (f"SHIP; MERGE; FETCH; git switch -q --detach origin/main; git rm -q {CONFIG}", ADD),
    ],
)
def test_second_run(world: World, repo: Path, origin: Path, commands: str, expected: str) -> None:
    """In every state that the files can have in git, the step is right, and changes nothing."""
    _agent(world, "--apply", "--mode", "standalone-review", *VARIABLES)
    steps = {
        "SHIP": "git add .; git switch -q -c x; git commit -qm x; git push -q origin x",
        "FETCH": "git fetch -q ../origin.git main:refs/remotes/origin/main",
        "MERGE": "git clone -q ../origin.git ../m; cd ../m; git merge -q --squash origin/x; "
        "git commit -qm x; git push -q origin main; cd -",
    }
    for name, command in steps.items():
        commands = commands.replace(name, command)
    subprocess.run(["bash", "-ec", commands], check=True)

    if expected == ELSEWHERE:
        before = _tree(repo)
        error = _agent(world, "--apply", code=1)[0]["error"]
        assert ELSEWHERE in error and error.endswith("pass --mode.")
        question = "Make a new set-up on this branch?"
        text = _talk(world, answers={question: ""}, code=1)
        assert ELSEWHERE in text and "Nothing was changed" in text and "ERROR" not in text
        assert _tree(repo) == before  # An agent does not get the files of another mode.
        # Each way to go on works.
        if "merge" not in commands:
            subprocess.run(error.split("`")[1], shell=True, check=True, capture_output=True)
            assert _agent(world, "--dry-run")[0]["mode"] == "standalone-review"
            _git(repo, "checkout", "-q", "-")
        if "MERGE" in commands or "merge" in commands:
            mode = ["--mode", "standalone-review"]
            data, _ = _agent(world, "--dry-run", *mode)
            assert any(ELSEWHERE in note for note in data["notes"])
            assert question not in _talk(world, *mode)
        else:
            assert "Commit these files" in _talk(world, answers=STANDALONE | {question: "y"})
        assert (repo / CONFIG).exists() and "issue-to-pr" not in str(_tree(repo))
        return
    data, _ = _agent(world, "--apply")
    found = [step for step in data["left"] if step["kind"] == "files"]
    assert data["mode"] == "standalone-review"
    assert [step["text"] for step in found if expected in step["text"] + step["command"]] == [
        step["text"] for step in found
    ] and bool(found) == bool(expected)
    if expected == ADD:
        subprocess.run(found[0]["command"], shell=True, check=True)
        # There is nothing to commit if they are as before.
        commit = "git diff --cached --quiet || git commit -qm y"
        subprocess.run(["bash", "-ec", commit], check=True, capture_output=True)
    else:
        assert not any(step["command"] for step in found)
    # Whatever the state was, the commit has the whole set-up now.
    files = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.split()
    loop = {CONFIG, *(f"{WORKFLOWS}/{name}" for name in init.WORKFLOWS)}
    assert {file["path"] for file in data["files"]} == set(files) & loop
    assert not [s for s in _agent(world)[0]["left"] if s["kind"] == "files" and s["command"]]


@pytest.mark.parametrize("before", ["git add .", "git add .; git commit -qm x; echo >> $0"])
def test_smaller_mode_after_deleting_by_hand(world: World, repo: Path, before: str) -> None:
    """`git rm` refuses these files. If one of them stayed, its part of the loop would run."""
    _agent(world, "--apply", "--mode", "full")
    subprocess.run(["bash", "-ec", before, CONFIG], check=True)
    error = _agent(world, "--mode", "review-only", code=1)[0]["error"]
    remove = next(line for line in error.splitlines() if "git rm" in line)
    assert subprocess.run(remove, shell=True, capture_output=True).returncode == 1
    subprocess.run(remove.replace("git rm", "rm"), shell=True, check=True)
    for how in ("--dry-run", "--apply"):
        data, _ = _agent(world, how, "--mode", "review-only")
        (step,) = (step for step in data["left"] if step["kind"] == "files")
        names = step["command"].split()
        assert len(names) == len(set(names))
    subprocess.run(step["command"], shell=True, check=True)
    _git(repo, "commit", "-q", "-m", "y")
    result = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True)
    assert {file["path"] for file in data["files"]} == set(result.stdout.split()) - {
        f"{WORKFLOWS}/ci.yml"
    }


@pytest.mark.parametrize("setting", ["status.showUntrackedFiles=no", "core.excludesFile=ignored"])
def test_git_that_does_not_show_new_files(world: World, repo: Path, setting: str) -> None:
    _git(repo, "config", *setting.split("="))
    (repo / "ignored").write_text(".agentic-ci.toml\n")
    data, _ = _agent(world, "--apply", *VARIABLES)
    (step,) = (step for step in data["left"] if step["kind"] == "files")
    assert CONFIG in step["command"]
    ignored = setting.startswith("core")
    reason = f"because git ignores {CONFIG}"
    assert ("git add -f " in step["command"]) == step["text"].endswith(reason) == ignored
    _git(repo, "add", "-f", WORKFLOWS)
    _git(repo, "commit", "-q", "-m", "x")
    for expected in (ADD, PUSH):
        data, _ = _agent(world, "--apply", *VARIABLES)
        (step,) = (step for step in data["left"] if step["kind"] == "files")
        assert expected in step["text"] + step["command"]
        if expected == ADD:
            subprocess.run(step["command"], shell=True, check=True)
            _git(repo, "commit", "-q", "-m", "y")


OPENCODE = set(init.OPENCODE_FILES)


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        ("COPY", OPENCODE),
        ("COPY; echo .opencode/ > .gitignore", OPENCODE),
        ("COPY; echo '*.template.json' > .gitignore", OPENCODE),
        ("COPY; echo node_modules > .opencode/.gitignore", OPENCODE),
        ("COPY; rm .opencode/agents/worker.md", OPENCODE - {".opencode/agents/worker.md"}),
        # The team uses OpenCode, so init writes what its folder lacks.
        ("git add .opencode", REVIEWER_FILES),
        ("git add .opencode; echo .opencode/ > .gitignore", REVIEWER_FILES),
        ("git add .opencode; COPY; rm $0", OPENCODE - {init.OPENCODE_TEMPLATE}),
        (
            "COPY; mv .opencode/agents mine; git add mine; ln -s ../mine .opencode/agents",
            {path for path in OPENCODE if "/agents/" not in path} | {".opencode/agents"},
        ),
        # Behind two links, git takes only the first.
        (
            "COPY; mv .opencode ours; mkdir mine; (cd mine; ln -s ../ours/* .); "
            "ln -s mine .opencode; git add mine ours",
            {".opencode"},
        ),
        # The user's own OpenCode, which has nothing to do with the loop.
        ("", set()),
        ("echo .opencode > .gitignore", set()),
        ("COPY; rm $0", set()),
    ],
)
def test_own_opencode_folder_gets_committed(
    world: World, repo: Path, origin: Path, commands: str, expected: set[str]
) -> None:
    """Without it on the default branch, `run-agent` takes the built-in one, without the limits."""
    mine = {".opencode/opencode.json", ".opencode/node_modules/x/index.js"}
    for path in mine:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("mine")
    copy = f"cp -r {shlex.quote(str(ROOT / '.opencode'))} ."
    commands = commands.replace("COPY", copy)
    subprocess.run(["bash", "-ec", commands, init.OPENCODE_TEMPLATE], check=True)
    team = mine if commands.startswith("git add .opencode") else set()
    text = _talk(world)
    assert ("The files in .opencode belong to the set-up: on main," in text) == bool(expected)
    ignored = "> .gitignore" in commands and bool(expected)
    reason = "The command needs `-f`, because git ignores .opencode/"
    assert (reason in text) == ("git add -f " in text) == ignored
    assert "settings of your own" not in text
    _ship(text, origin, "one")
    _merge(origin, "one")
    _pull(repo, origin)
    on_main = {path for path in _on_main(origin).split() if path.startswith(".opencode")}
    assert on_main == expected | team
    assert _files_step(world) is None


@pytest.mark.parametrize("ignored", ["", ".opencode/"])
def test_own_opencode_folder_that_changes_later(
    world: World, repo: Path, origin: Path, ignored: str
) -> None:
    (repo / ".git" / "info" / "exclude").write_text(ignored)
    text = _talk(world)
    assert ".opencode" not in text
    _ship(text, origin, "one")
    _merge(origin, "one")
    _pull(repo, origin)
    # After the first reviews, the user finds that the model needs limits. Then changes them, and
    # later goes back to the built-in folder.
    shutil.copytree(ROOT / ".opencode", repo / ".opencode")
    for number in (2, 3, 4):
        text = _talk(world)
        assert "The files in .opencode belong to the set-up" in text
        assert "settings of your own" not in text  # init did not write these.
        _ship(text, origin, f"branch-{number}")
        if number < 4:  # After that, git has nothing left that init would know.
            assert PUSH in str(_files_step(world))
        _merge(origin, f"branch-{number}")
        _pull(repo, origin)
        (repo / ".opencode").mkdir(exist_ok=True)
        (repo / ".opencode" / "mine.md").touch()  # Not our business.
        assert _files_step(world) is None
        if number == 2:
            (repo / init.OPENCODE_TEMPLATE).write_text('{"providers": {"litellm": {}}}')
        elif number == 3:
            shutil.rmtree(repo / ".opencode")
    assert ".opencode" not in _on_main(origin)


def test_team_that_uses_opencode(world: World, repo: Path, origin: Path) -> None:
    """Without the agents on the default branch, each run ends with "Agent not found"."""
    (repo / ".opencode" / "agents").mkdir(parents=True)
    (repo / ".opencode" / "agents" / "docs.md").write_text("mine")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "OpenCode")
    _git(repo, "push", "-q", "origin", "main")
    expected = {".opencode/agents/docs.md"}
    for branch, answers, new in (
        ("one", {}, REVIEWER_FILES),
        ("two", STANDALONE, WORKER_FILES),
    ):
        if branch == "two":
            _paste(
                _agent(world, "--mode", "standalone-review", code=1)[0]["error"], "git rm", origin
            )
        text = _talk(world, answers=answers)
        for path in new:
            # Once before the consent, and once in the list of what was written.
            line = f"{path} (the loop needs it in your .opencode folder)"
            assert text.count(line) == 2 and text.index(line) < text.index(CONSENT)
        _ship(text, origin, branch)
        _merge(origin, branch)
        _pull(repo, origin)
        expected |= new
        on_main = _on_main(origin).split()
        assert {path for path in on_main if path.startswith(".opencode/")} == expected
        data, _ = _agent(world, "--apply")
        assert data["written"] == [] and _files_step(world) is None
    assert _on_main(origin, ".opencode/agents/docs.md") == "mine"


def test_team_with_agents_of_its_own(world: World, repo: Path, origin: Path) -> None:
    """The loop runs them, and one without a shell cannot submit a review. Nothing else says so."""
    agents = {role: repo / ".opencode" / "agents" / f"{role}.md" for role in APPS}
    agents["reviewer"].parent.mkdir(parents=True)
    for path in agents.values():
        path.write_text("---\ntools: {bash: false}\n---\nmine")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "OpenCode")
    _git(repo, "push", "-q", "origin", "main")
    warning = (
        "The loop will use your own .opencode/agents/reviewer.md. Make sure that the agent can"
    )
    text = _talk(world)
    assert warning in text[text.index("What is left to do") :] and text.count(warning) == 1
    assert "submit a review. To use ours instead, rename yours and start again\n" in text
    assert warning in _files_step(world)["text"]
    _ship(text, origin, "one")
    _merge(origin, "one")
    _pull(repo, origin)
    assert _files_step(world) is None  # It does not come again.

    _paste(_agent(world, "--mode", "standalone-review", code=1)[0]["error"], "git rm", origin)
    data, _ = _agent(world, "--dry-run", "--mode", "standalone-review", code=3)
    both = "your own .opencode/agents/reviewer.md, .opencode/agents/worker.md. Make"
    assert both in str(data["left"])
    for path in agents.values():
        path.rename(path.with_name(f"our-{path.name}"))
    text = _talk(world, answers=STANDALONE)
    assert "will use your own" not in text
    _ship(text, origin, "two")
    for role in APPS:
        name = f".opencode/agents/{role}.md"
        shown = subprocess.run(["git", "show", f"two:{name}"], capture_output=True, check=True)
        assert shown.stdout == (ROOT / name).read_bytes()


def test_git_variables_of_a_hook(world: World, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "docs").mkdir()
    monkeypatch.chdir(repo / "docs")
    before = os.environ.copy()
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo / "docs"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / "none"))
    data, _ = _agent(world, "--apply", *VARIABLES)
    assert data["directory"] == str(repo) and (repo / CONFIG).is_file()
    assert not list((repo / "docs").iterdir()) and data["checks"]["required"] == ["Tests"]
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".."], check=True, env=before)
    subprocess.run([*git, "commit", "-qm", "x"], check=True, env=before)
    assert PUSH in str(_agent(world, "--apply")[0]["left"])


@pytest.mark.skipif(sys.platform == "win32", reason="needs a script as gpg")
def test_branch_with_signed_commits(world: World, repo: Path, origin: Path) -> None:
    gpg = repo.parent / "gpg"
    gpg.write_text(
        '#!/bin/sh\ncase "$*" in\n*--verify*) echo gpg: Good signature >&2;;\n'
        "*) printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n-----END PGP SIGNATURE-----\\n'\n"
        "printf '\\n[GNUPG:] SIG_CREATED \\n' >&2;;\nesac\n"
    )
    gpg.chmod(0o755)
    for name, value in (("gpg.program", str(gpg)), ("log.showSignature", "true")):
        _git(repo, "config", name, value)
    _agent(world, "--apply", *VARIABLES)
    _git(repo, "switch", "-q", "-c", "signed")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-S", "-m", "x")
    _git(repo, "switch", "-q", "main")
    assert "The branch signed has" in _agent(world, code=1)[0]["error"]


def test_second_run_without_any_commit(world: World, repo: Path) -> None:
    login = REVIEWER[1]
    for args in (["--dry-run", "--reviewer-login", login], ["--apply"], ["--apply"]):
        data, _ = _agent(world, *args)
        (step,) = (step for step in data["left"] if step["kind"] == "files")
        assert "settings of your own" not in step["text"]  # There are no old files.
        if args == ["--apply"]:
            subprocess.run(step["command"], shell=True, check=True)
            with (repo / CONFIG).open("a") as config:
                config.write("# mine\n")


def test_set_up_that_was_removed_long_ago(world: World, repo: Path, origin: Path) -> None:
    """Old branches still have it, but they do not have to be deleted."""
    _agent(world, "--apply", *VARIABLES)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "set-up")
    _git(repo, "branch", "old")
    _git(repo, "rm", "-q", CONFIG)
    _git(repo, "commit", "-q", "-m", "no set-up")
    assert _agent(world, "--apply")[0]["written"] == [CONFIG]


JIRA_ANSWERS = {
    "What should the loop do?": "3",
    "Where are the issues?": "3",
    "What is the address of the Jira site": "https://acme.atlassian.net",
    "What is the key of the Jira project?": "PROJ",
    "Which Jira account": "712020:abc",
    "Which Jira state": "To Do",
    "noop\nNumber:": "4",
}


@pytest.mark.parametrize("answers", [{}, STANDALONE, LINEAR_ANSWERS, JIRA_ANSWERS])
def test_agent_finds_the_set_up_that_is_there(
    world: World, repo: Path, answers: dict[str, Any]
) -> None:
    """Without `--mode`, it must not get a command that removes a set-up that works."""
    mode = _agent(world, "--dry-run", code=3)[0]["mode"]
    assert mode == "review-only"
    _talk(world, answers=answers)
    data, _ = _agent(world, "--dry-run")
    assert {file["action"] for file in data["files"]} == {"unchanged"}
    expected = {LINEAR_ANSWERS["Where are the issues?"]: "linear", "3": "jira"}
    assert data["tracker"] == expected.get(answers.get("Where are the issues?", ""), "github")
    assert not [step for step in data["left"] if step["kind"] == "app"]


def test_smaller_mode_is_in_the_way_too(world: World, repo: Path) -> None:
    _talk(world, answers=STANDALONE)
    error = _agent(world, "--mode", "review-only", code=1)[0]["error"]
    assert f"{CONFIG}: exists, with other content" in error
    assert "ci-review-gate.yml: runs a part of the loop that this set-up does not have" in error


def test_ci_workflow_that_only_the_user_knows(world: World, repo: Path) -> None:
    (repo / WORKFLOWS / "ci.yml").unlink()
    names = ["--check", "External", "--ci-workflow", "Elsewhere"]
    _agent(world, "--apply", "--mode", "standalone-review", *names)
    # The config does not have it, but the config is still the one of this set-up.
    data, _ = _agent(world, code=3)
    assert [question["option"] for question in data["questions"]] == ["--ci-workflow"]
    assert data["files"][0]["action"] == "unchanged"
    # The list is complete, also with a file that cannot be compared yet.
    error = _agent(world, "--mode", "full", "--tracker", "linear", code=1)[0]["error"]
    assert "ci-review-gate.yml: may have other content" in error


def test_command_to_remove_keeps_what_is_not_committed(
    world: World, repo: Path, origin: Path
) -> None:
    _agent(world, "--apply", *VARIABLES)
    before = _tree(repo)
    error = _agent(world, "--mode", "standalone-review", code=1)[0]["error"]
    _paste(error, "git rm", origin, code=128)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "two")
    (repo / CONFIG).write_text(before[CONFIG].decode() + "# mine\n")
    _paste(error, "git rm", origin, code=1)
    assert _tree(repo).keys() == before.keys() and "# mine" in (repo / CONFIG).read_text()


def test_what_users_may_change(world: World, repo: Path) -> None:
    """init itself recommends the first two."""
    _talk(world, answers=LINEAR_ANSWERS)
    config, watchdog = repo / CONFIG, repo / WORKFLOWS / "ai-review-watchdog.yml"
    text = config.read_text().replace('"slack"\n', '"slack"\nslack_allowed_user_ids = ["U1"]\n')
    config.write_text("# mine\n" + text + "\n[pr_admission]\nmode = 'same_repo'\n")
    watchdog.write_text(watchdog.read_text().replace("*/30 * * * *", "5 * * * *"))
    data, _ = _agent(world, "--apply")
    assert {file["action"] for file in data["files"]} == {"unchanged"}
    assert data["files"][0]["content"] == config.read_text()
    assert "Content of" not in _talk(world, "--mode", "full", "--tracker", "linear")
    # These would make the plan wrong.
    for old, new in (
        ("[pr_admission]", "[labels]\nai_pr = 'x'\n[pr_admission]"),
        ('default_branch = "main"', 'default_branch = "old"'),
        ('backend = "linear"', 'backend = "jira"'),
        ("acme-widgets-worker", "other"),
    ):
        config.write_text((good := config.read_text()).replace(old, new))
        given = [] if new == "other" else ["--mode", "full", "--tracker", "linear"]
        code = 0 if new == "other" else 1
        data, _ = _agent(world, "--apply", *given, code=code)
        assert ("in the way" in data.get("error", "")) == bool(code), new
        config.write_text(good)


def test_app_that_was_deleted_later(world: World, repo: Path) -> None:
    """Its login is still in the config."""
    _agent(world, "--apply", *VARIABLES)
    world.apps.clear()
    world.secrets.clear()
    world.variables.clear()
    error = _agent(world, "--apply", *VARIABLES, code=1)[0]["error"]
    assert f"{CONFIG}: exists, with other content" in error and world.writes[-1][0] != "app"
    (repo / CONFIG).unlink()
    _agent(world, "--apply", *VARIABLES)
    assert world.apps_created == 2


def test_renamed_app_is_remembered(world: World, repo: Path) -> None:
    world.new_slug = "my-reviewer"
    _talk(world, answers={SET_SECRET: KeyboardInterrupt()}, code=130)
    assert not (repo / CONFIG).exists()
    data, _ = _agent(world, "--apply")
    assert data["apps"][0]["login"] == "my-reviewer[bot]"
    assert load_config(repo / CONFIG).bots.reviewer_login == "my-reviewer[bot]"
    assert world.apps_created == 1


def test_another_clone_finds_the_app(
    world: World, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent(world, "--apply", *VARIABLES)
    monkeypatch.chdir(_make_repo(tmp_path / "other"))
    data, _ = _agent(world, "--apply", *VARIABLES)
    assert data["apps"][0]["login"] == "acme-widgets-reviewer[bot]"
    assert world.apps_created == 1

    # But not if the App with the usual name is another one.
    monkeypatch.chdir(_make_repo(tmp_path / "third"))
    world.apps["acme-widgets-reviewer"] = "Iv23other"
    data, _ = _agent(world, "--apply", code=3)
    assert [question["option"] for question in data["questions"]] == ["--reviewer-login"]
    # Nor does the first clone trust its memory after the App was replaced.
    monkeypatch.chdir(repo)
    (repo / CONFIG).unlink()
    world.variables["REVIEWER_APP_CLIENT_ID"] = "Iv23replaced"
    assert _agent(world, code=3)[0]["apps"][0]["login"] is None


def test_memory_has_no_secret_and_is_not_committed(world: World, repo: Path) -> None:
    _agent(world, "--apply", *VARIABLES)
    assert json.loads((repo / MEMORY).read_text()) == {
        "acme/widgets": {
            "reviewer": {
                "login": "acme-widgets-reviewer[bot]",
                "client_id": "Iv23app1",
                "permissions": app_manifest.app_permissions("review-only")["reviewer"],
                "installed": False,
            }
        }
    }
    _git(repo, "commit", "-q", "--allow-empty", "-m", "one")
    _git(repo, "worktree", "add", "-q", str(repo.parent / "tree"))
    assert init_apply._memory_file(init.Repo(repo.parent / "tree", "a/b", "main")).samefile(
        repo / MEMORY
    )


@pytest.mark.parametrize("content", ["{", "[]", '{"acme/widgets": {"reviewer": {"login": 1}}}'])
def test_damaged_memory(world: World, repo: Path, content: str) -> None:
    (repo / MEMORY).write_text(content)
    data, _ = _agent(world, "--apply", *VARIABLES, code=1)
    assert "is damaged" in data["error"] and world.writes == []


def test_memory_that_cannot_be_written(world: World, repo: Path) -> None:
    """Found out before there is an App."""
    (repo / ".git" / "rf-ci-init.tmp").mkdir()
    data, _ = _agent(world, "--apply", *VARIABLES, code=1)
    assert data["status"] == "error" and world.apps_created == 0 and world.opened == []


@pytest.mark.parametrize("name", ["LLM_BASE_URL", "ai-pr"])
def test_a_change_that_fails(world: World, repo: Path, name: str) -> None:
    world.failures[name] = [f"HTTP 403 {name}"]
    data, progress = _agent(world, "--apply", *VARIABLES, code=1)
    assert f"HTTP 403 {name}" in data["error"] and world.apps_created == 0
    assert name in progress[progress.index("Not done: ") :]
    assert name not in {entry["name"] for entry in data["applied"]}
    _agent(world, "--apply", *VARIABLES)
    assert name in {**world.labels, **world.variables}


def test_files_that_cannot_be_written(
    world: World, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(plan: init.Plan) -> None:
        raise InitError("Could not write the files: disk full")

    with monkeypatch.context() as patch:
        patch.setattr(init, "write_files", full)
        data, progress = _agent(world, "--apply", *VARIABLES, code=1)
    assert "disk full" in data["error"] and data["written"] == []
    assert f"file {CONFIG}" in progress[progress.index("Not done: ") :]
    assert _agent(world, "--apply")[0]["written"][0] == CONFIG
    assert world.apps_created == 1


# ---------------------------------------------------------------------------
# A real terminal
# ---------------------------------------------------------------------------

FAKE_GH = f"""#!{sys.executable}
import getpass, json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "api":
    repo = {{"full_name": "acme/widgets", "default_branch": "main", "private": True,
            "owner": {{"login": "acme", "type": "User"}}, "permissions": {{"admin": True}}}}
    print(json.dumps(repo) if args[1] == "repos/acme/widgets" else "")
elif args[1] == "list":
    print("[]")
elif args[0] == "secret":
    assert sys.stdin.isatty() and sys.stdout.isatty() and "GH_PROMPT_DISABLED" not in os.environ
    value = getpass.getpass("Paste your secret: ")
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps(["got", len(value)]) + "\\n")
"""
DRIVER = """
import fcntl, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from recursion_foundry_ci import cli, init
init._look_up_tag = lambda tag: "a" * 40
cli.main()
"""


def _on_pty(repo: Path, env: dict[str, str], *talk: tuple[str, str]) -> tuple[int, str]:
    """Type each answer when its prompt shows up. Return the exit code and the screen."""
    master, slave = os.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", DRIVER, "init", "--mode", "review-only", *REVIEWER],
        **{"stdin": slave, "stdout": slave, "stderr": slave},
        cwd=repo,
        env=env,
        start_new_session=True,
    )
    os.close(slave)
    screen = b""
    seen = 0
    steps = list(talk)
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError:  # Linux: the other side is closed.
                    break
                if not data:
                    break
                screen += data
            if steps and (at := screen.find(steps[0][0].encode(), seen)) >= 0:
                if steps[0][0] == "Paste your secret: ":
                    # `getpass` drops what was typed before it hides the input.
                    while termios.tcgetattr(master)[3] & termios.ECHO:
                        time.sleep(0.01)
                seen = at + len(steps[0][0])
                os.write(master, steps.pop(0)[1].encode())
        return process.wait(10), screen.decode()
    finally:
        process.kill()
        process.wait()
        os.close(master)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a Linux terminal")
def test_real_terminal(repo: Path, tmp_path: Path) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "gh").write_text(FAKE_GH)
    (folder / "gh").chmod(0o755)
    log = tmp_path / "log"
    env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "FAKE_LOG": str(log)}
    env |= {"GH_PROMPT_DISABLED": "1", "PYTHONPATH": str(Path(init.__file__).parent.parent)}
    code, screen = _on_pty(repo, env, ("Value (Enter = later):", "\x03"))
    assert code == 130 and "Nothing was changed." in screen and "Traceback" not in screen

    code, screen = _on_pty(
        repo,
        env,
        ("Value (Enter = later):", "Iv23abc\n"),
        ("Value (Enter = later):", f"{URL}\n"),
        ("Value (Enter = litellm/glm-5.3-flash, if your endpoint has it):", "\n"),
        ("Enter = no)", "y\n"),
        ("Set it now?", "y\n"),
        ("Paste your secret: ", f"{SECRET}\n"),
        ("What is left to do", ""),
    )
    assert code == 0, screen
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert ["got", len(SECRET)] in calls
    assert ["secret", "set", "LLM_API_KEY", "--repo", "github.com/acme/widgets"] in calls
    assert SECRET not in screen and SECRET not in log.read_text()
    assert (repo / CONFIG).is_file()
