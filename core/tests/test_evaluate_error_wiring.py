"""Wiring proofs for #286: an exception from evaluate_candidate (e.g. an adapter's
live()/rollout setup raising) must cost one candidate, not abort the run — the
same discipline ``run_step`` already applies to the optimizer call beside it.

* a single evaluate_candidate raise is retried on the same candidate (#876); a
  candidate that keeps raising is an INDECISIVE step (parent unchanged, stall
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


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    from cap_evolve import harness
    monkeypatch.setattr(harness, "_EVAL_RETRY_BACKOFF_S", 0.0)


def test_a_transient_eval_error_retries_the_same_candidate_without_using_an_iteration(tmp_path):
    """#876: one raise costs neither an iteration nor a new optimizer call; the same
    candidate is re-evaluated and then judged normally."""
    adapter = RaisingLiveAdapter(_adapter(), fail_times=1, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "single_error")
    iters_before = rd.spent.iterations
    calls = []

    def opt(workdir, instructions):
        calls.append(1)
        _good_edit(workdir, instructions)

    step = _step(rd, adapter, base, opt)

    assert len(calls) == 1                       # no extra optimizer call for the error
    assert step["candidate_val"] is not None and step["accepted"] is True
    assert rd.spent.iterations == iters_before + 1  # only the real judgement counts
    assert [e["consecutive"] for e in _events(rd, "evaluate_error")] == [1]
    assert not _events(rd, "step_indecisive")
    assert rd._consecutive_eval_errors == 0


def test_a_candidate_that_keeps_failing_is_an_indecisive_step_and_the_run_continues(tmp_path):
    """A deterministic per-candidate failure costs that candidate, not the run (#286)."""
    from cap_evolve import harness
    from cap_evolve.memory import RejectedMemory
    attempts = 1 + harness._EVAL_RETRIES_PER_CANDIDATE
    adapter = RaisingLiveAdapter(_adapter(), fail_times=attempts, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "bad_cand")
    rejected = RejectedMemory(tmp_path / "bad_cand" / "rejected.jsonl")
    best_before, stall_before, iters = rd.best_id, rd.spent.stall, rd.spent.iterations

    step = _step(rd, adapter, base, _good_edit, rejected=rejected)

    assert step["candidate_val"] is None and step["accepted"] is False
    assert step["decision"]["indecisive"] is True
    assert "blew up" in step["eval_error"]
    assert rd.best_id == best_before
    assert rd.spent.stall == stall_before          # not evidence the optimizer ran out of ideas
    assert rd.spent.iterations == iters            # no iteration charged
    assert not rejected.path.exists() or rejected.path.read_text(encoding="utf-8").strip() == ""
    assert len(_events(rd, "step_indecisive")) == 1
    assert len(_events(rd, "evaluate_error")) == attempts

    step2 = _step(rd, adapter, base, _good_edit)   # the next (new) candidate is fine
    assert step2["candidate_val"] is not None and step2["accepted"] is True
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


def test_budget_exhausted_is_an_indecisive_unfunded_step(tmp_path, monkeypatch):
    from cap_evolve import harness
    from cap_evolve.rundir import BudgetExhausted
    rd, base = _fresh_run(tmp_path, _adapter(), "budget")
    iters, stall = rd.spent.iterations, rd.spent.stall

    def boom(*a, **k):
        raise BudgetExhausted("does not fit")

    monkeypatch.setattr(harness, "evaluate_candidate", boom)
    step = _step(rd, _adapter(), base, _good_edit)
    assert step["budget_unfunded"] is True and step["decision"]["indecisive"] is True
    assert rd.spent.iterations == iters and rd.spent.stall == stall
    assert len(_events(rd, "step_indecisive")) == 1


def test_p2_evaluation_is_not_retried(tmp_path, monkeypatch):
    """_p2_evaluate opens a new round on every call, so a retry could leave duplicate rollouts
    and charge the budget twice: a raise there is an indecisive step straight away."""
    from cap_evolve import harness
    rd, base = _fresh_run(tmp_path, _adapter(), "p2_err")
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("p2 blew up")

    monkeypatch.setattr(harness, "pop_p2", lambda gate_kwargs, run_dir: object())
    monkeypatch.setattr(harness, "_p2_evaluate", boom)
    iters = rd.spent.iterations
    step = _step(rd, _adapter(), base, _good_edit)
    assert len(calls) == 1
    assert step["decision"]["indecisive"] is True and "p2 blew up" in step["eval_error"]
    assert rd.spent.iterations == iters


def test_n_candidates_in_a_row_that_fail_abort_loudly_as_an_infra_failure(tmp_path):
    """A truly broken adapter/environment must not look like N rejected candidates."""
    from cap_evolve import harness
    adapter = RaisingLiveAdapter(_adapter(), fail_times=99, skip=2)  # never recovers
    rd, base = _fresh_run(tmp_path, adapter, "always_broken")
    iters = rd.spent.iterations
    n = harness._MAX_CONSECUTIVE_EVAL_ERRORS

    for _ in range(n - 1):
        assert _step(rd, adapter, base, _good_edit)["decision"]["indecisive"] is True
    with pytest.raises(RuntimeError, match="consecutive candidate evaluations raised"):
        _step(rd, adapter, base, _good_edit)
    assert rd.spent.iterations == iters
    assert adapter.calls - 2 == n * (1 + harness._EVAL_RETRIES_PER_CANDIDATE)


def test_a_success_after_failures_resets_the_streak(tmp_path):
    attempts = 2
    adapter = RaisingLiveAdapter(_adapter(), fail_times=attempts, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "resets")
    opt_calls = []

    def opt(workdir, instructions):
        opt_calls.append(1)
        _good_edit(workdir, instructions)

    _step(rd, adapter, base, opt)  # gives up -> streak 1
    assert rd._consecutive_eval_errors == 1
    _step(rd, adapter, base, opt)  # succeeds -> 0
    assert rd._consecutive_eval_errors == 0
    assert len(opt_calls) == 2     # one optimizer call per candidate, none for retries


def test_the_next_candidate_after_a_gave_up_one_gets_a_new_id(tmp_path):
    """A gave-up step charges no iteration, but its id must not be reused (#1033 review)."""
    from cap_evolve import harness
    attempts = 1 + harness._EVAL_RETRIES_PER_CANDIDATE
    adapter = RaisingLiveAdapter(_adapter(), fail_times=attempts, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "ids")

    s1 = _step(rd, adapter, base, _good_edit)
    marker = rd.candidate_dir(s1["candidate_id"]) / "marker.txt"
    marker.write_text("forensics", encoding="utf-8")
    s2 = _step(rd, adapter, base, _good_edit)

    assert s1["candidate_val"] is None and s2["candidate_val"] is not None
    assert s1["candidate_id"] != s2["candidate_id"]
    assert marker.read_text(encoding="utf-8") == "forensics"   # not overwritten
    recs = [json.loads(l) for l in (rd.root / "graph.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    ids = [r.get("id") or r.get("candidate_id") for r in recs]
    for cid in (s1["candidate_id"], s2["candidate_id"]):
        assert ids.count(cid) == 1
    stepped = [e.get("candidate") for e in _events(rd, "step")]
    assert sorted(stepped) == sorted([s1["candidate_id"], s2["candidate_id"]])
    assert len(stepped) == len(set(stepped))


def test_a_gave_up_candidate_does_not_shorten_the_hill_climb(tmp_path):
    from cap_evolve import harness
    attempts = 1 + harness._EVAL_RETRIES_PER_CANDIDATE
    adapter = RaisingLiveAdapter(_adapter(), fail_times=attempts, skip=2)
    rd, base = _fresh_run(tmp_path, adapter, "loop")
    out = harness.hill_climb_loop(adapter, run_dir=rd, optimizer=_good_edit, current_val=base,
                                  max_iterations=3)
    scored = [s for s in out["steps"] if s.get("candidate_val") is not None]
    assert len(out["steps"]) == 4 and len(scored) == 3
    assert len({s["candidate_id"] for s in out["steps"]}) == 4


# ---- #1078 r1: a failed optimizer call that already edited keeps the edit; the last call is charged ----

def _fail_after_good_edit(workdir, instructions):
    _good_edit(workdir, instructions)
    raise RuntimeError("optimizer failed (1): hit --max-budget-usd")


def test_an_edit_made_before_the_optimizer_failed_is_kept_and_gated(tmp_path):
    from cap_evolve import harness
    adapter = _adapter()
    rd, base = _fresh_run(tmp_path, adapter, "edit_kept")
    for _ in range(harness._MAX_CONSECUTIVE_OPTIMIZER_ERRORS):   # never raises OptimizerBroken
        out = _step(rd, adapter, base, _fail_after_good_edit)
        assert out["candidate_val"] is not None
    rd2, base2 = _fresh_run(tmp_path, adapter, "edit_kept_one")
    one = _step(rd2, adapter, base2, _fail_after_good_edit)
    assert one["candidate_val"] is not None and one["decision"]["accept"]


def test_failed_optimizer_calls_with_no_edit_charge_every_call_and_stop(tmp_path):
    from cap_evolve import harness
    adapter = _adapter()
    rd, base = _fresh_run(tmp_path, adapter, "charged")

    def boom(workdir, instructions):
        e = RuntimeError("optimizer failed (1): nothing")
        e.cost = {"cost_usd": 0.25}
        raise e

    before = rd.spent.optimizer_usd
    n = harness._MAX_CONSECUTIVE_OPTIMIZER_ERRORS
    for _ in range(n - 1):
        _step(rd, adapter, base, boom)
    with pytest.raises(harness.OptimizerBroken):
        _step(rd, adapter, base, boom)
    assert rd.spent.optimizer_usd == pytest.approx(before + 0.25 * n)


def test_gepa_failed_optimizer_call_keeps_edit_and_does_not_count_an_iteration(tmp_path):
    from cap_evolve import gepa, harness
    adapter = _adapter()
    rd, base = _fresh_run(tmp_path, adapter, "gepa_fail")

    def boom(workdir, instructions):
        raise RuntimeError("optimizer failed (1): nothing")

    iters = rd.spent.iterations
    with pytest.raises(harness.OptimizerBroken):
        gepa.gepa_loop(adapter, run_dir=rd, optimizer=boom, seed_val=base, max_iterations=5,
                       minibatch_size=2)
    assert rd.spent.iterations == iters

    rd2, base2 = _fresh_run(tmp_path, adapter, "gepa_edit")
    calls = []

    def edit_then_fail(workdir, instructions):
        calls.append(1)
        _good_edit(workdir, instructions)
        raise RuntimeError("optimizer failed (1): hit --max-budget-usd")

    gepa.gepa_loop(adapter, run_dir=rd2, optimizer=edit_then_fail, seed_val=base2,
                   max_iterations=harness._MAX_CONSECUTIVE_OPTIMIZER_ERRORS + 1, minibatch_size=2)
    assert len(calls) > harness._MAX_CONSECUTIVE_OPTIMIZER_ERRORS - 1   # no OptimizerBroken raised


# ---- #1078 r4: a run too short to reach the streak must not finalize on the seed ----

@pytest.mark.parametrize("max_it", [1, 2])
def test_a_short_run_whose_every_optimizer_call_failed_stops_before_finalize(tmp_path, max_it):
    from cap_evolve import harness
    adapter = _adapter()
    rd, base = _fresh_run(tmp_path, adapter, f"short{max_it}")

    def boom(workdir, instructions):
        raise RuntimeError("optimizer failed (1): auth expired")

    with pytest.raises(harness.OptimizerBroken):
        harness.hill_climb_loop(adapter, run_dir=rd, optimizer=boom, current_val=base, max_iterations=max_it)


def test_a_short_skillopt_run_whose_every_optimizer_call_failed_stops_before_finalize(tmp_path):
    # #1078 r5 (both reviewers): the skillopt call site of raise_if_optimizer_never_ran
    from cap_evolve import harness, skillopt
    adapter = _adapter()
    rd, base = _fresh_run(tmp_path, adapter, "skillopt_short")

    def boom(workdir, instructions):
        raise RuntimeError("optimizer failed (1): auth expired")

    with pytest.raises(harness.OptimizerBroken):
        skillopt.skillopt_loop(adapter, run_dir=rd, optimizer=boom, current_val=base, epochs=1, batch_size=100)
