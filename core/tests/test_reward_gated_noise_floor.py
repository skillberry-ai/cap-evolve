"""#760: the reward-gated SE floor comes from the data, not a fixed 0.031 constant."""
from __future__ import annotations

import random

from cap_evolve import gate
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
    assert small is not None and big < small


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


import pytest


@pytest.mark.parametrize("n", [4, 10, 30, 100, 300])
def test_constant_small_lift_with_one_trial_is_never_accepted(n):
    """Review round 1: with one trial per task and the same delta on every task, no noise is observable. The
    gate must not read that as perfect precision (the old 0.031 floor blocked a +0.02 lift at every n)."""
    P = _arm({t: [0.80] for t in range(n)})
    C = _arm({t: [0.82] for t in range(n)})
    assert not decide_reward_gated(P, C).accept


def test_constant_large_lift_with_one_trial_is_still_accepted():
    P = _arm({t: [0.2] for t in range(30)})
    C = _arm({t: [0.7] for t in range(30)})
    assert decide_reward_gated(P, C).accept


def test_floor_uses_measured_trial_noise_when_there_is_some():
    """Real within-task variation: the floor is that noise (not the no-evidence worst case)."""
    from cap_evolve.objectives import paired_reward
    P = _arm({t: [1.0, 0.0, 1.0] for t in range(20)})
    C = _arm({t: [1.0, 1.0, 1.0] for t in range(20)})
    R = paired_reward(P, C)
    assert R["se"] == pytest.approx(ob._within_se(P, C, sorted({r.task for r in P})))
    assert R["se"] > 0.0


def test_no_observable_noise_assumes_the_worst_case_single_trial_sd():
    from cap_evolve.objectives import paired_reward
    n = 25
    R = paired_reward(_arm({t: [0.8] for t in range(n)}), _arm({t: [0.82] for t in range(n)}))
    assert R["se_sup"] == pytest.approx(1.0 / (2 * n ** 0.5))   # scale = reward range (max_reward 1.0)
    assert R["se"] < R["se_sup"]         # the "no worse than the parent" test keeps the small floor


def _k1_near_constant(n):
    P = {t: [0.80] for t in range(n)}
    C = {t: [0.81 if t % 2 else 0.83] for t in range(n)}
    return _arm(P), _arm(C)


def test_near_constant_lift_at_one_trial_is_never_accepted():
    for n in (10, 30, 100):
        P, C = _k1_near_constant(n)
        assert not decide_reward_gated(P, C).accept, n


def test_large_lift_at_one_trial_is_still_accepted():
    P = _arm({t: [0.2 + 0.01 * (t % 3)] for t in range(30)})
    C = _arm({t: [0.7 + 0.01 * (t % 4)] for t in range(30)})
    assert decide_reward_gated(P, C).accept


def test_k1_identical_results_still_pass_no_worse_test():
    P = _arm({t: [0.8] for t in range(30)})
    r = ob.paired_reward(P, P)
    assert r["d"] == 0.0 and r["se"] < r["se_sup"]


def test_gate_resolvable_effect_size_uses_se_sup_not_se():
    """#1085: the gate decides reward superiority on d / se_sup (worst-case, no trial noise
    observable), so the resolvable effect size it reports must come from se_sup too — not se,
    which is far smaller here and would understate what the gate can actually resolve."""
    n = 30
    P = _arm({t: [0.0] for t in range(n)})
    C = _arm({t: [0.5] for t in range(n)})   # constant lift, one trial per task: se << se_sup
    r = ob.paired_reward(P, C)
    assert r["se"] < r["se_sup"] / 10   # sanity: se really is far smaller than se_sup here
    d = gate.decide(0.0, 0.5, mode="reward_gated", task_records=(P, C))
    assert d.resolvable_effect_size == pytest.approx(round(2 * r["se_sup"], 6))
