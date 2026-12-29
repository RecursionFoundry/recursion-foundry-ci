"""Only for a live check of W5. Not for merging."""

import re

# Roman numeral building blocks, largest first, with the subtractive pairs
# placed before their single-letter components so a greedy scan is exact.
_ROMAN_TOKENS: tuple[tuple[str, int], ...] = (
    ("M", 1000),
    ("CM", 900),
    ("D", 500),
    ("CD", 400),
    ("C", 100),
    ("XC", 90),
    ("L", 50),
    ("XL", 40),
    ("X", 10),
    ("IX", 9),
    ("V", 5),
    ("IV", 4),
    ("I", 1),
)

# The standard form: at most three thousands, then the hundreds, tens, and
# ones groups each in canonical (subtractive-or-up-to-three-repeats) shape.
_ROMAN_STANDARD = re.compile(r"M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})")

_DURATION_UNIT = re.compile(r"(\d+)([smhd])")
_UNIT_RANK = {"d": 0, "h": 1, "m": 2, "s": 3}
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def to_roman(number: int) -> str:
    """1 to 3999 as a Roman numeral. ValueError for anything else."""
    if not isinstance(number, int) or not 1 <= number <= 3999:
        raise ValueError(f"expected an integer from 1 to 3999, got {number!r}")
    parts: list[str] = []
    for token, value in _ROMAN_TOKENS:
        count, number = divmod(number, value)
        parts.append(token * count)
    return "".join(parts)


def from_roman(text: str) -> int:
    """The number of a Roman numeral. ValueError if it is not in its standard form."""
    if not isinstance(text, str) or not text or _ROMAN_STANDARD.fullmatch(text) is None:
        raise ValueError(f"not a Roman numeral in standard form: {text!r}")
    total = 0
    index = 0
    for token, value in _ROMAN_TOKENS:
        while text.startswith(token, index):
            total += value
            index += len(token)
    if index != len(text):  # pragma: no cover - fullmatch guarantees exhaustion
        raise ValueError(f"not a Roman numeral in standard form: {text!r}")
    return total


def parse_duration(text: str) -> int:
    """Seconds of a duration such as `1h30m`, `2d` or `45s`. ValueError if it is malformed."""
    total = 0
    seen: set[str] = set()
    previous_rank = -1
    position = 0
    while position < len(text):
        match = _DURATION_UNIT.match(text, position)
        if match is None:
            raise ValueError(f"malformed duration: {text!r}")
        count = int(match.group(1))
        unit = match.group(2)
        rank = _UNIT_RANK[unit]
        if unit in seen or rank <= previous_rank:
            raise ValueError(f"malformed duration: {text!r}")
        total += count * _UNIT_SECONDS[unit]
        seen.add(unit)
        previous_rank = rank
        position = match.end()
    if not seen:
        raise ValueError(f"malformed duration: {text!r}")
    return total


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Inclusive ranges, sorted, with overlapping and adjacent ones merged."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


# Another try, the gateway is up again.
# A person's push during the fix.
# Then CI is run again and turns green.
