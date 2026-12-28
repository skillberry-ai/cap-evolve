"""#781 item 2: a fill probe's ``--topup-to`` must run exactly the planned missing cells.

``evaluate/run.py --topup-to N`` used to set ``n_trials = max(need.values())`` and apply it to
EVERY task that needed topping up, instead of each task's own missing count. A task that needed
only 1 more trial still got however many the neediest task needed, both overspending rollouts
(the real run saw 90 rollouts launched for 46 missing cells) and overshooting the target: a task
that already had ``N-1`` trials ended up with more than ``N``, not exactly ``N``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EVALUATE = REPO / "skills" / "phases" / "evaluate" / "scripts"
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(CORE / "tests"))

from cap_evolve import RunDir, eval_index, harness  # noqa: E402
from cap_evolve.check import load_adapter  # noqa: E402
from cap_evolve.skillcheck import seed_capability_dir  # noqa: E402
from test_round_requires_screen_ladder import _project  # noqa: E402

# Loaded by file path, under its own module name: several skills ship a script named
# ``run.py``, so a plain ``sys.path`` insert + ``import run`` risks picking up whichever one
# another already-imported test module put first on the path.
_spec = importlib.util.spec_from_file_location("evaluate_topup_run", EVALUATE / "run.py")
evaluate_run = importlib.util.module_from_spec(_spec)
sys.path.insert(0, str(EVALUATE))
_spec.loader.exec_module(evaluate_run)


def _setup(tmp_path, n=24):
    project = _project(tmp_path, n=n)
    adapter = load_adapter(project)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="chk")
    harness.ensure_splits(adapter, run_dir, seed=0)
    val = [str(t) for t in run_dir.read_splits().ids("val")]
    cand_dir = seed_capability_dir(tmp_path / "cap", level=12)
    return project, run_dir, adapter, cand_dir, val


def test_topup_runs_exactly_the_missing_trials_per_task(tmp_path):
    project, run_dir, adapter, cand_dir, val = _setup(tmp_path)
    assert len(val) >= 2, "need at least one topped-up and one fresh task to show the bug"
    # Most tasks already have 1 trial; one has none -- they need a DIFFERENT number of
    # trials to reach topup_to=2 (1 more vs 2 more).
    already = val[:-1]
    harness.evaluate_candidate(adapter, cand_dir, run_dir=run_dir, split="val", n_trials=1,
                               ks=(1,), tag=cand_dir.name, ids=already)
    h = eval_index.cap_hash(cand_dir)
    missing_before = eval_index.missing(run_dir, h, val, 2, "val")
    planned_cells = sum(missing_before.values())

    rc = evaluate_run.main(["--run-dir", str(run_dir.root), "--project", str(project),
                            "--candidate", str(cand_dir), "--split", "val",
                            "--n-trials", "2", "--topup-to", "2"])
    assert rc == 0

    counts = eval_index.counts(run_dir, h, "val")
    # trials actually on disk now, minus what was already there before this call
    launched_cells = sum(int(counts[t][1]) for t in val) - len(already)
    assert launched_cells == planned_cells, (
        f"planned {planned_cells} missing cells but launched {launched_cells}: "
        "the executed cells must match the plan, not overspend to the neediest task's count"
    )
    # and no task ends up with MORE than the requested topup_to=2
    assert all(int(counts[t][1]) <= 2 for t in val), counts


def test_topup_tops_every_task_up_to_exactly_the_target(tmp_path):
    """Correctness, not just cost: every task must land at exactly topup_to trials, never more."""
    project, run_dir, adapter, cand_dir, val = _setup(tmp_path)
    already = val[:-1]
    harness.evaluate_candidate(adapter, cand_dir, run_dir=run_dir, split="val", n_trials=1,
                               ks=(1,), tag=cand_dir.name, ids=already)
    rc = evaluate_run.main(["--run-dir", str(run_dir.root), "--project", str(project),
                            "--candidate", str(cand_dir), "--split", "val",
                            "--n-trials", "2", "--topup-to", "2"])
    assert rc == 0
    h = eval_index.cap_hash(cand_dir)
    counts = eval_index.counts(run_dir, h, "val")
    assert all(int(counts[t][1]) == 2 for t in val), counts
