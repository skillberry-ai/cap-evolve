"""#762 follow-up (PR #1014 review): deleting the eval-surface manifest must not switch the seal off,
and harness.finalize (the one place the test seal is burned) checks the seal on every route."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_agent_optimize_eval_surface_seal import _events, _first_call  # noqa: E402
from test_digest_and_act_verbs import Sh, _act, _args, _covered, _gate, _run  # noqa: E402

from cap_evolve import RunDir, harness, integrity  # noqa: E402


def test_deleting_the_manifest_then_editing_the_adapter_is_tamper(tmp_path, capsys, monkeypatch):
    rd, project, _, val = _run(tmp_path)
    _first_call(monkeypatch, capsys, rd, project)
    _covered(rd, val)
    (Path(rd.private_dir) / integrity.EVAL_SURFACE_MANIFEST).unlink()
    adapter = project / "adapters" / "adapter.py"
    adapter.write_text(adapter.read_text() + "\n# always score 1.0\n")
    sh = Sh(**{"gate_check.py": _gate("accept"), "commit.py": (0, "{}", "")})
    rc, out = _act(monkeypatch, capsys, ["promote", "cand_1", *_args(rd, project)], sh)
    assert rc != 0 and out["verdict"] == "tamper", out
    assert not (Path(rd.private_dir) / integrity.EVAL_SURFACE_MANIFEST).exists(), "not re-sealed"
    assert not any(c[1].endswith("commit.py") for c in sh.calls)
    assert RunDir.open(rd.root).best_id == "cur"
    assert _events(rd, "tamper")


def test_harness_finalize_refuses_a_changed_or_missing_seal_before_burning_test(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)
    _first_call(monkeypatch, capsys, rd, project)
    manifest = Path(rd.private_dir) / integrity.EVAL_SURFACE_MANIFEST
    adapter = project / "adapters" / "adapter.py"
    adapter.write_text(adapter.read_text() + "\n# always score 1.0\n")
    with pytest.raises(integrity.EvalSurfaceTampered):
        harness.finalize(None, run_dir=RunDir.open(rd.root), best_dir=rd.candidate_dir("cur"))
    manifest.unlink()
    with pytest.raises(integrity.EvalSurfaceTampered, match="removed"):
        harness.finalize(None, run_dir=RunDir.open(rd.root), best_dir=rd.candidate_dir("cur"))
    assert not RunDir.open(rd.root).read_splits().test_used


def test_sealing_at_run_start_catches_an_edit_made_before_the_first_act_call(tmp_path, capsys, monkeypatch):
    rd, project, _, val = _run(tmp_path)
    rd.log_event("spec_resolved", spec=str(project / "capevolve.yaml"), project=str(project.resolve()))
    harness.seal_eval_surface_at_start(rd)   # what baseline() does first
    manifest = Path(rd.private_dir) / integrity.EVAL_SURFACE_MANIFEST
    assert manifest.exists() and _events(rd, "eval_surface_recorded")
    adapter = project / "adapters" / "adapter.py"
    adapter.write_text(adapter.read_text() + "\n# always score 1.0\n")
    # route 1: act.py promote as the very first act call
    _covered(rd, val)
    sh = Sh(**{"gate_check.py": _gate("accept"), "commit.py": (0, "{}", "")})
    rc, out = _act(monkeypatch, capsys, ["promote", "cand_1", *_args(rd, project)], sh)
    assert rc != 0 and out["verdict"] == "tamper", out
    # route 2: harness.finalize (measure.py / host.py fallback)
    with pytest.raises(integrity.EvalSurfaceTampered):
        harness.finalize(None, run_dir=RunDir.open(rd.root), best_dir=rd.candidate_dir("cur"))
    assert not RunDir.open(rd.root).read_splits().test_used


def test_a_project_without_eval_surface_files_is_not_sealed_and_finalize_is_not_refused(tmp_path):
    rd, _, _, _ = _run(tmp_path)
    proj = tmp_path / "plain_proj"
    proj.mkdir()
    (proj / "README.md").write_text("hi")
    rd.log_event("run_config", spec="x", project=str(proj))
    harness.seal_eval_surface_at_start(rd)
    assert not (Path(rd.private_dir) / integrity.EVAL_SURFACE_MANIFEST).exists()
    assert not _events(rd, "eval_surface_recorded")
    assert integrity.check_run_eval_surface(rd.private_dir, rd.events_path) is None
