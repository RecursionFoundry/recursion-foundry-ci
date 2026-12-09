"""Guards for the hero banner SVGs embedded at the top of ``README.md``.

REC-52 repositioned the branding around the *foundry harness* framing. These
guards keep both banners (``docs/assets/banner-{light,dark}.svg``)

* valid XML that parses,
* framed as a fail-closed foundry harness for autonomous software factories,
* cleanly aligned inside the ``880x210`` viewBox (no text or pill overflow),
* legible in the intended theme (dark wordmark on the light banner and a
  light wordmark on the dark banner).

They also pin the README hero (``alt`` text + tagline) to the same framing so
banner copy and hero copy cannot silently drift apart.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "docs" / "assets"
README = Path(__file__).resolve().parents[1] / "README.md"
BANNERS = {
    "light": ASSETS / "banner-light.svg",
    "dark": ASSETS / "banner-dark.svg",
}

VIEW_BOX = (0, 0, 880, 210)
ARIA_LABEL = (
    "recursion-foundry-ci — fail-closed foundry harness for autonomous "
    "software factories on your existing stack"
)
SUBTITLE = "Fail-closed foundry harness for autonomous software factories on your existing stack"
STATE_PILLS = ("Ready for work", "ai-pr", "ai-review-requested", "ai-approved", "needs-human")

# Conservative average glyph-width factor for sans-serif UI text; generous
# enough to avoid false positives, tight enough to catch real overflow.
AVG_GLYPH_WIDTH = 0.55


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse(path: Path) -> ET.Element:
    return ET.parse(path).getroot()  # noqa: S314 — trusted first-party asset


def _text_elems(root: ET.Element) -> Iterator[ET.Element]:
    """Yield real ``<text>`` elements, skipping ``<style>`` CSS bodies."""
    for elem in root.iter():
        if _local(elem.tag) == "text":
            yield elem


def _offset(elem: ET.Element, parents: list[ET.Element]) -> float:
    """Horizontal offset from ancestor ``translate(...)`` transforms."""
    dx = 0.0
    for ancestor in [*parents, elem]:
        transform = ancestor.get("transform", "")
        match = re.match(r"translate\(\s*([-\d.]+)", transform)
        if match:
            dx += float(match.group(1))
    return dx


@pytest.mark.parametrize("banner_path", BANNERS.values(), ids=lambda p: p.name)
def test_banner_is_valid_xml_with_foundry_harness_aria_label(banner_path: Path) -> None:
    assert banner_path.exists(), f"{banner_path.name} is missing from docs/assets"
    root = _parse(banner_path)
    assert _local(root.tag) == "svg"
    assert root.get("aria-label") == ARIA_LABEL
    assert root.get("role") == "img"


@pytest.mark.parametrize("banner_path", BANNERS.values(), ids=lambda p: p.name)
def test_banner_viewbox_is_unchanged(banner_path: Path) -> None:
    root = _parse(banner_path)
    assert root.get("width") == str(VIEW_BOX[2])
    assert root.get("height") == str(VIEW_BOX[3])
    assert root.get("viewBox") == "0 0 880 210"


@pytest.mark.parametrize("banner_path", BANNERS.values(), ids=lambda p: p.name)
def test_banner_leads_with_foundry_harness_subtitle(banner_path: Path) -> None:
    root = _parse(banner_path)
    texts = ["".join(elem.itertext()) for elem in _text_elems(root)]
    assert SUBTITLE in texts, f"{banner_path.name} lost the foundry-harness subtitle"
    joined = " ".join(texts)
    for pill in STATE_PILLS:
        assert pill in joined, f"{banner_path.name} lost state pill: {pill}"
    assert "fail-closed exit" in joined, f"{banner_path.name} lost the fail-closed caption"


def _luminance(hex_fill: str) -> float:
    digits = hex_fill.lstrip("#")
    channels = [int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    return sum(channels) / 3


@pytest.mark.parametrize(
    ("banner_path", "wordmark_fill", "dark"),
    [
        (BANNERS["light"], "#0F172A", True),
        (BANNERS["dark"], "#F1F5F9", False),
    ],
    ids=["light", "dark"],
)
def test_banner_wordmark_is_legible_in_its_theme(
    banner_path: Path, wordmark_fill: str, dark: bool
) -> None:
    root = _parse(banner_path)
    wordmark = next(
        elem
        for elem in _text_elems(root)
        if elem.get("font-size") == "46" and elem.get("font-weight") == "700"
    )
    assert wordmark.text == "recursion-foundry-ci"
    assert wordmark.get("fill") == wordmark_fill
    luminance = _luminance(wordmark_fill)
    # Dark text on the light banner, light text on the dark banner.
    assert (luminance < 0.5) is dark, f"{banner_path.name} wordmark lost theme contrast"


def _fit_checks(root: ET.Element) -> list[tuple[str, float, float]]:
    """Return (element description, left edge, right edge) in viewBox units."""
    checks: list[tuple[str, float, float]] = []
    parents: dict[int, list[ET.Element]] = {}

    def walk(elem: ET.Element, ancestors: list[ET.Element]) -> None:
        parents[id(elem)] = ancestors
        for child in elem:
            walk(child, [*ancestors, elem])

    walk(root, [])

    for elem in _text_elems(root):
        text = "".join(elem.itertext()).strip()
        if not text:
            continue
        size = float(elem.get("font-size", "16"))
        dx = _offset(elem, parents[id(elem)])
        weight = elem.get("font-weight")
        factor = AVG_GLYPH_WIDTH + (0.03 if weight == "700" else 0.0)
        width = len(text) * size * factor
        anchor = elem.get("text-anchor", "start")
        center = float(elem.get("x", "0")) + dx
        if anchor == "middle":
            checks.append((f"text {text!r}", center - width / 2, center + width / 2))
        elif anchor == "end":
            checks.append((f"text {text!r}", center - width, center))
        else:
            checks.append((f"text {text!r}", center, center + width))

    for elem in root.iter():
        if _local(elem.tag) != "rect":
            continue
        dx = _offset(elem, parents[id(elem)])
        x = float(elem.get("x", "0"))
        width = float(elem.get("width", "0"))
        checks.append(("pill rect", x + dx, x + dx + width))

    return checks


@pytest.mark.parametrize("banner_path", BANNERS.values(), ids=lambda p: p.name)
def test_banner_content_fits_cleanly_inside_viewbox(banner_path: Path) -> None:
    root = _parse(banner_path)
    for description, left, right in _fit_checks(root):
        assert left >= VIEW_BOX[0] - 0.5, (
            f"{banner_path.name}: {description} overflows the left edge ({left:.1f})"
        )
        assert right <= VIEW_BOX[2] + 0.5, (
            f"{banner_path.name}: {description} overflows the right edge "
            f"({right:.1f} > {VIEW_BOX[2]})"
        )


def test_readme_hero_matches_banner_framing() -> None:
    readme = README.read_text(encoding="utf-8")
    picture = next(
        (
            block
            for block in re.findall(r"<picture>.*?</picture>", readme, flags=re.DOTALL)
            if "banner-" in block
        ),
        None,
    )
    assert picture is not None, "README.md must embed the banner SVGs via a <picture> block"
    raw = "https://raw.githubusercontent.com/RecursionFoundry/recursion-foundry-ci/main"
    assert f'srcset="{raw}/docs/assets/banner-dark.svg"' in picture, "dark banner source missing"
    assert f'src="{raw}/docs/assets/banner-light.svg"' in picture, "light banner fallback missing"
    assert "fail-closed foundry harness" in picture, "banner alt text lost foundry framing"
    assert re.search(r"fail-closed foundry harness for autonomous software factories", readme), (
        "README hero tagline lost the foundry-harness framing"
    )
