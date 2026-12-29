from tests.live_loop_sample import chunks, clamp


def test_clamp_keeps_values_in_range() -> None:
    assert clamp(5, 0, 10) == 5
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_chunks_splits_evenly() -> None:
    assert chunks([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
