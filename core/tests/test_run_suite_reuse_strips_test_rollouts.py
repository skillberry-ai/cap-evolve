"""SB_REUSE_LATEST_BASELINE must not leave a readable copy of sealed per-task test detail on disk
where the optimizer could read it — but must also not THROW AWAY that per-task detail, since a
later chained reuse (``rescore_run.py`` re-scoring a kept run that itself reused its seed) and this
run's own finalize/metrics need it for an honest, paired seed-vs-best test comparison.

Issue #784, finding 3: the optimizer (running with filesystem access to the whole CI work dir, not
just its project dir) opened ``reused_seed_run/run_suite/`` — a prior run's full per-task test
evaluation — because `run_suite.sh` builds that reuse copy with a plain `cp -a` of the ENTIRE kept
run dir, test rollouts included, before pointing `reuse_baseline:` at it.

A first fix deleted ``rollouts/test`` and emptied ``per_task`` out of the copy's ``final.json``
before `harness.reuse_baseline` ever read it. That closed the leak but threw the data away for
good: a later chained reuse of the run built on this one could no longer be re-scored (no
rollouts and no stored ``per_task`` to fall back on), and this run's own ``test_baseline`` lost its
per-task pairing (every ``reward_opt`` in metrics.jsonl becomes ``None``).

The fix now is about WHEN the copy is readable, not about erasing its content: the copy keeps its
full per-task test detail (needed by `rescore_run.py` and by `harness.reuse_baseline`), and
`harness.reuse_baseline(..., cleanup=True)` — wired up here as `reuse_baseline_cleanup: true` —
deletes the whole copy once it has read what it needs, INSIDE baseline's own step, which always
finishes before the optimizer's first iteration starts. So the copy never survives into the part
of the run the optimizer can actually reach, and the seed's full per-task test result lives on,
privately, as `reused_seed_test.json` under the new run's `private_dir` (not its root) for
finalize to use later.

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


def test_the_reuse_copy_still_has_full_per_task_test_detail_before_baseline_reads_it(tmp_path):
    """The shell block alone no longer strips anything — that would throw the data away before
    `harness.reuse_baseline` (which runs afterward, in baseline's own step) can read it."""
    prior, rescored = _run_reuse_copy(tmp_path)
    assert sorted((rescored / "rollouts" / "test").glob("*.json")), \
        "the reuse copy should still have its test rollouts at this point"
    final = json.loads((rescored / "final.json").read_text(encoding="utf-8"))
    assert final.get("test", {}).get("per_task"), "the reuse copy should still have per_task"


def _reuse_baseline_cleanup_in_yaml(tmp_path) -> bool:
    prior, rescored = _run_reuse_copy(tmp_path)
    script = textwrap.dedent(f"""
        set -euo pipefail
        PY={sys.executable}
        REPO={REPO}
        BENCH=spreadsheetbench
        SB_REUSE_LATEST_BASELINE=1
        SB_LATEST_DIR={tmp_path / "latest_slot"}
        SB_EMPTY_SEED=0
        SB_REWARD_METRIC=hard_no_recalc
        TIER=smoke
        WORK={tmp_path / "work2"}
        PROJ={tmp_path / "work2" / ".capevolve" / "project"}
    """) + _reuse_block() + '\necho "REUSE_YAML=[$REUSE_YAML]"\n'
    (tmp_path / "work2" / ".capevolve" / "project" / "inputs").mkdir(parents=True)
    splits = prior.read_splits()
    (tmp_path / "work2" / ".capevolve" / "project" / "inputs" / "split_ids.json").write_text(
        json.dumps({"train": list(splits.train), "val": list(splits.val), "test": list(splits.test)}),
        encoding="utf-8")
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**os.environ})
    assert proc.returncode == 0, proc.stderr
    return "reuse_baseline_cleanup: true" in proc.stdout


def test_run_suite_asks_core_to_clean_up_the_reuse_copy(tmp_path):
    assert _reuse_baseline_cleanup_in_yaml(tmp_path), \
        "run_suite.sh must set reuse_baseline_cleanup: true so baseline deletes the reuse copy"


def test_baseline_cleanup_deletes_the_copy_and_leaves_no_optimizer_visible_per_task_leak(tmp_path):
    """The end-to-end guarantee: once `harness.reuse_baseline(..., cleanup=True)` — what
    `reuse_baseline_cleanup: true` wires up — has run, (1) the disposable copy is gone, (2) nothing
    under the new run's root (the part an optimizer with filesystem access to the run tree can
    read) has the sealed test tasks' feedback, and (3) the full per-task pairing still exists,
    privately, for finalize to use (fixing issue #784 findings 1 and 2)."""
    from cap_evolve import Budget, RunDir, harness

    prior, rescored = _run_reuse_copy(tmp_path)
    test_feedback = [json.loads(p.read_text(encoding="utf-8"))["score"]["feedback"]
                     for p in (prior.rollouts / "test").glob("*.json")]
    assert test_feedback and all(test_feedback), "fixture is broken: no per-task test feedback to leak"

    new_run = RunDir.create(tmp_path / "new" / ".capevolve", ts="next", budget=Budget(max_iterations=0))
    harness.reuse_baseline(rescored, run_dir=new_run, cleanup=True)

    assert not rescored.exists(), "the disposable reuse copy must not survive baseline"

    private = new_run.private_dir.resolve()
    optimizer_visible = [p for p in new_run.root.rglob("*")
                         if p.is_file() and private not in p.resolve().parents]
    visible_text = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in optimizer_visible)
    leaked = [fb for fb in test_feedback if fb in visible_text]
    assert not leaked, f"per-task test feedback is readable outside private_dir: {leaked}"

    reused = harness.reused_seed_test(new_run)
    assert reused and reused["test"]["per_task"], \
        "the seed's per-task test detail must still be available (privately) for finalize"
