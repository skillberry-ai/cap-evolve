"""#1046: a second run in the same working folder must not keep the first run's pointer."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core"))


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


def test_lessons_files_are_copied_into_the_run_folder(tmp_path):
    p = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(p))
    spec = importlib.util.spec_from_file_location("ao_host_1046", p / "host.py")
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    work, run = tmp_path / "work", tmp_path / "work" / "run"
    run.mkdir(parents=True)
    for n in ("INSIGHTS.md", "META_INSIGHTS.md", "FRAMEWORK_IMPROVEMENTS.md"):
        (work / n).write_text(n, encoding="utf-8")
    host._keep_lessons_files(work, run)
    for n in ("INSIGHTS.md", "META_INSIGHTS.md", "FRAMEWORK_IMPROVEMENTS.md"):
        assert (run / n).read_text(encoding="utf-8") == n
    # a file the run already saved is kept, not overwritten by the shared copy
    (run / "INSIGHTS.md").write_text("run's own lessons", encoding="utf-8")
    (work / "INSIGHTS.md").write_text("old shared", encoding="utf-8")
    host._keep_lessons_files(work, run)
    assert (run / "INSIGHTS.md").read_text(encoding="utf-8") == "run's own lessons"
