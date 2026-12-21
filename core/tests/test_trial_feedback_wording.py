"""An adapter's ``score()`` feedback speaks for ONE trial, not the whole task.

Core lists each trial's text under the task's mean reward (``[trial k reward r]`` labels,
``feedback_digest.join_trial_feedback``), so a trial's text must not state a result for
the task. These pin the shipped adapters' wording and the FLAKY header core prints above
those entries in the failure index.
"""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

#: Openings that state a result for the whole task ("Instance" is swe_bench's word for a task).
TASK_WORDED = re.compile(r"\b(Task|Instance) (fully solved|reward\b|scored\b|not solved\b|resolved\b|NOT resolved\b)")


@pytest.fixture
def load(monkeypatch):
    """Import an adapter file by path. tau2 and swe_bench import the shared ``model_config``,
    which needs a MODEL; both are set for this test only. tau2 itself is imported lazily
    inside the adapters' methods, so it needs no stub."""
    monkeypatch.setenv("MODEL", os.environ.get("MODEL") or "litellm_proxy/dummy")
    monkeypatch.syspath_prepend(str(REPO / "benchmarks/_shared"))

    def _load(rel: str):
        spec = importlib.util.spec_from_file_location("_fbw_" + rel.replace("/", "_"), REPO / rel)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except ImportError as e:  # pragma: no cover - host without a benchmark dependency
            pytest.skip(f"{rel} needs {e.name}")
        return mod
    return _load


SKILLSBENCH = [
    "benchmarks/skillsbench/template/adapter.py",
    "benchmarks/skillsbench/examples/shared_skills/adapters/adapter.py",
]
TAU2 = [
    "benchmarks/tau2/template/adapter.py",
    "benchmarks/tau2/examples/airline/adapters/adapter.py",
]

_CTRF_FAIL = {"results": {"tests": [
    {"name": "::TestOutputs::test_answer_value_correct", "status": "failed",
     "message": "assertion error"}]}}


@pytest.mark.parametrize("rel", SKILLSBENCH)
@pytest.mark.parametrize("reward,ctrf", [(1.0, {}), (0.0, _CTRF_FAIL), (0.5, {})])
def test_skillsbench_feedback_speaks_for_one_trial(load, rel, reward, ctrf):
    fb = load(rel)._build_feedback(reward, ctrf)
    assert not TASK_WORDED.search(fb), fb
    assert "trial" in fb.lower(), fb


@pytest.mark.parametrize("rel", TAU2)
@pytest.mark.parametrize("reward,info", [(1.0, {}), (0.0, {}), (0.0, {"reward_basis": ["DB"]})])
def test_tau2_feedback_speaks_for_one_trial(load, rel, reward, info):
    fb = load(rel).Adapter._build_feedback(reward, info, {})
    assert not TASK_WORDED.search(fb), fb
    assert "trial" in fb.lower(), fb


@pytest.mark.parametrize("reward", [1.0, 0.5, 0.0])
def test_harbor_feedback_speaks_for_one_trial(reward):
    from capevolve_harbor.results import TrialResult, build_feedback
    fb = build_feedback(TrialResult(task_id="t1", reward=reward))
    assert not TASK_WORDED.search(fb), fb
    assert "trial" in fb.lower(), fb


_SWE_REPORT = {"resolved_ids": ["a-1"], "unresolved_ids": ["b-2"]}


@pytest.mark.parametrize("iid", ["a-1", "b-2"])
def test_swe_bench_feedback_speaks_for_one_trial(load, iid):
    _, fb, _ = load("benchmarks/swe_bench/template/adapter.py")._score_from_report(iid, _SWE_REPORT, 0)
    assert not TASK_WORDED.search(fb), fb
    assert "trial" in fb.lower(), fb


def test_core_score_contract_says_feedback_is_one_trial():
    from cap_evolve.adapter import CapabilityAdapter
    doc = " ".join((CapabilityAdapter.score.__doc__ or "").split())
    assert "One rollout is ONE trial" in doc


def test_flaky_header_says_each_trial_block_covers_only_its_trials():
    from cap_evolve import harness
    flaky = [{"task_id": "t", "reward": 1 / 3,
              "feedback": "[trial 0 reward 1.000]\nok\n\n[trial 1 reward 0.000]\nbad"}]
    block = harness._failures_block([], flaky, [])
    assert "Each [trial k reward r] block describes only those trials, not the whole task." in block
