"""Layout guards for the pure-ASCII architecture diagram in ``README.md``.

The diagram uses strictly 7-bit printable ASCII (``+``, ``-``, ``|``, ``^``,
``v``) inside a fenced ``text`` block so that mobile monospace fonts never
trigger Unicode box-drawing fallback width drift (e.g., ``─`` rendering wider
than 1 cell on Android).
"""

from __future__ import annotations

from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[1] / "README.md"

MOBILE_VIEWPORT_COLUMNS = 40
BOX_CHARS = set("+-|")


def _fenced_text_blocks() -> list[list[str]]:
    """Return the content lines of every fenced ``text`` block in the README."""
    blocks: list[list[str]] = []
    lines = README.read_text(encoding="utf-8").splitlines()
    in_block = False
    is_text = False
    content: list[str] = []
    for line in lines:
        if line.startswith("```"):
            if in_block:
                if is_text:
                    blocks.append(content)
                in_block = False
                content = []
            else:
                in_block = True
                is_text = line.strip() == "```text"
        elif in_block:
            content.append(line)
    return blocks


@pytest.fixture(scope="module")
def diagram() -> list[str]:
    blocks = [
        b
        for b in _fenced_text_blocks()
        if any("Foundry Harness (Outer Loop)" in line for line in b)
    ]
    assert len(blocks) == 1, "expected exactly one architecture diagram text block in README.md"
    return blocks[0]


def test_diagram_uses_strictly_printable_ascii(diagram: list[str]) -> None:
    """Reject non-ASCII glyphs whose fallback fonts drift in mobile monospace."""
    for row, line in enumerate(diagram, start=1):
        non_ascii = [(col + 1, ch) for col, ch in enumerate(line) if not (0x20 <= ord(ch) <= 0x7E)]
        assert not non_ascii, f"row {row} contains non-ASCII characters: {non_ascii}"


def test_architecture_diagram_content_is_preserved(diagram: list[str]) -> None:
    joined = "\n".join(diagram)
    for expected in (
        "Issue Tracker",
        "GitHub Issues / Linear",
        "Foundry Harness (Outer Loop)",
        "Deterministic, fail-closed",
        "state machine (rf-ci + W1-W6)",
        "Human-in-the-Loop",
        "Slack, Telegram, Hook",
        "GitHub Comments, Noop",
        "Q&A & alerts",
        "GitHub PRs & GitHub Actions",
        "Agent Harness (Inner Loop)",
        "OpenCode, Claude Code, Codex, CLI",
    ):
        assert expected in joined, f"diagram lost label: {expected}"


def test_diagram_fits_mobile_viewport(diagram: list[str]) -> None:
    widths = [len(line) for line in diagram]
    assert max(widths) <= MOBILE_VIEWPORT_COLUMNS, (
        f"diagram exceeds {MOBILE_VIEWPORT_COLUMNS} columns (max {max(widths)})"
    )


def test_no_label_touches_a_border_char(diagram: list[str]) -> None:
    for row, line in enumerate(diagram):
        for col, char in enumerate(line):
            if char != "|":
                continue
            for neighbour_col in (col - 1, col + 1):
                if not 0 <= neighbour_col < len(line):
                    continue
                neighbour = line[neighbour_col]
                assert neighbour == " " or neighbour in BOX_CHARS, (
                    f"row {row + 1}, col {col + 1}: '|' touches text {neighbour!r}"
                )


def test_box_borders_and_connectors_are_grid_aligned(diagram: list[str]) -> None:
    """Every ASCII box shares identical left/right columns and aligned connectors."""
    open_box: tuple[int, int, int] | None = None  # (left, right, top_row)
    horizontal_rows: dict[int, tuple[int, int]] = {}

    for row, line in enumerate(diagram):
        # A horizontal border segment looks like +---...---+ (possibly with interior +).
        if "+-" in line and "-+" in line:
            left = line.index("+-")
            right = line.rindex("-+") + 1
            horizontal_rows[row] = (left, right)
            if open_box is None:
                open_box = (left, right, row)
            else:
                box_left, box_right, top_row = open_box
                assert (left, right) == (box_left, box_right), (
                    f"box opened at row {top_row + 1} ({box_left}..{box_right}) "
                    f"closed with mismatched columns at row {row + 1} ({left}..{right})"
                )
                for inner_row in range(top_row + 1, row):
                    inner = diagram[inner_row]
                    assert inner[box_left] == "|" and inner[box_right] == "|", (
                        f"missing box border at row {inner_row + 1}: {inner!r}"
                    )
                # Verify any interior '+' junction on the bottom border leads straight to a 'v'.
                for col in range(left + 1, right):
                    if line[col] != "+":
                        continue
                    seq: list[str] = []
                    r = row + 1
                    while r < len(diagram) and col < len(diagram[r]) and diagram[r][col] in "^|v":
                        seq.append(diagram[r][col])
                        r += 1
                    assert seq and seq[-1] == "v", (
                        f"connector at row {row + 1}, col {col} does not end in 'v': {seq}"
                    )
                    assert r < len(diagram) and col < len(diagram[r]) and diagram[r][col] == "-", (
                        f"'v' at row {r}, col {col} does not land on a '-' box border"
                    )
                open_box = None

    assert open_box is None, f"unterminated box opened at row {open_box[2] + 1}"
    assert len(horizontal_rows) == 8, (
        f"expected 4 boxes (8 border rows), got {len(horizontal_rows)}"
    )
