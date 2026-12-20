"""#1068: agent-mode runs publish right coverage, a stop reason, and a dashboard.html at seal."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_digest_and_act_verbs import Sh, _act, _args, _run, act  # noqa: E402

from cap_evolve import dashboard, graph  # noqa: E402


def _reduced(rd):
    return dashboard.reduce_run(rd)


def test_probe_coverage_is_cumulative_and_agrees_with_eval_state(tmp_path, capsys, monkeypatch):
    rd, project, _, val = _run(tmp_path)
    half = len(val) // 2
    for ids in (val[:half], val[half:]):
        rc, out = _act(monkeypatch, capsys, ["probe", "cand_1", "--tasks", ",".join(ids), "--n", "1",
                                              *_args(rd, project)])
        assert rc == 0, out
    node = graph.latest_node(rd, "cand_1")
    assert node["eval_state"] == "full"
    assert node["coverage"]["full"] is True
    assert node["coverage"]["n_tasks"] == len(val) == node["coverage"]["n_val_tasks"]
    assert sorted(node["coverage"]["task_ids"]) == sorted(val)


def test_finalize_reason_becomes_the_stop_rationale(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)
    sh = Sh(**{"run.py": (0, json.dumps({"test_reward": 0.5}), "")})
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", "--reason", "budget is spent",
                                          *_args(rd, project)], sh)
    assert rc == 0, out
    stops = [d for d in _reduced(rd)["summary"]["decisions"] if d["decision"] == "stop"]
    assert stops and stops[-1]["rationale"] == "budget is spent"


def test_finalize_without_reason_still_works(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)
    sh = Sh(**{"run.py": (0, json.dumps({"test_reward": 0.5}), "")})
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 0, out
    stops = [d for d in _reduced(rd)["summary"]["decisions"] if d["decision"] == "stop"]
    assert stops and stops[-1]["rationale"] is None


def test_sealing_writes_dashboard_html_and_reports_process_html(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)
    sh = Sh(**{"run.py": (0, json.dumps({"test_reward": 0.5}), "")})
    assert not (rd.root / "dashboard.html").exists()
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 0, out
    assert (rd.root / "dashboard.html").is_file()
    assert _reduced(rd)["summary"]["capabilities"]["process_html"] is True


def test_a_failing_dashboard_write_does_not_fail_the_seal(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)

    def boom(_run_dir):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(dashboard, "write_dashboard", boom)
    sh = Sh(**{"run.py": (0, json.dumps({"test_reward": 0.5}), "")})
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 0, out
    assert (rd.root / "final.json").is_file()
    assert not (rd.root / "dashboard.html").exists()
