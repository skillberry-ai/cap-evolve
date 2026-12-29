"""AO-2 supporting changes (#811): duplicate refusal in `act propose`, finalize that completes from
existing test rollouts and is idempotent, and prose stop_conditions that never become caps."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_digest_and_act_verbs import Sh, _act, _args, _run  # noqa: E402
import act  # noqa: E402

from cap_evolve import RunDir, graph  # noqa: E402
from cap_evolve.constraints import check_constraints, parse_constraints  # noqa: E402


# 10 (real propose verb) -------------------------------------------------------------------------
def test_act_propose_refuses_byte_identical_candidates(tmp_path, capsys, monkeypatch):
    import shutil
    rd, _, work, _ = _run(tmp_path)
    monkeypatch.setenv("CAPEVOLVE_FAILURE_CLUSTERING", "0")
    sh = Sh(**{"pregate.py": (0, json.dumps({"ok": True}), "")})
    rc, out = _act(monkeypatch, capsys, ["propose", "cand_1", "--parent", "cur", *_args(rd)], sh)
    assert rc == 0, out
    shutil.copytree(work / "cand_1", work / "cand_2")                    # byte-identical to cand_1
    rc, out = _act(monkeypatch, capsys, ["propose", "cand_2", "--parent", "cur", *_args(rd)], sh)
    assert rc == 2 and "duplicate candidate" in out["error"] and out["duplicate_of"] == "cand_1"
    assert (graph.latest_node(rd, "cand_2") or {}).get("stage") != "checked"
    (work / "cand_2" / "edit.txt").write_text("a real change")
    rc, out = _act(monkeypatch, capsys, ["propose", "cand_2", "--parent", "cur", *_args(rd)], sh)
    assert rc == 0, out


# 8 ----------------------------------------------------------------------------------------------
def _test_rollout(rd, task, tag, reward):
    d = rd.rollouts / "test"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{task}__{tag}__t0.json").write_text(json.dumps({
        "input": None, "rollout": {"task_id": task, "output": "", "error": None},
        "score": {"task_id": task, "reward": reward, "feedback": "", "n": 1, "stderr": 0.0,
                  "trial_rewards": [reward], "raw": {}}}))


def test_finalize_completes_from_existing_test_rollouts_without_a_second_look(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_ALLOW_TEST_RESCORE", raising=False)
    rd, project, _, _ = _run(tmp_path)
    for i, t in enumerate(rd.read_splits().ids("test")):
        _test_rollout(rd, t, "FINAL", float(i % 2))
        _test_rollout(rd, t, "FINAL_seed", 0.0)
    (rd.root / "finalize.intent").write_text(json.dumps({"champion": "cur", "n_trials": 1}))
    sh = Sh()
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 0, out
    assert not sh.calls, "no evaluation of any split: nothing is scored again"
    assert out["result"]["completed_from_existing"] is True
    fin = json.loads((rd.root / "final.json").read_text())
    assert fin["final"]["completed_from_existing_rollouts"] is True and fin["final"]["test_delta"] > 0
    assert RunDir.open(rd.root).read_splits().test_used, "the seal is burned exactly once, by the completion"
    # and a relaunch after DONE is a no-op that reports the sealed result
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 0 and out["result"]["already_finalized"] is True and not sh.calls


def test_complete_finalize_records_out_of_scope_files(tmp_path):
    """#1041 reopen, r1 finding 3: the CRASH-RECOVERY finalize (complete_finalize, used when a
    finalize died after test was scored but before final.json was written) must carry the same
    out_of_scope_files/out_of_scope_warning fields the normal finalize path writes — a recovered
    run must not silently lose them just because it rebuilds final.json from rollouts on disk."""
    from cap_evolve import RunDir, harness
    from cap_evolve.skillcheck import SyntheticAdapter

    adapter = SyntheticAdapter(n=4)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="cf1")
    harness.ensure_splits(adapter, run_dir, seed=0)

    seed_dir = run_dir.candidate_dir("seed")
    seed_dir.mkdir(parents=True)
    (seed_dir / "prompt.txt").write_text("p")
    best_dir = run_dir.candidate_dir("W")
    best_dir.mkdir(parents=True)
    (best_dir / "prompt.txt").write_text("p [done]")
    (best_dir / "tools").mkdir()
    (best_dir / "tools" / "extra.py").write_text("# out of scope")
    run_dir.log_event("capability_scope_violation", candidate="W", capabilities=["system-prompt"],
                      files=[{"path": "tools/extra.py", "change": "added", "owners": ["tools"]}], n_files=1)

    for t in run_dir.read_splits().ids("test"):
        _test_rollout(run_dir, t, "FINAL", 1.0)
        _test_rollout(run_dir, t, "FINAL_seed", 0.0)

    ctx = types.SimpleNamespace(run_dir=run_dir)
    payload = act.complete_finalize(ctx, {"champion": "W"})

    assert payload["out_of_scope_files"] == [
        {"candidate": "W", "files": [{"path": "tools/extra.py", "change": "added",
                                       "owners": ["mcp-tool", "tools"]}], "n_files": 1}]
    assert "out_of_scope_warning" in payload and "tools/extra.py" not in payload["out_of_scope_warning"]


def test_finalize_with_missing_seed_test_rollouts_refuses_rather_than_rescoring(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_ALLOW_TEST_RESCORE", raising=False)
    rd, project, _, _ = _run(tmp_path)
    for t in rd.read_splits().ids("test"):
        _test_rollout(rd, t, "FINAL", 1.0)
    (rd.root / "finalize.intent").write_text(json.dumps({"champion": "cur"}))
    sh = Sh()
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], sh)
    assert rc == 2 and "FINAL_seed" in out["error"] and not sh.calls
    assert "CAPEVOLVE_ALLOW_TEST_RESCORE" not in out["error"], "the refusal must not name the override (#799)"
    assert not RunDir.open(rd.root).read_splits().test_used


def test_finalize_writes_the_intent_before_the_test_attempt(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)
    seen = {}

    def phase(cmd):
        seen["intent"] = (rd.root / "finalize.intent").exists()
        return 0, json.dumps({"test_reward": 0.5}), ""
    rc, out = _act(monkeypatch, capsys, ["finalize", "--n-confirm", "0", *_args(rd, project)], Sh(**{"run.py": phase}))
    assert rc == 0 and seen["intent"] is True


# 11 ---------------------------------------------------------------------------------------------
SUITE_A = "stop when the rollout budget (max_metric_calls) is exhausted or after 10 candidates"
SUITE_B = ("Total budget: 600 target rollouts (max_metric_calls=600), ALL evaluations included; one full-val "
           "evaluation is 40 rollouts. Promotion goes through rule P (screen, then fresh-trial confirmation of "
           "candidate and parent; a confirmation costs about 240 rollouts), so keep that in mind. Stop proposing "
           "when spend.py's recommendation is 'stop' or the remaining rollouts would not cover another gate.")
SUITE_C = ("Total budget: 600 target rollouts (max_metric_calls=600); one full-val evaluation is 40 rollouts. "
           "Reserve 120 rollouts for the champion confirmation that act.py finalize runs (n_confirm=3 fresh "
           "trials per val task). Stop proposing when the remaining rollouts would not cover another gate plus the reserve.")


@pytest.mark.parametrize("text", [SUITE_A, SUITE_B, SUITE_C])
def test_constraints_definitional_sentence(text):
    p = parse_constraints(text)
    assert not [x for x in p["predicates"] if x["kind"] in ("max_metric_calls", "max_iterations")], p["predicates"]
    c = check_constraints(p, best_val=0.5, usd=0, wallclock_seconds=0, iterations=4, stall=0, metric_calls=300,
                          regressed_tasks=[], warn_frac=0.8, per_task_ceiling=None)
    assert c["recommendation"] != "stop"


def test_a_real_ceiling_is_still_parsed():
    assert {x["kind"]: x["target"] for x in parse_constraints("stop after 200 rollouts")["predicates"]} == {"max_metric_calls": 200.0}
    assert parse_constraints("one evaluation is 40 rollouts, stop after 300 rollouts")["predicates"][0]["target"] == 300.0


def test_spend_for_the_conductor_engine_never_reads_the_prose(tmp_path, capsys, monkeypatch):
    import spend
    rd, project, _, _ = _run(tmp_path, extra="ao_engine: conductor\nstop_condition: \"stop after 3 rollouts and $0.01\"\n")
    rc = spend.main(["--run-dir", str(rd.root), "--project", str(project)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["constraints"]["predicates"] == [] and out["recommendation"] != "stop"


# ---- the helper gate (cap_evolve.helper_gate), shared with the pregate --------------------------

_ON = {"helpers": {"enabled": True, "task_ids": ["105-24"], "smoke_timeout": 30}}


def _helper_tree(root, script):
    d = root / "skills" / "s" / "scripts"
    d.mkdir(parents=True)
    (root / "skills" / "s" / "SKILL.md").write_text("s\n")
    (d / "h.py").write_text(script)
    return root


def test_helper_checks_are_a_noop_when_the_helper_modules_are_absent(monkeypatch, tmp_path):
    import conductor_backend as cb
    monkeypatch.setitem(sys.modules, "cap_evolve.helpers", None)       # ImportError on import
    assert cb.helper_refusal({}, tmp_path, None) is None


def test_the_conductor_refuses_a_cheating_or_broken_helper_before_any_rollout(monkeypatch, tmp_path):
    import conductor_backend as cb
    monkeypatch.delenv("CAPEVOLVE_HELPERS", raising=False)
    monkeypatch.delenv("CAPEVOLVE_HELPER_GATE", raising=False)
    leaky = _helper_tree(tmp_path / "leaky", 'ID = "105-24"\n')
    assert cb.helper_refusal(_ON, leaky, None)[0] == "helper_lint"
    broken = _helper_tree(tmp_path / "broken", "import nonexistent_module_xyz\n")
    assert cb.helper_refusal(_ON, broken, None)[0] == "helper_smoke"
    clean = _helper_tree(tmp_path / "clean", "def f(x):\n    return x\n")
    assert cb.helper_refusal(_ON, clean, None) is None
    assert cb.helper_refusal({}, leaky, None) is None                                  # helpers off
    assert cb.helper_refusal({"helpers": {**_ON["helpers"], "gate": False}}, leaky, None) is None   # gate off


# ---- #1079: prune/promote keep the candidate's real parent -----------------------------------

def _parents_arg(cmd):
    return cmd[cmd.index("--parents") + 1] if "--parents" in cmd else None


def test_prune_passes_the_real_parent_not_the_champion_to_commit(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)           # champion is "cur"
    graph.append_node(rd, node_id="cand_1", parents=["seed"], status="proposed")
    sh = Sh(**{"commit.py": (0, "{}", "")})
    rc, _ = _act(monkeypatch, capsys, ["prune", "cand_1", "--reason", "r", *_args(rd, project)], sh)
    assert rc == 0
    assert _parents_arg(sh.cmd("commit.py")) == "seed"
    assert graph.latest_node(rd, "cand_1")["parents"] == ["seed"]


def test_built_from_falls_back_to_the_parent_file_then_nothing(tmp_path):
    rd, project, work, _ = _run(tmp_path)
    ctx = types.SimpleNamespace(run_dir=rd, work=lambda t: work / t)
    assert act.built_from(ctx, "cand_1") == []
    (work / ".parent_cand_1").write_text("cand_9\n")
    assert act.built_from(ctx, "cand_1") == ["cand_9"]
    graph.append_node(rd, node_id="cand_1", parents=["cand_3"], status="proposed")
    assert act.built_from(ctx, "cand_1") == ["cand_3"]
    graph.append_node(rd, node_id="cand_m", parents=["a", "b"], status="proposed")
    assert act.built_from(ctx, "cand_m") == ["a", "b"]


def test_promote_of_a_non_champion_parent_candidate_keeps_that_parent(tmp_path, capsys, monkeypatch):
    from test_digest_and_act_verbs import _covered, _gate
    rd, project, _, val = _run(tmp_path)
    graph.append_node(rd, node_id="cand_1", parents=["seed"], status="proposed")
    _covered(rd, val)
    sh = Sh(**{"gate_check.py": _gate("accept"), "commit.py": (0, "{}", "")})
    rc, _ = _act(monkeypatch, capsys, ["promote", "cand_1", *_args(rd, project)], sh)
    assert rc == 0
    assert _parents_arg(sh.cmd("commit.py")) == "seed"


def _real_commit(cmd):
    import subprocess
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def test_prune_with_the_real_commit_script_records_the_built_from_parent_everywhere(tmp_path, capsys, monkeypatch):
    from cap_evolve import dashboard, harness
    rd, project, _, _ = _run(tmp_path)           # champion is "cur"
    graph.append_node(rd, node_id="cand_1", parents=["seed"], status="proposed")
    sh = Sh(**{"commit.py": _real_commit})
    rc, out = _act(monkeypatch, capsys, ["prune", "cand_1", "--reason", "r", *_args(rd, project)], sh)
    assert rc == 0, out
    assert graph.latest_node(rd, "cand_1")["parents"] == ["seed"]
    evs = [json.loads(ln) for ln in (rd.root / "events.jsonl").read_text().splitlines() if ln.strip()]
    steps = [e for e in evs if e.get("candidate") == "cand_1" and "accept" in e and "parent_val" in e]
    assert steps and steps[-1]["parent"] == "seed"
    assert harness._parent_map(rd)["cand_1"] == "seed"
    node = next(n for n in dashboard.reduce_run(rd)["graph"]["nodes"] if n["id"] == "cand_1")
    assert node["parent"] == "seed"


def test_prune_with_no_node_and_no_parent_file_keeps_the_champion(tmp_path, capsys, monkeypatch):
    rd, project, _, _ = _run(tmp_path)          # cand_1 has a work dir but no graph node, no .parent file
    sh = Sh(**{"commit.py": _real_commit})
    rc, out = _act(monkeypatch, capsys, ["prune", "cand_1", "--reason", "r", *_args(rd, project)], sh)
    assert rc == 0, out
    assert graph.latest_node(rd, "cand_1")["parents"] == ["cur"]
