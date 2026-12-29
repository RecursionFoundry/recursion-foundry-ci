"""Declarative `.agentic-ci.toml` configuration loader and validator."""

from __future__ import annotations

import ipaddress
import re
import tomllib
import unicodedata
import urllib.parse
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_FILENAME = ".agentic-ci.toml"
VALID_HITL_BACKENDS = frozenset({"github_comment", "slack", "telegram", "webhook", "noop"})
VALID_TRACKER_BACKENDS = frozenset({"github", "linear", "jira"})
VALID_PR_ADMISSION_MODES = frozenset({"label", "authors", "same_repo"})
# Admitted only with the `ai_pr` label. Their PRs change action versions, and
# `pull_request_review` runs the PR's own workflow files with secrets. The job
# gates of W3 and W4 repeat this list.
DEPENDENCY_BOT_LOGINS = frozenset({"dependabot[bot]", "renovate[bot]"})
# Jira state *categories* (the coarse Jira Cloud tri-state whose JQL mapping is
# configurable per workspace). Intake eligibility narrows to these; lowercase
# canonical keys only.
VALID_JIRA_STATE_CATEGORIES = frozenset({"new", "indeterminate", "done"})
DEFAULT_LINEAR_API_URL = "https://api.linear.app/graphql"
# `parsed.hostname` from `urlsplit` is already lowercased, so the DNS hostname
# pattern only needs lowercase letters/digits (strict label rules: no empty
# labels, no leading/trailing hyphens, no dots-only degenerate hosts).
_DNS_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$"
)
_JIRA_PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_JIRA_LABEL_MAX_LENGTH = 255


def has_unsafe_author_chars(value: str) -> bool:
    """Return True if `value` contains control, format (zero-width/bidi), or surrogate chars."""
    if _CONTROL_CHARS_RE.search(value):
        return True
    return any(unicodedata.category(ch).startswith("C") for ch in value)


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or fails validation."""


@dataclass(frozen=True)
class RepoConfig:
    default_branch: str = "main"
    branch_prefix: str = "agent/issue-"
    allow_fork_prs: bool = False


@dataclass(frozen=True)
class BotsConfig:
    worker_login: str = "ci-worker[bot]"
    reviewer_login: str = "ci-reviewer[bot]"
    commit_author_name: str = "agent-worker[bot]"
    commit_author_email: str = "agent-worker[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class LabelsConfig:
    ready_for_work: str = "Ready for work"
    ai_pr: str = "ai-pr"
    review_requested: str = "ai-review-requested"
    review_pending: str = "ai-review-pending"
    approved: str = "ai-approved"
    needs_human: str = "needs-human"
    workflow_changes: str = "workflow-changes"
    container_labels: tuple[str, ...] = ("epic", "initiative")

    @property
    def loop_labels(self) -> tuple[str, ...]:
        """All loop-state labels tracked by the watchdog and state guards."""
        return (
            self.ai_pr,
            self.review_requested,
            self.review_pending,
            self.needs_human,
            self.approved,
        )

    @property
    def watchdog_skip_labels(self) -> tuple[str, ...]:
        """Loop labels that always make W6 skip a PR.

        The others can be left behind: `approved` without an approval backing it,
        `review_pending` when W3 or W4 never runs, `review_requested` when W2 dies early.
        """
        return (self.needs_human,)

    def spell(self, names: Iterable[str]) -> tuple[str, ...]:
        """Spell label names from GitHub as they are configured here.

        GitHub ignores case in label names: `Needs-Human` is the label `needs-human`.
        Not for Jira, where those are two labels. If both are configured, both are
        returned, so that no check misses its label.
        """
        configured = dict.fromkeys(
            (
                self.ready_for_work,
                self.workflow_changes,
                *self.loop_labels,
                *self.container_labels,
            )
        )
        spelled: list[str] = []
        for name in names:
            spelled += [c for c in configured if c.lower() == name.lower()] or [name]
        return tuple(spelled)


@dataclass(frozen=True)
class PrAdmissionConfig:
    """Which open PRs may enter the W2-W6 loop."""

    mode: str = "label"
    # REST `user.login` values, compared case-insensitively.
    allowed_authors: tuple[str, ...] = ()
    include_drafts: bool = False
    exclude_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChecksConfig:
    required: tuple[str, ...] = ()
    green_conclusions: tuple[str, ...] = ("success", "neutral", "skipped")
    poll_interval_seconds: int = 15
    poll_timeout_seconds: int = 1800


@dataclass(frozen=True)
class LimitsConfig:
    review_no_verdict_retries: int = 2
    ci_fix_retries: int = 2
    review_round_limit: int = 7
    watchdog_grace_minutes: int = 180
    watchdog_max_prs: int = 25


@dataclass(frozen=True)
class SecurityConfig:
    protected_paths: tuple[str, ...] = (
        r"^\.github/",
        r"^\.opencode/",
        r"^\.gitleaks\.toml$",
        r"^\.agentic-ci(?:\.[^/]+)?\.toml$",
    )


@dataclass(frozen=True)
class AgentConfig:
    runtime: str = "opencode"
    model: str = ""
    timeout_minutes: int = 120


@dataclass(frozen=True)
class HitlConfig:
    backend: str = "github_comment"
    question_timeout_seconds: int = 5400
    telegram_allowed_user_ids: tuple[int, ...] = ()
    slack_allowed_user_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrackerConfig:
    backend: str = "github"
    # REC-79: routine PR-lifecycle mirroring (started state on claim, review
    # state on approval, "W1 opened PR" comment) is delegated to the native
    # Linear/Jira GitHub integrations by default; only needs-human escalations
    # and intake (ready_for_work removal + ai-pr label) stay active.
    mirror_pr_lifecycle: bool = False


@dataclass(frozen=True)
class LinearConfig:
    team_key: str = ""
    api_url: str = DEFAULT_LINEAR_API_URL
    worker_author_name: str = ""
    state_in_progress: str = ""
    state_in_review: str = ""
    state_needs_human: str = ""
    state_done: str = ""
    # Dispatchable state the W6 orphan sweep restores when re-qualifying a
    # stranded claim (REC-41). W1's claim moves an issue to a *started* state
    # and the poller only dispatches `intake_allowed_state_types`, so a
    # re-queue that does not reset the state strands the issue permanently
    # (label present, poller-invisible, sweep-blind). Empty = no-op: the
    # sweep then escalates instead of re-queuing any issue stuck in a
    # non-intake state (fail-safe, never a silent strand).
    state_ready: str = ""
    # Linear state *types* whose issues are eligible for autonomous intake
    # (label-state machine stays the primary gate; this narrows further).
    # "started" is deliberately excluded: W1 claims an issue at dispatch by
    # moving it to its in-progress state, and a started issue must not
    # re-qualify for the scheduled poller even if the claim's label removal
    # failed (a re-qualified mid-flight issue would cancel in-flight workers
    # via W1's concurrency group and restart them forever).
    intake_allowed_state_types: tuple[str, ...] = ("backlog", "unstarted")
    # Max W1 dispatches per scheduled poller tick (PR 3b). Bounds agent fan-out
    # per 15-minute cycle so a bulk-labeled backlog cannot stampede the runner
    # fleet or Linear's rate limits in a single tick.
    poller_max_dispatch: int = 5


@dataclass(frozen=True)
class JiraConfig:
    base_url: str = ""
    project_key: str = ""
    worker_author_id: str = ""
    state_in_progress: str = ""
    state_in_review: str = ""
    state_needs_human: str = ""
    state_done: str = ""
    state_ready: str = ""
    # Jira state *categories* whose issues are eligible for autonomous intake
    # (label-state machine stays the primary gate; this narrows further).
    # Default ("new",) mirrors the linear default shape: "indeterminate" is
    # deliberately excluded because "indeterminate" states can include
    # mid-flight/human-escalated states that must not re-qualify for the
    # scheduled poller.
    intake_allowed_state_categories: tuple[str, ...] = ("new",)
    # Max W1 dispatches per scheduled poller tick (mirrors
    # [linear].poller_max_dispatch).
    poller_max_dispatch: int = 5


@dataclass(frozen=True)
class Config:
    repo: RepoConfig = field(default_factory=RepoConfig)
    bots: BotsConfig = field(default_factory=BotsConfig)
    labels: LabelsConfig = field(default_factory=LabelsConfig)
    pr_admission: PrAdmissionConfig = field(default_factory=PrAdmissionConfig)
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    hitl: HitlConfig = field(default_factory=HitlConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)
    linear: LinearConfig = field(default_factory=LinearConfig)
    jira: JiraConfig = field(default_factory=JiraConfig)

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to plain JSON-compatible Python types."""
        raw = asdict(self)
        # Convert tuples to lists for clean JSON output.
        raw["labels"]["container_labels"] = list(self.labels.container_labels)
        raw["pr_admission"]["allowed_authors"] = list(self.pr_admission.allowed_authors)
        raw["pr_admission"]["exclude_labels"] = list(self.pr_admission.exclude_labels)
        raw["checks"]["required"] = list(self.checks.required)
        raw["checks"]["green_conclusions"] = list(self.checks.green_conclusions)
        raw["security"]["protected_paths"] = list(self.security.protected_paths)
        raw["hitl"]["telegram_allowed_user_ids"] = list(self.hitl.telegram_allowed_user_ids)
        raw["hitl"]["slack_allowed_user_ids"] = list(self.hitl.slack_allowed_user_ids)
        raw["linear"]["intake_allowed_state_types"] = list(self.linear.intake_allowed_state_types)
        raw["jira"]["intake_allowed_state_categories"] = list(
            self.jira.intake_allowed_state_categories
        )
        return raw


def _expect_section(data: dict[str, Any], name: str) -> dict[str, Any]:
    raw = data.get(name)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Section [{name}] must be a TOML table, got {type(raw).__name__}")
    return raw


def _check_unknown_keys(section: dict[str, Any], allowed: set[str], section_name: str) -> None:
    unknown = sorted(set(section.keys()) - allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in [{section_name}]: {', '.join(unknown)}")


def _expect_str(
    section: dict[str, Any],
    key: str,
    default: str,
    section_name: str,
    *,
    allow_empty: bool = False,
) -> str:
    if key not in section:
        return default
    val = section[key]
    if not isinstance(val, str):
        raise ConfigError(f"[{section_name}].{key} must be a string, got {type(val).__name__}")
    stripped = val.strip()
    if not allow_empty and not stripped:
        raise ConfigError(f"[{section_name}].{key} must be a non-empty string")
    return stripped


def _expect_bool(section: dict[str, Any], key: str, default: bool, section_name: str) -> bool:
    if key not in section:
        return default
    val = section[key]
    if not isinstance(val, bool):
        raise ConfigError(f"[{section_name}].{key} must be a boolean, got {type(val).__name__}")
    return val


def _expect_int(
    section: dict[str, Any],
    key: str,
    default: int,
    section_name: str,
    *,
    minimum: int = 0,
) -> int:
    if key not in section:
        return default
    val = section[key]
    # bool is a subclass of int in Python; reject booleans explicitly.
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"[{section_name}].{key} must be an integer, got {type(val).__name__}")
    if val < minimum:
        raise ConfigError(f"[{section_name}].{key} must be >= {minimum}, got {val}")
    return val


def _expect_str_list(
    section: dict[str, Any],
    key: str,
    default: tuple[str, ...],
    section_name: str,
    *,
    allow_empty_list: bool = True,
) -> tuple[str, ...]:
    if key not in section:
        return default
    val = section[key]
    if not isinstance(val, list):
        raise ConfigError(
            f"[{section_name}].{key} must be a list of strings, got {type(val).__name__}"
        )
    out: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"[{section_name}].{key}[{idx}] must be a non-empty string")
        out.append(item.strip())
    if not allow_empty_list and not out:
        raise ConfigError(f"[{section_name}].{key} must not be empty")
    return tuple(out)


def _validate_jira_base_url(value: str) -> str:
    """Strictly validate a non-empty Jira base URL as a clean ``https://`` origin.

    Returns the canonical ``https://<host>[:<port>]`` form (lowercase host,
    bracketed IPv6, no trailing slash). Any query, fragment, path beyond ``/``,
    userinfo, percent-encoding, or malformed port fails closed.
    """
    error_prefix = (
        '[jira].base_url must be a clean https:// origin (like "https://jira.example.com")'
    )
    # urlsplit silently tolerates some of these; reject them up front so a
    # backslash or query can never smuggle a non-origin URL through.
    for bad_char in ("?", "#", "\\"):
        if bad_char in value:
            raise ConfigError(f"{error_prefix}, got {value!r}")
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        # Malformed IPv6 literals raise ValueError in urlsplit; out-of-range or
        # non-numeric ports raise ValueError on `.port` access.
        raise ConfigError(f"{error_prefix}: {exc}") from exc

    if parsed.scheme.lower() != "https":
        # API-token credentials must never be sent over plaintext transport.
        raise ConfigError(f"{error_prefix}, got {value!r}")
    hostname = parsed.hostname
    if not hostname:
        raise ConfigError(f"{error_prefix}, got {value!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"{error_prefix}: userinfo is not allowed, got {value!r}")
    if parsed.netloc.endswith(":"):
        raise ConfigError(f"{error_prefix}: dangling ':' in authority, got {value!r}")
    if port is not None and port < 1:
        raise ConfigError(f"{error_prefix}: port must be >= 1, got {value!r}")
    if port is not None:
        # Non-canonical port strings (:0443, :0080) are rejected so the
        # normalized base URL round-trips exactly what was configured.
        raw_port = parsed.netloc.rsplit(":", 1)[-1]
        raw_host = parsed.netloc.rsplit(":", 1)[0]
        if raw_port != str(port):
            raise ConfigError(
                f"{error_prefix}: port must be written canonically ({port}), got {value!r}"
            )
        # A non-IPv6 authority must not contain extra colons before the port
        # (e.g. "host:8443:9") — urlsplit would silently read the last group
        # as the port and drop the middle segment.
        if ":" in raw_host and not raw_host.startswith("["):
            raise ConfigError(f"{error_prefix}: malformed authority, got {value!r}")
    if parsed.path not in ("", "/"):
        raise ConfigError(f"{error_prefix}: path must be empty or '/', got {value!r}")
    if parsed.query:
        raise ConfigError(f"{error_prefix}: query string is not allowed, got {value!r}")
    if parsed.fragment:
        raise ConfigError(f"{error_prefix}: fragment is not allowed, got {value!r}")

    # Hostname: a valid IP literal (v4/v6, rejects percent-encoding) or a strict
    # DNS name. parsed.hostname is lowercased by urlsplit; degenerate ".",
    # "..", and empty-label hosts fail both checks.
    host_is_ip = False
    try:
        ipaddress.ip_address(hostname)
        host_is_ip = True
    except ValueError:
        pass
    if not host_is_ip and not _DNS_HOSTNAME_RE.fullmatch(hostname):
        raise ConfigError(f"{error_prefix}: invalid hostname, got {value!r}")

    host_part = f"[{hostname}]" if host_is_ip and ":" in hostname else hostname
    return f"https://{host_part}:{port}" if port is not None else f"https://{host_part}"


# `parse_config` runs neither of the next two checks. Every `rf-ci` command calls it, and
# a setup that never uses the setting in question works (for example W2-W6 without W1).
def jira_label_problem(config: Config) -> str | None:
    """Return why Jira refuses a label that the loop sends to it, or None.

    The review labels exist only on GitHub PRs, and `container_labels` are only
    compared with the labels an issue already has.
    """
    if config.tracker.backend != "jira":
        return None
    sent = ["ready_for_work", "ai_pr", "needs_human", "workflow_changes"]
    if config.tracker.mirror_pr_lifecycle:
        sent.append("approved")
    for name in sent:
        value = getattr(config.labels, name)
        if any(ch.isspace() for ch in value):
            return (
                f'[labels].{name} must not contain spaces when [tracker].backend = "jira" '
                f"(Jira rejects such labels), got {value!r}. Use a name like "
                f"{'-'.join(value.split())!r} and rename the label in Jira and GitHub to match"
            )
        if len(value) > _JIRA_LABEL_MAX_LENGTH:
            return (
                f"[labels].{name} must be at most {_JIRA_LABEL_MAX_LENGTH} characters when "
                f'[tracker].backend = "jira", got {len(value)}. Use a shorter name'
            )
    return None


def hitl_tracker_conflict(config: Config, *, hitl_backend: str | None = None) -> str | None:
    """Return why the HITL backend cannot serve the tracker, or None if it can.

    `hitl_backend` is the value of `RF_CI_HITL_BACKEND`, which overrides `[hitl].backend`.
    """
    if config.tracker.backend not in ("linear", "jira"):
        return None
    if (hitl_backend or config.hitl.backend) != "github_comment":
        return None
    working = "slack, telegram, or webhook (or noop to send no notices at all)"
    if hitl_backend:
        source = "RF_CI_HITL_BACKEND"
        advice = f"Set it (in workflows, the HITL_BACKEND repository variable) to {working}"
        if config.hitl.backend != "github_comment":
            advice += f', or unset it to use [hitl].backend = "{config.hitl.backend}"'
    else:
        source = "[hitl].backend"
        advice = (
            f"Set it to {working}, or override it with the HITL_BACKEND repository variable "
            "(RF_CI_HITL_BACKEND in a local run)"
        )
    return (
        f'{source} = "github_comment" does not work with [tracker].backend = '
        f'"{config.tracker.backend}": W1 sends its questions and notices to the tracker issue, '
        f"where a GitHub comment cannot be posted, so they are lost. {advice}"
    )


def config_warnings(config: Config) -> tuple[str, ...]:
    """Return one-line warnings about settings that are valid but probably unintended."""
    if config.tracker.backend == "linear":
        states: LinearConfig | JiraConfig = config.linear
        claim_stays_ready = "started" in config.linear.intake_allowed_state_types
    elif config.tracker.backend == "jira":
        states = config.jira
        claim_stays_ready = "indeterminate" in config.jira.intake_allowed_state_categories
    else:
        return ()
    if (
        config.tracker.mirror_pr_lifecycle
        and states.state_in_progress
        and not states.state_ready
        and not claim_stays_ready
    ):
        section = config.tracker.backend
        return (
            f"[{section}].state_in_progress is set without [{section}].state_ready: W1 moves "
            "claimed issues to that state, and W6 cannot move a stranded one back, so it "
            f"escalates it to a human instead of re-queueing it. Set [{section}].state_ready "
            "to a state that intake accepts",
        )
    return ()


def parse_config(data: dict[str, Any]) -> Config:
    """Validate and construct a `Config` object from a parsed TOML dict."""
    if not isinstance(data, dict):
        raise ConfigError("Top-level configuration must be a TOML table")

    allowed_sections = {
        "repo",
        "bots",
        "labels",
        "pr_admission",
        "checks",
        "limits",
        "security",
        "agent",
        "hitl",
        "tracker",
        "linear",
        "jira",
    }
    unknown_sections = sorted(set(data.keys()) - allowed_sections)
    if unknown_sections:
        raise ConfigError(f"Unknown top-level section(s): {', '.join(unknown_sections)}")

    repo_raw = _expect_section(data, "repo")
    _check_unknown_keys(repo_raw, {"default_branch", "branch_prefix", "allow_fork_prs"}, "repo")
    repo = RepoConfig(
        default_branch=_expect_str(repo_raw, "default_branch", "main", "repo"),
        branch_prefix=_expect_str(repo_raw, "branch_prefix", "agent/issue-", "repo"),
        allow_fork_prs=_expect_bool(repo_raw, "allow_fork_prs", False, "repo"),
    )

    bots_raw = _expect_section(data, "bots")
    _check_unknown_keys(
        bots_raw,
        {"worker_login", "reviewer_login", "commit_author_name", "commit_author_email"},
        "bots",
    )
    bots = BotsConfig(
        worker_login=_expect_str(bots_raw, "worker_login", "ci-worker[bot]", "bots"),
        reviewer_login=_expect_str(bots_raw, "reviewer_login", "ci-reviewer[bot]", "bots"),
        commit_author_name=_expect_str(bots_raw, "commit_author_name", "agent-worker[bot]", "bots"),
        commit_author_email=_expect_str(
            bots_raw,
            "commit_author_email",
            "agent-worker[bot]@users.noreply.github.com",
            "bots",
        ),
    )

    if bots.worker_login.lower() == bots.reviewer_login.lower():
        raise ConfigError(
            f"[bots].worker_login and [bots].reviewer_login must differ, both are "
            f"{bots.worker_login!r}: GitHub forbids approving your own PR, so every PR the "
            "worker opens would be rejected. Use a separate GitHub App for the reviewer"
        )

    labels_raw = _expect_section(data, "labels")
    _check_unknown_keys(
        labels_raw,
        {
            "ready_for_work",
            "ai_pr",
            "review_requested",
            "review_pending",
            "approved",
            "needs_human",
            "workflow_changes",
            "container_labels",
        },
        "labels",
    )
    labels = LabelsConfig(
        ready_for_work=_expect_str(labels_raw, "ready_for_work", "Ready for work", "labels"),
        ai_pr=_expect_str(labels_raw, "ai_pr", "ai-pr", "labels"),
        review_requested=_expect_str(
            labels_raw, "review_requested", "ai-review-requested", "labels"
        ),
        review_pending=_expect_str(labels_raw, "review_pending", "ai-review-pending", "labels"),
        approved=_expect_str(labels_raw, "approved", "ai-approved", "labels"),
        needs_human=_expect_str(labels_raw, "needs_human", "needs-human", "labels"),
        workflow_changes=_expect_str(labels_raw, "workflow_changes", "workflow-changes", "labels"),
        container_labels=_expect_str_list(
            labels_raw, "container_labels", ("epic", "initiative"), "labels"
        ),
    )
    # The Issues API label filter is comma-separated: a comma inside a configured
    # label name silently splits it into two filter terms, and the watchdog's
    # server-side filter would then match nothing and scan zero PRs while
    # exiting 0. Reject commas at parse time instead of failing open at scan time.
    for label_field, label_value in (
        ("ready_for_work", labels.ready_for_work),
        ("ai_pr", labels.ai_pr),
        ("review_requested", labels.review_requested),
        ("review_pending", labels.review_pending),
        ("approved", labels.approved),
        ("needs_human", labels.needs_human),
        ("workflow_changes", labels.workflow_changes),
    ):
        if "," in label_value:
            raise ConfigError(
                f"[labels].{label_field} must not contain a comma (the GitHub "
                f"issues-label API filter is comma-separated), got {label_value!r}"
            )

    admission_raw = _expect_section(data, "pr_admission")
    _check_unknown_keys(
        admission_raw,
        {"mode", "allowed_authors", "include_drafts", "exclude_labels"},
        "pr_admission",
    )
    pr_admission = PrAdmissionConfig(
        mode=_expect_str(admission_raw, "mode", "label", "pr_admission"),
        allowed_authors=_expect_str_list(admission_raw, "allowed_authors", (), "pr_admission"),
        include_drafts=_expect_bool(admission_raw, "include_drafts", False, "pr_admission"),
        exclude_labels=_expect_str_list(admission_raw, "exclude_labels", (), "pr_admission"),
    )
    if pr_admission.mode not in VALID_PR_ADMISSION_MODES:
        valid = ", ".join(sorted(VALID_PR_ADMISSION_MODES))
        raise ConfigError(
            f"[pr_admission].mode must be one of ({valid}), got {pr_admission.mode!r}"
        )
    if pr_admission.mode == "authors" and not pr_admission.allowed_authors:
        raise ConfigError(
            '[pr_admission].allowed_authors must list at least one login when mode = "authors"'
        )
    if pr_admission.mode != "authors" and pr_admission.allowed_authors:
        raise ConfigError(
            '[pr_admission].allowed_authors is only valid when mode = "authors", '
            f"got mode = {pr_admission.mode!r}"
        )
    for author in pr_admission.allowed_authors:
        if author.lower() in DEPENDENCY_BOT_LOGINS:
            raise ConfigError(
                f"[pr_admission].allowed_authors must not contain {author!r}: W3 and W4 would "
                "run its unmerged action updates with this repository's secrets"
            )
    if bots.reviewer_login.lower() in {a.lower() for a in pr_admission.allowed_authors}:
        raise ConfigError(
            "[pr_admission].allowed_authors must not contain [bots].reviewer_login "
            f"({bots.reviewer_login}): GitHub forbids approving your own PR, so its PRs are "
            "never admitted"
        )
    # The loop sets its own labels, so excluding one would silently stall every PR
    # that reached that state.
    loop_labels = {lbl.lower() for lbl in labels.loop_labels}
    for label in pr_admission.exclude_labels:
        if label.lower() in loop_labels:
            raise ConfigError(
                "[pr_admission].exclude_labels must not contain loop-state labels from "
                f"[labels]: {label}"
            )
        if label.lower() == labels.workflow_changes.lower():
            raise ConfigError(
                "[pr_admission].exclude_labels must not contain [labels].workflow_changes "
                f"({label}): it already blocks the PR, and excluding it would disable the "
                "needs-human escalation"
            )

    checks_raw = _expect_section(data, "checks")
    _check_unknown_keys(
        checks_raw,
        {"required", "green_conclusions", "poll_interval_seconds", "poll_timeout_seconds"},
        "checks",
    )
    checks = ChecksConfig(
        required=_expect_str_list(checks_raw, "required", (), "checks"),
        green_conclusions=_expect_str_list(
            checks_raw,
            "green_conclusions",
            ("success", "neutral", "skipped"),
            "checks",
            allow_empty_list=False,
        ),
        poll_interval_seconds=_expect_int(
            checks_raw, "poll_interval_seconds", 15, "checks", minimum=1
        ),
        poll_timeout_seconds=_expect_int(
            checks_raw, "poll_timeout_seconds", 1800, "checks", minimum=1
        ),
    )
    if not checks.required:
        # Fail closed: with no required checks, every gate would evaluate vacuously green.
        raise ConfigError(
            "[checks].required must list at least one required check-run name "
            "(an empty set would make every CI gate vacuously green)"
        )

    limits_raw = _expect_section(data, "limits")
    _check_unknown_keys(
        limits_raw,
        {
            "review_no_verdict_retries",
            "ci_fix_retries",
            "review_round_limit",
            "watchdog_grace_minutes",
            "watchdog_max_prs",
        },
        "limits",
    )
    limits = LimitsConfig(
        review_no_verdict_retries=_expect_int(
            limits_raw, "review_no_verdict_retries", 2, "limits", minimum=0
        ),
        ci_fix_retries=_expect_int(limits_raw, "ci_fix_retries", 2, "limits", minimum=0),
        review_round_limit=_expect_int(limits_raw, "review_round_limit", 7, "limits", minimum=1),
        watchdog_grace_minutes=_expect_int(
            limits_raw, "watchdog_grace_minutes", 180, "limits", minimum=1
        ),
        watchdog_max_prs=_expect_int(limits_raw, "watchdog_max_prs", 25, "limits", minimum=1),
    )

    security_raw = _expect_section(data, "security")
    _check_unknown_keys(security_raw, {"protected_paths"}, "security")
    # IMPORTANT: this fallback default must stay identical to the
    # SecurityConfig dataclass default (escaped dots + .gitleaks.toml) — it is
    # what applies when [security] is omitted entirely.
    protected_paths = _expect_str_list(
        security_raw,
        "protected_paths",
        SecurityConfig.protected_paths,
        "security",
    )
    for pattern in protected_paths:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(
                f"Invalid regex in [security].protected_paths ({pattern!r}): {exc}"
            ) from exc
    security = SecurityConfig(protected_paths=protected_paths)

    agent_raw = _expect_section(data, "agent")
    _check_unknown_keys(agent_raw, {"runtime", "model", "timeout_minutes"}, "agent")
    agent = AgentConfig(
        runtime=_expect_str(agent_raw, "runtime", "opencode", "agent"),
        model=_expect_str(agent_raw, "model", "", "agent", allow_empty=True),
        timeout_minutes=_expect_int(agent_raw, "timeout_minutes", 120, "agent", minimum=1),
    )

    hitl_raw = _expect_section(data, "hitl")
    _check_unknown_keys(
        hitl_raw,
        {
            "backend",
            "question_timeout_seconds",
            "telegram_allowed_user_ids",
            "slack_allowed_user_ids",
        },
        "hitl",
    )
    backend = _expect_str(hitl_raw, "backend", "github_comment", "hitl")
    if backend not in VALID_HITL_BACKENDS:
        valid = ", ".join(sorted(VALID_HITL_BACKENDS))
        raise ConfigError(f"[hitl].backend must be one of ({valid}), got {backend!r}")
    allowed_ids_raw = hitl_raw.get("telegram_allowed_user_ids", [])
    if not isinstance(allowed_ids_raw, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in allowed_ids_raw
    ):
        raise ConfigError(
            "[hitl].telegram_allowed_user_ids must be a list of integer Telegram user IDs"
        )
    slack_allowed = _expect_str_list(hitl_raw, "slack_allowed_user_ids", (), "hitl")
    hitl = HitlConfig(
        backend=backend,
        question_timeout_seconds=_expect_int(
            hitl_raw, "question_timeout_seconds", 5400, "hitl", minimum=1
        ),
        telegram_allowed_user_ids=tuple(allowed_ids_raw),
        slack_allowed_user_ids=slack_allowed,
    )

    tracker_raw = _expect_section(data, "tracker")
    _check_unknown_keys(tracker_raw, {"backend", "mirror_pr_lifecycle"}, "tracker")
    tracker_backend = _expect_str(tracker_raw, "backend", "github", "tracker")
    if tracker_backend not in VALID_TRACKER_BACKENDS:
        valid = ", ".join(sorted(VALID_TRACKER_BACKENDS))
        raise ConfigError(f"[tracker].backend must be one of ({valid}), got {tracker_backend!r}")
    tracker = TrackerConfig(
        backend=tracker_backend,
        mirror_pr_lifecycle=_expect_bool(tracker_raw, "mirror_pr_lifecycle", False, "tracker"),
    )

    linear_raw = _expect_section(data, "linear")
    _check_unknown_keys(
        linear_raw,
        {
            "team_key",
            "api_url",
            "worker_author_name",
            "state_in_progress",
            "state_in_review",
            "state_needs_human",
            "state_done",
            "state_ready",
            "intake_allowed_state_types",
            "poller_max_dispatch",
        },
        "linear",
    )
    team_key = _expect_str(linear_raw, "team_key", "", "linear", allow_empty=True)
    if team_key and not re.fullmatch(r"[A-Z][A-Z0-9_-]*", team_key):
        raise ConfigError(
            f'[linear].team_key must match ^[A-Z][A-Z0-9_-]*$ (e.g. "REC"), got {team_key!r}'
        )
    api_url = _expect_str(linear_raw, "api_url", DEFAULT_LINEAR_API_URL, "linear", allow_empty=True)
    if not api_url.lower().startswith("https://"):
        # Bearer/API-key credentials must never be sent over plaintext transport.
        raise ConfigError(f"[linear].api_url must use https:// (got {api_url!r})")
    raw_worker_author = linear_raw.get("worker_author_name")
    if raw_worker_author is not None and isinstance(raw_worker_author, str):
        if has_unsafe_author_chars(raw_worker_author):
            raise ConfigError(
                "[linear].worker_author_name must not contain control characters "
                f"(got {raw_worker_author!r})"
            )
        if raw_worker_author != raw_worker_author.strip():
            raise ConfigError(
                "[linear].worker_author_name must not have leading or trailing whitespace "
                f"(got {raw_worker_author!r})"
            )
    linear = LinearConfig(
        team_key=team_key,
        api_url=api_url,
        worker_author_name=_expect_str(
            linear_raw, "worker_author_name", "", "linear", allow_empty=True
        ),
        state_in_progress=_expect_str(
            linear_raw, "state_in_progress", "", "linear", allow_empty=True
        ),
        state_in_review=_expect_str(linear_raw, "state_in_review", "", "linear", allow_empty=True),
        state_needs_human=_expect_str(
            linear_raw, "state_needs_human", "", "linear", allow_empty=True
        ),
        state_done=_expect_str(linear_raw, "state_done", "", "linear", allow_empty=True),
        state_ready=_expect_str(linear_raw, "state_ready", "", "linear", allow_empty=True),
        intake_allowed_state_types=_expect_str_list(
            linear_raw,
            "intake_allowed_state_types",
            LinearConfig.intake_allowed_state_types,
            "linear",
        ),
        poller_max_dispatch=_expect_int(linear_raw, "poller_max_dispatch", 5, "linear", minimum=1),
    )
    # Cross-section rules:
    # 1. A Linear tracker backend is unusable without a team key, so reject it
    #    at parse time instead of failing closed at first API call.
    # 2. Marker-bearing flows (`decide_pr_body` authenticating
    #    `<!-- ai-deferred-workflows -->`) compare against
    #    `[linear].worker_author_name` via exact string match, and authorless
    #    comments normalize to `""` — an empty `worker_author_name` would fail
    #    open on spoofing. The Linear client maps the user's UUID or email onto
    #    this value. A comment credited to a bot instead of a user matches by the
    #    bot's name. Names of users never match.
    if tracker.backend == "linear":
        if not linear.team_key:
            raise ConfigError('[linear].team_key is required when [tracker].backend = "linear"')
        if not linear.worker_author_name:
            raise ConfigError(
                '[linear].worker_author_name is required when [tracker].backend = "linear" '
                "(configure the UUID of the Linear user or app that LINEAR_API_KEY belongs to)"
            )

    jira_raw = _expect_section(data, "jira")
    _check_unknown_keys(
        jira_raw,
        {
            "base_url",
            "project_key",
            "worker_author_id",
            "state_in_progress",
            "state_in_review",
            "state_needs_human",
            "state_done",
            "state_ready",
            "intake_allowed_state_categories",
            "poller_max_dispatch",
        },
        "jira",
    )
    # Inspect the raw value before _expect_str() strips it: control/format/
    # surrogate chars and *any* whitespace (including interior spaces) must be
    # rejected, never silently stripped — a URL with stripped whitespace would
    # differ from what the operator configured at every later comparison.
    raw_base_url = jira_raw.get("base_url")
    if raw_base_url is not None and isinstance(raw_base_url, str):
        if has_unsafe_author_chars(raw_base_url):
            raise ConfigError(
                f"[jira].base_url must not contain control characters (got {raw_base_url!r})"
            )
        if any(ch.isspace() for ch in raw_base_url):
            raise ConfigError(f"[jira].base_url must not contain whitespace (got {raw_base_url!r})")
    base_url = _expect_str(jira_raw, "base_url", "", "jira", allow_empty=True)
    if base_url:
        base_url = _validate_jira_base_url(base_url)
    project_key = _expect_str(jira_raw, "project_key", "", "jira", allow_empty=True)
    if project_key and not _JIRA_PROJECT_KEY_RE.fullmatch(project_key):
        # Uppercase is required directly (no auto-uppercasing): a silently
        # uppercased key could diverge from the workspace's actual key.
        raise ConfigError(
            f'[jira].project_key must match ^[A-Z][A-Z0-9_]*$ (e.g. "REC"), got {project_key!r}'
        )
    raw_worker_author_id = jira_raw.get("worker_author_id")
    if raw_worker_author_id is not None and isinstance(raw_worker_author_id, str):
        if has_unsafe_author_chars(raw_worker_author_id):
            raise ConfigError(
                "[jira].worker_author_id must not contain control characters "
                f"(got {raw_worker_author_id!r})"
            )
        if raw_worker_author_id != raw_worker_author_id.strip():
            raise ConfigError(
                "[jira].worker_author_id must not have leading or trailing whitespace "
                f"(got {raw_worker_author_id!r})"
            )
    jira = JiraConfig(
        base_url=base_url,
        project_key=project_key,
        worker_author_id=_expect_str(jira_raw, "worker_author_id", "", "jira", allow_empty=True),
        state_in_progress=_expect_str(jira_raw, "state_in_progress", "", "jira", allow_empty=True),
        state_in_review=_expect_str(jira_raw, "state_in_review", "", "jira", allow_empty=True),
        state_needs_human=_expect_str(jira_raw, "state_needs_human", "", "jira", allow_empty=True),
        state_done=_expect_str(jira_raw, "state_done", "", "jira", allow_empty=True),
        state_ready=_expect_str(jira_raw, "state_ready", "", "jira", allow_empty=True),
        intake_allowed_state_categories=_expect_str_list(
            jira_raw,
            "intake_allowed_state_categories",
            JiraConfig.intake_allowed_state_categories,
            "jira",
            # Rejecting [] here is intentional even though
            # [linear].intake_allowed_state_types allows it: a Jira intake
            # allowlist is a closed set of category names, so an empty list
            # almost certainly means a typo'd key name rather than a
            # deliberate "never intake" — fail closed instead of silently
            # matching nothing forever.
            allow_empty_list=False,
        ),
        poller_max_dispatch=_expect_int(jira_raw, "poller_max_dispatch", 5, "jira", minimum=1),
    )
    # Validate category membership strictly (lowercase canonical keys only),
    # preserving order as returned by _expect_str_list.
    for category in jira.intake_allowed_state_categories:
        if category not in VALID_JIRA_STATE_CATEGORIES:
            valid = ", ".join(sorted(VALID_JIRA_STATE_CATEGORIES))
            raise ConfigError(
                f"[jira].intake_allowed_state_categories entries must be one of "
                f"({valid}), got {category!r}"
            )
    # Cross-section rules:
    # A Jira tracker backend is unusable without a workspace origin, a project
    # key, and a stable worker identity, so reject it at parse time instead of
    # failing closed at first API call. worker_author_id guards the same
    # marker-spoofing risk as [linear].worker_author_name (exact-match
    # authentication of `<!-- ai-deferred-workflows -->` comments).
    if tracker.backend == "jira":
        if not jira.base_url:
            raise ConfigError('[jira].base_url is required when [tracker].backend = "jira"')
        if not jira.project_key:
            raise ConfigError('[jira].project_key is required when [tracker].backend = "jira"')
        if not jira.worker_author_id:
            raise ConfigError(
                '[jira].worker_author_id is required when [tracker].backend = "jira" '
                "(configure the user account ID the worker posts comments with)"
            )

    return Config(
        repo=repo,
        bots=bots,
        labels=labels,
        pr_admission=pr_admission,
        checks=checks,
        limits=limits,
        security=security,
        agent=agent,
        hitl=hitl,
        tracker=tracker,
        linear=linear,
        jira=jira,
    )


def load_config(path: str | Path = DEFAULT_CONFIG_FILENAME) -> Config:
    """Load and validate a `.agentic-ci.toml` file."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"Configuration file not found: {cfg_path}")
    try:
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {cfg_path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read configuration file {cfg_path}: {exc}") from exc
    return parse_config(raw)
