"""Tests for declarative `.agentic-ci.toml` config loading and validation."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from recursion_foundry_ci.config import (
    ConfigError,
    LabelsConfig,
    config_warnings,
    hitl_tracker_conflict,
    jira_label_problem,
    load_config,
    parse_config,
)
from recursion_foundry_ci.protected_paths import find_protected_path_violations


def test_load_repo_example_and_dogfood_configs() -> None:
    root = Path(__file__).resolve().parent.parent
    example = load_config(root / ".agentic-ci.example.toml")
    dogfood = load_config(root / ".agentic-ci.toml")

    assert example.repo.default_branch == "main"
    assert example.repo.branch_prefix == "agent/issue-"
    assert example.repo.allow_fork_prs is False
    assert example.limits.review_round_limit == 7
    assert example.hitl.backend == "github_comment"
    assert example.security.protected_paths == (
        "^\\.github/",
        "^\\.opencode/",
        "^\\.gitleaks\\.toml$",
        "^\\.agentic-ci(?:\\.[^/]+)?\\.toml$",
    )
    assert dogfood.checks.required == ("Guardrails", "Secret Scan")
    assert dogfood.to_dict()["repo"]["default_branch"] == "main"


def test_load_qa_dogfood_config_tracks_jira_backend() -> None:
    """The QA-orchestration config parses and stays pinned to the Jira backend.

    Guards the RF_CI_CONFIG_PATH switch target (REC-73) against drift: if
    `.agentic-ci.qa.toml` stops parsing (schema change) or silently flips
    backend, the repo-variable switch would point the pipeline at a broken
    or wrong-backend config.
    """
    root = Path(__file__).resolve().parent.parent
    qa = load_config(root / ".agentic-ci.qa.toml")

    assert qa.tracker.backend == "jira"
    assert qa.jira.base_url == "https://truevibedc.atlassian.net"
    assert qa.jira.project_key == "KAN"
    # Pin the full workflow state machine and intake category allowlist so
    # drift cannot silently strand W6 re-queued issues (state_ready must map
    # to a `new`-category status in KAN, matching intake_allowed_state_categories).
    assert qa.jira.state_ready == "To Do"
    assert qa.jira.state_in_progress == "In Progress"
    assert qa.jira.state_in_review == "In Review"
    assert qa.jira.state_needs_human == "Needs Human"
    assert qa.jira.state_done == "Done"
    assert qa.jira.intake_allowed_state_categories == ("new",)

    # Jira labels cannot contain spaces (Jira's label API rejects them with
    # HTTP 400 — see the label-constraint note in .agentic-ci.example.toml),
    # so every label the loop mutates — not just the intake label — must
    # stay a space-free token.
    for label in (
        qa.labels.ready_for_work,
        qa.labels.ai_pr,
        qa.labels.review_requested,
        qa.labels.review_pending,
        qa.labels.approved,
        qa.labels.needs_human,
        qa.labels.workflow_changes,
        *qa.labels.container_labels,
    ):
        assert " " not in label, f"Jira label {label!r} must be space-free"


def test_agentic_ci_variant_tomls_are_protected_paths() -> None:
    """Every shipped config must protect ALL root-level `.agentic-ci*.toml`
    variants, including itself — asserted through the production scanner.

    Regression guard for the broadened-pattern shape: `^\\.agentic-ci\\..*\\.
    toml$` requires TWO dots after `agentic-ci`, so it matches
    `.agentic-ci.qa.toml` but NOT `.agentic-ci.toml` itself — while the
    dogfood config was active, an agent-authored PR editing
    `.agentic-ci.toml` (emptying protected_paths, weakening
    [checks].required, swapping [bots]/[hitl]) would have sailed past the
    W1/W3 protected-path scanners into auto-merge.

    Assertions go through find_protected_path_violations — the code the
    W1/W3 scanners actually run (re.search over normalized repo-relative
    paths) — rather than ad-hoc regex calls that can diverge from
    enforcement semantics.
    """
    root = Path(__file__).resolve().parent.parent
    shipped = tuple(sorted(p.name for p in root.glob(".agentic-ci*.toml")))
    assert {".agentic-ci.toml", ".agentic-ci.qa.toml", ".agentic-ci.example.toml"}.issubset(shipped)
    # Include a synthetic future variant alongside every shipped root config.
    expected_protected = (*shipped, ".agentic-ci.staging.toml")
    # Nested lookalikes must stay clean: the `[^/]+` guard keeps the pattern
    # from crossing a directory boundary, so `.agentic-ci.foo/bar.toml` (a
    # config in a subdir) is not a root-relative config-path match.
    negatives = ("README.md", "src/recursion_foundry_ci/config.py", ".agentic-ci.foo/bar.toml")
    for name in shipped:
        cfg = load_config(root / name)
        result = find_protected_path_violations(
            [*expected_protected, *negatives], cfg.security.protected_paths
        )
        assert result.violations == expected_protected, (
            f"{name}: expected exactly {expected_protected} as violations, "
            f"got {result.violations!r}"
        )


def test_parse_empty_config_uses_defaults() -> None:
    # The empty config no longer parses: [checks].required is mandatory (fail-closed,
    # an empty required set would make every CI gate vacuously green).
    with pytest.raises(ConfigError, match=r"\[checks\]\.required"):
        parse_config({})


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml")


def test_invalid_toml_syntax_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[repo\ndefault_branch = 'main'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(bad)


def test_unknown_section_and_key_rejected() -> None:
    with pytest.raises(ConfigError, match="Unknown top-level section"):
        parse_config({"bogus": {}})
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({"repo": {"nonexistent": "x"}})


def test_type_and_range_validation() -> None:
    # Every partial config must include a valid [checks] section: parse_config
    # rejects a missing/empty required-checks list (fail-closed).
    valid_checks = {"checks": {"required": ["Guardrails"]}}
    with pytest.raises(ConfigError, match="must be a boolean"):
        parse_config({"repo": {"allow_fork_prs": "yes"}, **valid_checks})
    with pytest.raises(ConfigError, match="must be an integer"):
        parse_config({"limits": {"review_round_limit": True}, **valid_checks})
    with pytest.raises(ConfigError, match=">= 1"):
        parse_config({"limits": {"review_round_limit": 0}, **valid_checks})
    with pytest.raises(ConfigError, match="must be one of"):
        parse_config({"hitl": {"backend": "carrier_pigeon"}, **valid_checks})
    with pytest.raises(ConfigError, match="must be a non-empty string"):
        parse_config({"hitl": {"slack_allowed_user_ids": [42]}, **valid_checks})
    with pytest.raises(ConfigError, match="must be a non-empty string"):
        parse_config({"hitl": {"slack_allowed_user_ids": [""]}, **valid_checks})
    with pytest.raises(ConfigError, match="Invalid regex"):
        parse_config({"security": {"protected_paths": ["[unclosed"]}, **valid_checks})
    with pytest.raises(ConfigError, match="must not be empty"):
        parse_config({"checks": {"required": ["Guardrails"], "green_conclusions": []}})
    with pytest.raises(ConfigError, match=r"\[checks\]\.required"):
        parse_config({"checks": {"required": []}})
    with pytest.raises(ConfigError, match=r"\[checks\]\.required"):
        parse_config({"checks": {}})


def test_slack_hitl_backend_and_allowlist_parse() -> None:
    cfg = parse_config(
        {
            "checks": {"required": ["Guardrails"]},
            "hitl": {
                "backend": "slack",
                "question_timeout_seconds": 1800,
                "slack_allowed_user_ids": ["U012AB3CD", "U9ZZexample"],
            },
        }
    )
    assert cfg.hitl.backend == "slack"
    assert cfg.hitl.question_timeout_seconds == 1800
    assert cfg.hitl.slack_allowed_user_ids == ("U012AB3CD", "U9ZZexample")
    # Telegram allowlist and Slack allowlist are independent fields.
    assert cfg.hitl.telegram_allowed_user_ids == ()
    assert cfg.to_dict()["hitl"]["slack_allowed_user_ids"] == ["U012AB3CD", "U9ZZexample"]


def test_slack_allowed_user_ids_default_empty() -> None:
    cfg = parse_config({"checks": {"required": ["Guardrails"]}})
    assert cfg.hitl.slack_allowed_user_ids == ()


def test_missing_security_section_gets_hardened_defaults() -> None:
    """The parse-path fallback default must match the SecurityConfig dataclass
    default (escaped dots + .gitleaks.toml), not the old unescaped triple."""
    cfg = parse_config({"checks": {"required": ["Guardrails"]}})
    assert cfg.security.protected_paths == (
        "^\\.github/",
        "^\\.opencode/",
        "^\\.gitleaks\\.toml$",
        "^\\.agentic-ci(?:\\.[^/]+)?\\.toml$",
    )


def test_spell_returns_each_configured_spelling_once() -> None:
    labels = LabelsConfig(ai_pr="Epic", container_labels=("epic", "Epic", "epic"))
    assert labels.spell(["EPIC", "Bug", "AI-Approved"]) == ("Epic", "epic", "Bug", "ai-approved")


def test_label_names_reject_commas() -> None:
    """The issues-label API filter is comma-separated: a comma in a configured
    label name would make the watchdog's server-side filter match nothing and
    silently scan zero PRs (fail-open)."""
    valid = {"checks": {"required": ["Guardrails"]}}
    base = {
        "labels": {
            "ai_pr": "ai,pr",
        },
        **valid,
    }
    with pytest.raises(ConfigError, match="comma"):
        parse_config(base)

    for field in (
        "ready_for_work",
        "review_requested",
        "review_pending",
        "approved",
        "needs_human",
        "workflow_changes",
    ):
        bad = {"labels": {field: "x,y"}, **valid}
        with pytest.raises(ConfigError, match="comma"):
            parse_config(bad)

    # Comma-free custom labels parse fine.
    ok = parse_config(
        {
            "labels": {"ai_pr": "auto-pr", "needs_human": "escalate"},
            **valid,
        }
    )
    assert ok.labels.ai_pr == "auto-pr"


def test_tracker_and_linear_defaults_when_omitted() -> None:
    cfg = parse_config({"checks": {"required": ["Guardrails"]}})
    assert cfg.tracker.backend == "github"
    assert cfg.linear.team_key == ""
    assert cfg.linear.api_url == "https://api.linear.app/graphql"
    assert cfg.linear.worker_author_name == ""
    assert cfg.linear.state_in_progress == ""
    assert cfg.linear.state_in_review == ""
    assert cfg.linear.state_needs_human == ""
    assert cfg.linear.state_done == ""
    assert cfg.linear.state_ready == ""
    assert cfg.linear.intake_allowed_state_types == ("backlog", "unstarted")
    assert cfg.linear.poller_max_dispatch == 5
    raw = cfg.to_dict()
    assert raw["tracker"] == {"backend": "github", "mirror_pr_lifecycle": False}
    assert raw["linear"]["intake_allowed_state_types"] == [
        "backlog",
        "unstarted",
    ]


def test_tracker_and_linear_sections_parse() -> None:
    cfg = parse_config(
        {
            "checks": {"required": ["Guardrails"]},
            "tracker": {"backend": "linear"},
            "linear": {
                "team_key": "REC",
                "api_url": "https://linear.example/graphql",
                "worker_author_name": "ci-worker",
                "state_in_progress": "In Progress",
                "state_in_review": "In Review",
                "state_needs_human": "Needs Human",
                "state_done": "Done",
                "state_ready": "Backlog",
                "intake_allowed_state_types": ["started"],
            },
        }
    )
    assert cfg.tracker.backend == "linear"
    assert cfg.tracker.mirror_pr_lifecycle is False  # default when omitted (REC-79)
    assert cfg.linear.team_key == "REC"
    assert cfg.linear.api_url == "https://linear.example/graphql"
    assert cfg.linear.worker_author_name == "ci-worker"
    assert cfg.linear.state_in_progress == "In Progress"
    assert cfg.linear.state_in_review == "In Review"
    assert cfg.linear.state_needs_human == "Needs Human"
    assert cfg.linear.state_done == "Done"
    assert cfg.linear.state_ready == "Backlog"
    assert cfg.linear.intake_allowed_state_types == ("started",)
    assert cfg.linear.poller_max_dispatch == 5
    assert cfg.to_dict()["linear"]["team_key"] == "REC"


def test_linear_poller_max_dispatch_validated() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    cfg = parse_config({**valid, "linear": {"poller_max_dispatch": 10}})
    assert cfg.linear.poller_max_dispatch == 10
    for bad in ("three", 0, -1, True):
        with pytest.raises(ConfigError):
            parse_config({**valid, "linear": {"poller_max_dispatch": bad}})


def test_tracker_backend_and_unknown_keys_rejected() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    with pytest.raises(ConfigError, match="must be one of"):
        parse_config({**valid, "tracker": {"backend": "gitlab"}})
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({**valid, "tracker": {"backend": "github", "url": "x"}})
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({**valid, "linear": {"team_key": "REC", "bogus": 1}})


def test_tracker_mirror_pr_lifecycle_bool_parsing() -> None:
    """REC-79: mirror_pr_lifecycle defaults to false, parses explicit
    booleans, and rejects non-boolean values."""
    valid = {"checks": {"required": ["Guardrails"]}}
    assert parse_config(valid).tracker.mirror_pr_lifecycle is False
    cfg = parse_config({**valid, "tracker": {"mirror_pr_lifecycle": True}})
    assert cfg.tracker.mirror_pr_lifecycle is True
    cfg = parse_config({**valid, "tracker": {"mirror_pr_lifecycle": False}})
    assert cfg.tracker.mirror_pr_lifecycle is False
    with pytest.raises(ConfigError, match=r"\[tracker\]\.mirror_pr_lifecycle must be a boolean"):
        parse_config({**valid, "tracker": {"mirror_pr_lifecycle": "yes"}})


def test_linear_team_key_format_validation() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    for bad in ("rec", "1REC", "REC 1", "rec-1", "REC!"):
        with pytest.raises(ConfigError, match=r"\[linear\]\.team_key"):
            parse_config({**valid, "linear": {"team_key": bad}})
    for good in ("REC", "R2", "REC_2", "REC-42", "A"):
        cfg = parse_config({**valid, "linear": {"team_key": good}})
        assert cfg.linear.team_key == good


def test_linear_api_url_requires_https() -> None:
    # Linear credentials must never be sent over plaintext transport.
    with pytest.raises(ConfigError, match="https://"):
        parse_config(
            {
                "checks": {"required": ["Guardrails"]},
                "linear": {"api_url": "http://linear.example/graphql"},
            }
        )


def test_linear_team_key_required_when_backend_linear() -> None:
    base = {"checks": {"required": ["Guardrails"]}, "tracker": {"backend": "linear"}}
    with pytest.raises(ConfigError, match=r"\[linear\]\.team_key is required"):
        parse_config(base)
    with pytest.raises(ConfigError, match=r"\[linear\]\.team_key is required"):
        parse_config({**base, "linear": {"team_key": "", "worker_author_name": "ci-worker"}})


def test_linear_worker_author_name_validation_and_trust_format() -> None:
    base = {"checks": {"required": ["Guardrails"]}, "tracker": {"backend": "linear"}}
    with pytest.raises(ConfigError, match=r"\[linear\]\.worker_author_name is required"):
        parse_config({**base, "linear": {"team_key": "REC"}})
    with pytest.raises(ConfigError, match=r"\[linear\]\.worker_author_name is required"):
        parse_config({**base, "linear": {"team_key": "REC", "worker_author_name": ""}})

    # Leading/trailing/whitespace-only and control characters must be rejected rather
    # than silently stripped (or mismatched at runtime).
    for untrimmed in (" ci-worker", "ci-worker ", "  ci-worker  ", "   "):
        with pytest.raises(ConfigError, match="leading or trailing whitespace"):
            parse_config({**base, "linear": {"team_key": "REC", "worker_author_name": untrimmed}})
    for ctrl in (
        "ci-worker\n",
        "ci\tworker",
        "ci\x00worker",
        "ci\x7fworker",
        "ci\x85worker",
        "ci\u200bworker",
        "ci\u202eworker",
    ):
        with pytest.raises(ConfigError, match="control characters"):
            parse_config({**base, "linear": {"team_key": "REC", "worker_author_name": ctrl}})
        # Format sanity also applies when [tracker].backend = "github".
        with pytest.raises(ConfigError, match="control characters"):
            parse_config(
                {"checks": {"required": ["Guardrails"]}, "linear": {"worker_author_name": ctrl}}
            )

    # Bot/app names with internal spaces, emails, and UUIDs all parse cleanly.
    for valid_author in (
        "Recursion Foundry CI Worker",
        "ci-worker@example.com",
        "200f3410-c7ff-4770-ae5f-113518fbc059",
    ):
        cfg = parse_config(
            {**base, "linear": {"team_key": "REC", "worker_author_name": valid_author}}
        )
        assert cfg.linear.worker_author_name == valid_author


def test_linear_only_and_tracker_only_configs_stay_backwards_compatible() -> None:
    # [linear]-only (backend defaults to github) must parse without team_key.
    cfg = parse_config(
        {
            "checks": {"required": ["Guardrails"]},
            "linear": {"worker_author_name": "ci-worker"},
        }
    )
    assert cfg.tracker.backend == "github"
    assert cfg.linear.worker_author_name == "ci-worker"
    # [tracker]-only with the default github backend must parse.
    cfg = parse_config({"checks": {"required": ["Guardrails"]}, "tracker": {"backend": "github"}})
    assert cfg.linear.team_key == ""


def test_intake_allowed_state_types_validation() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    with pytest.raises(ConfigError, match="must be a list of strings"):
        parse_config({**valid, "linear": {"intake_allowed_state_types": "started"}})
    with pytest.raises(ConfigError, match="must be a non-empty string"):
        parse_config({**valid, "linear": {"intake_allowed_state_types": ["started", ""]}})
    # An empty allowlist is legal and fail-closed: intake would match nothing.
    cfg = parse_config({**valid, "linear": {"intake_allowed_state_types": []}})
    assert cfg.linear.intake_allowed_state_types == ()


JIRA_FULL = {
    "base_url": "https://jira.example.com",
    "project_key": "REC",
    "worker_author_id": "5b8a1f2c0d9e4f6a7b8c9d0e",
    "state_in_progress": "In Progress",
    "state_in_review": "In Review",
    "state_needs_human": "Blocked",
    "state_done": "Done",
    "state_ready": "To Do",
    "intake_allowed_state_categories": ["new", "indeterminate"],
    "poller_max_dispatch": 3,
}


def _jira_config(**overrides: object) -> dict[str, object]:
    return {"checks": {"required": ["Guardrails"]}, "jira": {**JIRA_FULL, **overrides}}  # type: ignore[dict-item]


def test_jira_defaults_when_section_omitted() -> None:
    cfg = parse_config({"checks": {"required": ["Guardrails"]}})
    assert cfg.jira.base_url == ""
    assert cfg.jira.project_key == ""
    assert cfg.jira.worker_author_id == ""
    assert cfg.jira.state_in_progress == ""
    assert cfg.jira.state_in_review == ""
    assert cfg.jira.state_needs_human == ""
    assert cfg.jira.state_done == ""
    assert cfg.jira.state_ready == ""
    assert cfg.jira.intake_allowed_state_categories == ("new",)
    assert cfg.jira.poller_max_dispatch == 5


def test_jira_section_parses_fully_and_serializes() -> None:
    cfg = parse_config({**_jira_config(), "tracker": {"backend": "jira"}})
    assert cfg.jira.base_url == "https://jira.example.com"
    assert cfg.jira.project_key == "REC"
    assert cfg.jira.worker_author_id == "5b8a1f2c0d9e4f6a7b8c9d0e"
    assert cfg.jira.state_in_progress == "In Progress"
    assert cfg.jira.state_in_review == "In Review"
    assert cfg.jira.state_needs_human == "Blocked"
    assert cfg.jira.state_done == "Done"
    assert cfg.jira.state_ready == "To Do"
    assert cfg.jira.intake_allowed_state_categories == ("new", "indeterminate")
    assert cfg.jira.poller_max_dispatch == 3
    raw = cfg.to_dict()
    assert raw["jira"]["base_url"] == "https://jira.example.com"
    assert raw["jira"]["intake_allowed_state_categories"] == ["new", "indeterminate"]
    # Defaults serialize as a JSON-compatible list too.
    raw = parse_config({"checks": {"required": ["Guardrails"]}}).to_dict()
    assert raw["jira"]["intake_allowed_state_categories"] == ["new"]


def test_jira_unknown_keys_rejected() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({**valid, "jira": {"base_url": "https://jira.example.com", "bogus": 1}})
    with pytest.raises(ConfigError, match="Unknown top-level section"):
        parse_config({**valid, "jiraa": {}})


def test_jira_required_fields_when_backend_jira() -> None:
    base = {"checks": {"required": ["Guardrails"]}, "tracker": {"backend": "jira"}}
    with pytest.raises(ConfigError, match=r"\[jira\]\.base_url is required"):
        parse_config(base)
    with pytest.raises(ConfigError, match=r"\[jira\]\.project_key is required"):
        parse_config({**base, "jira": {"base_url": "https://jira.example.com"}})
    with pytest.raises(ConfigError, match=r"\[jira\]\.worker_author_id is required"):
        parse_config(
            {
                **base,
                "jira": {"base_url": "https://jira.example.com", "project_key": "REC"},
            }
        )
    # All three present: parses cleanly.
    cfg = parse_config(
        {
            **base,
            "jira": {
                "base_url": "https://jira.example.com",
                "project_key": "REC",
                "worker_author_id": "abc",
            },
        }
    )
    assert cfg.tracker.backend == "jira"


def test_jira_fields_validated_even_with_github_backend() -> None:
    # Format validation is unconditional: it must not depend on the active
    # backend, or switching backends would surface errors only after deploy.
    with pytest.raises(ConfigError, match="must be a clean https:// origin"):
        parse_config(_jira_config(base_url="ftp://jira.example.com"))
    with pytest.raises(ConfigError, match=r"\[jira\]\.project_key must match"):
        parse_config(_jira_config(project_key="rec"))
    with pytest.raises(ConfigError, match="control characters"):
        parse_config(_jira_config(worker_author_id="abc\n"))


def test_jira_project_key_format_validation() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    for bad in ("rec", "1REC", "REC-1", "REC 1", "REC!", "_REC", "rec_1"):
        with pytest.raises(ConfigError, match=r"\[jira\]\.project_key"):
            parse_config({**valid, "jira": {"project_key": bad}})
    for good in ("REC", "REC2", "REC_2", "A", "ABC123_X"):
        cfg = parse_config({**valid, "jira": {"project_key": good}})
        assert cfg.jira.project_key == good


def test_jira_base_url_rejects_unsafe_and_whitespace() -> None:
    # Trailing newline / surrounding spaces must be rejected, never stripped.
    for bad in (
        "https://jira.example.com\n",
        "\nhttps://jira.example.com",
        " https://jira.example.com",
        "https://jira.example.com ",
        "https://jira.example.com/x y",
        "https://jira.example.com\tx",
        "https://jira.example.com\x00",
        "https://jira.example.com\x7f",
        "https://jira.example.com\u200b",
        "https://jira.example.com\u202e",
    ):
        with pytest.raises(ConfigError, match="control characters|whitespace"):
            parse_config(_jira_config(base_url=bad))


def test_jira_base_url_rejects_non_origin_and_malformed() -> None:
    bad_urls = (
        # Non-https schemes.
        "http://jira.example.com",
        "ftp://jira.example.com",
        "//jira.example.com",
        # Query / fragment / path.
        "https://jira.example.com/projects?jql=x",
        "https://jira.example.com/#dashboard",
        "https://jira.example.com/rest/api/3",
        # Userinfo.
        "https://user@jira.example.com",
        "https://user:pass@jira.example.com",
        # Ports.
        "https://jira.example.com:0",
        "https://jira.example.com:0443",
        "https://jira.example.com:99999",
        "https://jira.example.com:",
        "https://jira.example.com:8443:9",
        # Hostnames.
        "https://jira.example.com%25.evil.com",
        "https://jira.example.com..",
        "https://.",
        "https://..",
        "https://a..b",
        "https://-jira.example.com",
        "https://jira.example.com-",
        # Malformed IPv6 and backslash smuggling.
        "https://[::1",
        "https://jira.example.com\\@evil.com",
        "https://jira.example.com/?",
        "https://jira.example.com/#",
    )
    for bad in bad_urls:
        with pytest.raises(ConfigError, match=r"\[jira\]\.base_url"):
            parse_config(_jira_config(base_url=bad))


def test_jira_base_url_normalizes() -> None:
    cases = {
        "https://jira.example.com": "https://jira.example.com",
        "https://jira.example.com/": "https://jira.example.com",
        "HTTPS://JIRA.Example.COM/": "https://jira.example.com",
        "https://jira.example.com:8443/": "https://jira.example.com:8443",
        "https://192.168.1.10": "https://192.168.1.10",
        "https://192.168.1.10:8080": "https://192.168.1.10:8080",
        "https://[::1]": "https://[::1]",
        "https://[2001:DB8::1]:443": "https://[2001:db8::1]:443",
        "https://[::ffff:127.0.0.1]": "https://[::ffff:127.0.0.1]",
    }
    for raw, expected in cases.items():
        cfg = parse_config(_jira_config(base_url=raw))
        assert cfg.jira.base_url == expected


def test_jira_worker_author_id_validation() -> None:
    base = {"checks": {"required": ["Guardrails"]}, "tracker": {"backend": "jira"}}
    ok_jira = {
        "base_url": "https://jira.example.com",
        "project_key": "REC",
        "worker_author_id": "abc",
    }
    ok = {**base, "jira": {**ok_jira}}
    with pytest.raises(ConfigError, match=r"\[jira\]\.worker_author_id is required"):
        parse_config(
            {**base, "jira": {"base_url": "https://jira.example.com", "project_key": "REC"}}
        )
    # Leading/trailing/whitespace-only values are rejected, never stripped.
    for untrimmed in (" abc", "abc ", "  abc  ", "   "):
        with pytest.raises(ConfigError, match="leading or trailing whitespace"):
            parse_config({**ok, "jira": {**ok_jira, "worker_author_id": untrimmed}})
    for ctrl in (
        "abc\n",
        "ab\tc",
        "ab\x00c",
        "ab\x7fc",
        "ab\x85c",
        "ab\u200bc",
        "ab\u202ec",
    ):
        with pytest.raises(ConfigError, match="control characters"):
            parse_config({**ok, "jira": {**ok_jira, "worker_author_id": ctrl}})
        # Control-char rejection applies regardless of active backend.
        with pytest.raises(ConfigError, match="control characters"):
            parse_config(
                {"checks": {"required": ["Guardrails"]}, "jira": {"worker_author_id": ctrl}}
            )
    # UUIDs and account IDs parse cleanly.
    for good in (
        "5b8a1f2c0d9e4f6a7b8c9d0e",
        "200f3410-c7ff-4770-ae5f-113518fbc059",
    ):
        cfg = parse_config({**ok, "jira": {**ok_jira, "worker_author_id": good}})
        assert cfg.jira.worker_author_id == good


def test_jira_intake_allowed_state_categories_validation() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    with pytest.raises(ConfigError, match="must be a list of strings"):
        parse_config({**valid, "jira": {"intake_allowed_state_categories": "new"}})
    with pytest.raises(ConfigError, match="must be a non-empty string"):
        parse_config({**valid, "jira": {"intake_allowed_state_categories": ["new", ""]}})
    with pytest.raises(ConfigError, match="must not be empty"):
        # Unlike [linear].intake_allowed_state_types, an empty list is rejected.
        parse_config({**valid, "jira": {"intake_allowed_state_categories": []}})
    with pytest.raises(ConfigError, match="must be one of"):
        parse_config({**valid, "jira": {"intake_allowed_state_categories": ["started"]}})
    with pytest.raises(ConfigError, match="must be one of"):
        # Lowercase canonical keys only — no auto-lowercasing.
        parse_config({**valid, "jira": {"intake_allowed_state_categories": ["NEW"]}})
    # Order is preserved and whitespace is stripped.
    cfg = parse_config({**valid, "jira": {"intake_allowed_state_categories": ["done", " new "]}})
    assert cfg.jira.intake_allowed_state_categories == ("done", "new")


def test_jira_poller_max_dispatch_validated() -> None:
    valid = {"checks": {"required": ["Guardrails"]}}
    cfg = parse_config({**valid, "jira": {"poller_max_dispatch": 10}})
    assert cfg.jira.poller_max_dispatch == 10
    for bad in ("three", 0, -1, True):
        with pytest.raises(ConfigError):
            parse_config({**valid, "jira": {"poller_max_dispatch": bad}})


def test_jira_and_linear_configs_coexist_backwards_compatible() -> None:
    # A full github/linear deployment must parse unchanged alongside [jira].
    cfg = parse_config(
        {
            "checks": {"required": ["Guardrails"]},
            "tracker": {"backend": "linear"},
            "linear": {"team_key": "REC", "worker_author_name": "ci-worker"},
            "jira": {**JIRA_FULL},
        }
    )
    assert cfg.tracker.backend == "linear"
    assert cfg.linear.team_key == "REC"
    assert cfg.jira.base_url == "https://jira.example.com"
    # Adding [jira] does not perturb [linear] or [tracker] defaults. Format
    # validation is unconditional, so project_key must be a valid one here.
    cfg = parse_config(
        {
            "checks": {"required": ["Guardrails"]},
            "linear": {"team_key": "REC", "worker_author_name": "ci-worker"},
            "jira": {"project_key": "JRA"},
        }
    )
    assert cfg.tracker.backend == "github"
    assert cfg.linear.poller_max_dispatch == 5
    assert cfg.jira.project_key == "JRA"


def _example_with_jira_block_enabled() -> dict[str, object]:
    """Uncomment the documented `# [jira]` block of the committed example file
    (keeping it commented out in the file itself, whose default GitHub backend
    `validate-config` and `test_load_repo_example_and_dogfood_configs` rely
    on) so the example cannot silently drift from the `[jira]` schema.

    Only `key = value` lines are uncommented; prose comment lines stay
    comments so the resulting document parses."""
    import tomllib

    root = Path(__file__).resolve().parent.parent
    text = (root / ".agentic-ci.example.toml").read_text(encoding="utf-8")
    out: list[str] = []
    in_jira_block = False
    for line in text.splitlines():
        if line == "# [jira]":
            in_jira_block = True
            out.append("[jira]")
            continue
        if in_jira_block:
            if line.startswith("# ") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", line[2:]):
                # A documented `key = value` line: enable it.
                out.append(line[2:])
                continue
            if line.startswith("#") and line != "#":
                # Prose comment lines inside the block stay comments.
                out.append(line)
                continue
            # A blank line (or the label-constraint note block after it) ends
            # the schema block.
            in_jira_block = False
        out.append(line)
    # Enable the tracker backend for the jira block (a commented `[tracker]`
    # stays untouched; an active one appended at the end is its only
    # definition in the parsed document).
    out.append('[tracker]\nbackend = "jira"')
    return tomllib.loads("\n".join(out))


def test_example_jira_block_uncommented_parses_against_schema() -> None:
    raw = _example_with_jira_block_enabled()
    cfg = parse_config(raw)
    assert cfg.tracker.backend == "jira"
    assert cfg.jira.base_url == "https://jira.example.com"
    assert cfg.jira.project_key == "PROJ"
    # The documented worker identity must survive parse validation (no unsafe
    # author characters, no surrounding whitespace).
    assert cfg.jira.worker_author_id == "712020:abc123def456ghi789"
    assert cfg.jira.state_in_progress == "In Progress"
    assert cfg.jira.state_in_review == "In Review"
    assert cfg.jira.state_needs_human == "Needs Human"
    assert cfg.jira.state_done == "Done"
    assert cfg.jira.state_ready == "To Do"
    assert cfg.jira.intake_allowed_state_categories == ("new",)
    assert cfg.jira.poller_max_dispatch == 5
    # The comment block stays commented out in the committed file: the example
    # as shipped still parses with the default GitHub backend.
    example = load_config(Path(__file__).resolve().parent.parent / ".agentic-ci.example.toml")
    assert example.tracker.backend == "github"
    assert example.jira.base_url == ""


def _admission(**section: object) -> dict[str, object]:
    return {"checks": {"required": ["Guardrails"]}, "pr_admission": section}


def test_pr_admission_defaults_and_round_trip() -> None:
    default = parse_config({"checks": {"required": ["Guardrails"]}})
    assert default.to_dict()["pr_admission"] == {
        "mode": "label",
        "allowed_authors": [],
        "include_drafts": False,
        "exclude_labels": [],
    }
    # An explicitly empty allowlist is the documented default, not a conflict.
    assert parse_config(_admission(allowed_authors=[])).pr_admission == default.pr_admission

    raw = {
        "mode": "authors",
        "allowed_authors": ["Copilot", "claude[bot]"],
        "include_drafts": True,
        "exclude_labels": ["do-not-review"],
    }
    assert parse_config(_admission(**raw)).to_dict()["pr_admission"] == raw


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"mode": "everyone"}, r"\[pr_admission\]\.mode must be one of"),
        ({"mode": "authors"}, "must list at least one login"),
        ({"mode": "authors", "allowed_authors": []}, "must list at least one login"),
        ({"allowed_authors": ["Copilot"]}, 'only valid when mode = "authors"'),
        (
            {"mode": "same_repo", "allowed_authors": ["Copilot"]},
            'only valid when mode = "authors"',
        ),
        ({"mode": "authors", "allowed_authors": [" "]}, "must be a non-empty string"),
        (
            {"mode": "authors", "allowed_authors": ["Copilot", "Dependabot[bot]"]},
            "must not contain 'Dependabot\\[bot\\]'",
        ),
        (
            {"mode": "authors", "allowed_authors": ["Copilot", "CI-Reviewer[bot]"]},
            r"must not contain \[bots\]\.reviewer_login",
        ),
        ({"include_drafts": "yes"}, "must be a boolean"),
        ({"exclude_labels": "wip"}, "must be a list of strings"),
        ({"exclude_labels": ["wip", "ai-pr"]}, "loop-state labels.*: ai-pr"),
        ({"exclude_labels": ["Needs-Human"]}, "loop-state labels.*: Needs-Human"),
        ({"exclude_labels": ["workflow-changes"]}, "would disable the needs-human escalation"),
        ({"exclude_labels": ["Workflow-Changes"]}, "would disable the needs-human escalation"),
        ({"authors": ["Copilot"]}, r"Unknown key\(s\) in \[pr_admission\]: authors"),
    ],
)
def test_pr_admission_invalid_values_rejected(section: dict[str, object], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(_admission(**section))


@pytest.mark.parametrize(
    "bots",
    [
        {"worker_login": "one-bot[bot]", "reviewer_login": "One-Bot[bot]"},
        # Collides with the default reviewer login.
        {"worker_login": "ci-reviewer[bot]"},
    ],
)
def test_identical_worker_and_reviewer_logins_rejected(bots: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="must differ.*separate GitHub App for the reviewer"):
        parse_config({"checks": {"required": ["Guardrails"]}, "bots": bots})


def _label_problem(labels: dict[str, object], **tracker: object) -> str | None:
    raw = {
        **_jira_config(),
        "tracker": {"backend": "jira", **tracker},
        "labels": {"ready_for_work": "ready-for-work", **labels},
    }
    return jira_label_problem(parse_config(raw))


@pytest.mark.parametrize("name", ["ready_for_work", "ai_pr", "needs_human", "workflow_changes"])
def test_jira_label_problem(name: str) -> None:
    # Jira also refuses other whitespace, such as a no-break space.
    for value in ("My label", "My\u00a0label", "My\nlabel"):
        problem = _label_problem({name: value})
        assert problem and problem.startswith(f"[labels].{name} must not contain spaces")
        assert "Use a name like 'My-label'" in problem
        assert problem.isprintable()
        assert _label_problem({name: value}, backend="github") is None
    assert "must be at most 255 characters" in (_label_problem({name: "x" * 256}) or "")
    assert _label_problem({name: "x" * 255}) is None


def test_jira_label_problem_ignores_labels_jira_never_receives() -> None:
    labels: dict[str, object] = {
        "review_requested": "review requested",
        "review_pending": "review pending",
        "container_labels": ["big epic"],
        "approved": "ai approved",
    }
    assert _label_problem(labels) is None
    # W4 adds `approved` to the Jira issue only when it mirrors the PR lifecycle.
    assert "[labels].approved" in (_label_problem(labels, mirror_pr_lifecycle=True) or "")


def _tracker_config(backend: str, **sections: dict[str, object]) -> dict[str, object]:
    raw: dict[str, object] = {
        "checks": {"required": ["Guardrails"]},
        "tracker": {"backend": backend},
        "labels": {"ready_for_work": "ready-for-work"},
        "linear": {"team_key": "REC", "worker_author_name": "bot"},
        "jira": {
            "base_url": "https://jira.example.com",
            "project_key": "REC",
            "worker_author_id": "abc",
        },
    }
    for name, values in sections.items():
        raw[name] = {**raw.get(name, {}), **values}  # type: ignore[dict-item]
    return raw


@pytest.mark.parametrize("backend", ["linear", "jira"])
def test_hitl_tracker_conflict(backend: str) -> None:
    # `github_comment` is the default, so leaving out [hitl] conflicts as well.
    config = parse_config(_tracker_config(backend))
    message = hitl_tracker_conflict(config)
    assert message and message.startswith('[hitl].backend = "github_comment" does not work')
    assert f'[tracker].backend = "{backend}"' in message
    assert "or override it with the HITL_BACKEND repository variable" in message
    assert hitl_tracker_conflict(config, hitl_backend="slack") is None

    # The message names the setting in effect. Unsetting it helps only if the file is fine.
    message = hitl_tracker_conflict(config, hitl_backend="github_comment")
    assert message and message.startswith('RF_CI_HITL_BACKEND = "github_comment" does not work')
    assert "unset" not in message
    slack = parse_config(_tracker_config(backend, hitl={"backend": "slack"}))
    assert hitl_tracker_conflict(slack) is None
    message = hitl_tracker_conflict(slack, hitl_backend="github_comment")
    assert message and 'or unset it to use [hitl].backend = "slack"' in message

    assert hitl_tracker_conflict(parse_config(_tracker_config("github"))) is None


@pytest.mark.parametrize(
    ("backend", "claimable"),
    [
        ("linear", {"intake_allowed_state_types": ["unstarted", "started"]}),
        ("jira", {"intake_allowed_state_categories": ["new", "indeterminate"]}),
    ],
)
def test_warns_when_a_claimed_issue_cannot_be_requeued(
    backend: str, claimable: dict[str, object]
) -> None:
    def warnings(mirror: bool = True, **states: object) -> tuple[str, ...]:
        tracker = {"mirror_pr_lifecycle": mirror}
        return config_warnings(
            parse_config(_tracker_config(backend, tracker=tracker, **{backend: states}))
        )

    (warning,) = warnings(state_in_progress="In Progress")
    assert f"Set [{backend}].state_ready" in warning
    assert "\n" not in warning

    assert warnings(state_in_progress="In Progress", state_ready="Todo") == ()
    assert warnings(state_in_progress="In Progress", mirror=False) == ()
    assert warnings() == ()
    # W6 needs no state change if the in-progress state is itself dispatchable.
    assert warnings(state_in_progress="In Progress", **claimable) == ()


def test_shipped_configs_have_no_pitfalls() -> None:
    root = Path(__file__).resolve().parent.parent
    for name in (".agentic-ci.toml", ".agentic-ci.qa.toml", ".agentic-ci.example.toml"):
        config = load_config(root / name)
        assert hitl_tracker_conflict(config) is None, name
        assert jira_label_problem(config) is None, name
        assert config_warnings(config) == (), name
