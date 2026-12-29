"""#757a: finalize must write ``selection_gap`` (best_val - test, with its unpaired SE)
into final.json — report-only, computed only after test is unsealed.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))


def _run_dir(tmp_path):
    from cap_evolve import Budget, RunDir
    return RunDir.create(tmp_path / ".capevolve", ts="sg", budget=Budget(max_iterations=1))


def test_selection_gap_known_numbers(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)  # champion's val reward used for selection

    payload = {
        "test": {"reward": 0.7, "stderr": 0.03,
                 "per_task": [{"task_id": "t1", "reward": 1.0}, {"task_id": "t2", "reward": 0.4}],
                 "n_scored": 2},
        "best": {"val": {"reward": 0.9, "stderr": 0.04,
                         "per_task": [{"task_id": "v1", "reward": 0.8}, {"task_id": "v2", "reward": 1.0}]}},
    }
    gap = harness._champion_selection_gap(run_dir, payload)
    assert gap == {"best_val": 0.9, "test": 0.7, "value": round(0.9 - 0.7, 6),
                   "se": round((0.04 ** 2 + 0.03 ** 2) ** 0.5, 6)}


def test_selection_gap_null_when_test_missing(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    # No real test eval (n_scored 0) — never report a gap against reward 0.0.
    payload = {"test": {"reward": 0.0, "stderr": 0.0, "per_task": [], "n_scored": 0},
              "best": {"val": {"reward": 0.9, "stderr": 0.0, "per_task": []}}}
    assert harness._champion_selection_gap(run_dir, payload) is None


def test_selection_gap_null_se_when_per_task_missing(tmp_path):
    from cap_evolve import harness

    run_dir = _run_dir(tmp_path)
    run_dir.set_best("cand_0001", val=0.9)

    payload = {"test": {"reward": 0.7, "stderr": 0.03, "per_task": [], "n_scored": 2},
              "best": {"val": {"status": "skipped: split_mode pooled"}}}
    gap = harness._champion_selection_gap(run_dir, payload)
    assert gap["value"] == round(0.9 - 0.7, 6)
    assert gap["se"] is None


def test_finalize_writes_selection_gap_into_final_json(tmp_path):
    """End-to-end: a real finalize() call carries selection_gap in final.json."""
    import importlib.util

    EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
    sys.path.insert(0, str(EXAMPLE))
    spec = importlib.util.spec_from_file_location("toy_calc_adapter", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    adapter = toy.Adapter()

    from cap_evolve import Budget, RunDir, harness

    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="sgfin", budget=Budget(max_iterations=1))

    harness.ensure_splits(adapter, run_dir, seed=0)
    harness.baseline(adapter, seed, run_dir=run_dir)  # best stays "seed"

    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=run_dir.candidate_dir("seed"),
                               baseline_dir=run_dir.candidate_dir("seed"))

    assert "selection_gap" in payload
    sg = payload["selection_gap"]
    assert sg["best_val"] == run_dir.spent.best_val
    assert sg["test"] == payload["test"]["reward"]
    assert sg["value"] == round(sg["best_val"] - sg["test"], 6)

    persisted = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
    assert persisted["selection_gap"] == sg
