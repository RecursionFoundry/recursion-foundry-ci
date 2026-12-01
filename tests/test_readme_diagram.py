"""Layout guards for the ASCII architecture diagram in ``README.md`` (REC-68).

The diagram is drawn on an exact character grid inside a fenced ``text`` block.
These tests fail closed on the regressions REC-68 fixed:

* connector labels colliding with box border glyphs (``│ Q&A &│`` / ``┘alerts└``),
* the block exceeding a ~40-column mobile viewport (GitHub's mobile app clips
  fenced blocks without horizontal scrolling), and
* vertical ``┬``/``│``/``▼`` connectors drifting off their column or an arrow
  no longer landing on the box border below it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[1] / "README.md"

# Border glyphs that must never sit flush against diagram text (REC-68 defect).
BORDER_GLYPHS = "│┌┐└┘"
# Glyphs allowed as neighbours of a border glyph (other box-drawing characters).
BOX_GLYPHS = set("─│┌┐└┘┬┴├┤")

# GitHub's mobile app shows roughly 40-45 monospace columns before clipping
# fenced blocks; the diagram must fit inside the narrow end of that range.
MOBILE_VIEWPORT_COLUMNS = 40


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


def _architecture_blocks() -> list[list[str]]:
    """Box-drawing ``text`` blocks (the file-tree block uses tree glyphs, not corners)."""
    return [b for b in _fenced_text_blocks() if any("┌" in line for line in b)]


@pytest.fixture(scope="module")
def diagram() -> list[str]:
    blocks = _architecture_blocks()
    assert len(blocks) == 1, "expected exactly one box-drawing diagram in README.md"
    return blocks[0]


def test_architecture_diagram_content_is_preserved(diagram: list[str]) -> None:
    joined = "\n".join(diagram)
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
        assert expected in joined, f"diagram lost label: {expected}"


def test_diagram_fits_mobile_viewport(diagram: list[str]) -> None:
    widths = [len(line) for line in diagram]
    assert max(widths) <= MOBILE_VIEWPORT_COLUMNS, (
        f"diagram exceeds {MOBILE_VIEWPORT_COLUMNS} columns "
        f"(max {max(widths)}): it will be clipped on mobile instead of fitting"
    )


def test_no_label_touches_a_border_glyph(diagram: list[str]) -> None:
    for row, line in enumerate(diagram):
        for col, char in enumerate(line):
            if char not in BORDER_GLYPHS:
                continue
            for neighbour_col in (col - 1, col + 1):
                if not 0 <= neighbour_col < len(line):
                    continue  # line edge is always clean
                neighbour = line[neighbour_col]
                assert neighbour == " " or neighbour in BOX_GLYPHS, (
                    f"row {row + 1}, col {col + 1}: {char!r} touches text "
                    f"{neighbour!r} — connector labels need padding"
                )


def test_vertical_connectors_stay_column_aligned(diagram: list[str]) -> None:
    """Every ┬/│/▲/▼ run must share one column and end ▼ on a box top border."""
    connector_glyphs = {"│", "▲", "▼"}
    for start_row, line in enumerate(diagram):
        for start_col, char in enumerate(line):
            if char != "┬":
                continue
            # Walk down the connector column: optional ▲ (return arrow), then
            # │ filler rows, ending in exactly one ▼ that points at a border.
            sequence: list[str] = []
            row = start_row + 1
            while row < len(diagram) and start_col < len(diagram[row]):
                glyph = diagram[row][start_col]
                if glyph not in connector_glyphs:
                    break
                sequence.append(glyph)
                row += 1
            assert sequence, f"connector at row {start_row + 1}, col {start_col} has no stem"
            assert sequence[-1] == "▼", (
                f"connector at col {start_col} starting row {start_row + 1} "
                f"does not end in ▼: {sequence}"
            )
            assert "▲" not in sequence[1:], (
                f"misordered bidirectional connector at col {start_col}: {sequence}"
            )
            assert sequence.count("▼") == 1, (
                f"multiple ▼ on connector at col {start_col}: {sequence}"
            )
            # The ▼ must land on the top border of the box below.
            border_row = diagram[start_row + 1 + len(sequence)]
            assert start_col < len(border_row) and border_row[start_col] == "─", (
                f"▼ at row {start_row + len(sequence) + 1}, col {start_col} "
                f"does not land on a box top border: {border_row!r}"
            )
            assert "┌" in border_row or "┐" in border_row, (
                f"row below ▼ at col {start_col} is not a box top border: {border_row!r}"
            )


def test_box_borders_share_a_consistent_grid(diagram: list[str]) -> None:
    """Rows of one box must reuse identical border columns (no ragged boxes)."""
    open_boxes: list[tuple[int, int, int]] = []  # (left, right, top_row)
    for row, line in enumerate(diagram):
        corners_top = [i for i, c in enumerate(line) if c in "┌┐"]
        corners_bottom = [i for i, c in enumerate(line) if c in "└┘"]
        if len(corners_top) == 2:
            open_boxes.append((corners_top[0], corners_top[1], row))
        elif len(corners_bottom) == 2:
            assert open_boxes, f"unmatched bottom border at row {row + 1}"
            left, right, top_row = open_boxes.pop()
            assert (corners_bottom[0], corners_bottom[1]) == (left, right), (
                f"box opened at row {top_row + 1} closes with different "
                f"columns at row {row + 1}"
            )
            for inner_row in range(top_row + 1, row):
                inner = diagram[inner_row]
                for col in range(left, right + 1):
                    if inner[col] == "│":
                        assert col in (left, right), (
                            f"stray │ inside box at row {inner_row + 1}, col {col + 1}"
                        )
    assert not open_boxes, "unterminated box border row in diagram"
