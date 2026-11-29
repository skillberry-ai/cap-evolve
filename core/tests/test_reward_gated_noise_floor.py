"""#760: the reward-gated SE floor comes from the data, not a fixed 0.031 constant."""
from __future__ import annotations

import random

from cap_evolve import objectives as ob
from cap_evolve.objectives import TrialRec, decide_reward_gated


def _arm(rewards):
    return [TrialRec(str(t), k, r, 1.0) for t, rs in rewards.items() for k, r in enumerate(rs)]


def test_no_fixed_noise_floor_constant():
    assert not hasattr(ob, "NOISE_FLOOR")
    assert ob.GateCfg().noise_floor is None


def _smallest_accepted(n_tasks, k):
    """Smallest uniform lift (candidate passes `lift` of the tasks the parent fails) that accepts."""
    for pct in range(1, 100):
        lift = pct / 100
        P, C = {}, {}
        for t in range(n_tasks):
            P[t] = [1.0 if (t % 2 == 0) else 0.0] * k
            # `lift` fraction of the failing tasks flip to pass
            flips = (t % 2 == 1) and (t // 2) < lift * (n_tasks / 2)
            C[t] = [1.0 if (t % 2 == 0 or flips) else 0.0] * k
        if decide_reward_gated(_arm(P), _arm(C)).accept:
            return lift * 0.5
    return None


def test_minimum_accepted_effect_shrinks_with_more_tasks():
    small, big = _smallest_accepted(30, 3), _smallest_accepted(200, 3)
    assert big is not None and big < 0.085          # the old fixed bar
    assert small is None or big < small


def test_null_effect_still_accepts_at_a_low_rate():
    base = random.Random(1)
    p = [base.choice([0.1, 0.5, 0.9]) for _ in range(40)]
    acc = 0
    for seed in range(300):
        rng = random.Random(seed)
        draw = lambda: _arm({t: [float(rng.random() < p[t]) for _ in range(3)] for t in range(40)})
        acc += decide_reward_gated(draw(), draw()).accept
    assert acc / 300 <= 0.05


def test_docstring_does_not_claim_enforced_looks():
    assert "does NOT count looks" in ob.__doc__


def test_identical_tiny_lift_on_few_tasks_is_not_accepted():
    P = _arm({t: [0.85] * 3 for t in range(4)})
    C = _arm({t: [0.87] * 3 for t in range(4)})
    assert not decide_reward_gated(P, C).accept
