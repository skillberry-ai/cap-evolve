"""``skills/phases/gate/scripts/run.py`` (rollout mode) must gate on JOINT paired
coverage, not the candidate's own marginal coverage (issue #758, D04 follow-up).

Both ``SplitResult``s are already rebuilt from the persisted val rollouts here, so
there is no excuse for ``kw["coverage"] = cand.coverage`` — the marginal reading that
let a 70%/70%-covered pair with only 40% joint paired coverage sail through the
low-coverage guard.

Offline, deterministic, zero API.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
SCRIPT = REPO / "skills" / "phases" / "gate" / "scripts" / "run.py"

sys.path.insert(0, str(CORE))

IDS = [f"t{i:02d}" for i in range(30)]


def _load_gate_run():
    spec = importlib.util.spec_from_file_location("_phase_gate_run_joint", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPT.parent))
    spec.loader.exec_module(mod)
    return mod


class _ErrPassAdapter:
    """30 tasks. ``cfg.json`` (in the candidate dir, read via ``ctx``) names which tasks
    error (missing data) and which of the rest pass (reward 1.0, else 0.0)."""

    IDS = IDS

    def tasks(self, split):
        from cap_evolve import Task
        return [Task(id=t) for t in self.IDS]

    def run_target(self, task, ctx, *, seed=0):
        from cap_evolve import Rollout
        cfg = json.loads((Path(ctx) / "cfg.json").read_text())
        if task.id in cfg.get("err", []):
            return Rollout(task_id=task.id, error="429 from registry")
        return Rollout(task_id=task.id, output="pass" if task.id in cfg.get("pass", []) else "fail")

    def score(self, task, rollout):
        from cap_evolve import Score
        r = 1.0 if rollout.output == "pass" else 0.0
        return Score(task_id=task.id, reward=r, trial_rewards=[r])

    def apply(self, candidate_dir, edits=None):
        return None


def test_rollout_mode_gates_on_joint_coverage_not_candidate_marginal(tmp_path, capsys):
    from cap_evolve import RunDir, harness
    from cap_evolve.splits import Splits

    adapter = _ErrPassAdapter()
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="pgjc")
    run_dir.write_splits(Splits(train=[], val=list(adapter.IDS), test=[], seed=0))

    # current: errors on t00..t08 (coverage 21/30=0.70), fails every non-errored task.
    cur_dir = tmp_path / "cur"
    cur_dir.mkdir()
    (cur_dir / "cfg.json").write_text(json.dumps({"err": IDS[:9], "pass": []}))
    run_dir.snapshot("cur", cur_dir)
    harness.evaluate_candidate(adapter, cur_dir, run_dir=run_dir, split="val", tag="cur")

    # candidate: errors on t21..t29 (coverage 21/30=0.70, DISJOINT), passes everything else.
    # Only t09..t20 (12 tasks) have a valid paired comparison on BOTH sides -> joint 12/30=0.40.
    cand_dir = tmp_path / "cand"
    cand_dir.mkdir()
    (cand_dir / "cfg.json").write_text(json.dumps({"err": IDS[21:], "pass": IDS[:21]}))
    run_dir.snapshot("cand", cand_dir)
    harness.evaluate_candidate(adapter, cand_dir, run_dir=run_dir, split="val", tag="cand")

    cur = harness.split_result_from_rollouts(run_dir, "cur", "val")
    cand = harness.split_result_from_rollouts(run_dir, "cand", "val")
    assert cur.coverage == pytest.approx(0.7) and cand.coverage == pytest.approx(0.7)
    assert harness.joint_coverage(cur, cand) == pytest.approx(12 / 30)

    gr = _load_gate_run()
    rc = gr.main(["--run-dir", str(run_dir.root), "--current-tag", "cur",
                 "--candidate-tag", "cand", "--mode", "paired", "--k-se", "1.0"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0

    assert out["n_dropped_pairs"] == 18, out
    assert out["indecisive"] is True, out
    assert out["accept"] is False, out
