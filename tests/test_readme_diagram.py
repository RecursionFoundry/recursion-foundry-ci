"""Guards for the Mermaid architecture diagram in ``README.md``.

The architecture diagram uses Mermaid rather than Unicode box-drawing glyphs in
a fenced ``text`` block, because mobile monospace font fallback renders ``─``
wider than ASCII characters and drifts box borders out of alignment.
"""

from __future__ import annotations

from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[1] / "README.md"


def _fenced_blocks(language: str) -> list[list[str]]:
    """Return the content lines of every fenced block with the given info string."""
    blocks: list[list[str]] = []
    lines = README.read_text(encoding="utf-8").splitlines()
    in_block = False
    matches = False
    content: list[str] = []
    for line in lines:
        if line.startswith("```"):
            if in_block:
                if matches:
                    blocks.append(content)
                in_block = False
                content = []
            else:
                in_block = True
                matches = line.strip() == f"```{language}"
        elif in_block:
            content.append(line)
    return blocks


@pytest.fixture(scope="module")
def architecture_diagram() -> str:
    mermaid_blocks = _fenced_blocks("mermaid")
    matches = [
        "\n".join(block)
        for block in mermaid_blocks
        if any("Foundry Harness (Outer Loop)" in line for line in block)
    ]
    assert len(matches) == 1, "expected exactly one Mermaid architecture diagram in README.md"
    return matches[0]


def test_no_unicode_box_drawing_text_blocks_remain() -> None:
    box_blocks = [b for b in _fenced_blocks("text") if any("┌" in line for line in b)]
    assert not box_blocks, (
        "README.md should not use Unicode box-drawing text diagrams "
        "(font-fallback width drift misaligns borders on mobile)"
    )


def test_architecture_diagram_is_a_mermaid_flowchart(architecture_diagram: str) -> None:
    first_line = architecture_diagram.splitlines()[0].strip()
    assert first_line.startswith("flowchart "), f"expected flowchart header, got: {first_line!r}"


def test_architecture_diagram_content_is_preserved(architecture_diagram: str) -> None:
    for expected in (
        "Issue Tracker",
        "GitHub Issues · Linear",
        "Foundry Harness (Outer Loop)",
        "Deterministic, fail-closed",
        "state machine (rf-ci + W1–W6)",
        "Human-in-the-Loop",
        "Slack · Telegram · Hook",
        "GitHub Comments · Noop",
        "Q&A & alerts",
        "GitHub PRs & GitHub Actions",
        "Agent Harness (Inner Loop)",
        "OpenCode · Claude Code · Codex · CLI",
    ):
        assert expected in architecture_diagram, f"diagram lost label: {expected}"
