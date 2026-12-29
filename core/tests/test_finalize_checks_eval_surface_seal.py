"""#1087: the eval-surface seal (#762, #1011) was verified only by agent-optimize's ``act.py
guard_eval_surface``. ``harness.finalize`` itself -- the one function every algorithm (hill-climb,
gepa, skillopt, and agent-optimize's own ``measure.py``) calls to score the sealed test split --
never checked it, so an adapter/scorer edit between baseline and finalize went unnoticed for every
algorithm except agent-optimize.

Uses the real, zero-cost ``toy_calc`` adapter, with a project dir laid out the standard way
(``<work>/.capevolve/project``) so ``RunDir.eval_surface_project`` finds it, matching how
``harness.baseline`` seals the eval surface for every caller in production.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"

sys.path.insert(0, str(CORE))
sys.path.insert(0, str(EXAMPLE))


def _load_adapter():
    spec = importlib.util.spec_from_file_location("toy_calc_adapter", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter()


def _staged(tmp_path):
    """A run dir with a standard-layout project (sealed at baseline) and a scored seed."""
    from cap_evolve import Budget, RunDir, harness

    project = tmp_path / ".capevolve" / "project"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")

    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)

    adapter = _load_adapter()
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="t1", budget=Budget(max_iterations=1))
    harness.ensure_splits(adapter, run_dir, seed=0)
    harness.baseline(adapter, seed, run_dir=run_dir)
    return adapter, run_dir, project


def test_finalize_refuses_when_the_eval_surface_was_edited_after_baseline(tmp_path):
    """The regression: finalize must refuse, not silently score a compromised test."""
    from cap_evolve import harness, integrity

    adapter, run_dir, project = _staged(tmp_path)
    manifest = Path(run_dir.private_dir) / integrity.EVAL_SURFACE_MANIFEST
    assert manifest.exists(), "fixture assumption: baseline seals the eval surface"

    adapter_file = project / "adapters" / "adapter.py"
    adapter_file.write_text(adapter_file.read_text() + "\n# tampered after baseline\n")

    best_dir = run_dir.candidate_dir("seed")
    with pytest.raises(integrity.EvalSurfaceTampered, match="adapters/adapter.py"):
        harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)

    # test was never scored or sealed: the refusal happened before any rollout was spent.
    assert not run_dir.read_splits().test_used
    assert not (run_dir.rollouts / "test").exists() or not list((run_dir.rollouts / "test").glob("*.json"))
    lines = run_dir.events_path.read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines]
    tamper = [e for e in events if e.get("kind") == "tamper"]
    assert tamper and tamper[-1]["verb"] == "finalize" and tamper[-1]["modified"] == ["adapters/adapter.py"]


def test_finalize_still_works_when_the_eval_surface_is_unchanged(tmp_path):
    """No false positive: an untouched eval surface must not block the normal path."""
    from cap_evolve import harness

    adapter, run_dir, _ = _staged(tmp_path)
    best_dir = run_dir.candidate_dir("seed")
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)
    assert "test" in payload


def test_finalize_refuses_when_the_seal_manifest_itself_was_removed(tmp_path):
    """Deleting the sealed manifest to dodge the check is tamper too, not a free pass."""
    from cap_evolve import harness, integrity

    adapter, run_dir, _project = _staged(tmp_path)
    manifest = Path(run_dir.private_dir) / integrity.EVAL_SURFACE_MANIFEST
    manifest.unlink()

    best_dir = run_dir.candidate_dir("seed")
    with pytest.raises(integrity.EvalSurfaceTampered, match="removed"):
        harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_finalize_does_nothing_when_no_seal_was_ever_recorded(tmp_path):
    """A project without an eval surface (no adapters/, no project at all) must not be refused --
    there's nothing to compare the test score against, so finalize proceeds as before."""
    from cap_evolve import Budget, RunDir, harness

    adapter = _load_adapter()
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="t1", budget=Budget(max_iterations=1))
    harness.ensure_splits(adapter, run_dir, seed=0)
    harness.baseline(adapter, seed, run_dir=run_dir)

    best_dir = run_dir.candidate_dir("seed")
    payload = harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)
    assert "test" in payload


def test_reuse_baseline_mismatch_marker_refuses_finalize_too(tmp_path):
    """``_carry_eval_surface`` writes ``eval_surface_tampered.json`` when a --reuse-baseline run's
    project differs from the earlier run's baseline-time seal; finalize must honor that marker."""
    from cap_evolve import harness, integrity

    adapter, run_dir, _project = _staged(tmp_path)
    marker = Path(run_dir.private_dir) / "eval_surface_tampered.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({
        "reason": "TAMPERED: the project's eval surface changed since the earlier run's baseline "
                  "(modified adapters/adapter.py)",
        "modified": ["adapters/adapter.py"], "added": [], "removed": []}))

    best_dir = run_dir.candidate_dir("seed")
    with pytest.raises(integrity.EvalSurfaceTampered, match="adapters/adapter.py"):
        harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_seal_retries_an_interrupted_private_dir_migration(tmp_path, monkeypatch):
    """Pre-review follow-up: ``RunDir.seal()`` moves ``private/`` (e.g. the eval-surface manifest
    written before a legacy hill-climb run first seals its val split) into the sealed dir. If that
    move is interrupted -- a crash, EXDEV, a permission error -- it must not be orphaned forever:
    seal() used to commit `sealed_dir` to state and migrate exactly once, so a later seal() call
    (as a resumed run would make) short-circuited on the already-set `sealed_dir` and never
    retried, leaving the manifest stuck behind private_dir's move -- and a later
    guard_eval_surface_at_finalize would then see 'eval_surface_recorded' in the events but no
    manifest at private_dir and raise a false EvalSurfaceTampered.
    """
    from cap_evolve import RunDir

    rd = RunDir.create(tmp_path / ".capevolve", ts="t1")
    private = rd.root / "private"
    private.mkdir()
    (private / "eval_surface.json").write_text("{}", encoding="utf-8")

    real_move = shutil.move
    calls = {"n": 0}

    def flaky_move(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated crash / EXDEV during migration")
        return real_move(src, dst)

    monkeypatch.setattr(shutil, "move", flaky_move)

    target = rd.seal()
    assert (private / "eval_surface.json").exists(), "a failed move must leave the source in place"
    assert not (target / "private" / "eval_surface.json").exists()
    events = [json.loads(line) for line in rd.events_path.read_text(encoding="utf-8").splitlines()]
    assert any(e.get("kind") == "private_dir_migration_incomplete" for e in events), \
        "a failed move must be logged, not swallowed silently"

    rd.seal()   # retry: a later seal() call (e.g. a resumed run) must finish the migration
    assert not (private / "eval_surface.json").exists()
    assert (target / "private" / "eval_surface.json").exists()


def _fail_first_move(monkeypatch):
    real, n = shutil.move, {"k": 0}

    def flaky(src, dst):
        n["k"] += 1
        if n["k"] == 1:
            raise OSError("simulated EACCES")
        return real(src, dst)
    monkeypatch.setattr(shutil, "move", flaky)


@pytest.mark.parametrize("seal", ["pooled", "hc_seal_split"])
def test_finalize_passes_after_seal_moves_the_manifest(tmp_path, seal):
    """The case the seal() migration exists for: baseline seals, THEN the run seals its dir."""
    from cap_evolve import harness
    adapter, run_dir, _ = _staged(tmp_path)
    harness.ensure_pooled(run_dir) if seal == "pooled" else run_dir.seal_split("val")
    best_dir = run_dir.candidate_dir("seed")
    assert "test" in harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


@pytest.mark.parametrize("seal", ["pooled", "hc_seal_split"])
def test_finalize_passes_when_the_only_seal_call_could_not_move_the_manifest(tmp_path, monkeypatch, seal):
    """ensure_pooled calls seal() once per run and seal_split once per start: finalize is the retry."""
    from cap_evolve import harness
    adapter, run_dir, _ = _staged(tmp_path)
    _fail_first_move(monkeypatch)
    harness.ensure_pooled(run_dir) if seal == "pooled" else run_dir.seal_split("val")
    monkeypatch.undo()
    best_dir = run_dir.candidate_dir("seed")
    assert "test" in harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_hc_seal_split_then_tamper_is_refused(tmp_path):
    """After seal_split moved the manifest, an eval-surface edit is still caught at finalize."""
    from cap_evolve import harness, integrity
    adapter, run_dir, project = _staged(tmp_path)
    run_dir.seal_split("val")
    f = project / "adapters" / "adapter.py"
    f.write_text(f.read_text() + "\n# edit\n")
    best_dir = run_dir.candidate_dir("seed")
    with pytest.raises(integrity.EvalSurfaceTampered):
        harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_reuse_baseline_carries_the_seal_through_finalize(tmp_path):
    """#1087 asks for it: a --reuse-baseline run carries the seal, and its finalize is not refused."""
    from cap_evolve import Budget, RunDir, harness
    adapter, prior, _ = _staged(tmp_path)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="t2", budget=Budget(max_iterations=1))
    harness.reuse_baseline(prior.root, run_dir=run_dir)
    run_dir.seal_split("val")
    best_dir = run_dir.candidate_dir("seed")
    assert "test" in harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_finalize_names_a_failed_move_instead_of_claiming_the_seal_was_removed(tmp_path, monkeypatch):
    """A move that still fails at finalize must not be reported as a removed seal."""
    from cap_evolve import harness, integrity
    adapter, run_dir, _ = _staged(tmp_path)

    def broken(src, dst):
        raise OSError("simulated EACCES")
    monkeypatch.setattr(shutil, "move", broken)
    harness.ensure_pooled(run_dir)
    best_dir = run_dir.candidate_dir("seed")
    with pytest.raises(integrity.EvalSurfaceTampered, match="could not be moved"):
        harness.finalize(adapter, run_dir=run_dir, best_dir=best_dir, baseline_dir=best_dir)


def test_agent_optimize_guard_catches_an_edit_after_a_failed_move(tmp_path, monkeypatch):
    """act.py's own guard runs before finalize; it must retry the migration too, not record the
    manifest late and miss an edit made in between."""
    import types
    from cap_evolve import harness
    adapter, run_dir, project = _staged(tmp_path)
    _fail_first_move(monkeypatch)
    harness.ensure_pooled(run_dir)
    monkeypatch.undo()
    f = project / "adapters" / "adapter.py"
    f.write_text(f.read_text() + "\n# edit\n")
    scripts = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location("ao_act_1087", scripts / "act.py")
    act = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(act)
    with pytest.raises(act.Refused):
        act.guard_eval_surface(types.SimpleNamespace(run_dir=run_dir, project=str(project)), "promote")
