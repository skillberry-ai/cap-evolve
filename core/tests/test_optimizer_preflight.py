"""An optimizer that cannot run must stop the run early, say so, and leave the test split sealed."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from cap_evolve import cli, harness

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"


def _toy(tmp_path, optimizer, **extra_env):
    import shutil
    example = REPO / "benchmarks" / "toy" / "examples" / "calc"
    proj = tmp_path / ".capevolve" / "project"
    (proj / "adapters").mkdir(parents=True)
    shutil.copy(example / "adapter.py", proj / "adapters" / "adapter.py")
    shutil.copytree(example / "capability", tmp_path / "seed_capability")
    spec = (REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml").read_text(encoding="utf-8")
    spec = re.sub(r"(?m)^(\s*)optimizer_skill:.*$", rf"\1optimizer_skill: {optimizer}", spec)
    assert re.search(r"(?m)^stall: 2\b", spec)   # keep the scaffold default: stall must not beat OptimizerBroken
    (proj / "capevolve.yaml").write_text(spec, encoding="utf-8")
    env = dict(os.environ)
    env.update(PYTHONPATH=str(CORE), CAPEVOLVE_CORE=str(CORE), CAPEVOLVE_SKILLS_DIR=str(REPO / "skills"),
               CAPEVOLVE_TOY_DATA=str(example), CAPEVOLVE_MOCK_SCRIPT=str(example / "mock_script.json"),
               **extra_env)
    return proj, env


def _run(proj, env):
    return subprocess.run([sys.executable, "-m", "cap_evolve.cli", "run", "--project", str(proj),
                           "--run-ts", "t", "--dashboard", "off"],
                          capture_output=True, text=True, env=env, timeout=600)


def _events(tmp_path):
    p = tmp_path / ".capevolve" / "run_t" / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_unknown_optimizer_stops_before_any_run(tmp_path):
    proj, env = _toy(tmp_path, "claude-cod")
    proc = _run(proj, env)
    assert proc.returncode != 0
    assert "claude-cod" in proc.stderr and "claude-code" in proc.stderr
    assert not (tmp_path / ".capevolve" / "run_t").exists()   # no baseline, nothing spent


def test_optimizer_failing_three_times_stops_before_finalize(tmp_path):
    proj, env = _toy(tmp_path, "generic",
                     CAPEVOLVE_OPTIMIZER_CMD=f"{sys.executable} -c 'import sys; sys.exit(3)'")
    proc = _run(proj, env)
    assert proc.returncode != 0
    assert "optimizer failed 3 times in a row" in proc.stderr
    names = [e.get("kind") for e in _events(tmp_path)]
    assert "optimizer_broken" in names
    assert "finalize" not in names
    assert not (tmp_path / ".capevolve" / "run_t" / "final.json").exists()
    assert "stall" not in " ".join(str(n) for n in names)
    evals = [e for e in _events(tmp_path) if e.get("kind") == "evaluate"]
    assert sorted(e.get("split") for e in evals) == ["train", "val"], evals   # only the seed baseline
    assert not [e for e in evals if e.get("split") == "test"]
    assert names.count("step_indecisive") == 2          # failures 1-2 are indecisive, not rejects; the 3rd stops the run


class _FakeRun:
    def __init__(self):
        self.events = []

    def log_event(self, name, **kw):
        self.events.append(name)


def test_one_failure_then_success_keeps_going():
    rd = _FakeRun()
    harness.note_optimizer_outcome(rd, "c1", "boom")
    harness.note_optimizer_outcome(rd, "c2", "boom")
    harness.note_optimizer_outcome(rd, "c3", None)            # success resets the count
    harness.note_optimizer_outcome(rd, "c4", "boom")
    harness.note_optimizer_outcome(rd, "c5", "boom")
    with pytest.raises(harness.OptimizerBroken, match="boom"):
        harness.note_optimizer_outcome(rd, "c6", "boom")
    assert rd.events == ["optimizer_broken"]


def test_doctor_fails_an_unknown_optimizer_and_lists_the_known_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, "nosuch")
    row = next(r for r in cli._doctor_checks(proj) if r["name"] == "optimizer")
    assert row["status"] == "fail"
    assert "claude-code" in row["fix"]


def test_init_refuses_an_unknown_optimizer(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj = tmp_path / "proj"
    rc = cli.main(["init", "--project", str(proj), "--optimizer", "nosuch", "--yes"])
    assert rc != 0
    assert not (proj / "capevolve.yaml").exists()


def _agent_mode(proj):
    p = proj / "capevolve.yaml"
    p.write_text(re.sub(r"(?m)^orchestration_mode:.*$", "orchestration_mode: agent",
                        p.read_text(encoding="utf-8")), encoding="utf-8")


def _empty_path_env(tmp_path, env):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    return dict(env, PATH=str(empty))


def test_agent_mode_without_driver_skips_the_optimizer_check(tmp_path):
    proj, env = _toy(tmp_path, "claude-code")
    _agent_mode(proj)
    proc = _run(proj, _empty_path_env(tmp_path, env))      # no `claude` on PATH
    assert "optimizer-preflight" not in proc.stdout
    assert "needs `claude`" not in proc.stderr


def test_deterministic_mode_still_refuses_a_missing_optimizer(tmp_path):
    proj, env = _toy(tmp_path, "claude-code")
    proc = _run(proj, _empty_path_env(tmp_path, env))
    assert proc.returncode != 0
    assert "needs `claude`" in proc.stderr


def _preflight_names(tmp_path, monkeypatch, driver, optimizer="claude-code"):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, optimizer)
    _agent_mode(proj)
    seen = []

    def fake(name, skills_dir):
        seen.append(name)
        return f"{name} missing" if name == "no-such-driver" else "stop here"
    monkeypatch.setattr(cli, "_optimizer_problem", fake)
    args = ["run", "--project", str(proj), "--run-ts", "t", "--dashboard", "off"]
    if driver:
        args += ["--agent-driver", driver]
    rc = cli.main(args)
    return rc, seen


def test_agent_driver_is_the_program_checked(tmp_path, monkeypatch, capsys):
    rc, seen = _preflight_names(tmp_path, monkeypatch, "no-such-driver")
    assert rc == 1 and seen == ["no-such-driver"]
    assert "no-such-driver missing" in capsys.readouterr().err


def test_agent_driver_present_ignores_a_missing_optimizer_skill(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, env = _toy(tmp_path, "claude-code")
    _agent_mode(proj)
    # the real check on the driver passes (python is always on PATH), so only claude-code is "missing"
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", "true")
    assert cli._optimizer_problem("generic", REPO / "skills") is None
    rc, seen = _preflight_names(tmp_path / "x", monkeypatch, "generic")
    assert seen == ["generic"]


def _set_algo(proj, algo):
    p = proj / "capevolve.yaml"
    p.write_text(re.sub(r"(?m)^algorithm_skill:.*$", f"algorithm_skill: {algo}",
                        p.read_text(encoding="utf-8")), encoding="utf-8")


def _driver_run(tmp_path, monkeypatch, algo, driver):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, "claude-code")
    _agent_mode(proj)
    _set_algo(proj, algo)
    monkeypatch.setattr(cli, "_optimizer_problem", lambda name, sd: "stop here")
    args = ["run", "--project", str(proj), "--run-ts", "t", "--dashboard", "off"]
    if driver:
        args += ["--agent-driver", "generic"]
    return cli.main(args), proj


def test_agent_driver_with_another_algorithm_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_optimizer_problem", lambda name, sd: None)
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, "claude-code")
    _agent_mode(proj)
    _set_algo(proj, "gepa")
    rc = cli.main(["run", "--project", str(proj), "--run-ts", "t", "--dashboard", "off",
                   "--agent-driver", "generic"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert rc == 2 and out["step"] == "algorithm-preflight"
    assert "drives agent-optimize only" in out["error"]
    assert not (tmp_path / ".capevolve" / "run_t").exists()


def test_agent_driver_with_agent_optimize_passes_the_algorithm_check(tmp_path, monkeypatch, capsys):
    rc, _ = _driver_run(tmp_path, monkeypatch, "agent-optimize", True)
    assert rc == 1                                   # got past the algorithm check, stopped at the stubbed optimizer
    assert "algorithm-preflight" not in capsys.readouterr().out


def test_agent_mode_without_driver_is_not_refused_for_gepa(tmp_path, monkeypatch, capsys):
    rc, _ = _driver_run(tmp_path, monkeypatch, "gepa", False)
    assert "algorithm-preflight" not in capsys.readouterr().out


# ---- #1078 r1 ----

def test_custom_registry_is_the_one_preflight_reads(tmp_path, monkeypatch):
    reg = tmp_path / "reg.yaml"
    reg.write_text('my-opt:\n  command_template: "python3 -c pass"\n'
                   'claude-code:\n  command_template: "no-such-binary-xyz {prompt_text}"\n',
                   encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    sd = REPO / "skills"
    assert cli._optimizer_problem("my-opt", sd) is None
    assert "no-such-binary-xyz" in cli._optimizer_problem("claude-code", sd)


def test_variable_rows_name_the_missing_variable(monkeypatch):
    sd = REPO / "skills"
    monkeypatch.delenv("CAPEVOLVE_GENERIC_CMD", raising=False)
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_CMD", raising=False)
    reg = cli._optimizer_registry(sd).read_text(encoding="utf-8")
    var = re.search(r'generic:.*?command_template:\s*"\$\{(\w+)\}"', reg, re.S).group(1)
    monkeypatch.delenv(var, raising=False)
    assert f"${var}" in cli._optimizer_problem("generic", sd)
    monkeypatch.setenv(var, "true")
    assert cli._optimizer_problem("generic", sd) is None


def test_conductor_engine_checks_optimizer_skill(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, "claude-cod")
    _agent_mode(proj)
    p = proj / "capevolve.yaml"
    p.write_text(p.read_text(encoding="utf-8") + "\nao_engine: conductor\n", encoding="utf-8")
    rc = cli.main(["run", "--project", str(proj), "--run-ts", "t", "--dashboard", "off"])
    assert rc == 1 and "optimizer-preflight" in capsys.readouterr().out
    assert not (tmp_path / ".capevolve" / "run_t").exists()


def test_algorithm_message_names_the_algorithm(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_optimizer_problem", lambda name, sd: None)
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, "claude-code")
    _agent_mode(proj)
    _set_algo(proj, "gepa")
    cli.main(["run", "--project", str(proj), "--run-ts", "t", "--dashboard", "off",
              "--agent-driver", "generic"])
    err = json.loads(capsys.readouterr().out.strip().splitlines()[0])["error"]
    assert "<algo>" not in err and "gepa" in err and "--agent-driver" in err


# ---- #1078: doctor reuses run's optimizer check ----

def _doctor_opt(tmp_path, monkeypatch, optimizer):
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    proj, _ = _toy(tmp_path, optimizer)
    return next(r for r in cli._doctor_checks(proj) if r["name"] == "optimizer")


def test_doctor_accepts_a_variable_optimizer_when_set(tmp_path, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_REGISTRY", raising=False)
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", "python3 -c pass")
    assert _doctor_opt(tmp_path, monkeypatch, "generic")["status"] == "ok"


def test_doctor_fails_a_variable_optimizer_like_run_when_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_REGISTRY", raising=False)
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", "")
    monkeypatch.setenv("CAPEVOLVE_GENERIC_CMD", "")
    row = _doctor_opt(tmp_path, monkeypatch, "generic")
    assert row["status"] == "fail"
    assert row["detail"] == cli._optimizer_problem("generic", REPO / "skills")


def test_doctor_reads_the_custom_registry(tmp_path, monkeypatch):
    reg = tmp_path / "reg.yaml"
    reg.write_text('my-opt:\n  command_template: "python3 -c pass"\n', encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    row = _doctor_opt(tmp_path, monkeypatch, "my-opt")
    assert row["status"] == "ok"
    assert str(reg) in row["detail"]


# ---- #1078 r2: argv0 itself is checked (paths work, like run-optimizer) ----

def _script(path):
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_registry_row_with_a_path_variable(tmp_path, monkeypatch):
    _script(tmp_path / "my_wrapper.sh")
    reg = tmp_path / "reg.yaml"
    reg.write_text('wrap:\n  command_template: "${WRAP_DIR}/my_wrapper.sh {prompt_text}"\n', encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    sd = REPO / "skills"
    monkeypatch.setenv("WRAP_DIR", str(tmp_path))
    assert cli._optimizer_problem("wrap", sd) is None
    monkeypatch.setenv("WRAP_DIR", str(tmp_path / "missing"))
    assert cli._optimizer_problem("wrap", sd)


def test_registry_row_with_a_braceless_variable(tmp_path, monkeypatch):
    _script(tmp_path / "agent.sh")
    reg = tmp_path / "reg.yaml"
    reg.write_text('wrap:\n  command_template: "$WRAP_DIR/agent.sh --workdir {workdir}"\n', encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    sd = REPO / "skills"
    monkeypatch.setenv("WRAP_DIR", str(tmp_path))
    assert cli._optimizer_problem("wrap", sd) is None
    monkeypatch.delenv("WRAP_DIR")
    assert "WRAP_DIR" in cli._optimizer_problem("wrap", sd)


def test_generic_command_given_by_path(tmp_path, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_REGISTRY", raising=False)
    sd = REPO / "skills"
    _script(tmp_path / "my-agent.sh")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", f"{tmp_path}/my-agent.sh --dir {{workdir}}")
    assert cli._optimizer_problem("generic", sd) is None
    spaced = _script(tmp_path / "my agent.sh")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", f"'{spaced}' {{workdir}}")
    assert cli._optimizer_problem("generic", sd) is None
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", f"{tmp_path}/nope.sh {{workdir}}")
    assert cli._optimizer_problem("generic", sd)


def test_doctor_fail_row_for_unset_variable_says_export(tmp_path, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_REGISTRY", raising=False)
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_CMD", "")
    monkeypatch.setenv("CAPEVOLVE_GENERIC_CMD", "")
    row = _doctor_opt(tmp_path, monkeypatch, "generic")
    assert row["status"] == "fail" and "export" in row["fix"]


def test_placeholder_program_is_not_checked_before_run_time(tmp_path, monkeypatch):
    reg = tmp_path / "reg.yaml"
    reg.write_text('myopt:\n  command_template: "{self_dir}/opt.sh --workdir {workdir} --prompt {prompt}"\n',
                   encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    assert cli._optimizer_problem("myopt", REPO / "skills") is None
    assert _doctor_opt(tmp_path, monkeypatch, "myopt")["status"] == "ok"


@pytest.mark.parametrize("tmpl", ["sh -c 'cd \"$1\" && true' _ {workdir}", "sh -c 'true \"$0\"' {workdir}"])
def test_an_unset_variable_inside_an_argument_is_not_refused(tmp_path, monkeypatch, tmpl):
    # #1078 r4: run-optimizer runs these; only the program (the first word) must resolve
    import json
    reg = tmp_path / "reg.yaml"
    reg.write_text("wrap:\n  command_template: " + json.dumps(tmpl) + "\n", encoding="utf-8")
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_REGISTRY", str(reg))
    assert cli._optimizer_problem("wrap", REPO / "skills") is None
