"""Wiring proofs for #286: an exception from evaluate_candidate (e.g. an adapter's
live()/rollout setup raising) must cost one candidate, not abort the run — the
same discipline ``run_step`` already applies to the optimizer call beside it.

* a single evaluate_candidate raise is an INDECISIVE step (parent unchanged, stall
  NOT counted, not filed in the rejected memory — the candidate was never measured,
  so it is neither evidence the optimizer ran out of ideas nor a fact about the
  edit), and the run keeps going to the next iteration;
* N consecutive raises look like a broken environment, not N unlucky candidates,
  and must surface loudly (raise out of run_step) instead of being swallowed.
"""

import contextlib
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "skill"

sys.path.insert(0, str(CORE))


@pytest.fixture(autouse=True)
def _env():
    old = dict(os.environ)
    os.environ["CAPEVOLVE_CORE"] = str(CORE)
    os.environ["CAPEVOLVE_TOY_DATA"] = str(EXAMPLE)
    os.environ["CAPEVOLVE_SKILLS_DIR"] = str(REPO / "skills")
    yield
    os.environ.clear()
    os.environ.update(old)


def _adapter():
    spec = importlib.util.spec_from_file_location("toy_skill_adapter", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Adapter()


class RaisingLiveAdapter:
    """Wraps a real adapter; ``live()`` raises for the first ``fail_times`` calls
    AFTER ``skip`` calls (simulating an adapter's live()/rollout setup blowing up),
    then delegates. ``skip`` lets baseline's own evaluate_candidate calls (val AND
    train, both full-split and distinct under this fixture's ratios — the calls
    that happen before any run_step under test) go through cleanly."""

    def __init__(self, inner, fail_times: int, skip: int = 0):
        self._inner = inner
        self.fail_times = fail_times
        self.skip = skip
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    @contextlib.contextmanager
    def live(self, candidate_dir):
        self.calls += 1
        if self.skip < self.calls <= self.skip + self.fail_times:
            raise RuntimeError(f"adapter live() blew up on call {self.calls}")
        with self._inner.live(candidate_dir) as ctx:
            yield ctx


def _fresh_run(tmp_path: Path, adapter, ts: str):
    from cap_evolve import Budget, RunDir, harness
    seed = tmp_path / ts / "seed_capability"
    shutil.copytree(EXAMPLE / "seed_capability", seed)
    rd = RunDir.create(tmp_path / ts / ".capevolve", ts=ts,
                       budget=Budget(max_iterations=5, stall=2))
    harness.ensure_splits(adapter, rd, seed=0, ratios=(0.2, 0.4, 0.4))
    return rd, harness.baseline(adapter, seed, run_dir=rd)


_GOOD_EDITS = json.loads((EXAMPLE / "mock_script.json").read_text(encoding="utf-8"))["edits"]


def _good_edit(workdir: Path, instructions: str):
    for e in _GOOD_EDITS:
        target = workdir / e["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        cur = target.read_text(encoding="utf-8") if target.exists() else ""
        target.write_text(e["text"] if e["op"] == "set" else cur + e["text"], encoding="utf-8")


def _events(run_dir, kind: str) -> list[dict]:
    out = []
    for line in (run_dir.root / "events.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            e = json.loads(line)
            if e.get("kind") == kind:
                out.append(e)
    return out


def _step(rd, adapter, base, optimizer, **kw):
    from cap_evolve import harness
    return harness.run_step(adapter, run_dir=rd, parent_dir=rd.candidate_dir("seed"),
                            optimizer=optimizer, instructions="improve val",
                            current_val=base,
                            gate_kwargs={"mode": "significant", "k_se": 1.0}, **kw)


def test_eval_errors_retry_the_same_candidate_without_using_an_iteration(tmp_path):
    """#876: raises cost neither an iteration nor a new optimizer call; the same
    candidate is re-evaluated and then judged normally."""
    from cap_evolve.memory import RejectedMemory
    adapter = RaisingLiveAdapter(_adapter(), fail_times=2, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "single_error")
    iters_before = rd.spent.iterations
    rejected = RejectedMemory(tmp_path / "single_error" / "rejected.jsonl")
    calls = []

    def opt(workdir, instructions):
        calls.append(1)
        _good_edit(workdir, instructions)

    step = _step(rd, adapter, base, opt, rejected=rejected)

    assert len(calls) == 1                       # no extra optimizer call for the errors
    assert step["candidate_val"] is not None and step["accepted"] is True
    assert rd.spent.iterations == iters_before + 1  # only the real judgement counts
    assert [e["consecutive"] for e in _events(rd, "evaluate_error")] == [1, 2]
    assert not _events(rd, "step_indecisive")
    assert rd._consecutive_eval_errors == 0


def test_eval_error_step_does_not_count_an_iteration(tmp_path):
    from cap_evolve import harness
    rd, base = _fresh_run(tmp_path, _adapter(), "err_step")
    wd = tmp_path / "wd"
    wd.mkdir()
    before = rd.spent.iterations
    step = harness._eval_error_step(rd, cid="cand_x", parent_id="seed", workdir=wd,
                                    error="boom", current_val=base, optimizer_seconds=0.0,
                                    opt_cost_usd=0.0, opt_tokens=0, optimizer_error=None)
    assert step["decision"]["indecisive"] is True
    assert rd.spent.iterations == before


def test_n_consecutive_live_errors_abort_loudly_as_an_infra_failure(tmp_path):
    """A truly broken adapter/environment must not look like N rejected candidates."""
    from cap_evolve import harness
    adapter = RaisingLiveAdapter(_adapter(), fail_times=99, skip=2)  # never recovers
    rd, base = _fresh_run(tmp_path, adapter, "always_broken")
    iters = rd.spent.iterations

    with pytest.raises(RuntimeError, match="consecutive candidate evaluations raised"):
        _step(rd, adapter, base, _good_edit)
    assert rd.spent.iterations == iters
    assert adapter.calls - 2 == harness._MAX_CONSECUTIVE_EVAL_ERRORS


def test_a_success_after_failures_resets_the_streak(tmp_path):
    inner = _adapter()
    adapter = RaisingLiveAdapter(inner, fail_times=1, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "resets")

    _step(rd, adapter, base, _good_edit)  # fails once, retried, succeeds -> 0
    assert rd._consecutive_eval_errors == 0
