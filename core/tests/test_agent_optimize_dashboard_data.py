"""#1068: agent-mode runs publish right coverage, a stop reason, and a dashboard.html at seal."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_digest_and_act_verbs import Sh, _act, _args, _run  # noqa: E402

from cap_evolve import dashboard, graph  # noqa: E402
from test_ao2_act_and_constraints import _test_rollout  # noqa: E402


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
    events = (rd.root / "events.jsonl").read_text(encoding="utf-8")
    assert "dashboard_write_failed" in events and "disk on fire" in events


def _measure(tmp_path, capsys):
    import measure
    rd, project, _, _ = _run(tmp_path)
    rc = measure.main(["--run-dir", str(rd.root), "--project", str(project), "--skip-test", "--train", "off"])
    return rd, rc, capsys.readouterr().out


def test_measure_writes_dashboard_html(tmp_path, capsys):
    rd, rc, out = _measure(tmp_path, capsys)
    assert rc == 0
    assert "best_id" in json.loads(out)
    assert (rd.root / "dashboard.html").is_file()


def test_measure_dashboard_failure_does_not_fail(tmp_path, capsys, monkeypatch):
    def boom(_run_dir):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(dashboard, "write_dashboard", boom)
    rd, rc, out = _measure(tmp_path, capsys)
    assert rc == 0
    json.loads(out)
    assert "dashboard_write_failed" in (rd.root / "events.jsonl").read_text(encoding="utf-8")


def test_resumed_finalize_writes_dashboard_and_stop(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_ALLOW_TEST_RESCORE", raising=False)
    rd, project, _, _ = _run(tmp_path)
    for i, t in enumerate(rd.read_splits().ids("test")):
        _test_rollout(rd, t, "FINAL", float(i % 2))
        _test_rollout(rd, t, "FINAL_seed", 0.0)
    (rd.root / "finalize.intent").write_text(json.dumps({"champion": "cur", "n_trials": 1}))
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", "--reason", "crash, resumed",
                                          *_args(rd, project)], Sh())
    assert rc == 0, out
    assert (rd.root / "dashboard.html").is_file()
    stops = [d for d in _reduced(rd)["summary"]["decisions"] if d["decision"] == "stop"]
    assert stops and stops[-1]["rationale"] == "crash, resumed"


def test_prune_reason_reaches_the_rationale(tmp_path, capsys, monkeypatch):
    from cap_evolve import hypotheses  # noqa: F401
    rd, project, _, _ = _run(tmp_path)
    graph.append_node(rd, node_id="cand_1", parents=["cur"], status="proposed", opt_usd_at_propose=1.0)
    sh = Sh(**{"commit.py": (0, "{}", "")})
    rc, out = _act(monkeypatch, capsys, ["prune", "cand_1", "--reason", "p=0.04 after 60 trials",
                                          *_args(rd, project)], sh)
    assert rc == 0, out
    pr = [d for d in _reduced(rd)["summary"]["decisions"] if d["decision"] == "kill"]
    assert pr and pr[-1]["rationale"] == "p=0.04 after 60 trials"
