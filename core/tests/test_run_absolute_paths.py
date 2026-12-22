"""`cap-evolve run` prints absolute run_dir (and dashboard) paths, so a caller in any
folder can use them (the agent-optimize SKILL does `R="<run_dir from the handoff>"`)."""

import json
import os
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
TEMPLATE_SPEC = REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml"


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_CORE", str(CORE))
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(REPO / "skills"))
    monkeypatch.setenv("CAPEVOLVE_TOY_DATA", str(EXAMPLE))
    monkeypatch.setenv("CAPEVOLVE_MOCK_SCRIPT", str(EXAMPLE / "mock_script.json"))


def _project(tmp_path, agent):
    sub = tmp_path / "sub"
    project = sub / ".capevolve" / "project"
    (project / "adapters").mkdir(parents=True)
    shutil.copy(EXAMPLE / "adapter.py", project / "adapters" / "adapter.py")
    shutil.copytree(EXAMPLE / "capability", sub / "seed_capability")
    text = TEMPLATE_SPEC.read_text(encoding="utf-8")
    if agent:
        text = text.replace("algorithm_skill: hill-climb", "algorithm_skill: agent-optimize")
        text = text.replace("orchestration_mode: deterministic", "orchestration_mode: agent")
    (project / "capevolve.yaml").write_text(text, encoding="utf-8")
    return project


def _final(text):
    """The final JSON object: the text from the last line that is exactly '{'."""
    lines = text.rstrip().splitlines()
    start = max(i for i, ln in enumerate(lines) if ln == "{") if "{" in lines else len(lines) - 1
    return json.loads("\n".join(lines[start:]))


def test_agent_handoff_run_dir_is_absolute(tmp_path, capsys, monkeypatch, _env):
    from cap_evolve import cli
    project = _project(tmp_path, agent=True)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["run", "--project", str(project), "--dashboard", "off", "--run-ts", "ab"]) == 0
    out = _final(capsys.readouterr().out)
    assert out["mode"] == "agent"
    assert os.path.isabs(out["run_dir"])
    assert (Path(out["run_dir"]) / "state.json").is_file()


def test_final_json_run_dir_and_dashboard_are_absolute(tmp_path, capsys, monkeypatch, _env):
    from cap_evolve import cli
    project = _project(tmp_path, agent=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["run", "--project", str(project), "--dashboard", "report-only",
                     "--run-ts", "det"]) == 0
    out = _final(capsys.readouterr().out)
    assert os.path.isabs(out["run_dir"]) and Path(out["run_dir"]).is_dir()
    assert os.path.isabs(out["dashboard"]) and Path(out["dashboard"]).is_file()


def test_final_json_keeps_indent_2(tmp_path, capsys, monkeypatch, _env):
    from cap_evolve import cli
    project = _project(tmp_path, agent=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["run", "--project", str(project), "--dashboard", "off", "--run-ts", "ind"]) == 0
    out = capsys.readouterr().out.rstrip()
    final = _final(out)
    assert out.endswith(json.dumps(final, indent=2))


def test_stray_line_before_json_is_printed_unchanged(tmp_path, capsys, monkeypatch, _env):
    import subprocess
    from cap_evolve import cli
    project = _project(tmp_path, agent=False)
    monkeypatch.chdir(tmp_path)
    real = subprocess.run
    stray = 'stray line\n[{"run_dir": ".capevolve/run_st"}]\n{"run_dir": ".capevolve/run_st"}\n'

    def fake(cmd, *a, **k):
        proc = real(cmd, *a, **k)
        if isinstance(cmd, list) and len(cmd) > 1 and "report" in str(cmd[1]):
            proc.stdout = stray
        return proc

    monkeypatch.setattr(subprocess, "run", fake)
    assert cli.main(["run", "--project", str(project), "--dashboard", "off", "--run-ts", "st"]) == 0
    assert capsys.readouterr().out.endswith(stray + "\n")
