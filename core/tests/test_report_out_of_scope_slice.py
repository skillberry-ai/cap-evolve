"""#1041 review: the out-of-scope warning lists whole paths, never cut mid-backtick."""
import json, subprocess, sys
from pathlib import Path
from cap_evolve import Budget, RunDir

REPO = Path(__file__).resolve().parents[2]

def test_report_warning_keeps_backticks_balanced(tmp_path):
    files = [{"path": f"tools/very_long_module_name_number_{i:02d}.py", "change": "added", "owners": ["tools"]} for i in range(20)]
    rd = RunDir.create(tmp_path / ".capevolve", ts="t9", budget=Budget(max_iterations=1))
    rd.write_record("baseline.json", {"val": {"reward": 0.0, "stderr": 0.0, "per_task": []}})
    rd.write_record("final.json", {"best_id": "c1", "test": {"reward": 1.0, "stderr": 0.0},
        "test_baseline": {"reward": 0.0, "stderr": 0.0}, "test_delta": 1.0, "baseline_id": "seed",
        "out_of_scope_files": [{"candidate": "c1", "files": files, "n_files": 20}]})
    r = subprocess.run([sys.executable, str(REPO / "skills/phases/report/scripts/run.py"),
                        "--run-dir", str(rd.root), "--no-dashboard"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    line = next(l for l in (rd.root / "report.md").read_text().splitlines() if "outside" in l)
    assert line.count("`") % 2 == 0, line
    assert "more" in line, line          # says how many paths were left out
