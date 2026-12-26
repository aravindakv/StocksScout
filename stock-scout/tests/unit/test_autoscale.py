from scripts.autoscale import CALM_CHECKS, POLICIES, Decider, desired


def test_formula_and_limits():
    p = POLICIES["screener"]  # 2 to 4 replicas, 60% CPU
    assert desired(p, 2, 90) == 3
    assert desired(p, 2, 64) == 2  # within the tolerance
    assert desired(p, 2, 500) == 4
    assert desired(p, 4, 1) == 2
    assert desired(POLICIES["worker"], 1, 7) == 4


def test_scales_out_at_once_and_in_slowly():
    d = Decider()
    assert d.decide("worker", 1, 6) == 3
    assert [d.decide("worker", 3, 0) for _ in range(CALM_CHECKS)] == [3] * (CALM_CHECKS - 1) + [2]


def test_a_new_peak_restarts_the_calm_period():
    d = Decider()
    for _ in range(CALM_CHECKS - 1):
        d.decide("worker", 3, 0)
    d.decide("worker", 3, 2)
    assert d.decide("worker", 3, 0) == 3
