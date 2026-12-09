"""Guards for the architecture diagram embedded in ``README.md``.

The architecture diagram ships as dual-theme SVG assets
(``docs/assets/architecture-{dark,light}.svg``) embedded via ``<picture>``.
Fenced ``text`` diagrams drift on mobile (Unicode box-drawing font fallback)
and syntax-highlight on desktop web, and ``mermaid`` blocks never render in
the GitHub mobile apps — pre-rendered SVG renders identically everywhere.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[1] / "README.md"
ASSETS = README.parent / "docs" / "assets"
DARK_SVG = ASSETS / "architecture-dark.svg"
LIGHT_SVG = ASSETS / "architecture-light.svg"

EXPECTED_LABELS = (
    "Issue Tracker",
    "GitHub Issues / Linear",
    "(Intake & Mirroring)",
    "Foundry Harness (Outer Loop)",
    "Deterministic, fail-closed",
    "state machine (rf-ci + W1–W6)",
    "Q&A & alerts",
    "Human-in-the-Loop",
    "Slack / Telegram / Hook",
    "GitHub Comments / Noop",
    "GitHub PRs & GitHub Actions",
    "github-hosted ubuntu-latest / self-hosted K8s ARC",
    "Agent Harness (Inner Loop):",
    "OpenCode / Claude Code / Codex / CLI",
    "Models: OpenAI-compat gateway (OpenCode) / CLI-native auth",
)


@pytest.fixture(scope="module")
def readme_text() -> str:
    return README.read_text(encoding="utf-8")


def _picture_blocks(readme_text: str) -> list[str]:
    return re.findall(r"<picture>.*?</picture>", readme_text, flags=re.DOTALL)


def test_readme_embeds_dual_theme_architecture_svg(readme_text: str) -> None:
    matches = [
        block
        for block in _picture_blocks(readme_text)
        if "architecture-dark.svg" in block or "architecture-light.svg" in block
    ]
    assert len(matches) == 1, (
        "README.md must embed the architecture diagram via one <picture> block"
    )
    block = matches[0]
    raw = "https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main"
    assert f'srcset="{raw}/docs/assets/architecture-dark.svg"' in block, (
        "dark-mode architecture SVG source is missing from the <picture> block"
    )
    assert f'src="{raw}/docs/assets/architecture-light.svg"' in block, (
        "light-mode architecture SVG fallback is missing from the <picture> block"
    )
    assert "alt=" in block, "the architecture <img> must carry alt text"


@pytest.mark.parametrize("svg_path", [DARK_SVG, LIGHT_SVG], ids=lambda p: p.name)
def test_architecture_svg_is_valid_and_complete(svg_path: Path) -> None:
    assert svg_path.exists(), f"{svg_path.name} is missing from docs/assets"
    root = ET.parse(svg_path).getroot()  # noqa: S314 — trusted first-party asset
    joined = "".join(elem.text or "" for elem in root.iter() if elem.text)
    for label in EXPECTED_LABELS:
        assert label in joined, f"{svg_path.name} lost label: {label}"


def test_no_box_drawing_text_diagram_remains(readme_text: str) -> None:
    """The workflow file-tree block legitimately uses tree glyphs; corners don't."""
    lines = readme_text.splitlines()
    in_block = False
    is_text = False
    for line in lines:
        if line.startswith("```"):
            if in_block:
                in_block = False
                continue
            in_block = True
            is_text = line.strip() == "```text"
        elif in_block and is_text:
            assert "┌" not in line and "┐" not in line and "┬" not in line, (
                "box-drawing corners drift in mobile monospace font fallback; "
                "use the pre-rendered SVG architecture diagram instead"
            )
