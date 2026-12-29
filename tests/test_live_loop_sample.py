import pytest

from tests.live_loop_sample import average, chunks, clamp, first_items, is_even, last_items


def test_clamp_keeps_values_in_range() -> None:
    assert clamp(5, 0, 10) == 5
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_chunks_splits_evenly() -> None:
    assert chunks([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]


def test_chunks_keeps_the_uneven_tail() -> None:
    assert chunks([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_chunks_rejects_non_positive_sizes() -> None:
    with pytest.raises(ValueError):
        chunks([1], 0)
    with pytest.raises(ValueError):
        chunks([1], -1)


def test_average() -> None:
    assert average([1.0, 2.0, 3.0]) == 2.0


def test_average_returns_zero_for_no_values() -> None:
    assert average([]) == 0.0


def test_last_items() -> None:
    assert last_items([1, 2, 3], 2) == [2, 3]


def test_last_items_returns_empty_for_count_zero() -> None:
    assert last_items([1, 2, 3], 0) == []


def test_last_items_rejects_negative_count() -> None:
    with pytest.raises(ValueError):
        last_items([1, 2, 3], -1)


def test_first_items() -> None:
    assert first_items([1, 2, 3], 2) == [1, 2]
    assert first_items([1, 2, 3], 0) == []


def test_first_items_rejects_negative_count() -> None:
    with pytest.raises(ValueError):
        first_items([1, 2, 3], -1)


def test_is_even() -> None:
    assert is_even(2)
    assert is_even(0)
    assert not is_even(3)
