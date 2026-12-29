"""SkillOpt loop — offline, deterministic, zero-API unit + e2e tests.

Drives ``skillopt_loop`` with the shared synthetic adapter + in-process mock
optimizer (``cap_evolve.skillcheck``) and asserts the SkillOpt mechanics:
epochs×mini-batches, the decaying textual learning rate, the bounded per-epoch
rejected-edit buffer, the GATED epoch-boundary slow update, and a sealed test.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))


def _fresh(tmp_path, ts, *, n=8, level=0, max_iterations=50):
    from cap_evolve import Budget, RunDir, harness
    from cap_evolve.skillcheck import SyntheticAdapter, seed_capability_dir
    adapter = SyntheticAdapter(n=n)
    seed = seed_capability_dir(tmp_path, level=level)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=max_iterations))
    harness.ensure_splits(adapter, run_dir, seed=0)
    base = harness.baseline(adapter, seed, run_dir=run_dir)
    return adapter, run_dir, base


class _EvenOddAdapter:
    """Deterministic adapter whose per-task outcome depends only on the task id
    (even-numbered tasks pass, odd fail), never on the candidate — so val always
    has a genuine mix of passing/failing tasks regardless of which edit lands.
    Used to prove the rendered prompt carries real val content (#371)."""

    def __init__(self, n=12):
        self.n = n

    def tasks(self, split):
        from cap_evolve.types import Task
        return [Task(id=f"t{i}", input=f"x{i}", target="ok") for i in range(1, self.n + 1)]

    def run_target(self, task, ctx, *, seed=0):
        from cap_evolve.types import Rollout
        return Rollout(task_id=task.id, output="x", trace="")

    def score(self, task, rollout):
        from cap_evolve.types import Score
        ok = int(task.id[1:]) % 2 == 0
        fb = "pass" if ok else "wrong result"
        return Score(task_id=task.id, reward=1.0 if ok else 0.0, feedback=fb,
                     trial_rewards=[1.0 if ok else 0.0])


def _fresh_evenodd(tmp_path, ts, *, n=12, max_iterations=50):
    from cap_evolve import Budget, RunDir, harness
    adapter = _EvenOddAdapter(n=n)
    seed = tmp_path / "seed_capability"
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "SKILL.md").write_text("seed\n", encoding="utf-8")
    run_dir = RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=max_iterations))
    harness.ensure_splits(adapter, run_dir, seed=0)
    base = harness.baseline(adapter, seed, run_dir=run_dir)
    return adapter, run_dir, base


def test_schedule_decays():
    from cap_evolve.lr_schedule import build_schedule
    sched = build_schedule("cosine", max_lr=4, min_lr=2, total_steps=8)
    assert len(sched) == 8
    assert sched[0] == 4 and sched[-1] == 2
    assert sched[0] >= sched[-1]
    assert all(2 <= x <= 4 for x in sched)


def test_loop_runs_epochs_and_improves(tmp_path):
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "e2e")
    assert base.reward == 0.0  # level 0 solves nothing

    # bump=8 solves every task in one edit so the paired gate's small-val SE
    # collapses to 0 (both val tasks move +1) → strict fallback accepts. (bump=2
    # would legitimately be rejected by the paired gate on a 2-task val set — the
    # documented small-val pitfall, exercised in test_small_val_gate_rejects.)
    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=8),
        current_val=base, epochs=2, batch_size=2, accumulation=1,
        edit_budget=4, min_edit_budget=2, lr_schedule="cosine",
        gate_kwargs={"mode": "significant", "k_se": 1.0},
        slow_update=True, slow_update_sample=4, store=None,
    )
    assert result["algorithm"] == "skillopt"
    assert result["epochs"] == 2
    assert len(result["steps"]) >= 2
    assert result["accepts"] >= 1
    # monotone-improving optimizer should climb above the (zero) baseline
    assert result["best_val"] > base.reward
    # result mirrors hill_climb_loop's shape + skillopt extras
    for key in ("best_id", "best_val", "iterations", "accepts", "stop_reason", "steps",
                "edit_budget_schedule", "epoch_stats", "slow_updates"):
        assert key in result


def test_edit_budget_schedule_in_result_decays(tmp_path):
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "sched")
    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=1),
        current_val=base, epochs=3, batch_size=2, lr_schedule="cosine",
        edit_budget=4, min_edit_budget=2, slow_update=False, store=None,
    )
    sched = result["edit_budget_schedule"]
    assert sched[0] >= sched[-1]
    # each training step logged its budget L
    budgets = [s["edit_budget"] for s in result["steps"] if s.get("step_in_epoch") != "slow"]
    assert budgets and budgets[0] >= budgets[-1]


def test_rejected_buffer_populated_and_bounded(tmp_path):
    """A non-improving optimizer rejects every step → buffer is populated. The
    module's buffer cap bounds it."""
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "buf")
    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=0),  # never improves
        current_val=base, epochs=1, batch_size=1, accumulation=1,
        edit_budget=4, min_edit_budget=2, slow_update=False, store=None,
    )
    rejects = sum(1 for s in result["steps"] if not s["accepted"])
    assert rejects >= 1
    assert 0 < skillopt._MAX_BUFFER_STEPS <= 50

    # the buffer block builder caps task ids per pattern and patterns per block
    block = skillopt._buffer_block(
        3,
        step_buffer=[{"failure_patterns": [
            {"pattern": "p", "task_ids": ["a", "b", "c", "d", "e"], "n": 5}]}],
        rejected_this_epoch=[{"candidate_id": f"c{i}", "val_delta": -0.1} for i in range(40)],
    )
    # only up to 3 task ids shown per pattern
    assert "a, b, c" in block and "d, e" not in block


def test_slow_update_is_gated_not_forced(tmp_path):
    """The epoch-boundary slow update appears as a normal gate-decided step (it
    carries a decision and is accept/rejected by the val gate), never force-accepted."""
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    # bump=0 → the slow update cannot improve val, so the gate MUST reject it.
    adapter, run_dir, base = _fresh(tmp_path, "slow")
    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=0),
        current_val=base, epochs=2, batch_size=2, slow_update=True,
        slow_update_sample=4, store=None,
    )
    assert len(result["slow_updates"]) >= 1
    slow_steps = [s for s in result["steps"] if s.get("step_in_epoch") == "slow"]
    assert slow_steps, "slow update did not produce a step"
    for s in slow_steps:
        assert "decision" in s          # went through the gate
        assert s["accepted"] is False   # a non-improving slow edit is rejected, not forced


def test_categorize_regressed_vs_stable():
    from cap_evolve.skillopt import _categorize
    prev = [{"task_id": "a", "reward": 1.0}, {"task_id": "b", "reward": 0.0},
            {"task_id": "c", "reward": 1.0}, {"task_id": "d", "reward": 0.0}]
    cur = [{"task_id": "a", "reward": 0.0, "feedback": "broke"},   # regressed
           {"task_id": "b", "reward": 0.0},                        # persistent_fail
           {"task_id": "c", "reward": 1.0},                        # stable_success
           {"task_id": "d", "reward": 1.0}]                        # improved
    cats = _categorize(prev, cur)
    assert [pt["task_id"] for pt in cats["regressed"]] == ["a"]
    assert [pt["task_id"] for pt in cats["persistent_fail"]] == ["b"]
    assert [pt["task_id"] for pt in cats["stable_success"]] == ["c"]
    assert "d" in [pt["task_id"] for pt in cats["improved"]]


def test_test_split_never_consumed(tmp_path):
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "seal")
    skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=8),
        current_val=base, epochs=2, batch_size=2, slow_update=True,
        slow_update_sample=4, store=None,
    )
    assert run_dir.read_splits().test_used is False


def test_small_val_gate_rejects_on_paired_se(tmp_path):
    """PITFALL coverage: on a tiny (2-task) val set, a partial improvement
    (bump=2 → only one val task moves) is correctly REJECTED by the default
    paired significance gate (Δ̄ <= 1·SE), not naively accepted on Δ>0."""
    from cap_evolve import skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "smallval")
    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=2),
        current_val=base, epochs=1, batch_size=2,
        gate_kwargs={"mode": "significant", "k_se": 1.0},
        slow_update=False, store=None,
    )
    # every step improves t0 (Δ=+0.5) but the 2-task paired SE equals the mean,
    # so the gate holds the line — no accept on noise.
    assert result["accepts"] == 0
    assert result["best_val"] == base.reward


def test_resume_never_overwrites_an_earlier_candidate(tmp_path):
    """Run 1 stops at max_iterations=1 after accepting a good edit; run 2 resumes
    with a bigger budget and makes a bad (rejected) edit. The resumed step must get a
    NEW id, so the best candidate's files stay as they were and no earlier folder is
    replaced (before the fix the resumed step reused ``so_e01s01`` and overwrote it)."""
    from cap_evolve import RunDir, harness, skillopt
    from cap_evolve.skillcheck import make_mock_optimizer
    adapter, run_dir, base = _fresh(tmp_path, "resume", max_iterations=1)
    kw = dict(epochs=2, batch_size=2, accumulation=1, edit_budget=4, min_edit_budget=2,
              gate_kwargs={"mode": "significant", "k_se": 1.0}, slow_update=False, store=None)

    r1 = skillopt.skillopt_loop(adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=8),
                                current_val=base, **kw)
    assert r1["accepts"] == 1
    best_id = run_dir.best_id
    assert best_id == "so_e01s01"
    cands = run_dir.candidates
    before_names = {p.name for p in cands.iterdir() if p.is_dir()}
    best_files = {p.relative_to(cands / best_id): p.read_bytes()
                  for p in (cands / best_id).rglob("*") if p.is_file()}
    assert best_files

    # Resume: reopen the run, raise the budget, and make a bad edit.
    run_dir = RunDir.open(run_dir.root)
    run_dir.update_budget(max_iterations=2)
    cur = harness.resume_val(run_dir, run_dir.best_id)
    r2 = skillopt.skillopt_loop(adapter, run_dir=run_dir, optimizer=make_mock_optimizer(bump=-8),
                                current_val=cur, **kw)
    assert len(r2["steps"]) == 1
    step = r2["steps"][0]
    assert step["accepted"] is False
    # (b) the resumed step got an id never used before
    assert step["candidate_id"] not in before_names
    assert step["candidate_id"] == "so_e01s02"
    # (a) the best is unchanged — both the pointer and its files
    assert run_dir.best_id == best_id
    after_files = {p.relative_to(cands / best_id): p.read_bytes()
                   for p in (cands / best_id).rglob("*") if p.is_file()}
    assert after_files == best_files
    # (c) every earlier candidate folder is still there
    after_names = {p.name for p in cands.iterdir() if p.is_dir()}
    assert before_names <= after_names


def test_unused_id_never_returns_an_existing_folder(tmp_path):
    from cap_evolve import skillopt
    _, run_dir, _ = _fresh(tmp_path, "uid")
    (run_dir.candidates / "so_e01s01").mkdir(parents=True)
    assert skillopt._unused_id(run_dir, "so_e02s01") == "so_e02s01"
    assert skillopt._unused_id(run_dir, "so_e01s01") == "so_e01s01_r2"
    (run_dir.candidates / "so_e01s01_r2").mkdir()
    assert skillopt._unused_id(run_dir, "so_e01s01") == "so_e01s01_r3"


def test_minibatch_focus_carries_real_train_failures_never_val(tmp_path):
    """#371 (fixed on the TRAIN side): a mini-batch step's rendered instructions
    must carry real per-task failure content from the parent's TRAIN rows — the
    original bug was an always-empty focus block, because the mini-batch ids came
    from TRAIN but were filtered against the VAL result (disjoint sets). The fix
    must not swap which split is empty-filtered for which is sent to the
    proposer: val stays the gate only, so no val id or val per-task row may reach
    this prompt (the repo's other loops — hill-climb's ``hc_feedback_split:
    train``, gepa's train minibatch — learn from train for the same reason)."""
    from cap_evolve import skillopt
    captured = []

    def capturing_optimizer(workdir, instructions):
        captured.append(instructions)

    adapter, run_dir, base = _fresh_evenodd(tmp_path, "focus")
    train_ids = {str(t) for t in run_dir.read_splits().train}
    val_ids = {str(t) for t in run_dir.read_splits().val}
    assert train_ids, "train split must be non-empty for this test to mean anything"
    assert val_ids, "val split must be non-empty, so a val leak would be visible"
    assert 0.0 < base.reward < 1.0, "train/val must be a genuine mix of passing/failing tasks"

    skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=capturing_optimizer,
        current_val=base, epochs=1, batch_size=3, accumulation=1,
        edit_budget=4, min_edit_budget=2, slow_update=False, store=None,
    )
    assert captured, "the optimizer was never invoked"
    rendered = captured[0]
    # The "no failures in focus" fallback must NOT fire: train genuinely has failures.
    assert "No actionable failures in focus" not in rendered
    assert "## (a)" in rendered and "ALWAYS-failing" in rendered
    # At least one listed failing task id must be a real TRAIN id, not empty bookkeeping.
    assert any(f"- {tid} (reward" in rendered for tid in train_ids)
    # No val id may appear as a per-task failure row — the proposer must never see val.
    assert not any(f"- {tid} (reward" in rendered for tid in val_ids)


def test_slow_update_focus_carries_real_train_status_never_val(tmp_path):
    """#371 site 2: the epoch-boundary slow update's rendered instructions must
    reflect the parent's real TRAIN status (the longitudinal sample), and never
    render a val task id or val per-task row to the proposer."""
    from cap_evolve import skillopt
    captured = []

    def capturing_optimizer(workdir, instructions):
        captured.append(instructions)

    adapter, run_dir, base = _fresh_evenodd(tmp_path, "slowfocus")
    val_ids = {str(t) for t in run_dir.read_splits().val}
    assert val_ids, "val split must be non-empty, so a val leak would be visible"

    skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=capturing_optimizer,
        current_val=base, epochs=2, batch_size=3, accumulation=1,
        edit_budget=4, min_edit_budget=2, slow_update=True, slow_update_sample=4,
        store=None,
    )
    # The slow update is the LAST prompt the optimizer saw this run (it runs at
    # the epoch boundary, after all of epoch 2's mini-batch steps).
    rendered = captured[-1]
    assert "slow/meta update" in rendered
    assert "No actionable failures in focus" not in rendered
    assert "## (a)" in rendered and "ALWAYS-failing" in rendered
    assert not any(f"- {tid} (reward" in rendered for tid in val_ids)


def test_empty_train_still_runs_a_mini_batch_step_per_epoch(tmp_path):
    """Regression: an empty TRAIN split must degrade to an UNFOCUSED step
    (``focus_ids=None``) rather than breaking the epoch outright — breaking
    silently would run ZERO mini-batch steps per epoch."""
    from cap_evolve import skillopt
    adapter, run_dir, base = _fresh_evenodd(tmp_path, "emptytrain", n=1)
    assert run_dir.read_splits().train == []

    captured = []

    def capturing_optimizer(workdir, instructions):
        captured.append(instructions)

    result = skillopt.skillopt_loop(
        adapter, run_dir=run_dir, optimizer=capturing_optimizer,
        current_val=base, epochs=3, batch_size=3, accumulation=1,
        edit_budget=4, min_edit_budget=2, slow_update=False, store=None,
    )
    # One mini-batch step must run per epoch, same as before #371's fix.
    assert [s["steps"] for s in result["epoch_stats"]] == [1, 1, 1]
    assert len(result["steps"]) == 3
    assert captured, "the optimizer was never invoked"
