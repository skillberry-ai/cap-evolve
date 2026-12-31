"""The host used to run the agent in the common parent of the run dir and the project: one folder
shared by every run of a project. Its always-on CLAUDE.md named the first run's rejected.jsonl
forever, two runs at once shared every staged file, and because Claude Code also loads CLAUDE.md
from every ancestor of its cwd, every hill-climb iteration in the same base loaded that pointer
too. The agent now works in ``<run>/work``; the lessons it writes there or in any candidate
folder are folded into the run; a pointer an older version left above the run is removed.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOST_DIR = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"
HOST = HOST_DIR / "host.py"


def _env() -> dict:
    return {**os.environ, "PYTHONPATH": str(REPO / "core"), "PYTHONIOENCODING": "utf-8"}


def _host_cli(*argv: str) -> dict:
    out = subprocess.run([sys.executable, str(HOST), *argv], capture_output=True, text=True,
                         timeout=300, env=_env())
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def _host_module(monkeypatch):
    monkeypatch.syspath_prepend(str(HOST_DIR))
    monkeypatch.syspath_prepend(str(REPO / "core"))
    spec = importlib.util.spec_from_file_location("ao_host_agent_workdir", HOST)
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    return host


def _project(base: Path) -> Path:
    """A loadable project next to the runs, as `cap-evolve run` lays it out (<base>/project)."""
    project = base / "project"
    (project / "adapters").mkdir(parents=True, exist_ok=True)
    (project / "adapters" / "adapter.py").write_text(
        "from cap_evolve.skillcheck import SyntheticAdapter\n\n\n"
        "class Adapter(SyntheticAdapter):\n"
        "    def __init__(self):\n        super().__init__(n=20)\n", encoding="utf-8")
    (project / "capevolve.yaml").write_text(
        "num_trials: 1\ngate_mode: paired\ngate_k_se: 1.0\n"
        "capabilities: [system-prompt]\ncapability_path: seed_capability\n", encoding="utf-8")
    return project


def _baselined_run(base: Path, ts: str):
    from cap_evolve import Budget, RunDir, harness
    from cap_evolve.skillcheck import SyntheticAdapter, seed_capability_dir

    adapter = SyntheticAdapter(n=20)
    seed = seed_capability_dir(base.parent / f"seed_{ts}", level=3)
    rd = RunDir.create(base, ts=ts, budget=Budget(max_iterations=3))
    harness.ensure_splits(adapter, rd, seed=0)
    harness.baseline(adapter, seed, run_dir=rd)
    return rd


def _stage(rd, project: Path) -> dict:
    return _host_cli("--run-dir", str(rd.root), "--project", str(project),
                     "--agent", "claude-code", "--prompt-only")


def _events(rd, kind: str) -> list[dict]:
    return [e for e in map(json.loads, rd.events_path.read_text(encoding="utf-8").splitlines())
            if e.get("kind") == kind]


# --- the working folder ------------------------------------------------------------------------

def test_the_agent_works_inside_its_own_run(tmp_path):
    base = tmp_path / ".capevolve"
    project = _project(base)
    rd = _baselined_run(base, "a")

    out = _stage(rd, project)

    assert Path(out["workdir"]) == rd.root / "work"
    pointer = rd.root / "work" / "CLAUDE.md"
    assert pointer.is_file() and str(rd.rejected_path) in pointer.read_text(encoding="utf-8")
    assert (rd.root / "work" / "INSTRUCTIONS.md").is_file()
    # nothing staged for the agent lands next to project/ and the other runs
    for name in ("CLAUDE.md", "INSTRUCTIONS.md", "LEDGER.md", "JOURNAL.md", "INSIGHTS.md",
                 "guidance", ".claude"):
        assert not (base / name).exists(), f"{name} was staged in the shared base folder"


def test_two_runs_in_one_base_each_get_their_own_pointer(tmp_path):
    """Run B must not be pointed at run A's rejected.jsonl, nor A at B's."""
    base = tmp_path / ".capevolve"
    project = _project(base)
    a, b = _baselined_run(base, "a"), _baselined_run(base, "b")

    _stage(a, project)
    _stage(b, project)

    text_a = (a.root / "work" / "CLAUDE.md").read_text(encoding="utf-8")
    text_b = (b.root / "work" / "CLAUDE.md").read_text(encoding="utf-8")
    assert str(a.rejected_path) in text_a and str(b.rejected_path) not in text_a
    assert str(b.rejected_path) in text_b and str(a.rejected_path) not in text_b
    assert not (base / "CLAUDE.md").exists()


def test_no_agent_pointer_sits_above_a_hill_climb_iteration(tmp_path):
    """Claude Code loads CLAUDE.md from every ancestor of its cwd. After an agent-optimize run, a
    hill-climb proposer's cwd (<run>/work/<cid>) in the same base must find no agent pointer above
    it, except its own."""
    from cap_evolve import harness

    base = tmp_path / ".capevolve"
    project = _project(base)
    agent_run = _baselined_run(base, "agent")
    _stage(agent_run, project)

    hc_cwd = base / "run_hc" / "work" / "cand_0001"
    hc_cwd.mkdir(parents=True)
    above = [d / n for d in [hc_cwd, *hc_cwd.parents] if base in [d, *d.parents]
             for n in harness._INSTRUCTIONS_FILES if (d / n).is_file()]
    assert above == [], f"an agent-optimize pointer is loaded by hill-climb: {above}"


# --- retiring the pointer an older version left above the runs -----------------------------------

def _old_pointer(rejected: str) -> str:
    from cap_evolve import harness

    return (f"{harness._NATIVE_POINTER_MARK}\n## cap-evolve optimization task\n"
            f"Read `./INSTRUCTIONS.md` in this directory FIRST.\n"
            f"Rejected candidates: `{rejected}`\n")


def test_an_old_shared_pointer_is_removed_and_other_text_kept(tmp_path):
    base = tmp_path / ".capevolve"
    project = _project(base)
    (base / "CLAUDE.md").write_text("my own notes\n\n" + _old_pointer("/x/run_old/rejected.jsonl"),
                                    encoding="utf-8")
    rd = _baselined_run(base, "a")

    _stage(rd, project)

    assert (base / "CLAUDE.md").read_text(encoding="utf-8") == "my own notes\n"
    assert [e["outcome"] for e in _events(rd, "shared_pointer_removed")] == ["removed"]


def test_an_old_shared_pointer_file_with_nothing_else_is_deleted(tmp_path):
    base = tmp_path / ".capevolve"
    project = _project(base)
    (base / "CLAUDE.md").write_text(_old_pointer("/x/run_old/rejected.jsonl"), encoding="utf-8")
    (base / "AGENTS.md").write_text(_old_pointer("/x/run_old/rejected.jsonl"), encoding="utf-8")
    rd = _baselined_run(base, "a")

    _stage(rd, project)

    assert not (base / "CLAUDE.md").exists() and not (base / "AGENTS.md").exists()
    assert sorted(e["outcome"] for e in _events(rd, "shared_pointer_removed")) == ["deleted"] * 2


@pytest.mark.parametrize("text, outcome, left", [
    (None, "", None),                                         # no file
    ("just my notes\n", "", "just my notes\n"),               # no block: untouched
    ("mine\n\nBLOCK", "removed", "mine\n"),                   # block after other text
    ("BLOCK", "deleted", None),                               # block only
])
def test_remove_instructions_pointer(tmp_path, text, outcome, left):
    from cap_evolve import harness

    path = tmp_path / "CLAUDE.md"
    if text is not None:
        path.write_text(text.replace("BLOCK", _old_pointer("/r/rejected.jsonl")), encoding="utf-8")
    assert harness.remove_instructions_pointer(path) == outcome
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == left


# --- the agent's lessons (folded from the working folder and every candidate) --------------------

def _run(tmp_path, ts: str):
    from cap_evolve import Budget, RunDir

    return RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=1, stall=3))


def _working_copy(rd, folder: Path, filename: str, seed: str, mark: str, entry: str) -> None:
    """What a working copy holds: the run's content, the append marker, then the agent's entry."""
    run_file = rd.root / filename
    head = run_file.read_text(encoding="utf-8") if run_file.exists() else seed
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(head.replace(mark, "").rstrip() + "\n\n" + mark + "\n"
                                   + entry + "\n", encoding="utf-8")


def test_lessons_in_the_working_folder_are_folded_into_an_existing_run_file(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host_module(monkeypatch)
    rd = _run(tmp_path, "a")
    work = host._agent_workdir(rd.root)
    name, seed, mark = harness._ACCUMULATORS[0]
    (rd.root / name).write_text(seed.rstrip() + "\n\n## first lesson\n", encoding="utf-8")
    _working_copy(rd, work, name, seed, mark, "## second lesson")

    host._keep_lessons_files(work, rd.root)
    text = (rd.root / name).read_text(encoding="utf-8")
    assert "first lesson" in text and "second lesson" in text
    host._keep_lessons_files(work, rd.root)  # twice adds nothing
    assert (rd.root / name).read_text(encoding="utf-8") == text


def test_lessons_written_in_a_candidate_after_its_commit_are_kept(tmp_path, monkeypatch):
    """Seen live: the agent promoted cand_3, THEN wrote its end-of-run lessons into
    work/cand_3/, and finalize does not commit. Those lessons must still reach the run."""
    from cap_evolve import harness

    host = _host_module(monkeypatch)
    rd = _run(tmp_path, "b")
    work = host._agent_workdir(rd.root)
    for name, seed, mark in harness._ACCUMULATORS:
        _working_copy(rd, work / "cand_3", name, seed, mark, f"## end-of-run {name}")

    host._keep_lessons_files(work, rd.root)

    for name, _seed, _mark in harness._ACCUMULATORS:
        assert f"end-of-run {name}" in (rd.root / name).read_text(encoding="utf-8")


def test_lessons_from_every_candidate_are_kept_once(tmp_path, monkeypatch):
    """dag_parallel: several candidates in progress at once, each with its own lessons."""
    from cap_evolve import harness

    host = _host_module(monkeypatch)
    rd = _run(tmp_path, "c")
    work = host._agent_workdir(rd.root)
    name, seed, mark = harness._ACCUMULATORS[1]
    _working_copy(rd, work / "cand_1", name, seed, mark, "## lesson from cand_1")
    _working_copy(rd, work / "cand_2", name, seed, mark, "## lesson from cand_2")
    (work / "guidance" / "tools").mkdir(parents=True)          # staged, not a candidate

    host._keep_lessons_files(work, rd.root)
    host._keep_lessons_files(work, rd.root)

    text = (rd.root / name).read_text(encoding="utf-8")
    assert text.count("lesson from cand_1") == 1 and text.count("lesson from cand_2") == 1


def test_a_failed_save_is_logged(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host_module(monkeypatch)
    rd = _run(tmp_path, "d")
    work = host._agent_workdir(rd.root)
    name, seed, mark = harness._ACCUMULATORS[0]
    _working_copy(rd, work, name, seed, mark, "## lost lesson")
    (rd.root / name).mkdir()  # the run's file cannot be written

    host._keep_lessons_files(work, rd.root)

    assert any(e.get("what") == name for e in _events(rd, "optimizer_context_warning"))


# --- cost metering still finds the agent's transcripts --------------------------------------------

def test_the_meter_looks_for_transcripts_in_the_agent_working_folder(tmp_path, monkeypatch):
    """Claude Code files a session's transcript under the slug of its cwd, now <run>/work."""
    monkeypatch.syspath_prepend(str(HOST_DIR))
    monkeypatch.syspath_prepend(str(REPO / "core"))
    import digest
    from cap_evolve import optimizer_cost

    rd = _run(tmp_path, "e")
    seen: list = []
    monkeypatch.setattr(optimizer_cost, "mode", lambda: "session")
    monkeypatch.setattr(optimizer_cost, "harvest", lambda run_dir, dirs, since, **k: seen.append(dirs))
    digest.meter(rd)
    assert seen and Path(rd.root) / "work" in [Path(d) for d in seen[0]]
