"""Round 3 review on PR #1128: sealing the WHOLE run to hide ``reused_seed_test.json`` (round 2's
fix) has two side effects, both reproduced here.

(1) Chained reuse loses the on-time eval-surface seal. `_carry_eval_surface`'s manifest is a
``private_dir`` user too, so sealing moves it out of the run tree along with the record. CI's
kept slot is only `$RUN_DIR` (`run_suite.sh`'s ``cp -a "$RUN_DIR" "$STAGE/run_suite"``), so a
run B's sealed dir never ships with the slot. When a later run C reuses B, there is no manifest
to carry, and the eval-surface tamper guard (#762) falls back to a late seal.

(2) The sealed dir is a sibling of `$WORK` (``<project>.sealed/<run name>``) that `rm -rf "$WORK"`
does not wipe. `run_suite.sh` always creates the new run at the SAME fixed path+name
(``$WORK/.capevolve/run_suite``), so a local re-run (no clean checkout) or any runner that only
wipes `$WORK` leaves an earlier job's `reused_seed_test.json` sitting at that same sealed sibling
for a LATER, unrelated run (one that never called ``reuse_baseline`` itself, e.g. hill-climb's
default ``hc_feedback_split: auto`` calling ``seal_split``) to read as if it were its own.

Fix: `reuse_baseline` no longer calls ``run_dir.seal()`` — the run stays unsealed, so the
eval-surface manifest and the TAMPERED marker stay in the (per-job-wiped) run tree. Only
``reused_seed_test.json`` moves, to the location a later ``seal()`` would default to
(``_reused_seed_test_path``), and ``reused_seed_test()`` trusts a record found there only when
THIS run's own events say it actually reused a baseline — closing (2) even when something forgot
to wipe the sealed sibling. `reuse_baseline` also unlinks any stale file at that path before
deciding whether to write a fresh one, so a reuse with no seed test to carry never leaves an
earlier job's record looking current.

Must fail on 9815c067 (round 2's seal-the-whole-run fix) and pass here.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
sys.path.insert(0, str(REPO / "core"))
sys.path.insert(0, str(EXAMPLE))


def _adapter():
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_noseal", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter()


def _project(work: Path) -> Path:
    p = work / ".capevolve" / "project"
    (p / "adapters").mkdir(parents=True, exist_ok=True)
    (p / "adapters" / "adapter.py").write_text("X = 1\n", encoding="utf-8")
    (p / "scorer.py").write_text("def score(*a): return 0.0\n", encoding="utf-8")
    return p


def _events(rd, kind):
    lines = rd.events_path.read_text(encoding="utf-8").splitlines() if rd.events_path.exists() else []
    return [e for e in map(json.loads, lines) if e.get("kind") == kind]


def _new_job(work: Path) -> None:
    """What a fresh CI job sees: a clean checkout wiped $WORK and its .sealed sibling."""
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(work.with_name(work.name + ".sealed"), ignore_errors=True)
    _project(work)


def _reuse(work: Path, slot: Path):
    from cap_evolve import Budget, RunDir, harness

    copy = work / "reused_seed_run" / "run_suite"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(slot, copy, symlinks=True)
    rd = RunDir.create(work / ".capevolve", ts="suite", budget=Budget(max_iterations=0))
    harness.reuse_baseline(copy, run_dir=rd, cleanup=True)
    return rd


def _keep(rd, cache: Path) -> Path:
    slot = cache / "run_suite"
    shutil.rmtree(slot, ignore_errors=True)
    shutil.copytree(rd.root, slot, symlinks=True)   # run_suite.sh: cp -a "$RUN_DIR" "$STAGE/run_suite"
    return slot


def test_chained_reuse_keeps_the_on_time_eval_surface_seal(tmp_path):
    from cap_evolve import Budget, RunDir, harness

    work, cache = tmp_path / "ci" / "suite_proj", tmp_path / "cache"
    adapter = _adapter()
    # job 1: a normal run A (baseline seals the eval surface on time), kept as the slot
    _new_job(work)
    seed = work / ".capevolve" / "project" / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    a = RunDir.create(work / ".capevolve", ts="suite", budget=Budget(max_iterations=0))
    harness.ensure_splits(adapter, a, seed=0)
    harness.baseline(adapter, seed, run_dir=a)
    harness.finalize(adapter, run_dir=a, best_dir=a.candidate_dir("seed"), baseline_dir=a.candidate_dir("seed"))
    assert _events(a, "eval_surface_recorded")[0]["late"] is False
    slot = _keep(a, cache)

    # job 2: B reuses A
    _new_job(work)
    b = _reuse(work, slot)
    assert _events(b, "eval_surface_carried")[-1]["ok"] is True
    harness.finalize(adapter, run_dir=b, best_dir=b.candidate_dir("seed"), baseline_dir=b.candidate_dir("seed"))
    slot = _keep(b, cache)

    # job 3: C reuses B. B's sealed dir (if any) is NOT part of the kept slot.
    _new_job(work)
    c = _reuse(work, slot)
    carried = _events(c, "eval_surface_carried")
    recorded = _events(c, "eval_surface_recorded")
    assert carried and carried[-1]["ok"] is True, "C lost the carried eval-surface seal"
    assert recorded and recorded[-1]["late"] is False, "C's eval surface was sealed late, not carried"


def test_no_stale_seed_test_record_from_an_earlier_job_at_the_same_path(tmp_path):
    """A run that never calls reuse_baseline must not pick up an earlier job's carried-over seed
    test just because it lives at the same (not per-run-unique) sealed-sibling path."""
    from cap_evolve import Budget, RunDir, harness

    prior = tmp_path / "a"
    seed = prior / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    adapter = _adapter()
    rd_prior = RunDir.create(prior / ".capevolve", ts="prior", budget=Budget(max_iterations=0))
    harness.ensure_splits(adapter, rd_prior, seed=0)
    harness.baseline(adapter, seed, run_dir=rd_prior)
    harness.finalize(adapter, run_dir=rd_prior, best_dir=rd_prior.candidate_dir("seed"),
                     baseline_dir=rd_prior.candidate_dir("seed"))

    work = tmp_path / "suite_proj"
    b = RunDir.create(work / ".capevolve", ts="suite", budget=Budget(max_iterations=0))
    harness.reuse_baseline(rd_prior.root, run_dir=b)
    assert harness.reused_seed_test(b) is not None, "fixture is broken: B should see its own record"

    # Next job: run_suite.sh's "rm -rf $WORK" (NOT $WORK.sealed — simulating a local re-run or any
    # runner that forgets the sibling) at the same fixed project path, with no reuse at all.
    shutil.rmtree(work)
    c_adapter = _adapter()
    c_seed = tmp_path / "c_seed"
    shutil.copytree(EXAMPLE / "capability", c_seed)
    c = RunDir.create(work / ".capevolve", ts="suite", budget=Budget(max_iterations=0))
    harness.ensure_splits(c_adapter, c, seed=0)
    harness.baseline(c_adapter, c_seed, run_dir=c)   # no reuse_baseline call at all
    c.seal_split("val")   # hill-climb's hc_feedback_split: auto/train also calls seal()

    r = harness.reused_seed_test(c)
    assert r is None, f"C read B's stale seed test record through the un-wiped sealed sibling: {r}"


def test_a_torn_events_line_does_not_crash_the_reuse_lookup(tmp_path):
    """A crash mid-append leaves a torn events.jsonl line; the lookup must skip it, not raise."""
    from cap_evolve import Budget, RunDir, harness
    rd = RunDir.create(tmp_path / ".capevolve", ts="torn", budget=Budget(max_iterations=1))
    with open(rd.events_path, "a", encoding="utf-8") as f:
        f.write('{"kind": "baseline_reu')
    assert harness._logged_a_reused_baseline(rd) is False
