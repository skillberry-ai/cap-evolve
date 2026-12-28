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
