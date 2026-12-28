"""SB_REUSE_LATEST_BASELINE must not leave a readable copy of the sealed test rollouts on disk.

Issue #784, finding 3: the optimizer (running with filesystem access to the whole CI work dir,
not just its project dir) opened ``reused_seed_run/run_suite/`` — a prior run's full per-task test
evaluation — because `run_suite.sh` builds that reuse copy with a plain `cp -a` of the ENTIRE kept
run dir, test rollouts included, before pointing `reuse_baseline:` at it. `harness.reuse_baseline`
itself never copies test rollouts into the new run (see
test_reuse_baseline_carries_seed_train_and_test.py) — it only reads the already-aggregated test
score out of `final.json` — so the per-task test rollout files in the reuse copy serve no purpose
and must not be left around for the optimizer to read.

Exercises the real bash block (extracted verbatim from run_suite.sh) and the real
rescore_run.py against a real toy_calc run, rather than re-describing the logic.
"""

from __future__ import annotations

import importlib.util
import json
import os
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
    block = src[start:end]
    assert "SB_REUSE_LATEST_BASELINE" in block, "reuse block not found in run_suite.sh"
    return block


def _adapter():
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_run_suite", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter()


def _prior_run(tmp_path):
    from cap_evolve import Budget, RunDir, harness

    seed = tmp_path / "seed_capability"
    import shutil
    shutil.copytree(EXAMPLE / "capability", seed)
    rd = RunDir.create(tmp_path / ".capevolve", ts="prior", budget=Budget(max_iterations=0))
    harness.ensure_splits(_adapter(), rd, seed=0)
    harness.baseline(_adapter(), seed, run_dir=rd)
    harness.finalize(_adapter(), run_dir=rd, best_dir=rd.candidate_dir("seed"),
                     baseline_dir=rd.candidate_dir("seed"))
    return rd


def test_the_reuse_copy_keeps_no_per_task_test_rollouts(tmp_path):
    prior = _prior_run(tmp_path)
    test_rollouts = sorted((prior.rollouts / "test").glob("*.json"))
    assert test_rollouts, "fixture is broken: the prior run has no test rollouts to leak"

    splits = prior.read_splits()

    work = tmp_path / "work"
    sb_latest = tmp_path / "latest_slot"
    (sb_latest / "run_suite").mkdir(parents=True)
    import shutil
    shutil.copytree(prior.root, sb_latest / "run_suite", dirs_exist_ok=True)
    (sb_latest / "latest.json").write_text(json.dumps({
        "tier": "smoke", "run_id": "test", "run_url": "", "empty_seed": "0",
    }), encoding="utf-8")

    proj = work / ".capevolve" / "project"
    (proj / "inputs").mkdir(parents=True)
    (proj / "inputs" / "split_ids.json").write_text(json.dumps({
        "train": list(splits.train), "val": list(splits.val), "test": list(splits.test),
    }), encoding="utf-8")

    script = textwrap.dedent(f"""
        set -euo pipefail
        PY={sys.executable}
        REPO={REPO}
        BENCH=spreadsheetbench
        SB_REUSE_LATEST_BASELINE=1
        SB_LATEST_DIR={sb_latest}
        SB_EMPTY_SEED=0
        SB_REWARD_METRIC=hard_no_recalc
        TIER=smoke
        WORK={work}
        PROJ={proj}
    """) + _reuse_block() + '\necho "REUSE_YAML=[$REUSE_YAML]"\n'
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={**os.environ})
    assert proc.returncode == 0, proc.stderr

    rescored_test = work / "reused_seed_run" / "run_suite" / "rollouts" / "test"
    leaked = sorted(rescored_test.glob("*.json")) if rescored_test.is_dir() else []
    assert not leaked, (
        f"per-task test rollouts are still readable in the reuse copy: {leaked} ({proc.stderr})")
