"""#1038 review: ``round.py``'s ``verdict_by_reference`` loop (one ``_gate`` call per control
replicate, re-gating data the round's PRIMARY call already decided with) used to omit a
``purpose``, so it defaulted to "round" and ``counts_as_look("round")`` is ``True`` -- spending
one of the candidate's reward_gated ``looks`` per control replicate on TOP of the primary call's
own look. With the default ``--control-replicates 2`` that is 1 (primary) + 2 (verdict_by_reference)
= 3 looks per round, so a genuinely superior candidate went permanently ``indecisive``/
``inconclusive`` after only 2-3 rounds at the default ``looks=8``.

This drives the REAL ``round.py`` call list (not a hand-typed list of purposes, which is exactly
what let this bug through review once already): ``round.py``'s own ``_main()`` runs unmodified,
and only the two I/O boundaries that do not matter to this bug -- the per-tag evaluate subprocess
and the per-tag gate_check subprocess -- are replaced with in-process stand-ins. The gate
stand-in still runs the REAL ``gate_check.counts_as_look`` and the REAL ``gate.decide``/
``RunDir.count_reward_gated_look``, so whatever ``purpose`` round.py's actual source passes at
each call site is the one that is actually counted (or not) -- and is also asserted on directly
(not just through the downstream accept/indecisive outcome, #1038 review round 2 nit).
"""

from __future__ import annotations

import importlib.util
import json
import random
import shutil
import sys
from pathlib import Path

from test_round_requires_screen_ladder import _project

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"
sys.path.insert(0, str(SCRIPTS))

COSTO = [{"name": "cost", "direction": "minimize"}]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _trials(n_trials: int):
    """A genuinely reward-superior, cheap candidate -- growing with ``n_trials`` so repeated
    attempts are genuinely NEW evidence, not a free re-read (#1038 review finding: a re-read of
    the SAME trials must not consume a look, so a test of the real limit must actually grow)."""
    from cap_evolve.objectives import TrialRec
    rng = random.Random(4)
    P, C = [], []
    for t in range(30):
        c = rng.uniform(8, 12)
        pp = 1.0 if t < 14 else 0.0
        cp = 1.0 if t < 22 else 0.0        # solves 8 more tasks than the parent
        for k in range(max(1, n_trials)):
            P.append(TrialRec(str(t), k, pp, c * (1 + rng.uniform(-0.05, 0.05))))
            C.append(TrialRec(str(t), k, cp, c * 1.02 * (1 + rng.uniform(-0.05, 0.05))))
    return P, C


def test_round_verdict_by_reference_does_not_burn_the_primarys_looks(tmp_path):
    from cap_evolve import RunDir, harness, gate as gate_mod
    from cap_evolve import objectives as ob
    from cap_evolve.skillcheck import SyntheticAdapter, seed_capability_dir

    n = 12
    adapter = SyntheticAdapter(n=n)
    project = _project(tmp_path, n=n, num_trials=1,
                       extra="objectives:\n  - {name: cost, direction: minimize}\n")
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="looks")
    val_ids = [f"t{i}" for i in range(n)]
    harness.ensure_splits(adapter, run_dir, seed=0,
                          split_ids={"train": val_ids, "val": val_ids, "test": val_ids})
    run_dir.snapshot("seed", seed_capability_dir(tmp_path / "parent_cap", level=6))
    run_dir.set_best("seed")

    work = run_dir.root / "work"
    work.mkdir(parents=True, exist_ok=True)
    shutil.copytree(seed_capability_dir(tmp_path / "cand_src", level=6), work / "cand_1")

    gc = _load("_gc_round_verdict_looks", "gate_check.py")
    rnd = _load("_ao_round_verdict_looks", "round.py")

    attempt = {"n": 1}
    calls = []   # (tag, current, purpose) for every real round.py _gate call, this round

    def fake_gate(run_dir_path, tag, k_se, mode, veto, current=None, *, objectives=None,
                  metrics_candidate=None, metrics_current=None, metrics_stderr_candidate=None,
                  metrics_stderr_current=None, constraints=None, purpose="round"):
        """Stands in for round.py's real ``_gate`` (which shells out to gate_check.py, which
        reads real rollout files). Real on both sides of that boundary: round.py's ACTUAL call
        site decides ``purpose`` (this is what is under test), and gate_check's real
        ``counts_as_look`` plus ``gate.decide``'s real counter decide whether it spends a look."""
        calls.append((tag, current, purpose))
        P, C = _trials(attempt["n"])
        cfg = ob.GateCfg(looks=8)
        cid = tag if gc.counts_as_look(purpose) else None
        d = gate_mod.decide(0.0, 0.0, mode=mode, task_records=(P, C), objectives=objectives or COSTO,
                            reward_gated_cfg=cfg, run_dir=run_dir, candidate_id=cid)
        verdict = "indecisive" if d.indecisive else ("accept" if d.accept else "reject")
        return {"candidate": {"tag": tag, "reward": 0.267, "stderr": 0.01, "coverage": 1.0,
                              "coverage_of_frozen_val": 1.0, "missing_from_frozen_val": []},
               "current": {"tag": (current or "seed").split(",")[0], "reward": 0.0, "stderr": 0.0},
               "gate": d.to_dict(), "verdict": verdict, "paired_n": len(P), "footprint": None}

    def fake_evaluate(run_dir_path, project_path, tag, split, n_trials, concurrency,
                      ids=None, trial_offset=0):
        return {"tag": tag, "rc": 0}

    rnd._gate = fake_gate
    rnd._evaluate = fake_evaluate

    primary_verdicts = []
    for round_i in range(1, 4):   # 3 attempts; the bug burns 3 looks/attempt (> looks=8 by #3)
        attempt["n"] = round_i * 2
        # ``run_lock`` is held (flock) by this process's still-open fd from the PRIOR in-process
        # call -- a real re-run is a fresh process, so simulate that by dropping the stale lock.
        (run_dir.root / "locks" / "round_cand_1.lock").unlink(missing_ok=True)
        argv = ["--run-dir", str(run_dir.root), "--project", str(project),
               "--candidates", "cand_1", "--n-trials", "1", "--mode", "reward_gated",
               "--control-replicates", "2", "--skip-screen-ladder",
               "--single-candidate-justification", "fixture: single candidate by design"]
        rc = rnd._main(argv)
        assert rc == 0, f"round {round_i} failed"
        tables = sorted((run_dir.root / "work").glob("round_i*.json"))
        out = json.loads(tables[-1].read_text(encoding="utf-8"))
        row = next(r for r in out["candidates"] if r["tag"] == "cand_1")
        primary_verdicts.append(row["verdict"])

    assert primary_verdicts == ["accept", "accept", "accept"], (
        f"a superior candidate went non-accept within 3 rounds: {primary_verdicts} -- "
        "verdict_by_reference is burning extra looks per round")

    # Direct guard on the purpose itself (#1038 review round 2 nit), not just the downstream
    # outcome: a call re-gating ``cand_1`` against a SINGLE control-replicate tag (not the
    # pooled comma-joined pair, not "seed") is one of the verdict_by_reference loop's calls --
    # it must carry that exact purpose, or a future regression could again go uncaught if it
    # happened to not burn the budget within 3 rounds.
    vbr_calls = [(tag, cur, p) for tag, cur, p in calls
                if tag == "cand_1" and cur and "," not in cur and cur != "seed"]
    assert vbr_calls, "fixture never exercised the verdict_by_reference loop"
    assert all(p == "verdict_by_reference" for _, _, p in vbr_calls), vbr_calls
