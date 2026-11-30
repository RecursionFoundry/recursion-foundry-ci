"""Tests for declarative `.agentic-ci.toml` config loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from recursion_foundry_ci.config import ConfigError, load_config, parse_config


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
        "^\\.agentic-ci\\.toml$",
    )
    assert dogfood.checks.required == ("Guardrails", "Secret Scan")
    assert dogfood.to_dict()["repo"]["default_branch"] == "main"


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
        "^\\.agentic-ci\\.toml$",
    )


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
    assert raw["tracker"] == {"backend": "github"}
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
        parse_config({**valid, "tracker": {"backend": "jira"}})
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({**valid, "tracker": {"backend": "github", "url": "x"}})
    with pytest.raises(ConfigError, match="Unknown key"):
        parse_config({**valid, "linear": {"team_key": "REC", "bogus": 1}})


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
