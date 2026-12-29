"""Reward-gated multi-objective gate (#711): matched-success cost, cost per success, reward
feasibility, role-tagged plug-in metrics, and the real-run reproduction (cand_1/4/7 NOT accepted
over the seed)."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest

from cap_evolve import gate, objectives as ob
from cap_evolve.objectives import TrialRec, decide_reward_gated
from cap_evolve.pareto_archive import ArchivePoint, ParetoArchive

FIX = Path(__file__).parent / "fixtures" / "run_20261008_val_trials.json"


COSTO = [{"name": "cost", "direction": "minimize"}]   # a declared cost objective


def arm(spec, rng=None, extras=None):
    """spec: {task: [(reward, cost), ...]} -> [TrialRec]."""
    return [TrialRec(str(t), k, r, c, 10, 1.0, dict(extras or {}))
            for t, trs in spec.items() for k, (r, c) in enumerate(trs)]


def jitter(rng, c, rel=0.05):
    return c * (1 + rng.uniform(-rel, rel))


# ---- 1. cheap-failure gaming ----------------------------------------------------------------

def test_cheap_failure_gaming_dies_at_stage_1_and_never_enters_matched_set():
    rng = random.Random(1)
    easy, hard = range(22), range(22, 30)
    P = {t: [(1.0, jitter(rng, 10)) for _ in range(4)] for t in easy}
    P.update({t: [(1.0, jitter(rng, 10))] * 3 + [(0.0, jitter(rng, 17))] for t in hard})
    C = {t: [(1.0, jitter(rng, 10)) for _ in range(4)] for t in easy}
    C.update({t: [(0.0, 0.001)] * 4 for t in hard})       # "cannot help" in 3 messages
    P, C = arm(P), arm(C)
    naive = (sum(t.cost_usd for t in C) / len(C)) / (sum(t.cost_usd for t in P) / len(P)) - 1
    assert naive < -0.2                                    # a naive cost objective calls this a win
    v = decide_reward_gated(P, C)
    assert v.outcome == "reject" and v.evidence["stage"] == "feasibility"
    assert v.evidence["reward"]["d"] == pytest.approx(-0.2, abs=0.01)
    assert not set(v.evidence["cost_matched"]["tasks"]) & {str(t) for t in hard}


# ---- 2. shedding within the reward margin ----------------------------------------------------

def _shedding(d_reward):
    """Candidate solves 8 fewer of the expensive parent-solved tasks, buys it back elsewhere."""
    rng = random.Random(2)
    P = {t: [(1.0, 20.0)] * 3 for t in range(12)}          # expensive solved
    P.update({t: [(1.0, 6.0)] * 3 for t in range(12, 24)})
    P.update({t: [(0.0, 8.0)] * 3 for t in range(24, 30)})
    C = {t: [(0.0, 2.0)] * 3 for t in range(4, 12)}        # shed 8 expensive tasks
    C.update({t: [(1.0, 20.0)] * 3 for t in range(4)})
    C.update({t: [(1.0, 5.0)] * 3 for t in range(12, 24)})
    gain = 8 + d_reward * 30                               # solve this many extra new tasks
    for i, t in enumerate(range(24, 30)):
        C[t] = [(min(1.0, max(0.0, gain - i)), 4.0)] * 3
    return arm(P), arm(C)


def test_shedding_expensive_tasks_is_rejected_by_coverage_even_when_overall_cost_drops():
    P, C = _shedding(0.0)
    assert sum(t.cost_usd for t in C) < 0.6 * sum(t.cost_usd for t in P)   # overall far cheaper
    cfg = ob.GateCfg(noise_floor=0.01)
    v = decide_reward_gated(P, C, cfg=cfg)
    assert v.outcome in {"reject", "indecisive"} and not v.accept
    assert v.evidence["cost_matched"]["coverage"] < 0.7


def test_coverage_rule_rejects_at_stage_2_when_reward_is_feasible():
    P, C = _shedding(0.0)
    v = decide_reward_gated(P, C, cfg=ob.GateCfg(noise_floor=0.01, m=0.5))   # reward trivially feasible
    assert v.outcome == "reject" and v.evidence["stage"] == "ordering"
    assert v.evidence["cost_matched"]["coverage"] < 0.7


# ---- 3. identical bytes x200 -----------------------------------------------------------------

def test_identical_bytes_replicates_are_rarely_accepted():
    base = random.Random(3)
    p_pass = [base.choice([0.1, 0.5, 0.9]) for _ in range(30)]
    cost = [base.uniform(5, 15) for _ in range(30)]
    def draw(rng, n=3):
        return arm({t: [((1.0 if rng.random() < p_pass[t] else 0.0), jitter(rng, cost[t], 0.2))
                        for _ in range(n)] for t in range(30)})
    accepted = tradeoff = 0
    for seed in range(200):
        rng = random.Random(seed)
        v = decide_reward_gated(draw(rng), draw(rng))
        accepted += v.accept
        tradeoff += v.outcome == "tradeoff"
    assert accepted / 200 <= 0.1


# ---- 4. reward superior, matched cost +30% => tradeoff ---------------------------------------

def _superior(cost_mult):
    rng = random.Random(4)
    P, C = {}, {}
    for t in range(30):
        c = rng.uniform(8, 12)
        pp = 1.0 if t < 14 else 0.0
        P[t] = [(pp, jitter(rng, c)) for _ in range(3)]
        cp = 1.0 if t < 22 else 0.0                         # solves 8 more tasks (dR = +0.27)
        C[t] = [(cp, jitter(rng, c * cost_mult)) for _ in range(3)]
    return arm(P), arm(C)


def test_reward_superior_but_matched_cost_up_30pct_is_a_tradeoff_not_champion(tmp_path):
    P, C = _superior(1.30)
    v = decide_reward_gated(P, C, COSTO)
    assert v.outcome == "tradeoff" and not v.accept
    assert v.evidence["tradeoff"] and v.evidence["cost_matched"]["rel"] == pytest.approx(0.30, abs=0.03)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO)
    assert d.tradeoff and not d.accept and not d.indecisive
    # ... and it still gets an archive slot (archive + ownership only)
    arch = ParetoArchive([{"name": "reward", "direction": "maximize"}])
    ok, _ = arch.try_insert("cand", {"reward": 0.6}, {"reward": 0.0}, per_task=ArchivePoint.per_task_of(C))
    assert ok


def test_reward_superior_with_cheap_matched_cost_is_accepted():
    P, C = _superior(1.02)
    assert decide_reward_gated(P, C, COSTO).outcome == "accept"


# ---- 5. non-inferior with a real matched cost win --------------------------------------------

def test_noninferior_and_matched_cost_down_12pct_is_accepted():
    rng = random.Random(5)
    P, C = {}, {}
    for t in range(30):
        c = rng.uniform(8, 12)
        r = 1.0 if t < 27 else 0.0                          # 90% coverage of parent successes after 1 loss
        P[t] = [(r, jitter(rng, c)) for _ in range(3)]
        C[t] = [(r, jitter(rng, c * 0.88)) for _ in range(3)]
    v = decide_reward_gated(arm(P), arm(C), COSTO)
    assert v.outcome == "accept", v.reason
    m = v.evidence["cost_matched"]
    assert m["rel"] == pytest.approx(-0.12, abs=0.02) and m["z"] <= -3 and m["coverage"] >= 0.9


# ---- 6. undetermined --------------------------------------------------------------------------

def test_reward_undetermined_is_indecisive_never_accept():
    # 15 tasks flip 1 -> 0, 14 flip 0 -> 1: dR = -0.033 with a huge SE (cand_7's shape)
    P = arm({t: [((1.0 if t < 15 else 0.0), 10.0)] * 3 for t in range(30)})
    C = arm({t: [((0.0 if t < 15 else (1.0 if t < 29 else 0.0)), 7.0)] * 3 for t in range(30)})
    v = decide_reward_gated(P, C)
    assert v.outcome == "indecisive" and not v.accept
    d = gate.decide(0, 0, mode="reward_gated", task_records=(P, C))
    assert d.indecisive and not d.accept


# ---- 7. partial credit ------------------------------------------------------------------------

def test_partial_credit_trial_counts_in_reward_and_E_but_not_in_matched_set():
    P = arm({"a": [(1.0, 10.0)] * 2, "b": [(0.5, 4.0)] * 2})
    C = arm({"a": [(1.0, 12.0)] * 2, "b": [(0.5, 5.0)] * 2})
    theta = ob.success_theta(ob.GateCfg())
    assert theta == pytest.approx(0.8)
    M = ob.matched_cost(P, C, theta)
    assert M["tasks"] == ["a"]                              # the 0.5 task is excluded from M
    assert ob.paired_reward(P, C, 0.0)["n"] == 2            # ...but counted in R
    E = ob.cost_per_success(P, C)
    assert E["E_p"] == pytest.approx((10 + 4) / (1 + 0.5)) and E["E_c"] == pytest.approx((12 + 5) / 1.5)


# ---- 8. plug-in metrics -----------------------------------------------------------------------

def _feasible_cost_win(extra_p, extra_c):
    rng = random.Random(8)
    P, C = {}, {}
    for t in range(30):
        c = rng.uniform(8, 12)
        P[t] = [(1.0, jitter(rng, c)) for _ in range(3)]
        C[t] = [(1.0, jitter(rng, c * 0.85)) for _ in range(3)]
    p, c = arm(P, extras={"tool_errors": extra_p}), arm(C, extras={"tool_errors": extra_c})
    return p, c


def test_display_metric_never_flips_a_verdict_and_gate_metric_breach_rejects():
    P, C = _feasible_cost_win(0.0, 0.5)                     # tool errors up by 0.5
    base = decide_reward_gated(P, C, COSTO)
    assert base.outcome == "accept"
    spec = {"name": "tool_errors", "source": "metric:tool_errors", "direction": "min"}
    disp = decide_reward_gated(P, C, COSTO + [{**spec, "role": "display"}])
    assert disp.outcome == base.outcome and disp.evidence["displays"]["tool_errors"]["worse"] > 0
    breach = decide_reward_gated(P, C, COSTO + [{**spec, "role": "gate", "margin": 0.02}])
    assert breach.outcome == "reject" and "tool_errors" in breach.reason
    ok = decide_reward_gated(P, C, COSTO + [{**spec, "role": "gate", "margin": 1.0}])
    assert ok.outcome == "accept"


def test_pareto_role_metric_over_its_eps_blocks_an_accept():
    P, C = _feasible_cost_win(1.0, 2.0)                     # +100% on the pareto axis
    spec = {"name": "tool_errors", "source": "metric:tool_errors", "direction": "min", "role": "pareto", "eps": 0.05}
    assert decide_reward_gated(P, C, [spec]).outcome == "reject"


def test_unknown_direction_raises():
    P, C = _feasible_cost_win(0.0, 0.0)
    with pytest.raises(ValueError, match="direction"):
        decide_reward_gated(P, C, [{"name": "x", "role": "gate", "direction": "sideways"}])


# ---- 9. unequal trial counts and the strict-set flag ------------------------------------------

def test_unequal_trial_counts_match_a_manual_computation_and_flag_strict_disagreement():
    # parent: 9 trials/task, candidate: 3 trials/task
    P = arm({"a": [(1.0, 10.0)] * 9, "b": [(1.0, 20.0)] * 6 + [(0.0, 30.0)] * 3, "c": [(1.0, 30.0)] * 9})
    C = arm({"a": [(1.0, 12.0)] * 3, "b": [(1.0, 14.0)] * 3, "c": [(1.0, 33.0)] * 3})
    M = ob.matched_cost(P, C, 1.0)
    # C_i over passing trials: a 10->12, b 20->14, c 30->33 => deltas +2, -6, +3
    assert M["tasks"] == ["a", "b", "c"] and M["n"] == 3
    assert M["d"] == pytest.approx(-1 / 3) and M["mean_p"] == pytest.approx(20.0)
    assert M["rel"] == pytest.approx(-1 / 60)
    sd = math.sqrt(sum((x + 1 / 3) ** 2 for x in (2, -6, 3)) / 2)
    assert M["se"] == pytest.approx(sd / math.sqrt(3))
    # strict set = tasks whose EVERY trial passes in both arms: a and c (b has a parent failure)
    assert M["strict"]["n"] == 2 and M["strict"]["d"] == pytest.approx(2.5)
    assert M["sensitivity_disagree"] is True               # matched says cheaper, strict says dearer


# ---- real run: cand_1 / cand_4 / cand_7 are NOT accepted over the seed -----------------------

@pytest.fixture(scope="module")
def real(tmp_path_factory):
    """Rebuild minimal rollout files from the compact fixture, then read them through load_trials."""
    from cap_evolve import RunDir
    fx = json.loads(FIX.read_text())
    root = tmp_path_factory.mktemp("run")
    class _RD:                                              # load_trials only needs ``.rollouts``
        rollouts = root / "rollouts"
    vdir = _RD.rollouts / "val"
    vdir.mkdir(parents=True)
    for tag, rows in fx.items():
        for task, k, reward, cost, msgs, lat in rows:
            (vdir / f"{task}__{tag}__t{k}.json").write_text(json.dumps({
                "input": task,
                "score": {"task_id": task, "reward": reward,
                          "metrics": [{"name": "num_messages", "value": msgs}]},
                "rollout": {"cost_usd": cost, "trace": [
                    {"timestamp": "2026-10-08T10:00:00"},
                    {"timestamp": f"2026-10-08T10:00:00.{int((lat or 0) * 1000) % 1000:03d}"}]}}))
    seed = ob.load_trials(_RD, ["seed", "ctl_null_i0", "ctl_null_i0r1"])
    return _RD, seed


@pytest.mark.parametrize("tag,rel,z,n,outcome", [
    ("cand_1", 0.170, 4.1, 24, "reject"),
    ("cand_4", 0.143, 3.7, 25, "reject"),
    ("cand_7", 0.151, 2.2, 21, "indecisive"),
])
def test_real_run_candidates_are_not_accepted_over_the_seed(real, tag, rel, z, n, outcome):
    rd, seed = real
    v = decide_reward_gated(seed, ob.load_trials(rd, tag))
    m = v.evidence["cost_matched"]
    assert (m["n"], round(m["rel"], 3), round(m["z"], 1)) == (n, rel, z)
    assert v.outcome == outcome and not v.accept


def test_real_run_cand_7_feasibility_z_is_0_31(real):
    rd, seed = real
    assert decide_reward_gated(seed, ob.load_trials(rd, "cand_7")).evidence["reward"]["z_feasible"] \
        == pytest.approx(0.31, abs=0.01)


def test_real_run_byte_identical_controls_have_no_matched_delta(real):
    rd, _ = real
    a, b = ob.load_trials(rd, "ctl_null_i0"), ob.load_trials(rd, "ctl_null_i0r1")
    m = ob.matched_cost(a, b, 1.0)
    assert abs(m["rel"]) < 0.01 and abs(m["z"]) < 1


# ---- plumbing: gate.decide / ablation / archive ------------------------------------------------

def test_ablation_off_falls_back_to_the_legacy_mode_and_never_enters_reward_gated():
    P, C = _superior(1.30)
    legacy = gate.decide(0.5, 0.6, mode="paired", paired_deltas=[0.1, 0.2, 0.15, 0.1])
    off = gate.decide(0.5, 0.6, mode="reward_gated", cost_gating=False,
                      paired_deltas=[0.1, 0.2, 0.15, 0.1], task_records=(P, C))
    assert off.to_dict() == legacy.to_dict() and off.evidence is None
    with pytest.raises(gate.ParetoObjectiveError):         # on without records: refuses, no aggregate gating
        gate.decide(0.5, 0.6, mode="reward_gated")


def _superior_n(cost_mult, n_trials):
    """Like ``_superior``, but with ``n_trials`` per task instead of a fixed 3 -- so repeated
    calls with a GROWING ``n_trials`` are genuinely new evidence (distinct (task, trial) sets),
    the only case the ``looks`` limit is meant to bound (#1038 review: a caller re-gating the
    SAME trials again is a free re-read, not a new look -- see
    ``test_a_re_read_of_the_same_evidence_is_free_and_does_not_count_as_a_look``)."""
    rng = random.Random(4)
    P, C = {}, {}
    for t in range(30):
        c = rng.uniform(8, 12)
        pp = 1.0 if t < 14 else 0.0
        cp = 1.0 if t < 22 else 0.0                         # solves 8 more tasks (dR = +0.27)
        P[t] = [(pp, jitter(rng, c)) for _ in range(n_trials)]
        C[t] = [(cp, jitter(rng, c * cost_mult)) for _ in range(n_trials)]
    return arm(P), arm(C)


def test_a_candidate_re_evaluated_past_looks_is_refused_as_indecisive(tmp_path):
    """#1038: nothing enforced ``looks`` in production -- a caller that re-ran one candidate more
    than ``looks`` times voided the false-accept bound. ``gate.decide`` now keeps a per-candidate
    re-evaluation counter (persisted on ``run_dir`` so it survives across separate ``gate_check.py``
    subprocess calls) and returns ``indecisive`` once a candidate's GENUINELY NEW re-evaluations
    (growing trials, #1038 review) pass ``looks``."""
    from cap_evolve import RunDir
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks")
    cfg = ob.GateCfg(looks=2)
    for n in (1, 2):
        P, C = _superior_n(1.02, n)
        d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                         reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_x")
        assert d.accept and not d.indecisive
    for n in (3, 4, 5):       # the 3rd+ GENUINELY NEW re-evaluation exceeds looks=2
        P, C = _superior_n(1.02, n)
        d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                         reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_x")
        assert d.indecisive and not d.accept
        # the refusal keeps the REAL measured delta, not a fabricated 0.0 (#1038 review finding 3)
        assert d.delta == pytest.approx(0.2667, abs=0.01), d.delta
        assert d.evidence["looks_exhausted"] and d.evidence["looks"] > d.evidence["looks_max"]
    # a different candidate gets its own budget
    P, C = _superior_n(1.02, 1)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_y")
    assert d.accept and not d.indecisive


def test_a_re_read_of_the_same_evidence_is_free_and_does_not_count_as_a_look(tmp_path):
    """#1038 review finding 4 (``rundir.py:481``): re-gating the SAME trials again (a promote
    retried after a refused commit; a reused control replicate gated every round against an
    unchanged best) is the SAME statistic -- it cannot raise the false-accept rate, so it must
    not spend a look. Without this, the budget could run out with no new evidence at all."""
    from cap_evolve import RunDir
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks_reread")
    cfg = ob.GateCfg(looks=2)
    P, C = _superior_n(1.02, 1)
    for _ in range(5):          # re-read the SAME (P, C) five times -- one real look, not five
        d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                         reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_z")
        assert d.accept and not d.indecisive, d.reason
    # growing the evidence now spends the SECOND (and last) real look
    P2, C2 = _superior_n(1.02, 2)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P2, C2), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_z")
    assert d.accept and not d.indecisive
    # a third GENUINELY NEW look exceeds looks=2
    P3, C3 = _superior_n(1.02, 3)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P3, C3), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_z")
    assert d.indecisive and not d.accept


def test_a_rerun_with_the_same_trial_ids_but_new_values_counts_as_a_new_look(tmp_path):
    """#1038 review (round 2, blocking finding 1): the evidence fingerprint must change whenever
    the evidence changes -- VALUES, not just ids. Fingerprinting only ``(task, k)`` let a
    candidate re-run with the SAME trial ids but different rewards/costs through for free, even
    though that is a genuinely new measurement."""
    from cap_evolve import RunDir
    from cap_evolve.objectives import TrialRec
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks_values")
    cfg = ob.GateCfg(looks=1)

    def _trials(cand_rate):
        P = [TrialRec(str(t), 0, 1.0 if t < 14 else 0.0, 10.0) for t in range(30)]
        C = [TrialRec(str(t), 0, cand_rate if t < 22 else 0.0, 10.2) for t in range(30)]
        return P, C

    P, C = _trials(1.0)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_v")
    assert not (d.evidence or {}).get("looks_exhausted")   # look 1 of 1: not yet over budget
    # SAME trial ids, DIFFERENT reward values: new evidence, must be counted as look 2 (> looks=1)
    P2, C2 = _trials(0.8)
    d2 = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P2, C2), objectives=COSTO,
                      reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_v")
    assert d2.evidence["looks_exhausted"] and d2.evidence["looks"] == 2, d2.evidence
    # re-reading THAT same (now-changed) evidence again is still free -- does not advance further
    d3 = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P2, C2), objectives=COSTO,
                      reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_v")
    assert d3.evidence["looks"] == 2, d3.evidence


def test_a_reference_only_regate_counts_as_a_new_look(tmp_path):
    """#1038 review ("Also" point): the hypothesis under test is CANDIDATE vs REFERENCE, so new
    evidence on the reference side (a control replicate topped up with more trials, the stored
    best re-measured) is a new interim look at the SAME hypothesis -- it must count even when the
    candidate's own trials never changed. A look is a new analysis TIME, not a candidate-only
    sample size (group-sequential testing, Jennison & Turnbull)."""
    from cap_evolve import RunDir
    from cap_evolve.objectives import TrialRec
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks_ref")
    cfg = ob.GateCfg(looks=1)
    C = [TrialRec(str(t), 0, 1.0 if t < 22 else 0.0, 10.0) for t in range(30)]   # candidate: fixed
    P1 = [TrialRec(str(t), 0, 1.0 if t < 14 else 0.0, 10.0) for t in range(30)]  # reference: 1 trial
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P1, C), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_r")
    assert not (d.evidence or {}).get("looks_exhausted")
    # the REFERENCE grows a trial on every task; the CANDIDATE's trials are untouched
    P2 = P1 + [TrialRec(str(t), 1, 1.0 if t < 14 else 0.0, 10.0) for t in range(30)]
    d2 = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P2, C), objectives=COSTO,
                      reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="cand_r")
    assert d2.evidence["looks_exhausted"] and d2.evidence["looks"] == 2, d2.evidence


def _load_gate_check():
    import importlib.util
    import sys
    scripts = Path(__file__).resolve().parents[2] / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(scripts))
    s = importlib.util.spec_from_file_location("_gc_looks", scripts / "gate_check.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def test_counts_as_look_only_for_the_deciding_purpose():
    """#1038 review: round.py's primary gate (``--advisory`` unset, or "round") decides the
    round table's verdict and must count; its own ``control_relative`` duplicate, the
    ``raw_vs_parent`` secondary diagnostic, round.py's ``verdict_by_reference`` per-replicate
    re-gate, and act.py's ``pooled_confirm`` sanity check re-gate data a different call already
    decided with and must NOT."""
    gc = _load_gate_check()
    assert gc.counts_as_look(None) and gc.counts_as_look("round")
    for purpose in ("control_relative", "raw_vs_parent", "verdict_by_reference", "pooled_confirm"):
        assert not gc.counts_as_look(purpose), purpose


def test_look_key_suffix_is_independent_of_advisory(tmp_path):
    """#1038 review (round 2, blocking): a call that DOES decide something (act.py finalize's
    fresh-trial confirm) must not be marked ``--advisory`` just to give it its own look budget --
    that would make its gate_check event look like a non-deciding side check to
    commit.py/the event log, hiding the one record that actually decided whether test was
    sealed. ``--look-key-suffix`` is a separate flag: it changes the look counter's key without
    touching ``advisory`` at all."""
    gc = _load_gate_check()
    args = gc.build_parser().parse_args(
        ["--run-dir", str(tmp_path), "--candidate", "champ",
         "--look-key-suffix", "@confirm_fresh"])
    assert args.look_key_suffix == "@confirm_fresh"
    assert args.advisory is None
    # counts_as_look only ever looks at --advisory: a --look-key-suffix call still counts
    assert gc.counts_as_look(args.advisory)


def test_a_rounds_duplicate_and_diagnostic_re_gates_do_not_burn_the_primarys_looks(tmp_path):
    """#1038 review (pre-review probe, and review finding 1): round.py gates one candidate tag
    up to 5 times per round -- the primary verdict (``--advisory`` unset), the redundant
    ``control_relative`` duplicate, the ``raw_vs_parent`` secondary diagnostic, and TWO
    ``verdict_by_reference`` per-control-replicate re-gates (the default ``--control-replicates
    2``) -- all under the SAME ``candidate_id``. Only the primary call may spend a look: a
    candidate re-gated this way must still read a real verdict after 8 rounds of GENUINELY
    GROWING evidence. (``core/tests/test_round_verdict_by_reference_looks.py`` drives round.py's
    own real call list end to end; this unit test is the fast, hand-built cross-check of every
    purpose it is supposed to use.)"""
    from cap_evolve import RunDir
    gc = _load_gate_check()
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks_round")
    cfg = ob.GateCfg(looks=8)
    primary_verdicts = []
    for round_n in range(1, 9):
        P, C = _superior_n(1.02, round_n)   # grows every round: genuinely new evidence
        for purpose in ("round", "control_relative", "raw_vs_parent",
                        "verdict_by_reference", "verdict_by_reference"):
            cid = "cand_x" if gc.counts_as_look(purpose) else None
            d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                             reward_gated_cfg=cfg, run_dir=run_dir, candidate_id=cid)
            if purpose == "round":
                primary_verdicts.append(d)
    assert all(d.accept and not d.indecisive for d in primary_verdicts), primary_verdicts


def test_finalize_confirm_on_fresh_trials_gets_its_own_look_budget(tmp_path):
    """#1038 review finding 2 (``act.py:1013``): the finalize confirm judges the champion vs the
    seed on FRESH trials only (#759) -- a new, independent hypothesis test, not a continuation of
    the selection-era looks that promoted it. Keyed on ``candidate_id`` alone, a champion that
    needed its whole budget to be promoted could never be confirmed. ``act.py`` now passes
    ``look_key_suffix="@confirm_fresh"`` (NOT ``advisory``, round 2 blocking finding: the confirm
    DOES decide whether test is sealed, so it must stay a real gate_check event) so
    ``gate_check.py`` appends that suffix to the candidate id for the look counter -- the
    confirm's budget is independent of promote's, but it still DOES decide something, so its own
    budget still runs out past ``looks`` (the right refusal), it is just never blocked by someone
    ELSE's budget (the right pass)."""
    from cap_evolve import RunDir
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks_confirm")
    cfg = ob.GateCfg(looks=2)
    # exhaust the champion's SELECTION-era budget (promote, keyed on the bare candidate id)
    for n in (1, 2, 3):
        P, C = _superior_n(1.02, n)
        d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(P, C), objectives=COSTO,
                         reward_gated_cfg=cfg, run_dir=run_dir, candidate_id="champ")
    assert d.indecisive, "fixture is wrong: champ's selection budget must be exhausted"
    # the right PASS: the fresh-only confirm, keyed exactly as act.py's "@confirm_fresh" +
    # gate_check.py's --look-key-suffix would produce, is not blocked by the selection-era
    # budget it had nothing to do with
    confirm_key = "champ@confirm_fresh"
    Pf, Cf = _superior_n(1.02, 1)
    d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(Pf, Cf), objectives=COSTO,
                     reward_gated_cfg=cfg, run_dir=run_dir, candidate_id=confirm_key)
    assert d.accept and not d.indecisive, d.reason
    # the right REFUSAL: the confirm's OWN budget still enforces `looks` -- it is a separate
    # budget, not an unlimited exemption
    for n in (2, 3):
        Pf, Cf = _superior_n(1.02, n)
        d = gate.decide(0.0, 0.0, mode="reward_gated", task_records=(Pf, Cf), objectives=COSTO,
                         reward_gated_cfg=cfg, run_dir=run_dir, candidate_id=confirm_key)
    assert d.indecisive and not d.accept


def test_legacy_decision_dict_is_unchanged():
    d = gate.decide(0.5, 0.6, mode="paired", paired_deltas=[0.1, 0.2, 0.15]).to_dict()
    assert "evidence" not in d and "tradeoff" not in d


def test_cost_gating_switch_reads_the_spec():
    assert ob.cost_gating_enabled({}) and ob.cost_gating_enabled({"optimizer": {"ablation": {}}})
    assert not ob.cost_gating_enabled({"optimizer": {"ablation": {"cost_gating": False}}})


def test_archive_per_task_survives_save_load_and_supports_pairwise_matched_comparison(tmp_path):
    P, C = _superior(1.30)
    arch = ParetoArchive([{"name": "reward", "direction": "maximize"}])
    arch.points.append(ArchivePoint("parent", {"reward": 0.47}, {"reward": 0.0}, 0, ArchivePoint.per_task_of(P)))
    arch.points.append(ArchivePoint("cand", {"reward": 0.73}, {"reward": 0.0}, 1, ArchivePoint.per_task_of(C)))
    path = tmp_path / "pareto_archive.json"
    arch.save(path)
    back = ParetoArchive.load_or_create(path, arch.objectives)
    parent, cand = back.points
    m = cand.matched_vs(parent)
    assert m["rel"] == pytest.approx(0.30, abs=0.03) and m["n"] == 14
    assert "per_task" not in ArchivePoint("x", {"reward": 1}).to_dict()   # legacy serialisation unchanged


# ---- review fixes (#724): sequential validity, gaming, missing cost, shedding -----------------

def _pool():
    import collections
    fx = json.loads(FIX.read_text())
    pool = collections.defaultdict(list)
    for tag in ("ctl_null_i0", "ctl_null_i0r1"):       # byte-identical replicates = a true null
        for r in fx[tag]:
            pool[str(r[0])].append(r)
    return pool


def _bootstrap_looks(adv=None, n=300, kmax=8, seed=1, cfg=None):
    """Fraction of simulations that EVER accept when the rule is applied at every k=2..kmax.
    adv = (p_fail, pass_cost_mult, fail_cost_mult): an adversary failing solved trials expensively."""
    looks = (cfg or ob.GateCfg()).looks
    assert kmax - 1 <= looks, (f"{kmax - 1} checkpoints (k=2..{kmax}) exceed cfg.looks={looks}: the "
                               "false-accept bound only holds for at most `looks` re-runs")
    pool, rng = _pool(), random.Random(seed)
    tasks = sorted(pool)
    ever = 0
    for _ in range(n):
        P, C, hit = [], [], False
        for k in range(1, kmax + 1):
            for t in tasks:
                a, b = rng.choice(pool[t]), rng.choice(pool[t])
                P.append(TrialRec(t, k, a[2], a[3], a[4], 1.0))
                if adv and b[2] >= 0.8 and rng.random() < adv[0]:
                    C.append(TrialRec(t, k, 0.0, b[3] * adv[2], b[4], 1.0))
                else:
                    C.append(TrialRec(t, k, b[2], b[3] * (adv[1] if adv and b[2] >= 0.8 else 1.0), b[4], 1.0))
            if k >= 2 and not hit and decide_reward_gated(P, C, COSTO, cfg).accept:
                hit = True
        ever += hit
    return ever / n


def test_cumulative_false_accept_over_every_checkpoint_on_null_pairs_is_at_most_5pct():
    assert _bootstrap_looks() <= 0.05          # reviewer measured 19.8% before alpha-spending


def test_a_caller_that_exceeds_looks_is_caught():
    # the default looks must cover every checkpoint the test applies; fewer looks must trip the guard
    assert ob.GateCfg().looks >= 7
    with pytest.raises(AssertionError, match="exceed cfg.looks"):
        _bootstrap_looks(n=1, cfg=ob.GateCfg(looks=4))


def test_expensive_failure_gaming_is_not_accepted_across_checkpoints():
    # 6% of solved trials fail at 10x cost, the other passes get 25% cheaper (true E ~ +30%)
    assert _bootstrap_looks(adv=(0.06, 0.75, 10), n=200, seed=2) <= 0.05


def test_missing_cost_is_indecisive_not_free():
    rng = random.Random(7)
    P = arm({t: [(1.0, rng.uniform(8, 12)) for _ in range(3)] for t in range(30)})
    C = [TrialRec(t.task, t.k, t.reward, None) for t in P]
    v = decide_reward_gated(P, C, COSTO)
    assert v.outcome == "indecisive" and "cost unmeasured" in v.reason and not v.accept


def test_load_trials_keeps_missing_cost_as_none_and_errored_as_failure(tmp_path):
    class RD:
        rollouts = tmp_path / "rollouts"
    (RD.rollouts / "val").mkdir(parents=True)
    (RD.rollouts / "val" / "a__t1__t0.json").write_text(json.dumps(
        {"score": {"task_id": "a", "reward": 1.0}, "rollout": {}}))
    (RD.rollouts / "val" / "a__t1__t1.json").write_text(json.dumps(
        {"score": {"task_id": "a", "reward": 1.0}, "rollout": {"error": "boom", "cost_usd": 0.5}}))
    ts = ob.load_trials(RD, "t1")
    assert [t.cost_usd for t in ts] == [None, 0.5] and [t.reward for t in ts] == [1.0, 0.0]


def test_candidate_that_drops_its_hardest_tasks_pays_in_reward():
    P = arm({t: [(1.0, 10.0)] * 3 for t in range(30)})
    C = arm({t: [(1.0, 8.0)] * 3 for t in range(20)})          # 10 tasks never measured
    assert ob.paired_reward(P, C)["d"] == pytest.approx(-10 / 30)
    assert decide_reward_gated(P, C).outcome == "reject"


def test_theta_does_not_depend_on_the_pair():
    assert ob.success_theta(ob.GateCfg()) == pytest.approx(0.8)
    assert ob.success_theta(ob.GateCfg(max_reward=5)) == pytest.approx(4.0)


def test_cost_gating_env_overrides_spec(monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_COST_GATING", "off")
    assert not ob.cost_gating_enabled({})
    monkeypatch.setenv("CAPEVOLVE_COST_GATING", "1")
    assert ob.cost_gating_enabled({"optimizer": {"ablation": {"cost_gating": False}}})
