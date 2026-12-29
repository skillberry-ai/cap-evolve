"""#1042: ``final.json["optimizer"]["ablation"]`` must record the resolved ablation
switches that produced the sealed result, both for stock defaults and for a spec
that changes one switch. ``optimizer_config.resolve`` was already called at
act.py/digest.py/ablate.py, but nothing put its result into ``final.json`` —
``harness.finalize`` is the ONE place that file is written, so that is where it
belongs.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from cap_evolve import Rollout, Score, Task, harness
from cap_evolve import optimizer_config
from cap_evolve.skillcheck import temp_run_dir

_S = Path(__file__).resolve().parents[2] / "skills" / "algorithms" / "agent-optimize" / "scripts"


class _Adapter:
    def tasks(self, split):
        return [Task(id=t, input={}) for t in ("a", "b", "c", "d")]

    def run_target(self, task, ctx, *, seed=0):
        return Rollout(task_id=task.id, output="ok")

    def score(self, task, rollout):
        return Score(task_id=task.id, reward=1.0)

    def materialize(self, candidate_dir):
        return {}


def _finalize(tmp_path, spec=None):
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")  # finalize's train/val bookend reads run_dir.best_id's candidate dir
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    return harness.finalize(_Adapter(), run_dir=rd, best_dir=best, spec=spec)


def test_finalize_records_stock_default_ablation(tmp_path):
    payload = _finalize(tmp_path)
    assert payload["optimizer"]["ablation"] == optimizer_config.resolve(None)


def test_finalize_records_ablation_from_spec(tmp_path):
    spec = {"optimizer": {"ablation": {"smart_merge": False}}}
    payload = _finalize(tmp_path, spec=spec)
    resolved = optimizer_config.resolve(spec)
    assert resolved["smart_merge"] is False  # fixture sanity: the switch really changed
    assert payload["optimizer"]["ablation"] == resolved


def test_finalize_reports_the_switches_the_loop_actually_ran_with(tmp_path, monkeypatch):
    """A pinned-at-baseline snapshot was tried and dropped (#1042 follow-up): no step of the
    loop (act.py, digest.py, merge_n.py, ...) reads such a pin, they all resolve live, so a
    pin only records what the baseline process saw — not what the run's iterations, or
    finalize's own process, actually ran with. In agent mode the docs tell the agent to
    `export CAPEVOLVE_ACTIVE_EVAL=1` (or similar) in its own shell AFTER baseline; that same
    shell then also runs finalize. finalize must report what that shell's env resolves to,
    which is what the loop ran with."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    # The agent exports this in its own shell after baseline; the loop's own live resolves
    # (ctx.cfg, digest.py, ...) see it from here on, and so does finalize in that same shell.
    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "0")

    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert payload["optimizer"]["ablation"]["smart_merge"] is False, (
        "finalize must report what its own process's env actually resolves to")


def test_finalize_flags_ablation_mixed_when_a_loop_step_saw_a_different_vector(tmp_path):
    """#1042 round 2: finalize only knows its OWN process's env. ``host.py``'s fallback
    seal runs ``measure.py`` in the host's env, and an agent's Bash-call `export` does not
    survive to the next call either — so a loop step (act.py, digest.py, round.py, ...) can
    resolve a different vector than the process that seals. Each one logs what it saw via
    ``optimizer_config.record``; finalize must flag a mismatch, not silently hide it."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    # What a loop step saw while CAPEVOLVE_ACTIVE_EVAL=1 was exported in its own Bash call.
    loop_cfg = optimizer_config.resolve({"optimizer": {"ablation": {"active_eval": True}}})
    optimizer_config.record(rd, loop_cfg)

    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)  # this process: defaults
    assert payload["optimizer"]["ablation"]["active_eval"] is False
    assert payload["optimizer"].get("ablation_mixed") == [loop_cfg], (
        "a loop step saw a different vector than the sealing process; it must be flagged")


def test_finalize_omits_ablation_mixed_when_every_logged_step_agrees(tmp_path):
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    optimizer_config.record(rd, optimizer_config.resolve(None))  # a loop step saw the same defaults

    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert "ablation_mixed" not in payload["optimizer"]


def test_finalize_validates_ablation_before_burning_the_seal(tmp_path, monkeypatch):
    """A bad CAPEVOLVE_* value raises inside optimizer_config.resolve(). That must happen
    BEFORE begin_test_attempt()/test is scored, so a retry after fixing the env is not
    refused as a second look at the sealed test split."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "maybe")
    try:
        harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
        assert False, "expected the bad env value to raise"
    except ValueError:
        pass
    assert not (rd.root / "final.json").exists()

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "1")  # fix the env, then retry
    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert payload["optimizer"]["ablation"]["smart_merge"] is True


def test_complete_finalize_records_ablation(tmp_path, monkeypatch):
    """act.py's crash-recovery complete_finalize (used when a finalize attempt died after
    scoring test but before final.json was written) must also record the resolved ablation
    switches, and report what THIS process's ctx.cfg resolved to — untested before this
    (#1042)."""
    if str(_S) not in sys.path:
        sys.path.insert(0, str(_S))
    import act

    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    # Simulate a finalize attempt that scored test (FINAL rollouts on disk) but crashed
    # before writing final.json / committing the seal.
    harness.evaluate_candidate(_Adapter(), best, run_dir=rd, split="test", n_trials=1, tag="FINAL", _finalize=True)

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "0")

    class _Ctx:
        run_dir = rd
        spec = None
        cfg = optimizer_config.resolve(None)

    payload = act.complete_finalize(_Ctx(), {})
    assert payload["optimizer"]["ablation"] == _Ctx.cfg
    assert payload["optimizer"]["ablation"]["smart_merge"] is False


def test_complete_finalize_flags_ablation_mixed(tmp_path, monkeypatch):
    """Same drift-flagging as harness.finalize (#1042 round 2), for the crash-recovery path."""
    if str(_S) not in sys.path:
        sys.path.insert(0, str(_S))
    import act

    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    harness.evaluate_candidate(_Adapter(), best, run_dir=rd, split="test", n_trials=1, tag="FINAL", _finalize=True)

    loop_cfg = optimizer_config.resolve({"optimizer": {"ablation": {"active_eval": True}}})
    optimizer_config.record(rd, loop_cfg)  # a loop step saw a different vector

    class _Ctx:
        run_dir = rd
        spec = None
        cfg = optimizer_config.resolve(None)

    payload = act.complete_finalize(_Ctx(), {})
    assert payload["optimizer"]["ablation_mixed"] == [loop_cfg]


# ---- cross-process: the iteration and the seal run in DIFFERENT processes --------------------

import json as _json
import os as _os
import subprocess as _subprocess
import textwrap as _textwrap

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
_ADAPTER_SRC = _textwrap.dedent('''
    from cap_evolve import Rollout, Score, Task
    class Adapter:
        def tasks(self, split): return [Task(id=t, input={}) for t in ("a", "b", "c", "d")]
        def run_target(self, task, ctx, *, seed=0): return Rollout(task_id=task.id, output="ok")
        def score(self, task, r): return Score(task_id=task.id, reward=1.0)
        def materialize(self, d): return {}
''')


def _run_py(code: str, env_extra: dict) -> str:
    env = {k: v for k, v in _os.environ.items() if not k.startswith("CAPEVOLVE_")}
    env.update(env_extra, PYTHONPATH=str(_CORE))
    p = _subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr[-2000:]
    return p.stdout.strip().splitlines()[-1]


def test_seal_in_another_process_reports_what_the_loop_ran(tmp_path):
    """#1042 round 2 (R1's finding): an iteration step and the seal run in DIFFERENT
    processes — host.py's fallback seal runs measure.py in the host's env, and an agent's
    Bash-call `export` does not survive to its next call either. final.json must report
    the loop's switches (via ablation_mixed), not silently just its own process's."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    rd.candidate_dir("seed").mkdir(parents=True)
    (tmp_path / "ad.py").write_text(_ADAPTER_SRC, encoding="utf-8")

    # 1) an iteration step in the agent's Bash call, with the documented export.
    ran = _run_py(
        f"import sys; sys.path.insert(0, {str(_S)!r}); import digest, json\n"
        f"from cap_evolve import RunDir\n"
        f"from cap_evolve import optimizer_config as oc\n"
        f"digest.build(RunDir.open({str(rd.root)!r}))\n"
        f"print(json.dumps(oc.resolve(None)))",
        {"CAPEVOLVE_ACTIVE_EVAL": "1"})
    ran = _json.loads(ran)
    assert ran["active_eval"] is True  # fixture sanity: the export really changed it

    # 2) the seal, in a clean process/env (host.py's fallback seal, or a later Bash call).
    _run_py(
        f"import sys; sys.path.insert(0, {str(tmp_path)!r}); import ad\n"
        f"from cap_evolve import RunDir, harness\n"
        f"rd = RunDir.open({str(rd.root)!r})\n"
        f"harness.finalize(ad.Adapter(), run_dir=rd, best_dir=rd.candidate_dir('seed'))\n"
        f"print('ok')", {})

    fin = _json.loads((rd.root / "final.json").read_text(encoding="utf-8"))
    optimizer = fin.get("optimizer") or {}
    reported = optimizer.get("ablation", {}).get("active_eval")
    mixed = optimizer.get("ablation_mixed") or []
    assert reported == ran["active_eval"] or any(v.get("active_eval") for v in mixed), (
        f"loop ran active_eval={ran['active_eval']}, final.json reports {reported}, "
        f"and ablation_mixed does not record it either: {optimizer}")


# ---- spec= pass-through in the CLI scripts (finalize/scripts/run.py, measure.py) --------------

def _cli_project(tmp_path):
    project = tmp_path / "project"
    (project / "adapters").mkdir(parents=True)
    # 8 tasks so a 0.5/0.25/0.25 ratio split leaves val and test non-empty.
    (project / "adapters" / "adapter.py").write_text(_textwrap.dedent('''
        from cap_evolve import Rollout, Score, Task
        class Adapter:
            def tasks(self, split):
                return [Task(id=t, input={}) for t in ("a", "b", "c", "d", "e", "f", "g", "h")]
            def run_target(self, task, ctx, *, seed=0):
                return Rollout(task_id=task.id, output="ok")
            def score(self, task, r):
                return Score(task_id=task.id, reward=1.0)
            def materialize(self, d):
                return {}
    '''), encoding="utf-8")
    cap = tmp_path / "seed_capability"
    cap.mkdir()
    (cap / "SKILL.md").write_text("seed\n", encoding="utf-8")
    spec = project / "capevolve.yaml"
    spec.write_text("orchestration_mode: deterministic\n"
                    "optimizer:\n  ablation:\n    smart_merge: false\n", encoding="utf-8")
    return project, cap, spec


def _run_baseline_cli(tmp_path, project, cap, spec, run_ts):
    script = _REPO / "skills" / "phases" / "baseline" / "scripts" / "run.py"
    env = {**_os.environ, "PYTHONPATH": str(_CORE)}
    p = _subprocess.run(
        [sys.executable, str(script), "--base", str(tmp_path / ".capevolve"), "--project", str(project),
         "--capability", str(cap), "--spec", str(spec), "--run-ts", run_ts],
        capture_output=True, text=True, cwd=tmp_path, env=env)
    assert p.returncode == 0, p.stderr[-1500:]
    return tmp_path / ".capevolve" / f"run_{run_ts}"


def test_finalize_phase_script_passes_spec_through(tmp_path):
    """finalize/scripts/run.py:46 passes ``spec=spec`` to harness.finalize — untested
    before this (R1's suggestion): if the kwarg were ever dropped, final.json would
    silently show the ablation defaults and every other test would still pass."""
    project, cap, spec = _cli_project(tmp_path)
    run_dir = _run_baseline_cli(tmp_path, project, cap, spec, "fin")

    script = _REPO / "skills" / "phases" / "finalize" / "scripts" / "run.py"
    env = {**_os.environ, "PYTHONPATH": str(_CORE)}
    p = _subprocess.run(
        [sys.executable, str(script), "--run-dir", str(run_dir), "--project", str(project)],
        capture_output=True, text=True, cwd=tmp_path, env=env)
    assert p.returncode == 0, p.stderr[-1500:]
    fin = _json.loads((run_dir / "final.json").read_text(encoding="utf-8"))
    assert fin["optimizer"]["ablation"]["smart_merge"] is False


def test_measure_script_passes_spec_through(tmp_path):
    """measure.py:342 passes ``spec=spec`` to harness.finalize — same untested gap as
    finalize/scripts/run.py, for agent-optimize's own sealing path."""
    project, cap, spec = _cli_project(tmp_path)
    run_dir = _run_baseline_cli(tmp_path, project, cap, spec, "meas")

    script = _S / "measure.py"
    env = {**_os.environ, "PYTHONPATH": str(_CORE)}
    p = _subprocess.run(
        [sys.executable, str(script), "--run-dir", str(run_dir), "--project", str(project), "--train", "off"],
        capture_output=True, text=True, cwd=tmp_path, env=env)
    assert p.returncode == 0, p.stderr[-1500:]
    fin = _json.loads((run_dir / "final.json").read_text(encoding="utf-8"))
    assert fin["optimizer"]["ablation"]["smart_merge"] is False
