"""Metrics an adapter marks ``optimizer_hidden`` (diagnostics reported for evaluation that must
not steer the search) stay in the run dir but never reach the optimizer's copies of the
rollouts: ``trajectories/`` (the step it forks from, including the whole-dir fallback) and
``prior_iterations/<cid>/trajectories/``."""

from __future__ import annotations

import json
from pathlib import Path

from cap_evolve import harness
from cap_evolve.rundir import RunDir


def _record(task="t001", tag="seed", k=0, hidden=True):
    metrics = [{"name": "reward", "value": 0.85, "direction": "higher", "primary": True},
               {"name": "quality", "value": 0.85, "direction": "higher", "primary": False}]
    if hidden:
        metrics.append({"name": "self_score_calibration", "value": 4.0, "direction": "higher",
                        "primary": False, "optimizer_hidden": True})
    return {"input": {"q": 1}, "rollout": {"task_id": task, "output": "o", "trace": "tr"},
            "score": {"task_id": task, "reward": 0.85, "feedback": "fb", "n": 1,
                      "raw": {"components": {}}, "metrics": metrics}}


def _write(path: Path, rec) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _metric_names(path: Path):
    return [m["name"] for m in json.loads(path.read_text())["score"]["metrics"]]


def test_hidden_metrics_are_stripped_from_the_copy_only(tmp_path):
    src = _write(tmp_path / "run" / "t001__seed__t0.json", _record())
    dst = tmp_path / "opt" / "t001__seed__t0.json"
    dst.parent.mkdir()
    harness.copy_rollout_for_optimizer(src, dst)
    assert _metric_names(dst) == ["reward", "quality"]
    assert "self_score_calibration" not in dst.read_text()
    # the run dir's own file still reports it
    assert _metric_names(src) == ["reward", "quality", "self_score_calibration"]
    # everything else in the record is unchanged
    a, b = json.loads(src.read_text()), json.loads(dst.read_text())
    a["score"].pop("metrics"), b["score"].pop("metrics")
    assert a == b


def test_files_without_hidden_metrics_are_copied_byte_for_byte(tmp_path):
    plain = _write(tmp_path / "a.json", _record(hidden=False))
    other = tmp_path / "notes.txt"
    other.write_text("not json {")
    broken = tmp_path / "broken.json"
    broken.write_text("{ not json")
    out = tmp_path / "out"
    out.mkdir()
    for f in (plain, other, broken):
        harness.copy_rollout_for_optimizer(f, out / f.name)
        assert (out / f.name).read_bytes() == f.read_bytes()


def _run_dir(tmp_path) -> RunDir:
    rd = RunDir.create(tmp_path / ".capevolve", ts="hidden")
    for k in range(2):
        _write(rd.rollout_dir("val") / f"t001__seed__t{k}.json", _record(k=k))
    return rd


class _NoNativeDir:
    def trajectories(self, split):
        return None


def test_step_trajectories_hand_the_optimizer_no_hidden_metric(tmp_path):
    rd = _run_dir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    harness._copy_step_trajectories(_NoNativeDir(), rd, work, "val")
    copies = sorted((work / "trajectories").glob("*.json"))
    assert [c.name for c in copies] == ["t001__seed__t0.json", "t001__seed__t1.json"]
    for c in copies:
        assert "self_score_calibration" not in c.read_text()
    for f in rd.rollout_dir("val").glob("*.json"):
        assert "self_score_calibration" in _metric_names(f)


def test_whole_dir_fallback_strips_hidden_metrics_too(tmp_path):
    rd = _run_dir(tmp_path)
    # no seed / best tag matches: the fallback copies the whole rollouts/<split>/ dir
    for f in list(rd.rollout_dir("val").glob("*.json")):
        f.rename(f.with_name(f.name.replace("__seed__", "__other__")))
    work = tmp_path / "work"
    work.mkdir()
    harness._copy_step_trajectories(_NoNativeDir(), rd, work, "val")
    copies = sorted((work / "trajectories").glob("*.json"))
    assert copies and all("self_score_calibration" not in c.read_text() for c in copies)


def test_prior_iteration_trajectories_strip_hidden_metrics(tmp_path):
    rd = _run_dir(tmp_path)
    for k in range(2):
        _write(rd.rollout_dir("val") / f"t001__cand_0001__t{k}.json", _record(tag="cand_0001", k=k))
    dst = tmp_path / "prior" / "cand_0001"
    assert harness._prior_trajectories(rd, "cand_0001", dst) == 2
    for c in (dst / "trajectories").glob("*.json"):
        assert "self_score_calibration" not in c.read_text()


def test_agent_optimize_taskeval_drops_hidden_metrics_from_component_rates():
    """agent-optimize's taskeval output is read by the optimizing agent: a hidden metric is not a
    component rate there either."""
    import importlib.util
    from types import SimpleNamespace
    p = Path(__file__).resolve().parents[2] / "skills/algorithms/agent-optimize/scripts/taskeval.py"
    spec = importlib.util.spec_from_file_location("taskeval_hidden", p)
    te = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(te)
    sc = SimpleNamespace(raw={}, metrics=_record()["score"]["metrics"])
    assert te.component_rates(sc, SimpleNamespace(metadata={})) == {"reward": 0.85, "quality": 0.85}


def test_hc2_cluster_context_strips_hidden_metrics(tmp_path):
    """HC-2 replaces trajectories/ with its own failing traces and adds contrast/ PASS/FAIL pairs."""
    from cap_evolve import hc2
    src = tmp_path / "rollouts"
    traces = []
    for k, r in enumerate((0.0, 1.0)):
        rec = _record(k=k)
        rec["score"]["reward"] = r
        p = _write(src / f"t001__seed__t{k}.json", rec)
        traces.append(hc2.Trace("t001", "seed", k, r, p))
    wd = tmp_path / "wd"
    wd.mkdir()
    hc2.write_cluster_context(wd, cluster=["t001"], failed={"t001": [traces[0]]}, traces=traces,
                              params=hc2.HC2Params(), confirm_ids=[])
    copies = list(wd.rglob("*.json"))
    assert copies and not [c for c in copies if "self_score_calibration" in c.read_text()]


def test_stripped_copy_keeps_non_ascii_readable(tmp_path):
    rec = _record()
    rec["rollout"]["trace"] = "שלום 日本"
    src = tmp_path / "t001__seed__t0.json"
    src.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    harness.copy_rollout_for_optimizer(src, tmp_path / "out.json")
    txt = (tmp_path / "out.json").read_text(encoding="utf-8")
    assert "self_score_calibration" not in txt and "שלום 日本" in txt


def test_stripped_copy_keeps_a_lone_surrogate(tmp_path):
    """The harness stores rollouts with ensure_ascii=True, so a lone surrogate (bytes decoded with
    surrogateescape, a string cut mid-emoji) is a valid \\udcxx escape; the copy must not raise."""
    rec = _record()
    rec["rollout"]["output"] = "partial \udcff bytes"
    src = _write(tmp_path / "t001__seed__t0.json", rec)
    harness.copy_rollout_for_optimizer(src, tmp_path / "out.json")
    out = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert out["rollout"]["output"] == "partial \udcff bytes"
    assert "self_score_calibration" not in json.dumps(out)
