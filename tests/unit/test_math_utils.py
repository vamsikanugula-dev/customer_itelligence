from packages.common.math_utils import calculate_score


def test_calculate_score():
    assert calculate_score(5) == 10
