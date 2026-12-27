"""`--reuse-baseline` must refuse when the seed or num_trials changed, and fail cleanly on a bad folder."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
RUN = REPO / "skills" / "phases" / "baseline" / "scripts" / "run.py"


def _project(tmp_path):
    proj = tmp_path / "project"
    (proj / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", proj / "adapters" / "adapter.py")
    shutil.copy(REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml", proj / "capevolve.yaml")
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    return proj, seed


def _run(tmp_path, proj, seed, base, *extra):
    env = dict(os.environ, PYTHONPATH=str(REPO / "core"), CAPEVOLVE_CORE=str(REPO / "core"),
               CAPEVOLVE_SKILLS_DIR=str(REPO / "skills"), CAPEVOLVE_TOY_DATA=str(EXAMPLE),
               CAPEVOLVE_MOCK_SCRIPT=str(EXAMPLE / "mock_script.json"))
    return subprocess.run(
        [sys.executable, str(RUN), "--base", str(base), "--project", str(proj),
         "--capability", str(seed), *extra],
        capture_output=True, text=True, env=env, cwd=tmp_path)


def _prior(tmp_path):
    proj, seed = _project(tmp_path)
    r = _run(tmp_path, proj, seed, tmp_path / "prior_base", "--run-ts", "prior")
    assert r.returncode == 0, r.stderr
    return proj, seed, tmp_path / "prior_base" / "run_prior"


def _only_run(base):
    return [p for p in Path(base).iterdir() if p.is_dir()]


def test_edited_seed_is_refused(tmp_path):
    proj, seed, prior = _prior(tmp_path)
    (seed / "prompt.txt").write_text("a different prompt\n")
    r = _run(tmp_path, proj, seed, tmp_path / "new", "--run-ts", "new", "--reuse-baseline", str(prior))
    assert r.returncode == 2
    assert "differs from the prior run's seed" in r.stderr and "Drop --reuse-baseline" in r.stderr
    assert not (tmp_path / "new" / "run_new").exists()


def test_changed_num_trials_is_refused(tmp_path):
    proj, seed, prior = _prior(tmp_path)
    r = _run(tmp_path, proj, seed, tmp_path / "new", "--run-ts", "new",
             "--reuse-baseline", str(prior), "--n-trials", "3")
    assert r.returncode == 2
    assert "num_trials" in r.stderr
    assert not (tmp_path / "new" / "run_new").exists()


def test_unchanged_seed_still_reuses(tmp_path):
    proj, seed, prior = _prior(tmp_path)
    r = _run(tmp_path, proj, seed, tmp_path / "new", "--run-ts", "new", "--reuse-baseline", str(prior))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["reused_baseline_from"] == str(prior)
    assert (tmp_path / "new" / "run_new" / "baseline.json").exists()


def test_missing_prior_folder_is_a_clean_message(tmp_path):
    proj, seed = _project(tmp_path)
    r = _run(tmp_path, proj, seed, tmp_path / "new", "--run-ts", "new",
             "--reuse-baseline", str(tmp_path / "nope"))
    assert r.returncode == 2
    assert "Traceback" not in r.stderr and "Traceback" not in r.stdout
    assert len(r.stderr.strip().splitlines()) == 1
    assert not (tmp_path / "new" / "run_new").exists()


def _mode_run(tmp_path, proj, seed, base, ts, mode, *extra):
    spec = tmp_path / f"spec_{ts}.yaml"
    spec.write_text(f"split_mode: {mode}\npromotion_rule: P2\n" if mode == "pooled" else "split_mode: legacy\n")
    return _run(tmp_path, proj, seed, base, "--run-ts", ts, "--spec", str(spec), *extra)


def _prior_mode(tmp_path, mode):
    proj, seed = _project(tmp_path)
    r = _mode_run(tmp_path, proj, seed, tmp_path / "prior_base", "prior", mode)
    assert r.returncode == 0, r.stderr
    return proj, seed, tmp_path / "prior_base" / "run_prior"


def test_split_mode_changes_and_pooled_reuse_are_refused(tmp_path):
    for i, (prior_mode, now_mode, msg) in enumerate([
            ("pooled", "legacy", "split_mode is legacy now but the prior baseline was pooled"),
            ("legacy", "pooled", "split_mode is pooled now but the prior baseline was legacy"),
            ("pooled", "pooled", "does not support pooled runs")]):
        d = tmp_path / f"c{i}"
        d.mkdir()
        proj, seed, prior = _prior_mode(d, prior_mode)
        r = _mode_run(d, proj, seed, d / "new", "new", now_mode, "--reuse-baseline", str(prior))
        assert r.returncode == 2, (prior_mode, now_mode, r.stderr)
        assert msg in r.stderr
        assert not (d / "new" / "run_new").exists()


def test_legacy_to_legacy_reuse_still_works(tmp_path):
    proj, seed, prior = _prior_mode(tmp_path, "legacy")
    r = _mode_run(tmp_path, proj, seed, tmp_path / "new", "new", "legacy", "--reuse-baseline", str(prior))
    assert r.returncode == 0, r.stderr


def test_refused_reuse_with_observer_is_clean(tmp_path):
    proj, seed, prior = _prior(tmp_path)
    pkg = tmp_path / "fakepkgs" / "capevolve_telemetry"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "class _Obs:\n"
        "    def __getattr__(self, name):\n"
        "        return lambda *a, **k: None\n"
        "    def state(self):\n"
        "        return {'backend': 'fake'}\n"
        "def load_observers(*a, **k):\n"
        "    return [_Obs()]\n"
        "def load_observers_from_state(*a, **k):\n"
        "    return [_Obs()]\n")
    spec = tmp_path / "obs_spec.yaml"
    spec.write_text("observers:\n  - backend: mlflow\n")
    env_path = os.environ.get("PYTHONPATH", "")
    old = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = str(tmp_path / "fakepkgs") + (os.pathsep + env_path if env_path else "")
    try:
        # _run builds PYTHONPATH from REPO/core only, so pass the fake package via a wrapper env
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(tmp_path / "fakepkgs"), str(REPO / "core")]),
                   CAPEVOLVE_CORE=str(REPO / "core"), CAPEVOLVE_SKILLS_DIR=str(REPO / "skills"),
                   CAPEVOLVE_TOY_DATA=str(EXAMPLE), CAPEVOLVE_MOCK_SCRIPT=str(EXAMPLE / "mock_script.json"))
        r = subprocess.run(
            [sys.executable, str(RUN), "--base", str(tmp_path / "new"), "--project", str(proj),
             "--capability", str(seed), "--run-ts", "new", "--spec", str(spec),
             "--reuse-baseline", str(prior), "--n-trials", "3"],
            capture_output=True, text=True, env=env, cwd=tmp_path)
    finally:
        if old is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = old
    assert r.returncode == 2, r.stderr
    assert "Traceback" not in r.stderr
    assert "num_trials" in r.stderr
    assert not (tmp_path / "new" / "run_new").exists()


def test_refused_reuse_leaves_no_run_dir_for_using_cap_evolve(tmp_path, monkeypatch):
    proj, seed, prior = _prior(tmp_path)
    (seed / "prompt.txt").write_text("a different prompt\n")
    base = tmp_path / "base"
    shutil.copytree(prior.parent, base)  # the prior run lives in the same base
    r = _run(tmp_path, proj, seed, base, "--run-ts", "zzz_new", "--reuse-baseline", str(prior))
    assert r.returncode == 2
    assert not (base / "run_zzz_new").exists()
    (base / "project").mkdir()
    sp = base / "run_prior" / "splits.json"
    sp.write_text(json.dumps({**json.loads(sp.read_text()), "test_used": True}))  # a finished prior run
    import importlib.util
    scripts = REPO / "skills" / "orchestrate" / "using-cap-evolve" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("uce_run_refused", scripts / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.resolve_state(base)
    assert out["state"] == "finalized"
    assert out["run"] == str(base / "run_prior")
    assert "--reuse-baseline" in out["next"]


def _old_prior(tmp_path, sealed, n_trials=1, files=()):
    from cap_evolve import harness
    prior = tmp_path / "old"
    (prior / "candidates" / "seed").mkdir(parents=True)
    (prior / "splits.json").write_text(json.dumps({"test_used": True}))
    pt = [{"task_id": "a1", "raw": {"n_trials": n_trials}}]
    val = {"reward": 1.0}
    if sealed:
        sd = tmp_path / "sealed"
        sd.mkdir()
        (prior / "state.json").write_text(json.dumps({"sealed_dir": str(sd)}))
        (prior / "baseline.json").write_text(json.dumps({"val": val, "sealed_per_task": True}))
        (sd / "baseline.json").write_text(json.dumps({"val": {"per_task": pt}}))
    else:
        (prior / "state.json").write_text("{}")
        (prior / "baseline.json").write_text(json.dumps({"val": {**val, "per_task": pt}}))
    (prior / "rollouts" / "val").mkdir(parents=True)
    for f in files:
        (prior / "rollouts" / "val" / f).write_text("{}")
    return prior, harness


def test_older_sealed_prior_uses_recorded_per_task_trials(tmp_path):
    prior, harness = _old_prior(tmp_path, sealed=True)
    msgs = harness.reuse_baseline_mismatches(prior, tmp_path / "none", n_trials=3)
    assert any("num_trials is 3 now but the prior baseline used 1" in m for m in msgs)
    assert harness.reuse_baseline_mismatches(prior, tmp_path / "none", n_trials=1) == []


def test_older_unsealed_prior_ignores_remeasure_trial_files(tmp_path):
    prior, harness = _old_prior(tmp_path, sealed=False,
                                files=[f"a1__seed__t{k}.json" for k in range(4)])
    assert harness.reuse_baseline_mismatches(prior, tmp_path / "none", n_trials=1) == []
