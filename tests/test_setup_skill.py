"""The skill with which a coding agent runs `rf-ci init`, and the README around it (REC-105).

The wording is free. What is checked is what breaks without anyone noticing: commands and
options that do not exist, a skill in a place where the wrong agent loads it, dead links.
"""

from __future__ import annotations

import re
from dataclasses import fields
from pathlib import Path

import pytest

from recursion_foundry_ci.cli import _build_parser
from recursion_foundry_ci.init import MODES, OPENCODE_TEMPLATE, TRACKERS, App, Setting
from recursion_foundry_ci.init_apply import QUESTIONS_OPEN

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
NAME = "rf-ci-setup"
SKILL = ROOT / "skills" / NAME / "SKILL.md"
README = ROOT / "README.md"
UPSTREAM_URL = "https://github.com/RecursionFoundry/recursion-foundry-ci"
OPTION = r"(?<![\w-])--[a-z][a-z-]*"


def _init_options() -> set[str]:
    (subparsers,) = (a for a in _build_parser()._actions if a.dest == "command")
    return {o for action in subparsers.choices["init"]._actions for o in action.option_strings}


def _section(text: str, heading: str) -> str:
    level = heading.split(" ", 1)[0]
    rest = text.split(f"\n{heading}\n", 1)[1]
    return re.split(rf"^#{{1,{len(level)}}} ", rest, maxsplit=1, flags=re.M)[0]


# ---------------------------------------------------------------------------
# The skill
# ---------------------------------------------------------------------------


def test_front_matter_follows_the_specification() -> None:
    """https://agentskills.io/specification. Other fields work only in some tools."""
    _, front, body = SKILL.read_text(encoding="utf-8").split("---\n", 2)
    fields = yaml.safe_load(front)
    assert fields.keys() <= {"name", "description", "license", "compatibility", "metadata"}
    assert fields["name"] == NAME
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", NAME) and len(NAME) <= 64
    assert 0 < len(fields["description"]) <= 1024
    assert 0 < len(fields["compatibility"]) <= 500
    # An agent reads all of it each time.
    assert len(body.split()) < 1500


def test_skill_names_only_what_exists() -> None:
    text = SKILL.read_text(encoding="utf-8")
    ours = "\n".join(line for line in text.splitlines() if not line.startswith("gh "))
    named = set(re.findall(OPTION, ours)) - {"--from"}  # Of `uvx`.
    assert {"--apply", "--dry-run", "--json"} <= named <= _init_options()
    for mode in MODES:
        assert f"`{mode}`" in text
    for tracker in TRACKERS.values():
        assert tracker.removesuffix(" Issues") in text


def test_skill_reads_fields_that_the_json_has() -> None:
    """`test_json_format` in `test_init.py` pins the format itself."""
    text = SKILL.read_text(encoding="utf-8")
    source = "".join(
        (ROOT / "src/recursion_foundry_ci" / name).read_text(encoding="utf-8")
        for name in ("init.py", "init_apply.py")
    )
    for name in ("questions", "option", "notes", "error", "left", "next_command", "after_merge"):
        assert f"`{name}`" in text and f'"{name}"' in source
    for status in re.findall(r'"status": "(\w+)"', text):
        assert f'"{status}"' in source
    for kind in ("app", "label", "variable", "secret", "repository-setting", "files"):
        assert f"`{kind}`" in text and f'Step("{kind}"' in source
    assert "`suggested_name`" in text and "suggested_name" in {f.name for f in fields(App)}
    # Advice that is nowhere else in the JSON after `--apply`.
    assert "`purpose`" in text and "purpose" in {field.name for field in fields(Setting)}
    assert f"`{OPENCODE_TEMPLATE}`" in text
    (code,) = re.findall(r"`questions`.*?exit code (\d+)", text)
    assert int(code) == QUESTIONS_OPEN
    assert "`allow-pull-request-target`" in text and '"allow-pull-request-target"' in source


def test_skill_names_the_runs_as_the_actions_tab_does() -> None:
    text = SKILL.read_text(encoding="utf-8")
    for file in ("pr-auto-review.yml", "ci-review-gate.yml"):
        caller = ROOT / "examples/caller-workflows/standalone-review" / file
        assert yaml.safe_load(caller.read_text(encoding="utf-8"))["name"] in text
    # One workflow alone would hide W5, which comes first.
    assert "gh run list --workflow" not in text


def test_secrets_stay_with_the_person() -> None:
    text = SKILL.read_text(encoding="utf-8")
    # The rule is there, whatever its words.
    rules = _section(text, "## Rules").lower()
    assert "secret" in rules and "`.pem`" in rules
    # And no command for the agent goes near one.
    commands = "".join(re.findall(r"```bash\n(.*?)```", text, re.S))
    assert commands
    assert not re.search(r"secret|\.pem|_KEY|TOKEN|auth token|--show-token|printenv", commands)


def test_no_agent_of_the_loop_gets_the_skill() -> None:
    """It is only for the person's own agent.

    `run-agent` copies our `.opencode` into every repository that uses it, and tools load
    skills from the other folders. The package has the files that `rf-ci init` writes.
    """
    copies = {
        path.relative_to(ROOT) for path in ROOT.glob("**/SKILL.md") if ".venv" not in str(path)
    }
    ours = {path for path in copies if NAME in path.parts}
    assert ours == {SKILL.relative_to(ROOT)}
    for path in copies - ours:
        assert "rf-ci init" not in (ROOT / path).read_text(encoding="utf-8"), path


# ---------------------------------------------------------------------------
# The README
# ---------------------------------------------------------------------------


def test_quickstart_starts_with_init() -> None:
    quickstart = _section(README.read_text(encoding="utf-8"), "## Quickstart")
    commands = re.findall(r"```bash\n(.*?)```", quickstart, re.S)
    assert commands[0] == "uvx --from recursion-foundry-ci rf-ci init\n"
    install = next(command for command in commands if "gh skill install" in command)
    assert f"RecursionFoundry/recursion-foundry-ci {NAME} " in install
    # Otherwise it ends up in the user's repository, where the agents of the loop load it.
    assert "--scope user" in install
    others = {"--from", "--upgrade", "--scope", "--agent", "--help"}  # Of `uvx`, `pip` and `gh`.
    assert set(re.findall(OPTION, quickstart)) - others <= _init_options()


def _anchors(path: Path) -> set[str]:
    text = re.sub(r"^```.*?^```", "", path.read_text(encoding="utf-8"), flags=re.S | re.M)
    anchors = set(re.findall(r'<a id="([^"]+)"', text))
    for heading in re.findall(r"^#{1,6} (.+)$", text, re.M):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).strip().lower()
        slug = re.sub(r"[^\w\- ]", "", plain).replace(" ", "-")
        number = 1
        unique = slug
        while unique in anchors:  # As GitHub does it.
            unique, number = f"{slug}-{number}", number + 1
        anchors.add(unique)
    return anchors


def test_links_to_sections_work() -> None:
    documents = [README, SKILL, *ROOT.glob("docs/*.md"), *ROOT.glob("examples/*/*.md")]
    documents += [*ROOT.glob("deploy/*/README.md"), ROOT / "SECURITY.md"]
    broken = []
    checked = 0
    for document in documents:
        text = re.sub(r"^```.*?^```", "", document.read_text(encoding="utf-8"), flags=re.S | re.M)
        for link in re.findall(r"\]\(([^)\s]+)\)|href=\"([^\"]+)\"", text):
            page, _, anchor = "".join(link).partition("#")
            page = re.sub(rf"^{UPSTREAM_URL}(/blob/main/)?", f"{ROOT}/", page)
            if not anchor or "://" in page:
                continue
            target = document if not page else (document.parent / page).resolve()
            target = README if target == ROOT else target
            checked += 1
            if anchor not in _anchors(target):
                broken.append(f"{document.relative_to(ROOT)}: {''.join(link)}")
    assert broken == [] and checked > 40


def test_sections_that_others_link_to_are_there() -> None:
    anchors = _anchors(README)
    source = (ROOT / "src/recursion_foundry_ci/init.py").read_text(encoding="utf-8")
    ours = set(re.findall(r"\{UPSTREAM_URL\}#([\w-]+)", source))
    assert ours
    # Published: what `rf-ci init` of v0.4.0 and v0.4.1 prints, and the notes of releases.
    published = {"quickstart", "migrating-from-vendored-workflows"}
    # Of the README itself, up to v0.4.1.
    earlier = {
        "choose-a-set-up",
        "review-prs-without-a-label",
        "opencode-runtime-notes",
        "set-up-fixes-and-the-full-loop",
        "2-wire-into-your-repository",
        "5-set-secrets-and-variables",
    }
    assert ours | published | earlier <= anchors


def test_readme_gets_the_template_that_init_looks_for() -> None:
    section = _section(README.read_text(encoding="utf-8"), "### 4. Choose the Model")
    assert f"/recursion-foundry-ci/main/{OPENCODE_TEMPLATE}\n" in section
    assert f"-o {OPENCODE_TEMPLATE} " in section and f"test -e {OPENCODE_TEMPLATE} ||" in section
