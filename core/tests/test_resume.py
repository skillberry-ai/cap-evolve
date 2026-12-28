"""Resume tests — offline, deterministic, zero API.

Covers the pieces that make ``cap-evolve run --resume`` correct:
  * ``RunDir.create(exist_ok=True)`` reopens a run WITHOUT resetting state.json
    (best_id/budget/spent preserved), and still initializes a torn/empty dir.
  * ``RunDir.update_budget`` extends only the fields passed (to keep climbing past
    the original cap on resume), leaving spend untouched.
  * gepa persists ``gepa_state.json`` and, on ``resume``, reconstructs its
    pool/lineage/counters from the run dir so the Pareto search continues and new
    candidate ids never collide with the ones already on disk.
  * baseline's ``--resume`` fast-path reopens an existing run and skips the eval.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
MOCK_RUN = REPO / "skills" / "optimizers" / "run-optimizer" / "scripts" / "run.py"
BASELINE_RUN = REPO / "skills" / "phases" / "baseline" / "scripts" / "run.py"

sys.path.insert(0, str(CORE))
sys.path.insert(0, str(EXAMPLE))


@pytest.fixture(autouse=True)
def _env():
    old = dict(os.environ)
    os.environ["CAPEVOLVE_CORE"] = str(CORE)
    os.environ["CAPEVOLVE_TOY_DATA"] = str(EXAMPLE)
    os.environ["CAPEVOLVE_MOCK_SCRIPT"] = str(EXAMPLE / "mock_script.json")
    yield
    os.environ.clear()
    os.environ.update(old)


def _toy_adapter():
    import importlib.util
    spec = importlib.util.spec_from_file_location("toy_calc_adapter", EXAMPLE / "adapter.py")
    toy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toy)
    return toy.Adapter()


def _mock_optimizer():
    from cap_evolve import harness
    return harness.optimizer_from_command(
        ["python3", str(MOCK_RUN), "--name", "mock", "--workdir", "{workdir}", "--prompt", "{prompt}"])


# ---- RunDir.create(exist_ok) + update_budget ------------------------------

def test_create_exist_ok_preserves_state(tmp_path):
    from cap_evolve import Budget, RunDir
    base = tmp_path / ".capevolve"
    rd = RunDir.create(base, ts="r1", budget=Budget(max_iterations=5))
    rd.set_best("cand_0003")
    rd.update_spent(iterations=3, usd=1.25, accepted=True)

    # Reopen with exist_ok — must NOT reset best/budget/spent.
    rd2 = RunDir.create(base, ts="r1", budget=Budget(max_iterations=99), exist_ok=True)
    assert rd2.root == rd.root
    assert rd2.best_id == "cand_0003"
    assert rd2.spent.iterations == 3
    assert rd2.spent.usd == pytest.approx(1.25)
    assert rd2.budget.max_iterations == 5  # original budget kept, not the new 99


def test_create_strict_default_raises_on_collision(tmp_path):
    from cap_evolve import RunDir
    base = tmp_path / ".capevolve"
    RunDir.create(base, ts="r2")
    with pytest.raises(FileExistsError):
        RunDir.create(base, ts="r2")  # exist_ok defaults False


def test_create_exist_ok_initializes_torn_dir(tmp_path):
    from cap_evolve import RunDir
    base = tmp_path / ".capevolve"
    (base / "run_r3").mkdir(parents=True)  # dir exists but no state.json (torn create)
    rd = RunDir.create(base, ts="r3", exist_ok=True)
    assert rd.state_path.exists()
    assert rd.best_id is None


def test_update_budget_extends_only_passed(tmp_path):
    from cap_evolve import Budget, RunDir
    base = tmp_path / ".capevolve"
    rd = RunDir.create(base, ts="r4", budget=Budget(max_iterations=5, max_usd=2.0))
    rd.update_spent(iterations=2)
    rd.update_budget(max_iterations=20, bogus_key=123)  # unknown key ignored
    assert rd.budget.max_iterations == 20
    assert rd.budget.max_usd == pytest.approx(2.0)  # untouched
    assert rd.spent.iterations == 2                 # spend untouched


# ---- gepa resume: persist + reconstruct -----------------------------------

def _gepa_run(tmp_path, ts, *, resume=False, **kw):
    from cap_evolve import Budget, RunDir, gepa, harness
    adapter = _toy_adapter()
    run_dir = RunDir.create(tmp_path / ".capevolve", ts=ts,
                            budget=Budget(max_iterations=kw.pop("max_iterations", 6)),
                            exist_ok=resume)
    if not resume:
        seed = tmp_path / f"seed_{ts}"
        shutil.copytree(EXAMPLE / "capability", seed)
        harness.ensure_splits(adapter, run_dir, seed=0)
        base = harness.baseline(adapter, seed, run_dir=run_dir)
    else:
        base = harness.split_result_from_rollouts(run_dir, "seed", "val")
    res = gepa.gepa_loop(adapter, run_dir=run_dir, optimizer=_mock_optimizer(),
                         seed_val=base, minibatch_size=3, max_merges=0, seed=0,
                         gate_kwargs={"mode": "significant", "k_se": 1.0},
                         resume=resume, **kw)
    return run_dir, res


def test_gepa_persists_state_and_reconstructs(tmp_path):
    from cap_evolve import gepa
    run_dir, res = _gepa_run(tmp_path, "gr1", max_metric_calls=400, max_iterations=6)
    assert res["accepts"] >= 1 and res["best_val"] == 1.0

    # gepa_state.json checkpoint was written and matches the run.
    state = json.loads((run_dir.root / "gepa_state.json").read_text())
    assert state["steps"] == res["iterations"]
    accepted_ids = [c for c in state["lineage"] if c != "seed"]
    assert accepted_ids  # at least one accepted candidate recorded

    # Reconstruction rebuilds the pool (seed + accepted) with faithful lineage.
    pool, lineage, accepts, merges, cursor, offset = gepa._reconstruct_gepa(
        run_dir, gepa.split_result_from_rollouts(run_dir, "seed", "val"))
    assert {c["id"] for c in pool} >= {"seed", *accepted_ids}
    assert lineage["seed"] is None
    assert offset == res["iterations"] and accepts == res["accepts"]


def test_gepa_resume_continues_without_collision(tmp_path):
    run_dir, res1 = _gepa_run(tmp_path, "gr2", max_metric_calls=200, max_iterations=3)
    pool1 = res1["pool_size"]
    ids_before = {p.name for p in run_dir.candidates.iterdir()}

    # Resume the SAME run dir: frontier retained, best kept, ids continue past prior.
    run_dir2, res2 = _gepa_run(tmp_path, "gr2", resume=True, max_metric_calls=400, max_iterations=6)
    assert run_dir2.root == run_dir.root
    assert res2["pool_size"] >= pool1           # accepted candidates were reloaded
    assert res2["best_val"] == 1.0
    assert res2["iterations"] >= res1["iterations"]  # total steps span both sessions
    new_ids = {p.name for p in run_dir2.candidates.iterdir()} - ids_before
    # any freshly-created gepa candidate must not reuse an id that already existed
    assert not (new_ids & ids_before)
    assert run_dir2.read_splits().test_used is False


# ---- baseline --resume fast-path ------------------------------------------

def test_baseline_resume_skips_eval(tmp_path):
    # Build a real project layout (adapters/adapter.py + seed capability), as run.sh does.
    project = tmp_path / ".capevolve" / "project"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    base = tmp_path / ".capevolve"
    common = ["--base", str(base), "--project", str(project),
              "--capability", str(seed), "--run-ts", "b1"]
    env = {**os.environ, "PYTHONPATH": str(CORE)}
    r1 = subprocess.run([sys.executable, str(BASELINE_RUN), *common],
                        capture_output=True, text=True, env=env)
    assert r1.returncode == 0, r1.stderr
    first = json.loads(r1.stdout)
    assert not first.get("resumed")

    # Second invocation with --resume must reopen and skip the eval.
    r2 = subprocess.run([sys.executable, str(BASELINE_RUN), *common, "--resume"],
                        capture_output=True, text=True, env=env)
    assert r2.returncode == 0, r2.stderr
    second = json.loads(r2.stdout)
    assert second["resumed"] is True
    assert second["run_dir"] == first["run_dir"]
    assert second["baseline_val"] == first["baseline_val"]


def test_baseline_materializes_guidance_for_every_declared_capability(tmp_path):
    """A run in EITHER orchestration_mode goes through this one baseline phase (see
    cli.py's ``sequence``), so this is where ``guidance/<cap>/SKILL.md`` must land for a
    driving agent to read directly — agent mode has no per-iteration optimizer subprocess
    to piggyback the deterministic path's materialization on."""
    project = tmp_path / ".capevolve" / "project"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")
    (project / "capevolve.yaml").write_text(
        "capabilities: [system-prompt]\n", encoding="utf-8")
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    base = tmp_path / ".capevolve"
    common = ["--base", str(base), "--project", str(project),
              "--capability", str(seed), "--run-ts", "g1"]
    env = {**os.environ, "PYTHONPATH": str(CORE)}
    r = subprocess.run([sys.executable, str(BASELINE_RUN), *common],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    run_dir = Path(json.loads(r.stdout)["run_dir"])
    assert (run_dir / "guidance" / "system-prompt" / "SKILL.md").exists()
    assert (run_dir / "guidance" / "diagnose" / "SKILL.md").exists()


# ---- shared project setup for the --resume tests -------------------------

def _baseline_project(tmp_path):
    project = tmp_path / ".capevolve" / "project"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")
    seed = tmp_path / "seed_capability"
    shutil.copytree(EXAMPLE / "capability", seed)
    return project, seed


# ---- --resume on a FINALIZED run: test is sealed, no more search ----------

def _finalized_cli_run(tmp_path, capsys, ts="fin1"):
    from cap_evolve import cli
    os.environ["CAPEVOLVE_SKILLS_DIR"] = str(REPO / "skills")
    project, _seed = _baseline_project(tmp_path)
    spec = project / "capevolve.yaml"
    spec.write_text((REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml")
                    .read_text(encoding="utf-8"), encoding="utf-8")
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", ts, "--max-iterations", "2"])
    assert rc == 0, capsys.readouterr()
    capsys.readouterr()
    run_dir = tmp_path / ".capevolve" / f"run_{ts}"
    assert (run_dir / "final.json").is_file()
    assert json.loads((run_dir / "splits.json").read_text())["test_used"] is True
    return project, spec, run_dir


def _snapshot(run_dir):
    return {
        "candidates": sorted(p.name for p in (run_dir / "candidates").iterdir()),
        "state": json.loads((run_dir / "state.json").read_text()),
        "final": (run_dir / "final.json").read_text(),
        "test_rollouts": sorted(p.name for p in (run_dir / "rollouts" / "test").iterdir()),
        "intake_events": sum(1 for l in (run_dir / "events.jsonl").read_text().splitlines()
                             if l.strip() and json.loads(l).get("kind") == "intake"),
        "steps": sum(1 for l in (run_dir / "events.jsonl").read_text().splitlines()
                     if l.strip() and json.loads(l).get("kind") == "step"),
    }


def test_cli_resume_finalized_run_with_bigger_budget_is_refused(tmp_path, capsys):
    from cap_evolve import cli
    project, spec, run_dir = _finalized_cli_run(tmp_path, capsys)
    before = _snapshot(run_dir)
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "fin1", "--resume", "--max-iterations", "10"])
    assert rc == 2
    out = capsys.readouterr().out
    err = json.loads(out.strip().splitlines()[-1])
    assert err["step"] == "resume"
    assert "finalized" in err["error"] and "sealed" in err["error"]
    assert "new run" in err["error"]
    assert _snapshot(run_dir) == before       # no iteration, no candidate, no test re-score


def test_cli_plain_resume_on_finalized_run_only_regenerates_the_report(tmp_path, capsys):
    from cap_evolve import cli
    project, spec, run_dir = _finalized_cli_run(tmp_path, capsys, ts="fin2")
    before = _snapshot(run_dir)
    (run_dir / "report.md").unlink()
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "fin2", "--resume"])
    assert rc == 0, capsys.readouterr()
    assert (run_dir / "report.md").is_file()
    after = _snapshot(run_dir)
    assert after["candidates"] == before["candidates"]
    assert after["final"] == before["final"]
    assert after["test_rollouts"] == before["test_rollouts"]
    assert after["steps"] == before["steps"]
    assert after["state"]["best_id"] == before["state"]["best_id"]


def test_cli_resume_on_finalized_run_with_tighter_budget_leaves_state_unchanged(tmp_path, capsys):
    from cap_evolve import cli
    project, spec, run_dir = _finalized_cli_run(tmp_path, capsys, ts="fin3")
    before = _snapshot(run_dir)
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "fin3", "--resume", "--max-iterations", "1", "--max-usd", "0.01"])
    assert rc == 0, capsys.readouterr()
    assert _snapshot(run_dir)["state"] == before["state"]


def test_cli_resume_on_finalized_run_does_not_re_add_intake_spend(tmp_path, capsys):
    from cap_evolve import cli
    project, spec, run_dir = _finalized_cli_run(tmp_path, capsys, ts="fin4")
    (project / "intake.json").write_text(json.dumps({"usd": 1.5, "tokens": 10, "seconds": 2.0}),
                                         encoding="utf-8")
    before = _snapshot(run_dir)
    for _ in range(2):
        rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                       "--run-ts", "fin4", "--resume"])
        assert rc == 0, capsys.readouterr()
    after = _snapshot(run_dir)
    assert after["state"] == before["state"]
    assert after["intake_events"] == before["intake_events"]


@pytest.mark.parametrize("old,flag,new,grows", [
    ({"max_iterations": 2}, "max_iterations", 10, True),    # higher
    ({"max_iterations": 2}, "max_iterations", 0, True),     # 0 = no limit over a set limit
    ({"max_iterations": 2}, "max_iterations", 2, False),    # equal
    ({"max_iterations": 2}, "max_iterations", 1, False),    # lower
    ({"max_usd": 0.0}, "max_usd", 5.0, False),              # old 0 never grows
    ({"stall": 2}, "stall", 0, True),                       # 0 over a set stall
    ({"stop_at_reward": 0.5}, "stop_at_reward", 0.9, True),
])
def test_budget_growth_rules(old, flag, new, grows):
    from types import SimpleNamespace
    from cap_evolve import Budget, cli
    got = cli._budget_growth(Budget(**old), SimpleNamespace(**{flag: new}))
    assert bool(got) is grows


def _report_module():
    import importlib.util
    scripts = REPO / "skills" / "phases" / "report" / "scripts"
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location("report_run_t60", scripts / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, scripts


def test_report_names_whose_test_score_it_is_when_best_moved_after_finalize(tmp_path):
    import contextlib
    import io
    from cap_evolve import Budget, RunDir
    rd = RunDir.create(tmp_path / ".capevolve", ts="moved", budget=Budget())
    rd.set_best("cand_0002")
    (rd.root / "final.json").write_text(json.dumps({
        "test": {"reward": 0.0, "pass_k": {"1": 0.0}}, "best_id": "seed",
        "baseline_id": "seed", "test_baseline": {"reward": 0.0}, "test_delta": 0.0}),
        encoding="utf-8")
    mod, scripts = _report_module()
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            assert mod.main(["--run-dir", str(rd.root), "--no-dashboard"]) == 0
    finally:
        sys.path.remove(str(scripts))
    summary = json.loads(buf.getvalue())
    assert summary["best_id"] == "cand_0002"
    assert summary["test_candidate_id"] == "seed" and summary["test_is_best"] is False
    assert summary["val_test_gap"] is None
    md = (rd.root / "report.md").read_text()
    assert "belongs to `seed`" in md
    assert "Held-out test (`seed`, NOT the current best)" in md
    assert "overfitting" not in md


GEPA_RUN = REPO / "skills" / "algorithms" / "gepa" / "scripts" / "run.py"


def test_baseline_resume_unknown_run_ts_fails_without_creating_a_run(tmp_path):
    project, seed = _baseline_project(tmp_path)
    base = tmp_path / ".capevolve"
    env = {**os.environ, "PYTHONPATH": str(CORE)}
    r = subprocess.run([sys.executable, str(BASELINE_RUN), "--base", str(base),
                        "--project", str(project), "--capability", str(seed),
                        "--run-ts", "nosuch", "--resume"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1
    err = json.loads(r.stderr.strip().splitlines()[-1])
    assert err["step"] == "resume" and "run_nosuch" in err["error"]
    assert not (base / "run_nosuch").exists()


def test_cli_resume_unknown_run_ts_fails_and_names_existing_runs(tmp_path, capsys):
    from cap_evolve import cli
    os.environ["CAPEVOLVE_SKILLS_DIR"] = str(REPO / "skills")
    project, _seed = _baseline_project(tmp_path)
    spec = project / "capevolve.yaml"
    spec.write_text((REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml")
                    .read_text(encoding="utf-8"), encoding="utf-8")
    base = tmp_path / ".capevolve"
    from cap_evolve import Budget, RunDir
    RunDir.create(base, ts="real1", budget=Budget(max_iterations=1))
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "nosuch", "--resume"])
    assert rc == 1
    cap = capsys.readouterr()
    out = cap.out
    err = json.loads(out.strip().splitlines()[-1])
    assert err["step"] == "resume"
    assert "run_nosuch" in err["error"] and str(base) in err["error"]
    assert "run_real1" in err["error"]
    assert not (base / "run_nosuch").exists()
    # Also printed plainly to stderr, like the other pre-run checks.
    assert err["error"] in cap.err


def test_baseline_existing_run_ts_without_resume_fails_plainly(tmp_path):
    project, seed = _baseline_project(tmp_path)
    base = tmp_path / ".capevolve"
    env = {**os.environ, "PYTHONPATH": str(CORE)}
    common = [sys.executable, str(BASELINE_RUN), "--base", str(base),
              "--project", str(project), "--capability", str(seed), "--run-ts", "dup1"]
    r1 = subprocess.run(common, capture_output=True, text=True, env=env)
    assert r1.returncode == 0, r1.stderr
    r2 = subprocess.run(common, capture_output=True, text=True, env=env)
    assert r2.returncode != 0
    assert "Traceback" not in r2.stderr and "FileExistsError" not in r2.stderr
    err = json.loads(r2.stderr.strip().splitlines()[-1])
    assert "run_dup1 already exists" in err["error"] and str(base) in err["error"]
    assert "--resume" in err["error"]
    # --resume on the same run still reopens it.
    r3 = subprocess.run([*common, "--resume"], capture_output=True, text=True, env=env)
    assert r3.returncode == 0, r3.stderr
    assert json.loads(r3.stdout)["resumed"] is True


def test_cli_existing_run_ts_without_resume_fails_plainly(tmp_path, capsys):
    from cap_evolve import cli
    os.environ["CAPEVOLVE_SKILLS_DIR"] = str(REPO / "skills")
    project, _seed = _baseline_project(tmp_path)
    spec = project / "capevolve.yaml"
    spec.write_text((REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml")
                    .read_text(encoding="utf-8"), encoding="utf-8")
    base = tmp_path / ".capevolve"
    from cap_evolve import Budget, RunDir
    RunDir.create(base, ts="dup2", budget=Budget(max_iterations=1))
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "dup2"])
    assert rc != 0
    cap = capsys.readouterr()
    assert "Traceback" not in cap.out + cap.err
    err = json.loads(cap.out.strip().splitlines()[-1])
    assert err["step"] == "run_ts"
    assert "run_dup2 already exists" in err["error"] and str(base) in err["error"]
    assert "--resume" in err["error"]


def test_existing_run_error_helper(tmp_path):
    from cap_evolve.rundir import existing_run_error
    assert existing_run_error(tmp_path, None) is None
    assert existing_run_error(tmp_path, "x") is None
    (tmp_path / "run_x").mkdir()
    (tmp_path / "run_x" / "state.json").write_text("{}", encoding="utf-8")
    assert "run_x already exists" in existing_run_error(tmp_path, "x")


def test_torn_run_dir_helpers_agree_with_create_exist_ok(tmp_path):
    from cap_evolve import RunDir
    from cap_evolve.rundir import existing_run_error, missing_resume_error
    (tmp_path / "run_torn").mkdir()
    # --resume may continue it: RunDir.create(exist_ok=True) starts a fresh state there
    assert missing_resume_error(tmp_path, "torn") is None
    msg = existing_run_error(tmp_path, "torn")
    assert "no state.json" in msg and "--resume" in msg and "already exists" not in msg
    RunDir.create(tmp_path, ts="torn", exist_ok=True)
    assert (tmp_path / "run_torn" / "state.json").is_file()
    # a dir that is not there at all is still refused
    assert "no run named run_gone" in missing_resume_error(tmp_path, "gone")


def test_baseline_torn_run_dir_fresh_refused_resume_continues(tmp_path):
    project, seed = _baseline_project(tmp_path)
    base = tmp_path / ".capevolve"
    (base / "run_torn").mkdir(parents=True)
    env = {**os.environ, "PYTHONPATH": str(CORE)}
    common = [sys.executable, str(BASELINE_RUN), "--base", str(base),
              "--project", str(project), "--capability", str(seed), "--run-ts", "torn"]
    r1 = subprocess.run(common, capture_output=True, text=True, env=env)
    assert r1.returncode == 1 and "Traceback" not in r1.stderr
    err = json.loads(r1.stderr.strip().splitlines()[-1])
    assert "no state.json" in err["error"] and "--resume" in err["error"]
    r2 = subprocess.run([*common, "--resume"], capture_output=True, text=True, env=env)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout)["run_dir"].endswith("run_torn")
    assert (base / "run_torn" / "state.json").is_file()
    assert (base / "run_torn" / "baseline.json").is_file()


def test_cli_torn_run_dir_without_resume_points_at_resume(tmp_path, capsys):
    from cap_evolve import cli
    os.environ["CAPEVOLVE_SKILLS_DIR"] = str(REPO / "skills")
    project, _seed = _baseline_project(tmp_path)
    spec = project / "capevolve.yaml"
    spec.write_text((REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml")
                    .read_text(encoding="utf-8"), encoding="utf-8")
    base = tmp_path / ".capevolve"
    (base / "run_torn2").mkdir(parents=True)
    rc = cli.main(["run", "--spec", str(spec), "--project", str(project), "--dashboard", "off",
                   "--run-ts", "torn2"])
    assert rc == 1
    err = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "no state.json" in err["error"] and "--resume" in err["error"]


_BAD_GEPA_STATES = {"truncated": '{"lineage":', "not_an_object": "[]",
                    "not_utf8": b"\xff\xfe{}"}


@pytest.mark.parametrize("kind", sorted(_BAD_GEPA_STATES))
def test_gepa_resume_corrupt_state_stops_with_clear_error(tmp_path, kind):
    run_dir, _ = _gepa_run(tmp_path, "grbad", max_metric_calls=200, max_iterations=2)
    state = run_dir.root / "gepa_state.json"
    bad = _BAD_GEPA_STATES[kind]
    state.write_bytes(bad if isinstance(bad, bytes) else bad.encode())

    # In-process: a plain GepaStateError naming the file and the way out, never a
    # silent seed-only pool (that would drop the saved lineage without a word). It
    # is a normal exception, not SystemExit, so in-process callers can catch it.
    from cap_evolve.gepa import GepaStateError
    with pytest.raises(GepaStateError) as ei:
        _gepa_run(tmp_path, "grbad", resume=True, max_metric_calls=200, max_iterations=4)
    assert isinstance(ei.value, Exception)
    assert not isinstance(ei.value, SystemExit)
    msg = str(ei.value)
    assert str(state) in msg and "--resume" in msg
    assert "delete" in msg or "restore" in msg

    # As a process (the gepa skill's run.py): exit 1, the message, no traceback.
    project = tmp_path / "proj"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")
    optimizer = (f"python3 {MOCK_RUN} --name mock --workdir {{workdir}} "
                 f"--prompt {{prompt}}")
    proc = subprocess.run(
        [sys.executable, str(GEPA_RUN), "--run-dir", str(run_dir.root),
         "--project", str(project), "--optimizer", optimizer, "--resume",
         "--max-iterations", "2", "--max-merges", "0"],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr
    assert str(state) in proc.stderr and "Restore that file" in proc.stderr
