"""Guards for the state-machine chart embedded in ``README.md``.

``README.md`` is also the PyPI project page, and PyPI shows ``mermaid`` blocks as
source code. The chart therefore ships as dual-theme SVG assets
(``docs/assets/state-machine-{dark,light}.svg``), embedded via ``<picture>``.
PyPI drops ``<source>`` and always shows the ``<img>``, so that one is the light
variant.

The files are edited by hand. These tests keep both variants identical except for
their colors, and the names and limits in them equal to the engine's defaults.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from recursion_foundry_ci.config import LabelsConfig, LimitsConfig

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
ASSETS = ROOT / "docs" / "assets"
WORKFLOWS = ROOT / ".github" / "workflows"
DARK_SVG = ASSETS / "state-machine-dark.svg"
LIGHT_SVG = ASSETS / "state-machine-light.svg"
BOTH = pytest.mark.parametrize("svg_path", [DARK_SVG, LIGHT_SVG], ids=lambda p: p.name)

WORKFLOW_FILES = {
    "W1": "issue-to-pr.yml",
    "W2": "pr-auto-review.yml",
    "W3": "address-feedback.yml",
    "W4": "pr-approved.yml",
    "W5": "ci-review-gate.yml",
    "W6": "ai-review-watchdog.yml",
}

# Everything the chart may be built from. No script, foreignObject, image, use or link:
# GitHub and PyPI serve the files through image proxies, where those do not work.
ALLOWED_ELEMENTS = {"svg", "style", "rect", "path", "polygon", "text"}

# Typical glyph widths, in em, of DejaVu Sans, a wide and common fallback font.
GLYPH_WIDTH = 0.55
GLYPH_WIDTH_BOLD = 0.65


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse(path: Path) -> ET.Element:
    return ET.parse(path).getroot()  # noqa: S314 — trusted first-party asset


def _texts(path: Path) -> list[str]:
    return [elem.text or "" for elem in _parse(path).iter() if _local(elem.tag) == "text"]


def _readme_chart() -> str:
    blocks = re.findall(
        r"<picture>.*?</picture>", README.read_text(encoding="utf-8"), flags=re.DOTALL
    )
    matches = [block for block in blocks if "state-machine-" in block]
    assert len(matches) == 1, "README.md must embed the state machine via one <picture> block"
    return matches[0]


def test_readme_embeds_dual_theme_state_machine_svg() -> None:
    block = _readme_chart()
    raw = "https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main"
    assert f'srcset="{raw}/docs/assets/state-machine-dark.svg"' in block
    assert f'src="{raw}/docs/assets/state-machine-light.svg"' in block, (
        "the <img> must be the light variant: it is the one PyPI shows"
    )
    alt = re.search(r'alt="([^"]+)"', block)
    assert alt is not None, "the state-machine <img> must carry alt text"
    for path in (DARK_SVG, LIGHT_SVG):
        assert _parse(path).get("aria-label") == alt.group(1), f"{path.name}: aria-label != alt"


def test_readme_has_no_mermaid_block() -> None:
    assert not re.search(r"^\s*(```|~~~)\s*mermaid", README.read_text(encoding="utf-8"), re.M), (
        "PyPI shows mermaid blocks as source code; use an SVG in docs/assets instead"
    )


@BOTH
def test_state_machine_svg_is_self_contained(svg_path: Path) -> None:
    assert svg_path.exists(), f"{svg_path.name} is missing from docs/assets"
    root = _parse(svg_path)
    assert _local(root.tag) == "svg"
    assert root.get("role") == "img"
    assert {_local(elem.tag) for elem in root.iter()} <= ALLOWED_ELEMENTS
    for elem in root.iter():
        for name in elem.attrib:
            assert _local(name) != "href" and not name.startswith("on"), name
    source = svg_path.read_text(encoding="utf-8")
    for forbidden in ("@import", "@font-face", "url(", "<!DOCTYPE", "<!ENTITY", "<?xml-stylesheet"):
        assert forbidden not in source, f"{svg_path.name} must not use {forbidden}"


def test_variants_differ_only_in_colors() -> None:
    assert _texts(DARK_SVG) == _texts(LIGHT_SVG)
    dark, light = (
        re.sub(r"#[0-9A-Fa-f]{6}", "#", path.read_text(encoding="utf-8"))
        for path in (DARK_SVG, LIGHT_SVG)
    )
    assert dark == light, "change the text and the geometry of both variants together"


@BOTH
def test_chart_uses_the_default_label_names(svg_path: Path) -> None:
    texts = _texts(svg_path)
    labels = LabelsConfig()
    for state in (
        labels.ready_for_work,
        labels.review_requested,
        labels.approved,
        labels.needs_human,
    ):
        assert state in texts, f"{svg_path.name} lost the state {state!r}"
    joined = "\n".join(texts)
    for label in (labels.ai_pr, labels.workflow_changes):
        assert re.search(rf"\b{re.escape(label)}\b", joined), f"{svg_path.name} lost {label!r}"


@BOTH
def test_chart_shows_the_default_limits(svg_path: Path) -> None:
    joined = " ".join(_texts(svg_path))
    limits = LimitsConfig()
    assert f"CI red: pushes a fix, at most {limits.ci_fix_retries} times per PR" in joined
    assert (
        f"no verdict: starts again, at most {limits.review_no_verdict_retries} times per PR"
        in joined
    )
    assert f"{limits.review_round_limit} review rounds" in joined
    assert limits.watchdog_grace_minutes % 60 == 0
    assert f"stuck for {limits.watchdog_grace_minutes // 60} hours" in joined


def test_readme_names_the_default_limits() -> None:
    readme = README.read_text(encoding="utf-8")
    limits = LimitsConfig()
    for key in (
        "ci_fix_retries",
        "review_no_verdict_retries",
        "review_round_limit",
        "watchdog_grace_minutes",
    ):
        assert f"`{key}` ({getattr(limits, key)})" in readme


@BOTH
def test_chart_names_every_workflow(svg_path: Path) -> None:
    titles = dict(re.findall(r"^(W\d) · (.+)$", "\n".join(_texts(svg_path)), flags=re.M))
    assert titles.keys() == WORKFLOW_FILES.keys()
    architecture = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    documented = dict(re.findall(r"^\| \*\*(W\d) — (.+?)\*\* \|", architecture, flags=re.M))
    for stage, filename in WORKFLOW_FILES.items():
        workflow = (WORKFLOWS / filename).read_text(encoding="utf-8")
        assert re.search(rf"^name: .*\({stage}\)$", workflow, flags=re.M), filename
        # W6 is shortened: "Silent Dead-End Watchdog" does not fit its box.
        assert documented[stage].endswith(titles[stage]), f"{stage} is named differently in docs"


@BOTH
def test_watchdog_interval_matches_its_schedule(svg_path: Path) -> None:
    schedule = (WORKFLOWS / WORKFLOW_FILES["W6"]).read_text(encoding="utf-8")
    cron = re.search(r"cron: '\*/(\d+) \* \* \* \*'", schedule)
    assert cron is not None
    assert f"GITHUB_TOKEN, every {cron.group(1)} min" in _texts(svg_path)


@BOTH
def test_text_fits_with_a_wide_fallback_font(svg_path: Path) -> None:
    """Text in a box stays in the box; text next to an arrow stays in the picture."""
    root = _parse(svg_path)
    view = [float(n) for n in (root.get("viewBox") or "").split()]
    assert len(view) == 4
    boxes = [
        [float(elem.get(key, "0")) for key in ("x", "y", "width", "height")]
        for elem in root.iter()
        if _local(elem.tag) == "rect"
    ]
    assert boxes[0] == view, "the first <rect> is the background"
    for elem in root.iter():
        if _local(elem.tag) != "text":
            continue
        text = elem.text or ""
        x, y = float(elem.get("x", "0")), float(elem.get("y", "0"))
        factor = GLYPH_WIDTH_BOLD if elem.get("font-weight") == "700" else GLYPH_WIDTH
        width = len(text) * float(elem.get("font-size", "16")) * factor
        left = x - width / 2 if elem.get("text-anchor") == "middle" else x
        # The smallest box around the anchor point; the background matches every text.
        bx, _, bw, _ = min(
            (b for b in boxes if b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3]),
            key=lambda b: b[2] * b[3],
        )
        assert left >= bx and left + width <= bx + bw, f"{svg_path.name}: {text!r} does not fit"
