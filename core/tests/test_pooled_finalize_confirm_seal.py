"""Pooled finalize must not score the hidden confirm stratum C outside the seal (#828)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
sys.path.insert(0, str(REPO / "core"))


def _setup(tmp_path, pooled):
    from cap_evolve import Budget, RunDir, harness
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_828", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    adapter = toy.Adapter()
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="t1", budget=Budget(max_iterations=1))
    harness.ensure_splits(adapter, run_dir, seed=0)
    if pooled:
        harness.ensure_pooled(run_dir)
    return harness, adapter, seed, run_dir


def test_pooled_finalize_leaves_no_confirm_task_outside_seal(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=True)
    confirm = list(run_dir.read_splits().confirm)
    assert confirm
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    assert "skipped" in payload["best"]["val"]["status"]
    assert "skipped" in payload["best"]["train"]["status"]
    # Public files (everything except the sealed dir's contents) must not name a confirm task.
    # Sealed = events.jsonl, final.json and anything under rollouts/; scan the rest, and separately
    # make sure the sealed files really exist and the confirm tasks never got a rollout of their own.
    sealed_names = {"events.jsonl", "final.json"}
    scanned = 0
    for p in run_dir.root.rglob("*"):
        rel = p.relative_to(run_dir.root).parts
        if not p.is_file() or p.name == "splits.json":
            continue
        if p.name in sealed_names or "rollouts" in rel:
            continue
        scanned += 1
        text = p.read_text(encoding="utf-8", errors="ignore")
        for tid in confirm:
            assert tid not in text, f"confirm task {tid} leaked into {p}"
    assert scanned > 0
    # Sealed places: no per-task train/val results for confirm ids either.
    final = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
    for split in ("train", "val"):
        assert "per_task" not in final["best"][split]
    ev = (run_dir.root / "events.jsonl").read_text(encoding="utf-8")
    assert '"split": "train"' not in ev and '"split": "val"' not in ev
    rolls = run_dir.root / "rollouts"
    if rolls.exists():
        for p in rolls.rglob("*"):
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="ignore")
                for tid in confirm:
                    assert tid not in text, f"confirm task {tid} leaked into {p}"
    assert final["internal_estimate"] == {"status": "not computed"}


ESTIMATE = {"n": 3, "champion": 0.6667, "seed": 0.3333, "delta": 0.3333}


def test_pooled_finalize_copies_the_internal_estimate_into_final(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=True)
    (run_dir.root / "internal_estimate.json").write_text(json.dumps(ESTIMATE), encoding="utf-8")
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    final = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
    assert final["internal_estimate"] == ESTIMATE
    assert payload["internal_estimate"] == ESTIMATE


def test_pooled_finalize_reads_the_conductors_final_estimate(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=True)
    (run_dir.root / "final_estimate.json").write_text(json.dumps(ESTIMATE), encoding="utf-8")
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    assert payload["internal_estimate"] == ESTIMATE


def test_pooled_finalize_with_a_baseline_writes_a_skipped_seed_entry(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=True)
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    assert "skipped" in payload["seed"]["train"]["status"]
    assert "skipped" in payload["seed"]["val"]["status"]
    assert payload["seed"]["test"] == payload["test_baseline"]


def test_pooled_finalize_flags_a_corrupt_internal_estimate(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=True)
    (run_dir.root / "internal_estimate.json").write_text("{not json", encoding="utf-8")
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    assert payload["internal_estimate"]["status"].startswith("unreadable")
    kinds = [json.loads(line)["kind"] for line in
             (run_dir.root / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "internal_estimate_unreadable" in kinds


def test_legacy_finalize_still_scores_train_and_val(tmp_path):
    harness, adapter, seed, run_dir = _setup(tmp_path, pooled=False)
    harness.baseline(adapter, seed, run_dir=run_dir)
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=seed, baseline_dir=seed)
    assert payload["best"]["train"].get("per_task") or payload["best"]["train"].get("n_tasks")
    assert "skipped: split_mode" not in json.dumps(payload["best"])
