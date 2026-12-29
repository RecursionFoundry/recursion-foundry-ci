"""Only for a live check of W5. Not for merging."""


def to_roman(number: int) -> str:
    """1 to 3999 as a Roman numeral. ValueError for anything else."""
    raise NotImplementedError


def from_roman(text: str) -> int:
    """The number of a Roman numeral. ValueError if it is not in its standard form."""
    raise NotImplementedError


def parse_duration(text: str) -> int:
    """Seconds of a duration such as `1h30m`, `2d` or `45s`. ValueError if it is malformed."""
    raise NotImplementedError


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Inclusive ranges, sorted, with overlapping and adjacent ones merged."""
    raise NotImplementedError
# Another try, the gateway is up again.
# A person's push during the fix.
# Then CI is run again and turns green.
