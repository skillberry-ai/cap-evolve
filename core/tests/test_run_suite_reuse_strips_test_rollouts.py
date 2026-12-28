"""SB_REUSE_LATEST_BASELINE must not leave a readable copy of sealed per-task test detail on disk.

Issue #784, finding 3: the optimizer (running with filesystem access to the whole CI work dir,
not just its project dir) opened ``reused_seed_run/run_suite/`` — a prior run's full per-task test
evaluation — because `run_suite.sh` builds that reuse copy with a plain `cp -a` of the ENTIRE kept
run dir, test rollouts included, before pointing `reuse_baseline:` at it. `harness.reuse_baseline`
itself never copies test rollouts into the new run (see
test_reuse_baseline_carries_seed_train_and_test.py) — it only reads the already-aggregated test
score out of `final.json` — so the per-task test rollout files in the reuse copy serve no purpose
and must not be left around for the optimizer to read.

A first fix deleted ``rollouts/test`` but missed that `rescore_run.py` also rebuilds
``final.json``'s ``test``/``test_baseline``/``seed.test`` with the SAME per-task detail (task id,
feedback text, raw, metrics) baked into a ``per_task`` array — so the sealed detail was still
sitting in the copy, just in a different file. The test below checks the whole copy tree, not just
the rollouts directory: it reads each TEST task's exact feedback string straight out of the prior
run's test rollouts (each one is unique, since it embeds that task's own arithmetic) and asserts
none of those strings appears anywhere in the reuse copy. Val/train rollouts and baseline.json
legitimately keep per-task feedback for THEIR OWN (non-sealed) tasks, so this checks the TEST
tasks' feedback specifically rather than banning the shared wording outright.

Exercises the real bash block (extracted verbatim from run_suite.sh) and the real
rescore_run.py against a real toy_calc run, rather than re-describing the logic.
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
    shutil.copytree(EXAMPLE / "capability", seed)  # no [CALC] marker: every task is scored wrong
    rd = RunDir.create(tmp_path / ".capevolve", ts="prior", budget=Budget(max_iterations=0))
    harness.ensure_splits(_adapter(), rd, seed=0)
    harness.baseline(_adapter(), seed, run_dir=rd)
    harness.finalize(_adapter(), run_dir=rd, best_dir=rd.candidate_dir("seed"),
                     baseline_dir=rd.candidate_dir("seed"))
    return rd


def _run_reuse_copy(tmp_path) -> tuple[Path, Path]:
    """Build a real prior run, run the real reuse block on it, return (prior run dir, reuse copy)."""
    prior = _prior_run(tmp_path)
    splits = prior.read_splits()

    work = tmp_path / "work"
    sb_latest = tmp_path / "latest_slot"
    (sb_latest / "run_suite").mkdir(parents=True)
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
    return prior, work / "reused_seed_run" / "run_suite"


def test_the_reuse_copy_keeps_no_per_task_test_rollouts(tmp_path):
    prior, rescored = _run_reuse_copy(tmp_path)
    assert sorted((prior.rollouts / "test").glob("*.json")), \
        "fixture is broken: the prior run has no test rollouts to leak"

    rescored_test = rescored / "rollouts" / "test"
    leaked = sorted(rescored_test.glob("*.json")) if rescored_test.is_dir() else []
    assert not leaked, f"per-task test rollouts are still readable in the reuse copy: {leaked}"


def test_no_per_task_test_detail_survives_anywhere_in_the_reuse_copy(tmp_path):
    prior, rescored = _run_reuse_copy(tmp_path)

    # Each test task's exact, distinctive feedback string, read before the reuse block ran — the
    # arithmetic embedded in it never matches a val/train task's wording, so this is specific to
    # the sealed split (not the shared "agent produced ..." template those also use).
    test_feedback = [json.loads(p.read_text(encoding="utf-8"))["score"]["feedback"]
                     for p in (prior.rollouts / "test").glob("*.json")]
    assert test_feedback and all(test_feedback), "fixture is broken: no per-task test feedback to leak"

    copy_text = "\n".join(p.read_text(encoding="utf-8", errors="ignore")
                          for p in rescored.rglob("*") if p.is_file())
    leaked_feedback = [fb for fb in test_feedback if fb in copy_text]
    assert not leaked_feedback, (
        f"per-task test feedback is still readable in the reuse copy: {leaked_feedback}")

    final = json.loads((rescored / "final.json").read_text(encoding="utf-8"))
    for key in ("test", "test_baseline"):
        assert final.get(key, {}).get("per_task") == [], f"final.json {key!r} still has per_task"
    for parent in ("seed", "best"):
        assert final.get(parent, {}).get("test", {}).get("per_task") == [], \
            f"final.json {parent}.test still has per_task"
