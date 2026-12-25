"""combined_stderr must match the real spread of re-measured means (issue #765)."""
import math
import random

from cap_evolve import stats


def _sim(k, n_tasks=20, reps=1500, seed=1):
    rng = random.Random(seed)
    p = [rng.uniform(0.1, 0.9) for _ in range(n_tasks)]  # fixed tasks
    overall, ses = [], []
    for _ in range(reps):
        means, tses = [], []
        for pi in p:
            tr = [1.0 if rng.random() < pi else 0.0 for _ in range(k)]
            means.append(stats.mean(tr))
            tses.append(stats.stderr(tr))
        overall.append(stats.mean(means))
        ses.append(stats.combined_stderr(means, tses))
    m = stats.mean(overall)
    emp = math.sqrt(sum((x - m) ** 2 for x in overall) / (reps - 1))
    return emp, stats.mean(ses)


def test_se_matches_empirical_sd_and_shrinks_with_trials():
    prev = None
    for k in (3, 5, 10):
        emp, est = _sim(k)
        assert abs(est - emp) / emp < 0.15, (k, est, emp)
        if prev is not None:
            assert est < prev
        prev = est


def test_single_trial_falls_back_to_between_task_se():
    emp, est = _sim(1, reps=600)
    assert abs(est - emp) / emp < 0.25, (est, emp)


def test_between_task_spread_is_not_added_on_top():
    # Tasks differ wildly but each is measured precisely: SE must be tiny.
    assert stats.combined_stderr([0.0, 1.0, 0.0, 1.0], [0.01] * 4) == math.sqrt(4 * 0.01**2) / 4


def test_all_tasks_agreeing_with_themselves_keeps_a_floor():
    means = [1.0] * 10 + [0.0] * 10
    floor = stats.stderr(means)
    assert stats.combined_stderr(means, [0.0] * 20, 2) == floor > 0.1
    assert stats.combined_stderr(means, [0.0] * 20, 3) == floor
    assert stats.combined_stderr(means, [0.0] * 20, [3] * 20) == floor
    # unknown count / one trial keeps the between-task fallback
    assert stats.combined_stderr(means, [0.0] * 20) > 0.1
    assert stats.combined_stderr(means, [0.0] * 20, 1) > 0.1
    # flipping one rollout must raise the SE, not lower it
    m2 = [2 / 3] + means[1:]
    s2 = [stats.stderr([1, 1, 0])] + [0.0] * 19
    assert stats.combined_stderr(m2, s2, 3) > 0.0


def test_one_trial_task_with_no_measured_noise_uses_fallback():
    means = [1.0] * 10 + [0.0] * 10
    assert stats.combined_stderr(means, [0] * 20, [3] * 19 + [1]) != 0


def _sim_mixed(n_single, k=3, n_tasks=20, reps=1500, seed=7):
    rng = random.Random(seed)
    p = [rng.uniform(0.1, 0.9) for _ in range(n_tasks)]
    counts = [1] * n_single + [k] * (n_tasks - n_single)
    overall, ses = [], []
    for _ in range(reps):
        means, tses = [], []
        for pi, c in zip(p, counts):
            tr = [1.0 if rng.random() < pi else 0.0 for _ in range(c)]
            means.append(stats.mean(tr))
            tses.append(stats.stderr(tr))
        overall.append(stats.mean(means))
        ses.append(stats.combined_stderr(means, tses, counts))
    m = stats.mean(overall)
    emp = math.sqrt(sum((x - m) ** 2 for x in overall) / (reps - 1))
    return stats.mean(ses) / emp


def test_mixed_trial_counts_ratio_stays_near_one():
    for n_single in (2, 5, 10, 15):
        ratio = _sim_mixed(n_single)
        assert 0.75 <= ratio <= 1.3, (n_single, ratio)


def test_multi_trial_tasks_agree_and_single_trial_tasks_exist_keeps_floor():
    means = [1.0] * 10 + [0.0] * 10
    got = stats.combined_stderr(means, [0.0] * 20, [3] * 15 + [1] * 5)
    assert got == stats.stderr(means) > 0
