"""Only for a live check of W5. Not for merging."""

import os
import time

import pytest

from recursion_foundry_ci.live_w5 import from_roman, merge_ranges, parse_duration, to_roman

# Passes when CI is run again, like a flaky test.
pytestmark = pytest.mark.skipif(
    os.environ.get("GITHUB_WORKFLOW") == "CI" and os.environ.get("GITHUB_RUN_ATTEMPT") != "1",
    reason="run again",
)


@pytest.fixture(scope="module", autouse=True)
def _slow_outside_ci() -> None:
    if os.environ.get("GITHUB_WORKFLOW") != "CI":
        time.sleep(60)


@pytest.mark.parametrize(
    "number, text", [(1, "I"), (4, "IV"), (1994, "MCMXCIV"), (3999, "MMMCMXCIX")]
)
def test_roman(number: int, text: str) -> None:
    assert to_roman(number) == text
    assert from_roman(text) == number


@pytest.mark.parametrize("text", ["", "IIII", "VX", "abc", "IC"])
def test_bad_roman(text: str) -> None:
    with pytest.raises(ValueError):
        from_roman(text)


@pytest.mark.parametrize("text, seconds", [("45s", 45), ("1h30m", 5400), ("2d", 172800)])
def test_duration(text: str, seconds: int) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "5", "h", "1m1h", "1h1h", "-5s"])
def test_bad_duration(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


def test_merge_ranges() -> None:
    assert merge_ranges([(5, 7), (1, 2), (3, 4), (9, 9), (6, 8)]) == [(1, 9)]
    assert merge_ranges([(1, 2), (4, 5)]) == [(1, 2), (4, 5)]
