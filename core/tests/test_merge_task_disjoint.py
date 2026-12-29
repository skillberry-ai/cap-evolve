"""cap_evolve.gepa's formalized GEPA (arXiv:2507.19457) System-aware Merge eligibility
rule (#638): two candidates are merge-eligible at a common ancestor iff each improved a
non-empty, DISJOINT set of val tasks relative to it -- not just "touched different
files/functions" (module-level), which was agent-optimize's entire disjointness check
before this change (``merge_search.is_mergeable`` / round.py's old ``mergeable_pairs``).

The key case this file demonstrates (see ``test_module_disjoint_but_task_overlapping_...``
below): two candidates that edit DIFFERENT files (so the pre-existing module-level check
alone would call them mergeable) but that empirically fix the SAME val task relative to
their shared ancestor. The old, module-only rule offered this pair for merging; the new
rule, applied first, correctly refuses it because the two "independent" gains are not
independent at all -- combining them would double-count one fix, not compose two.
"""

from __future__ import annotations

from pathlib import Path

from cap_evolve import Budget, RunDir, gepa, harness
from cap_evolve.adapter import CapabilityAdapter
from cap_evolve.types import Rollout, Score, Task


# ---- ancestors_dag / common_ancestor_dag: pure graph-walk, no I/O -------------------------

def test_ancestors_dag_single_parent_chain():
    parents_of = {"c": ["b"], "b": ["a"], "a": []}
    assert gepa.ancestors_dag("c", parents_of) == ["c", "b", "a"]


def test_common_ancestor_dag_finds_shared_root():
    # seed -> a -> x ; seed -> b -> y : common ancestor of x/y is seed.
    parents_of = {"x": ["a"], "a": ["seed"], "y": ["b"], "b": ["seed"], "seed": []}
    assert gepa.common_ancestor_dag("x", "y", parents_of) == "seed"


def test_common_ancestor_dag_handles_merge_nodes_with_two_parents():
    # m has two parents (a merge); its descendant z shares "root" with w via m.
    parents_of = {"z": ["m"], "m": ["a", "b"], "a": ["root"], "b": ["root"],
                 "w": ["root"], "root": []}
    assert gepa.common_ancestor_dag("z", "w", parents_of) == "root"


def test_common_ancestor_dag_none_when_no_shared_ancestor():
    parents_of = {"x": ["root1"], "root1": [], "y": ["root2"], "root2": []}
    assert gepa.common_ancestor_dag("x", "y", parents_of) is None


# ---- task_disjoint_merge_check: real val rollouts on disk, no new eval needed -------------

class _MarkerAdapter(CapabilityAdapter):
    """Task ``i`` passes iff ``needs[i]`` (a marker string) appears in ``tools.txt`` OR
    ``policy.txt`` — two SEPARATE files, so a fix can land in either one independently."""

    NEEDS = {"t0": "FIX_T0", "t1": "FIX_T1", "t2": "FIX_T0"}  # t0 and t2 share a marker

    def tasks(self, split):
        return [Task(id=tid) for tid in self.NEEDS]

    def run_target(self, task, ctx, *, seed=0):
        src = ((Path(ctx) / "tools.txt").read_text(encoding="utf-8")
              + (Path(ctx) / "policy.txt").read_text(encoding="utf-8"))
        return Rollout(task_id=task.id, output=src)

    def run_trials(self, tasks, ctx, *, n_trials, base_seed):
        from cap_evolve.trials import run_trials_pool
        return run_trials_pool(lambda t, s: self.run_target(t, ctx, seed=s), tasks,
                               n_trials=n_trials, base_seed=base_seed)

    def score(self, task, rollout):
        need = self.NEEDS[task.id]
        ok = need in (rollout.output or "")
        r = 1.0 if ok else 0.0
        return Score(task_id=task.id, reward=r, feedback="ok" if ok else f"needs {need}",
                     trial_rewards=[r])


def _cap(root: Path, name: str, tools: str = "base\n", policy: str = "base\n") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "tools.txt").write_text(tools, encoding="utf-8")
    (d / "policy.txt").write_text(policy, encoding="utf-8")
    return d


def _setup(tmp_path: Path):
    adapter = _MarkerAdapter()
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="ci", budget=Budget(max_iterations=10))
    harness.ensure_splits(adapter, run_dir, seed=0,
                          split_ids={"val": ["t0", "t1", "t2"], "train": [], "test": []})
    ancestor = _cap(tmp_path, "ancestor", "base\n")
    harness.evaluate_candidate(adapter, ancestor, run_dir=run_dir, split="val", tag="ancestor")
    return adapter, run_dir, ancestor


def test_disjoint_fixed_sets_are_eligible(tmp_path):
    """A fixes t0 (marker FIX_T0), B fixes t1 (marker FIX_T1) — disjoint, both non-empty."""
    adapter, run_dir, ancestor = _setup(tmp_path)
    a = _cap(tmp_path, "a", "base\nFIX_T0\n")
    b = _cap(tmp_path, "b", "base\nFIX_T1\n")
    harness.evaluate_candidate(adapter, a, run_dir=run_dir, split="val", tag="a")
    harness.evaluate_candidate(adapter, b, run_dir=run_dir, split="val", tag="b")

    out = gepa.task_disjoint_merge_check(run_dir, "a", "b", "ancestor")
    assert out["rule"] == "task_disjoint"
    assert out["eligible"] is True
    assert out["improved_a"] == ["t0", "t2"] and out["improved_b"] == ["t1"]
    assert out["overlap"] == []


def test_module_disjoint_but_task_overlapping_is_not_eligible(tmp_path):
    """#638's motivating case: A edits ONLY tools.txt, B edits ONLY policy.txt — module-level
    disjoint (the OLD, module-only rule -- ``merge_search.is_mergeable``, agent-optimize's
    entire disjointness check before this change -- calls this pair mergeable, since at most
    one side diverged per file). But BOTH independently land the SAME marker (``FIX_T0``),
    so both fix t0 AND t2 relative to the ancestor: the two "gains" are one gain measured
    twice, not two gains that compose. The new per-task rule must refuse this pair where the
    stale module-only rule did not even look far enough to catch it.
    """
    import sys
    SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "algorithms" / "agent-optimize" / "scripts"
    sys.path.insert(0, str(SCRIPTS))
    import merge_search  # noqa: E402

    adapter, run_dir, ancestor = _setup(tmp_path)
    a = _cap(tmp_path, "mod_a", tools="base\nFIX_T0\n")              # only tools.txt changed
    b = _cap(tmp_path, "mod_b", policy="base\nFIX_T0\n")             # only policy.txt changed
    harness.evaluate_candidate(adapter, a, run_dir=run_dir, split="val", tag="mod_a")
    harness.evaluate_candidate(adapter, b, run_dir=run_dir, split="val", tag="mod_b")

    # Prove the fixture is genuinely module-disjoint: this is exactly what the OLD rule
    # checked, and ALONE it says fine -- no file both sides touched.
    old_rule = merge_search.is_mergeable(a, b, ancestor)
    assert old_rule["mergeable"] is True, (
        "fixture must be module-disjoint for this test to prove anything", old_rule)

    out = gepa.task_disjoint_merge_check(run_dir, "mod_a", "mod_b", "ancestor")
    assert out["rule"] == "task_disjoint"
    assert out["eligible"] is False, (
        "module check says mergeable, but both sides fixed the SAME tasks (t0, t2) -- "
        "the new task-level rule must refuse this where the old module-only rule did not")
    assert out["overlap"] == ["t0", "t2"]


def test_no_task_data_labels_the_fallback_instead_of_silently_allowing(tmp_path):
    """Neither candidate has been evaluated at all: no per-task evidence exists, so the
    rule reports this explicitly (``rule: "no_task_data"``) rather than defaulting to
    eligible -- the caller decides what to fall back to (module check)."""
    adapter, run_dir, ancestor = _setup(tmp_path)
    out = gepa.task_disjoint_merge_check(run_dir, "never_run_a", "never_run_b", "ancestor")
    assert out == {"eligible": None, "rule": "no_task_data", "ancestor": "ancestor"}
