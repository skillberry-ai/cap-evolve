"""#757a: finalize (and agent-optimize's crash-recovery complete_finalize) must write
``selection_gap`` (champion's own val - test, with its unpaired SE) into final.json —
report-only, computed only after test is unsealed, and never mixing two candidates.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))


def _run_dir(tmp_path, ts="sg"):
    from cap_evolve import Budget, RunDir
    return RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=1))


def test_selection_gap_known_numbers(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    payload = {
        "test": {"reward": 0.7, "stderr": 0.03,
                 "per_task": [{"task_id": "t1", "reward": 1.0}, {"task_id": "t2", "reward": 0.4}],
                 "n_scored": 2},
        "best": {"val": {"reward": 0.9, "stderr": 0.04,
                         "per_task": [{"task_id": "v1", "reward": 0.8}, {"task_id": "v2", "reward": 1.0}]}},
    }
    gap = harness._champion_selection_gap(run_dir, payload)
    assert gap == {"champion_id": "cand_0001", "best_val": 0.9, "test": 0.7,
                   "value": round(0.9 - 0.7, 6),
                   "se": round((0.04 ** 2 + 0.03 ** 2) ** 0.5, 6)}


def test_selection_gap_uses_the_champions_own_val_not_a_stale_high_water_mark(tmp_path):
    """BLOCKER regression (#757a review): under gate_mode: pareto, a later, lower-val
    candidate B can still become champion (it wins on cost). ``run_dir.spent.best_val`` is
    a run-wide high-water mark (``update_spent`` only ever maxes it up, and ``set_best``
    called without ``val`` leaves it untouched) — it can be A's 0.9 even though B (the real
    champion, val 0.7) is what got sealed on test. selection_gap must use B's own val, read
    from the same place the rest of final.json's "best" bookend comes from
    (``payload["best"]["val"]``), never the stale run-wide counter.
    """
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path, ts="sg-pareto")
    run_dir.set_best("cand_A", val=0.9)       # A accepted first: the run-wide high-water mark
    run_dir.update_spent(best_val=0.9)         # ... and the max-tracked counter agrees
    run_dir.set_best("cand_B")                 # B (val 0.7, cheaper) becomes champion on pareto
    assert run_dir.spent.best_val == 0.9        # the stale/wrong high-water mark, confirmed
    assert run_dir.best_id == "cand_B"

    payload = {
        "test": {"reward": 0.6, "stderr": 0.02,
                 "per_task": [{"task_id": "t1", "reward": 0.6}], "n_scored": 1},
        # B's OWN val bookend, reconstructed from its own rollouts (what finalize/_bookend do).
        "best": {"val": {"reward": 0.7, "stderr": 0.05,
                         "per_task": [{"task_id": "v1", "reward": 0.7}]}},
    }
    gap = harness._champion_selection_gap(run_dir, payload)
    assert gap["champion_id"] == "cand_B"
    assert gap["best_val"] == 0.7, "must be B's own val (0.7), not A's stale high-water mark (0.9)"
    assert gap["value"] == round(0.7 - 0.6, 6)
    assert gap["se"] == round((0.05 ** 2 + 0.02 ** 2) ** 0.5, 6)


def test_selection_gap_null_when_test_missing(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    # No real test eval (n_scored 0) — never report a gap against reward 0.0.
    payload = {"test": {"reward": 0.0, "stderr": 0.0, "per_task": [], "n_scored": 0},
              "best": {"val": {"reward": 0.9, "stderr": 0.0, "per_task": []}}}
    assert harness._champion_selection_gap(run_dir, payload) is None


def test_selection_gap_null_when_champion_has_no_verified_val(tmp_path):
    """e.g. split_mode: pooled skips the val bookend — never guess a champion val."""
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    payload = {"test": {"reward": 0.7, "stderr": 0.03, "per_task": [{"task_id": "t1", "reward": 0.7}],
                       "n_scored": 1},
              "best": {"val": {"status": "skipped: split_mode pooled — train/val contain the hidden confirm stratum"}}}
    assert harness._champion_selection_gap(run_dir, payload) is None


def test_selection_gap_null_se_when_test_per_task_missing(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    payload = {"test": {"reward": 0.7, "stderr": 0.03, "per_task": [], "n_scored": 2},
              "best": {"val": {"reward": 0.9, "stderr": 0.04,
                               "per_task": [{"task_id": "v1", "reward": 0.9}]}}}
    gap = harness._champion_selection_gap(run_dir, payload)
    assert gap["value"] == round(0.9 - 0.7, 6)
    assert gap["se"] is None


def _toy_adapter():
    import importlib.util

    EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
    sys.path.insert(0, str(EXAMPLE))
    spec = importlib.util.spec_from_file_location("toy_calc_adapter", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter(), EXAMPLE


def test_finalize_writes_selection_gap_into_final_json(tmp_path):
    """End-to-end: a real finalize() call carries selection_gap in final.json."""
    from cap_evolve import Budget, RunDir, harness

    adapter, EXAMPLE = _toy_adapter()
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="sgfin", budget=Budget(max_iterations=1))

    harness.ensure_splits(adapter, run_dir, seed=0)
    harness.baseline(adapter, seed, run_dir=run_dir)  # best stays "seed"

    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=run_dir.candidate_dir("seed"),
                               baseline_dir=run_dir.candidate_dir("seed"))

    assert "selection_gap" in payload
    sg = payload["selection_gap"]
    assert sg["champion_id"] == "seed" == run_dir.best_id
    assert sg["best_val"] == payload["best"]["val"]["reward"]
    assert sg["test"] == payload["test"]["reward"]
    assert sg["value"] == round(sg["best_val"] - sg["test"], 6)

    persisted = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
    assert persisted["selection_gap"] == sg


def test_complete_finalize_writes_selection_gap_too(tmp_path):
    """SHOULD-FIX (#757a review): agent-optimize's crash-recovery act.py complete_finalize
    writes final.json directly (bypassing harness.finalize) when a prior finalize attempt
    died after scoring test but before writing the record. It must carry selection_gap too.
    """
    import importlib.util

    AO = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(AO))
    spec = importlib.util.spec_from_file_location("ao_act", AO / "act.py")
    act = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(act)

    from cap_evolve import Budget, RunDir, harness

    adapter, EXAMPLE = _toy_adapter()
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="sgcf", budget=Budget(max_iterations=1))

    harness.ensure_splits(adapter, run_dir, seed=0)
    harness.baseline(adapter, seed, run_dir=run_dir)  # writes seed's val rollouts to disk

    # Simulate the crash point complete_finalize recovers from: test (FINAL / FINAL_seed) is
    # already scored and on disk, but final.json was never written and the seal never burned.
    harness.evaluate_candidate(adapter, run_dir.candidate_dir("seed"), run_dir=run_dir,
                               split="test", tag="FINAL")
    harness.evaluate_candidate(adapter, run_dir.candidate_dir("seed"), run_dir=run_dir,
                               split="test", tag="FINAL_seed")

    class _Ctx:
        def __init__(self, run_dir):
            self.run_dir = run_dir
            self.root = run_dir.root

    payload = act.complete_finalize(_Ctx(run_dir), {"champion": "seed"})

    assert "selection_gap" in payload
    sg = payload["selection_gap"]
    assert sg["champion_id"] == "seed"
    assert sg["best_val"] == payload["best"]["val"]["reward"]
    assert sg["test"] == payload["test"]["reward"]

    persisted = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
    assert persisted["selection_gap"] == sg
