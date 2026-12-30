"""The plan of `rf-ci init`: a set-up of the loop in a repository, and its files (REC-104).

`inspect_repo` looks at the clone and, read-only, at GitHub. `make_plan` turns that and
the user's `Options` into a `Plan`: the files, everything to set on GitHub, and the
questions that only the user can answer. Each question names the field of `Options` that
answers it. `write_files` writes the files of a plan without open questions.

Nothing here changes anything on GitHub, and no value of a secret is ever read into a plan.
`init_apply` has the command itself: it asks the questions and carries out the plan.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from dataclasses import field as dataclass_field
from importlib import resources
from pathlib import Path
from typing import Any

from recursion_foundry_ci import __version__
from recursion_foundry_ci.app_manifest import (
    AppManifestError,
    TargetRepo,
    app_permissions,
    check_repo,
    default_app_name,
    run_gh,
    setting_names,
)
from recursion_foundry_ci.config import (
    DEFAULT_CONFIG_FILENAME,
    ConfigError,
    JiraConfig,
    LabelsConfig,
    LinearConfig,
    hitl_tracker_conflict,
    jira_label_problem,
    parse_config,
)
from recursion_foundry_ci.discovery import (
    NOT_EVERY_PR,
    CiDiscovery,
    TrackerDiscovery,
    discover_ci,
    discover_jira,
    discover_linear,
    workflow_files,
    workflow_name,
)
from recursion_foundry_ci.tracker import TrackerAPIError

MODES = {
    "review-only": "reviews pull requests",
    "standalone-review": "reviews pull requests, and fixes failing CI and review comments",
    "full": "turns issues into pull requests, reviews and fixes them",
}
TRACKERS = {"github": "GitHub Issues", "linear": "Linear", "jira": "Jira"}
UPSTREAM = "RecursionFoundry/recursion-foundry-ci"
UPSTREAM_URL = f"https://github.com/{UPSTREAM}"
WORKFLOWS_DIR = ".github/workflows"
CI_GATE = "ci-review-gate.yml"  # W5
POLLER = "tracker-intake-poll.yml"
# The provider of the built-in OpenCode template, and the model that it declares.
PROVIDER = "litellm"
DEFAULT_MODEL = f"{PROVIDER}/glm-5.3-flash"
OPENCODE_TEMPLATE = ".opencode/opencode.ci.template.json"
# Each agent of the loop, and its skill.
_REVIEWER_FILES = (".opencode/agents/reviewer.md", ".opencode/skills/pr-review/SKILL.md")
_WORKER_FILES = (".opencode/agents/worker.md", ".opencode/skills/batch-fix/SKILL.md")
# What the README lets users copy. Their own folder may have more, such as `node_modules`.
OPENCODE_FILES = (OPENCODE_TEMPLATE, *_REVIEWER_FILES, *_WORKER_FILES)
# Goes with a command to run. Nothing shows reliably how this was started.
UVX_HINT = " (after `uvx --from ...`, if you used it)"
# The documentation calls the workflows W1 to W6.
WORKFLOWS = {
    "issue-to-pr.yml": "W1, turns an issue into a pull request",
    "pr-auto-review.yml": "W2, reviews a pull request",
    "address-feedback.yml": "W3, fixes what the review asks for",
    "pr-approved.yml": "W4, labels an approved pull request",
    CI_GATE: "W5, fixes failing CI, then requests the review",
    "ai-review-watchdog.yml": "W6, reports pull requests that are stuck",
    POLLER: "looks for new issues in Linear or Jira",
}

_LOOP_CALL_RE = re.compile(
    rf"^\s*uses:\s*[\"']?{UPSTREAM}/\.github/workflows/reusable-", re.MULTILINE | re.IGNORECASE
)
_PIN_RE = re.compile(r"@(?P<commit>[0-9a-f]{40}) # v(?P<version>\S+)")
_BOT_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\[bot\]")
_GITHUB_URL_RE = re.compile(
    r"(?:(?:https?|ssh|git)://(?:[^/@]*@)?(?:www\.)?github\.com(?::\d+)?/|(?:[^/@:]+@)?github\.com:/*)"
    r"(?P<repo>[\w-]+/[\w.-]+?)(?:\.git)?/?",
    re.ASCII | re.IGNORECASE,
)
_CRON_RE = re.compile(r"- cron: *['\"]?([^'\"#\n]*[^'\"#\s])")
# Those of the templates.
_INTERVALS = {"*/30 * * * *": "every 30 minutes", "7,22,37,52 * * * *": "every 15 minutes"}
# Control characters, the line breaks that YAML and Python know besides "\n", and characters
# that change the direction of text.
_UNSAFE_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)

# Color and description of each label, by field of `LabelsConfig`.
_LABELS = {
    "ready_for_work": ("0E8A16", "Issue is queued for the autonomous loop"),
    "ai_pr": ("1D76DB", "PR is handled by the loop"),
    "review_requested": ("0F766E", "Automated review requested (triggers W2)"),
    "review_pending": ("5B616A", "Automated review in progress"),
    "approved": ("15803D", "Bot approval verified against live head SHA"),
    "needs_human": ("B91C1C", "Fail-closed escalation: human takeover required"),
    "workflow_changes": ("D93F0B", "Requires workflow/protected-path changes"),
}
# The labels that the loop reads or sets on the issues of a tracker.
_ISSUE_LABELS = ("ready_for_work", "ai_pr", "needs_human", "workflow_changes")

_HITL_SECRETS = {
    "github_comment": {},
    "slack": {
        "SLACK_BOT_TOKEN": "Token of your Slack app",
        "SLACK_CHANNEL_ID": "ID of the Slack channel for questions and notices",
    },
    "telegram": {
        "TELEGRAM_BOT_TOKEN": "Token of your Telegram bot",
        "TELEGRAM_CHAT_ID": "ID of the Telegram chat for questions and notices",
    },
    "webhook": {"HITL_WEBHOOK_URL": "URL that receives the notices"},
    "noop": {},
}


class InitError(RuntimeError):
    """`rf-ci init` cannot go on. The message tells the user what to do."""


@dataclass(frozen=True)
class Options:
    """What the user decides. Each field is the option of the same name."""

    mode: str = "review-only"
    tracker: str = "github"
    repo: str = ""
    default_branch: str = ""
    check: tuple[str, ...] = ()
    ci_workflow: tuple[str, ...] = ()
    reviewer_login: str = ""
    worker_login: str = ""
    hitl: str = ""
    linear_team: str = ""
    jira_url: str = ""
    jira_project: str = ""
    worker_account: str = ""
    state_ready: str = ""
    pin: str = ""
    variable: tuple[str, ...] = ()  # NAME=VALUE


@dataclass(frozen=True)
class Repo:
    """What the clone and GitHub say about the repository. None means unknown."""

    root: Path
    full_name: str
    default_branch: str
    private: bool | None = None
    disabled_workflows: frozenset[str] = frozenset()
    # Names of its Actions variables and secrets, with those that its organization shares.
    existing: frozenset[str] | None = None
    # Of the variables among them that were given as an option: the value on GitHub, or None if
    # it is unknown.
    values: Mapping[str, str | None] = dataclass_field(default_factory=dict)
    # Names of its labels in lower case, because GitHub ignores the case.
    labels: frozenset[str] | None = None
    apps_url: str | None = None
    # A branch with a set-up, if there is none on this one.
    set_up_branch: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Release:
    """The release of rf-ci that the workflows run."""

    version: str
    commit: str


@dataclass(frozen=True)
class PlannedFile:
    path: str
    # "create", "unchanged" if the file is there already, or "exists" if there is a file
    # that cannot be compared yet.
    action: str
    content: str | None  # None while an open question decides about it.


@dataclass(frozen=True)
class Question:
    """Something that is not guessed. `field` is the field of `Options` that answers it."""

    field: str
    text: str
    candidates: tuple[str, ...] = ()

    @property
    def option(self) -> str:
        return _option(self.field)


@dataclass(frozen=True)
class App:
    role: str
    login: str | None  # Known once the App exists.
    permissions: dict[str, str]
    has_settings: bool | None  # Whether its variable and its secret are set.
    can_create: bool  # Whether `--apply` creates it.
    suggested_name: str  # For a new App. The person can change it while creating the App.


@dataclass(frozen=True)
class Label:
    name: str
    where: str  # "github", "linear" or "jira"
    color: str
    description: str
    exists: bool | None  # None also for labels of Linear and Jira.


@dataclass(frozen=True)
class Setting:
    """An Actions variable or secret of the repository."""

    name: str
    purpose: str
    is_set: bool | None


@dataclass(frozen=True)
class RepoSetting:
    """A setting that the user has to check or change on GitHub."""

    id: str
    text: str
    url: str


@dataclass(frozen=True)
class Step:
    """Something that is left to do."""

    # "app", "label", "variable", "secret", "repository-setting", "files" or "start"
    kind: str
    name: str
    text: str
    command: str = ""
    url: str = ""


@dataclass(frozen=True)
class Plan:
    options: Options
    repo: Repo
    release: Release
    files: tuple[PlannedFile, ...]
    ci: CiDiscovery
    required_checks: tuple[str, ...]
    ci_workflows: tuple[str, ...]
    tracker: TrackerDiscovery | None
    apps: tuple[App, ...]
    labels: tuple[Label, ...]
    variables: tuple[Setting, ...]
    secrets: tuple[Setting, ...]
    repo_settings: tuple[RepoSetting, ...]
    questions: tuple[Question, ...]
    notes: tuple[str, ...]


# ---------------------------------------------------------------------------
# Looking at the repository and at the release
# ---------------------------------------------------------------------------


def inspect_repo(options: Options, cwd: Path) -> Repo:
    """Read the clone that contains `cwd`, and ask GitHub about the repository. Read-only."""
    root = Path(_git(cwd, "rev-parse", "--show-toplevel", problem="This is not a git repository"))
    paths = (WORKFLOWS_DIR, DEFAULT_CONFIG_FILENAME)
    tracked = _git(root, "ls-files", "-t", "-z", "--", *paths, problem="Could not list the files")
    for tag, path in (entry.split(" ", 1) for entry in tracked.split("\0") if entry):
        if tag == "S" and not (root / path).exists():
            raise InitError(
                f"This sparse checkout leaves out {path}. Run `git sparse-checkout disable` first."
            )
    full_name = options.repo
    if not full_name:
        hint = "Pass --repo owner/name if the repository is on GitHub."
        url = _git(root, "remote", "get-url", "origin", problem=f"No remote `origin`. {hint}")
        match = _GITHUB_URL_RE.fullmatch(url)
        if not match:
            # Not shown, because the URL may contain a password.
            raise InitError(f"The remote `origin` is not on github.com. {hint}")
        full_name = match["repo"]
    elif not re.fullmatch(r"[\w-]+/[\w.-]+", full_name, re.ASCII):
        raise InitError(f"--repo must have the form owner/name, got {full_name!r}")

    facts: dict[str, Any] = {"set_up_branch": _set_up_elsewhere(root)}
    notes = []
    default_branch = ""
    try:
        data = json.loads(_gh_api(f"repos/{full_name}"))
        full_name = data["full_name"]  # The current name, if the repository was renamed.
        default_branch = data["default_branch"]
        facts["private"] = data["private"]
        owner = data["owner"]
        facts["apps_url"] = TargetRepo(
            full_name, owner["login"], owner["type"] == "Organization", frozenset()
        ).apps_url
        if parent := data.get("parent"):
            notes.append(
                f"{full_name} is a fork. To set up the original, use --repo {parent['full_name']}. "
                "In a fork, workflows run only after you enable them in its Actions tab."
            )
        disabled = _gh_api(
            f"repos/{full_name}/actions/workflows",
            "--paginate",
            "--jq",
            '.workflows[] | select(.state | startswith("disabled")) | .path',
        )
        facts["disabled_workflows"] = frozenset(
            path.removeprefix(f"{WORKFLOWS_DIR}/") for path in disabled.splitlines()
        )
    except AppManifestError as exc:
        missing = "" if "private" in facts else "whether the repository is public, "
        # GitHub does not say that a private repository exists.
        account = (
            " Perhaps the active account cannot see it: `gh auth status` lists all, and "
            "`gh auth switch` changes it."
        )
        hint = account if "HTTP 404" in str(exc) else ""
        notes.append(
            f"Could not ask GitHub: {str(exc).rstrip('.')}.{hint} So this plan does not know {missing}"
            "whether a workflow is disabled, and which variables, secrets and labels there are. "
            "Without this, init only writes files."
        )
    else:
        try:
            existing = check_repo(full_name, run_gh=run_gh).existing
            names = _gh_api(
                f"repos/{full_name}/labels?per_page=100", "--paginate", "--jq", ".[].name"
            )
            facts |= {"existing": existing, "labels": frozenset(names.lower().splitlines())}
            known = [name for name in variable_values(options) if name in existing]
            facts["values"] = {name: _variable_on_github(full_name, name) for name in known}
        except AppManifestError as exc:
            notes.append(
                "This plan does not know which variables, secrets and labels there are, and init "
                f"cannot create any. {exc}"
            )

    if options.default_branch and default_branch not in ("", options.default_branch):
        raise InitError(f"The default branch of {full_name} is {default_branch!r}. Check it.")
    default_branch = default_branch or options.default_branch
    if not default_branch:
        # Without the default branch, there is no plan that could show the notes.
        hint = " ".join([*notes, "Pass the default branch with --default-branch."])
        remote_head = _git(root, "rev-parse", "--abbrev-ref", "origin/HEAD", problem=hint)
        default_branch = remote_head.removeprefix("origin/")
    return Repo(root, full_name, default_branch, notes=tuple(notes), **facts)


def _variable_on_github(full_name: str, name: str) -> str | None:
    # It fails for a variable that the organization shares.
    with contextlib.suppress(AppManifestError):
        return _gh_api(f"repos/{full_name}/actions/variables/{name}", "--jq", ".value").strip()
    return None


def _set_up_elsewhere(root: Path) -> str:
    """The branch that has a config, if this one does not. A second set-up may collide."""
    if (root / DEFAULT_CONFIG_FILENAME).exists():
        return ""
    with contextlib.suppress(InitError):  # Without a commit there is no HEAD.
        tree = ("ls-tree", "--name-only", "HEAD", "--", DEFAULT_CONFIG_FILENAME)
        if not _git(root, *tree, problem="No commit"):
            others = ("--branches", "--remotes", "--not", "HEAD", "--", DEFAULT_CONFIG_FILENAME)
            args = ("log", "-1", "--no-show-signature", "--format=%S", *others)
            return _git(root, *args, problem="No commit")
    return ""


def find_release(pin: str = "") -> Release:
    """Return the release that this `rf-ci` belongs to, and its commit.

    The bundled templates belong to this version too, so only this release surely accepts
    them. They pin an earlier one: a commit cannot contain its own hash. Only after a
    release does `main` pin it, so then no look-up is needed.
    """
    match = _PIN_RE.search(next(iter(_templates("full").values())))
    if match and match["version"] == __version__:
        commit = match["commit"]
    else:
        try:
            commit = _look_up_tag(f"v{__version__}")
        except InitError as exc:
            if pin:
                return Release(__version__, _check_commit(pin))
            raise InitError(
                f"{exc} The workflows have to run the same release as this rf-ci. Try again, "
                f"or pass the commit of {UPSTREAM_URL}/releases/tag/v{__version__} with --pin."
            ) from exc
    if pin and pin != commit:
        raise InitError(f"--pin must be the commit of v{__version__}, which is {commit}")
    return Release(__version__, commit)


def _check_commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise InitError(f"--pin must be a full commit SHA of 40 characters, got {value!r}")
    return value


def _look_up_tag(tag: str) -> str:
    # `git` needs no login for this, and unlike GitHub's API it has no hourly limit.
    ref = f"refs/tags/{tag}"
    problem = f"Could not look up {tag} of {UPSTREAM}"
    output = _git(Path.cwd(), "ls-remote", UPSTREAM_URL, ref, f"{ref}^{{}}", problem=problem)
    commits = dict(reversed(line.split("\t")) for line in output.splitlines())
    if ref not in commits:
        raise InitError(f"{UPSTREAM} has no release {tag}: this rf-ci is not a released version.")
    # An annotated tag is an object of its own. `^{}` is the commit it points to.
    return _check_commit(commits.get(f"{ref}^{{}}", commits[ref]))


def _git(cwd: Path, *args: str, problem: str) -> str:
    # A hook sets these. With them, git takes a subfolder for the root, or another repository.
    others = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    env = {name: value for name, value in os.environ.items() if name not in others}
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env={**env, "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except OSError as exc:
        raise InitError(f"Could not run `git`: {exc.strerror}") from exc
    except subprocess.TimeoutExpired as exc:
        raise InitError(f"{problem}: no answer after 60 seconds.") from exc
    if result.returncode:
        raise InitError(problem if problem.endswith(".") else f"{problem}: {result.stderr.strip()}")
    return result.stdout.rstrip("\n")


def _gh_api(path: str, *args: str) -> str:
    try:
        result = run_gh(["api", path, "--hostname", "github.com", *args], "")
    except OSError as exc:
        raise AppManifestError(f"could not run `gh`: {exc.strerror}") from exc
    if result.returncode:
        raise AppManifestError(f"`gh api {path}`: {' '.join(result.stderr.split())}")
    return result.stdout


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def make_plan(options: Options, repo: Repo, release: Release) -> Plan:
    """Work out the whole set-up. Changes nothing."""
    _check_options(options)
    _check_models(options, repo)
    has_worker = options.mode != "review-only"
    poller = options.mode == "full" and options.tracker != "github"
    questions: list[Question] = []
    notes = list(repo.notes)
    if repo.private is not True:
        # Before any work is done: open-source projects get most of their PRs from forks.
        text = f"PRs from forks are never reviewed, only those from branches of {repo.full_name}."
        notes.insert(0, text)

    ci = discover_ci(
        repo.root, default_branch=repo.default_branch, disabled=repo.disabled_workflows
    )
    # `answers` adds what was looked up to what the user decided.
    answers = replace(options, check=_choose_checks(options, repo, ci, questions, notes))
    ci_workflows: tuple[str, ...] = ()
    if has_worker:
        ci_workflows = options.ci_workflow or _find_ci_workflows(ci, answers.check)
        # While the checks are open, it is too early to ask.
        if not ci_workflows and answers.check:
            text = (
                f"What is the `name:` of your CI workflow? {CI_GATE} starts when it has finished. "
                "It has to run on `pull_request`."
            )
            questions.append(Question("ci_workflow", text))
        for name in options.ci_workflow:
            if name not in ci.name_by_file.values():
                notes.append(
                    f"No workflow file shows a workflow named {name!r} that runs on "
                    f"`pull_request`. {CI_GATE} starts only after such a workflow."
                )

    apps = tuple(
        _plan_app(role, permissions, options, repo, questions)
        for role, permissions in app_permissions(options.mode, poller=poller).items()
    )
    tracker = None
    if options.tracker != "github":
        tracker = _look_up_tracker(options, questions, notes)
        ready = _ready_states(options, tracker)
        answers = replace(
            answers,
            worker_account=options.worker_account or (tracker.account_id if tracker else ""),
            state_ready=options.state_ready or (ready[0] if len(ready) == 1 else ""),
        )
    if options.tracker != "github" and not options.hitl:
        text = (
            f"Where should the worker ask its questions? {TRACKERS[options.tracker]} issues do "
            "not work. `webhook` only sends notices, `noop` sends nothing."
        )
        candidates = tuple(name for name in _HITL_SECRETS if name != "github_comment")
        questions.append(Question("hitl", text, candidates))

    config = _render_config(answers, repo, release)
    _check_config(config, is_complete=not questions)
    # Its answers have been read from it. So if one is missing, it is not from this set-up.
    is_open = any(question.field != "ci_workflow" for question in questions)
    contents: dict[str, str | None] = {DEFAULT_CONFIG_FILENAME: None if is_open else config}
    # W5 is the only caller that depends on an answer.
    for name, template in _templates(options.mode).items():
        if name == POLLER and not poller:
            continue
        content = _pin(template, release)
        if name == CI_GATE:
            content = _replace_once(content, "workflows: [CI]", _flow_list(ci_workflows))
        is_open = name == CI_GATE and not ci_workflows
        contents[f"{WORKFLOWS_DIR}/{name}"] = None if is_open else content
    for path, text in _needed_opencode(repo.root, options.mode).items():
        file = repo.root / path
        links = [p for p in _with_parents(repo.root, file) if p.is_symlink()]
        # `run-agent` follows links to files of the repository. An absolute one leads to them
        # only on this computer.
        if (
            not file.exists()
            or not file.resolve().is_relative_to(repo.root)
            or any(link.readlink().is_absolute() for link in links)
        ):
            contents[path] = text
    files = _compare(repo.root, contents)
    if existing := [file.path for file in files if file.action == "exists"]:
        notes.append(
            f"There already: {', '.join(existing)}. It is never overwritten: if it is not what "
            "init would write, init stops."
        )

    _add_notes(options, repo, release, ci, files, notes)
    variables, secrets = _plan_settings(options, repo, apps)
    return Plan(
        options=options,
        repo=repo,
        release=release,
        files=files,
        ci=ci,
        required_checks=answers.check,
        ci_workflows=ci_workflows,
        tracker=tracker,
        apps=apps,
        labels=_plan_labels(options, repo),
        variables=variables,
        secrets=secrets,
        repo_settings=_plan_repo_settings(repo),
        questions=tuple(questions),
        notes=tuple(notes),
    )


def _check_options(options: Options) -> None:
    for field in fields(options):
        value = getattr(options, field.name)
        if field.name == "variable":
            continue  # `variable_values` checks them, without showing a value.
        for item in value if isinstance(value, tuple) else (value,):
            option = _option(field.name)
            if re.fullmatch(r"<.*>", item):
                raise InitError(f"Replace {item!r} with the value for {option}")
            if item != item.strip() or _UNSAFE_CHARS_RE.search(item):
                raise InitError(f"{option} has spaces around it or a control character: {item!r}")
        if isinstance(value, tuple) and "" in value:
            raise InitError(f"{_option(field.name)} must not be empty")

    if options.tracker != "github" and options.mode != "full":
        raise InitError("--tracker is only for --mode full: the other modes read no issues")
    only_for = {
        "--mode standalone-review or full": (
            options.mode != "review-only",
            ("worker_login", "ci_workflow"),
        ),
        "--tracker linear": (options.tracker == "linear", ("linear_team",)),
        "--tracker jira": (options.tracker == "jira", ("jira_url", "jira_project")),
        "--tracker linear or jira": (
            options.tracker != "github",
            ("worker_account", "state_ready"),
        ),
    }
    for condition, (is_met, names) in only_for.items():
        for name in names:
            if getattr(options, name) and not is_met:
                raise InitError(f"{_option(name)} is only for {condition}")
    for name in ("reviewer_login", "worker_login"):
        login = getattr(options, name)
        if login and not _BOT_LOGIN_RE.fullmatch(login):
            raise InitError(
                f"{_option(name)} must be the App's name in its URL plus [bot], such as "
                f"'acme-reviewer[bot]', got {login!r}"
            )
    variable_values(options)


def variable_values(options: Options) -> dict[str, str]:
    """Return the values of `--variable`. They end up in public, so a key must not slip in."""
    values = {}
    for item in options.variable:
        name, found, value = item.partition("=")
        if not found:
            raise InitError("--variable must have the form NAME=VALUE")
        if name == "LLM_BASE_URL":
            # A login or a query could contain a key.
            pattern, wanted = r"https?://[^\s/?#@]+(/[^\s?#@]*)?", "a URL, without a login or a `?`"
        elif name.endswith("_MODEL"):
            pattern, wanted = r"[\w.-]+/[\w./:@-]+", "<provider>/<model>"
        else:
            # A client secret or a token never starts like this.
            pattern, wanted = r"Iv[\w.]+", "the App's client ID, such as Iv23abc"
        if not re.fullmatch(pattern, value, re.ASCII):
            raise InitError(f"{name} must be {wanted}")
        values[name] = value
    return values


def _check_models(options: Options, repo: Repo) -> None:
    providers = model_providers(repo.root)
    for name, value in variable_values(options).items():
        if name.endswith("_MODEL") and value.partition("/")[0] not in providers:
            raise InitError(
                f"{name} must start with {' or '.join(f'{p}/' for p in providers)}, because the "
                "OpenCode template has no other provider"
            )


def model_providers(root: Path) -> tuple[str, ...]:
    """The providers that a model can have. With another one, `run-agent` stops."""
    path = root / OPENCODE_TEMPLATE
    if not path.is_file():
        return (PROVIDER,)
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        # As in `run-agent`.
        names = config.get(
            "enabled_providers", [*config.get("provider", {}), *config.get("providers", {})]
        )
        allowed = tuple(name for name in names if name not in config.get("disabled_providers", []))
    except (ValueError, TypeError, AttributeError) as exc:
        raise InitError(f"{OPENCODE_TEMPLATE} is broken, so no agent could start: {exc}") from exc
    if not allowed:
        raise InitError(f"{OPENCODE_TEMPLATE} has no provider, so no agent could start")
    return allowed


def _has_own_opencode(root: Path) -> bool:
    """Whether the .opencode folder is for the loop, and not only for the user's own OpenCode.

    On the default branch, it replaces the built-in one.
    """
    in_git = _git(root, "ls-files", "--", ".opencode", problem="Could not list the files")
    return bool(in_git) or (root / OPENCODE_TEMPLATE).is_file()


def _needed_opencode(root: Path, mode: str) -> dict[str, str]:
    """The files that the loop needs in the user's .opencode folder, with the content of ours.

    OpenCode stops if it does not find the agent. `run-agent` falls back only for the template.
    """
    if not (root / ".opencode").is_dir() or not _has_own_opencode(root):
        return {}
    names = list(_REVIEWER_FILES)
    if mode != "review-only":
        # A worker of the user's own may do without our skill.
        has_worker = (root / _WORKER_FILES[0]).exists()
        names += _WORKER_FILES[:1] if has_worker else _WORKER_FILES
    bundled = resources.files("recursion_foundry_ci") / "opencode"
    return {
        name: (bundled / name.removeprefix(".opencode/")).read_text(encoding="utf-8")
        for name in names
    }


def _choose_checks(
    options: Options, repo: Repo, ci: CiDiscovery, questions: list[Question], notes: list[str]
) -> tuple[str, ...]:
    """Return the required checks. Without an answer, only if nothing about them is unclear."""
    found = tuple(check.name for check in ci.checks)
    # Workflows, with the jobs in question if it is not the whole workflow.
    unclear: dict[str, list[str]] = {}
    for item in ci.unresolved:
        if item.job_id:
            unclear.setdefault(item.workflow_file, []).append(item.job_id)
        elif item.workflow_file not in {check.workflow_file for check in ci.checks}:
            unclear.setdefault(item.workflow_file, [])
    missing = ", ".join(
        f"{file} ({', '.join(jobs)})" if jobs else file for file, jobs in unclear.items()
    )
    filtered = [i.workflow_file for i in ci.unresolved if i.reason.startswith(NOT_EVERY_PR)]
    # The engine reads only check runs. The merge box also shows commit statuses, and check runs
    # as `workflow / name (event)`.
    listing = (
        "Not every name on a PR's page counts: commit statuses do not. This lists those of a "
        f"recent PR that do: gh api --paginate 'repos/{repo.full_name}/commits/pull/<PR number>/head/check-runs' "
        "--jq '.check_runs[].name'"
    )
    if options.check:
        unknown = [repr(name) for name in dict.fromkeys(options.check) if name not in found]
        if unknown:
            only_some = f" Only some PRs run {', '.join(filtered)}." if filtered else ""
            notes.append(
                f"Could not confirm that every PR gets {', '.join(unknown)}. A PR that lacks one is "
                f"never reviewed.{only_some} {listing}"
            )
        if missing:
            others = f"Apart from {', '.join(unknown)}, no" if unknown else "No"
            notes.append(
                f"{others} check of these is required. Unless a required job waits for them, a PR "
                f"can be approved while they fail: {missing}"
            )
        return tuple(dict.fromkeys(options.check))
    if found and not ci.unresolved and not any(check.may_be_skipped for check in ci.checks):
        return found
    text = "Which checks must be green before a review starts? "
    if found:
        text += "The workflow files do not settle it, see the list of checks."
    else:
        text += (
            "No check was found that every PR gets, and the loop needs at least one. Add a CI "
            "workflow that runs on `pull_request`, or name a check."
        )
    if missing:
        text += f" Not among the checks that were found: {missing}."
    if filtered:
        # An `if:` on the job is no way out for a matrix: skipped, it has only one check, with
        # another name.
        text += (
            " Do not name a check that only some PRs get, because the others would never be "
            "reviewed. To require one, remove the filter on `pull_request` and skip steps instead."
        )
    questions.append(Question("check", f"{text} {listing}", found))
    return ()


def _find_ci_workflows(ci: CiDiscovery, required: tuple[str, ...]) -> tuple[str, ...]:
    """Return the workflows that can report the required checks.

    Each run of a listed workflow that ends makes W5 start again, which cancels a CI fix that is
    still running. So those that only do other things, such as a preview build, are left out.
    """
    found = {check.name: check.workflow_file for check in ci.checks}
    files = {found[name] for name in required if name in found}
    if not found.keys() >= set(required):
        # Such as a job in a matrix, or in a workflow with a `paths` filter.
        files |= {item.workflow_file for item in ci.unresolved}
    return tuple(dict.fromkeys(n for file, n in ci.name_by_file.items() if file in files))


def _plan_app(
    role: str,
    permissions: dict[str, str],
    options: Options,
    repo: Repo,
    questions: list[Question],
) -> App:
    login = getattr(options, f"{role}_login") or None
    names = set(setting_names(role))
    has_settings = None if repo.existing is None else names <= repo.existing
    can_create = (
        login is None
        and repo.existing is not None
        and not names & (repo.existing | variable_values(options).keys())
    )
    suggested_name = "" if login else default_app_name(repo.full_name, role)
    if login is None:
        place = repo.apps_url or "https://github.com/settings/apps"
        text = f"What is the login of the {role.title()} App? "
        if has_settings:
            text += f"Its variable and secret are set already, so it should be at {place}."
        elif can_create:
            text += (
                "If it does not exist, leave this out and add --apply. Then init creates it as "
                f"{suggested_name}, and a person confirms that in the browser."
            )
        else:
            listed = ", ".join(f"{name}: {level}" for name, level in permissions.items())
            text += (
                f"If it does not exist, create it at {place} with the permissions {listed} "
                f"(how to: {UPSTREAM_URL}#1-create-the-github-apps)."
            )
        text += " The login is the App's name in its URL plus [bot]."
        questions.append(Question(f"{role}_login", text))
    return App(role, login, permissions, has_settings, can_create, suggested_name)


def _look_up_tracker(
    options: Options, questions: list[Question], notes: list[str]
) -> TrackerDiscovery | None:
    """Ask the tracker for the worker's account and the states, if its keys are at hand."""
    name = TRACKERS[options.tracker]
    if options.tracker == "linear":
        keys = ["LINEAR_API_KEY"]
        kinds = LinearConfig.intake_allowed_state_types
        place = {"linear_team": "What is the key of the Linear team? It is the REC in REC-42."}
        by_hand = "the `id` from the Linear query `{ viewer { id } }`"
    else:
        keys = ["JIRA_EMAIL", "JIRA_API_TOKEN"]
        kinds = JiraConfig.intake_allowed_state_categories
        place = {
            "jira_url": "What is the address of the Jira site, such as https://acme.atlassian.net?",
            "jira_project": "What is the key of the Jira project? It is the PROJ in PROJ-42.",
        }
        by_hand = "the `accountId` that <Jira address>/rest/api/3/myself shows"
    key_names = " and ".join(keys)
    missing = [
        Question(field, text) for field, text in place.items() if not getattr(options, field)
    ]
    questions.extend(missing)

    found = None
    if not missing and all(os.environ.get(key) for key in keys):
        # A typing mistake should not look like a problem of the tracker.
        _check_config(_render_tracker(options), is_complete=False)
        try:
            if options.tracker == "linear":
                found = discover_linear(team_key=options.linear_team)
            else:
                found = discover_jira(base_url=_jira_url(options), project_key=options.jira_project)
        except TrackerAPIError as exc:
            raise InitError(
                f"{name} did not answer as expected: {exc}\n"
                f"To go on without asking {name}, remove {key_names} from the environment."
            ) from exc

    if found:
        if options.worker_account not in ("", found.account_id):
            raise InitError(
                f"--worker-account must be the account that {key_names} belong to: "
                f"{found.account_id}"
            )
        notes.append(
            f"The worker account is the one that {key_names} in this environment belong to. Store "
            "the same values as secrets. With another account, issues could be closed too early."
        )
    elif options.worker_account:
        notes.append(
            f"The worker account was not checked. It must be the account of {key_names}. With "
            "another one, issues could be closed too early."
        )
    else:
        text = (
            f"Which {name} account will the worker use? Set {key_names} in the environment to "
            f"look it up, or enter its ID: {by_hand}."
        )
        questions.append(Question("worker_account", text))

    ready = _ready_states(options, found)
    if options.state_ready:
        if found and options.state_ready not in ready:
            raise InitError(f"--state-ready must be one of: {', '.join(ready)}")
    elif len(ready) != 1:
        text = (
            f"Which {name} state should an issue get if its run was lost and it goes back into "
            f"the queue? The state must be of type {' or '.join(kinds)}."
        )
        questions.append(Question("state_ready", text, ready))
    return found


def _ready_states(options: Options, found: TrackerDiscovery | None) -> tuple[str, ...]:
    """Names of the states from which the loop takes issues."""
    if found is None:
        return ()
    kinds = (
        LinearConfig.intake_allowed_state_types
        if options.tracker == "linear"
        else JiraConfig.intake_allowed_state_categories
    )
    return tuple(state.name for state in found.states if state.kind in kinds)


def _jira_url(options: Options) -> str:
    return options.jira_url.rstrip("/")


def _check_config(text: str, *, is_complete: bool) -> None:
    """Run the checks of `rf-ci validate-config`, with stand-ins for what is still open."""
    data = tomllib.loads(text)
    stand_ins = {
        "bots": {"reviewer_login": "open-reviewer[bot]", "worker_login": "open-worker[bot]"},
        "checks": {"required": ["open"]},
        "hitl": {"backend": "noop"},
        "linear": {"team_key": "OPEN", "worker_author_name": "open"},
        "jira": {
            "base_url": "https://open.invalid",
            "project_key": "OPEN",
            "worker_author_id": "open",
        },
    }
    if not is_complete:
        for section, values in stand_ins.items():
            data[section] = {**values, **data.get(section, {})}
    try:
        config = parse_config(data)
    except ConfigError as exc:
        raise InitError(str(exc)) from exc
    if problem := jira_label_problem(config) or hitl_tracker_conflict(config):
        raise InitError(problem)


def _plan_labels(options: Options, repo: Repo) -> tuple[Label, ...]:
    names = LabelsConfig(ready_for_work=_ready_label(options))
    on_github = list(_LABELS)
    if options.mode != "full" or options.tracker != "github":
        on_github.remove("ready_for_work")
    if options.mode == "review-only":
        on_github.remove("workflow_changes")
    places = [("github", field) for field in on_github]
    if options.tracker != "github":
        places += [(options.tracker, field) for field in _ISSUE_LABELS]

    def label(where: str, field: str) -> Label:
        name = getattr(names, field)
        known = repo.labels if where == "github" else None
        exists = None if known is None else name.lower() in known
        return Label(name, where, *_LABELS[field], exists)

    return tuple(label(*place) for place in places)


def _ready_label(options: Options) -> str:
    default = LabelsConfig.ready_for_work
    # Jira labels cannot contain spaces.
    return "-".join(default.lower().split()) if options.tracker == "jira" else default


def _after_merge(options: Options) -> str:
    """How to start the loop. Without these labels, a finished set-up does nothing."""
    labels = LabelsConfig()
    text = f"add the label `{labels.ai_pr}` to each pull request that should be reviewed."
    if options.mode == "review-only":
        return text
    text += (
        " The review starts when CI has run again, also after a draft is marked ready. To start "
        f"it at once, also add `{labels.review_requested}`."
    )
    text += (
        " But if its checks have failed, run CI again instead: then the worker fixes them first."
    )
    if options.mode == "full":
        place = (
            ""
            if options.tracker == "github"
            else f" in {TRACKERS[options.tracker]} that is not started"
        )
        text = f"add the label `{_ready_label(options)}` to an issue{place}, or {text}"
    if options.tracker != "github":
        text += (
            f" {POLLER} finds the issue, but GitHub can run it hours late. To start an issue at "
            "once, run issue-to-pr.yml by hand with its ID."
        )
    return text


def _plan_settings(
    options: Options, repo: Repo, apps: tuple[App, ...]
) -> tuple[tuple[Setting, ...], tuple[Setting, ...]]:
    """Return the variables and secrets that this set-up cannot do without."""
    variables, secrets = {}, {}
    for app in apps:
        client_id, key = setting_names(app.role)
        title = f"{app.role.title()} App"
        by_init = ". init stores it when it creates the App"
        variables[client_id] = f"Client ID of the {title}{by_init if app.can_create else ''}"
        what = by_init if app.can_create else ", the whole .pem file"
        secrets[key] = f"Private key of the {title}{what}"
    variables["LLM_BASE_URL"] = "Address of your OpenAI-compatible LLM endpoint"
    names = [f"{name}/<its name at your endpoint>" for name in model_providers(repo.root)]
    model = (
        f"as {' or '.join(names)}. If it takes less than 200,000 tokens of context or 32,000 of "
        f"output, declare its limits, or the agent fails: {UPSTREAM_URL}#4-choose-the-model"
    )
    variables["REVIEWER_MODEL"] = f"Model for reviews, {model}"
    if options.mode != "review-only":
        variables["AGENT_MODEL"] = f"Model for the worker, {model}"
    secrets["LLM_API_KEY"] = "Key for the LLM endpoint. Give it a spending limit"
    if options.tracker == "linear":
        secrets["LINEAR_API_KEY"] = "Linear API key of the worker account"
    elif options.tracker == "jira":
        secrets["JIRA_EMAIL"] = "Email address of the worker's Jira account"
        secrets["JIRA_API_TOKEN"] = "API token of the worker's Jira account"
    secrets.update(_HITL_SECRETS.get(options.hitl, {}))
    if unknown := variable_values(options).keys() - variables.keys():
        raise InitError(
            f"--variable is only for {', '.join(variables)}, not for {', '.join(sorted(unknown))}. "
            "Never pass a secret as an option."
        )

    def settings(purposes: dict[str, str]) -> tuple[Setting, ...]:
        known = repo.existing
        return tuple(
            Setting(name, purpose, None if known is None else name in known)
            for name, purpose in purposes.items()
        )

    return settings(variables), settings(secrets)


def _plan_repo_settings(repo: Repo) -> tuple[RepoSetting, ...]:
    docs = f"{UPSTREAM_URL}/blob/main/docs/architecture.md"
    settings = []
    if repo.private is not True:
        prefix = "" if repo.private is False else "If the repository is public: "
        settings.append(
            RepoSetting(
                "allow-pull-request-target",
                f"{prefix}Allow `pull_request_target` for pr-auto-review.yml. GitHub blocks this "
                "event in public repositories by default, and then no review starts.",
                f"{docs}#allow-pull_request_target",
            )
        )
    plan = "" if repo.private is False else " In a private repository, this needs a paid plan."
    return (
        *settings,
        RepoSetting(
            "actions-policy",
            "Only if your organization restricts Actions: its policy must allow "
            f"`pull_request_target`, and the actions and reusable workflows of {UPSTREAM}, "
            "`actions/*` and `tailscale/github-action`.",
            f"https://github.com/{repo.full_name}/settings/actions",
        ),
        RepoSetting(
            "branch-protection",
            f"Recommended: protect {repo.default_branch}, so that a person has to approve each "
            f"merge. The loop itself never merges.{plan}",
            f"https://github.com/{repo.full_name}/settings/rules",
        ),
    )


def _add_notes(
    options: Options,
    repo: Repo,
    release: Release,
    ci: CiDiscovery,
    files: tuple[PlannedFile, ...],
    notes: list[str],
) -> None:
    root = repo.root
    if f"@{release.commit} # v{release.version}" in _templates("full")[CI_GATE]:
        notes.append(
            f"This rf-ci is a development version, made after v{release.version}. The workflows "
            f"run v{release.version}."
        )
    present = {path.name for path in workflow_files(root)}
    if disabled := sorted(repo.disabled_workflows & present):
        notes.append(f"Left out, because they are disabled on GitHub: {', '.join(disabled)}")
    read = {item.workflow_file for item in (*ci.checks, *ci.unresolved)}
    changed = _changed_workflows(repo)
    # Those that this plan creates may have been deleted for that.
    missing = {name for name in changed - present if name.endswith((".yml", ".yaml"))}
    if differs := sorted((read & changed) | (missing - _templates("full").keys())):
        notes.append(
            f"Not the same as on origin/{repo.default_branch}: {', '.join(differs)}. The checks "
            "above come from your working tree."
        )
    given = variable_values(options)
    for name, value in repo.values.items():
        if value is None:
            notes.append(
                f"{name} is set already, so init does not change it. Its value could not be "
                "compared with the given one."
            )
        elif value != given.get(name, value):
            # The old value is not shown: an address may contain a key.
            notes.append(
                f"{name} is set already, to another value than the given one, and init does not "
                f"change it. If the given one is right, run: {_set_variable(repo, name, given[name])}"
            )
    if repo.private:
        schedules = [
            f"{Path(file.path).name} runs {_INTERVALS.get(cron, f'on the schedule `{cron}`')}"
            for file in files
            for cron in _CRON_RE.findall(file.content or "")
        ]
        notes.append(
            f"{', and '.join(schedules)}. In a private repository, GitHub bills each run as at "
            "least one minute. To run less often, change the `cron` in the file: init keeps yours."
        )
    if options.mode == "full" and options.hitl in ("slack", "telegram"):
        notes.append(
            f"Everyone in the chat can answer the worker's questions. To limit that, set "
            f"`{options.hitl}_allowed_user_ids` under [hitl]."
        )


def _set_variable(repo: Repo, name: str, value: str = "") -> str:
    body = f" --body {shlex.quote(value)}" if value else ""
    return f"gh variable set {name} --repo {shlex.quote(repo.full_name)}{body}"


def _changed_workflows(repo: Repo) -> set[str]:
    return {Path(path).name for path in _changed_paths(repo, WORKFLOWS_DIR)}


def _changed_paths(repo: Repo, *paths: str) -> set[str]:
    """Files at `paths` that differ from the default branch, as far as known."""
    changed = ""
    for args in (
        ("diff", "--name-only", "-z", f"origin/{repo.default_branch}"),
        ("ls-files", "--others", "-z"),
    ):
        with contextlib.suppress(InitError):
            changed += _git(repo.root, *args, "--", *paths, problem="unknown")
    return set(filter(None, changed.split("\0")))


# ---------------------------------------------------------------------------
# The files
# ---------------------------------------------------------------------------


def _templates(mode: str) -> dict[str, str]:
    folder = resources.files("recursion_foundry_ci") / "caller_templates" / mode
    paths = sorted(folder.iterdir(), key=lambda path: path.name)
    return {path.name: path.read_text(encoding="utf-8") for path in paths}


def _pin(template: str, release: Release) -> str:
    text, uses = _PIN_RE.subn(f"@{release.commit} # v{release.version}", template)
    text, refs = re.subn(
        r"(control-plane-ref: )[0-9a-f]{40}\b", lambda match: match[1] + release.commit, text
    )
    if (uses, refs) != (1, 1):
        raise InitError("A bundled workflow template is broken. Install rf-ci again.")
    return text


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise InitError("A bundled workflow template is broken. Install rf-ci again.")
    return text.replace(old, new)


def _flow_list(names: tuple[str, ...]) -> str:
    # GitHub reads them as patterns. Unescaped, `C++` is an error and `[CI] Build` never matches.
    patterns = [re.sub(r"[\\*?+!\[\]]", r"\\\g<0>", name) for name in names]
    return f"workflows: [{', '.join(map(_quote, patterns))}]"


def _quote(text: str) -> str:
    """Quote a string for TOML and for YAML."""
    # Both read JSON's escapes, except for the surrogates that `ensure_ascii` would write.
    return _escape(json.dumps(text, ensure_ascii=False))


def _escape(text: str) -> str:
    return _UNSAFE_CHARS_RE.sub(lambda match: f"\\u{ord(match[0]):04x}", text)


def _render_config(answers: Options, repo: Repo, release: Release) -> str:
    example = f"{UPSTREAM_URL}/blob/v{release.version}/.agentic-ci.example.toml"
    text = f"""\
# Settings of recursion-foundry-ci. What is not set here has its default.
# All settings: {example}
# After a change, run: rf-ci validate-config

[repo]
default_branch = {_quote(repo.default_branch)}

[bots]
# The logins of your GitHub Apps.
"""
    if answers.reviewer_login:
        text += f"reviewer_login = {_quote(answers.reviewer_login)}\n"
    if answers.worker_login:
        text += f"worker_login = {_quote(answers.worker_login)}\n"
    if answers.check:
        names = "".join(f"  {_quote(name)},\n" for name in answers.check)
        text += f"""
[checks]
# Reviews wait until these checks are green. A name that no PR has blocks them for good.
required = [
{names}]
"""
    if answers.hitl:
        text += f"""
[hitl]
# Where the loop asks questions and sends notices.
backend = {_quote(answers.hitl)}
"""
    return text + _render_tracker(answers)


def recall_answers(options: Options, repo: Repo, release: Release) -> Options:
    """Add the answers in the config, if it is one for this mode and tracker."""
    path = repo.root / DEFAULT_CONFIG_FILENAME
    if not path.is_file():
        return options
    text = _read(path)
    answers = answers_in_config(text)
    if options.mode == "review-only":
        answers.pop("worker_login", None)
    known = replace(options, **{k: v for k, v in answers.items() if not getattr(options, k, True)})
    return known if _is_same(path, text, _render_config(known, repo, release)) else options


def _is_same(path: Path, old: str, new: str) -> bool:
    """Whether a file is what init would write, apart from what users may change in it."""
    if path.name == DEFAULT_CONFIG_FILENAME:
        return answers_in_config(old) == answers_in_config(new)
    return re.sub("- cron: .*", "", old) == re.sub("- cron: .*", "", new)


def answers_in_config(text: str) -> dict[str, Any]:
    """What `_render_config` has written, by field of `Options`, if there is one."""
    try:
        data = tomllib.loads(text)
        parse_config(data)  # So all types are right from here on.
    except ValueError:
        return {}
    bots = data.get("bots", {})
    tracker = data.get("tracker", {}).get("backend", Options.tracker)
    details = data.get(tracker, {})
    answers = {
        "tracker": tracker,
        "reviewer_login": bots.get("reviewer_login"),
        "worker_login": bots.get("worker_login"),
        "check": tuple(data.get("checks", {}).get("required", ())),
        "hitl": data.get("hitl", {}).get("backend"),
        "linear_team": details.get("team_key"),
        "jira_url": details.get("base_url"),
        "jira_project": details.get("project_key"),
        "worker_account": details.get("worker_author_name") or details.get("worker_author_id"),
        "state_ready": details.get("state_ready"),
        "branch": data.get("repo", {}).get("default_branch"),
        "labels": data.get("labels"),  # The plan has the default ones.
    }
    return {field: value for field, value in answers.items() if value}


def _render_tracker(answers: Options) -> str:
    if answers.tracker == "github":
        return ""
    text = f"""
[tracker]
backend = {_quote(answers.tracker)}

[{answers.tracker}]
"""
    if answers.tracker == "linear":
        values = {"team_key": answers.linear_team}
        account_field, key = "worker_author_name", "LINEAR_API_KEY"
    else:
        text = f"""
[labels]
# Jira labels cannot contain spaces.
ready_for_work = {_quote(_ready_label(answers))}
{text}"""
        values = {"base_url": _jira_url(answers), "project_key": answers.jira_project}
        account_field, key = "worker_author_id", "JIRA_API_TOKEN"
    text += "".join(f"{name} = {_quote(value)}\n" for name, value in values.items() if value)
    if answers.worker_account:
        text += f"# ID of the account that {key} belongs to.\n"
        text += f"{account_field} = {_quote(answers.worker_account)}\n"
    if answers.state_ready:
        text += "# The state of an issue that goes back into the queue.\n"
        text += f"state_ready = {_quote(answers.state_ready)}\n"
    return text


def _compare(root: Path, contents: dict[str, str | None]) -> tuple[PlannedFile, ...]:
    """Compare the planned files with those in the repository. Any conflict is an error."""
    conflicts = {}
    files = []
    for path, content in contents.items():
        target = root / path
        action = "create"
        parts = _with_parents(root, target)
        if link := next((p for p in parts if p.is_symlink()), None):
            reason = "is a symbolic link, and init writes nothing behind one"
            conflicts[link.relative_to(root).as_posix()] = reason
        elif file := next((p for p in parts[1:] if p.exists() and not p.is_dir()), None):
            conflicts[file.relative_to(root).as_posix()] = "is a file, not a folder"
        elif target.exists():
            if target.is_file() and content is None and path != DEFAULT_CONFIG_FILENAME:
                action = "exists"
            elif target.is_file() and content and _is_same(target, _read(target), content):
                action, content = "unchanged", _read(target)
            else:
                conflicts[path] = "exists, with other content"
        files.append(PlannedFile(path, action, content))

    names = {workflow_name(text): file for file, text in _templates("full").items()}
    for file in workflow_files(root):
        path = f"{WORKFLOWS_DIR}/{file.name}"
        if path in contents:
            continue
        text = _read(file)
        name = workflow_name(text)
        if name in names and names[name] != file.name:
            conflicts[path] = f"has the same workflow name as {names[name]}: {name!r}"
        elif name in names or _LOOP_CALL_RE.search(text):
            conflicts[path] = "runs a part of the loop that this set-up does not have"
    if conflicts:
        for file in files:
            if file.action == "exists":
                conflicts[file.path] = "may have other content"
        listed = "".join(f"\n  {_escape(path)}: {reason}" for path, reason in conflicts.items())
        raise InitError(
            f"These files are in the way, and init never replaces a file:{listed}\n"
            "To let init write them anew, remove them, and start again:\n"
            f"  {_in_root(root)}git rm {_escape(shlex.join(conflicts))}\n"
            "Git keeps the old ones, so it refuses a file that is not committed as it is. Save what "
            "you need of that one, delete it yourself, and start again."
        )
    return tuple(files)


def _in_root(root: Path) -> str:
    """The start of a command with paths of the repository. It may be run in a subfolder."""
    return f"cd {shlex.quote(str(root))} && "


def _with_parents(root: Path, target: Path) -> list[Path]:
    """Return `target` and the folders between it and `root`."""
    return [target, *(p for p in target.parents if p != root and root in p.parents)]


def _read(path: Path) -> str:
    # `read_text` turns "\r\n" into "\n", which git may have changed on Windows.
    return path.read_text(encoding="utf-8", errors="replace")


def write_files(plan: Plan) -> tuple[str, ...]:
    """Write the files that are missing: all of them, or none. Return their paths."""
    if plan.questions:
        raise InitError("There are open questions, so nothing was written.")
    root = plan.repo.root
    # The repository may have changed since the plan was made.
    files = _compare(root, {file.path: file.content for file in plan.files})
    created: list[Path] = []
    written = []
    try:
        for file in files:
            if file.action != "create" or file.content is None:
                continue
            target = root / file.path
            for folder in reversed(_with_parents(root, target)[1:]):
                if not folder.exists():
                    folder.mkdir()
                    created.append(folder)
            # "x" fails if the path exists, also as a link that leads nowhere.
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                created.append(target)
                stream.write(file.content)
            written.append(file.path)
    except BaseException as exc:
        for path in reversed(created):
            with contextlib.suppress(OSError):
                path.rmdir() if path.is_dir() else path.unlink()
        if isinstance(exc, OSError):
            raise InitError(f"Could not write the files, so none was kept: {exc}") from exc
        raise
    return tuple(written)


# ---------------------------------------------------------------------------
# The output
# ---------------------------------------------------------------------------


def _option(field: str) -> str:
    return "--" + field.replace("_", "-")


def _to_answer(plan: Plan) -> tuple[Question, ...]:
    """The open questions, without those that `--apply` answers by creating an App."""
    new = {f"{app.role}_login" for app in plan.apps if app.can_create}
    return tuple(question for question in plan.questions if question.field not in new)


def next_command(plan: Plan) -> str:
    """The command that has all answers, with `<...>` where a value is missing."""
    words = ["rf-ci", "init"]
    for field in fields(plan.options):
        value = getattr(plan.options, field.name)
        for item in value if isinstance(value, tuple) else (value,):
            is_basic = field.name == "mode" or (
                field.name == "tracker" and plan.options.mode == "full"
            )
            if item and (item != field.default or is_basic):
                words += [_option(field.name), item]
    for question in _to_answer(plan):
        values: tuple[str, ...] = (f"<{question.field.replace('_', ' ')}>",)
        if question.field == "check":
            # The missing ones may matter most, such as tests in a matrix. So this command
            # does not work until someone has decided about them.
            sure = tuple(check.name for check in plan.ci.checks if not check.may_be_skipped)
            values = (*sure, "<other check, or leave this out>") if sure else values
        for value in values:
            words += [question.option, value]
    return shlex.join(words)


def to_json(
    plan: Plan, written: tuple[str, ...] = (), *, installed: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The plan for programs. `tests/test_init.py` documents the format."""
    is_open = bool(plan.questions)
    return {
        "schema": 1,
        "status": "questions" if is_open else "ready",
        "questions": [
            {
                "option": question.option,
                "text": question.text,
                "candidates": list(question.candidates),
            }
            for question in plan.questions
        ],
        "next_command": next_command(plan),
        "applied": [],  # What `init_apply` has changed on GitHub.
        "written": list(written),
        "repository": plan.repo.full_name,
        "directory": str(plan.repo.root),
        "default_branch": plan.repo.default_branch,
        "mode": plan.options.mode,
        "tracker": plan.options.tracker,
        "release": asdict(plan.release),
        # Long, and of no use before all of them are known.
        "files": [{**asdict(f), "content": None if is_open else f.content} for f in plan.files],
        "checks": {
            "required": list(plan.required_checks),
            "found": [asdict(check) for check in plan.ci.checks],
            "unresolved": [asdict(item) for item in plan.ci.unresolved],
        },
        "ci_workflows": list(plan.ci_workflows),
        "tracker_states": [asdict(s) for s in plan.tracker.states] if plan.tracker else [],
        "apps": [asdict(app) for app in plan.apps],
        "labels": [asdict(label) for label in plan.labels],
        "variables": [asdict(variable) for variable in plan.variables],
        "secrets": [asdict(secret) for secret in plan.secrets],
        "repository_settings": [asdict(setting) for setting in plan.repo_settings],
        "after_merge": f"To start the loop, {_after_merge(plan.options)}",
        "left": [asdict(step) for step in steps_left(plan, installed)],
        "notes": list(plan.notes),
    }


def to_text(
    plan: Plan,
    written: tuple[str, ...] = (),
    *,
    installed: frozenset[str] = frozenset(),
    dry_run: bool = True,
    suffix: str = " --dry-run",
) -> str:
    """The plan for people. `suffix` completes the command that answers the questions."""
    options, repo, release = plan.options, plan.repo, plan.release
    lines = [
        f"Set-up of recursion-foundry-ci v{release.version} for {repo.full_name}",
        f"  Folder: {repo.root}",
        f"  Mode: {options.mode} ({MODES[options.mode]})",
    ]
    if options.mode == "full":
        lines.append(f"  Issues from: {TRACKERS[options.tracker]}")

    lines += ["", "Checks of pull requests, from the workflow files"]
    for check in plan.ci.checks:
        state = (
            "may be skipped, and then counts as green" if check.may_be_skipped else "always runs"
        )
        required = "required, " if check.name in plan.required_checks else ""
        lines.append(f"  {check.name} ({check.workflow_file}): {required}{state}")
    for name in plan.required_checks:
        if name not in {check.name for check in plan.ci.checks}:
            lines.append(f"  {name}: required, not found in the files")
    for item in plan.ci.unresolved:
        job = f", job {item.job_id}" if item.job_id else ""
        lines.append(f"  Not clear: {item.workflow_file}{job}: {item.reason}")
    if not plan.ci.checks and not plan.ci.unresolved:
        lines.append("  None found")

    lines += ["", "Files"]
    for file in plan.files:
        state = "written" if file.path in written else file.action
        lines.append(f"  {state}: {describe_file(file.path)}")
    lines.append(f"  The workflows run commit {release.commit} (v{release.version}).")
    if plan.ci_workflows:
        lines.append(f"  {CI_GATE} starts after: {', '.join(plan.ci_workflows)}")
    config = plan.files[0].content
    if config and plan.files[0].action == "create" and not written:
        lines += ["", f"Content of {DEFAULT_CONFIG_FILENAME}"]
        lines += [f"  {line}".rstrip() for line in config.splitlines()]

    lines += ["", "What is left to do", *step_lines(steps_left(plan, installed))]
    if names := _set_already(plan):
        lines.append(f"  There already: {names}")
    if plan.notes:
        lines += ["", "Notes", *(f"  - {note}" for note in plan.notes)]
    if plan.questions:
        lines += ["", "Open questions"]
        for number, question in enumerate(plan.questions, 1):
            lines.append(f"  {number}. {question.text}")
            if question.candidates and question.field != "check":
                lines.append(f"     Possible: {', '.join(question.candidates)}")
            lines.append(f"     Answer with {question.option}")
        hint = "Answer the questions, for example with"
        if not _to_answer(plan):
            hint = "To create the Apps and change GitHub, without another question, run"
            suffix = " --apply"
        lines += ["", f"Nothing was written. {hint}{UVX_HINT}:"]
        lines.append(f"  {next_command(plan)}{suffix}")
    elif written:
        lines += ["", "The files are written. Now do the steps above."]
    elif all(file.action == "unchanged" for file in plan.files):
        lines += ["", "All files are there already. Nothing was written."]
    elif dry_run:
        lines += ["", f"Nothing was written. To write the files, run{UVX_HINT}:"]
        lines.append(f"  {next_command(plan)}")
    # The names of jobs and files may come from someone else.
    return "".join(f"{_escape(line)}\n" for line in lines)


def describe_file(path: str) -> str:
    if path.startswith(".opencode/"):
        return f"{path} (the loop needs it in your .opencode folder)"
    name = path.removeprefix(f"{WORKFLOWS_DIR}/")
    return f"{path} ({WORKFLOWS[name]})" if name in WORKFLOWS else path


def steps_left(plan: Plan, installed: frozenset[str] = frozenset()) -> tuple[Step, ...]:
    """What is left to do, in this order. `installed` has the roles of the installed Apps."""
    repo = plan.repo
    target = f"--repo {shlex.quote(repo.full_name)}"
    apps_url = repo.apps_url or "https://github.com/settings/apps"
    steps = []
    app_pages = {}
    for app in plan.apps:
        permissions = ", ".join(f"{name}: {level}" for name, level in app.permissions.items())
        title = f"{app.role.title()} App"
        if app.login is None:
            text = f"Create the {title} and install it on {repo.full_name}. "
            if app.can_create:
                text += (
                    f"init can create it with you, as {app.suggested_name}, and then stores its "
                    "client ID and key. "
                )
            text += f"Its permissions: {permissions}"
            steps.append(Step("app", app.role, text, url=apps_url))
            continue
        slug = app.login.removesuffix("[bot]")
        app_pages[app.role] = f"{apps_url}/{slug}"
        if app.role not in installed:
            text = (
                f"Install the {title} {slug} on {repo.full_name}, if it is not listed at "
                f"https://github.com/{repo.full_name}/settings/installations. It needs these "
                f"permissions: {permissions}. To change them: {app_pages[app.role]}/permissions. "
                'Then accept the change where it is listed, under "Configure"'
            )
            url = f"https://github.com/apps/{slug}/installations/new"
            steps.append(Step("app", app.role, text, url=url))

    for label in plan.labels:
        if label.where == "github" and not label.exists:
            command = (
                f"gh label create {shlex.quote(label.name)} {target} --color {label.color} "
                f"--description {shlex.quote(label.description)}"
            )
            steps.append(Step("label", label.name, label.description, command))
    if elsewhere := [label.name for label in plan.labels if label.where != "github"]:
        text = f"In {TRACKERS[plan.options.tracker]}, create the labels {', '.join(elsewhere)}"
        steps.append(Step("label", "", text))

    values = variable_values(plan.options)
    # init stores these itself when it creates the App.
    by_init = {name for app in plan.apps if app.can_create for name in setting_names(app.role)}
    for setting in plan.variables:
        if not setting.is_set and setting.name not in by_init:
            command = _set_variable(repo, setting.name, values.get(setting.name, ""))
            steps.append(Step("variable", setting.name, setting.purpose, command))
    for setting in plan.secrets:
        if setting.is_set or setting.name in by_init:
            continue
        # The prompt of `gh` takes only one line.
        role, is_key, _ = setting.name.partition("_APP_PRIVATE_KEY")
        source = f" < path/to/{role.lower()}.private-key.pem" if is_key else ""
        text = setting.purpose
        if is_key and (page := app_pages.get(role.lower())):
            text += f". If you do not have it, generate a new one at {page}"
        command = f"gh secret set {setting.name} {target}{source}"
        steps.append(Step("secret", setting.name, text, command))

    for item in plan.repo_settings:
        steps.append(Step("repository-setting", item.id, item.text, url=item.url))

    planned = [file.path for file in plan.files]
    if _has_own_opencode(repo.root):
        # Also new ones that git ignores. In place of a file behind a link, git has the link.
        parts = [_with_parents(repo.root, repo.root / path) for path in OPENCODE_FILES]
        paths = [next((p for p in reversed(x) if p.is_symlink()), x[0]) for x in parts]
        args = ("ls-files", "--cached", "--others", "--", *map(str, paths))
        planned += _git(repo.root, *args, problem="No files").splitlines()
    # Also those that the user has removed.
    paths = (*planned, *(f"{WORKFLOWS_DIR}/{name}" for name in WORKFLOWS))
    args = ("status", "--porcelain", "--untracked-files=normal", "--", *paths)
    status = _git(repo.root, *args, problem="No git status")
    # The status does not show files that git ignores.
    tracked = _git(repo.root, "ls-files", "--", *planned, problem="No files").splitlines()
    main = repo.default_branch
    unmerged = "unknown"  # Without a fetch, there may be no origin/main.
    with contextlib.suppress(InitError):
        args = ("diff", "--name-only", f"origin/{main}", "--", *paths)
        unmerged = _git(repo.root, *args, problem="No such branch")
    if status or not set(planned) <= set(tracked):
        # Only the user knows on which branch, and whether there is a pull request already.
        text = (
            f"Commit these files on a new branch from {main}, push it, open a pull request, and "
            "merge it. If this set-up has an open pull request already, use its branch"
        )
        # The last commit has files that init writes.
        if any(line[0] not in "?A" and ".opencode/" not in line for line in status.splitlines()):
            text += (
                ". If the old ones had settings of your own, put them back before you commit: after "
                "this command, `git diff --cached` shows what changed"
            )
        if any(path.startswith(".opencode") for path in planned):
            text += (
                f". The files in .opencode belong to the set-up: on {main}, that folder replaces "
                "the built-in one. If the agents need others of yours there, add them too"
            )
        needed = _needed_opencode(repo.root, plan.options.mode)
        there = {path: ours for path, ours in needed.items() if (repo.root / path).is_file()}
        if own := [path for path, ours in there.items() if _read(repo.root / path) != ours]:
            text += (
                f". The loop will use your own {', '.join(own)}. Make sure that the agent can do "
                "what ours does, such as run `gh` in the shell and submit a review. To use ours "
                "instead, rename yours and start again"
            )
        # Those that the user has deleted without `git rm`.
        gone = _git(repo.root, "ls-files", "--deleted", "--", *paths, problem="No files")
        listed = dict.fromkeys([*planned, *gone.splitlines()])
        args = ("ls-files", "--cached", "--others", "--ignored", "--exclude-standard")
        ignored = _git(repo.root, *args, "--", *listed, problem="No files")
        if ignored:
            names = ", ".join(ignored.splitlines())
            text += f". The command needs `-f`, because git ignores {names}"
        force = "-f " if ignored else ""
        command = f"{_in_root(repo.root)}git add {force}{shlex.join(listed)}"
        steps.append(Step("files", "", text, command))
    elif unmerged:
        text = (
            f"The files are committed, but not on {main}, as far as this clone knows. Unless that "
            f"is done: push them, open a pull request, and merge it into {main}"
        )
        steps.append(Step("files", "", text))
    text = f"After the files are merged: {_after_merge(plan.options)}"
    return (*steps, Step("start", "", text))


def _set_already(plan: Plan) -> str:
    names = [item.name for item in (*plan.variables, *plan.secrets) if item.is_set]
    names += [label.name for label in plan.labels if label.exists]
    return ", ".join(names)


def step_lines(steps: tuple[Step, ...]) -> list[str]:
    headings = {
        "label": "Labels",
        "variable": "Variables. A command without a value asks for it",
        "secret": "Secrets. The commands ask for the value, unless they read a file",
    }
    lines: list[str] = []
    for step in steps:
        if step.kind not in headings or not step.command:
            lines.append(f"  - {step.text}")
        elif (heading := f"  - {headings[step.kind]}") not in lines:
            lines.append(heading)
        lines += [f"    {line}" for line in (step.command, step.url) if line]
        if step.kind in ("variable", "secret"):
            lines.append(f"      {step.text}")
    return lines
