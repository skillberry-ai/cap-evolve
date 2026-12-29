"""#1042: ``final.json["optimizer"]["ablation"]`` must record the resolved ablation
switches that produced the sealed result, both for stock defaults and for a spec
that changes one switch. ``optimizer_config.resolve`` was already called at
act.py/digest.py/ablate.py, but nothing put its result into ``final.json`` —
``harness.finalize`` is the ONE place that file is written, so that is where it
belongs.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from cap_evolve import Rollout, Score, Task, harness
from cap_evolve import optimizer_config
from cap_evolve.skillcheck import temp_run_dir

_S = Path(__file__).resolve().parents[2] / "skills" / "algorithms" / "agent-optimize" / "scripts"


class _Adapter:
    def tasks(self, split):
        return [Task(id=t, input={}) for t in ("a", "b", "c", "d")]

    def run_target(self, task, ctx, *, seed=0):
        return Rollout(task_id=task.id, output="ok")

    def score(self, task, rollout):
        return Score(task_id=task.id, reward=1.0)

    def materialize(self, candidate_dir):
        return {}


def _finalize(tmp_path, spec=None):
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")  # finalize's train/val bookend reads run_dir.best_id's candidate dir
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    return harness.finalize(_Adapter(), run_dir=rd, best_dir=best, spec=spec)


def test_finalize_records_stock_default_ablation(tmp_path):
    payload = _finalize(tmp_path)
    assert payload["optimizer"]["ablation"] == optimizer_config.resolve(None)


def test_finalize_records_ablation_from_spec(tmp_path):
    spec = {"optimizer": {"ablation": {"smart_merge": False}}}
    payload = _finalize(tmp_path, spec=spec)
    resolved = optimizer_config.resolve(spec)
    assert resolved["smart_merge"] is False  # fixture sanity: the switch really changed
    assert payload["optimizer"]["ablation"] == resolved


def test_finalize_reports_the_switches_the_loop_actually_ran_with(tmp_path, monkeypatch):
    """A pinned-at-baseline snapshot was tried and dropped (#1042 follow-up): no step of the
    loop (act.py, digest.py, merge_n.py, ...) reads such a pin, they all resolve live, so a
    pin only records what the baseline process saw — not what the run's iterations, or
    finalize's own process, actually ran with. In agent mode the docs tell the agent to
    `export CAPEVOLVE_ACTIVE_EVAL=1` (or similar) in its own shell AFTER baseline; that same
    shell then also runs finalize. finalize must report what that shell's env resolves to,
    which is what the loop ran with — not a stale snapshot from before the export."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    # What baseline resolved at run start, before any export.
    rd.log_event("ablation_resolved", ablation=optimizer_config.resolve(None))
    # The agent exports this in its own shell after baseline; the loop's own live resolves
    # (ctx.cfg, digest.py, ...) see it from here on, and so does finalize in that same shell.
    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "0")

    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert payload["optimizer"]["ablation"]["smart_merge"] is False, (
        "finalize must report what the loop's shell actually resolves to, not a stale "
        "baseline-time snapshot from before the export")


def test_finalize_validates_ablation_before_burning_the_seal(tmp_path, monkeypatch):
    """A bad CAPEVOLVE_* value raises inside optimizer_config.resolve(). That must happen
    BEFORE begin_test_attempt()/test is scored, so a retry after fixing the env is not
    refused as a second look at the sealed test split."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "maybe")
    try:
        harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
        assert False, "expected the bad env value to raise"
    except ValueError:
        pass
    assert not (rd.root / "final.json").exists()

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "1")  # fix the env, then retry
    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert payload["optimizer"]["ablation"]["smart_merge"] is True


def test_complete_finalize_records_ablation(tmp_path, monkeypatch):
    """act.py's crash-recovery complete_finalize (used when a finalize attempt died after
    scoring test but before final.json was written) must also record the resolved ablation
    switches, and report what THIS process's ctx.cfg resolved to — untested before this
    (#1042). A stale ``ablation_resolved`` event logged earlier (e.g. by a run dir from
    before this fix, or a leftover one) must not override it."""
    if str(_S) not in sys.path:
        sys.path.insert(0, str(_S))
    import act

    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)
    # A stale pin recorded with smart_merge on, before the env below was set.
    rd.log_event("ablation_resolved", ablation=optimizer_config.resolve(None))
    # Simulate a finalize attempt that scored test (FINAL rollouts on disk) but crashed
    # before writing final.json / committing the seal.
    harness.evaluate_candidate(_Adapter(), best, run_dir=rd, split="test", n_trials=1, tag="FINAL")

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "0")

    class _Ctx:
        run_dir = rd
        spec = None
        cfg = optimizer_config.resolve(None)

    payload = act.complete_finalize(_Ctx(), {})
    assert payload["optimizer"]["ablation"] == _Ctx.cfg
    assert payload["optimizer"]["ablation"]["smart_merge"] is False, (
        "complete_finalize must report ctx.cfg (this process's live resolve), not a stale pin")
