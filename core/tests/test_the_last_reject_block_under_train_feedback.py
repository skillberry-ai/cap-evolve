"""Under ``hc_feedback_split: train`` the last-reject block is the VERDICT only, and the new move lists stay sealed.

A rejected candidate is judged on val alone, and under train feedback val's per-task results are sealed from
the proposer. ``_last_reject_block`` would otherwise list the reject's val tasks, their val rewards and their
judge feedback. So in that mode it shows the two val aggregates and nothing per task. The step record's
``regressed`` / ``improved`` / ``unresolved`` lists hold val task ids (and per-task val rewards) the same way
``broke`` / ``fixed`` do, so they are sealed with them.

Zero API, 0-1 rewards (so the drops are ``regressed`` / ``improved``, not ``broke`` / ``fixed``), and every val
judge rationale carries a marker that must never reach a proposer.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cap_evolve import Rollout, Score, feedback_digest, harness  # noqa: E402
from cap_evolve.loop import SplitResult  # noqa: E402
from test_hc_feedback_split import GATE, TR, VA, Adapter, Scripted, _events, _leaks, _setup  # noqa: E402
from test_the_next_prompt_shows_the_last_reject import BEST, _reject_step  # noqa: E402

VAL_MARK = "VALSECRET"

# name -> {task: reward}. 0-1 rewards; nothing on val ever reaches 1.0, so every val move is regressed/improved.
REWARD = {
    "seed": {**{t: 0.5 for t in TR}, **{t: 0.6 for t in VA}},
    # val mean 0.6 -> 0.4375: 4 drops, 1 gain, 3 unchanged. Rejected.
    "worse": {**{t: 0.5 for t in TR}, **{t: 0.2 for t in VA[:4]}, VA[4]: 0.9, **{t: 0.6 for t in VA[5:]}},
    "again": {**{t: 0.5 for t in TR}, **{t: 0.6 for t in VA}},
}


class ContinuousAdapter(Adapter):
    def run_target(self, task, ctx, *, seed=0):
        name = json.loads((Path(ctx) / "cfg.json").read_text())["name"]
        self.calls.append(task.id)
        return Rollout(task_id=task.id, output=str(REWARD[name].get(task.id, 0.0)), trace=f"trace {task.id}")

    def score(self, task, rollout):
        r = float(rollout.output)
        fb = (f"{VAL_MARK} judge on {task.id}: scored {r:.2f}" if task.id in VA
              else f"train judge on {task.id}: scored {r:.2f}")
        return Score(task_id=task.id, reward=r, trial_rewards=[r], feedback=fb)


class _TrainRun:
    """The two things ``feedback_split`` reads: a non-pooled split, ``hc_feedback_split`` frozen to train."""

    class _S:
        pooled = False

        def ids(self, split):
            return ["rfe-005", "rfe-014", "rfe-021", "init-001"]

    def read_splits(self):
        return self._S()

    def _read_state(self):
        return {"hc_feedback_split": "train"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("CAPEVOLVE_HC_FEEDBACK_SPLIT", raising=False)
    monkeypatch.delenv("CAPEVOLVE_SEALED_DIR", raising=False)


def test_the_block_is_the_verdict_only_and_spends_no_feedback_budget():
    budget = feedback_digest.Budget(total=4000)
    text = harness._last_reject_block([_reject_step()], BEST, run_dir=_TrainRun(), budget=budget)
    assert "Last rejected candidate `cand_0001` — the verdict only" in text
    assert "scored 0.570 on the held-out val split against the current best's 0.660" in text
    assert "was rejected" in text and "./prior_iterations/cand_0001/" in text
    for t in ("rfe-005", "rfe-014", "rfe-021", "init-001"):            # no task id
        assert t not in text
    for fb in ("cand:", "best:", "timed out", "re-scored WHY"):         # no judge feedback
        assert fb not in text
    for r in ("0.70", "0.32", "0.48", "0.55", "0.69"):                  # no per-task reward
        assert r not in text
    assert "Measurably" not in text
    assert budget.used == 0                                             # the failure index keeps it all


def test_an_indecisive_step_under_train_is_not_called_rejected():
    step = {**_reject_step(), "decision": {"indecisive": True}}
    text = harness._last_reject_block([step], BEST, run_dir=_TrainRun())
    assert "Last unaccepted candidate `cand_0001`" in text and "could not decide" in text
    assert "was rejected" not in text and "rfe-005" not in text


def test_no_val_detail_of_a_reject_reaches_the_next_proposer(tmp_path):
    adapter, rd, base = _setup(tmp_path, adapter=ContinuousAdapter())
    opt = Scripted(["worse", "again"], tmp_path / "captures")
    res = harness.hill_climb_loop(adapter, run_dir=rd, optimizer=opt, current_val=base,
                                  max_iterations=2, n_trials=1, gate_kwargs=dict(GATE))
    assert harness.feedback_split(rd) == "train"             # resolved (the default) by the loop
    step = res["steps"][0]
    assert step["accepted"] is False
    # The framework itself measured the continuous moves on val (the returned dict is not shown).
    assert sorted(step["regressed"]) == sorted(VA[:4]) and step["improved"] == [VA[4]]
    assert step["broke"] == [] and step["fixed"] == []

    prompt = opt.calls[1]["prompt"]
    assert "Last rejected candidate `cand_0001` — the verdict only" in prompt
    assert "scored 0.438 on the held-out val split against the current best's 0.600" in prompt
    assert "Measurably WORSE" not in prompt and "Measurably BETTER" not in prompt
    assert VAL_MARK not in prompt
    for call in opt.calls:
        assert VAL_MARK not in call["prompt"]
        assert not _leaks(call["snap"], VA), _leaks(call["snap"], VA)[:5]
        assert not _leaks(call["snap"], [VAL_MARK]), _leaks(call["snap"], [VAL_MARK])[:5]

    # The step event carries counts only; the lists (with val ids and val rewards) are in the sealed dir.
    ev = _events(rd, "step")[0]
    for k in ("broke", "fixed", "regressed", "improved", "unresolved"):
        assert k not in ev, k
    assert (ev["n_regressed"], ev["n_improved"], ev["n_broke"], ev["n_fixed"]) == (4, 1, 0, 0)
    sealed = [json.loads(l) for l in (rd.sealed_dir / "steps.jsonl").read_text().splitlines()]
    row = {r["candidate"]: r for r in sealed}["cand_0001"]
    assert sorted(row["regressed"]) == sorted(VA[:4]) and row["improved"] == [VA[4]]

    # LEDGER: a rejected candidate under train has the val verdict and "—" in all five per-task columns.
    ledger = (opt.calls[1]["snap"] / "LEDGER.md").read_text()
    assert "regressed on train (dropped, never passing)" in ledger
    line = [l for l in ledger.splitlines() if "| cand_0001 |" in l][0]
    assert line.count("| — ") == 5, line

    # And nothing in the whole run tree names a val task or carries a val rationale.
    holders = {f for f, _, _ in _leaks(rd.root, VA + [VAL_MARK], skip=(".git/objects",))}
    assert not holders, sorted(holders)[:10]


def test_val_feedback_runs_still_get_the_full_block(tmp_path):
    adapter, rd, base = _setup(tmp_path, adapter=ContinuousAdapter(), spec={"hc_feedback_split": "val"})
    opt = Scripted(["worse", "again"], tmp_path / "captures")
    harness.hill_climb_loop(adapter, run_dir=rd, optimizer=opt, current_val=base,
                            max_iterations=2, n_trials=1, gate_kwargs=dict(GATE))
    assert harness.feedback_split(rd) == "val"
    prompt = opt.calls[1]["prompt"]
    assert "Last rejected candidate `cand_0001` vs the current best" in prompt
    assert "Measurably WORSE than the best (4, moved > 2·SE)" in prompt
    assert f"{VAL_MARK} judge on {VA[0]}: scored 0.20" in prompt
