import pytest

from oida.engine_mps import RepetitionStop, repeating_tail


def test_a_loop_is_found_by_its_period_and_ordinary_text_is_not():
    phrase = [11, 12, 13, 14, 15, 16]  # "a soft hum," as six tokens
    assert repeating_tail([1, 2, 3] + phrase * 8) == 6
    assert repeating_tail([9] * 60) == 1
    # Twice is a chorus, not a loop; a short repeat is a list.
    assert repeating_tail([1, 2] + phrase * 2) is None
    assert repeating_tail(list(range(200))) is None
    assert repeating_tail([5, 6, 5, 6, 5, 6]) is None  # three repeats, but only six tokens
    # A loop must reach the end of the text: one that the model left is not a loop now.
    assert repeating_tail(phrase * 8 + [40, 41, 42, 43, 44, 45, 46, 47]) is None


def test_the_stop_ends_a_looping_pass_and_says_its_period():
    torch = pytest.importorskip("torch")
    stop = RepetitionStop(3, every=8)
    prompt = [1, 2, 3]
    fresh = torch.tensor([prompt + list(range(100, 108))])
    assert not bool(stop(fresh, None)[0]) and stop.period is None
    looping = torch.tensor([prompt + [7, 8, 9, 10] * 12])
    assert bool(stop(looping, None)[0]) and stop.period == 4
    # Between looks it says nothing new.
    later = RepetitionStop(3, every=8)
    assert not bool(later(torch.tensor([prompt + [7, 8, 9, 10] * 12 + [7]]), None)[0])
