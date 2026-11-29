"""#780: cost only gates when a cost objective is declared; the accept bar has usable power."""
from __future__ import annotations

import random

from cap_evolve import objectives as ob
from cap_evolve.objectives import TrialRec, decide_reward_gated

COSTO = [{"name": "cost", "direction": "minimize"}]


def _pair(cost_mult, n=30):
    rng = random.Random(4)
    P, C = [], []
    for t in range(n):
        c = rng.uniform(8, 12)
        for k in range(3):
            P.append(TrialRec(str(t), k, 1.0 if t < n // 2 else 0.0, c))
            C.append(TrialRec(str(t), k, 1.0 if t < n * 3 // 4 else 0.0, c * cost_mult))
    return P, C


def test_no_cost_objective_a_higher_matched_cost_does_not_block():
    P, C = _pair(1.30)
    v = decide_reward_gated(P, C)
    assert v.accept and v.evidence["cost_gated"] is False
    # a display-only cost metric is not a cost objective either
    assert decide_reward_gated(P, C, [{"name": "cost", "direction": "min", "role": "display"}]).accept


def test_with_a_cost_objective_a_higher_matched_cost_still_blocks():
    P, C = _pair(1.30)
    v = decide_reward_gated(P, C, COSTO)
    assert v.outcome == "tradeoff" and not v.accept
    v = decide_reward_gated(P, C, [{"name": "c", "source": "cost_usd", "direction": "min", "role": "gate"}])
    assert not v.accept          # a gate-role cost breaches its margin outright


def _rate(gain, nt=90, k=3, seeds=300, **cfg):
    base = random.Random(1)
    p = [base.choice([0.1, 0.5, 0.9]) for _ in range(nt)]
    pc = [min(1.0, x + gain) for x in p]
    acc = 0
    for s in range(seeds):
        rng = random.Random(s)
        P = [TrialRec(str(t), j, float(rng.random() < p[t]), 1.0) for t in range(nt) for j in range(k)]
        C = [TrialRec(str(t), j, float(rng.random() < pc[t]), 1.0) for t in range(nt) for j in range(k)]
        acc += decide_reward_gated(P, C, cfg=ob.GateCfg(**cfg)).accept
    return acc / seeds


def test_a_true_ten_point_gain_is_accepted_far_more_often_and_a_null_stays_low():
    old = ob.GateCfg(looks=8, k_sup=2.73)          # the old bar: z 2.73
    assert ob.z_accept(ob.GateCfg()) < 2.73
    new_gain, old_gain = _rate(0.10), _rate(0.10, k_sup=2.73)
    assert new_gain >= 0.5 and new_gain >= old_gain + 0.1, (new_gain, old_gain, old)
    assert _rate(0.0) <= 0.05


def test_parent_that_fails_every_task_does_not_crash():
    P = [TrialRec(str(t), k, 0.0, 5.0) for t in range(30) for k in range(3)]
    C = [TrialRec(str(t), k, 1.0 if t < 15 else 0.0, 5.0) for t in range(30) for k in range(3)]
    for objs in (None, COSTO):
        v = decide_reward_gated(P, C, objs)
        assert v.accept, v.reason
    v = decide_reward_gated(P, P, COSTO)             # nothing changed: no accept, no crash
    assert not v.accept


def test_two_tasks_with_identical_tiny_gains_are_not_accepted():
    P = [TrialRec(str(t), k, 0.0, 1.0) for t in range(2) for k in range(3)]
    C = [TrialRec(str(t), k, 0.01, 1.0) for t in range(2) for k in range(3)]
    v = decide_reward_gated(P, C)
    assert not v.accept and v.evidence["reward"]["se"] > 0.1
