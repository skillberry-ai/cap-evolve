"""#780: cost only gates when a cost objective is declared; the accept bar has usable power."""
from __future__ import annotations

import random

import pytest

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


def test_a_true_ten_point_gain_is_accepted_often_enough():
    assert ob.z_accept(ob.GateCfg()) < 2.73
    new_gain, old_gain = _rate(0.10), _rate(0.10, k_sup=2.73)
    assert new_gain >= 0.5 and new_gain >= old_gain, (new_gain, old_gain)


def test_a_null_stays_low_at_the_maximum_number_of_looks():
    """The rule applied at every re-run a caller can do (trials/task 2..looks+1), byte-null pairs."""
    cfg = ob.GateCfg()
    nt, seeds = 30, 400
    base = random.Random(1)
    p = [base.choice([0.1, 0.5, 0.9]) for _ in range(nt)]
    ever = 0
    for s in range(seeds):
        rng = random.Random(s)
        P, C, hit = [], [], False
        for k in range(cfg.looks + 1):
            P += [TrialRec(str(t), k, float(rng.random() < p[t]), 1.0) for t in range(nt)]
            C += [TrialRec(str(t), k, float(rng.random() < p[t]), 1.0) for t in range(nt)]
            if k >= 1 and not hit and decide_reward_gated(P, C, COSTO, cfg).accept:
                hit = True
        ever += hit
    # 5% budget; 400 sims give a binomial SD of ~1.1 points, so allow a margin rather than a coin flip
    assert ever / seeds <= 0.07, ever / seeds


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


def _gate_check():
    import importlib.util
    import sys
    from pathlib import Path
    scripts = Path(__file__).resolve().parents[2] / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(scripts))
    s = importlib.util.spec_from_file_location("_gc_cost_declared", scripts / "gate_check.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def test_gate_check_reward_gated_falls_back_to_the_specs_cost_objective():
    gc = _gate_check()
    spec = {"objectives": COSTO}
    objs = gc.effective_objectives(None, spec)           # no --objectives given
    assert objs == COSTO and ob.has_cost_objective(objs)
    P, C = _pair(1.30)
    assert not decide_reward_gated(P, C, objs).accept     # a +30% cost is not silently accepted
    assert gc.effective_objectives([{"name": "x"}], spec) == [{"name": "x"}]   # the flag wins
    assert gc.effective_objectives(None, {}) is None


def test_has_cost_objective_accepts_only_cost_or_cost_usd_names():
    assert ob.has_cost_objective([{"name": "cost"}]) and ob.has_cost_objective([{"name": "cost_usd"}])
    assert not ob.has_cost_objective([{"name": "dollars"}, {"name": "price"}])
    assert ob.has_cost_objective([{"name": "dollars", "source": "cost_usd"}])


def test_thirty_tasks_with_identical_tiny_gains_are_not_accepted():
    P = [TrialRec(str(t), k, 0.0, 1.0) for t in range(30) for k in range(3)]
    C = [TrialRec(str(t), k, 0.01, 1.0) for t in range(30) for k in range(3)]
    assert not decide_reward_gated(P, C).accept


def test_accept_bar_counts_the_accept_branches_that_are_on():
    # union bound over looks x branches: the cumulative false-accept budget stays alpha_accept
    cfg = ob.GateCfg()
    assert ob.z_accept(cfg, 1) == pytest.approx(2.4977, abs=1e-3)
    assert ob.z_accept(cfg, 2) == pytest.approx(2.7344, abs=1e-3)
    # z between the two bars: accepted without a cost objective, not with one
    n, d = 400, 0.065   # one trial per task: se_sup = 1 / (2 sqrt(n)) = 0.025, so z = 2.6
    P = [TrialRec(f"t{i}", 0, 0.0 if i % 2 else 1.0, 1.0) for i in range(n)]
    flip = set(range(1, n, 2)[: int(d * n)])
    C = [TrialRec(f"t{i}", 0, 1.0 if i in flip or i % 2 == 0 else 0.0, 1.0) for i in range(n)]
    z = ob.paired_reward(P, C)["d"] / ob.paired_reward(P, C)["se_sup"]
    assert 2.50 < z < 2.73, z
    assert decide_reward_gated(P, C).accept
    assert not decide_reward_gated(P, C, [{"name": "cost"}]).accept


def test_unsolved_parent_accept_says_cost_was_not_compared():
    # review round 4: with a cost objective and a parent that solves nothing, the accept must not
    # quote a matched cost over zero shared successes
    P = [TrialRec(str(t), k, 0.0, 1.0) for t in range(10) for k in range(3)]
    C = [TrialRec(str(t), k, 1.0 if t < 8 else 0.0, 100.0) for t in range(10) for k in range(3)]
    v = decide_reward_gated(P, C, [{"name": "cost", "direction": "minimize"}])
    assert v.accept and "not compared" in v.reason and "matched cost +0.0%" not in v.reason
