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
    assert not (tmp_path / "new" / "run_new" / "baseline.json").exists()
    events = (tmp_path / "new" / "run_new" / "events.jsonl").read_text()
    assert "baseline_reuse_refused" in events


def test_changed_num_trials_is_refused(tmp_path):
    proj, seed, prior = _prior(tmp_path)
    r = _run(tmp_path, proj, seed, tmp_path / "new", "--run-ts", "new",
             "--reuse-baseline", str(prior), "--n-trials", "3")
    assert r.returncode == 2
    assert "num_trials" in r.stderr
    assert not (tmp_path / "new" / "run_new" / "baseline.json").exists()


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
    assert not (tmp_path / "new" / "run_new" / "baseline.json").exists()
