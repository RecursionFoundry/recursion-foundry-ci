"""Read-only discovery of the values `.agentic-ci.toml` needs (REC-100).

`discover_ci` reads a repository's workflow files. `discover_linear` and
`discover_jira` ask the tracker who the worker is and which states exist.

A wrong name in `[checks].required` makes the loop wait for a check that never
appears. So the workflow reader handles only the YAML it is sure about and reports
everything else in `CiDiscovery.unresolved`, with the reason, instead of guessing.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from recursion_foundry_ci.jira import UrllibJiraClient
from recursion_foundry_ci.linear import UrllibLinearClient

# How the reason for a workflow with a filter on `pull_request` starts.
NOT_EVERY_PR = "does not run on every PR"


@dataclass(frozen=True)
class CheckCandidate:
    """A check that, going by the workflow files, runs on every PR to the default branch."""

    name: str  # Exact check-run name, for `[checks].required`.
    workflow_file: str
    job_id: str
    # The job has an `if:`, or a `needs:` that can fail. A skipped job reports its check
    # as `skipped`, which `[checks].green_conclusions` accepts by default. So such a
    # check can be green without having tested anything, or before another run on the
    # same commit (for `push`, or for a label) has started the job.
    may_be_skipped: bool


@dataclass(frozen=True)
class UnresolvedItem:
    """A job, or a workflow or its name (`job_id == ""`), that could not be used."""

    workflow_file: str
    job_id: str
    reason: str


@dataclass(frozen=True)
class CiDiscovery:
    # Names of the workflows that run on every PR, for W5's `workflow_run.workflows`.
    workflow_names: tuple[str, ...]
    checks: tuple[CheckCandidate, ...]
    unresolved: tuple[UnresolvedItem, ...]
    # The names of all workflows that run on `pull_request`, also of those that a filter
    # keeps from some PRs, by file.
    name_by_file: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TrackerState:
    name: str
    # Linear state type ("unstarted") or Jira status category ("new"): the values
    # that `[linear].intake_allowed_state_types` and
    # `[jira].intake_allowed_state_categories` list.
    kind: str


@dataclass(frozen=True)
class TrackerDiscovery:
    # Immutable account ID, for `[linear].worker_author_name` (the user UUID, also
    # for an app) or `[jira].worker_author_id` (the `accountId`).
    account_id: str
    states: tuple[TrackerState, ...]


def discover_linear(*, team_key: str, api_url: str | None = None) -> TrackerDiscovery:
    """Look up the `LINEAR_API_KEY` identity and the team's workflow states."""
    client = UrllibLinearClient.from_env(team_key=team_key, api_url=api_url)
    account_id = client.viewer_id()
    states = tuple(TrackerState(*state) for state in client.list_workflow_states())
    return TrackerDiscovery(account_id, states)


def discover_jira(*, base_url: str, project_key: str) -> TrackerDiscovery:
    """Look up the `JIRA_EMAIL` / `JIRA_API_TOKEN` identity and the project's statuses."""
    client = UrllibJiraClient.from_env(base_url=base_url, project_key=project_key)
    account_id = client.verify_credentials()
    states = tuple(TrackerState(*state) for state in client.list_project_statuses())
    return TrackerDiscovery(account_id, states)


def discover_ci(
    repo_root: str | Path, *, default_branch: str = "main", disabled: Collection[str] = ()
) -> CiDiscovery:
    """Find the CI workflow names and check names of PRs to `default_branch`.

    `disabled` holds the names of workflow files to leave out, because GitHub does not
    run them. The files do not show that.
    """
    names: dict[str, str] = {}
    checks: list[CheckCandidate] = []
    unresolved: list[UnresolvedItem] = []
    # Files of the jobs that can report a check on a PR, by check name.
    reporters: defaultdict[str, list[str]] = defaultdict(list)
    for path in workflow_files(repo_root):
        if path.name in disabled:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
            _read_workflow(text, path.name, default_branch, names, checks, unresolved, reporters)
        except (_Unresolved, UnicodeDecodeError) as exc:
            unresolved.append(UnresolvedItem(path.name, "", str(exc)))

    # Required checks are matched by name only. So another job could pass before this one
    # has started, or block the PR with a failure that is not CI's.
    for check in checks:
        files = reporters[check.name]
        if len(files) > 1:
            reason = (
                f"{len(files)} jobs can report a check named {check.name!r}: {', '.join(files)}"
            )
            unresolved.append(UnresolvedItem(check.workflow_file, check.job_id, reason))
    partial = {item.workflow_file for item in unresolved if not item.job_id}
    return CiDiscovery(
        workflow_names=tuple(dict.fromkeys(n for file, n in names.items() if file not in partial)),
        checks=tuple(check for check in checks if len(reporters[check.name]) == 1),
        unresolved=tuple(unresolved),
        name_by_file=names,
    )


def workflow_files(repo_root: str | Path) -> list[Path]:
    paths = sorted(Path(repo_root, ".github", "workflows").glob("*"))
    return [path for path in paths if path.suffix in (".yml", ".yaml") and path.is_file()]


def workflow_name(text: str) -> str | None:
    """Return the `name:` of a workflow, or None if it has none that can be read."""
    try:
        workflow = _parse_mapping(_drop_document_start(text.split("\n")))
        return _static_name(workflow["name"]) if "name" in workflow else None
    except _Unresolved:
        return None


def _read_workflow(
    text: str,
    file: str,
    default_branch: str,
    names: dict[str, str],
    checks: list[CheckCandidate],
    unresolved: list[UnresolvedItem],
    reporters: defaultdict[str, list[str]],
) -> None:
    if re.search(r"[^\S \t\r\n]", text):
        # YAML and Python disagree on these, for example on whether one ends a line.
        raise _Unresolved("contains whitespace other than spaces, tabs and line breaks")
    workflow = _parse_mapping(_drop_document_start(text.split("\n")))
    if "on" not in workflow or "jobs" not in workflow:
        raise _Unresolved("not a workflow: `on` or `jobs` is missing")
    triggers: dict[str, _Node] = {}
    reports_on_prs = True  # Unless the triggers can be read and say otherwise.
    try:
        triggers = _read_triggers(workflow["on"])
        reports_on_prs = _may_report_on_prs(triggers)
        if _starts_for_no_commit(triggers):
            return
        if "pull_request" in triggers:
            if name := workflow_name(text):
                names[file] = name
            _require_every_pr(_mapping(triggers["pull_request"]), default_branch)
    finally:
        if reports_on_prs:
            for name in _job_names(workflow):
                reporters[name].append(file)
    if "pull_request" not in triggers:
        if reports_on_prs and "push" in triggers:
            raise _Unresolved(
                "runs on `push`, but not on `pull_request`, as ci-review-gate.yml needs it"
            )
        return

    try:
        if "name" not in workflow:
            raise _Unresolved("has no `name`, which ci-review-gate.yml needs to find it")
        _static_name(workflow["name"])
    except _Unresolved as exc:
        unresolved.append(UnresolvedItem(file, "", str(exc)))

    for job_id, node in _mapping(workflow["jobs"]).items():
        try:
            job = _mapping(node)
            if "uses" in job:
                raise _Unresolved(
                    "calls a reusable workflow, whose checks are named `caller / callee`"
                )
            if "strategy" in job and "matrix" in _mapping(job["strategy"]):
                raise _Unresolved(
                    "has a matrix, so its check names depend on the matrix values. Require a "
                    "job with `if: always()` that fails unless this one succeeded"
                )
            ignores_failure = job.get("continue-on-error", _Node("false")).inline
            if ignores_failure.partition("#")[0].strip() != "false":
                raise _Unresolved(
                    "has `continue-on-error`: if it fails, the workflow goes on, but its check is red"
                )
            name = _static_name(job["name"]) if "name" in job else job_id
            checks.append(CheckCandidate(name, file, job_id, _may_be_skipped(job)))
        except _Unresolved as exc:
            unresolved.append(UnresolvedItem(file, job_id, str(exc)))


def _read_triggers(node: _Node) -> dict[str, _Node]:
    """Read any form of `on:` (one event, a list, or a mapping)."""
    first = next(_content(node.children), "")
    if node.inline or first.lstrip().startswith("-"):
        return {event: _Node("") for event in _str_list(node)}
    return _mapping(node)


def _may_report_on_prs(triggers: dict[str, _Node]) -> bool:
    """Whether the workflow's checks can land on the head commit of a PR."""
    # The prefixes include `pull_request_target`, `pull_request_review` and
    # `deployment_status`. Apart from `push` (below), other events run on the default
    # branch, a tag or a merge queue commit. The exception is `workflow_dispatch`: it can
    # run on a PR branch if someone picks one, but counting it would drop good names in
    # many repositories.
    on_pr_heads = ("pull_request", "deployment", "create", "registry_package")
    if any(event.startswith(on_pr_heads) for event in triggers):
        return True
    if "push" not in triggers:
        return False
    push = _mapping(triggers["push"])
    if "branches" in push:
        # A branch listed by its full name is taken to be a long-lived one, such as `main`.
        return any(re.search(r"[*?+!\[]", pattern) for pattern in _str_list(push["branches"]))
    # With only a tag filter, pushes to branches start nothing.
    return "branches-ignore" in push or not any(key.startswith("tags") for key in push)


def _job_names(workflow: dict[str, _Node]) -> Iterator[str]:
    """Yield the job names that can be read.

    Includes matrix jobs and reusable workflow calls, which report their plain name
    when they are skipped.
    """
    for job_id, node in _mapping(workflow["jobs"]).items():
        try:
            job = _mapping(node)
            yield _static_name(job["name"]) if "name" in job else job_id
        except _Unresolved:
            continue


def _starts_for_no_commit(triggers: dict[str, _Node]) -> bool:
    """Whether it only waits for drafts to be marked ready, as W5 does. That is no CI."""
    if "pull_request" not in triggers or "push" in triggers:
        return False
    types = _mapping(triggers["pull_request"]).get("types")
    return types is not None and _str_list(types) == ["ready_for_review"]


def _require_every_pr(filters: dict[str, _Node], default_branch: str) -> None:
    """Raise unless `pull_request` starts for every new commit of every PR."""
    for key, node in filters.items():
        if key == "types":
            if {"opened", "synchronize"} <= set(_str_list(node)):
                continue
        elif key == "branches":
            patterns = set(_str_list(node))
            matching = {default_branch, "**"} | (set() if "/" in default_branch else {"*"})
            if patterns & matching and not any(p.startswith("!") for p in patterns):
                continue
        raise _Unresolved(f"{NOT_EVERY_PR}: `pull_request` has a `{key}` filter")


def _may_be_skipped(job: dict[str, _Node]) -> bool:
    if "if" not in job:
        return "needs" in job
    condition = "\n".join([_COMMENT_RE.sub("", job["if"].inline), *_content(job["if"].children)])
    return condition not in ("always()", "${{ always() }}")


def _static_name(node: _Node) -> str:
    name = _scalar(node)
    if "${{" in name:
        raise _Unresolved(f"the name {name!r} contains an expression")
    if not name or name != name.strip():
        raise _Unresolved(f"the name {name!r} is empty or has spaces around it")
    return name


# ---------------------------------------------------------------------------
# Minimal YAML reader. It splits block mappings by indentation and reads a value
# only when asked to, so `steps`, scripts and other unused parts are never parsed.
# ---------------------------------------------------------------------------


class _Unresolved(ValueError):
    """The workflow uses something this module does not resolve."""


@dataclass
class _Node:
    """An unparsed value: the text after `key:` and the raw lines that belong to it."""

    inline: str
    children: list[str] = field(default_factory=list)


_QUOTED = r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'"""
_KEY_RE = re.compile(rf"(?P<key>{_QUOTED}|[A-Za-z_][\w.-]*)\s*:(?:\s+(?P<value>.*))?")
_QUOTED_RE = re.compile(rf"(?P<quoted>{_QUOTED})(?:\s+#.*)?")
_ANCHOR_RE = re.compile(r"^&\S+\s*")
_COMMENT_RE = re.compile(r"(?:^|\s+)#.*")
_FLOW_TOKEN_RE = re.compile(
    rf"\s+|(?<!\S)#[^\n]*|(?P<token>{_QUOTED}|[\[\]{{}},]|[^\s\[\]{{}},\"'#](?:[^\[\]{{}},\n#]|(?<=\S)#)*)"
)
# Plain scalars that YAML reads as null, a boolean or a number, not as a string.
_NON_STRING_RE = re.compile(
    r"~|null|true|false|[-+]?(?:0[xo][\da-f]+|(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?|\.inf)|\.nan",
    re.IGNORECASE,
)


def _content(lines: list[str]) -> Iterator[str]:
    """Yield the lines that are neither blank nor a comment."""
    return (line for line in lines if line.strip() and not line.lstrip().startswith("#"))


def _drop_document_start(lines: list[str]) -> list[str]:
    first = next(_content(lines), "")
    if _COMMENT_RE.sub("", first).rstrip() == "---":
        return lines[lines.index(first) + 1 :]
    return lines


def _parse_mapping(lines: list[str]) -> dict[str, _Node]:
    """Split a block mapping into its keys and their unparsed values."""
    entries: dict[str, _Node] = {}
    node = _Node("")
    indent = -1
    for line in lines:
        text = line.strip()
        depth = len(line) - len(line.lstrip(" "))
        if entries and (not text or depth > indent):
            # Includes block scalar text, whatever it looks like.
            node.children.append(line)
            continue
        if not text or text.startswith("#"):
            continue
        if not entries:
            indent = depth
        elif depth == indent and (
            re.match(r"-(\s|$)", text)
            if not node.inline
            else node.inline[0] + text[0] in ("[]", "{}")
        ):
            # A list, or the bracket that closes a value, may be indented only as far as its key.
            node.children.append(line)
            continue
        match = _KEY_RE.fullmatch(text)
        if depth != indent or not match or line[depth] == "\t":
            raise _Unresolved(f"unsupported YAML: {text!r}")
        key = match["key"]
        if key[0] in "\"'":
            key = _unquote(key)
        if key in entries:
            raise _Unresolved(f"duplicate YAML key {key!r}")
        value = _ANCHOR_RE.sub("", match["value"] or "")
        node = entries[key] = _Node("" if value.startswith("#") else value)
    for node in entries.values():
        # An unclosed quote or bracket could make the lines after it look like keys.
        if node.inline[:1] in ("[", "{"):
            _flow_tokens(node)
        elif node.inline[:1] in ('"', "'"):
            _unquote(node.inline)
    return entries


def _mapping(node: _Node) -> dict[str, _Node]:
    if node.inline in ("", "~", "null"):
        return _parse_mapping(node.children)
    if node.inline.startswith("{") and _flow_tokens(node) == ["{", "}"]:
        return {}
    raise _Unresolved(f"unsupported YAML: {node.inline!r} where a block mapping was expected")


def _str_list(node: _Node) -> list[str]:
    """Read a string, `[a, b]`, or a block list of strings."""
    if node.inline.startswith("["):
        items = _flow_tokens(node)[1:-1]
        if any((token == ",") != (index % 2 == 1) for index, token in enumerate(items)):
            raise _Unresolved(f"unsupported YAML list: {node.inline!r}")
        return [_scalar(_Node(item)) for item in items[::2]]
    if node.inline:
        return [_scalar(node)]
    values = []
    lines = list(_content(node.children))
    for line in lines:
        match = re.fullmatch(r"(\s*)-\s+(.*)", line)
        if not match or not lines[0].startswith(match[1] + "-"):
            raise _Unresolved(f"unsupported YAML list item: {line.strip()!r}")
        values.append(_scalar(_Node(match[2].strip())))
    return values


def _scalar(node: _Node) -> str:
    """Read a one-line string."""
    if next(_content(node.children), None) is not None:
        raise _Unresolved("unsupported YAML: a value that spans several lines")
    if node.inline[:1] in ('"', "'"):
        return _unquote(node.inline)
    text = _COMMENT_RE.sub("", node.inline, count=1).rstrip()
    if (
        not text
        or text[0] in "[]{},&*!|>%@`"
        or re.search(r"^[-?:](\s|$)|:(\s|$)", text)
        or _NON_STRING_RE.fullmatch(text)
    ):
        raise _Unresolved(f"unsupported YAML: {text!r} where a string was expected")
    return text


def _unquote(text: str) -> str:
    match = _QUOTED_RE.fullmatch(text)
    if not match or "\n" in text:
        raise _Unresolved(f"unsupported YAML string: {text!r}")
    quoted = match["quoted"]
    if quoted[0] == "'":
        return quoted[1:-1].replace("''", "'")
    try:
        # JSON escapes are the common subset. Others, such as `\x41`, are not resolved.
        return json.loads(quoted)
    except ValueError as exc:
        raise _Unresolved(f"unsupported YAML string: {text!r}") from exc


def _flow_tokens(node: _Node) -> list[str]:
    """Split a complete `[...]` or `{...}` value, which may span lines, into tokens."""
    text = "\n".join([node.inline, *node.children]).strip()
    tokens: list[str] = []
    closing: list[str] = []
    position = 0
    while position < len(text):
        match = _FLOW_TOKEN_RE.match(text, position)
        if not match or (tokens and not closing and match["token"]):
            break
        position = match.end()
        token = (match["token"] or "").strip()
        if token in ("[", "{"):
            closing.append("]" if token == "[" else "}")
        elif token in ("]", "}") and closing.pop() != token:
            break
        if token:
            tokens.append(token)
    else:
        if not closing:
            return tokens[:-2] + tokens[-1:] if tokens[-2] == "," else tokens
    raise _Unresolved(f"unsupported YAML: {node.inline!r}")
