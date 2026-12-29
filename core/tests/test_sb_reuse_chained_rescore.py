"""Chained SB_REUSE_LATEST_BASELINE: run B reuses A's copy, B is kept as the latest slot, run C
reuses B. Issue #784 finding 1 (reviewer round 1 on PR #1128): stripping ``per_task`` out of the
reuse copy's ``final.json`` (to close the sealed-test leak) also strips it from B's OWN
``final.json`` once B finalizes on the reused seed test — so when C later reuses B, `rescore_run.py`
has neither test rollouts (B never ran any; it reused A's seed test result) nor a stored
``per_task`` to re-score from, and raises ``SystemExit``.

Must fail (C's reuse exits non-zero) on 59774627cbf1 and pass with reuse_baseline_cleanup wired
in run_suite.sh + harness.reuse_baseline keeping full per-task detail under private_dir.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUN_SUITE = REPO / "ci" / "benchmarks" / "lib" / "run_suite.sh"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
sys.path.insert(0, str(REPO / "core"))
sys.path.insert(0, str(EXAMPLE))


def _reuse_block() -> str:
    src = RUN_SUITE.read_text(encoding="utf-8")
    start = src.index("# REUSE THE LATEST RUN'S SEED")
    end = src.index('cat > "$PROJ/capevolve.yaml"', start)
    return src[start:end]


def _adapter():
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_chained", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter()


def _reuse(tmp_path: Path, run_root: Path, name: str, splits) -> tuple[subprocess.CompletedProcess, Path]:
    """Run the real run_suite.sh reuse block against ``run_root`` as the kept slot."""
    work, slot = tmp_path / f"work_{name}", tmp_path / f"slot_{name}"
    shutil.copytree(run_root, slot / "run_suite")
    (slot / "latest.json").write_text(json.dumps({
        "tier": "smoke", "run_id": name, "run_url": "", "empty_seed": "0"}), encoding="utf-8")
    proj = work / ".capevolve" / "project"
    (proj / "inputs").mkdir(parents=True)
    (proj / "inputs" / "split_ids.json").write_text(json.dumps({
        "train": list(splits.train), "val": list(splits.val), "test": list(splits.test)}),
        encoding="utf-8")
    script = textwrap.dedent(f"""
        set -euo pipefail
        PY={sys.executable}
        REPO={REPO}
        BENCH=spreadsheetbench
        SB_REUSE_LATEST_BASELINE=1
        SB_LATEST_DIR={slot}
        SB_EMPTY_SEED=0
        SB_REWARD_METRIC=hard_no_recalc
        TIER=smoke
        WORK={work}
        PROJ={proj}
    """) + _reuse_block()
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**os.environ})
    return proc, work / "reused_seed_run" / "run_suite"


def test_chained_reuse_does_not_crash_rescore_run(tmp_path):
    from cap_evolve import Budget, RunDir, harness

    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)  # no [CALC]: scored wrong, same as prior fixtures
    a = RunDir.create(tmp_path / "A" / ".capevolve", ts="a", budget=Budget(max_iterations=0))
    harness.ensure_splits(_adapter(), a, seed=0)
    harness.baseline(_adapter(), seed, run_dir=a)
    harness.finalize(_adapter(), run_dir=a, best_dir=a.candidate_dir("seed"), baseline_dir=a.candidate_dir("seed"))
    splits = a.read_splits()

    p1, copy_a = _reuse(tmp_path, a.root, "B", splits)
    assert p1.returncode == 0, p1.stderr

    # Run B: reuse A's (copied, rescored) baseline — exactly what baseline's --reuse-baseline-cleanup
    # does — then finalize with best still the seed (no accepted candidate).
    b = RunDir.create(tmp_path / "Bruns" / ".capevolve", ts="b", budget=Budget(max_iterations=0))
    try:
        harness.reuse_baseline(copy_a, run_dir=b, cleanup=True)
    except TypeError:
        harness.reuse_baseline(copy_a, run_dir=b)
    reused = harness.reused_seed_test(b)
    assert reused and reused["test"].get("per_task"), "B's reused seed test lost its per-task detail"
    harness.finalize(_adapter(), run_dir=b, best_dir=b.candidate_dir("seed"), baseline_dir=b.candidate_dir("seed"))
    fb = json.loads((b.root / "final.json").read_text(encoding="utf-8"))
    assert fb["test"].get("per_task"), "B's own final.json lost its per-task test detail"

    # Run C reuses B (B is what SB_KEEP_LATEST_RUN=1 would have put in the slot).
    p2, _ = _reuse(tmp_path, b.root, "C", splits)
    assert p2.returncode == 0, (
        f"chained reuse (C reusing B, which itself reused A) must not crash the kept-run rescore: "
        f"{p2.stderr}")
