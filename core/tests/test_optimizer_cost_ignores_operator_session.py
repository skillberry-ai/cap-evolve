"""A conductor run bills only the transcripts its own jobs registered: never the operator agent's session
(inherited CLAUDE_CODE_SESSION_ID) and never an unscoped read of every session in the dir."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core"))

from cap_evolve import Budget, RunDir, optimizer_cost  # noqa: E402

OPERATOR = "0p3r4t0r-0000-0000-0000-000000000000"


def _line(mid, out):
    return json.dumps({"type": "assistant", "timestamp": "2030-01-01T00:00:00Z", "message": {
        "id": mid, "model": "claude-opus-4-8", "usage": {"output_tokens": out}}}) + "\n"


def _world(tmp_path, monkeypatch, *, conductor: bool):
    launch = tmp_path / "launch"
    rd = RunDir.create(launch / "repo" / ".capevolve", ts="s", budget=Budget(max_iterations=5))
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OPERATOR)                # inherited from the operator agent
    monkeypatch.delenv("CAPEVOLVE_OPTIMIZER_TRANSCRIPTS", raising=False)
    proj = cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(launch / "repo"))
    proj.mkdir(parents=True)
    (proj / f"{OPERATOR}.jsonl").write_text(_line("op1", 52_000_000))      # the operator's own heavy usage
    (proj / "someone-else.jsonl").write_text(_line("el1", 7_000_000))
    if conductor:
        (rd.root / "conductor.json").write_text("{}")
    return rd, launch / "repo"


def test_a_conductor_run_does_not_bill_the_operator_session(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = tmp_path / "j00001.transcript.jsonl"
    job.write_text(_line("job1", 40_000))
    assert optimizer_cost.harvest(rd, [repo], 0.0, record=False) is None, "nothing registered: nothing billed"
    optimizer_cost.register(rd, str(job))
    got = optimizer_cost.harvest(rd, [repo], 0.0)
    assert got is not None and got["tokens"] == 40_000, got
    assert OPERATOR not in (rd.root / "optimizer_sessions.json").read_text(), "the inherited id is not recorded"
    assert optimizer_cost.harvest(rd, [repo], 0.0)["tokens"] == 0, "and a second harvest adds nothing"


def test_a_conversational_run_still_bills_the_current_session(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=False)
    got = optimizer_cost.harvest(rd, [repo], 0.0, record=False)
    assert got is not None and got["tokens"] == 52_000_000, "agent mode: the session IS the optimizer (unchanged)"


def test_a_conductor_spec_before_conductor_json_does_not_bill_the_operator(tmp_path, monkeypatch):
    """Baseline runs before conductor.json exists: the spec's ``ao_engine: conductor`` is enough (#837)."""
    rd, repo = _world(tmp_path, monkeypatch, conductor=False)
    spec = tmp_path / "capevolve.yaml"
    spec.write_text("ao_engine: conductor\n")
    rd.log_event("spec_resolved", spec=str(spec))
    assert optimizer_cost.harvest(rd, [repo], 0.0) is None
    sessions = rd.root / "optimizer_sessions.json"
    assert OPERATOR not in (sessions.read_text() if sessions.exists() else "")
    # an id recorded by an older run is dropped too
    sessions.write_text(json.dumps([OPERATOR]))
    assert optimizer_cost.harvest(rd, [repo], 0.0) is None


def test_a_finished_stream_json_job_is_priced_from_its_result_record(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = tmp_path / "j00002.transcript.jsonl"
    snap = {"type": "assistant", "timestamp": "2030-01-01T00:00:00Z", "message": {
        "id": "m1", "model": "claude-opus-4-8", "usage": {"input_tokens": 10, "output_tokens": 0}}}
    res = {"type": "result", "total_cost_usd": 5.26, "usage": {
        "input_tokens": 1000, "output_tokens": 2000, "cache_read_input_tokens": 30000,
        "cache_creation_input_tokens": 4000}}
    job.write_text(json.dumps(snap) + "\n" + json.dumps(res) + "\n")
    optimizer_cost.register(rd, str(job))
    got = optimizer_cost.harvest(rd, [repo], 0.0)
    assert got["usd"] == 5.26 and got["tokens"] == 37_000, got
    again = optimizer_cost.harvest(rd, [repo], 0.0)
    assert again["usd"] == 0 and again["tokens"] == 0, "idempotent per job"


def _job(tmp_path, name, ts="2020-01-01T00:00:00Z", out=1_000_000):
    job = tmp_path / name
    snap = {"type": "assistant", "timestamp": ts, "message": {
        "id": name, "model": "claude-opus-4-8", "usage": {"input_tokens": 10, "output_tokens": out}}}
    job.write_text(json.dumps(snap) + "\n")
    return job


def _result(job):
    with job.open("a") as f:
        f.write(json.dumps({"type": "result", "total_cost_usd": 5.26, "usage": {"output_tokens": 2000}}) + "\n")


def test_a_result_skipped_for_since_is_still_billed_by_a_later_harvest(tmp_path, monkeypatch):
    import time
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = _job(tmp_path, "j3.transcript.jsonl")
    _result(job)
    optimizer_cost.register(rd, str(job))
    assert optimizer_cost.harvest(rd, [repo], time.time() + 5)["usd"] == 0
    assert optimizer_cost.harvest(rd, [repo], 0.0)["usd"] == 5.26
    assert optimizer_cost.harvest(rd, [repo], 0.0)["usd"] == 0, "billed once"


def test_a_job_billed_while_running_is_not_billed_twice_when_its_result_lands(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = _job(tmp_path, "j4.transcript.jsonl", out=10_000)
    optimizer_cost.register(rd, str(job))
    first = optimizer_cost.harvest(rd, [repo], 0.0)["usd"]
    assert 0 < first < 5.26
    _result(job)
    second = optimizer_cost.harvest(rd, [repo], 0.0)["usd"]
    assert abs(first + second - 5.26) < 1e-6, (first, second)


def test_a_result_billed_by_a_late_since_covers_the_older_messages_too(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = _job(tmp_path, "j5.transcript.jsonl", ts="2026-01-01T00:00:00Z")
    _result(job)
    optimizer_cost.register(rd, str(job))
    assert optimizer_cost.harvest(rd, [repo], 1_780_000_000.0)["usd"] == 5.26
    assert optimizer_cost.harvest(rd, [repo], 0.0)["usd"] == 0, "older messages are not billed again"


def test_a_recorded_operator_id_is_dropped_in_a_conductor_run(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    (rd.root / "optimizer_sessions.json").write_text(json.dumps([OPERATOR]))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another-session")
    assert optimizer_cost.harvest(rd, [repo], 0.0) is None
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert optimizer_cost.harvest(rd, [repo], 0.0) is None


def test_a_run_folder_without_the_ledger_does_not_double_bill_a_job(tmp_path, monkeypatch):
    rd, repo = _world(tmp_path, monkeypatch, conductor=True)
    job = _job(tmp_path, "j6.transcript.jsonl", out=10_000)
    optimizer_cost.register(rd, str(job))
    first = optimizer_cost.harvest(rd, [repo], 0.0)["usd"]
    (rd.root / "optimizer_cost_files.json").unlink()  # a folder from before the ledger existed
    _result(job)
    second = optimizer_cost.harvest(rd, [repo], 0.0)["usd"]
    assert abs(first + second - 5.26) < 1e-6, (first, second)
