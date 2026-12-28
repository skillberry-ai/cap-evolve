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


def test_finalize_reports_the_during_run_ablation_not_a_later_env_change(tmp_path, monkeypatch):
    """TOCTOU (#1042 follow-up): the switches finalize reports must be the ones the run
    actually executed with, not whatever CAPEVOLVE_* env happens to be set in finalize's
    own process/shell — agent-optimize's phases are separate processes, so the two can
    differ. The baseline phase logs an ``ablation_resolved`` event once, at the moment
    the run first resolves its config; finalize must read THAT, not re-resolve live."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    rd.set_best("seed")
    best = rd.candidate_dir("seed")
    best.mkdir(parents=True)

    monkeypatch.setenv("CAPEVOLVE_SMART_MERGE", "0")
    # What the baseline phase does at run start, while the ablation-off env is live.
    rd.log_event("ablation_resolved", ablation=optimizer_config.resolve(None))
    monkeypatch.delenv("CAPEVOLVE_SMART_MERGE")  # gone by the time finalize runs

    payload = harness.finalize(_Adapter(), run_dir=rd, best_dir=best)
    assert payload["optimizer"]["ablation"]["smart_merge"] is False, (
        "finalize must report the during-run value, not live-resolve with the env gone")


def test_resolved_for_run_falls_back_to_live_resolve_without_the_event(tmp_path):
    """A run dir with no ``ablation_resolved`` event (started before this fix, or built by
    hand, as every other test in this file does) still gets a sensible answer."""
    rd, _ = temp_run_dir(Path(tmp_path), ids=("a", "b", "c", "d"), seed=0)
    assert optimizer_config.resolved_for_run(rd, None) == optimizer_config.resolve(None)
