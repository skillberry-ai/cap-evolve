"""#1046: a second run in the same working folder must not keep the first run's pointer."""
import importlib.util
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
HOST_DIR = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"


@pytest.fixture(autouse=True)
def _paths(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "core"))
    monkeypatch.setenv("CAPEVOLVE_CORE", str(REPO / "core"))
    monkeypatch.setenv("CAPEVOLVE_TOY_DATA", str(EXAMPLE))
    monkeypatch.setenv("CAPEVOLVE_MOCK_SCRIPT", str(EXAMPLE / "mock_script.json"))


def _host(monkeypatch):
    monkeypatch.syspath_prepend(str(HOST_DIR))
    spec = importlib.util.spec_from_file_location("ao_host_1046", HOST_DIR / "host.py")
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    return host


def _run(path):
    return SimpleNamespace(rejected_path=path / "rejected.jsonl")


def test_pointer_names_the_current_run(tmp_path):
    from cap_evolve import harness

    a, b = tmp_path / "run_A", tmp_path / "run_B"
    md = tmp_path / "CLAUDE.md"
    md.write_text("my notes before\n", encoding="utf-8")
    harness._write_instructions_pointer(md, ".claude/skills", run_dir=_run(a))
    md.write_text(md.read_text(encoding="utf-8") + "\nmy notes after\n", encoding="utf-8")
    harness._write_instructions_pointer(md, ".claude/skills", run_dir=_run(b))
    text = md.read_text(encoding="utf-8")
    assert str(b) in text and str(a) not in text
    assert text.count(harness._NATIVE_POINTER_MARK) == 1
    assert "my notes before" in text and "my notes after" in text


def test_old_block_without_end_marker_is_replaced(tmp_path):
    from cap_evolve import harness

    md = tmp_path / "CLAUDE.md"
    md.write_text(f"keep me\n\n{harness._NATIVE_POINTER_MARK}\nold run_A text\n", encoding="utf-8")
    harness._write_instructions_pointer(md, ".claude/skills", run_dir=_run(tmp_path / "run_B"))
    text = md.read_text(encoding="utf-8")
    assert "old run_A" not in text and "keep me" in text and "run_B" in text


def _new_run(tmp_path, ts):
    from cap_evolve import Budget, RunDir

    return RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=1, stall=3))


def _shared_file(run_dir, harness, filename, seed, mark, entry):
    """What the shared folder holds: the run's content, the marker, then the agent's entry."""
    path = run_dir.root / filename
    base = path.read_text(encoding="utf-8") if path.exists() else seed
    return base.replace(mark, "").rstrip() + "\n\n" + mark + "\n" + entry + "\n"


def test_lessons_are_folded_into_a_run_file_that_already_exists(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host(monkeypatch)
    rd = _new_run(tmp_path, "a")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[0]
    (rd.root / name).write_text(seed.rstrip() + "\n\n## first lesson\n", encoding="utf-8")
    (work / name).write_text(_shared_file(rd, harness, name, seed, mark, "## second lesson"),
                            encoding="utf-8")
    host._keep_lessons_files(work, rd.root)
    text = (rd.root / name).read_text(encoding="utf-8")
    assert "first lesson" in text and "second lesson" in text
    host._keep_lessons_files(work, rd.root)  # twice adds nothing
    again = (rd.root / name).read_text(encoding="utf-8")
    assert again == text and again.count("second lesson") == 1 and again.count("first lesson") == 1


def test_lessons_are_saved_when_the_run_has_no_file(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host(monkeypatch)
    rd = _new_run(tmp_path, "b")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[1]
    (work / name).write_text(_shared_file(rd, harness, name, seed, mark, "## only lesson"),
                            encoding="utf-8")
    host._keep_lessons_files(work, rd.root)
    assert "only lesson" in (rd.root / name).read_text(encoding="utf-8")


def test_a_failed_save_is_logged(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host(monkeypatch)
    rd = _new_run(tmp_path, "c")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[0]
    (work / name).write_text(_shared_file(rd, harness, name, seed, mark, "## lost lesson"),
                            encoding="utf-8")
    (rd.root / name).mkdir()  # the run's file cannot be written
    host._keep_lessons_files(work, rd.root)
    events = [json.loads(line) for line in rd.events_path.read_text().splitlines()]
    assert any(e["kind"] == "optimizer_context_warning" and e.get("what") == name
               for e in events)


def test_two_stagings_through_the_host_name_the_current_run(tmp_path, monkeypatch):
    from cap_evolve import check, harness

    host = _host(monkeypatch)
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_1046", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    adapter = mod.Adapter()
    monkeypatch.setattr(check, "load_adapter", lambda project: adapter)

    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    work = tmp_path
    runs = []
    for ts in ("run1", "run2"):
        rd = _new_run(tmp_path, ts)
        harness.ensure_splits(adapter, rd, seed=0)
        harness.baseline(adapter, seed, run_dir=rd)
        _, context = host._stage_context(run_dir=rd.root, project=EXAMPLE, workdir=work,
                                         spec={"capabilities": ["system-prompt"]},
                                         agent="claude-code")
        assert context["staged"], context
        runs.append(rd)
    text = (work / "CLAUDE.md").read_text(encoding="utf-8")
    assert str(runs[1].root) in text and str(runs[0].root) not in text
    assert text.count(harness._NATIVE_POINTER_MARK) == 1


def _toy_adapter(monkeypatch):
    from cap_evolve import check

    spec = importlib.util.spec_from_file_location("toy_calc_adapter_1049", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    adapter = mod.Adapter()
    monkeypatch.setattr(check, "load_adapter", lambda project: adapter)
    return adapter


def _staged_run(host, harness, adapter, tmp_path, ts, **spec):
    rd = _new_run(tmp_path, ts)
    harness.ensure_splits(adapter, rd, seed=0)
    harness.baseline(adapter, tmp_path / "seed", run_dir=rd)
    _, context = host._stage_context(run_dir=rd.root, project=EXAMPLE, workdir=tmp_path,
                                     spec={"capabilities": ["system-prompt"], **spec},
                                     agent="claude-code")
    return rd, context


def _write_lesson(work, harness, entry):
    name, _, mark = harness._ACCUMULATORS[0]
    path = work / name
    path.write_text(path.read_text(encoding="utf-8").rstrip() + "\n" + entry + "\n",
                    encoding="utf-8")
    assert mark in path.read_text(encoding="utf-8")
    return name


def test_history_off_run_does_not_get_an_earlier_runs_lessons(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host(monkeypatch)
    adapter = _toy_adapter(monkeypatch)
    shutil.copytree(EXAMPLE / "capability", tmp_path / "seed")
    rd1, ctx1 = _staged_run(host, harness, adapter, tmp_path, "run1")
    assert ctx1["staged"] and ctx1["lessons"]
    name = _write_lesson(tmp_path, harness, "## run1 lesson")
    host._keep_lessons_files(tmp_path, rd1.root, files=ctx1["lessons"])
    assert "## run1 lesson" in (rd1.root / name).read_text(encoding="utf-8")

    monkeypatch.setenv("CAPEVOLVE_HISTORY", "0")
    rd2, ctx2 = _staged_run(host, harness, adapter, tmp_path, "run2")
    assert ctx2["staged"] and ctx2["lessons"] == []
    host._keep_lessons_files(tmp_path, rd2.root, files=ctx2["lessons"])
    run2 = rd2.root / name
    assert not run2.exists() or "run1 lesson" not in run2.read_text(encoding="utf-8")


def test_wiki_memory_run_does_not_get_an_earlier_runs_lessons(tmp_path, monkeypatch):
    from cap_evolve import harness

    host = _host(monkeypatch)
    adapter = _toy_adapter(monkeypatch)
    shutil.copytree(EXAMPLE / "capability", tmp_path / "seed")
    rd1, ctx1 = _staged_run(host, harness, adapter, tmp_path, "run1")
    name = _write_lesson(tmp_path, harness, "## run1 lesson")
    host._keep_lessons_files(tmp_path, rd1.root, files=ctx1["lessons"])

    rd2, ctx2 = _staged_run(host, harness, adapter, tmp_path, "run2", memory_skill="wiki")
    assert ctx2["staged"] and ctx2["lessons"] == []
    host._keep_lessons_files(tmp_path, rd2.root, files=ctx2["lessons"])
    run2 = rd2.root / name
    assert not run2.exists() or "run1 lesson" not in run2.read_text(encoding="utf-8")


def test_a_run_that_did_not_stage_folds_nothing(tmp_path, monkeypatch):
    from cap_evolve import check, harness

    host = _host(monkeypatch)

    def _boom(project):
        raise RuntimeError("no adapter")

    monkeypatch.setattr(check, "load_adapter", _boom)
    rd = _new_run(tmp_path, "nostage")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[0]
    (work / name).write_text(seed + "\n" + mark + "\n## old run lesson\n", encoding="utf-8")
    _, context = host._stage_context(run_dir=rd.root, project=EXAMPLE, workdir=work,
                                     spec={"capabilities": ["system-prompt"]},
                                     agent="claude-code")
    assert not context["staged"] and context["lessons"] == []
    host._keep_lessons_files(work, rd.root, files=context["lessons"])
    for filename, _, _ in harness._ACCUMULATORS:
        assert not (rd.root / filename).exists()


def test_folding_a_plus_b_into_a_file_holding_a_adds_only_b(tmp_path):
    from cap_evolve import harness

    rd = _new_run(tmp_path, "ab")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[0]
    a, b = "## lesson A\nwhy A", "## lesson B\nwhy B"
    (rd.root / name).write_text(seed.rstrip() + "\n\n" + a + "\n", encoding="utf-8")
    (work / name).write_text(seed.rstrip() + "\n\n" + mark + "\n" + a + "\n\n" + b + "\n",
                            encoding="utf-8")
    harness._fold_accumulator(work, rd, filename=name, seed=seed, mark=mark)
    text = (rd.root / name).read_text(encoding="utf-8")
    assert text.count("## lesson A") == 1 and text.count("## lesson B") == 1
    assert "why B" in text


def test_a_new_entry_that_starts_an_old_one_is_still_folded(tmp_path):
    from cap_evolve import harness

    rd = _new_run(tmp_path, "prefix")
    work = tmp_path / "work"
    work.mkdir()
    name, seed, mark = harness._ACCUMULATORS[0]
    old, new = "## Fix retries on 429", "## Fix retries"
    (rd.root / name).write_text(seed.rstrip() + "\n\n" + old + "\n", encoding="utf-8")
    (work / name).write_text(seed.rstrip() + "\n\n" + mark + "\n" + new + "\n",
                            encoding="utf-8")
    harness._fold_accumulator(work, rd, filename=name, seed=seed, mark=mark)
    lines = (rd.root / name).read_text(encoding="utf-8").splitlines()
    assert old in lines and new in lines
