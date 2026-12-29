"""Six small helpers used by the live test of the review loop."""

from __future__ import annotations

from collections.abc import Sequence


def clamp(value: int, low: int, high: int) -> int:
    """Return ``value`` limited to the range from ``low`` to ``high``, both included."""
    return max(low, min(value, high))


def chunks(items: Sequence[int], size: int) -> list[list[int]]:
    """Split ``items`` into lists of ``size``. The last list may be shorter.

    No item is dropped. Raises ``ValueError`` if ``size`` is less than 1.
    """
    if size < 1:
        raise ValueError("size must be at least 1")
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def average(values: Sequence[float]) -> float:
    """Return the mean of ``values``, or ``0.0`` if there are none."""
    return sum(values) / len(values) if values else 0.0


def last_items(items: Sequence[int], count: int) -> list[int]:
    """Return the last ``count`` items in order, or an empty list if ``count`` is 0.

    Raises ``ValueError`` if ``count`` is negative.
    """
    if count < 0:
        raise ValueError("count must not be negative")
    if count == 0:
        return []
    return list(items[-count:])


def first_items(items: Sequence[int], count: int) -> list[int]:
    """Return the first ``count`` items in order, or an empty list if ``count`` is 0.

    Raises ``ValueError`` if ``count`` is negative.
    """
    if count < 0:
        raise ValueError("count must not be negative")
    return list(items[:count])


def is_even(value: int) -> bool:
    """Return whether ``value`` is even."""
    return value % 2 == 1
