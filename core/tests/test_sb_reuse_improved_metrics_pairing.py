"""A reused-seed run whose best is NOT the seed must still pair test rows in metrics.jsonl.

Issue #784 finding 2 (reviewer round 1 on PR #1128): when `final.json`'s `test_baseline` (the
carried-over seed test result) has an empty `per_task` — the consequence of stripping the reuse
copy's `final.json` to close the sealed-test leak — `metrics.suite_report` cannot pair the sealed
test split (`sealed_pt` is empty), falls back to the disjoint val split, and every row's
`reward_opt` is `None`. These are exactly the runs whose numbers matter most: a real gain measured
on a reused seed.

Must fail (`reward_opt is None` for every row) on 59774627cbf1 and pass once `harness.reuse_baseline`
keeps the seed's full per-task test detail (privately, under `private_dir`) instead of discarding
it.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_sb_reuse_chained_rescore import EXAMPLE, REPO, _adapter, _reuse

sys.path.insert(0, str(REPO / "ci" / "benchmarks" / "lib"))


def test_reused_improved_run_keeps_test_pairing(tmp_path):
    from cap_evolve import Budget, RunDir, harness
    import metrics

    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    a = RunDir.create(tmp_path / "A" / ".capevolve", ts="a", budget=Budget(max_iterations=0))
    harness.ensure_splits(_adapter(), a, seed=0)
    harness.baseline(_adapter(), seed, run_dir=a)
    harness.finalize(_adapter(), run_dir=a, best_dir=a.candidate_dir("seed"), baseline_dir=a.candidate_dir("seed"))
    p, copy_a = _reuse(tmp_path, a.root, "B", a.read_splits())
    assert p.returncode == 0, p.stderr

    b = RunDir.create(tmp_path / "Bruns" / ".capevolve", ts="b", budget=Budget(max_iterations=1))
    try:
        harness.reuse_baseline(copy_a, run_dir=b, cleanup=True)
    except TypeError:
        harness.reuse_baseline(copy_a, run_dir=b)

    # A better candidate: the toy adapter scores [CALC]-marked capabilities correctly.
    better = tmp_path / "better"
    shutil.copytree(seed, better)
    (better / "prompt.txt").write_text((better / "prompt.txt").read_text(encoding="utf-8") + "\n[CALC]\n",
                                       encoding="utf-8")
    b.snapshot("cand_0001", better)
    b.set_best("cand_0001")
    harness.finalize(_adapter(), run_dir=b, best_dir=b.candidate_dir("cand_0001"),
                     baseline_dir=b.candidate_dir("seed"))

    final = json.loads((b.root / "final.json").read_text(encoding="utf-8"))
    assert final["test_baseline"].get("per_task"), \
        "test_baseline lost its per-task detail on a reused-seed, best-not-seed run"

    jl = tmp_path / "metrics.jsonl"
    metrics.suite_report(str(b.root), "spreadsheetbench", "smoke", "x", 1, jsonl_path=str(jl))
    rows = [json.loads(line) for line in jl.read_text(encoding="utf-8").splitlines()]
    assert rows and all(r["reward_opt"] is not None for r in rows), (
        f"reward_opt is null — test rows fell back to the disjoint val split: {rows}")


def test_reused_seed_test_still_read_from_the_run_root_for_older_runs(tmp_path):
    """A run started before #784 wrote reused_seed_test.json at the run root; finalize still uses it."""
    import json as _json
    from cap_evolve import Budget, RunDir, harness
    from cap_evolve.harness import hash_candidate_dir
    rd = RunDir.create(tmp_path / ".capevolve", ts="old", budget=Budget(max_iterations=1))
    seed = rd.candidate_dir("seed")
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "prompt.md").write_text("x")
    rec = {"seed_hash": hash_candidate_dir(seed), "test": {"reward": 0.5, "per_task": []}}
    (rd.root / "reused_seed_test.json").write_text(_json.dumps(rec))
    assert harness.reused_seed_test(rd)["test"]["reward"] == 0.5
