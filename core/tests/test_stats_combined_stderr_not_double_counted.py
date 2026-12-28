"""combined_stderr must not count trial noise twice, and must stay calibrated (issue #765).

Estimand: the mean reward over the task population the split was drawn from. The spread
of the per-task means already holds each task's trial noise, so their SE is the whole SE;
sqrt(sum(se_i^2))/n is only a floor.
"""
import math
import random

from cap_evolve import stats
from cap_evolve.convergence import DEFAULT_CONFIG, _bar


def _old(means, ses):
    n = len(means)
    return math.sqrt(stats.stderr(means) ** 2 + sum(s * s for s in ses) / (n * n))


def _calibration(k, n_tasks=20, reps=2000, seed=1):
    """Mean reported SE / real SD of the split mean, when the tasks are redrawn each rep."""
    rng = random.Random(seed)
    overall, ses = [], []
    for _ in range(reps):
        means, tses = [], []
        for _ in range(n_tasks):
            p = rng.random()
            tr = [1.0 if rng.random() < p else 0.0 for _ in range(k)]
            means.append(stats.mean(tr))
            tses.append(stats.stderr(tr))
        overall.append(stats.mean(means))
        ses.append(stats.combined_stderr(means, tses))
    m = stats.mean(overall)
    emp = math.sqrt(sum((x - m) ** 2 for x in overall) / (reps - 1))
    return stats.mean(ses) / emp


def test_se_is_calibrated_for_the_task_population():
    # The double-counting formula gave ratios of 1.08-1.18; the fixed-task-set SE gave 0.41-0.64.
    for k in (1, 3, 10):
        assert 0.9 < _calibration(k) < 1.1, k


def test_trial_noise_is_not_added_on_top_of_the_spread():
    means, ses = [1.0, 0.75, 0.25], [0.0, 0.25, 0.25]
    got = stats.combined_stderr(means, ses)
    assert got == stats.stderr(means)
    assert got < _old(means, ses)


def test_noisy_tasks_with_equal_means_keep_the_trial_floor():
    # Spread 0 by chance; the trial noise is still real.
    assert stats.combined_stderr([0.5, 0.5], [0.5, 0.5]) == math.sqrt(0.5) / 2


def test_one_flipped_trial_does_not_collapse_the_se():
    means = [1.0, 0.0] * 10
    before = stats.combined_stderr(means, [0.0] * 20)
    after = stats.combined_stderr([2 / 3] + means[1:], [stats.stderr([1, 1, 0])] + [0.0] * 19)
    assert before > 0.1 and abs(after - before) / before < 0.05


def test_never_above_the_old_value_and_never_negative():
    rng = random.Random(3)
    for _ in range(2000):
        n = rng.randint(1, 12)
        means = [rng.random() for _ in range(n)]
        ses = [rng.random() * 0.5 for _ in range(n)]
        got = stats.combined_stderr(means, ses)
        assert 0.0 <= got <= _old(means, ses) + 1e-12


def test_small_inputs():
    assert stats.combined_stderr([], []) == 0.0
    assert stats.combined_stderr([0.5], [0.25]) == 0.25
    assert stats.combined_stderr([1.0], [0.0]) == 0.0


def test_convergence_noise_bar_is_unchanged():
    # convergence used combined_stderr on a flat mean vector, i.e. sqrt(sum(se^2))/n.
    window = [0.02, 0.05, 0.01]
    expected = max(DEFAULT_CONFIG.k_se * max(math.sqrt(0.03 ** 2 + 0.04 ** 2),
                                             math.sqrt(sum(s * s for s in window)) / 3),
                   DEFAULT_CONFIG.improvement_threshold * 1.0)
    assert _bar(0.03, 0.04, window, 1.0, DEFAULT_CONFIG) == expected
