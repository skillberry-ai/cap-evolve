"""grow.py must gate the pooled candidate on JOINT paired coverage, not its own pooled
marginal coverage (issue #758, D04 follow-up).

``grow.py`` re-gates a provisional candidate at a pooled n via the same ``gate.decide``
the rest of the framework uses. It used to pass ``coverage=pooled.coverage`` — the
candidate's own n_scored/n_tasks — which can read 70% while the pair with the current
best is only valid on 40% of the frozen val split, if the two sides' errors fall on
different tasks. That is exactly the shape that let a provisional candidate "promote"
off a small paired subset.

Offline, deterministic, zero API.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
AGENT_GROW = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts" / "grow.py"

sys.path.insert(0, str(CORE))

IDS = [f"t{i:02d}" for i in range(30)]

_ADAPTER_SRC = '''
import json
from pathlib import Path

from cap_evolve import CapabilityAdapter, Rollout, Score, Task

IDS = [f"t{i:02d}" for i in range(30)]


class Adapter(CapabilityAdapter):
    def tasks(self, split):
        return [Task(id=t, input=t, target="1") for t in IDS]

    def run_target(self, task, ctx, *, seed=0):
        cfg = json.loads((Path(ctx) / "cfg.json").read_text())
        if task.id in cfg.get("err", []):
            return Rollout(task_id=task.id, error="429 from registry")
        r = 1.0 if task.id in cfg.get("pass", []) else 0.0
        return Rollout(task_id=task.id, output=str(r))

    def score(self, task, rollout):
        r = float(rollout.output) if rollout.output is not None else 0.0
        return Score(task_id=task.id, reward=r, trial_rewards=[r])

    def apply(self, candidate_dir, edits=None):
        return None
'''


def _run_dir(tmp_path, ts):
    from cap_evolve import Budget, RunDir
    return RunDir.create(tmp_path / ".capevolve", ts=ts,
                         budget=Budget(max_iterations=10, max_metric_calls=400, stall=10))


def test_grow_gates_on_joint_coverage_not_pooled_marginal(tmp_path):
    from cap_evolve import harness
    from cap_evolve.check import load_adapter

    project = tmp_path / "project"
    (project / "adapters").mkdir(parents=True)
    (project / "adapters" / "adapter.py").write_text(_ADAPTER_SRC, encoding="utf-8")
    adapter = load_adapter(project)

    run_dir = _run_dir(tmp_path, "growjc")
    run_dir.write_splits(harness.Splits(train=[], val=IDS, test=[], seed=0))

    # seed (current best): errors on t00..t08 (coverage 21/30=0.70), fails every
    # non-errored task it DOES measure.
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "cfg.json").write_text(json.dumps({"err": IDS[:9], "pass": []}))
    run_dir.snapshot("seed", seed_dir)
    run_dir.set_best("seed")
    harness.evaluate_candidate(adapter, seed_dir, run_dir=run_dir, split="val",
                               n_trials=1, tag="seed")

    # candidate: errors on t21..t29 (coverage 21/30=0.70, DISJOINT from seed's errors),
    # passes every non-errored task it measures. The only tasks with a valid paired
    # comparison on BOTH sides are t09..t20 (12 tasks) -- joint coverage 12/30=0.40.
    cand_dir = tmp_path / "cand_1"
    cand_dir.mkdir()
    (cand_dir / "cfg.json").write_text(json.dumps({"err": IDS[21:], "pass": IDS[:21]}))
    run_dir.snapshot("cand_1", cand_dir)
    harness.evaluate_candidate(adapter, cand_dir, run_dir=run_dir, split="val",
                               n_trials=1, tag="cand_1")

    before_seed = harness.split_result_from_rollouts(run_dir, "seed", "val")
    before_cand = harness.split_result_from_rollouts(run_dir, "cand_1", "val")
    assert before_seed.coverage == pytest.approx(0.7) and before_cand.coverage == pytest.approx(0.7)
    assert harness.joint_coverage(before_seed, before_cand) == pytest.approx(12 / 30)

    env = dict(os.environ, PYTHONPATH=str(CORE))
    out = subprocess.run(
        [sys.executable, str(AGENT_GROW), "--run-dir", str(run_dir.root),
         "--project", str(project), "--candidate", "cand_1", "--current", "seed",
         "--add-trials", "1", "--growth-round", "1"],
        capture_output=True, text=True, env=env, cwd=str(AGENT_GROW.parent))
    assert out.returncode == 0, out.stdout + out.stderr
    payload = json.loads(out.stdout)

    # Sanity: the pooled candidate's OWN marginal coverage looks fine (the blind spot);
    # the paired delta on the 12 shared tasks (seed 0.0, candidate 1.0) is a huge,
    # trivially "significant" +1.0 -- exactly the shape that read as a false accept
    # before this fix, off only 40% of the split.
    assert payload["pooled"]["n_tasks"] == 30

    assert payload["joint_coverage"] == pytest.approx(12 / 30, abs=1e-6), payload
    assert payload["n_dropped_pairs"] == 18, payload
    assert payload["verdict"] == "indecisive", payload
    assert payload["recommendation"] != "promote", payload
    assert payload["gate"]["indecisive"] is True, payload["gate"]
