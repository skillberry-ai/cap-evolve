"""Executable pipeline logic shared by the phase/algorithm skills.

The skills are the user-facing, self-describing layer; the *mechanics* they all
need — make splits once, evaluate a candidate with multi-trial honesty, run one
propose→gate step, finalize on the sealed test set — live here so they aren't
re-derived (and subtly broken) per skill. Every honesty-critical operation routes
through ``splits``/``stats``/``gate``/``rundir``.

An "optimizer" is any callable ``(workdir: Path, instructions: str) -> None`` that
edits files in ``workdir`` in place (prior agent-optimization work's model). ``optimizer_from_command``
builds one from a skill's ``run.py`` so external agents plug in the same way.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import convergence as convergence_mod
from . import footprint as footprint_mod
from . import gate as gate_mod
from . import graph as graph_mod
from . import integrity
from . import stats
from .cache import hash_candidate_dir
from .memory import MemorySkill
from . import eval_index
from . import feedback_digest
from .loop import SplitResult, aggregate_scores, has_valid_trials, pool_split_results
from . import coverage as coverage_mod
from . import gatecfg
from . import optimizer_config
from .rundir import BudgetExhausted, RunDir, _atomic_write
from .splits import Splits, TestSealError, make_pooled_partition, make_splits
from .trials import candidate_scope, run_trials_pool
from .types import NON_CAPABILITY_DIRS, Rollout, Score, Task

# How many rollouts may be generated concurrently when a caller does not say.
# 1 = fully serial, byte-identical to a single-threaded run; parallelism is strictly
# opt-in (every published benchmark number was measured serially).
#
# ponytail: a module global instead of a `workers` parameter threaded through
# hill_climb_loop / skillopt_loop / run_step / gepa_loop. It is set once at process
# start from the algorithm wrapper's --workers flag and read by evaluate_candidate /
# gepa._eval_minibatch, so the three algorithms get parallelism without four layers
# of pass-through plumbing (skillopt.py isn't even ours to edit). Add the explicit
# parameter if two evaluations in ONE process ever need different worker counts.
DEFAULT_WORKERS = 1

#: cap_evolve's own debug/verbose logging (#589: no such flag existed anywhere in
#: core). ``cap_evolve/__init__.py`` wires this logger's level to
#: ``CAPEVOLVE_LOG_LEVEL`` (default: off — Python's usual WARNING-only default),
#: so setting ``CAPEVOLVE_LOG_LEVEL=DEBUG`` (or ``cap-evolve run --log-level DEBUG``)
#: surfaces the per-task/per-trial ``logger.debug`` calls below without changing
#: anything for a caller who never asked for them.
logger = logging.getLogger(__name__)

#: Default minimum seconds between ``eval_progress`` heartbeats during a long eval
#: (#589) — matches the issue's "every 30-60s is enough". Read fresh (like
#: ``CAPEVOLVE_WORKERS`` in ``_resolve_workers`` below) rather than cached at import
#: time, so ``CAPEVOLVE_EVAL_PROGRESS_INTERVAL`` (tests set it to 0 for one event per
#: rollout) always reflects the current environment.
DEFAULT_EVAL_PROGRESS_INTERVAL = 30.0


def _progress_interval() -> float:
    try:
        return float(os.environ.get("CAPEVOLVE_EVAL_PROGRESS_INTERVAL", DEFAULT_EVAL_PROGRESS_INTERVAL))
    except (TypeError, ValueError):
        return DEFAULT_EVAL_PROGRESS_INTERVAL


def _progress_emitter(run_dir: RunDir, *, split: str, tag: str, total: int,
                      per_task_trials: dict) -> Callable[[], None]:
    """Build a callback that logs a throttled ``eval_progress`` event as rollouts are
    generated, so a long eval (minutes to hours) leaves a heartbeat in events.jsonl
    instead of going dark between ``eval_start`` and ``evaluate``/``eval_abandoned``
    (#589). Cheap on the hot path: bumps an in-memory counter every call and only
    writes an event every ``EVAL_PROGRESS_INTERVAL`` seconds (or on the final
    rollout). ``running_mean`` is included only once some task has a scored trial to
    average — it reads ``per_task_trials`` (mutated in place by ``_persist_trial`` as
    trials are scored) rather than fabricating a number before any score exists.
    """
    from .stats import mean
    state = {"done": 0, "last": 0.0}
    interval = _progress_interval()

    def bump() -> None:
        state["done"] += 1
        now = time.time()
        finished = state["done"] >= total
        if not finished and (now - state["last"]) < interval:
            return
        state["last"] = now
        rewards = [r for trials in per_task_trials.values() for r in trials]
        run_dir.log_event(
            "eval_progress", split=split, tag=tag,
            completed=state["done"], total=total,
            **({"running_mean": round(mean(rewards), 4)} if rewards else {}))

    return bump


def _resolve_workers(workers: int | None) -> int:
    """Effective concurrency: explicit argument, else ``CAPEVOLVE_WORKERS``, else the
    process default, min 1.

    The env var exists for hosts that have no ``--workers`` flag to pass — notably the
    phase scripts, which agent-optimize drives directly instead of going through an
    algorithm wrapper. Unset (the normal case) keeps ``DEFAULT_WORKERS = 1``, so every
    published number stays a serial measurement; a bad value is ignored rather than
    crashing an evaluation mid-run.
    """
    if workers is None:
        env = os.environ.get("CAPEVOLVE_WORKERS")
        if env:
            try:
                return max(1, int(env))
            except ValueError:
                pass
    return max(1, int(DEFAULT_WORKERS if workers is None else workers))

# An optimizer mutates ``workdir`` in place. It MAY return a dict reporting its own
# cost, e.g. ``{"cost_usd": 0.42, "tokens": 1234}`` (or ``None`` when unknown) so the
# loop can count optimizer spend against ``max_usd``. Older optimizers returning
# ``None`` keep working — cost simply stays unmeasured for them.
OptimizerFn = Callable[[Path, str], "dict | None"]


def _usersim(rollout) -> dict | None:
    u = (getattr(rollout, "metadata", None) or {}).get("usersim")
    return u if isinstance(u, dict) and os.environ.get("CAPEVOLVE_USERSIM_PRICING", "1") != "0" else None


def _usersim_usd(rollout) -> float | None:
    """List-price estimate of the user simulator's spend for one rollout, or ``None``.

    Adapters report it as ``metadata["usersim"] = {model, prompt_tokens, completion_tokens}``
    covering only user messages the provider did not cost (gateways return 0.0), so the
    estimate is added only when the adapter reports user tokens the provider left unpriced and the
    model has a price. Unpriced models return ``None`` (see ``_usersim_unpriced``), never 0.
    """
    from .pricing import token_cost
    u = _usersim(rollout)
    if not u:
        return None
    return token_cost(u.get("model"), int(u.get("prompt_tokens") or 0),
                      int(u.get("completion_tokens") or 0))


def _usersim_unpriced(rollout) -> bool:
    u = _usersim(rollout)
    return bool(u and (u.get("prompt_tokens") or u.get("completion_tokens")))


def _parse_optimizer_cost(stdout: str) -> dict | None:
    """Pull ``{"cost_usd","tokens"}`` from a ``run-optimizer`` stdout payload.

    ``run-optimizer`` prints a single JSON object whose ``cost`` field is
    ``{"total_cost_usd": <float|None>, "tokens": <int|None>}`` (only when invoked
    with ``--json`` against a CLI that emits structured output). We read the last
    JSON line that carries a ``cost`` block. Returns ``None`` when no cost is
    present so callers can leave optimizer spend unmeasured.
    """
    if not stdout or not stdout.strip():
        return None
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cost"), dict):
            c = obj["cost"]
            usd = c.get("total_cost_usd")
            tokens = c.get("tokens")
            if usd is None and tokens is None:
                return None
            out = {"cost_usd": float(usd or 0.0), "tokens": int(tokens or 0)}
            if usd is None:
                out["unpriced"] = True  # tokens but no dollar figure: $ caps cannot see this spend
            return out
    return None


# ---- splits ---------------------------------------------------------------

def ensure_splits(adapter, run_dir: RunDir, *, seed: int = 0, ratios=(0.5, 0.25, 0.25),
                  split_ids: dict | None = None) -> Splits:
    """Create the frozen split once (from ``adapter.tasks('all')``) or load it.

    ``split_ids`` (``{"train": [...], "val": [...], "test": [...]}``) sets the
    split explicitly — use it to pin a benchmark's official split, or to fit on
    the whole set (train==val==test==all ids; a deliberate no-holdout choice).
    Otherwise the ids from ``adapter.tasks('all')`` are partitioned by ``ratios``.
    """
    if run_dir.splits_path.exists():
        return run_dir.read_splits()
    if split_ids and ("feedback" in split_ids or "confirm" in split_ids):
        splits = _explicit_pool_splits(run_dir, split_ids, seed=seed)
    elif split_ids:
        splits = Splits(train=[str(t) for t in split_ids.get("train", [])],
                        val=[str(t) for t in split_ids.get("val", [])],
                        test=[str(t) for t in split_ids.get("test", [])], seed=seed)
        if set(splits.train) & set(splits.test) or set(splits.val) & set(splits.test):
            run_dir.log_event("splits_warning",
                              msg="test overlaps train/val (no-holdout fit) — the test "
                                  "number is NOT held out; report it as a fit metric")
    else:
        all_tasks = adapter.tasks("all")
        splits = make_splits([t.id for t in all_tasks], seed=seed, ratios=ratios)
    run_dir.write_splits(splits)
    run_dir.log_event("splits", train=len(splits.train), val=len(splits.val),
                      test=len(splits.test), seed=seed)
    return splits


def _explicit_pool_splits(run_dir: RunDir, split_ids: dict, *, seed: int) -> Splits:
    """A split file that names F and C itself (``feedback``/``confirm`` + ``test``).

    Only meaningful under ``split_mode: pooled``: in the legacy loop the proposer reads val, so C would
    be shown to it — refused rather than silently defeating the point of naming it."""
    if gatecfg.GateConfig.for_run(run_dir).split_mode != "pooled":
        raise ValueError("split_ids with feedback/confirm needs split_mode: pooled — in the legacy loop "
                         "the proposer reads val, so the confirm ids would be shown to it")
    if "train" in split_ids or "val" in split_ids:
        raise ValueError("split_ids: give either train/val or feedback/confirm, not both")
    fb = [str(t) for t in split_ids.get("feedback") or []]
    cf = [str(t) for t in split_ids.get("confirm") or []]
    te = [str(t) for t in split_ids.get("test") or []]
    if not fb or not cf:
        raise ValueError("split_ids: feedback and confirm must both be non-empty")
    for a, b, what in ((fb, cf, "feedback and confirm"), (fb, te, "feedback and test"),
                       (cf, te, "confirm and test")):
        if set(a) & set(b):
            raise ValueError(f"split_ids: {what} overlap")
    return Splits(train=fb, val=cf, test=te, seed=seed, explicit_pool=True)


def _seed_pass_rates(run_dir: RunDir) -> dict:
    """Per-task pass rate of the seed from a prior ``baseline.json`` ({} when there is none)."""
    try:
        base = run_dir.read_baseline()
    except (OSError, ValueError):
        return {}
    out: dict = {}
    for part in ("train", "val"):
        for pt in ((base.get(part) or {}).get("per_task") or []):
            if has_valid_trials(pt):
                out[str(pt.get("task_id"))] = float(pt.get("reward") or 0.0)
    return out


def ensure_pooled(run_dir: RunDir, *, confirm_fraction: float | None = None,
                  pass_rates: dict | None = None) -> Splits:
    """``split_mode: pooled``: partition pool = train + val into F and C ONCE; later calls only load.

    The partition is seeded by the run's frozen splits seed, stratified by the seed's pass rate when a
    baseline exists, persisted in ``splits.json`` and never re-drawn (a second call with a different
    fraction or rates returns the stored partition unchanged). The proposer sees F (split name
    ``feedback``); C (``confirm``) is touched only by confirmation. Test is untouched."""
    splits = run_dir.read_splits()
    if splits.pooled:
        return splits
    run_dir.seal()          # C ids, C rollouts, C ledger rows and the round state go outside the run tree
    cfg = gatecfg.GateConfig.for_run(run_dir)
    frac = cfg.confirm_fraction if confirm_fraction is None else float(confirm_fraction)
    pool = list(dict.fromkeys([*splits.train, *splits.val]))
    if splits.explicit_pool:
        fb, cf, rates = list(splits.train), list(splits.val), {}
        frac = len(cf) / len(pool)
    else:
        rates = pass_rates if pass_rates is not None else _seed_pass_rates(run_dir)
        fb, cf = make_pooled_partition(pool, seed=splits.seed, confirm_fraction=frac, pass_rates=rates)
    splits.pooled, splits.feedback, splits.confirm, splits.pool_seed = True, fb, cf, splits.seed
    run_dir.write_splits(splits)
    run_dir.log_event("pooled_split", n_pool=len(pool), n_feedback=len(fb), n_confirm=len(cf),
                      confirm_fraction=frac, stratified=bool(rates), seed=splits.seed,
                      explicit=splits.explicit_pool)
    return splits


def baseline_pooled(adapter, seed_dir: Path, *, run_dir: RunDir, n_trials: int = 4, ks=(1, 2),
                    workers: int | None = None) -> SplitResult:
    """Pooled-mode baseline: snapshot the seed as candidate ``seed``, score it on the feedback stratum F
    ONLY (``n_trials`` per task, ranking draws for the P2 evaluator), set best.

    C is never measured here: the concurrent control re-measures the incumbent on C at confirmation, and
    the proposer must never see a per-task C score of the seed."""
    seed_dir = Path(seed_dir)
    seed_dir.mkdir(parents=True, exist_ok=True)
    ensure_pooled(run_dir)
    run_dir.snapshot("seed", seed_dir)
    run_dir.set_best("seed")
    result = evaluate_candidate(adapter, run_dir.candidate_dir("seed"), run_dir=run_dir,
                                split="feedback", n_trials=n_trials, ks=ks, tag="seed", workers=workers)
    run_dir.write_record("baseline.json", {"val": result.to_dict(), "best_id": "seed", "split": "feedback"})
    run_dir.log_event("baseline", val=result.reward, stderr=result.stderr, n_scored=result.n_scored,
                      n_tasks=result.n_tasks, split="feedback")
    run_dir.update_spent(best_val=result.reward)
    return result


def _tasks_for(adapter, run_dir: RunDir, split: str) -> list[Task]:
    """Tasks for a split, filtered by the frozen split ids."""
    splits = run_dir.read_splits()
    ids = set(splits.ids(split))
    return [t for t in adapter.tasks("all") if t.id in ids]


@contextlib.contextmanager
def _live(adapter, candidate_dir: Path):
    """Enter the adapter's ``live()`` context, with a default for older adapters.

    New adapters (subclassing ``CapabilityAdapter``) get ``live`` for free. An
    adapter that predates the contract (a bare object defining only the abstract
    methods + ``apply``) won't have ``live``; we synthesize the same default here —
    call ``apply(candidate_dir)`` on enter, yield ``candidate_dir`` as ``ctx`` — so
    such adapters keep working without change. If it has neither, we just yield the
    dir (a pure-file adapter the runner reads directly).
    """
    live = getattr(adapter, "live", None)
    if callable(live):
        with live(candidate_dir) as ctx:
            yield ctx
        return
    apply = getattr(adapter, "apply", None)
    if callable(apply):
        apply(candidate_dir)
    yield candidate_dir


# ---- evaluation -----------------------------------------------------------

#: A rollout file is ``<task>__<tag>__t<k>.json``; every tag cap-evolve writes is this charset.
_ROLLOUT_TAG_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _aggregate_metrics(per_trial_metrics: list, reduced_reward: float) -> list:
    """Reduce per-trial metric catalogs into one display catalog for the reduced Score.

    Secondary metrics are averaged across the trials that report them; the primary
    metric's value is pinned to ``reduced_reward`` so it stays consistent with the
    gate scalar (and satisfies Score's primary-value==reward invariant). Metric
    identity is by ``name``; ``primary``/``direction`` come from the first trial that
    names the metric. Returns [] when no trial reported any metric.
    """
    from .stats import mean as _mean
    order: list[str] = []
    vals: dict[str, list[float]] = {}
    meta: dict[str, dict] = {}
    for cat in per_trial_metrics or []:
        for m in cat or []:
            name = m.get("name")
            if name is None:
                continue
            if name not in vals:
                order.append(name)
                vals[name] = []
                meta[name] = {"primary": bool(m.get("primary")), "direction": m.get("direction")}
            vals[name].append(float(m.get("value", 0.0)))
    out = []
    for name in order:
        value = reduced_reward if meta[name]["primary"] else _mean(vals[name])
        out.append({"name": name, "value": value,
                    "primary": meta[name]["primary"], "direction": meta[name]["direction"]})
    return out


#: ``Rollout.metadata["error_kind"]`` value an adapter sets when a trial errored because of the
#: CANDIDATE's own code (exception in a candidate tool, candidate-induced timeout). The framework
#: cannot infer this: ``trials.run_trials_pool`` turns any exception into an error rollout, which
#: may equally be infrastructure. Absent/anything else = exogenous = missing data.
CANDIDATE_ERROR_KIND = "candidate"
ERRORED_POLICIES = ("drop", "fail")
ERRORED_POLICY_ENV = "CAPEVOLVE_ERRORED_TRIAL_POLICY"


def resolve_errored_policy(explicit=None, run_dir=None, *, warn: bool = True) -> str:
    """explicit argument > env ``CAPEVOLVE_ERRORED_TRIAL_POLICY`` > the run's spec > ``drop``.

    The spec fallback matters in agent orchestration mode, where ``act.py`` / ``gate_check.py`` /
    ``evaluate/run.py`` run in shells that never inherited the env var ``cap-evolve run`` exported
    for baseline and the bookends; the run's own spec (``spec_for_run``) is the shared source.

    The env var is how ONE rule reaches every evaluation of a run: ``cap-evolve run`` and the
    algorithm scripts export it, so baseline/seed, resume, candidates, ``gate_check`` and the
    finalize bookend all read trials the same way (both sides of every pair).

    ``warn=False`` is for read-only viewers (the dashboard): a spec with a syntax error is
    then read without the ``spec_unreadable`` event and stderr warning (``spec_for_run``).
    """
    pol = explicit or os.environ.get(ERRORED_POLICY_ENV)
    if not pol and run_dir is not None:
        from .specfile import spec_for_run
        pol = (spec_for_run(run_dir, warn=warn) or {}).get("errored_trial_policy")
    pol = pol or "drop"
    if pol not in ERRORED_POLICIES:
        raise ValueError(f"errored_trial_policy must be one of {ERRORED_POLICIES}, got {pol!r}")
    return pol


def candidate_attributed_error(metadata) -> bool:
    """Did the adapter attribute this trial's error to the candidate (see ``CANDIDATE_ERROR_KIND``)?"""
    return isinstance(metadata, dict) and metadata.get("error_kind") == CANDIDATE_ERROR_KIND


BUDGET_RESERVE_ENV = "CAPEVOLVE_BUDGET_RESERVE"
#: Cost margin applied to the running mean cost per rollout when reserving against ``max_usd``.
_USD_RESERVE_MARGIN = 1.3


def resolve_budget_reserve(explicit=None, run_dir=None) -> bool:
    """explicit argument > env ``CAPEVOLVE_BUDGET_RESERVE`` > the run's spec ``budget_reserve`` > off.

    Off keeps today's behaviour (the budget is read at iteration boundaries and charged after the
    rollouts ran). On, every ``evaluate_candidate`` reserves its rollouts first and raises
    ``BudgetExhausted`` before dispatching any, so the run never exceeds ``max_metric_calls``."""
    if explicit is not None:
        return bool(explicit)
    env = os.environ.get(BUDGET_RESERVE_ENV)
    if env is not None and env != "":
        return env.strip().lower() in ("1", "true", "yes", "on")
    if run_dir is not None:
        from .specfile import spec_for_run
        # _truthy, not bool(): `budget_reserve: "no"` / "off" (a string) must be off
        from .gatecfg import _truthy
        return _truthy((spec_for_run(run_dir) or {}).get("budget_reserve"))
    return False


def _estimate_usd(run_dir: RunDir, n_rollouts: int) -> float:
    """Conservative runner-cost estimate: running mean cost per rollout x n x 1.3 (0.0 until known)."""
    sp = run_dir.spent
    if not sp.metric_calls or not sp.usd:
        return 0.0
    return sp.usd / sp.metric_calls * n_rollouts * _USD_RESERVE_MARGIN


def evaluate_candidate(
    adapter,
    candidate_dir: Path,
    *,
    run_dir: RunDir,
    split: str,
    n_trials: int = 1,
    ks=(1, 2),
    tag: str = "cand",
    base_seed: int | None = None,
    workers: int | None = None,
    ids: list | None = None,
    trial_offset: int = 0,
    fixed_seeds: bool = False,
    errored_policy: str | None = None,
    budget_reserve: bool | None = None,
    _finalize: bool = False,
) -> SplitResult:
    """``_evaluate_candidate`` behind an optional budget reservation (``budget_reserve``, see
    ``resolve_budget_reserve``). The test split is never reserved: finalize must always be able to score.

    ``split="test"`` is refused unless ``_finalize=True`` (#361): the held-out set may only be
    observed through ``finalize``, which is the one caller that passes it. Scoring test any other
    way leaves rollouts on disk without burning the seal, and that orphaned state then makes
    ``rundir.begin_test_attempt`` refuse the run's real finalize (it cannot tell "test was scored
    out of band" from "a finalize died after scoring but before committing").

    Raises ``rundir.BudgetExhausted`` BEFORE any rollout when the reservation does not fit; a failed
    evaluation refunds it; a successful one converts it into spend atomically."""
    kw = dict(run_dir=run_dir, split=split, n_trials=n_trials, ks=ks, tag=tag, base_seed=base_seed,
              workers=workers, ids=ids, trial_offset=trial_offset, fixed_seeds=fixed_seeds,
              errored_policy=errored_policy, _finalize=_finalize)
    if split == "test" or not resolve_budget_reserve(budget_reserve, run_dir):
        return _evaluate_candidate(adapter, candidate_dir, **kw)
    tasks = _tasks_for(adapter, run_dir, split)
    if ids is not None:
        want = {str(i) for i in ids}
        tasks = [t for t in tasks if t.id in want]
    n_roll = len(tasks) * max(1, int(n_trials))
    token = run_dir.reserve_metric_calls(n_roll, label=f"{split}/{tag}",
                                         est_usd=_estimate_usd(run_dir, n_roll))
    probe: dict = {}
    try:
        return _evaluate_candidate(adapter, candidate_dir, _reservation=token, _probe=probe, **kw)
    except BaseException:
        if probe.get("ran"):
            # The rollouts were dispatched and cost real money before the failure (e.g. in scoring):
            # charge them. Refunding would let the run exceed max_metric_calls by re-paying for them.
            run_dir.update_spent(metric_calls=n_roll, release=token)
        raise
    finally:
        run_dir.release_metric_calls(token)     # no-op once update_spent converted it


def _evaluate_candidate(
    adapter,
    candidate_dir: Path,
    *,
    run_dir: RunDir,
    split: str,
    n_trials: int = 1,
    ks=(1, 2),
    tag: str = "cand",
    base_seed: int | None = None,
    workers: int | None = None,
    ids: list | None = None,
    trial_offset: int = 0,
    fixed_seeds: bool = False,
    errored_policy: str | None = None,
    _reservation: str | None = None,
    _probe: dict | None = None,
    _finalize: bool = False,
) -> SplitResult:
    """Run + score a candidate on a split with multi-trial honesty.

    ``errored_policy`` (``drop`` = default, today's behaviour | ``fail``): what an errored trial
    is. ``drop`` treats every errored trial as missing data. ``fail`` counts a trial whose error
    the adapter attributed to the CANDIDATE (``Rollout.metadata["error_kind"] == "candidate"``;
    see ``candidate_attributed_error``) as reward 0.0, a measured failure; every other error
    stays missing, so exogenous infra errors remain retryable.

    Writes per-rollout JSON under the run dir, returns the aggregate SplitResult.

    Per-trial seeds (W1): trial ``k`` is run with ``seed = base_seed + k`` so distinct
    trials are independent draws (real variance ⇒ honest pass^k + significance gate).
    ``base_seed`` defaults to the frozen splits seed; the runner is responsible for
    forwarding ``seed`` to any stochastic component (see the adapter contract).

    Seal-on-success (W1): scoring the **test** split *reserves* the seal up front
    (raising on reuse) but only *commits* (burns) it once the test SplitResult has
    been computed and written — a crash mid-scoring leaves the seal unused so a
    retry can still score test exactly once. That is ``finalize``'s job.

    ``workers`` > 1 generates the split's rollouts through a thread pool
    (``trials.run_trials_pool``) instead of one at a time; SCORING and persistence
    stay serial and in task order, so pass^k, SE and the gate see the exact numbers a
    serial run produces. Defaults to ``DEFAULT_WORKERS`` (1). Only ``run_target`` runs
    on a worker thread: an adapter whose ``run_target`` is not thread-safe (shared
    scratch dir, one live container, a module-global client) must keep ``workers=1``.

    ``ids`` (default ``None`` = the whole split) restricts the evaluation to a SUBSET
    of the split's frozen ids — the cheap-screen path used by ``agent-optimize``'s
    subset triage (``cap_evolve.subsample``). It changes nothing else: the same
    ``<task>__<tag>__t<k>.json`` files, the same aggregation, the same spend
    accounting over the tasks that actually ran. Two rules the CALLER owns:
    a subset result is a TRIAGE signal and may never be fed to the acceptance gate
    (its ``n_tasks`` is the subset, so its ``coverage`` looks like 1.0), and it must
    use its own ``tag`` so a later full-split eval's rollouts are not mixed with it.
    ``ids`` never widens a split: an id outside the frozen split is ignored.

    ``fixed_seeds`` (default False = legacy) makes the seed of trial ``k`` exactly
    ``base_seed + trial_offset + k``, ignoring the evidence ledger's next free index. A comparison
    that must be PAIRED (candidate vs incumbent confirmation, the four arms of a merge
    verification) passes the same ``trial_offset`` and ``fixed_seeds=True`` to every arm, so the arms
    see identical seeds whatever each one's ledger history is.

    ``trial_offset`` (default 0 = legacy) makes this a TOP-UP: trial ``k`` is written as
    ``t{trial_offset + k}`` and seeded ``base_seed + trial_offset + k``, so extra trials on an
    existing tag add rollouts with fresh seeds instead of replacing ``t0..`` or repeating them.
    """
    workers = _resolve_workers(workers)
    errored_policy = resolve_errored_policy(errored_policy, run_dir)
    attribute = gatecfg.GateConfig.for_run(run_dir).fault_attribution
    n_reclassified = 0      # candidate-attributed errors counted as 0.0 (policy=fail)
    if split == "test":
        # The guard sits where the seal is reserved, so no route (public or private) scores test
        # outside finalize (#361).
        if not _finalize:
            raise TestSealError(
                "evaluate_candidate(split='test') may only be called by finalize: the held-out set "
                "must be observed through finalize's sealed path, never read out of band. Call "
                "harness.finalize(...) instead.")
        run_dir.reserve_test()  # raises TestSealError on reuse; does NOT burn the seal yet

    if base_seed is None:
        # Default the per-trial base to the run's frozen splits seed so the whole
        # run is reproducible from one number.
        try:
            base_seed = int(run_dir.read_splits().seed)
        except Exception:  # noqa: BLE001
            base_seed = 0

    # Seeds must not replay what the ledger already holds for identical bytes (a new tag of the
    # same capability is MORE independent trials, not a copy of the old draws). Re-evaluating an
    # existing tag at offset 0 still replaces t0.. with the same seeds, as before.
    seed_off = trial_offset
    if split != "test" and not fixed_seeds and eval_index.enabled() and (
            trial_offset or not list((run_dir.rollout_dir(split)).glob(f"*__{tag}__t*.json"))):
        seed_off = max(trial_offset, eval_index.next_trial_idx(
            run_dir, eval_index.cap_hash(candidate_dir), split=split))

    tasks = _tasks_for(adapter, run_dir, split)
    if ids is not None:
        want = {str(i) for i in ids}
        tasks = [t for t in tasks if t.id in want]
    out_dir = run_dir.rollout_dir(split)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Trials are written as ``<task>__<tag>__t{k}.json`` for ``k in range(n_trials)``, so
    # re-evaluating a tag that already has rollouts REPLACES ``t0..t9`` — it does not append
    # ``t10..t19``. Re-evaluation is legitimate (``--resume`` reads its champion's val score
    # back off disk), so this warns rather than refuses. What it must not be is silent: on run
    # 33046360451 the agent, told by ``round.py`` to "re-run with more trials" after an
    # inconclusive verdict, re-measured control ``ctl_null_i1`` under its own tag and replaced a
    # 0.4967 replicate with 0.5067 — spending 100 metric calls to swap a data point rather than
    # add one, and WIDENING the round's replicate spread. In the event stream that is
    # indistinguishable from progress. ``prior_reward`` is recorded because once the files are
    # overwritten the destroyed reading exists nowhere else.
    prior = sorted(out_dir.glob(f"*__{tag}__t*.json"))
    if prior and not trial_offset:
        prior_reward = None
        try:
            prior_reward = split_result_from_rollouts(run_dir, tag, split).reward
        except Exception:  # noqa: BLE001 — a torn/partial rollout must not block the eval
            pass
        run_dir.log_event(
            "rollout_overwrite_warning", split=split, tag=tag,
            prior_trials=len({p.name.rsplit("__t", 1)[-1] for p in prior}),
            prior_rollouts=len(prior), prior_reward=prior_reward,
            why=("this tag already has rollouts and they are being REPLACED, not added to — "
                 "trials are always written t0..t{n_trials-1}. To accumulate evidence instead, "
                 "use a fresh tag, or ask for the higher trial count in ONE evaluation."),
        )

    from .stats import mean, stderr
    has_batch = hasattr(adapter, "run_batch")
    has_run_trials = hasattr(adapter, "run_trials")
    has_score_batch = hasattr(adapter, "score_batch")

    # collect per-task trial rewards (+ last rollout/score) across trials
    per_task_trials: dict[str, list[float]] = {t.id: [] for t in tasks}
    per_task_feedback: dict[str, list] = {t.id: [] for t in tasks}  # [(trial, reward, text)]
    per_task_metrics: dict[str, list] = {t.id: [] for t in tasks}  # per-trial metric catalogs
    per_task_errored: dict[str, bool] = {t.id: False for t in tasks}  # any trial an infra error?
    per_task_errored_trials: dict[str, int] = {t.id: 0 for t in tasks}  # how many trials errored
    # #676: per-task cost, for the dashboard's multi-objective Tasks view. Every rollout
    # already carries its own cost_usd (Rollout.cost_usd) — the run-level evaluate() cost
    # is just the sum of these over tasks/trials, so attributing it per task is free. Every
    # trial counts (even an errored one spent real money), unlike per_task_trials above
    # which only keeps valid rewards.
    per_task_cost: dict[str, list[float]] = {t.id: [] for t in tasks}
    task_by_id = {t.id: t for t in tasks}
    run_acc = {"cost": 0.0, "tokens": 0, "cost_source": {}, "usersim": 0.0}  # RUNNER spend, summed over rollouts
    t0 = time.time()
    # See #589: a heartbeat for the long silent stretch between ``eval_start`` and
    # ``evaluate``. Only the rollout-generation paths that see individual (task,
    # trial) completions in real time (the per-task workers>1 pool and the plain
    # serial loop, below) can call this — an adapter's ``run_batch``/``run_trials``
    # fast path returns its whole grid in one call, so it stays dark here exactly as
    # it always has (its own runner may print its own progress, e.g. tau2's run_batch).
    emit_progress = _progress_emitter(
        run_dir, split=split, tag=tag,
        total=len(tasks) * max(1, int(n_trials)), per_task_trials=per_task_trials)

    def _persist_trial(k: int, rollouts_for_k: dict) -> None:
        """Score + persist one trial's rollouts. The single source of truth for
        per-trial scoring/persistence/accumulation — called identically by the
        per-trial loop and the adapter.run_trials batch branch, so pass^k/SE and the
        on-disk t{k}.json files are byte-for-byte equivalent regardless of path.

        If the adapter exposes ``score_batch(tasks, rollouts) -> {task_id: Score}``,
        the whole trial is scored in ONE call (e.g. one Docker harness invocation for
        swebench) instead of one ``adapter.score()`` call per task. Any task id the
        batch omits falls back to a single ``adapter.score()`` call, so a partial
        implementation can never silently drop a score."""
        nonlocal n_reclassified
        if _probe is not None:
            _probe["ran"] = True        # this trial's rollouts have been generated (and paid for)
        filled = {
            tid: (rollouts_for_k.get(tid) or Rollout(task_id=tid, error="omitted from batch result"))
            for tid in task_by_id
        }
        if has_score_batch:
            sb = adapter.score_batch(list(task_by_id.values()), filled) or {}
            scores_by_id = sb if isinstance(sb, dict) else {t.id: s for t, s in zip(task_by_id.values(), sb)}
        else:
            scores_by_id = {}

        for tid, task in task_by_id.items():
            # A trial may have omitted this task (an error/timeout inside the runner) —
            # `filled` already turned that into a failed rollout above. Do NOT serially
            # re-run it here, which would add a slow tail to every batch evaluation.
            rollout = filled[tid]
            errored = bool(getattr(rollout, "error", None))
            # errored_policy=fail: a candidate-attributed error is a measured failure (0.0).
            cand_fail = (errored and errored_policy == "fail"
                         and candidate_attributed_error(getattr(rollout, "metadata", None)))
            if cand_fail:
                errored = False
                n_reclassified += 1
            if errored:
                per_task_errored[tid] = True
                per_task_errored_trials[tid] += 1
            run_acc["cost"] += float(getattr(rollout, "cost_usd", 0.0) or 0.0)
            _us = _usersim_usd(rollout)
            if _us is not None:
                run_acc["cost"] += _us
                run_acc["usersim"] += _us
            run_acc["tokens"] += int(getattr(rollout, "tokens", 0) or 0)
            per_task_cost[tid].append(float(getattr(rollout, "cost_usd", 0.0) or 0.0)
                                      + (_us or 0.0))
            # An adapter that cannot price its rollouts (e.g. an unmetered proxy
            # endpoint) tags this in metadata rather than silently reporting $0 as
            # "free" — count it so the eval record can say "unpriced", not "$0".
            _cs = (getattr(rollout, "metadata", None) or {}).get("cost_source")
            if _cs:
                run_acc["cost_source"][_cs] = run_acc["cost_source"].get(_cs, 0) + 1
            if _us is None and _usersim_unpriced(rollout):
                run_acc["cost_source"]["usersim_unpriced"] = (
                    run_acc["cost_source"].get("usersim_unpriced", 0) + 1)
            sc = scores_by_id.get(tid)
            if sc is None:  # not in has_score_batch mode, or the batch omitted this id
                sc = adapter.score(task, rollout)
            # A rollout can SUCCEED and still be unmeasurable. The target ran, spent
            # tokens and produced an artifact — and then SCORING failed: a grading
            # harness that crashed, a dataset it could not load, no report file. There
            # is no ``rollout.error`` in that case, so the check above sees nothing,
            # and the scorer's 0.0 gets averaged in as if the capability had been
            # measured and failed. Adapters flag it by setting ``raw["errored"]`` on the
            # Score; honour that here, exactly as ``_rescore_from_rollouts`` already
            # does on resume. Without this, benchmarks run 31161200250 published
            # `mean reward 0.000 → 0.000` with `conclusion: success` over 5 swebench
            # tasks whose patches were never graded at all — the run_evaluation harness
            # died with `Some instance IDs not found in dataset!` while $3.44 of
            # optimizer budget chased feedback that contained no signal.
            if not errored and not cand_fail and (getattr(sc, "raw", None) or {}).get("errored"):
                errored = True
                per_task_errored[tid] = True
                per_task_errored_trials[tid] += 1
            # An errored trial never ran the target, so its reward is not a
            # measurement — it is missing data. Averaging its 0.0 in would state
            # that the capability failed a task it was never given, which is how a
            # Docker Hub 429 storm became a val score of 0.000 and taught the
            # optimizer to "fix" content that was never at fault. Keep the rollout
            # file (written below) for forensics, but leave the number out.
            if not errored:
                per_task_trials[tid].append(0.0 if cand_fail else sc.reward)
                per_task_metrics[tid].append([] if cand_fail else sc.metrics)
            per_task_feedback[tid].append((trial_offset + k, None if errored else (0.0 if cand_fail else sc.reward),
                                           sc.feedback or ""))
            # #589: per-task/per-trial detail, opt-in via CAPEVOLVE_LOG_LEVEL=DEBUG
            # (see cap_evolve/__init__.py) — a no-op call when logging isn't enabled.
            logger.debug("split=%s tag=%s task=%s trial=%s reward=%s errored=%s",
                         split, tag, tid, k, getattr(sc, "reward", None), errored)
            (out_dir / f"{tid}__{tag}__t{trial_offset + k}.json").write_text(
                json.dumps({"input": task.input, "rollout": rollout.to_dict(),
                            "score": sc.to_dict()}, default=str),
                encoding="utf-8",
            )

    # ``live()`` makes the candidate the one the target uses for this evaluation and
    # yields the ``ctx`` the runner consumes (default ctx == candidate_dir). Using a
    # context manager (instead of a bare global ``apply``) means the live state is
    # scoped + torn down per evaluation, which is what lets independent candidates be
    # evaluated without clobbering a single shared global slot.
    #
    # The whole run+score body is wrapped in redirect_stdout(sys.stderr) because the
    # phase skills' stdout is a pure-JSON contract (`cap-evolve run` parses it), and
    # BOTH halves of this body print: runners emit progress (tau2's run_batch), and
    # scorers emit comparison chatter (SpreadsheetBench's vendored comparator prints
    # "Cell values in the specified range are identical." on every PASSING check, and
    # its LibreOffice recalc helper prints on every failure path). Guarding only the
    # rollout pool — as run_trials_pool does internally — left scoring free to corrupt
    # the payload, which killed a run right after a successful 11-minute baseline the
    # first time spreadsheetbench actually scored above zero. Wrapping here also makes
    # real stdout never the "current" redirect target inside the thread pool, which is
    # exactly the invariant run_trials_pool documents for its own thread-safety.
    # An evaluation is the longest silent stretch in a run: nothing else is logged
    # between here and the closing ``evaluate`` event, and a real split can take from
    # minutes (10 spreadsheetbench smoke tasks) to hours (639 test tasks, or swebench
    # with per-task containers). A reader — human or reducer — that only sees the event
    # log therefore cannot tell "scoring in progress" from "process died", and the
    # dashboard resolved that ambiguity by stamping ``failed`` on healthy live runs
    # (run 33492876620). This event says which split/tag is in flight and how much work
    # it is, so the state during the silence is recorded rather than guessed. It pairs
    # with the ``evaluate`` event below: an ``eval_start`` with no ``evaluate`` after it
    # is an evaluation that never returned.
    run_dir.log_event("eval_start", split=split, tag=tag, n_tasks=len(tasks),
                      n_trials=n_trials, workers=workers,
                      rollouts=len(tasks) * max(1, int(n_trials)),
                      **({"subset": True} if ids is not None else {}),
                      **({"fault_attribution": True} if attribute else {}))

    with contextlib.redirect_stdout(sys.stderr), _live(adapter, candidate_dir) as ctx, \
            (candidate_scope(candidate_dir, ctx if isinstance(ctx, (str, os.PathLike)) else None)
             if attribute else contextlib.nullcontext()):
        if has_run_trials:
            # Adapter-owned fast path: ask for ALL trials in one batch
            # ({task_id: [rollout_t0, rollout_t1, ...]}, trial-ordered), then run the
            # SAME per-trial persistence/scoring body for each k. Tolerate missing
            # trial entries (short/absent lists) as omitted rollouts.
            rollouts_by_task = adapter.run_trials(tasks, ctx, n_trials=n_trials, base_seed=base_seed + seed_off)
            rollouts_by_task = rollouts_by_task or {}
            for k in range(n_trials):
                rollouts_for_k: dict = {}
                for tid in task_by_id:
                    trials = rollouts_by_task.get(tid) or []
                    rollouts_for_k[tid] = (trials[k] if k < len(trials)
                                           else Rollout(task_id=tid, error="omitted"))
                _persist_trial(k, rollouts_for_k)
        else:
            for k in range(n_trials):
                seed = base_seed + seed_off + k
                if has_batch:
                    rb = adapter.run_batch(tasks, ctx, seed=seed)
                    # accept either {task_id: Rollout} or a list parallel to `tasks`
                    rollouts = rb if isinstance(rb, dict) else {t.id: r for t, r in zip(tasks, rb)}
                elif workers > 1:
                    # Framework-level parallelism for the common case: an adapter that
                    # implements only ``run_target`` (no run_trials/run_batch fast path)
                    # still gets the embarrassingly-parallel task grid run concurrently.
                    # Only GENERATION is pooled — the pool returns the whole trial's
                    # rollouts and ``_persist_trial`` then scores + persists them serially
                    # in task order, which is what keeps the numbers identical to serial
                    # and keeps ``adapter.score`` (often not thread-safe) single-threaded.
                    # A thread that raises comes back as an error Rollout for that task,
                    # so the honest denominator sees missing data, never a 0.0.
                    pooled = run_trials_pool(
                        lambda t, s: adapter.run_target(t, ctx, seed=s),
                        tasks, n_trials=1, base_seed=seed, max_workers=workers,
                        on_progress=emit_progress)
                    rollouts = {tid: (rs[0] if rs else None) for tid, rs in pooled.items()}
                else:
                    # Plain serial fast path — a for-loop (not a dict comprehension) so
                    # ``emit_progress`` sees each rollout as it actually finishes rather
                    # than only after the whole trial's tasks are already done (#589).
                    rollouts = {}
                    for t in tasks:
                        rollouts[t.id] = adapter.run_target(t, ctx, seed=seed)
                        emit_progress()
                _persist_trial(k, rollouts)

    eval_index.record(run_dir, candidate_dir, split, tag, [t.id for t in tasks],
                      range(trial_offset, trial_offset + n_trials), seed_base=seed_off,
                      subset=ids is not None)
    run_cost, run_tokens = run_acc["cost"], run_acc["tokens"]
    cost_source_counts = run_acc["cost_source"]

    scores: list[Score] = []
    for tid in task_by_id:
        tr = per_task_trials[tid]   # VALID (non-errored) trial rewards only
        # ``raw.errored`` carries the structured infra signal (rollout.error was set
        # on some trial) into the per-task record, so the focus builder can classify
        # uncontrollable failures without substring-matching feedback prose.
        # ``raw.valid_trials`` is what downstream honesty depends on: 0 means this
        # task produced no measurement at all and must be excluded from the split
        # mean and from paired deltas rather than counted as a 0.0.
        scores.append(Score(
            task_id=tid, reward=mean(tr), feedback=feedback_digest.join_trial_feedback(per_task_feedback[tid]),
            n=n_trials, stderr=stderr(tr), trial_rewards=tr,
            raw={"errored": per_task_errored[tid],
                 "errored_trials": per_task_errored_trials[tid],
                 "valid_trials": len(tr),
                 "n_trials": n_trials,
                 # mean cost_usd over this task's trials (#676); None, not 0.0, when no
                 # trial ran at all so a missing measurement never reads as free.
                 "cost_usd": (mean(per_task_cost[tid]) if per_task_cost[tid] else None)},
            metrics=_aggregate_metrics(per_task_metrics[tid], mean(tr)),
        ))

    elapsed = time.time() - t0
    run_dir.update_spent(metric_calls=len(tasks) * n_trials, usd=run_cost,
                         runner_tokens=run_tokens, runner_seconds=elapsed,
                         usersim_usd=run_acc["usersim"], release=_reservation)
    result = aggregate_scores(split, scores, ks=ks)
    result.cost_usd, result.tokens, result.seconds = run_cost, run_tokens, elapsed
    result.cost_source = cost_source_counts
    if errored_policy == "fail":
        n_dropped = sum(per_task_errored_trials.values())
        run_dir.log_event("errored_trial_policy", split=split, tag=tag, policy="fail",
                          reclassified_trials=n_reclassified, still_missing_trials=n_dropped)
        if n_reclassified == 0:
            run_dir.log_event(
                "gate_warning", mode="errored_trial_policy", context=f"split={split} tag={tag}",
                reason=("errored_trial_policy=fail reclassified 0 trials as candidate failures "
                        f"({n_dropped} errored trials stay missing). Either nothing errored, or the "
                        "adapter never sets Rollout.metadata['error_kind']='candidate', in which "
                        "case this policy is a no-op for this run."))
    run_dir.log_event("evaluate", split=split, tag=tag, reward=result.reward,
                      stderr=result.stderr, cost_usd=run_cost, tokens=run_tokens,
                      seconds=round(elapsed, 2),
                      # only on a parallel run, so a serial run's event record is unchanged
                      **({"workers": workers} if workers > 1 else {}),
                      # only on a SUBSET eval, so a full-split event record is unchanged.
                      # Present ⇒ this reward is a triage signal, not a gateable score.
                      **(({"n_subset": len(tasks), "subset": True}
                          if split == "confirm" or split in (getattr(run_dir, "sealed_splits", None) or ())
                          else {"subset_ids": [t.id for t in tasks], "subset": True})
                         if ids is not None else {}),
                      # Present only when some rollout tagged how solid its cost is
                      # (see adapter.Rollout.metadata["cost_source"]) — absent for
                      # adapters that never set it, so this never fabricates a claim.
                      **({"cost_source_counts": cost_source_counts} if cost_source_counts else {}))
    return result


def parse_tags(s) -> list[str]:
    """``"a, b"`` -> ``["a", "b"]`` (strip, drop empties). One parser for every ``--current``."""
    return [t.strip() for t in (s or "").split(",") if t.strip()]


def split_result_from_rollouts(run_dir: RunDir, tag, split: str = "val", ks=(1, 2),
                               errored_policy: str | None = None, min_trial: int = 0,
                               *, warn: bool = True) -> SplitResult:
    """Reconstruct a candidate's SplitResult from its persisted rollouts.

    Used to RESUME a run from the current best candidate (its val score is read
    back from disk) without re-scoring it.

    ``tag`` may be a SEQUENCE of tags, in which case their trials are POOLED per task into
    one estimate. That is how a round's null-control replicates become a better parent
    reference than any one of them: they are byte-identical copies of the same parent
    measured in the same round, so they are draws from the same distribution, and pooling
    two of them halves the parent side's per-task variance for free — the rollouts are
    already on disk (see ``round.py``'s ``control_replicates``). Pooling is not the same as
    averaging their means: it merges the underlying trials, so a task measured by only one
    replicate is not silently upweighted.

    ``warn=False``: the caller only reads (the dashboard), so reading the run's spec must not
    write a ``spec_unreadable`` event into the run (see ``resolve_errored_policy``).
    """
    import json as _json
    from .stats import mean, stderr
    errored_policy = resolve_errored_policy(errored_policy, run_dir, warn=warn)
    tags = [tag] if isinstance(tag, str) else [str(t) for t in tag]
    # A tag becomes part of a glob under the rollout dir: refuse one that is not a plain
    # rollout-file tag (no path separators, no glob metacharacters, no "..").
    for t in tags:
        if not _ROLLOUT_TAG_RE.fullmatch(t) or ".." in t:
            raise ValueError(f"not a rollout tag: {t!r}")
    vdir = run_dir.rollout_dir(split)
    by_task: dict[str, list[float]] = {}
    feedback: dict[str, list] = {}   # tid -> [(trial, reward, text)]
    raw: dict[str, dict] = {}
    metrics_by_task: dict[str, list] = {}
    cost_by_task: dict[str, list[float]] = {}  # #676: per-task cost, every trial counts
    if vdir.exists():
        for f, ftag in sorted((g, t) for t in tags for g in vdir.glob(f"*__{t}__t*.json")):
            if min_trial and int(f.stem.rsplit("__t", 1)[1]) < min_trial:
                continue   # not a fresh trial (see ``min_trial``)
            rec = _json.loads(f.read_text(encoding="utf-8"))
            sc = rec.get("score", {})
            tid = sc.get("task_id") or f.name.split("__")[0]
            trial_k = int(f.stem.rsplit("__t", 1)[1])
            # Pooled tags each number their trials from 0: name the tag so labels stay unique.
            # The FULL tag, as globbed: round tags hold "__" themselves (r000__<cid>__rung1_0),
            # so a split on "__" would give two rounds' tags the same label.
            trial_label = trial_k if len(tags) == 1 else f"{ftag} {trial_k}"
            cost_by_task.setdefault(tid, []).append(
                float((rec.get("rollout") or {}).get("cost_usd") or 0.0))
            # carry the structured infra flag + trial counts forward across resume.
            # Each rollout file is one trial, so count an errored trial here and tally
            # the total trials seen — letting _is_infra_ignore reconstruct the
            # majority-errored condition from disk.
            #
            # The authoritative per-trial signal is the persisted ``rollout.error``:
            # ``score.raw`` is whatever the ADAPTER returned for a single trial, and
            # adapters (harbor's included) legitimately leave it empty — the errored
            # flag is synthesised later during per-task aggregation. Reading only
            # ``score.raw`` therefore reconstructed every infra failure as a real
            # 0.0 on resume, silently re-introducing the bug this path exists to
            # carry across.
            errored = bool((rec.get("rollout") or {}).get("error")
                           or (sc.get("raw") or {}).get("errored"))
            cand_fail = (errored and errored_policy == "fail" and (rec.get("rollout") or {}).get("error")
                         and candidate_attributed_error((rec.get("rollout") or {}).get("metadata")))
            if cand_fail:
                errored = False
                sc = {**sc, "reward": 0.0, "metrics": []}
            r0 = raw.setdefault(tid, {})
            r0["n_trials"] = int(r0.get("n_trials", 0)) + 1
            by_task.setdefault(tid, [])
            feedback.setdefault(tid, []).append(
                (trial_label, None if errored else float(sc.get("reward", 0.0)), sc.get("feedback") or ""))
            if errored:
                r0["errored"] = True
                r0["errored_trials"] = int(r0.get("errored_trials", 0)) + 1
            else:
                # Valid trials only — mirrors evaluate_candidate so a resumed score
                # equals the score the run originally computed.
                by_task[tid].append(float(sc.get("reward", 0.0)))
                metrics_by_task.setdefault(tid, []).append(sc.get("metrics") or [])
    for tid, r0 in raw.items():
        r0["valid_trials"] = len(by_task.get(tid, []))
        r0["cost_usd"] = mean(cost_by_task[tid]) if cost_by_task.get(tid) else None
    scores = [Score(task_id=t, reward=mean(r), feedback=feedback_digest.join_trial_feedback(feedback.get(t, [])),
                    n=len(r), stderr=stderr(r), trial_rewards=r, raw=raw.get(t, {}),
                    metrics=_aggregate_metrics(metrics_by_task.get(t, []), mean(r)))
              for t, r in by_task.items()]
    return aggregate_scores(split, scores, ks=ks)


def candidate_cost_objective(run_dir: RunDir, tag, split: str = "val") -> tuple[float | None, float | None]:
    """Mean + SE of a candidate's per-task cost — the "cost" objective for round.py's
    native ``gate_mode: pareto``/``epsilon_constraint`` support (issue #684 items 1-2).

    Reuses the per-task ``cost_usd`` MEAN already attached to each ``Score.raw`` dict by
    #676's instrumentation (``split_result_from_rollouts``, above) — no new persisted field.
    The mean/SE across tasks is the SAME estimator ``aggregate_scores`` uses for reward
    (``stats.mean``/``stats.stderr`` over a per-task vector), applied to cost instead of
    reward. ``tag`` may be a sequence (pooled control replicates), same as
    ``split_result_from_rollouts``.

    Returns ``(None, None)`` when no task has a priced cost at all (e.g. an unmetered
    target) — the caller (``gate.ParetoObjectiveError``, via the pareto/epsilon_constraint
    gate) is where that turns into a refusal, not here.

    Only "cost" is derivable this way: unlike cost, neither "latency" nor "tokens" is
    persisted per task (only cost_usd is, per #676) — a declared objective/constraint of
    either name has no value this function can supply, which is the SAME "refuse, don't
    silently drop" rule ``gate._resolve_pareto_objectives``'s own fallback chain already
    applies to a run with no cost data at all.
    """
    from .stats import mean as _mean, stderr as _stderr
    result = split_result_from_rollouts(run_dir, tag, split)
    costs = [pt.get("raw", {}).get("cost_usd") for pt in (result.per_task or [])]
    costs = [c for c in costs if c is not None]
    if not costs:
        return None, None
    return _mean(costs), _stderr(costs)


# ---- baseline -------------------------------------------------------------

def _baseline_train(adapter, run_dir: RunDir, *, n_trials: int, ks=(1, 2), workers: int | None = None) -> tuple[SplitResult | None, str | None]:
    """Full-split TRAIN evaluation of the seed, run alongside baseline's val eval.

    Without this, the run's ONLY start-of-run measurement was val — every later
    train-side comparison (diagnose, the end-of-run bookend) had no seed number to
    compare against on train specifically. Symmetric with val: same tag ("seed"),
    same candidate, full split, no subset.

    Dedup: when train and val resolve to the IDENTICAL task-id set, a second full
    eval would spend the same rollouts twice measuring the same work — skip it and
    let callers read the val result for both. Returns ``(None, note)`` for that case
    and for an empty train split; ``(result, None)`` when a real eval ran.
    """
    splits = run_dir.read_splits()
    tr, va = set(splits.train), set(splits.val)
    if not tr:
        return None, "empty — no train ids in the frozen split"
    if tr == va:
        return None, "train ids identical to val — not re-evaluated; see baseline.val"
    result = evaluate_candidate(adapter, run_dir.candidate_dir("seed"), run_dir=run_dir,
                               split="train", n_trials=n_trials, ks=ks, tag="seed",
                               workers=workers)
    return result, None


def freeze_screening_economics(run_dir: RunDir, n_trials: int) -> dict:
    """Freeze ``screening_structurally_uneconomical`` (+ its arithmetic) into state.json, once.

    Issue #631. ``baseline`` calls this with the trial count the seed was scored at — the
    full-val trial count every later gate is paired against. Later callers (agent-optimize's
    round.py, on a run dir that predates this or came through ``reuse_baseline``) call it too
    and get the FROZEN answer back: never recomputed from a per-round ``--n-trials``, which
    the optimizer controls and could lower to make screening look uneconomical.
    """
    from .subsample import screening_economics

    eco = screening_economics(len(run_dir.read_splits().val), n_trials)
    flag = eco.pop("screening_structurally_uneconomical")
    stored, wrote = run_dir.freeze_state(screening_structurally_uneconomical=flag,
                                         screening_economics=eco)
    if wrote:
        run_dir.log_event("screening_economics", **stored)
    return {"screening_structurally_uneconomical": stored["screening_structurally_uneconomical"],
            **stored["screening_economics"]}


def baseline(adapter, seed_dir: Path, *, run_dir: RunDir, n_trials: int = 1, ks=(1, 2),
             workers: int | None = None) -> SplitResult:
    """Snapshot the seed capability as candidate ``seed``, score it on val AND train, set best.

    Establishes the starting point every algorithm compares against. Assumes
    ``ensure_splits`` has been called.

    An empty ``seed_dir`` (no files) is accepted — the directory is created if
    needed and snapshotted as an empty candidate. The optimizer will create the
    initial capability content from the failing trajectories.

    Returns the VAL result (the gate's reference number); the train result (or the
    reason it was skipped) is recorded in ``baseline.json`` and the event log via
    ``_baseline_train`` — see there for the train/val dedup rule.
    """
    seed_dir = Path(seed_dir)
    if not seed_dir.exists():
        # Accept an empty seed, but make it auditable: a typo'd capability_path would
        # otherwise silently become a brand-new empty dir and look like an empty seed.
        run_dir.log_event("seed_dir_created", path=str(seed_dir),
                          msg="seed capability dir did not exist — created empty (empty-seed start)")
        seed_dir.mkdir(parents=True, exist_ok=True)
    run_dir.snapshot("seed", seed_dir)
    run_dir.set_best("seed")
    result = evaluate_candidate(adapter, run_dir.candidate_dir("seed"), run_dir=run_dir,
                               split="val", n_trials=n_trials, ks=ks, tag="seed", workers=workers)
    train_result, train_note = _baseline_train(adapter, run_dir, n_trials=n_trials, ks=ks,
                                               workers=workers)
    baseline_payload = {"val": result.to_dict(), "best_id": "seed", "n_trials": n_trials}
    if train_result is not None:
        baseline_payload["train"] = train_result.to_dict()
    if train_note:
        baseline_payload["train_note"] = train_note
    run_dir.write_record("baseline.json", baseline_payload)
    run_dir.log_event("baseline", val=result.reward, stderr=result.stderr,
                      n_scored=result.n_scored, n_tasks=result.n_tasks,
                      **({"train": train_result.reward} if train_result is not None else {}),
                      **({"train_note": train_note} if train_note else {}))
    run_dir.update_spent(best_val=result.reward)
    freeze_screening_economics(run_dir, n_trials)
    # The baseline is the number every later delta is measured against, so a
    # partially-evaluated one poisons the whole run rather than a single iteration.
    # Nothing downstream can detect this after the fact — baseline.json looks like a
    # perfectly ordinary score — so say it loudly, here, once.
    if result.n_tasks and result.coverage < 1.0:
        run_dir.log_event(
            "baseline_incomplete",
            n_scored=result.n_scored, n_tasks=result.n_tasks,
            coverage=round(result.coverage, 4), val=result.reward,
            reason=("the baseline was measured on only part of the val split "
                    f"({result.n_scored}/{result.n_tasks} tasks produced a score) — "
                    "the remaining tasks failed with runner/infrastructure errors. "
                    "Every Δ in this run is measured against this partial number; "
                    "fix the runner and re-baseline before trusting the result."))
    return result


def _prior_seed_test(prior: Path) -> dict | None:
    """The seed's test SplitResult dict from a prior run's final.json, or None if it has none."""
    try:
        final = json.loads((prior / "final.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    seed_test = (final.get("seed") or {}).get("test")
    if not seed_test and final.get("baseline_id") == "seed":
        seed_test = final.get("test_baseline")
    return seed_test or None


def _reused_seed_test_path(run_dir: RunDir) -> Path:
    """Where ``reused_seed_test.json`` lives OUTSIDE the run tree, without sealing the whole run.

    An optimizer with filesystem access to the CI job's ``$WORK`` can read everywhere under it
    (#784), including an unsealed/paired run's ``private_dir`` (``<run>/private``). Sealing the
    whole run (via ``RunDir.seal()``) would move it out, but it ALSO moves every other
    ``private_dir`` user — the eval-surface manifest and the TAMPERED marker — breaking a later
    chained reuse's on-time seal carry (#762) and letting a stale TAMPERED marker outlive the run
    it was written for. So this computes the same default location ``seal()`` would use (a
    sibling of the project, keyed by this run's name) WITHOUT calling ``seal()`` — the run stays
    unsealed, and only this one record moves."""
    sd = run_dir.sealed_dir
    if sd is None:
        env = os.environ.get("CAPEVOLVE_SEALED_DIR")
        proj = run_dir.root.resolve().parent.parent
        sd = (Path(env).resolve() if env else proj.with_name(proj.name + ".sealed")) / run_dir.root.name
    return Path(sd) / "reused_seed_test.json"


def _logged_a_reused_baseline(run_dir: RunDir) -> bool:
    """True once THIS run's own events say ``reuse_baseline`` ran (logged unconditionally there)."""
    try:
        lines = Path(run_dir.events_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            if json.loads(line).get("kind") == "baseline_reused":
                return True
        except ValueError:   # a torn line from a crash mid-append (or a blank one)
            continue
    return False


def _eval_surface_was_recorded(run_dir: RunDir) -> bool:
    """True if this run ever logged ``eval_surface_recorded`` (at baseline, or carried from a
    reused one) -- i.e. a seal manifest is supposed to exist, even if it's missing now."""
    try:
        lines = Path(run_dir.events_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if ev.get("kind") == "eval_surface_recorded":
            return True
    return False


def guard_eval_surface_at_finalize(run_dir: RunDir) -> None:
    """#1087: refuse ``finalize`` when the project's eval surface (adapter/scorer/tasks) changed
    since the run's baseline-time seal -- the check agent-optimize's ``act.py guard_eval_surface``
    already does for itself, applied here so hill-climb/gepa/skillopt get it too, since every one
    of them calls this ``finalize`` directly instead of going through ``act.py``.

    Does nothing when no seal was ever recorded (a project with no eval surface, or no project at
    all) -- there is nothing to compare against. A manifest that existed and is now gone is treated
    as tamper, not as "nothing to check": removing the seal itself must not look like a clean run.

    Trust boundary (same as act.py's guard_eval_surface): deleting BOTH the manifest and the
    ``eval_surface_recorded`` event in ``events.jsonl`` leaves nothing for this check to notice --
    it is not a defense against someone who can edit the run dir's own event log, only against an
    optimizer/agent that edits the project's eval surface without touching the run dir.
    """
    if run_dir.sealed_dir is not None:
        # Finalize is the retry point for a private/ migration an earlier seal() could not finish
        # (ensure_pooled seals once per run, seal_split once per start): seal() is idempotent.
        run_dir.seal()
    marker = Path(run_dir.private_dir) / "eval_surface_tampered.json"
    if marker.is_file():   # --reuse-baseline found the eval surface changed since the earlier baseline
        try:
            m = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            m = {}
        m = m if isinstance(m, dict) else {}
        reason = m.get("reason") or "the eval surface changed since the reused baseline was scored"
        run_dir.log_event("tamper", verb="finalize", verdict="tamper", reason=reason,
                          modified=m.get("modified") or [], added=m.get("added") or [],
                          removed=m.get("removed") or [])
        raise integrity.EvalSurfaceTampered(f"finalize refused: {reason}")
    path = Path(run_dir.private_dir) / integrity.EVAL_SURFACE_MANIFEST
    if not path.is_file():
        if _eval_surface_was_recorded(run_dir):
            reason = "TAMPERED: the eval-surface seal recorded at this run's baseline was removed"
            if (run_dir.root / "private" / integrity.EVAL_SURFACE_MANIFEST).is_file():
                reason = ("the eval-surface seal could not be moved into the sealed dir (see the "
                          "private_dir_migration_incomplete event): fix the cause, then run finalize again")
            run_dir.log_event("tamper", verb="finalize", verdict="tamper", reason=reason)
            raise integrity.EvalSurfaceTampered(f"finalize refused: {reason}")
        return   # no seal was ever recorded for this run -- nothing to compare against
    try:
        man = integrity.read_manifest(path)
    except (OSError, ValueError):
        man = {}
    rep = integrity.verify_eval_surface(man if isinstance(man, dict) else {}, run_dir.eval_surface_project())
    if rep.ok:
        return
    run_dir.log_event("tamper", verb="finalize", verdict="tamper", reason=rep.reason,
                      modified=rep.modified, added=rep.added, removed=rep.removed)
    raise integrity.EvalSurfaceTampered(f"finalize refused: {rep.reason}")


def reused_seed_test(run_dir: RunDir) -> dict | None:
    """The seed's test result carried over by ``reuse_baseline``, if the seed is still those bytes.

    Lives outside the run tree (see ``_reused_seed_test_path``), not under ``private_dir`` or the
    run root: it carries the seed's full per-task test detail (needed by ``finalize``'s bookend
    and by a later chained reuse), which must not sit in a plain file an optimizer with
    filesystem access to the run tree could read mid-run.

    That external path is the SAME for every run of a given name under a given project (it is
    not sealed per-run), so an un-wiped sibling from an earlier job or local re-run can leave a
    stale record there for a later run that never reused a baseline itself to stumble onto. Only
    trust it when this run's own events say it actually called ``reuse_baseline``."""
    external = _reused_seed_test_path(run_dir)
    for p in (external, run_dir.private_dir / "reused_seed_test.json",
              run_dir.root / "reused_seed_test.json"):   # the last: a run started before #784
        if p.exists():
            break
    else:
        return None
    if p == external and not _logged_a_reused_baseline(run_dir):
        return None
    rec = json.loads(p.read_text(encoding="utf-8"))
    if rec.get("seed_hash") != hash_candidate_dir(run_dir.candidate_dir("seed")):
        run_dir.log_event("reused_seed_test_ignored", reason="seed candidate changed since reuse")
        return None
    return rec


def _earlier_seal_was_on_time(prior: Path) -> bool:
    """True when the earlier run sealed its eval surface at its baseline (late=False, at="baseline")."""
    try:
        ev_path = RunDir.open(prior).events_path
    except Exception:  # noqa: BLE001
        ev_path = prior / "events.jsonl"
    try:
        lines = Path(ev_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    ok = False
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if ev.get("kind") == "eval_surface_recorded":
            ok = ev.get("late") is False and ev.get("at") == "baseline"
            break
    return ok


def _carry_eval_surface(prior: Path, run_dir: RunDir) -> None:
    """Check today's eval surface against the earlier run's baseline-time seal.

    Only an earlier seal made at its baseline counts. If it matches this run's project (file hashes by
    relative path), a fresh seal is recorded for this run's own project. If it differs, that is reported
    like a TAMPERED surface and nothing is sealed. With no usable earlier seal nothing is sealed either,
    so the first act call seals late and warns."""
    try:
        src = RunDir.open(prior).private_dir / integrity.EVAL_SURFACE_MANIFEST
    except Exception:  # noqa: BLE001
        src = prior / "private" / integrity.EVAL_SURFACE_MANIFEST
    if not src.is_file() or not _earlier_seal_was_on_time(prior):
        return
    project = run_dir.eval_surface_project()
    if project is None:
        return
    try:
        old = integrity.read_manifest(src)
        old_files, old_targets = old["files"], old.get("targets") or {}
        if old.get("kind") != "eval_surface" or not isinstance(old_files, dict) or not old_files:
            raise ValueError("malformed or empty")
    except Exception as e:  # noqa: BLE001
        run_dir.log_event("eval_surface_carried", ok=False, reason=f"unreadable earlier manifest: {e}")
        return
    now = integrity.eval_surface_snapshot(project)
    modified = sorted(r for r, h in now["files"].items() if r in old_files and (
        old_files[r] != h or old_targets.get(r) != now["targets"].get(r)))
    added = sorted(r for r in now["files"] if r not in old_files)
    removed = sorted(r for r in old_files if r not in now["files"])
    if not (modified or added or removed):
        dst = Path(run_dir.private_dir) / integrity.EVAL_SURFACE_MANIFEST
        integrity.record_eval_surface(dst, project)
        run_dir.log_event("eval_surface_carried", ok=True, project=str(project),
                          reason=f"{len(old_files)} eval-surface file(s) unchanged since the earlier run's baseline")
        run_dir.log_event("eval_surface_recorded", project=str(project), late=False, at="baseline",
                          carried=True)
        return
    bits = [f"{k} {v}" for k, v in (("modified", modified), ("added", added), ("removed", removed)) if v]
    reason = ("TAMPERED: the project's eval surface (adapter/scorer/tasks) changed since the earlier run's "
              "baseline (" + "; ".join(bits) + ")")
    run_dir.log_event("eval_surface_carried", ok=False, project=str(project), reason=reason)
    # act.py's promote / finalize guard reads this marker and refuses with a `tamper` event.
    Path(run_dir.private_dir).mkdir(parents=True, exist_ok=True)
    (Path(run_dir.private_dir) / "eval_surface_tampered.json").write_text(json.dumps({
        "reason": reason, "modified": modified, "added": added, "removed": removed}, indent=2),
        encoding="utf-8")
    print(f"WARNING: reused baseline: {reason}", file=sys.stderr)


def reuse_baseline_mismatches(prior_run_dir: Path, capability_dir: Path, *, n_trials: int,
                              split_seed: int | None = None, split_mode: str | None = None) -> list[str]:
    """What differs between the current run's inputs and a prior run's baseline (empty list = safe to reuse).

    Compares the seed capability folder with the prior ``candidates/seed`` (by content hash), the trial
    count with the one the prior baseline was scored with, and (when given) the split seed and split mode.
    Reusing a pooled run is refused: the copy would lose the feedback/confirm partition.
    """
    prior = Path(prior_run_dir)
    out: list[str] = []
    prior_pooled = False
    try:
        prior_pooled = json.loads((prior / "baseline.json").read_text(encoding="utf-8")).get("split") == "feedback"
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        prior_pooled = prior_pooled or bool(
            json.loads((prior / "splits.json").read_text(encoding="utf-8")).get("pooled"))
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if split_mode is not None:
        now_pooled = split_mode == "pooled"
        if now_pooled != prior_pooled:
            out.append(f"split_mode is {'pooled' if now_pooled else 'legacy'} now but the prior baseline was "
                       f"{'pooled' if prior_pooled else 'legacy'}")
    if prior_pooled and (split_mode is None or (split_mode == "pooled") == prior_pooled):
        out.append("--reuse-baseline does not support pooled runs yet")
    prior_seed = prior / "candidates" / "seed"
    if prior_seed.is_dir() and Path(capability_dir).is_dir():
        if hash_candidate_dir(prior_seed) != hash_candidate_dir(Path(capability_dir)):
            out.append(f"the seed capability ({capability_dir}) differs from the prior run's seed")
    try:
        base = json.loads((prior / "baseline.json").read_text(encoding="utf-8"))
        if base.get("split") != "feedback":  # pooled runs use max(n_trials, incumbent_trials)
            prior_n = base.get("n_trials")
            if prior_n is None:  # older run: the per-task count the baseline itself recorded
                try:
                    per_task = RunDir(prior).read_baseline()["val"]["per_task"]
                    ns = {int(r["raw"]["n_trials"]) for r in per_task}
                except (OSError, ValueError, AttributeError, TypeError, KeyError):
                    ns = set()
                prior_n = ns.pop() if len(ns) == 1 else None
            if prior_n is not None and int(prior_n) != int(n_trials):
                out.append(f"num_trials is {n_trials} now but the prior baseline used {prior_n}")
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if split_seed is not None:
        try:
            ps = json.loads((prior / "splits.json").read_text(encoding="utf-8")).get("seed")
            if ps is not None and int(ps) != int(split_seed):
                out.append(f"the split seed is {split_seed} now but the prior run used {ps}")
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    return out


def reuse_baseline(prior_run_dir: Path, *, run_dir: RunDir, cleanup: bool = False) -> SplitResult:
    """Reuse a PRIOR run's baseline instead of recomputing it.

    Copies the prior run's frozen ``splits.json``, ``baseline.json``, the seed
    candidate snapshot (``candidates/seed``), and the seed's val rollouts
    (``rollouts/val``) into this fresh run dir, registers ``seed`` as the best
    candidate, and returns the prior baseline val SplitResult — SKIPPING the
    (expensive) baseline eval. The test seal stays intact: only ``splits.json`` is
    copied, and its ``test_used`` flag is forced unused so this run can still score
    test exactly once at finalize.

    ``cleanup=True`` deletes ``prior_run_dir`` once everything needed from it has
    been read — for a caller (e.g. ``ci/benchmarks/lib/run_suite.sh``'s
    SB_REUSE_LATEST_BASELINE) that built it as a disposable, re-scored COPY of a
    kept run rather than a run a human still wants on disk. This always runs inside
    baseline's own step, before any optimizer iteration starts, so the copy — full
    per-task sealed-test detail included — never sits on disk for an optimizer to read.

    Used by ``baseline``'s ``--reuse-baseline`` flag. Backward compatible: when not
    invoked, baseline behaves exactly as before.
    """
    prior = Path(prior_run_dir)
    prior_splits = prior / "splits.json"
    prior_baseline = prior / "baseline.json"
    if not prior_splits.exists():
        raise FileNotFoundError(f"prior run has no splits.json: {prior_splits}")
    if not prior_baseline.exists():
        raise FileNotFoundError(f"prior run has no baseline.json: {prior_baseline}")

    # Copy the frozen split, but reset the test seal so this run can finalize once. A prior run that sealed a
    # split (``hc_feedback_split: train``) is read through its RunDir, which merges the sealed parts back.
    prior_rd = RunDir(prior) if (prior / "state.json").exists() else None
    prior_split_obj = (prior_rd.read_splits() if prior_rd is not None
                       else Splits.from_dict(json.loads(prior_splits.read_text(encoding="utf-8"))))
    fresh_split = Splits(train=list(prior_split_obj.train), val=list(prior_split_obj.val),
                         test=list(prior_split_obj.test), seed=prior_split_obj.seed)
    run_dir.write_splits(fresh_split)

    # baseline.json (the recorded seed val score + best_id), merged with any sealed per-task results.
    baseline_data = (prior_rd.read_baseline() if prior_rd is not None
                     else json.loads(prior_baseline.read_text(encoding="utf-8")))
    run_dir.write_record("baseline.json", baseline_data)

    # Copy the seed candidate snapshot so this run can read/serve it as best.
    prior_seed = prior / "candidates" / "seed"
    if prior_seed.is_dir():
        # The baseline score is the earlier run's, so today's files must not be sealed as "on time".
        run_dir.snapshot("seed", prior_seed, seal_eval_surface=False)

    _carry_eval_surface(prior, run_dir)

    # The seed's val and train rollouts only: finalize's bookend and diagnose read them by tag, so
    # with them on disk neither re-evaluates the seed. The prior run's CANDIDATE rollouts are not
    # copied — they share names (cand_0001, …) with this run's candidates, so a reader could see
    # the prior run's result for a candidate this run has not evaluated yet.
    for split in ("val", "train"):
        # A prior hill-climb run under ``hc_feedback_split: train`` keeps its val rollouts sealed.
        src = prior_rd.rollout_dir(split) if prior_rd is not None else prior / "rollouts" / split
        if not src.is_dir():
            continue
        dst = run_dir.rollout_dir(split)
        if dst.exists():
            shutil.rmtree(dst)
        dst.mkdir(parents=True)
        for f in src.glob("*__seed__t*.json"):
            shutil.copy2(f, dst / f.name)

    # And the seed's sealed TEST score, as a RESULT rather than as rollouts: test rollouts on disk
    # would trip begin_test_attempt's second-look guard. finalize uses it only if the seed bytes
    # still match (reused_seed_test).
    seed_test = _prior_seed_test(prior)
    rec_path = _reused_seed_test_path(run_dir)
    rec_path.unlink(missing_ok=True)   # a stale record an earlier job/local re-run left at this
                                        # shared, not-per-run-unique path must never pass as this
                                        # run's own, even when this reuse has no test to carry
    if seed_test is not None:
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(rec_path, json.dumps({
            "prior_run_dir": str(prior),
            "seed_hash": hash_candidate_dir(run_dir.candidate_dir("seed")),
            "test": seed_test,
        }, indent=2))

    run_dir.set_best("seed")

    result = SplitResult.from_dict(baseline_data["val"])
    run_dir.log_event("baseline_reused", prior_run_dir=str(prior),
                      val=result.reward, stderr=result.stderr)
    run_dir.update_spent(best_val=result.reward)
    if cleanup:
        shutil.rmtree(prior, ignore_errors=True)
    return result


# ---- optimizer plumbing ---------------------------------------------------

def optimizer_from_command(cmd_template: list[str]) -> OptimizerFn:
    """Build an OptimizerFn that shells out to a skill's run.py.

    ``cmd_template`` is a list with ``{workdir}`` and ``{prompt}`` placeholders,
    e.g. ``["python", ".../optimizers/run-optimizer/scripts/run.py", "--name",
    "mock", "--workdir", "{workdir}", "--prompt", "{prompt}"]``. The subprocess
    edits files in workdir.
    """
    def _run(workdir: Path, instructions: str) -> dict | None:
        prompt_path = workdir / "INSTRUCTIONS.md"
        prompt_path.write_text(instructions, encoding="utf-8")
        cmd = [c.format(workdir=str(workdir), prompt=str(prompt_path)) for c in cmd_template]
        env = dict(os.environ)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            err = RuntimeError(
                f"optimizer failed ({proc.returncode}): {_optimizer_failure_detail(proc)}")
            # run-optimizer prints its cost payload *before* returning its own exit
            # code, which mirrors the underlying CLI's (e.g. non-zero on hitting
            # --max-budget-usd though the CLI still reports real total_cost_usd) —
            # attach whatever cost it already computed so the caller can still
            # count real spend against the budget instead of discarding it.
            err.cost = _parse_optimizer_cost(proc.stdout)  # type: ignore[attr-defined]
            raise err
        # Capture optimizer spend (cost_usd/tokens) from run-optimizer's JSON payload
        # so it counts against the budget and shows in the dashboard. Cost is None
        # when the agent CLI emitted no structured cost (spend stays unmeasured).
        report = _parse_optimizer_cost(proc.stdout) or {}
        # Optimizer stderr on the SUCCESS path: keep it. A CLI that explains itself and
        # then exits 0 (rate limit, model fallback, auth warning, "no script found") is
        # the case where discarding stderr turns a step that never got what it needed
        # into a step that merely proposed nothing. The caller persists it into the run
        # dir and logs it; it is deliberately not dumped to the terminal on success.
        if proc.stderr and proc.stderr.strip():
            report["stderr"] = proc.stderr
        return report or None
    # The command names the agent CLI and model: the feedback-summary cache key, so a run that
    # switches optimizer never reuses another optimizer's summaries.
    _run.command = " ".join(cmd_template)  # type: ignore[attr-defined]
    return _run


def _note_unpriced_optimizer(run_dir, cid: str, report: dict) -> None:
    """Log ``optimizer_cost_unpriced`` once per run when an optimizer gave tokens but no dollars."""
    if (report.get("unpriced") and report.get("tokens")
            and not getattr(run_dir, "_optimizer_unpriced_logged", False)):
        run_dir._optimizer_unpriced_logged = True
        run_dir.log_event("optimizer_cost_unpriced", candidate=cid, tokens=int(report["tokens"]),
                          note="optimizer reported tokens but no dollar cost; "
                               "max_optimizer_usd / max_usd cannot bound it")


def _record_optimizer_stderr(run_dir, cid: str, text) -> None:
    """Persist a SUCCESSFUL optimizer step's stderr and announce it in the event log.

    Always captured, always written to ``work/<cid>.optimizer.stderr`` (durable and
    reviewable next to the candidate that produced it), and surfaced as an
    ``optimizer_stderr`` event with a tail — rather than dumped to the terminal,
    which on a long run would bury the progress output the user is watching.
    """
    if not text or not str(text).strip():
        return
    text = str(text)
    rel = f"work/{cid}.optimizer.stderr"
    try:
        dst = run_dir.root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")
    except OSError as e:
        rel = f"<unwritable: {e}>"
    run_dir.log_event("optimizer_stderr", candidate=cid, path=rel,
                      chars=len(text), tail=text[-2000:])


def _optimizer_failure_detail(proc: "subprocess.CompletedProcess") -> str:
    """Best-effort human-readable reason a failed optimizer subprocess gives.

    The optimizer runner (``run-optimizer``) reports the underlying agent CLI's
    real output as a JSON object on **stdout** (``stderr_tail``/``stdout_tail``),
    while its own stderr is usually empty. Prefer that detail so the
    ``optimizer_error`` event (and the dashboard) explains *why* it failed
    instead of an empty ``failed (1):``.
    """
    detail = (proc.stderr or "").strip()
    out = (proc.stdout or "").strip()
    if out:
        try:
            import json as _json
            info = _json.loads(out.splitlines()[-1])
            tail = str(info.get("stderr_tail") or info.get("stdout_tail") or "").strip()
            if tail:
                detail = f"{detail} {tail}".strip() if detail else tail
            elif not detail:
                detail = out[-2000:]
        except Exception:  # noqa: BLE001 — stdout wasn't the runner's JSON
            if not detail:
                detail = out[-2000:]
    return (detail or "no output from optimizer")[:2000]


# ---- one propose -> gate step ---------------------------------------------

#: Spec keys (via ``gate_kwargs``) that configure MEASUREMENT rather than ``gate.decide``; popped
#: before the rest reach ``decide``. All default to today's behaviour.
#:   gate_footprint        bool|None  None = engine default (footprint masking on)
#:   gate_coverage         "candidate" (default: candidate's own n_scored/n_tasks) | "joint"
#:   errored_trial_policy  "drop" (default) | "fail" (see ``evaluate_candidate``)
PAPER_SWITCH_KEYS = ("gate_footprint", "gate_coverage", "errored_trial_policy")


def pop_paper_switches(gate_kwargs: dict) -> dict:
    """Remove the measurement switches from ``gate_kwargs`` (in place) and return them validated."""
    fp = gate_kwargs.pop("gate_footprint", None)
    cov = gate_kwargs.pop("gate_coverage", None) or "candidate"
    pol = gate_kwargs.pop("errored_trial_policy", None)     # None = env / default (resolve_errored_policy)
    if cov not in ("candidate", "joint"):
        raise ValueError(f"gate_coverage must be 'candidate' or 'joint', got {cov!r}")
    if pol is not None and pol not in ERRORED_POLICIES:
        raise ValueError(f"errored_trial_policy must be one of {ERRORED_POLICIES}, got {pol!r}")
    return {"footprint": None if fp is None else bool(fp), "coverage": cov,
            "errored_trial_policy": pol}


#: Spec keys for the shared promotion rule P (``cap_evolve.promotion``); popped from ``gate_kwargs``.
PROMOTION_KEYS = ("promotion_rule", "promotion_k_se", "promotion_n_conf", "promotion_dmin", "promotion_z_conf",
                  "promotion_min_coverage")


def candidate_rollout_tags(run_dir, cid: str, split: str) -> list:
    """Every rollout tag under ``rollouts/<split>/`` that measured candidate ``cid``.

    Its own tag (``seed``, ``cand_0003``) plus the P2 round tags ``<round>__<cid>__<stage>``
    (rung screens and incumbent top-ups). Never reads the confirm split. Sorted, deduplicated."""
    if split == "confirm":
        return []
    vdir = run_dir.rollout_dir(split)
    if not vdir.is_dir():
        return []
    pat = re.compile(r"__((?:r\d{3}__)?" + re.escape(str(cid)) + r"(?:__(?:(?!__).)+)?)$")
    tags = set()
    for f in vdir.glob("*.json"):
        head, sep, k = f.stem.rpartition("__t")
        m = pat.search(head) if sep and k.isdigit() else None
        if m:
            tags.add(m.group(1))
    return sorted(tags)


def resume_val(run_dir, tag, promotion_on: bool = False):
    """The incumbent's measurement to resume from. Under rule P the baseline is the incumbent's FRESH
    confirmation (tag ``<tag>__conf``) when one exists, not the selection-era trials that chose it."""
    try:
        pooled = run_dir.read_splits().pooled
    except (OSError, ValueError):
        pooled = False
    if pooled:      # the incumbent's F trials, pooled over every P2 round that drew them
        return split_result_from_rollouts(run_dir, candidate_rollout_tags(run_dir, tag, "feedback") or tag,
                                          "feedback")
    if promotion_on:
        sr = split_result_from_rollouts(run_dir, f"{tag}__conf", "val")
        if sr.per_task:
            return sr
    return split_result_from_rollouts(run_dir, tag, "val")


def pop_promotion(gate_kwargs: dict):
    """Remove the promotion keys from ``gate_kwargs`` (in place); ``PromotionParams`` or None (= off)."""
    from . import promotion as promotion_mod
    raw = {k: gate_kwargs.pop(k) for k in PROMOTION_KEYS if k in gate_kwargs}
    return promotion_mod.PromotionParams.from_spec(raw)


def pop_p2(gate_kwargs: dict, run_dir=None):
    """Remove the ``p2_*`` keys (and rule-P keys when the rule is P2) from ``gate_kwargs`` and return
    ``P2Params`` or None. Keys come from ``gate_kwargs`` first, then the run's spec."""
    from . import promotion as promotion_mod
    from .specfile import spec_for_run
    spec = (spec_for_run(run_dir) or {}) if run_dir is not None else {}
    raw = {k: v for k, v in spec.items() if k.startswith("p2_") or k == "promotion_rule"}
    for k in [k for k in gate_kwargs if k.startswith("p2_")]:
        raw[k] = gate_kwargs.pop(k)
    if gate_kwargs.get("promotion_rule") is not None:
        raw["promotion_rule"] = gate_kwargs["promotion_rule"]
    return promotion_mod.P2Params.from_spec(raw)


def _p2_evaluate(adapter, run_dir: RunDir, workdir: Path, cid: str, parent_id, p2, *,
                 errored_policy=None) -> tuple:
    """Rule P2 for ONE pending candidate (the serial hill-climb step, K = 1).

    Rung 1 (``rung_sizes[0]`` rollouts on a random subset of F, kill-only) gives the proposer feedback on
    F and drops a candidate that is not better than the incumbent's pooled F draws; a survivor gets the
    group-sequential test on the hidden stratum C against a concurrent control. Returns
    ``(cand_val, outcome)`` where ``cand_val`` is the candidate's F measurement and ``outcome`` carries
    the decision; C only ever contributes the verdict bit and aggregates."""
    from . import evaluator as evaluator_mod
    ev = evaluator_mod.P2Evaluator(adapter, run_dir, p2, errored_policy=errored_policy)
    inc_cid = parent_id or "seed"
    rnd = ev.open_round({cid: workdir}, (inc_cid, run_dir.candidate_dir(inc_cid)))
    r1 = rnd.run_rung(1)[cid]
    if r1.status == "unfunded":
        raise BudgetExhausted("rung 1 does not fit the remaining max_metric_calls")
    cand_val = split_result_from_rollouts(run_dir, rnd._tags(cid, "rung"), "feedback",
                                          errored_policy=errored_policy)
    rec = {"rule": "P2", "round": rnd.round_id, "rung1": asdict_safe(r1)}
    if r1.status == "kill":
        rec["stage"] = "rung_kill"
        return cand_val, {"accept": False, "indecisive": False, "delta": r1.mean, "record": rec,
                          "reason": f"P2 rung 1: paired mean {r1.mean:+.4f}, z {r1.z:.2f} on {r1.n} F "
                                    f"rollouts; {r1.reason}"}
    v = rnd.sequential(cid)
    rec.update(stage={"accept": "promoted", "reject": "confirm_reject"}.get(v.status, "unconfirmed"),
               bit=v.bit())      # the C aggregates live in the private file, never in the step record
    if v.status == "unconfirmed":
        run_dir.mark_unfunded(v.reason)
    # The reason string reaches the proposer through the rejected-edit memory: it gets the bit for C and
    # nothing else (the numbers stay in the promotion record).
    reason = {"accept": "P2 promoted: accepted by the confirmation on the hidden stratum",
              "reject": "P2 confirm: rejected by the confirmation on the hidden stratum",
              "unconfirmed": "P2 UNCONFIRMED (pending): the budget could not fund the confirmation"}[v.status]
    return cand_val, {"accept": v.status == "accept", "indecisive": v.status == "unconfirmed",
                      "delta": r1.mean, "record": rec, "reason": reason}


def _p2_champion_feedback(adapter, run_dir: RunDir, cid: str, p2, *, errored_policy=None):
    """A newly promoted P2 champion's own measurement on F, the base of the next iteration.

    Tops its F draws up to ``p2_champion_trials`` per task (pooled with its rung trials, so the screen
    is never paid twice; fresh seeds after the rung's) and returns them as a ``SplitResult``. Without
    it the next proposer reads the parent's F trajectories and failure list, which the accepted edit
    may already have fixed. ``0`` turns the top-up off and returns whatever F trials exist. An
    unfunded top-up is logged and the existing trials are returned: it never undoes the accept."""
    from . import eval_index
    from .evaluator import SEED_BASE
    cdir = run_dir.candidate_dir(cid)
    want = int(getattr(p2, "champion_trials", 0) or 0)
    if want > 0:
        sp = run_dir.read_splits()
        need = eval_index.missing(run_dir, eval_index.cap_hash(cdir), sp.feedback, want, split="feedback")
        try:
            for k in range(max(need.values(), default=0)):
                ids = [t for t, n in need.items() if n > k]
                evaluate_candidate(adapter, cdir, run_dir=run_dir, split="feedback", ids=ids, n_trials=1,
                                   tag=f"{cid}__champ_p{k}", trial_offset=SEED_BASE["champion"] + k,
                                   fixed_seeds=True,
                                   errored_policy=errored_policy, budget_reserve=True)
        except BudgetExhausted as e:
            run_dir.log_event("p2_champion_feedback", candidate=cid, skipped="budget", reason=str(e)[:200])
    tags = candidate_rollout_tags(run_dir, cid, "feedback")
    sr = split_result_from_rollouts(run_dir, tags, "feedback", errored_policy=errored_policy)
    run_dir.log_event("p2_champion_feedback", candidate=cid, trials_per_task=want,
                      n_tasks=len(sr.per_task), reward=sr.reward)
    return sr


def skip_finalize(run_dir: RunDir, *, champion: str | None = None, reason: str = "spec") -> dict:
    """``finalize: false``: end the run after the search with the champion RECORDED, so it can be frozen later.

    Writes ``champion.json`` (id, snapshot dir, best val) and logs ``finalize_skipped``. Scores nothing:
    no test, no train/val bookend, no final estimate."""
    best = champion or run_dir.best_id or "seed"
    rec = {"champion": best, "candidate_dir": str(run_dir.candidate_dir(best)),
           "best_val": run_dir.spent.best_val, "finalized": False, "reason": reason}
    _atomic_write(run_dir.root / "champion.json", json.dumps(rec, indent=2))
    run_dir.log_event("finalize_skipped", reason=reason, champion=best)
    return rec


def _internal_estimate(adapter, run_dir: RunDir, gate_kwargs: dict | None):
    """Rule P2 + pooled splits: champion vs seed on C, fresh seeds (the unbiased internal estimate).

    Runs once, when the search is over and the champion is not the seed. Selection touched C only
    through accept/reject bits, so this carries no winner's curse. Skipped (and recorded) when the
    remaining budget cannot fund it. ``None`` when P2 is off."""
    gk = dict(gate_kwargs or {})
    p2 = pop_p2(gk, run_dir)
    best = run_dir.best_id
    if p2 is None or not best or best == "seed":
        return None
    from . import evaluator as evaluator_mod
    path = run_dir.root / "internal_estimate.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        ev = evaluator_mod.P2Evaluator(adapter, run_dir, p2)
        out = ev.final_estimate(run_dir.candidate_dir(best), run_dir.candidate_dir("seed"))
    except BudgetExhausted as e:
        out = {"skipped": "budget", "reason": str(e)[:200]}
        run_dir.log_event("p2_final_estimate", skipped="budget")
    path.write_text(json.dumps({k: (None if isinstance(v, float) and not math.isfinite(v) else v)
                                for k, v in out.items()}, indent=2), encoding="utf-8")
    return out


def asdict_safe(obj) -> dict:
    import dataclasses
    return {k: (None if isinstance(v, float) and not math.isfinite(v) else v)
            for k, v in dataclasses.asdict(obj).items()}


def add_paper_switch_arguments(p) -> None:
    """The measurement-switch flags every gate-using algorithm ``run.py`` shares."""
    p.add_argument("--gate-footprint", choices=("on", "off"), default=None,
                   help="causal-footprint masking of the paired delta vector (unset = engine "
                        "default, on). hill-climb and skillopt honour it; gepa never masks.")
    p.add_argument("--min-coverage", type=float, default=None,
                   help="gate.decide min_coverage (unset = 0.6); 0 disables the guard")
    p.add_argument("--gate-coverage", choices=("candidate", "joint"), default=None,
                   help="candidate (default): the candidate's own valid fraction; joint: tasks "
                        "valid on BOTH sides over all planned tasks")
    p.add_argument("--errored-trial-policy", choices=ERRORED_POLICIES, default=None,
                   help="drop (default): errored trials are missing data; fail: errors the adapter "
                        "attributes to the candidate (Rollout.metadata.error_kind=candidate) score 0.0")
    p.add_argument("--promotion-rule", choices=("P", "P2"), default=None,
                   help="shared promotion rule P (cap_evolve.promotion): unmasked paired screen, then "
                        "fresh-trial confirmation. Unset = the algorithm's own gate.")
    p.add_argument("--promotion-k-se", type=float, default=None)
    p.add_argument("--promotion-n-conf", type=int, default=None)
    p.add_argument("--promotion-dmin", type=float, default=None)
    p.add_argument("--promotion-z-conf", type=float, default=None)
    p.add_argument("--promotion-min-coverage", type=float, default=None)


def paper_switch_kwargs(args) -> dict:
    """``gate_kwargs`` entries for the flags above — only those the user set.

    Side effect: ``--errored-trial-policy`` is also exported as ``CAPEVOLVE_ERRORED_TRIAL_POLICY`` so
    resume / ``gate_check`` / finalize in this process tree read trials by the same rule."""
    out: dict = {}
    if getattr(args, "gate_footprint", None) is not None:
        out["gate_footprint"] = args.gate_footprint == "on"
    if getattr(args, "min_coverage", None) is not None:
        out["min_coverage"] = float(args.min_coverage)
    if getattr(args, "gate_coverage", None) is not None:
        out["gate_coverage"] = args.gate_coverage
    if getattr(args, "errored_trial_policy", None) is not None:
        out["errored_trial_policy"] = args.errored_trial_policy
        os.environ[ERRORED_POLICY_ENV] = args.errored_trial_policy
    for k in PROMOTION_KEYS:
        if getattr(args, k, None) is not None:
            out[k] = getattr(args, k)
    return out


def gate_split(run_dir) -> str:
    """The split the incumbent/candidate comparison runs on: ``feedback`` under ``split_mode: pooled``
    (the confirm stratum C must never be measured or shown outside the evaluator), else ``val``."""
    try:
        return "feedback" if run_dir.read_splits().pooled else "val"
    except (OSError, ValueError):
        return "val"


def feedback_split(run_dir) -> str:
    """The split whose per-task results and rollouts the PROPOSER reads (LEDGER, JOURNAL stamps, RUNMAP,
    ``prior_iterations/``, ``trajectories/``): ``feedback`` under ``split_mode: pooled``, ``train`` when this
    hill-climb run resolved ``hc_feedback_split`` to train (``resolve_hc_feedback_split``), else ``val``.

    Distinct from ``gate_split``: under ``hc_feedback_split: train`` the gate still runs on val."""
    if gate_split(run_dir) == "feedback":
        return "feedback"
    try:
        return "train" if run_dir._read_state().get("hc_feedback_split") == "train" else "val"
    except (AttributeError, OSError, ValueError):
        return "val"


def _hide_val_ids(run_dir, text):
    """Under ``hc_feedback_split: train`` the proposer's inputs and the run's logs carry the val VERDICT and
    aggregates, not val task ids. Free text that reaches them (a gate reason naming the tasks a veto counted,
    an evaluation error) has each val-only id replaced by ``<val task>``. A purely numeric id is replaced
    only where it is quoted (a list literal): bare, it cannot be told from a number. Structured views (the
    failure lists, LEDGER's broke/fixed, trajectories) never hold val ids in the first place; this is for the
    free text."""
    if not text or feedback_split(run_dir) != "train":
        return text
    try:
        sp = run_dir.read_splits()
    except (OSError, ValueError):
        return text
    hidden = [t for t in {str(t) for t in sp.val} - {str(t) for t in sp.train} if t and t in text]
    if not hidden:
        return text
    hidden.sort(key=len, reverse=True)
    words = [t for t in hidden if not re.fullmatch(r"[0-9.]+", t)]
    if words:
        text = re.sub(r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, words)) + r")(?![A-Za-z0-9_])",
                      "<val task>", text)
    nums = [t for t in hidden if t not in words]
    if nums:
        text = re.sub(r"(['\"])(?:" + "|".join(map(re.escape, nums)) + r")\1", r"\1<val task>\1", text)
    return text


def _scrub_reason(run_dir, text, *lists):
    """``_hide_val_ids`` after replacing each given id list's literal (``"['a', 'b']"``, the way the gate and
    the no-regression veto print them) with a count, so a reason says "broke [2 val task(s)]" instead of
    naming them. A no-op unless ``feedback_split(run_dir) == "train"``."""
    if not text or feedback_split(run_dir) != "train":
        return text
    for ids in lists:
        if ids:
            text = text.replace(str(list(ids)), f"[{len(ids)} val task(s)]")
    return _hide_val_ids(run_dir, text)


def _sealed_append(run_dir, name: str, row: dict) -> None:
    """Append ``row`` to ``<sealed_dir>/<name>`` (JSON lines): per-task val detail kept for audit, outside
    the run tree the proposer can read. Best-effort: an audit write must never break a run."""
    sd = getattr(run_dir, "sealed_dir", None)
    if sd is None:
        return
    try:
        with (Path(sd) / name).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), **row}, default=str) + "\n")
    except OSError as e:
        run_dir.log_event("optimizer_context_warning", what=f"sealed/{name}", error=str(e)[:300])


# The step record's per-task move lists. Under train feedback they hold val task ids, so all of them are
# sealed (``regressed`` / ``improved`` carry the per-task val rewards as well).
_SEALED_MOVE_LISTS = ("broke", "fixed", "regressed", "improved", "unresolved")


def _seal_step_detail(run_dir, cid, parent_id, accepted, val, reason, extra: dict, sealed) -> str:
    """``record_iteration``'s train-feedback seal (see there). Mutates ``extra``; returns the reason to log."""
    if feedback_split(run_dir) != "train":
        return reason
    lists = {k: extra.pop(k) for k in _SEALED_MOVE_LISTS if isinstance(extra.get(k), list)}
    for k, v in lists.items():
        extra.setdefault(f"n_{k}", len(v))
    _sealed_append(run_dir, "steps.jsonl", {"candidate": cid, "parent": parent_id, "accept": accepted,
                                            "val": val, **lists, "reason": reason, **(sealed or {})})
    return _scrub_reason(run_dir, reason, *lists.values())


def resolve_hc_feedback_split(run_dir, *, pooled: bool = False) -> str:
    """Resolve ``hc_feedback_split`` ONCE per run, freeze it in state.json, seal val when it is ``train``.

    The legacy hill-climb loop's proposer learns from the returned split; the gate decides on val either way.
    ``auto`` (the default) is ``train`` when the frozen train and val ids differ as sets and ``val`` when they
    are the same set (then the two are one split and nothing changes). ``val`` reproduces the loop as it was.
    ``train`` with train == val is ``val`` for the same reason; with an EMPTY train split it is an error.

    ``pooled`` (rule P2 / ``split_mode: pooled`` / HC-2): the proposer already reads F and the gate C, so the
    key is not used: ``feedback`` is returned and frozen, nothing is sealed, and an explicit ``train`` is a
    logged no-op (``ignored: true``), logged once per run.

    A run with no frozen value but iterations already spent (started before this key existed, so its
    proposer has read val) freezes ``val``, even under an explicit ``train`` (logged with the reason and
    ``ignored: true``).

    A value frozen by an earlier call wins over a later spec/env (an event records the request), because
    switching back to val mid-run would hand the proposer the per-task val data the run has withheld. Under
    ``train`` the val rollouts are moved to the sealed dir (``RunDir.seal_split``) together with their
    evidence-ledger rows, and every later val rollout is written there. Logs one ``hc_feedback_split`` event.
    """
    from .specfile import spec_for_run
    requested, source = gatecfg.hc_feedback_split_setting(spec_for_run(run_dir))
    splits = None if pooled else run_dir.read_splits()
    if pooled or splits.pooled:
        # Logged once per run (``freeze_state`` writes the key once), not on every hc2_loop call or resume.
        if "hc_feedback_split" not in run_dir._read_state():
            run_dir.freeze_state(hc_feedback_split="feedback")
            run_dir.log_event("hc_feedback_split", value="feedback", ignored=requested == "train",
                              requested=requested, source=source,
                              reason="pooled split / rule P2 / HC-2: the proposer reads F, the gate C")
        return "feedback"
    tr, va = {str(t) for t in splits.train}, {str(t) for t in splits.val}
    info = dict(requested=requested, source=source, n_train=len(tr), n_val=len(va), n_overlap=len(tr & va))
    frozen = run_dir._read_state().get("hc_feedback_split")
    why = None
    if frozen in ("train", "val"):
        value = frozen
    elif run_dir.spent.iterations > 0:
        # A run started before this key existed (no frozen value, iterations already spent): its proposer
        # has read val, so switching it to train now would mix feedback splits within one run and still
        # leave val ids in the handover it already wrote. It stays val, whatever was requested.
        value, why = "val", "resume of a run whose proposer already read val"
    else:
        if requested == "train" and not tr:
            raise ValueError("hc_feedback_split: train needs a non-empty train split")
        value = "train" if requested != "val" and tr and tr != va else "val"
    if why:
        info.update(reason=why, ignored=requested == "train")
    moved = rows = 0
    if value == "train":
        # Sealed BEFORE the value is frozen, so a run whose sealed dir cannot be created can still be
        # restarted with ``hc_feedback_split: val``.
        try:
            moved = run_dir.seal_split("val")
        except OSError as e:
            raise RuntimeError(
                f"hc_feedback_split=train keeps the val rollouts in a sealed dir outside the run tree and "
                f"could not create it ({e}). Set CAPEVOLVE_SEALED_DIR to a writable directory, or set "
                "hc_feedback_split: val to let the proposer read val as before.") from e
        rows = eval_index.seal_rows(run_dir, "val")
    if frozen not in ("train", "val"):
        value = run_dir.freeze_state(hc_feedback_split=value)[0]["hc_feedback_split"]
    run_dir.log_event("hc_feedback_split", value=value, frozen=frozen in ("train", "val"),
                      sealed_val=value == "train", moved_val_rollouts=moved, moved_ledger_rows=rows, **info)
    return value


def _champion_train(adapter, run_dir: RunDir, cid: str, *, n_trials: int, errored_policy=None,
                    reason: str = "champion") -> tuple:
    """The TRAIN measurement the proposer of the next step reads for champion ``cid`` (``hc_feedback_split:
    train``), at ``n_trials`` VALID trials for every train task.

    Rollouts ``cid`` already has on train (the seed's from baseline, a resumed champion's) are reused only as
    far as they go: a task with fewer valid trials than ``n_trials`` (a 1-trial baseline under a 3-trial loop,
    or errored trials) is topped up with just the missing trials (``trial_offset`` past its last trial, so
    fresh seeds, as ``retry_missing`` does). With no rollouts at all, ONE evaluation of the full train split.

    Always under a budget reservation: it counts against ``max_metric_calls`` like any eval and never runs
    past it. Returns ``(SplitResult | None, info)``; ``None`` with ``info["unfunded"]`` when the reservation
    is refused (the caller stops the loop), or with ``info["error"]`` when the evaluation raised."""
    want = max(1, int(n_trials))
    try:
        planned = [t.id for t in _tasks_for(adapter, run_dir, "train")]
    except Exception:  # noqa: BLE001 — no adapter at hand: plan on the frozen ids
        planned = [str(t) for t in run_dir.read_splits().train]
    have = split_result_from_rollouts(run_dir, cid, "train", errored_policy=errored_policy)
    rows = {str(pt.get("task_id")): pt for pt in (have.per_task or [])}
    plan: dict = {}                                   # (missing trials, first new trial index) -> task ids
    if rows:
        vdir = run_dir.rollout_dir("train")
        for t in planned:
            pt = rows.get(str(t)) or {}
            valid = int((pt.get("raw") or {}).get("valid_trials", len(pt.get("trial_rewards") or [])) or 0)
            if valid >= want:
                continue
            ks = [int(f.stem.rsplit("__t", 1)[1]) for f in vdir.glob(f"{t}__{cid}__t*.json")
                  if f.stem.rsplit("__t", 1)[1].isdigit()]
            plan.setdefault((want - valid, max(ks) + 1 if ks else 0), []).append(t)
        if not plan:
            return have, {"reused": True}
    need = (sum(k * len(ids) for (k, _), ids in plan.items()) if rows else len(planned) * want)
    try:
        if not rows:
            sr = evaluate_candidate(adapter, run_dir.candidate_dir(cid), run_dir=run_dir, split="train",
                                    n_trials=want, tag=cid, errored_policy=errored_policy, budget_reserve=True)
        else:
            for (k, offset), ids in sorted(plan.items()):
                evaluate_candidate(adapter, run_dir.candidate_dir(cid), run_dir=run_dir, split="train",
                                   n_trials=k, tag=cid, ids=ids, trial_offset=offset,
                                   errored_policy=errored_policy, budget_reserve=True)
            sr = split_result_from_rollouts(run_dir, cid, "train", errored_policy=errored_policy)
    except BudgetExhausted as e:
        run_dir.log_event("champion_train_unfunded", candidate=cid, reason=reason, rollouts=need,
                          remaining=run_dir.remaining_metric_calls(), error=str(e)[:300])
        return None, {"unfunded": str(e)[:300], "rollouts": need}
    except Exception as e:  # noqa: BLE001 — the accept stands; the loop retries once, then keeps the old view
        run_dir.log_event("champion_train_error", candidate=cid, reason=reason, error=str(e)[:500])
        return None, {"error": str(e)[:500]}
    info = {"rollouts": need, **({"topped_up": sum(len(ids) for ids in plan.values())} if rows else {})}
    run_dir.log_event("champion_train", candidate=cid, reason=reason, reward=sr.reward,
                      n_scored=sr.n_scored, n_tasks=sr.n_tasks, trials=want, **info)
    return sr, info


def planned_val_ids(run_dir, split: str | None = None) -> list:
    """The frozen val ids: the denominator of joint coverage (a task neither side attempted counts).

    Under ``coverage_policy: tipping`` the quarantined tasks (incumbent cells still missing after the
    retries) are not planned any more: the denominator is the evaluable set."""
    ids = list(run_dir.read_splits().ids(split or gate_split(run_dir)))
    if gatecfg.GateConfig.for_run(run_dir).coverage_policy == "tipping":
        ids = coverage_mod.evaluable_set(ids, run_dir.quarantined_tasks())
    return ids


def retry_missing(adapter, run_dir: RunDir, result: SplitResult, *, candidate_dir: Path, tag: str,
                  split: str | None = None, n_trials: int = 1, max_attempts: int | None = None,
                  quarantine: bool = False, errored_policy: str | None = None,
                  workers: int | None = None) -> SplitResult:
    """Re-run the cells of ``result`` that have no valid trial and pool the retries into it.

    Up to ``max_attempts`` (default ``missing_retries``) attempts, each on the still-missing tasks only
    under tag ``<tag>__retry<a>`` (fresh seeds), so the cost is ``missing x n_trials`` rollouts. With
    ``quarantine`` the cells that stay missing are removed from the run's evaluable set (the incumbent's
    own holes: a veto on them measures the infrastructure, not the candidate). Events:
    ``missing_retry`` and ``task_quarantined``. Returns the pooled ``SplitResult``."""
    cfg = gatecfg.GateConfig.for_run(run_dir)
    split = split or gate_split(run_dir)
    attempts = cfg.missing_retries if max_attempts is None else int(max_attempts)
    planned = [t for t in run_dir.read_splits().ids(split) if t not in set(run_dir.quarantined_tasks())]
    for a in range(1, attempts + 1):
        miss = coverage_mod.missing_ids(result.per_task, planned)
        if not miss:
            break
        try:
            extra = evaluate_candidate(adapter, candidate_dir, run_dir=run_dir, split=split,
                                       n_trials=n_trials, tag=f"{tag}__retry{a}", ids=miss,
                                       errored_policy=errored_policy, workers=workers)
        except BudgetExhausted as e:
            run_dir.log_event("missing_retry", tag=tag, attempt=a, missing=len(miss), unfunded=str(e)[:200])
            break
        pooled = pool_split_results(result, extra)
        pooled.cost_usd = (result.cost_usd or 0.0) + (extra.cost_usd or 0.0)
        pooled.tokens = (result.tokens or 0) + (extra.tokens or 0)
        pooled.seconds = (result.seconds or 0.0) + (extra.seconds or 0.0)
        result = pooled
        run_dir.log_event("missing_retry", tag=tag, attempt=a, missing=len(miss),
                          recovered=len(miss) - len(coverage_mod.missing_ids(result.per_task, miss)))
    still = coverage_mod.missing_ids(result.per_task, planned)
    if still and quarantine:
        new = run_dir.quarantine(still, reason=f"missing on {tag} after {attempts} retries")
        if new and split in (getattr(run_dir, "sealed_splits", None) or ()):
            # A sealed split's ids stay sealed: the event counts them; RunDir.quarantine keeps them in the sealed dir.
            run_dir.log_event("task_quarantined", n_tasks=len(new), tag=tag, split=split, retries=attempts)
        elif new:
            run_dir.log_event("task_quarantined", tasks=new, tag=tag, split=split, retries=attempts)
    return result


def joint_coverage(current_val: SplitResult, cand_val: SplitResult, planned=None) -> float:
    """Fraction of the PLANNED tasks that are valid on BOTH sides (the tasks a paired test can use).

    ``planned`` defaults to the union of task ids either side attempted. Unlike
    ``SplitResult.coverage`` (one side's n_scored/n_tasks) this cannot read 0.7 and 0.7 as healthy
    when the two sides' valid sets barely overlap.
    """
    cur = {pt.get("task_id"): pt for pt in (current_val.per_task or [])}
    cand = {pt.get("task_id"): pt for pt in (cand_val.per_task or [])}
    ids = set(map(str, planned)) if planned is not None else {str(t) for t in (*cur, *cand)}
    if not ids:
        return 1.0
    both = {str(t) for t in cand if t in cur and has_valid_trials(cand[t]) and has_valid_trials(cur[t])}
    return len(both & ids) / len(ids)


def _apply_tipping(adapter, run_dir: RunDir, workdir: Path, cid: str, current_val: SplitResult,
                   cand_val: SplitResult, planned, paired_deltas, cfg, *, k_se: float, n_trials: int,
                   errored_policy, footprint=None) -> tuple:
    """Coverage policy ``tipping``: returns ``(paired_deltas, cand_val, info)``.

    1. Missing pairs on the evaluable set E: impute each at ``missing_impute`` and re-run the screen.
       If the screen still passes, proceed on the available cases.
    2. If it flips (``unresolved_missing``), re-run the candidate's missing cells (<= ``missing_retries``
       attempts, ``missing x n_trials`` rollouts) and check again.
    3. Whatever is still missing: candidate-side gaps in excess of the incumbent's are counted as
       failures (the candidate probably broke them), the rest are dropped as exogenous.
    The hard floor (``min_joint_coverage``) is applied afterwards by ``gate.decide``."""
    E = list(planned)
    deltas = list(paired_deltas) if paired_deltas else []

    def n_missing() -> int:
        cur, cand = coverage_mod.valid_map(current_val.per_task), coverage_mod.valid_map(cand_val.per_task)
        return len([t for t in E if t not in cur or t not in cand])

    tp = coverage_mod.tipping_point(deltas, n_missing(), impute=cfg.missing_impute, k_se=k_se)
    retried = 0
    if tp["flips"]:
        before = n_missing()
        cand_val = retry_missing(adapter, run_dir, cand_val, candidate_dir=workdir, tag=cid,
                                 n_trials=n_trials, errored_policy=errored_policy)
        retried = before - n_missing()
        deltas = _paired_deltas(current_val, cand_val, footprint=footprint) or []
        tp = coverage_mod.tipping_point(deltas, n_missing(), impute=cfg.missing_impute, k_se=k_se)
    failures = coverage_mod.differential_failures(E, current_val.per_task, cand_val.per_task)
    if failures:
        cur = coverage_mod.valid_map(current_val.per_task)
        deltas = deltas + [0.0 - cur[t] for t in failures if t in cur]
    info = {"policy": "tipping", "evaluable": len(E), "missing_pairs": n_missing(),
            "joint_coverage": round(coverage_mod.joint_coverage_on(E, current_val.per_task,
                                                                    cand_val.per_task), 6),
            "tipping": {k: (round(v, 6) if isinstance(v, float) and math.isfinite(v) else v)
                        for k, v in tp.items()},
            "retried_recovered": retried, "counted_as_failures": failures}
    if feedback_split(run_dir) == "train":      # val ids stay sealed: the count is logged, the ids audited
        _sealed_append(run_dir, "steps.jsonl", {"candidate": cid, "coverage_counted_as_failures": failures})
        info["counted_as_failures"] = len(failures)
    run_dir.log_event("coverage_check", candidate=cid, **info)
    return deltas or None, cand_val, info


def gate_statistics(current_val: SplitResult, cand_val: SplitResult, fp=None, se_floor: float = 0.0,
                    planned=None) -> dict:
    """``delta_full`` (unmasked) and ``delta_masked`` (what the gate saw), their SEs, joint coverage."""
    from .gate import _paired_mean_se
    out = {"joint_coverage": round(joint_coverage(current_val, cand_val, planned), 6),
           "delta_full": None, "delta_masked": None, "se_full": None, "se_masked": None}
    full = _paired_deltas(current_val, cand_val, footprint=None)
    if full:
        out["delta_full"], out["se_full"] = (round(v, 6) for v in _paired_mean_se(full))
        masked = _paired_deltas(current_val, cand_val, footprint=fp) if fp is not None else full
        out["delta_masked"], out["se_masked"] = (round(v, 6) for v in _paired_mean_se(masked, se_floor))
    return out


def _paired_deltas(current_val: SplitResult, cand_val: SplitResult,
                   footprint=None) -> list | None:
    """Aligned per-task ``cand_reward[t] - curr_reward[t]`` over shared val tasks.

    Returns ``None`` if either side lacks per-task data or they share no task ids
    (so the caller falls back to the unpaired significance test). Tasks present in
    only one side are dropped — a paired test needs both halves of the pair.

    ``footprint`` (optional, from ``footprint.footprint``) is the set of task ids the
    candidate's edit can causally reach. Tasks OUTSIDE it enter the vector as **0.0**
    rather than as their measured delta: an edit that cannot reach a task has Δ=0 by
    construction, and the wobble measured there is pure noise that inflates the SE and
    buries the effect. Measured on run_finalrun6, SE(paired Δ) over all 30 val tasks ran
    0.022-0.035 while the real per-edit effects were 0.011-0.05 — the gate could not
    resolve the thing it was built to resolve. Zero-padding rather than dropping keeps the
    vector's full LENGTH, so Δ̄ stays on the same SCALE as the val reward (and as every
    threshold, ledger row and val curve derived from it).

    It changes BOTH halves of the test, not just the variance: Δ̄ moves too, since the
    out-of-footprint deltas that used to be averaged in are now zeros. That is the mechanism,
    not a side effect — but it is also why the footprint must never under-include. Zeroing a
    task that really regressed raises Δ̄ and lowers the SE together, both pushing toward
    accept, so a net-harmful candidate could be accepted. ``footprint`` is built to abandon
    (return ``None``) rather than narrow when it cannot be sure; see its ``_close`` and
    ``in_footprint_tasks``.

    ``None`` applies no restriction, which is what every caller without footprint data
    passes.

    A task is also dropped when EITHER side failed to produce a valid trial. This
    matters more here than anywhere else: pairing is per-task, so an unscored task
    on the candidate side that the parent happened to pass contributes a full
    -1.0 delta — the gate reads an infrastructure outage as the single largest
    regression the candidate could possibly have caused. That is exactly how a
    Docker Hub 429 storm produced ``paired Δ̄=-0.6400`` and rejected candidates
    whose content was never evaluated.
    """
    cur = {pt.get("task_id"): pt for pt in (current_val.per_task or [])}
    cand = {pt.get("task_id"): pt for pt in (cand_val.per_task or [])}
    shared = [t for t in cand
              if t in cur and has_valid_trials(cand[t]) and has_valid_trials(cur[t])]
    if not shared:
        return None
    fp = None if footprint is None else {str(t) for t in footprint}
    return [0.0 if (fp is not None and str(t) not in fp) else
            float(cand[t].get("reward", 0.0) or 0.0)
            - float(cur[t].get("reward", 0.0) or 0.0)
            for t in sorted(shared)]


def _footprint_mask_veto(current_val: SplitResult, cand_val: SplitResult,
                         *, k_se: float = 1.0) -> tuple[bool, float | None]:
    """``(True, full_mean)`` iff the FULL (unmasked) paired-delta mean is SIGNIFICANTLY
    negative: ``mean_full < -k_se * SE_full``, the same bar and the same paired-SE
    estimator (``gate._paired_mean_se``) the ``paired`` gate itself uses on the masked
    vector — so this is the mirror-image of the gate's own accept test, not a separate rule.

    Issue #755: the footprint restriction can only ever narrow the delta vector, never flip
    its sign away from reality — zero-padding a task the edit really broke raises Δ̄ *and*
    lowers the SE, both pushing toward accept. This is DEFENSE IN DEPTH: the issue's own
    scenario (a diff hunk that names no code surface) is already caught upstream by
    ``footprint.touched_symbols``'s ``unlocalizable`` flag, which makes ``footprint.footprint``
    fall back to the full vector before a mask is ever built. This veto exists for whatever
    narrows a footprint WITHOUT tripping that rule.

    Deliberately NOT a bare ``mean_full <= 0`` sign check: out-of-footprint tasks are Δ=0
    BY CONSTRUCTION (the edit cannot reach them), but a single noisy val run still samples
    them away from exactly 0 — a correctly-footprinted, genuinely-improving candidate's full
    mean lands negative from that sampling noise alone roughly a third of the time (measured
    by seeded simulation). Vetoing on any negative full mean would reject those real wins. A
    mean that has to clear the gate's own significance bar in the negative direction, using
    the SAME k_se and the SAME SE estimator as the accept test it is vetoing, is the honest
    bar: "significantly harmful," not "happened to come out negative this run."

    Callers apply this only when a footprint was actually used; an unmasked decision's
    ``paired_deltas`` already *is* the full vector and needs no second check.

    ``(False, None)`` when there is no full vector to check (no shared/valid paired tasks).
    """
    from .gate import _paired_mean_se
    full_deltas = _paired_deltas(current_val, cand_val, footprint=None)
    if not full_deltas:
        return False, None
    full_mean, full_se = _paired_mean_se(full_deltas)
    return full_mean < -float(k_se) * full_se, full_mean


# The optimizer's working dir carries cross-iteration files, with clean ownership
# so there is never confusion about who writes what (the recurring user complaint about
# the old MEMORY.md/STATE.md pair):
#   LEDGER.md   — FRAMEWORK-owned, FACTUAL, regenerated each iter (the measured record:
#                 per-iteration outcomes + the tasks each candidate measurably broke/fixed).
#   JOURNAL.md  — OPTIMIZER-owned, JUDGMENT, append-only across the WHOLE run (what was
#                 tried, what worked, what regressed, refuted hypotheses, focus-next).
#   PROCESS.md  — OPTIMIZER-owned, EXPLAINABILITY, fresh each iter, snapshotted with the
#                 candidate (how this iteration was done: ranked issues, edits, verify,
#                 subagents/features used, what to preserve).
#   RUNMAP.md   — FRAMEWORK-owned manifest of every prior iteration's working dir, with
#                 each prior PROCESS.md + capability diff copied into ./prior_iterations/.
#   META_INSIGHTS.md / FRAMEWORK_IMPROVEMENTS.md — OPTIMIZER-owned, append-only
#                 across the WHOLE run like JOURNAL.md (process meta-learning / cross-run
#                 framework feedback). See the comment near ``_META_INSIGHTS_MARK``.
# The short summary of the journal is FRAMEWORK-written: ``_journal_index`` builds one
# line per iteration from the RESULT stamps and puts it at the top of the optimizer's
# copy of JOURNAL.md, so every summarized lesson is backed by a measurement.
# Rule: FACTS are deterministic + framework-owned; JUDGMENT and PROCESS are agent-owned.

_JOURNAL_MARK = "<!-- cap-evolve:journal-append-below — add your Iteration entry under this line; do not edit anything above it -->"

_JOURNAL_SEED = (
    "# JOURNAL — optimizer handover (append-only, whole run)\n\n"
    "YOU (the optimizer) own this file. It is the running, accumulating handover across "
    "ALL iterations — accepted AND rejected — and it is NEVER reset. Each iteration you "
    "APPEND one new entry at the bottom (under the marker line); you do NOT edit or "
    "delete earlier entries. Before proposing, read the framework INDEX (one line per prior "
    "iteration, with its measured RESULT), then the last few entries in full, and any older "
    "entry the index shows is relevant to your cluster — so you build on EVERY prior attempt "
    "(not just the last accepted one) and never re-test a refuted idea.\n\n"
    "You CANNOT know your own gate result while you write — the harness scores you AFTER "
    "you stop and stamps a **RESULT** line (outcome + Δ + the tasks you measurably broke/fixed, "
    "plus the ones whose move was too small to resolve) "
    "right below your entry. So do NOT write 'what worked' as a guess. To learn what "
    "actually worked, READ the framework RESULT lines of prior entries (and LEDGER.md): an "
    "entry whose RESULT says `rejected` with `broke={...}` tells you which specific edits to "
    "drop or redesign — its diff.patch is in ./prior_iterations/<id>/.\n\n"
    "Append your entry for THIS iteration below the marker, using this shape (INTENT only — "
    "the framework appends the RESULT):\n\n"
    "    ## Iteration <your candidate id> — <one-line headline of what you tried>\n"
    "    - Changes I made (1 line per edit; name the file/tool + cluster it targets):\n"
    "    - Per change, the EXPECTED effect + why it's safe (which failing task it should fix;\n"
    "      why no passing task changes behavior):\n"
    "    - Building on prior RESULTS: which prior entries' broke/fixed I used, and what I\n"
    "      did NOT re-try because a prior RESULT showed it regressed (cite ids):\n"
    "    - Refuted hypotheses (a prior RESULT proved this is NOT the fix — never re-test):\n"
    "    - High-value clusters still NOT cracked (and the guard/tool designs already tried):\n"
    "    - Plateau signal (are the last few RESULTs flat/negative? if so, which LEVER to switch\n"
    "      to — e.g. a NEW composite tool instead of another guard, or prompt instead of code):\n"
    "    - Cost-reduction opportunity (if `cost`/`latency`/`num_messages` is a declared objective,\n"
    "      run `detect_loop_patterns.py --run-dir $R --tag $BEST --split val` — free, no extra\n"
    "      eval — and check its `by_tool` map for a same-tool-called-N-times-in-a-row pattern. A\n"
    "      hit names the exact tool + repeat count: propose a composite/bulk tool (capability\n"
    "      `tools`), a bundled script entrypoint (`skills-package`), or upfront-batched\n"
    "      instructions (`prompt`/`system-prompt`) that replace the N calls with one. No hit\n"
    "      (or cost/latency not a declared objective): say so plainly, do not leave this blank):\n"
    "    - Focus next iteration:\n"
)

#   META_INSIGHTS.md / FRAMEWORK_IMPROVEMENTS.md — OPTIMIZER-owned, append-only
#   across the WHOLE run like JOURNAL.md: process meta-learning and cross-run framework
#   feedback, neither of which a per-iteration journal entry covers. Same
#   accumulate-across-the-run mechanic as JOURNAL.md, no framework RESULT stamp (that
#   is journal-specific) — see ``_seed_accumulator``/``_fold_accumulator``.

# INSIGHTS.md is not seeded, folded or advertised by core: its lessons belong in the
# journal entry, under the RESULT that measures them, and the journal's summary is the
# framework-written index (``_journal_index``). The template below is the text older run
# dirs hold in their INSIGHTS.md; the dashboard uses it to flag an untouched one, and the
# file name stays in every skip/hash-ignore list so those run dirs read the same.
_INSIGHTS_MARK = "<!-- cap-evolve:insights-append-below -->"
_INSIGHTS_SEED = (
    "# INSIGHTS — summarized, verified findings (accumulate across the whole run)\n\n"
    "The JOURNAL is your per-iteration diary; THIS file is the distilled, VERIFIED "
    "takeaway a future iteration should read instead of re-reading the whole journal "
    "or old sessions/traces. Update it whenever you have a genuinely NEW, confirmed "
    "finding (an accepted/rejected RESULT counts as confirmation; a guess does not) — "
    "not every iteration needs a new entry. Structure each addition as:\n\n"
    "    ## <task or mechanism name>\n"
    "    - What worked (confirmed by a RESULT, cite the candidate id):\n"
    "    - What didn't (confirmed by a RESULT, cite the candidate id):\n"
    "    - Promising but not yet tried:\n"
)

_META_INSIGHTS_MARK = "<!-- cap-evolve:meta-insights-append-below -->"
_META_INSIGHTS_SEED = (
    "# META-INSIGHTS — about the optimization PROCESS itself (this run)\n\n"
    "Not about the capability — about HOW this run is searching for it: which "
    "strategies/edit classes/algorithms are helping vs stalling, and what to try "
    "next iteration. Update at the end of the run at minimum; sooner if a plateau "
    "or a clear strategy shift is worth recording now. Structure each addition as:\n\n"
    "    ## Iteration <id> (or 'run so far')\n"
    "    - Strategy tried, and whether it moved val (cite LEDGER rows):\n"
    "    - Plateau/stall signal, if any, and the lever switched to:\n"
    "    - What to try next iteration:\n"
)

_FRAMEWORK_IMPROVEMENTS_MARK = "<!-- cap-evolve:framework-improvements-append-below -->"
_FRAMEWORK_IMPROVEMENTS_SEED = (
    "# FRAMEWORK-IMPROVEMENTS — suggestions for cap-evolve itself (cross-run)\n\n"
    "NOT about this capability or this run's result — about what cap-evolve the "
    "FRAMEWORK should change so FUTURE runs (any capability, any project) go better: "
    "a confusing prompt section, a missing tool, a file you wished existed, a gate "
    "that felt wrong. Optional most iterations; add an entry whenever something "
    "about the framework itself (not the task) got in your way or surprised you.\n"
)


def _seed_accumulator(workdir: Path, run_dir: RunDir, *, filename: str, seed: str,
                      mark: str) -> None:
    """Generic ``_seed_journal``: copy a run-level, whole-run accumulator file into
    the workdir with its marker re-appended, ready for the optimizer to append below."""
    run_file = run_dir.root / filename
    try:
        text = run_file.read_text(encoding="utf-8") if run_file.exists() else seed
    except Exception:  # noqa: BLE001
        text = seed
    text = text.replace(mark, "").rstrip() + "\n\n" + mark + "\n"
    (workdir / filename).write_text(text, encoding="utf-8")


def _fold_accumulator(workdir: Path, run_dir: RunDir, *, filename: str, seed: str,
                      mark: str) -> None:
    """Generic ``_reconcile_journal`` minus the framework RESULT stamp: fold whatever
    the optimizer appended below the marker back into the run-level accumulator file.

    Unlike JOURNAL.md, an empty tail here is NOT escalated — a summarized-insights
    file legitimately has nothing new to add most iterations (see the seed text)."""
    path = workdir / filename
    if not path.exists():
        return
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return
    tail = (text.split(mark, 1)[1] if mark in text else "").replace(mark, "").strip()
    if not tail:
        return
    run_file = run_dir.root / filename
    try:
        base = run_file.read_text(encoding="utf-8") if run_file.exists() else seed
    except Exception:  # noqa: BLE001
        base = seed
    base = base.replace(mark, "").rstrip()
    if tail in base:  # already recorded — do not duplicate
        return
    try:
        run_file.write_text(base + "\n\n" + tail + "\n", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        run_dir.log_event("optimizer_context_warning", what=filename, error=str(e)[:300])


_ACCUMULATORS = (
    ("META_INSIGHTS.md", _META_INSIGHTS_SEED, _META_INSIGHTS_MARK),
    ("FRAMEWORK_IMPROVEMENTS.md", _FRAMEWORK_IMPROVEMENTS_SEED, _FRAMEWORK_IMPROVEMENTS_MARK),
)


_PROCESS_SEED = (
    "# PROCESS — what I did this iteration (explainability; REQUIRED)\n\n"
    "Fill this in as you work. It is the human-readable record of HOW this iteration was "
    "done and is snapshotted with the candidate, so anyone — and the next iteration via "
    "./prior_iterations/ — can see your reasoning. Be concrete.\n\n"
    "## Ranked issue list (clusters by # failing tasks × trials, biggest first)\n"
    "Re-cluster ALL of the current champion's failures every round, not just last round's. "
    "agent-optimize's commit.py refuses a header-only table "
    "(--missing-ranked-issues-justification is the escape hatch).\n"
    "| rank | cluster | tasks | shared root cause | tag (KNOWLEDGE / BEHAVIORAL / CAPABILITY-GAP) | planned change class |\n"
    "| --- | --- | --- | --- | --- | --- |\n\n"
    "## Changes made this iteration (one row per edit — aim for MULTIPLE classes, incl. a NEW tool when a cluster needs one)\n"
    "| cluster | edit class | file / tool | what & why it generalizes | protects passing? |\n"
    "| --- | --- | --- | --- | --- |\n\n"
    "## Verify-the-fix (one line per change: the trace it targets → what the guard/computation/new-tool now does on those exact inputs)\n"
    "- \n\n"
    "## Process & features used\n"
    "- Subagents / worktrees / parallel features used (or: \"serial fallback because …\"):\n"
    "- Prior iterations I read from ./prior_iterations/ + ./RUNMAP.md (which, and what I learned):\n\n"
    "## Good things to PRESERVE (do not let a future iteration undo these)\n"
    "- \n\n"
    "## Deliberately skipped (cluster + why — already-passing / needs gold / infra noise)\n"
    "- \n\n"
    "---\n\n"
    "# DIAGNOSIS.json — machine-readable diagnosis (REQUIRED under agent-optimize)\n\n"
    "In addition to PROCESS.md, write a DIAGNOSIS.json file to make your diagnosis "
    "machine-readable for the dashboard and graph.jsonl (cluster_ids/subset). agent-optimize's "
    "commit.py refuses a decision without one (--missing-diagnosis-justification is the escape "
    "hatch); for other algorithms it is optional, and if absent the dashboard will "
    "parse PROCESS.md tables when present, or show only outcome data.\n\n"
    "The schema:\n"
    "```json\n"
    "{\n"
    '  "candidate": "cand_NNNN",\n'
    '  "headline": "Brief summary of this iteration\'s strategy",\n'
    '  "clusters": [\n'
    '    {"id": "A", "name": "Short cluster name",\n'
    '     "detail": "Root cause explanation", "tasks": ["task-id", ...],\n'
    '     "scope": "BOUNDED|WIDESPREAD|SYSTEMIC", "latent": false,\n'
    '     "tag": "KNOWLEDGE|BEHAVIORAL|CAPABILITY-GAP"}\n'
    "  ],\n"
    '  "edits": [\n'
    '    {"id": "E1", "title": "What this edit does",\n'
    '     "files": ["prompt.md"], "lever": "CONTRACT|KNOWLEDGE|BEHAVIORAL|...",\n'
    '     "clusters": ["A"], "blast_radius": "BOUNDED|MODERATE|WIDE",\n'
    '     "verified": "How you tested it"}\n'
    "  ],\n"
    '  "skipped": [{"title": "What was skipped", "reason": "Why"}],\n'
    '  "techniques": ["technique 1", "technique 2"]\n'
    "}\n"
    "```\n\n"
    "Validation is advisory only and never blocks an iteration. Warnings are recorded when:\n"
    "- A task ID in clusters[].tasks is not in the val split\n"
    "- An edit references a cluster ID that does not exist\n"
    "- An edit references a file that does not exist in the candidate\n"
)


# State/handover files that are NOT part of the capability — excluded from any
# capability diff (kept in one place; mirrors dashboard._DIFF_SKIP).
_CAP_DIFF_SKIP = {"INSTRUCTIONS.md", "MEMORY.md", "STATE.md",
                  "LEDGER.md", "JOURNAL.md", "PROCESS.md", "RUNMAP.md",
                  "INSIGHTS.md", "META_INSIGHTS.md", "FRAMEWORK_IMPROVEMENTS.md"}


def _capability_files(d: Path) -> dict[str, str]:
    """Read a candidate snapshot's capability files (text), skipping injected scratch.

    Same source + skip-list the dashboard's ``build_diffs`` uses, so a diff built here
    shows only the real capability edit (not trajectories/guidance/state files)."""
    out: dict[str, str] = {}
    if not d.exists():
        return out
    for f in sorted(d.rglob("*")):
        if not f.is_file():
            continue
        rel = str(f.relative_to(d))
        top = rel.split("/", 1)[0]
        if rel in _CAP_DIFF_SKIP or top in NON_CAPABILITY_DIRS:
            continue
        try:
            out[rel] = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
    return out


def _diff_capabilities(parent_dir: Path, cand_dir: Path, *, max_chars: int = 8000,
                       context: int = 2) -> str:
    """Unified diff of capability files between a parent and candidate snapshot.

    ``context`` is the diff's ``n``. Footprint detection asks for a wide one: an edit inside a
    function body (a docstring rewrite, say) names no surface on its own changed lines, and the
    only place its enclosing definition appears is a context line — ``difflib`` does not fill
    in the ``@@`` section label the way git does."""
    import difflib
    pf, cf = _capability_files(parent_dir), _capability_files(cand_dir)
    blocks: list[str] = []
    for path in sorted(set(cf) | set(pf)):
        a = pf.get(path, "").splitlines()
        b = cf.get(path, "").splitlines()
        if a == b:
            continue
        diff = "\n".join(ln for ln in difflib.unified_diff(
            a, b, fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=context))
        if diff.strip():
            blocks.append(diff)
    text = "\n".join(blocks)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... (truncated)"
    return text


def _parent_map(run_dir: RunDir) -> dict[str, str]:
    """Map each candidate id -> the parent id it was forked from, from ``step`` events.

    Falls back to "seed" for any candidate whose parent is unknown. Best-effort: an
    unreadable/absent events log yields an empty map."""
    parent_of: dict[str, str] = {}
    try:
        if not run_dir.events_path.exists():
            return {}
        for line in run_dir.events_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("kind") == "step" and rec.get("candidate"):
                parent_of[str(rec["candidate"])] = str(rec.get("parent") or "seed")
    except Exception:  # noqa: BLE001
        return parent_of
    return parent_of


def _per_task_rewards(run_dir: RunDir, tag: str, split: str = "val") -> dict[str, float]:
    """Per-task mean reward for ``tag``, rebuilt from persisted rollouts.

    Reuses the canonical ``split_result_from_rollouts`` so scores match the loop
    exactly (the same read the dashboard's ``_per_task_from_rollouts`` uses).
    Returns {} when no rollouts were persisted for this tag."""
    try:
        sr = split_result_from_rollouts(run_dir, _evaluator_tags(run_dir, tag, split), split)
    except Exception:  # noqa: BLE001
        return {}
    return {pt["task_id"]: float(pt.get("reward", 0.0)) for pt in (sr.per_task or [])}


def _evaluator_tags(run_dir: RunDir, tag, split: str):
    """``tag`` itself, plus (pooled runs) the P2 evaluator's tags for that candidate on ``split``
    (``r000__<cid>__rung1_0`` ...), so per-task views of a pooled run are not empty."""
    if split != "feedback" or not isinstance(tag, str):
        return tag
    d = run_dir.rollout_dir(split)
    pat = re.compile(r"^r\d{3}__" + re.escape(tag) + r"__")
    tags = {tag}
    for f in d.glob("*.json") if d.is_dir() else []:
        m = re.match(r"^.+?__(?P<tag>r\d{3}__.+)__t\d+\.json$", f.name)
        if m and pat.match(m.group("tag")):
            tags.add(m.group("tag"))
    return sorted(tags)


def move_is_resolved(par: float, cand: float,
                     par_se: float = 0.0, cand_se: float = 0.0,
                     eps: float = 1e-9) -> bool:
    """Did this task's reward move by more than its own measurement error can explain?

    THE one resolution bar behind every per-task broke/fixed/regressed claim the framework
    makes — ``_candidate_task_impact`` (LEDGER.md + the journal RESULT stamp),
    ``gate_check.regressions`` (the round table's diagnosis list), ``measure.py``'s sealed
    seed→best movement, and ``spend.py``'s "don't regress task X" check. It lives here, once,
    because four copies of a bar is how three of them stayed at ``1e-9`` while one was fixed.

    ``2·SE`` of the PAIRED per-task difference (the two sides' per-task SEs in quadrature) —
    the same "smallest resolvable effect" the gate reports for the split mean, applied per
    task. Below it, the move is inside the noise of measuring the task twice and asserting
    the edit caused it is a fabrication: on run_finalrun6 a 1.0 → 0.9 move at 10 trials (ONE
    flipped rollout) was stamped a behavioural break, byte-identical code got different
    broke/fixed labels across two measurements, and the optimizer spent three rounds
    reasoning about the phantom regression — including on a docstring-only edit that cannot
    change behaviour at all.

    ``eps`` is the floor, so a run at one trial per task — where every per-task SE is 0 and
    the single draw is all the evidence there is — classifies exactly as it always did.
    """
    import math
    return abs(cand - par) > max(2.0 * math.sqrt(par_se ** 2 + cand_se ** 2), eps)


def _per_task_stderr(run_dir: RunDir, tag: str, split: str = "val") -> dict[str, float]:
    """Per-task standard error over trials for ``tag`` (σ/√T), rebuilt from rollouts.

    The same numbers the gate's variance already rests on — ``Score.stderr``, computed by
    ``aggregate_scores`` from the per-trial rewards — so the broke/fixed bar below is
    derived from this run's own measured noise and carries no benchmark-specific constant.
    ``{}`` when no rollouts were persisted; a single-trial tag yields 0.0 per task, which
    is correct: at one trial there is no variance estimate and the one draw is all the
    evidence there is."""
    try:
        sr = split_result_from_rollouts(run_dir, _evaluator_tags(run_dir, tag, split), split)
    except Exception:  # noqa: BLE001
        return {}
    return {pt["task_id"]: float(pt.get("stderr") or 0.0) for pt in (sr.per_task or [])}


def paired_se_floor(run_dir: RunDir, cid: str, parent_id: str, tasks, n_total: int,
                    split: str = "val") -> float:
    """Lower bound on the paired SE implied by PER-TASK trial noise: √Σ(σ²par+σ²cand) / n.

    The paired gate estimates its SE from the cross-task SPREAD of the delta vector, which
    quietly assumes each per-task delta is itself measured precisely. On a footprint-restricted
    vector that assumption breaks: run_finalrun6's cand_7 restricts to 4 tasks whose deltas are
    {0, +0.1, 0, +0.1}; the spread of those four numbers is small, so the gate read SE 0.0046
    and ACCEPTED — on two moves of one flipped rollout each, the very moves
    ``move_is_resolved`` refuses to call real. Without this floor the two halves of this change
    contradict each other: the ledger says ``unresolved``, the gate says ``significant``. With
    it, cand_7's bar is 0.0113 against a Δ̄ of +0.0067 and it correctly rejects.

    ``tasks`` are the in-footprint task ids and ``n_total`` the full (zero-padded) vector
    length, so the result is on the same split scale as the Δ̄ it bounds. Returns 0.0 — no floor
    — when no per-task SEs exist, e.g. a single-trial run, where there is no variance estimate
    to build one from and the cross-task spread is all there is."""
    import math

    par_se = _per_task_stderr(run_dir, parent_id, split)
    cand_se = _per_task_stderr(run_dir, cid, split)
    if not par_se and not cand_se:
        return 0.0
    total = sum(par_se.get(str(t), 0.0) ** 2 + cand_se.get(str(t), 0.0) ** 2 for t in tasks)
    return math.sqrt(total) / n_total if n_total else 0.0


def _candidate_task_impact(run_dir: RunDir, cid: str, split: str = "val",
                           parent_of: dict | None = None) -> dict | None:
    """Per-task reward Δ of candidate ``cid`` vs its PARENT, from rollouts.

    Returns ``{"broke": [...], "fixed": [...], "unresolved": [...], "delta": float}``.
    ``broke`` are tasks that were PASSING (reward ≈ 1) under the parent and dropped
    MEASURABLY under the candidate; ``fixed`` are tasks that were failing under the parent
    and now pass. ``delta`` is the mean per-task reward change over shared tasks. Returns
    ``None`` when either side has no rollouts on disk (nothing to compare).

    "Measurably" is the whole point of the ``bar`` below, and it used to be missing: the
    test was ``> 1e-9``, so a task that went 1.0 → 0.9 because ONE of ten rollouts flipped
    was stamped a real behavioural break. That is not a hypothetical — on run_finalrun6,
    byte-identical code measured twice (cand_2 and its fresh-tag re-measurement cand_4) got
    DIFFERENT broke/fixed labels, and the optimizer reasoned from them: its journal spent
    three rounds re-deriving that "task 27" was noise after the label asserted a regression
    on structurally unrelated candidates, one of them a docstring-only edit that cannot
    change behaviour at all.

    So a move counts as broke/fixed only when it exceeds ``2·SE`` of its own per-task
    measurement (SE of the paired difference: the two sides' per-task SEs in quadrature —
    the same 2·SE "smallest resolvable effect" the gate reports for the split mean, applied
    per task). Sub-threshold movers are returned as ``unresolved``: they moved, the
    measurement cannot say whether the edit did it, and asserting causality either way is
    the thing that poisoned the reasoning. At one trial per task every SE is 0, the bar
    collapses to ``eps``, and the classification is exactly what it always was."""
    import math

    parent_of = parent_of if parent_of is not None else _parent_map(run_dir)
    parent_id = parent_of.get(cid, "seed")
    cand = _per_task_rewards(run_dir, cid, split)
    par = _per_task_rewards(run_dir, parent_id, split)
    if not cand or not par:
        return None
    shared = [t for t in cand if t in par]
    if not shared:
        return None
    cand_se = _per_task_stderr(run_dir, cid, split)
    par_se = _per_task_stderr(run_dir, parent_id, split)
    delta = sum(cand[t] - par[t] for t in shared) / len(shared)
    gcfg = gatecfg.GateConfig.for_run(run_dir)
    if gcfg.ledger_noise_guard:
        pooled = _pooled_task_rates(run_dir, cid, parent_id, split, cand, par)
        cand, par, n_min = pooled
        if n_min < gcfg.ledger_min_trials:
            flips = sorted(t for t in shared if abs(cand[t] - par[t]) > 1e-9)
            return {"broke": [], "fixed": [], "regressed": [], "improved": [], "values": {},
                    "unresolved": flips, "delta": delta, "parent": parent_id,
                    "causal": False, "n_min": n_min, "n_flips": len(flips),
                    "null_flips": round(null_flip_expectation(
                        [(cand[t] + par[t]) / 2.0 for t in shared], max(1, n_min)), 2),
                    "n_shared": len(shared)}
        shared = [t for t in shared if t in cand and t in par]
    return {**_classify_moves(par, cand, par_se, cand_se, shared),
            "delta": delta, "parent": parent_id}


def null_flip_expectation(rates, n: int) -> float:
    """Expected number of tasks whose two draws differ when BOTH sides are the same capability.

    For a binary outcome with success rate ``p`` and ``n`` trials per side, P(the two per-task
    means differ) = 1 - sum_k C(n,k)^2 p^(2k) (1-p)^(2(n-k)); at n=1 this is 2p(1-p). Two identical
    draws of one capability differ on roughly a quarter of the tasks, so a ledger that lists such
    flips as broke/fixed reports noise as causation."""
    total = 0.0
    for p in rates:
        p = min(1.0, max(0.0, float(p)))
        same = sum(math.comb(n, k) ** 2 * p ** (2 * k) * (1 - p) ** (2 * (n - k)) for k in range(n + 1))
        total += 1.0 - same
    return total


def _pooled_task_rates(run_dir: RunDir, cid: str, parent_id: str, split: str, cand: dict, par: dict):
    """Per-task rates pooled over EVERY draw of each side's capability hash (the evidence ledger),
    falling back to the tag's own rollouts. Returns ``(cand_rates, par_rates, min_draws_per_task)``."""
    def side(tag, fallback):
        try:
            h = eval_index.cap_hash(run_dir.candidate_dir(tag))
            cnt = eval_index.counts(run_dir, h, split)
        except Exception:  # noqa: BLE001
            cnt = {}
        rates = {t: s / n for t, (s, n) in cnt.items() if n}
        ns = {t: n for t, (s, n) in cnt.items() if n}
        for t, v in fallback.items():
            if t not in rates:
                rates[t], ns[t] = v, 1
        return rates, ns
    cr, cn = side(cid, cand)
    pr, pn = side(parent_id, par)
    shared = [t for t in cr if t in pr]
    n_min = min([min(cn[t], pn[t]) for t in shared] or [0])
    return cr, pr, n_min


def _classify_moves(par: dict, cand: dict, par_se: dict, cand_se: dict,
                    shared) -> dict:
    """Sort ``shared`` task ids into ``broke`` / ``fixed`` / ``regressed`` / ``improved`` /
    ``unresolved``. THE rule.

    Takes four ``{task_id: float}`` maps — the two sides' per-task rewards and their per-task
    SEs — so the two callers can reach it from different evidence and still be unable to
    disagree: ``_candidate_task_impact`` rebuilds them from persisted rollouts (for LEDGER.md
    and the journal RESULT stamp) and ``movement`` reads them off the ``SplitResult`` rows the
    gate already has in hand (for the gate's own step record). A run whose ledger says its
    accepted candidate broke nothing while its step record names a task is worse than either
    being wrong alone — and the comment on ``move_is_resolved`` is the history of what four
    copies of one bar does.

    ``broke`` requires the parent to have scored a FULL 1.0: "measured-and-passed, now
    doesn't". ``fixed`` is the mirror. A resolved move that crosses neither — the parent was
    below 1.0 and the candidate stays below it, the only kind of move a continuous reward
    (an LLM judge's 0-1 score, a partial-credit grader) usually makes — is ``regressed`` or
    ``improved`` by its sign. Without those two lists such a move landed in NO list: a
    0.70 → 0.32 drop on a judge-scored task read as "nothing regressed", and the journal told
    the optimizer to keep the batch that caused it. ``values`` holds ``[parent, candidate]``
    for every resolved mover, so a reader sees how far it moved. A sub-``2·SE`` mover is
    ``unresolved`` — it moved, the measurement cannot say the edit did it, and asserting
    causality either way is the thing that poisoned three rounds of reasoning on
    run_finalrun6. Callers that must not count MISSING data as movement filter by
    ``has_valid_trials`` before calling (see ``movement``).
    """
    eps = 1e-9
    broke, fixed, regressed, improved, unresolved = [], [], [], [], []
    values: dict = {}
    for t in sorted(shared):
        d = cand[t] - par[t]
        if abs(d) <= eps:
            continue
        if not move_is_resolved(par[t], cand[t], par_se.get(t, 0.0), cand_se.get(t, 0.0)):
            unresolved.append(t)
            continue
        values[t] = [par[t], cand[t]]
        if par[t] >= 1.0 - eps and d < 0:
            broke.append(t)
        elif par[t] < 1.0 - eps and cand[t] >= 1.0 - eps:
            fixed.append(t)
        elif d < 0:
            regressed.append(t)
        else:
            improved.append(t)
    return {"broke": broke, "fixed": fixed, "regressed": regressed, "improved": improved,
            "unresolved": unresolved, "values": values}


def _fmt_moves(impact: dict, key: str, limit: int, empty: str = "") -> str:
    """``task (0.70→0.32), …`` for one of ``impact``'s mover lists, ``empty`` when it has none."""
    vals = impact.get("values") or {}
    out = []
    for t in (impact.get(key) or [])[:limit]:
        v = vals.get(t)
        out.append(f"{t} ({v[0]:.2f}→{v[1]:.2f})" if v else str(t))
    return ", ".join(out) or empty


def movement(parent_per_task, cand_per_task) -> dict:
    """Which val tasks a candidate BROKE and FIXED versus its parent, at gate time.

    Returns ``{"broke": [...], "fixed": [...], "unresolved": [...], "n_shared": int}`` from
    the two sides' ``SplitResult.per_task`` rows — the data the gate already holds, so this
    costs nothing and needs no rollout re-read. ``n_shared`` is how many tasks BOTH sides
    validly measured, which is what separates "measured, broke nothing" from "there was
    nothing to compare"; a caller must not publish ``broke: []`` for the second.

    This exists because the gate decides on the MEAN and therefore accepts a candidate that
    TRADES tasks whenever the net is positive. That is not a hypothetical: run 36175707483's
    champion was accepted on a positive net while breaking a task against BOTH concurrent
    controls, and on the sealed 280-task split it came out 54 improved / 17 regressed with
    every sampled regression a 1.000 → 0.000. The signal existed at accept time and reached
    only LEDGER.md and the journal — never the ``step`` record the rest of the framework
    reads, so a mid-run trade was invisible unless you read the agent's prose.

    A task with NO VALID TRIAL on either side is DROPPED, not counted as broke. That is the
    same rule ``_paired_deltas`` applies and it exists for the same reason: an unscored task
    the parent passed looks exactly like the largest regression a candidate could cause, and
    a Docker Hub 429 storm once produced ``paired Δ̄=-0.6400`` out of infrastructure rather
    than content. Counting one as broke would hand ``gate_max_broke`` that failure mode —
    vetoing a good candidate while naming a task nobody ever ran.
    """
    par_rows = {str(pt.get("task_id")): pt for pt in (parent_per_task or [])
                if has_valid_trials(pt)}
    cand_rows = {str(pt.get("task_id")): pt for pt in (cand_per_task or [])
                 if has_valid_trials(pt)}
    shared = [t for t in cand_rows if t in par_rows]
    if not shared:
        return {"broke": [], "fixed": [], "regressed": [], "improved": [], "unresolved": [],
                "values": {}, "n_shared": 0}

    def _r(rows, t):
        return float(rows[t].get("reward", 0.0) or 0.0)

    def _se(rows, t):
        return float(rows[t].get("stderr") or 0.0)

    moves = _classify_moves({t: _r(par_rows, t) for t in shared},
                            {t: _r(cand_rows, t) for t in shared},
                            {t: _se(par_rows, t) for t in shared},
                            {t: _se(cand_rows, t) for t in shared},
                            shared)
    return {**moves, "n_shared": len(shared)}


def _pareto_metrics_kwargs(current_val: SplitResult, cand_val: SplitResult) -> dict:
    """``metrics_candidate``/``metrics_current``/their stderrs for ``gate.decide(mode="pareto")``.

    Hill-climb's per-iteration data (#684 item 8) has exactly one secondary objective
    on offer: per-task ``cost_usd`` (written by ``evaluate_candidate`` into each
    ``Score.raw``). Mean + between-task SE (``stats.stderr`` of the per-task costs) over the tasks BOTH
    sides validly measured — the term ``stats.combined_stderr`` is built on for reward,
    applied to cost instead. Any other declared objective name (e.g. ``latency``) is left for
    ``gate._resolve_pareto_objectives`` to refuse on its own (missing from these dicts),
    rather than fabricated here.

    Returns ``{}`` when either side has no usable cost data — a single-objective
    ``pareto`` config (``objectives: [{name: reward, ...}]`` only) never needs this, and a
    multi-objective one that declares something other than ``cost``/``latency``/``tokens``
    gets gate.py's own ``ParetoObjectiveError`` instead of a silently fabricated value.
    """
    def _costs(sr: SplitResult) -> list[float]:
        return [float(pt["raw"]["cost_usd"]) for pt in (sr.per_task or [])
                if has_valid_trials(pt) and (pt.get("raw") or {}).get("cost_usd") is not None]

    cand_costs, cur_costs = _costs(cand_val), _costs(current_val)
    if not cand_costs or not cur_costs:
        return {}
    return {
        "metrics_candidate": {"cost": stats.mean(cand_costs)},
        "metrics_current": {"cost": stats.mean(cur_costs)},
        "metrics_stderr_candidate": {"cost": stats.stderr(cand_costs)},
        "metrics_stderr_current": {"cost": stats.stderr(cur_costs)},
    }


def _journal_tail(workdir: Path) -> str:
    """The optimizer-authored text APPENDED below the journal marker this iteration.

    The harness seeds ``workdir/JOURNAL.md`` with the accumulated run journal ending in
    ``_JOURNAL_MARK``; the optimizer appends its new ``## Iteration …`` entry below it.
    This returns just that appended tail (trimmed), or "" when nothing was appended."""
    path = workdir / "JOURNAL.md"
    try:
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""
    if _JOURNAL_MARK in text:
        # Everything after the FIRST marker is the optimizer's new entry. Split on the
        # FIRST (not last) marker so a stray duplicate marker the optimizer may paste
        # inside its own entry doesn't truncate the entry to "".
        tail = text.split(_JOURNAL_MARK, 1)[1].strip()
    else:
        # Optimizer rewrote the file (no marker) — fall back to its last ## Iteration block.
        # Anchored per-line rather than on "\n## ": an agent-mode optimizer is not handed a
        # seeded journal to append to, so it writes a FRESH file that STARTS with its heading,
        # and a "\n## " search misses a heading at offset 0 — silently booking "(no handover
        # written by the optimizer)" for a handover that was in fact written.
        heads = list(re.finditer(r"(?m)^## ", text))
        tail = text[heads[-1].start():].strip() if heads else ""
    # Strip any marker the optimizer copied into its entry text.
    return tail.replace(_JOURNAL_MARK, "").strip()


_ITER_HEAD_RE = re.compile(r"(?m)^## Iteration\s+(\S+)")


def _split_journal_blocks(tail: str) -> list[str]:
    """Split a journal tail into its individual ``## ...`` blocks.

    N sibling candidates proposed in one shared session/workdir all start from the SAME
    workdir, so every sibling's snapshot ``JOURNAL.md`` tail holds ALL N candidates' ``##
    Iteration`` blocks, not just its own (#429). Splitting on the heading pattern
    ``_journal_tail``'s own fallback already uses lets callers fold in one candidate's
    block at a time instead of treating the whole multi-candidate tail as one unit."""
    if not tail.strip():
        return []
    heads = list(re.finditer(r"(?m)^## ", tail))
    if not heads:
        return [tail.strip()]
    return [tail[h.start():(heads[i + 1].start() if i + 1 < len(heads) else len(tail))].strip()
            for i, h in enumerate(heads)]


def pending_handover(workdir: Path, run_dir: RunDir, cid: str | None = None) -> str:
    """This candidate's own handover block ``_reconcile_journal`` would actually book — ""
    if none.

    Asking "is there a ## block in the workdir journal?" is not the same question: an agent
    whose next working copy is a COPY of the last one carries the previous round's entry along,
    and ``_reconcile_journal``'s dedup guard correctly refuses to book it twice — so a round
    that wrote no new handover can hold a stale one. Callers that report the answer back to the
    optimizer (``agent-optimize``'s ``commit.py``) must agree with what was booked, or the
    round most in need of the warning is the one that does not get it.

    ``cid``, when given, picks THIS candidate's block out of a multi-block tail (#429): first
    by heading id match (the optimizer is asked to head each block ``## Iteration <cid> —
    ...``), falling back to the first block not yet folded into the run-level journal — so a
    batch of siblings sharing one tail each get their own distinct block rather than all
    colliding on "already in base" after the first one is booked.
    """
    tail = _journal_tail(workdir).strip()
    if not tail:
        return ""
    run_journal = run_dir.root / "JOURNAL.md"
    base = (run_journal.read_text(encoding="utf-8") if run_journal.exists() else _JOURNAL_SEED)
    blocks = _split_journal_blocks(tail)
    if len(blocks) <= 1:
        return "" if tail in base else tail
    if cid is not None:
        for block in blocks:
            m = _ITER_HEAD_RE.match(block)
            if m and m.group(1) == cid:
                return "" if block in base else block
    for block in blocks:
        if block not in base:
            return block
    return ""


def _build_ledger(workdir: Path, run_dir: RunDir) -> None:
    """Write the FACTUAL, framework-owned LEDGER.md: one row per prior iteration with
    its outcome + the tasks it measurably broke/fixed. Deterministic — the measured record;
    the optimizer's own narrative lives in JOURNAL.md."""
    parent_of = _parent_map(run_dir)
    # Outcome per candidate from step events (accept/reject + val + parent).
    rows: list[dict] = []
    try:
        if run_dir.events_path.exists():
            for line in run_dir.events_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "step" and rec.get("candidate"):
                    rows.append(rec)
    except Exception:  # noqa: BLE001
        rows = []

    fb = feedback_split(run_dir)
    on_train = fb == "train"
    sfx = " on train" if on_train else ""
    table = ["| iter | candidate | parent | outcome | val | Δ vs parent | "
             f"broke{sfx} (were passing) | fixed{sfx} | regressed{sfx} (dropped, never passing) "
             f"| improved{sfx} (rose, still < 1) | unresolved{sfx} (moved < 2·SE) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    void: list[str] = []
    for i, rec in enumerate(rows, 1):
        cid = str(rec.get("candidate"))
        par = str(rec.get("parent") or "seed")
        outcome = "ACCEPT" if rec.get("accept") else "reject"
        # A step with no val was never measured (an invalid candidate, or an edit to a
        # sealed file). Calling that "reject" teaches the wrong lesson — the edit's IDEA
        # was never tested, only its execution was broken — so name it and say why.
        if rec.get("val") is None and str(rec.get("reason", "")).startswith("indecisive"):
            outcome = "not scored"
            void.append(f"- **{cid}**: {_hide_val_ids(run_dir, str(rec.get('reason')))[:600]}")
        val = rec.get("val")
        pval = rec.get("parent_val")
        d = (f"{val - pval:+.3f}" if isinstance(val, (int, float))
             and isinstance(pval, (int, float)) else "")
        imp = _candidate_task_impact(run_dir, cid, fb, parent_of=parent_of)
        if imp is None and on_train:
            # Only champions are run on train; a rejected candidate has the val verdict and nothing else.
            broke = fixed = regr = impr = unres = "—"
            imp = {}
        else:
            imp = imp or {}
            broke = "{" + ", ".join(str(t) for t in (imp.get("broke") or [])[:20]) + "}"
            fixed = "{" + ", ".join(str(t) for t in (imp.get("fixed") or [])[:20]) + "}"
            regr = "{" + _fmt_moves(imp, "regressed", 20) + "}"
            impr = "{" + _fmt_moves(imp, "improved", 20) + "}"
            unres = "{" + ", ".join(str(t) for t in (imp.get("unresolved") or [])[:20]) + "}"
        if imp.get("causal") is False:
            # Too few draws per task to call a move causal: counts against the null expectation only.
            broke = fixed = regr = impr = "n/a"
            unres = (f"{imp['n_flips']} tasks differ vs ~{imp['null_flips']:.0f} expected from "
                     f"re-measurement noise alone (n={imp['n_min']} trials/task; no causal claim)")
        vstr = f"{val:.3f}" if isinstance(val, (int, float)) else ""
        table.append(f"| {i} | {cid} | {par} | {outcome} | {vstr} | {d} | {broke} | {fixed} "
                     f"| {regr} | {impr} | {unres} |")
    if len(table) == 2:
        table.append("| — | (baseline only) | — | — | — | — | {} | {} | {} | {} | {} |")

    best = run_dir.best_id or "seed"
    text = (
        "# LEDGER — factual run record (framework-maintained; READ-ONLY)\n\n"
        "The measured record of every iteration: which candidate, its parent, whether the "
        "gate ACCEPTED it, the val reward + Δ, and the tasks it broke / fixed. Facts "
        "only — your own narrative, lessons, and refuted hypotheses go in JOURNAL.md. Use "
        "this to never re-introduce a change that broke a task, and to see which approaches "
        "the gate accepted vs rejected.\n\n"
        "`broke` / `fixed` / `regressed` / `improved` list only tasks whose move EXCEEDED 2·SE "
        "of its own per-task measurement error, so they are claims the measurement can "
        "support. `broke` / `fixed` cross a full 1.0 (passing → not, or the reverse); "
        "`regressed` / `improved` are the same measured drops and gains on a task that was "
        "not passing and still is not (parent → candidate reward shown) — on a 0-1 reward "
        "they are usually the whole story, and a regression there is as real as a break. "
        "A task that "
        "moved by less is in `unresolved`: it is NOT evidence the edit did anything to that "
        "task, in either direction, and must not be reasoned about as a regression or a "
        "win. Do not redesign an edit because a task appears there — re-measure it, or "
        "ignore it.\n\n"
        + ("Every candidate is judged on the held-out VAL split, whose per-task results are not "
           "shown to you: `val` and `Δ vs parent` are the val aggregates the gate decided on. The "
           "per-task columns are TRAIN: each accepted champion is run once on train and compared "
           "with its parent's train results. A rejected candidate is never run on train, so its "
           "row has the val verdict only (`—`).\n\n" if on_train else "")
        + "## Iterations\n" + "\n".join(table) + "\n\n"
        + ("## Not scored — fix the execution, keep the idea\n"
           "These candidates were never measured, so their reward says nothing. Correct the "
           "stated fault and retry the same idea; do not abandon it, and do not resubmit it "
           "unchanged.\n" + "\n".join(void) + "\n\n" if void else "")
        + f"## Current best: {best}\n"
    )
    (workdir / "LEDGER.md").write_text(text, encoding="utf-8")


_JOURNAL_INDEX_OPEN = "<!-- cap-evolve:journal-index (framework-generated, rebuilt every iteration) -->"
_JOURNAL_INDEX_CLOSE = "<!-- /cap-evolve:journal-index -->"
_JOURNAL_INDEX_RE = re.compile(re.escape(_JOURNAL_INDEX_OPEN) + r".*?" + re.escape(_JOURNAL_INDEX_CLOSE)
                               + r"\n*", re.S)
#: The machine-readable comment ``_reconcile_journal`` writes under every RESULT line.
_RESULT_STAMP_RE = re.compile(r"<!-- (\S+): (ACCEPTED|rejected|unresolved) val=(\S+) Δ=(\S+) -->")
_INDEX_HEADLINE_MAX = 120
#: How many of the newest entries the index tells the optimizer to read in full.
_INDEX_READ_LAST = 3


def _stamp_count(result_line: str, key: str) -> str | None:
    """Number of task ids in a RESULT line's ``key={...}`` list: "0" for "—" (empty), "unknown"
    when there was no per-task comparison, "n/a" for "n/a ...", None when the key is absent."""
    m = re.search(r"\b" + key + r"=\{([^}]*)\}", result_line)
    if not m:
        return None
    body = m.group(1).strip()
    if body in ("", "—"):
        return "0"
    if body.startswith("n/a"):
        return "n/a"
    if body == "unknown":
        return "unknown"
    return str(len([t for t in body.split(",") if t.strip()]))


def _journal_index(text: str) -> str:
    """One line per RESULT-stamped iteration in ``text`` (a run-level journal), oldest first.

    Every line is read off the framework's own RESULT stamp (verdict, val, Δ, fixed/broke
    counts) plus the headline of the ``## Iteration`` heading the optimizer wrote above it,
    so the summary carries only measured outcomes. Returns "" when there is no stamped
    entry yet. Only the optimizer's working copy gets the index (``_seed_journal``); the
    run-level file stays pure accumulated entries."""
    stamps = list(_RESULT_STAMP_RE.finditer(text))
    if not stamps:
        return ""
    lines = []
    prev_end = 0
    for n, m in enumerate(stamps, 1):
        cid, verdict, val, delta = m.groups()
        block = text[prev_end:m.start()]
        prev_end = m.end()
        heads = list(re.finditer(r"(?m)^## Iteration[ \t]+\S+[ \t]*(.*)$", block))
        headline = heads[-1].group(1).strip().lstrip("—–-:").strip() if heads else ""
        if len(headline) > _INDEX_HEADLINE_MAX:
            headline = headline[:_INDEX_HEADLINE_MAX - 1].rstrip() + "…"
        result = ""
        rpos = block.rfind("**RESULT (framework, measured):**")
        if rpos >= 0:
            result = block[rpos:]
        counts = {k: _stamp_count(result, k) for k in ("fixed", "broke", "regressed")}
        if counts["fixed"] in ("n/a", "unknown"):
            moved = f"per-task moves {counts['fixed']}"
        else:
            moved = " · ".join(f"{k} {c}" for k, c in counts.items() if c is not None)
        parts = [f"{n}. `{cid}`", f"{verdict.upper()} val={val} Δ={delta}"]
        if moved:
            parts.append(moved)
        if headline:
            parts.append(headline)
        lines.append(" · ".join(parts))
    last = len(stamps)
    first_full = max(1, last - _INDEX_READ_LAST + 1)
    read = (f"entry {last}" if first_full == last else f"entries {first_full}–{last}")
    return (f"{_JOURNAL_INDEX_OPEN}\n"
            "### Index (framework, from the RESULT stamps — one line per iteration, oldest first)\n\n"
            f"Read this index, then {read} in full. Open an older entry (search for its id) "
            "when its line touches your cluster, or when it was ACCEPTED and you are about to "
            "change what it added.\n\n"
            + "\n".join(lines) + f"\n{_JOURNAL_INDEX_CLOSE}\n")


def _with_journal_index(text: str) -> str:
    """``text`` (a run-level journal, no marker) with a freshly built index placed right
    before its first entry — after the seed header, so the reading instructions come first.
    Any index already in ``text`` is dropped first, so the copy never carries two."""
    text = _JOURNAL_INDEX_RE.sub("", text)
    index = _journal_index(text)
    if not index:
        return text
    first = re.search(r"(?m)^## ", text)
    if first is None:
        return text.rstrip() + "\n\n" + index
    return text[:first.start()] + index + "\n" + text[first.start():]


def _seed_journal(workdir: Path, run_dir: RunDir) -> None:
    """Copy the run-level append-only JOURNAL into the workdir (or seed it on iter 1).

    The run-level JOURNAL at ``run_dir.root/JOURNAL.md`` accumulates across ALL
    iterations (accepted and rejected). We copy it into the workdir so the optimizer
    reads the full handover history, with a framework index of every RESULT at the top of
    the entries (``_journal_index``); it appends its new entry below ``_JOURNAL_MARK``,
    and ``_reconcile_journal`` folds that back into the run-level file after the step."""
    run_journal = run_dir.root / "JOURNAL.md"
    if run_journal.exists():
        try:
            text = run_journal.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            text = _JOURNAL_SEED
    else:
        text = _JOURNAL_SEED
    # The run-level file holds ONLY accumulated entries (no marker). Append the marker
    # transiently here so the optimizer appends its new entry below it; the marker is
    # stripped again when we fold the entry back into the run-level file.
    text = text.replace(_JOURNAL_MARK, "").rstrip()
    try:
        text = _with_journal_index(text).rstrip()
    except Exception as e:  # noqa: BLE001 — the index is a reading aid; the journal must still be seeded
        run_dir.log_event("optimizer_context_warning", what="JOURNAL.md index", error=str(e)[:300])
    text = text + "\n\n" + _JOURNAL_MARK + "\n"
    (workdir / "JOURNAL.md").write_text(text, encoding="utf-8")


def _reconcile_journal(workdir: Path, run_dir: RunDir, cid: str, *,
                       accepted: bool, val: float | None, delta: float | None,
                       reason: str | None = None, indecisive: bool = False) -> None:
    """Fold the optimizer's newly-appended journal entry into the run-level JOURNAL,
    stamped with the framework's measured outcome. Append-only at the run level so the
    handover truly accumulates across accepted AND rejected iterations.

    ``val``/``delta`` are None for an iteration that never bought a val eval (gepa's
    minibatch-local reject) or whose measurement is void (an indecisive tamper step):
    the entry is still folded in, with "—" where the number would be.

    ``indecisive=True`` gets its own verdict, because the RESULT line is the one artifact
    written to stop the next iteration repeating a refuted idea — and a void measurement
    refutes nothing. Stamped as a rejection it read "REJECTED (champion unchanged) … its
    WHOLE batch was reverted; re-introduce only the edits that did NOT break a task above",
    telling the next iteration to redesign an edit that had never actually been judged. The
    correct next move for an unresolved edit is to RE-MEASURE it.

    A genuinely empty handover is still ESCALATED — logged as an
    ``optimizer_context_warning`` event, so an operator or the dashboard can see it
    happened — but the journal itself is no longer left contentless: every caller
    already carries a real, substantive ``reason`` (the same text that becomes the
    commit's ``--note``, confirmed rich in practice across every accept/reject this
    repo has produced), so that text is folded in as the entry's content instead of
    a placeholder that admits nothing was learned. This is a fallback, not a
    substitute for the optimizer's own reflection — it does not fire when the
    optimizer already wrote a real entry.
    """
    # ``pending_handover``, not ``_journal_tail``: ONE place decides whether this round has a
    # bookable handover, so what ``commit.py`` reports back to the optimizer cannot drift from
    # what is actually booked here.
    tail = pending_handover(workdir, run_dir, cid)
    run_journal = run_dir.root / "JOURNAL.md"
    base = run_journal.read_text(encoding="utf-8") if run_journal.exists() else _JOURNAL_SEED
    # Run-level file is pure accumulated entries — strip any marker before appending.
    base = base.replace(_JOURNAL_MARK, "").rstrip()
    # Framework-owned RESULT: the gate outcome + the tasks this candidate measurably
    # broke/fixed (vs its parent), folded VISIBLY into the journal so the next iteration
    # learns what actually worked/regressed from the narrative — not just a terse comment.
    fb = feedback_split(run_dir)
    impact = _candidate_task_impact(run_dir, cid, fb) or {}
    reason = _hide_val_ids(run_dir, reason)
    # "—" is an empty list; with no per-task comparison at all (one side has no rollouts, or a
    # rejected candidate under train feedback) the lists are UNKNOWN, and must not read as empty.
    none = "—" if impact else "unknown"
    broke = ", ".join(str(t) for t in (impact.get("broke") or [])[:30]) or none
    fixed = ", ".join(str(t) for t in (impact.get("fixed") or [])[:30]) or none
    regr = _fmt_moves(impact, "regressed", 30, none)
    impr = _fmt_moves(impact, "improved", 30, none)
    unres = ", ".join(str(t) for t in (impact.get("unresolved") or [])[:30]) or none
    if impact.get("causal") is False:
        broke = fixed = regr = impr = "n/a (too few trials per task for a causal claim)"
        unres = (f"{impact['n_flips']} tasks differ vs ~{impact['null_flips']:.0f} expected from "
                 f"re-measurement noise alone (n={impact['n_min']} trials/task)")
    if indecisive:
        verdict = "UNRESOLVED (not judged; champion unchanged)"
        guidance = (" — the measurement could not separate this edit from re-measurement noise, "
                    "so it is NOT evidence against the edit. Its batch was still reverted. To "
                    "resolve it, re-measure it under a FRESH tag (re-running the same tag "
                    "REPLACES its rollouts) or with more trials in ONE evaluation; do not "
                    "redesign it on this round's numbers, and do not re-derive it as a new idea.")
    elif accepted:
        verdict, guidance = "ACCEPTED (new champion)", (
            " — judged on val; `fixed`/`broke`/`improved`/`regressed` above compare its TRAIN results "
            "with its parent's."
            if fb == "train" else "")
    elif fb == "train":
        verdict = "REJECTED (champion unchanged)"
        guidance = (" — judged on the held-out val split, whose per-task results are not shown to you: "
                    "val/Δ above are the aggregates the gate decided on. A rejected candidate is never "
                    "run on train, so there is no per-task comparison for it. Weigh the aggregate and the "
                    "train failures you can see; do not guess at which val tasks moved.")
    elif impact.get("causal") is False:
        verdict = "REJECTED (champion unchanged)"
        guidance = (" — per-task movement at this many trials per task is within re-measurement noise, "
                    "so neither a regression nor a fix is claimed for any single task. Judge the "
                    "aggregate; do not redesign an edit because a task moved.")
    elif impact.get("broke") or impact.get("regressed"):
        # ``regressed`` counts as damage exactly like ``broke``: on a 0-1 reward a task that
        # never reached 1.0 cannot "break", so without it a measured 0.70 → 0.32 drop fell
        # through to the nothing-regressed branch below and the journal said to keep the batch.
        verdict = "REJECTED (champion unchanged)"
        guidance = (" — its WHOLE batch was reverted; re-introduce only the edits that did NOT "
                    "break or regress a task above, dropping/redesigning the ones that did.")
    elif impact:
        # Rejected with NOTHING regressed: the batch was not harmful, it just did not clear the
        # bar. The regression guidance is not merely unhelpful here, it is misdirection — it
        # says "drop nothing, redesign nothing" while inviting a rewrite of edits that were
        # just measured HELPING. Observed on a round stamped `Δ=+0.043 · fixed={2 tasks} ·
        # broke={—}`, rejected against a 0.048 threshold.
        verdict = "REJECTED (champion unchanged)"
        guidance = (" — no task measurably regressed: this batch did not clear the gate's "
                    "threshold, it did not do damage. So the lever is POWER or SIZE, not a "
                    "redesign — re-measure with more trials in ONE evaluation, or make the "
                    "effect bigger. Keep the edits that produced the `fixed`/`improved` tasks "
                    "above as your starting point; do not rewrite them on this round's numbers.")
    else:
        verdict = "REJECTED (champion unchanged)"
        guidance = (" — its WHOLE batch was reverted. No per-task comparison was available this "
                    "round (one side had no rollouts on disk), so `fixed`/`broke` above are "
                    "UNKNOWN rather than empty and this line cannot tell you which edit cost "
                    "you: attribute per-task before redesigning anything.")
    vs = f"{val:.3f}" if isinstance(val, (int, float)) else "—"
    ds = f"{delta:+.3f}" if isinstance(delta, (int, float)) else "—"
    stamp = (f"\n\n> **RESULT (framework, measured):** {verdict} · val={vs} "
             f"Δ={ds} · fixed={{{fixed}}} · broke={{{broke}}} · improved={{{impr}}} · "
             f"regressed={{{regr}}} · unresolved={{{unres}}} "
             f"(moved less than 2·SE of its own measurement — NOT evidence the edit touched "
             f"those tasks; do not redesign on them).{guidance}\n"
             f"<!-- {cid}: "
             f"{'unresolved' if indecisive else 'ACCEPTED' if accepted else 'rejected'} "
             f"val={vs} Δ={ds} -->")
    tail = tail.strip()
    raw_tail = _journal_tail(workdir).strip()
    if not tail and raw_tail:
        # Dedup guard: this candidate's own block (matched by ``pending_handover`` above) was
        # already folded into the run-level journal — typically a working copy CLONED from the
        # last round, still carrying THAT round's entry unchanged. Do NOT re-append it — that
        # would duplicate a prior iteration's entry under this cid. Not the empty-handover
        # escalation below either: an entry was written, just not by this round.
        if len(_split_journal_blocks(raw_tail)) > 1:
            # A multi-block tail (sibling candidates sharing one batch session/workdir, #429)
            # reaching this guard means every block was already booked by an earlier sibling —
            # log it so a genuine collision is never silent, even though nothing is discarded
            # here (pending_handover already gave each sibling its own distinct block).
            run_dir.log_event("journal_sibling_collision", what="JOURNAL.md", candidate=cid)
        tail = f"## Iteration {cid} — (duplicate handover; optimizer re-appended a prior entry unchanged)"
    elif not tail:
        # Confirmed data-loss bug (#400): the optimizer wrote no handover at all, and
        # this used to be accepted with no trace anywhere. Escalate — log it AND make
        # the journal entry itself unmissable — instead of a placeholder that reads
        # like ordinary content.
        run_dir.log_event("optimizer_context_warning", what="JOURNAL.md",
                          error="empty handover: optimizer wrote no ## Iteration entry",
                          candidate=cid)
        synthesized = (reason or "").strip()
        tail = (f"## Iteration {cid} — ⚠ EMPTY HANDOVER, framework-synthesized from the "
                "commit reason (the optimizer wrote no entry of its own — see the "
                "`optimizer_context_warning` event):\n" + synthesized) if synthesized else (
                f"## Iteration {cid} — ⚠ EMPTY HANDOVER (framework escalation)\n"
                "The optimizer wrote NO journal entry this iteration, and no commit "
                "reason was available to synthesize one from. This is a bug in the "
                "optimizer/session, not a normal outcome — see the "
                "`optimizer_context_warning` event in events.jsonl.")
    new = base + "\n\n" + tail + stamp + "\n"
    try:
        run_journal.write_text(new, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        run_dir.log_event("optimizer_context_warning", what="JOURNAL.md", error=str(e)[:300])


def record_iteration(run_dir: RunDir, workdir: Path, cid: str, *,
                     parent_id: str | None, accepted: bool, reason: str,
                     val: float | None = None, parent_val: float | None = None,
                     indecisive: bool = False, parents: list | None = None,
                     edit_kind: str | None = None, memory_skill: str | None = None,
                     cluster_ids: list[str] | None = None, subset: dict | None = None,
                     val_verified: bool = True, count_iteration: bool = True,
                     sealed: dict | None = None, **extra) -> None:
    """THE one place an iteration is recorded. EVERY algorithm ends its iteration here.

    Three things must happen exactly once per iteration, and they used to be
    open-coded per algorithm — so gepa, which bypasses ``run_step`` by design
    (``gepa._full_val_gate``), silently did none of them (#216, #224):

      1. charge the iteration against the budget (``update_spent``);
      2. write the canonical ``step`` event — the ONLY iteration record. Every
         consumer reads it: ``_parent_map`` / ``_build_ledger`` / ``_build_runmap``
         (so ``LEDGER.md`` / ``RUNMAP.md`` / ``prior_iterations/`` are populated for
         the optimizer, which the prompt tells it to read), the dashboard graph, the
         event stream, and the TUI;
      3. reconcile the run-level append-only ``JOURNAL.md`` with the handover entry
         the optimizer appended in ``workdir`` — otherwise ``_seed_journal`` discards
         it on the next iteration and the run has no handover history at all.

    Algorithm-specific detail (``focus``, ``epoch``, minibatch sums, …) stays on the
    algorithm's own events; pass anything that belongs on the iteration record itself
    through ``**extra``. ``val``/``parent_val`` are None when no full-val number was
    bought — never substitute a minibatch or screen reward, that field is the gated
    val reward the ledger and the dashboard's val curve read.

    ``indecisive=True`` leaves the stall counter untouched (the candidate was never
    validly judged, so it is not evidence the optimizer ran out of ideas); the caller
    still logs its own ``step_indecisive`` with whatever detail it has.

    NOTE deliberately NOT here: ``snapshot``/``set_best``. Their correct arguments are
    algorithm-specific (run_step snapshots every candidate with ``_SNAPSHOT_IGNORE``,
    gepa only accepted ones) and they are not silently-droppable the way the three
    above were.

    A 4th thing happens here too: a ``graph.jsonl`` node (#435) — a pure VIEW over the
    ``step`` event just written plus whatever gate/screen artifacts already exist on
    disk for ``cid``, so every candidate this framework ever judges (agent-mode via
    ``commit.py``, or a deterministic algorithm via ``run_step``) gets exactly one DAG
    node with no separate plumbing per caller. ``parents`` defaults to ``[parent_id]``
    (an edit); pass 2+ ids for a merge node (#438's job to populate, not this one's).

    Under ``hc_feedback_split: train`` (``feedback_split(run_dir) == "train"``) the step event, the graph
    node and the handover carry no val task id: the ``broke``/``fixed`` lists in ``extra`` are dropped
    (``n_broke``/``n_fixed`` stay), the reason's id lists become counts (``_scrub_reason``), and the full
    detail (the lists, the raw reason, and ``sealed``'s extra per-task fields) goes to the sealed dir's
    ``steps.jsonl`` instead. Otherwise ``sealed`` is ignored and nothing changes.
    """
    reason = _seal_step_detail(run_dir, cid, parent_id, accepted, val, reason, extra, sealed)
    # A merge node round.py already recorded with 2+ parents keeps them even when the
    # committer did not repeat ``--parents`` (#438). A single-parent edit keeps the
    # commit-time parent, which is what the step event below records.
    if not parents:
        try:
            prior = graph_mod.latest_node(run_dir, cid) or {}
        except Exception:  # noqa: BLE001 — a log read must never break a run
            prior = {}
        if len(prior.get("parents") or []) > 1:
            parents = prior["parents"]
    if parents and len(parents) > 1:
        extra.setdefault("merge_of", list(parents))  # the dashboard's multi-parent edge
    run_dir.update_spent(iterations=1 if count_iteration else 0,
                         accepted=None if indecisive or not count_iteration else accepted,
                         best_val=val if accepted and val is not None and val_verified else None)
    # One explicit parent is the lineage the step names; the gate reference stays beside it.
    lineage = parents[0] if parents and len(parents) == 1 else parent_id
    if lineage != parent_id:
        extra.setdefault("gate_ref", parent_id)
    run_dir.log_event("step", candidate=cid, accept=accepted, reason=reason,
                      val=val, parent=lineage, parent_val=parent_val, **extra)
    resolve_memory(memory_skill).write_handover(
        run_dir, workdir, cid, accepted=accepted, val=val, parent_val=parent_val,
        reason=reason, indecisive=indecisive)
    try:
        graph_mod.append_node(
            run_dir, node_id=cid,
            parents=list(parents) if parents else [parent_id or "seed"],
            edit_kind=edit_kind, status="accepted" if accepted else "rejected",
            val_mean=val, note=reason, cluster_ids=cluster_ids, subset=subset,
            # Optimizer's self-reported edit classification (#665 workstream 4),
            # optional/nullable — passed through from commit.py via **extra.
            change_type=extra.get("change_type"))
    except Exception as e:  # noqa: BLE001 — a log write must never break a run
        run_dir.log_event("optimizer_context_warning", what="graph.jsonl", error=str(e)[:300])


def _prior_trajectories(run_dir: RunDir, cid: str, dst: Path) -> int:
    """Copy candidate ``cid``'s rollouts on the split the proposer may read into ``dst/trajectories/``.

    That split is ``feedback_split``: ``feedback`` under ``split_mode: pooled``, ``train`` under
    ``hc_feedback_split: train`` (only champions have train rollouts), else ``val``; confirm and test
    rollouts are never copied. Returns the number of files copied."""
    split = feedback_split(run_dir)
    vdir = run_dir.rollout_dir(split)
    files = sorted(g for t in candidate_rollout_tags(run_dir, cid, split)
                   for g in vdir.glob(f"*__{t}__t*.json"))
    if not files:
        return 0
    tdir = dst / "trajectories"
    if tdir.exists():
        shutil.rmtree(tdir)
    tdir.mkdir(parents=True)
    for f in files:
        copy_rollout_for_optimizer(f, tdir / f.name)
    return len(files)


def _build_runmap(workdir: Path, run_dir: RunDir) -> None:
    """Write RUNMAP.md + copy every prior iteration's PROCESS.md, capability diff and its own
    trajectories on the proposer-visible split into ``workdir/prior_iterations/<cid>/``, so the
    optimizer can see how a rejected or accepted edit actually behaved, not only what it changed."""
    parent_of = _parent_map(run_dir)
    rows: list[dict] = []
    try:
        if run_dir.events_path.exists():
            for line in run_dir.events_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "step" and rec.get("candidate"):
                    rows.append(rec)
    except Exception:  # noqa: BLE001
        rows = []

    prior_root = workdir / "prior_iterations"
    traj_split = feedback_split(run_dir)
    table = ["| iter | candidate | parent | outcome | val | ./prior_iterations/<id>/ |",
             "| --- | --- | --- | --- | --- | --- |"]
    for i, rec in enumerate(rows, 1):
        cid = str(rec.get("candidate"))
        par = str(rec.get("parent") or "seed")
        outcome = "ACCEPT" if rec.get("accept") else "reject"
        val = rec.get("val")
        vstr = f"{val:.3f}" if isinstance(val, (int, float)) else ""
        # Copy this prior iteration's PROCESS.md + diff-vs-parent into the workdir.
        dst = prior_root / cid
        try:
            dst.mkdir(parents=True, exist_ok=True)
            proc = run_dir.candidate_dir(cid) / "PROCESS.md"
            if proc.is_file():
                shutil.copyfile(proc, dst / "PROCESS.md")
            diff = _diff_capabilities(run_dir.candidate_dir(par), run_dir.candidate_dir(cid))
            if diff.strip():
                (dst / "diff.patch").write_text(diff, encoding="utf-8")
            n_traj = _prior_trajectories(run_dir, cid, dst)
        except Exception as e:  # noqa: BLE001
            n_traj = 0
            run_dir.log_event("optimizer_context_warning",
                              what=f"prior_iterations/{cid}", error=str(e)[:300])
        present = [n for n in ("PROCESS.md", "diff.patch") if (dst / n).exists()]
        if n_traj:
            present.append(f"trajectories/ ({n_traj} {traj_split} trials)")
        have = " + ".join(present) if present else "(none)"
        table.append(f"| {i} | {cid} | {par} | {outcome} | {vstr} | {have} |")
    if len(table) == 2:
        table.append("| — | (no prior iterations yet) | — | — | — | — |")

    text = (
        "# RUNMAP — every prior iteration's working dir (read these before proposing)\n\n"
        "For each prior iteration, its artifacts are copied into "
        "`./prior_iterations/<candidate>/`:\n"
        "- `PROCESS.md` — what that iteration did (ranked issues, changes, verify-the-fix, process)\n"
        "- `diff.patch` — the EXACT capability edit it made vs its parent\n"
        f"- `trajectories/` — that candidate's OWN `{traj_split}` trials: how the agent actually "
        "behaved under the edit. For a rejected candidate, compare them with the parent's trials "
        "on the same tasks to see what the edit broke or failed to fix.\n"
        + ("  Only accepted champions are run on train, so a rejected candidate has no trajectories "
           "here; its `val` below is the aggregate the gate decided on.\n" if traj_split == "train" else "")
        + "\n"
        # Under train feedback there is no pointer to the live run dir: everything the proposer may read
        # (its parent's and the prior champions' train trials) is already copied into its working dir.
        + ("" if traj_split == "train" else
           f"The live run dir (read-only) is at `{run_dir.root}` if you need "
           "`rollouts/<split>/` traces or the git log.\n\n")
        + "\n".join(table) + "\n\n"
        "Before proposing, read the PROCESS.md + diff.patch of the prior iterations that "
        "targeted the SAME cluster you are about to work on — so you BUILD ON them rather "
        "than repeat a rejected or already-tried edit. Cross-reference LEDGER.md for which "
        "of them the gate accepted vs rejected, and JOURNAL.md for the lessons.\n"
    )
    (workdir / "RUNMAP.md").write_text(text, encoding="utf-8")


_PROCESS_PRIOR_LINE = "- Prior iterations I read from ./prior_iterations/ + ./RUNMAP.md (which, and what I learned):\n"


def _process_seed() -> str:
    """PROCESS.md template; without the history, the line asking what was read from it is dropped."""
    if history_enabled():
        return _PROCESS_SEED
    return (_PROCESS_SEED.replace(_PROCESS_PRIOR_LINE, "")
            .replace(", so anyone — and the next iteration via ./prior_iterations/ — can see your reasoning.",
                     ", so anyone can see your reasoning."))


_DIAG_HISTORY_BULLET = re.compile(
    r"- cross-check the run history \(LEDGER / prior iterations\) and skip any cluster whose\n"
    r"  fix was already tried and rejected — do not re-diagnose a refuted approach\.\n")


def _scrub_history_guidance(dst: Path) -> None:
    """History off: drop the one line of the staged diagnose skill that points at the run history."""
    if history_enabled():
        return
    f = Path(dst) / "SKILL.md"
    if f.is_file():
        f.write_text(_DIAG_HISTORY_BULLET.sub("", f.read_text(encoding="utf-8")), encoding="utf-8")


def history_enabled() -> bool:
    """``optimizer.ablation.history`` / env ``CAPEVOLVE_HISTORY`` (default on). Off removes the
    cross-iteration HISTORY from what the proposer sees (LEDGER, JOURNAL, RUNMAP, prior_iterations,
    the insights accumulators and the currently-passing block). PROCESS.md and the current-best
    trajectories stay. The gate, evaluator and scoring never read it."""
    from .optimizer_config import _env
    v = _env("history")
    return True if v is None else v


def seed_framework_memory(target: Path, run_dir: RunDir) -> list[str]:
    """Create every cross-iteration memory file the optimizer is TOLD to read, in ``target``.

    The set is exactly what ``_write_instructions_pointer`` and ``_augment_instructions``
    promise: ``LEDGER.md``, ``JOURNAL.md``, ``PROCESS.md``, ``RUNMAP.md`` +
    ``prior_iterations/<id>/``, and the two accumulators. All of them are pure functions
    of the run dir's ``step`` events and candidate snapshots, so this is idempotent and
    cheap to call again — which is why it can be the ONE place that guarantees the promise.

    It exists because the promise and the creation had drifted apart. The deterministic
    loops call ``_augment_instructions`` per iteration and get all of it; an agent-driven
    run reaches ``_write_instructions_pointer`` (via ``OptimizerContext.inject`` →
    ``_inject_native_skills``) and got the pointer alone. On run_finalrun6 the staged
    ``CLAUDE.md`` told the agent to read ``./LEDGER.md``, ``./PROCESS.md``, ``./RUNMAP.md``
    and ``./prior_iterations/<id>/`` while the working dir held only ``INSTRUCTIONS.md``,
    ``CLAUDE.md``, ``guidance/``, ``project/`` and ``trajectories/`` — and ``JOURNAL.md``'s
    own seed text points at ``./prior_iterations/<id>/diff.patch`` for each prior
    candidate's exact edit, a directory nothing ever created.

    Returns the names that now exist, so the caller writing the pointer can promise exactly
    those and nothing more. Best-effort per file: one unwritable file must not cost the rest.
    """
    target = Path(target)
    written: list[str] = []
    if not history_enabled():
        try:
            if not (target / "PROCESS.md").exists():
                (target / "PROCESS.md").write_text(_process_seed(), encoding="utf-8")
            written.append("PROCESS.md")
        except OSError as e:
            run_dir.log_event("optimizer_context_warning", what="PROCESS.md", error=str(e)[:300])
        return written
    for name, fn in (("LEDGER.md", _build_ledger), ("JOURNAL.md", _seed_journal),
                     ("RUNMAP.md", _build_runmap)):
        try:
            fn(target, run_dir)
            written.append(name)
        except Exception as e:  # noqa: BLE001
            run_dir.log_event("optimizer_context_warning", what=name, error=str(e)[:300])
    for filename, seed, mark in _ACCUMULATORS:
        try:
            _seed_accumulator(target, run_dir, filename=filename, seed=seed, mark=mark)
            written.append(filename)
        except Exception as e:  # noqa: BLE001
            run_dir.log_event("optimizer_context_warning", what=filename, error=str(e)[:300])
    try:
        if not (target / "PROCESS.md").exists():
            (target / "PROCESS.md").write_text(_PROCESS_SEED, encoding="utf-8")
        written.append("PROCESS.md")
    except OSError as e:
        run_dir.log_event("optimizer_context_warning", what="PROCESS.md", error=str(e)[:300])
    if (target / "prior_iterations").is_dir():
        written.append("prior_iterations/")
    return written


#: The files a workdir is promised — see ``seed_framework_memory``'s docstring for why.
_MEMORY_FILES = ("LEDGER.md", "JOURNAL.md", "RUNMAP.md", "PROCESS.md")


def ensure_framework_memory(target: Path, run_dir: RunDir) -> list[str]:
    """Defensive guard: seed ``target`` with the framework memory files IFF NONE of them
    exist yet, so a workdir built by any means other than the two call sites that already
    seed it (this harness's own materialize path, and ``host.py``'s ``_stage_context`` /
    ``commit.py``'s re-seed onto ``candidates/<best_id>/``) still gets them.

    SKILL.md step 2's own documented pattern — ``cp -r "$R/candidates/$BEST" "$R/work/$TAG"``
    — is neither of those call sites, so a driver following it literally copies whatever is
    (or is not) already under ``candidates/$BEST``. Confirmed live on run_20260922_154227:
    none of ``work/cand_1`` through ``work/cand_4`` had LEDGER.md/JOURNAL.md/RUNMAP.md/
    PROCESS.md — the bug this guards against is a workdir with ZERO of them, not one
    missing a single file.

    The "none exist" check (rather than "any exist", or an unconditional call) matters
    because ``seed_framework_memory`` is only idempotent about WHICH files exist — its
    actual content is freshly rebuilt every call, including overwriting ``JOURNAL.md`` with
    the run-level copy. A workdir the optimizer is actively working in normally already has
    JOURNAL.md (seeded at round start) with its own in-progress append below the marker, but
    may be missing some OTHER file for an unrelated reason; reseeding on "any missing" would
    silently discard that append. Reseeding only a virgin workdir (none of the files present)
    avoids that while still fixing the actual bug.
    """
    target = Path(target)
    if any((target / f).exists() for f in _MEMORY_FILES):
        return []
    return seed_framework_memory(target, run_dir)


def _run_ending_signal(run_dir: RunDir) -> str:
    """Tell the optimizer where this iteration sits against the run's budget.

    ``META_INSIGHTS.md``/``FRAMEWORK_IMPROVEMENTS.md`` are only required "at the end
    of the run", and with no signal of when that is, the optimizer reasonably ranks
    them below the REQUIRED ``PROCESS.md`` every iteration (issue #404 item 2: a real
    run left both empty). Everything below is read straight from ``run_dir.budget``/
    ``run_dir.spent`` — the same numbers ``spend.py`` reports — never guessed.
    """
    b, s = run_dir.budget, run_dir.spent
    this_iter = s.iterations + 1
    parts: list[str] = []
    iters_left = None
    if b.max_iterations:
        iters_left = max(b.max_iterations - this_iter, 0)
        parts.append(f"iteration {this_iter}/{b.max_iterations} ({iters_left} after this one)")
    if b.max_usd:
        parts.append(f"${s.total_usd:.2f}/${b.max_usd:.2f} spent "
                      f"({100 * s.total_usd / b.max_usd:.0f}%)")
    if b.max_metric_calls:
        parts.append(f"{s.metric_calls}/{b.max_metric_calls} rollouts used "
                      f"({100 * s.metric_calls / b.max_metric_calls:.0f}%)")
    if b.stall:
        parts.append(f"{s.stall}/{b.stall} consecutive rejects")
    if not parts:
        return ""

    is_last = (
        iters_left == 0
        or (b.max_usd and s.total_usd / b.max_usd >= 0.85)
        or (b.max_metric_calls and s.metric_calls / b.max_metric_calls >= 0.85)
        or (b.stall and s.stall + 1 >= b.stall)
    )
    status = "; ".join(parts)
    if is_last:
        return (
            f"## Run budget — THIS MAY BE YOUR LAST ITERATION ({status})\n"
            + ("Update `META_INSIGHTS.md` and `FRAMEWORK_IMPROVEMENTS.md` THIS iteration — "
               "there may be no next one to do it in.\n\n" if history_enabled() else "\n")
        )
    return f"## Run budget ({status})\n\n"


def _augment_instructions(instructions: str, workdir: Path, run_dir: RunDir) -> str:
    """Give the optimizer its cross-iteration files + a prompt pointer to each.

    Clean ownership (see the file-header comment near ``_JOURNAL_SEED``):
      - LEDGER.md  — framework-written facts (outcomes + per-task broke/fixed);
      - JOURNAL.md — optimizer-authored, append-only handover across the whole run;
      - PROCESS.md — optimizer-authored explainability, fresh each iteration;
      - RUNMAP.md + prior_iterations/ — framework manifest + copies of every prior
        iteration's PROCESS.md and capability diff (real prior-work-dir access).
      - META_INSIGHTS.md / FRAMEWORK_IMPROVEMENTS.md — optimizer-authored, append-only
        process / framework notes (see the comment near ``_META_INSIGHTS_MARK``).
    """
    seed_framework_memory(workdir, run_dir)

    if not history_enabled():
        return (f"{instructions}\n\n{_run_ending_signal(run_dir)}"
                "## Cross-iteration files in THIS working dir\n"
                "- `PROCESS.md` — EXPLAINABILITY (yours, REQUIRED this iteration): fill it in as you "
                "work (ranked issues, every edit + class, verify-the-fix, subagents/features used, "
                "what to preserve, what you skipped). It is snapshotted with your candidate.\n"
                f"- `{run_dir.rejected_path}` — ALREADY-REFUTED approaches (framework, read-only; JSON "
                "lines, one per rejected candidate with the gate's reason). Read it and make each "
                "proposal STRUCTURALLY different from what is in it.\n\n")

    pointer = (
        _run_ending_signal(run_dir)
        + "## Cross-iteration files in THIS working dir (clean ownership — read all)\n"
        "- `LEDGER.md` — FACTS (framework, read-only): every iteration's outcome + the tasks "
        "it MEASURABLY broke/fixed, plus the ones whose move was under 2·SE and so resolves "
        "nothing. Never re-introduce a change that broke a task; never redesign an edit "
        "because a task landed in `unresolved`.\n"
        "- `JOURNAL.md` — HANDOVER (yours, append-only across the whole run): read its "
        "framework INDEX (one line per prior iteration with its measured RESULT), the last few "
        "entries in full and any older entry the index shows is relevant, then APPEND your "
        "entry for this iteration below the marker line. Put every lesson in that entry — the "
        "framework stamps the RESULT that confirms or contradicts it right under it. Do NOT "
        "edit earlier entries. This is how you avoid repeating refuted ideas and hitting the "
        "same plateau.\n"
        "- `PROCESS.md` — EXPLAINABILITY (yours, REQUIRED this iteration): fill it in as you "
        "work (ranked issues, every edit + class, verify-the-fix, subagents/features used, "
        "what to preserve, what you skipped). It is snapshotted with your candidate.\n"
        "- `RUNMAP.md` + `./prior_iterations/<id>/` — every prior iteration's PROCESS.md + "
        "capability diff, copied in for you. Read the ones targeting your cluster BEFORE "
        "proposing, so you build on prior work instead of repeating it.\n"
        "- `META_INSIGHTS.md` — about the SEARCH PROCESS itself (yours, append-only): which "
        "strategies helped or stalled, what to try next. Update AT LEAST once, at the end of "
        "the run.\n"
        "- `FRAMEWORK_IMPROVEMENTS.md` — cross-run suggestions for cap-evolve ITSELF, not this "
        "task (yours, append-only, optional): what confused you or was missing about the "
        "framework. Update AT LEAST once, at the end of the run.\n"
        f"- `{run_dir.rejected_path}` — ALREADY-REFUTED approaches (framework, read-only; JSON "
        "lines, one per rejected candidate with the gate's reason). Read it and make each "
        "proposal STRUCTURALLY different from what is in it. Its sibling `history.jsonl` is "
        "the same record for accepts.\n"
    )
    return f"{instructions}\n\n{pointer}\n"


class MdFilesMemory(MemorySkill):
    """Default memory scheme: LEDGER/JOURNAL/PROCESS/RUNMAP + the two optimizer-owned
    accumulators (see the file-header comment near ``_JOURNAL_MARK``) — exactly the
    behavior every algorithm has always had, now reachable through the plug-in
    interface instead of only via bare module functions."""
    name = "md-files"

    def seed(self, workdir: Path, run_dir: RunDir) -> list[str]:
        return seed_framework_memory(workdir, run_dir)

    def augment_instructions(self, instructions: str, workdir: Path, run_dir: RunDir) -> str:
        return _augment_instructions(instructions, workdir, run_dir)

    def write_handover(self, run_dir: RunDir, workdir: Path, cid: str, *,
                       accepted: bool, val=None, parent_val=None, reason: str | None = None,
                       indecisive: bool = False) -> None:
        delta = (val - parent_val if isinstance(val, (int, float))
                 and isinstance(parent_val, (int, float)) else None)
        _reconcile_journal(workdir, run_dir, cid, accepted=accepted, val=val, delta=delta,
                           reason=reason, indecisive=indecisive)
        for filename, seed, mark in _ACCUMULATORS:
            _fold_accumulator(workdir, run_dir, filename=filename, seed=seed, mark=mark)


class WikiMemory(MemorySkill):
    """Wiki memory: weakness nodes + solution cards, extracted from the deprecated
    ``evograph`` algorithm's run-dir format per its own maintainer note (a memory
    FORMAT, not a search strategy — see ``skills/algorithms/evograph/SKILL.md``),
    now selectable independent of algorithm.

    Unlike ``md-files``, the optimizer writes ``wiki/`` itself at the run root's
    ABSOLUTE path, not into the per-iteration ``workdir`` — every iteration's working
    copy sees the same live tree, so nothing needs copying in or folding back, and
    ``write_handover`` has nothing to do.
    """
    name = "wiki"

    def seed(self, workdir: Path, run_dir: RunDir) -> list[str]:
        written: list[str] = []
        for sub in ("weaknesses", "solutions", "results"):
            (run_dir.root / "wiki" / sub).mkdir(parents=True, exist_ok=True)
        written.append("wiki/")
        try:
            _build_ledger(workdir, run_dir)
            written.append("LEDGER.md")
        except Exception as e:  # noqa: BLE001
            run_dir.log_event("optimizer_context_warning", what="LEDGER.md", error=str(e)[:300])
        # PROCESS.md (per-iteration explainability) is orthogonal to the handover
        # FORMAT — every memory scheme wants it, so it is seeded here too, not just
        # by md-files.
        try:
            if not (workdir / "PROCESS.md").exists():
                (workdir / "PROCESS.md").write_text(_PROCESS_SEED, encoding="utf-8")
            written.append("PROCESS.md")
        except OSError as e:
            run_dir.log_event("optimizer_context_warning", what="PROCESS.md", error=str(e)[:300])
        return written

    def augment_instructions(self, instructions: str, workdir: Path, run_dir: RunDir) -> str:
        self.seed(workdir, run_dir)
        wiki_root = run_dir.root / "wiki"
        pointer = (
            "## Cross-iteration memory: the WIKI (this run's memory_skill)\n"
            f"Write directly to the ABSOLUTE path `{wiki_root}` — never a relative copy "
            "inside this working dir, it must stay visible across every iteration.\n"
            "- `weaknesses/<slug>.md` — one file per known weakness (front matter: slug, "
            "status, tags, discovered_in_round, attacked_in_rounds, solved_in_round, "
            "affected_tasks, related). Read every existing one before proposing, so you "
            "build on or close a weakness instead of rediscovering it.\n"
            "- `solutions/<weakness-slug>/<sol-id>/{solution.md,changes.diff}` — a kept "
            "improvement for that weakness. Write one for any weakness you fix or "
            "materially improve this iteration.\n"
            "- `results/round-<N>.json` — this iteration's metrics.\n"
            "Full format + examples: `./guidance/memory-wiki/SKILL.md`.\n"
            "- `LEDGER.md` — FACTS (framework, read-only): every iteration's outcome + "
            f"which {'train' if feedback_split(run_dir) == 'train' else 'val'} tasks it measurably "
            "broke/fixed.\n"
        )
        return f"{instructions}\n\n{pointer}\n"

    def write_handover(self, run_dir: RunDir, workdir: Path, cid: str, **kwargs) -> None:
        pass  # the optimizer already wrote directly to wiki/ at the absolute path


MEMORY_SKILLS: dict[str, MemorySkill] = {"md-files": MdFilesMemory(), "wiki": WikiMemory()}


def resolve_memory(name: str | None) -> MemorySkill:
    """Look up a ``memory_skill`` name, falling back to the default (``md-files``)
    for an unset or unknown one — a run must never crash over a bad memory choice."""
    return MEMORY_SKILLS.get(str(name or "md-files").strip()) or MEMORY_SKILLS["md-files"]


def copy_rollout_for_optimizer(src, dst) -> None:
    """Copy one rollout file into an optimizer-visible dir, without the score metrics the
    adapter marked ``optimizer_hidden`` (diagnostics reported for evaluation that must not
    steer the search). The run dir's own file is untouched, so the dashboard, gate and
    reports still read them. A file that is not a rollout record (not JSON, no ``score``),
    or that carries no hidden metric, is copied byte for byte; usable as a ``copytree``
    ``copy_function``."""
    src, dst = Path(src), Path(dst)
    try:
        rec = json.loads(src.read_text(encoding="utf-8")) if src.suffix == ".json" else None
    except (OSError, UnicodeDecodeError, ValueError):
        rec = None
    sc = rec.get("score") if isinstance(rec, dict) else None
    metrics = sc.get("metrics") if isinstance(sc, dict) else None
    if not isinstance(metrics, list) or not any(
            isinstance(m, dict) and m.get("optimizer_hidden") for m in metrics):
        shutil.copyfile(src, dst)
        return
    sc["metrics"] = [m for m in metrics if not (isinstance(m, dict) and m.get("optimizer_hidden"))]
    try:
        dst.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    except UnicodeEncodeError:  # a lone surrogate (stored as a \udcxx escape) is not UTF-8: keep it escaped
        dst.write_text(json.dumps(rec, indent=2), encoding="utf-8")


def _copy_step_trajectories(adapter, run_dir: RunDir, workdir: Path, split: str,
                            tag: str | None = None) -> None:
    """Copy ONLY the current best/parent candidate's per-tag rollouts for ``split``
    into ``workdir/trajectories/`` — the single step the optimizer builds on.

    ``tag`` overrides which rollout tag counts as "the step the optimizer builds on".
    Algorithms whose parent is NOT the run's best (gepa samples a parent from its
    frontier and evaluates it on a minibatch) pass their own eval tag so the optimizer
    reads the traces of the candidate it is actually forking from.

    The run dir's ``rollouts/<split>/`` mixes the seed plus every accepted AND
    rejected candidate's trials, so copying it wholesale would make the optimizer
    analyze stale, irrelevant trajectories. We scope to the BEST candidate's tag
    (``rollouts/<split>/*__<best_id>__t*.json``) — the parent this iteration forks
    from. Fallbacks preserve the existing "always something to read" guarantee:
      1. per-tag rollout copy for the resolved best tag (preferred — scoped);
      2. if no best tag has rollouts yet, the ``seed`` tag;
      3. if neither exists on disk, the adapter's native trajectories dir (if any);
      4. as a last resort, the whole ``rollouts/<split>/`` dir.
    The per-tag copy is preferred even when the adapter returns a native dir, because
    the native dir generally cannot be scoped to one candidate.
    """
    dst = workdir / "trajectories"

    def _copy_tag(tag: str) -> bool:
        vdir = run_dir.rollout_dir(split)
        if not vdir.is_dir():
            return False
        # A P2 round names a candidate's F trials ``<round>__<cid>__<stage>``, never ``<cid>``
        # alone, so a bare-tag glob finds nothing for any candidate but the seed.
        tags = candidate_rollout_tags(run_dir, tag, split) or [tag]
        files = sorted(g for t in tags for g in vdir.glob(f"*__{t}__t*.json"))
        if not files:
            return False
        try:
            if dst.exists():
                shutil.rmtree(dst)
            dst.mkdir(parents=True, exist_ok=True)
            for f in files:
                copy_rollout_for_optimizer(f, dst / f.name)
            return True
        except Exception as e:  # noqa: BLE001
            run_dir.log_event("optimizer_context_warning",
                              what=f"trajectories/{tag}", error=str(e)[:300])
            return False

    # Resolve the best/parent candidate id from run state (the parent this step forks
    # from), falling back to the seed tag when no candidate has been accepted yet.
    best_id = None
    try:
        best_id = run_dir.best_id
    except Exception:  # noqa: BLE001
        best_id = None

    if split == "train" and feedback_split(run_dir) == "train":
        # hill-climb under ``hc_feedback_split: train``: the trajectories must be those of the candidate whose
        # train result the prompt's failure lists come from (``tag``, else the best). No silent fallback to
        # the seed or to another candidate's trials: a mismatch is logged and the dir is left empty.
        want = str(tag or best_id or "seed")
        if not _copy_tag(want):
            run_dir.log_event("optimizer_context_warning", what="trajectories",
                              error=f"no train rollouts for {want}; trajectories/ left empty (no fallback)")
        return
    if tag and _copy_tag(str(tag)):
        return
    if best_id and _copy_tag(str(best_id)):
        return
    if _copy_tag("seed"):
        return

    # Fallbacks: adapter native dir, then the whole rollouts/<split>/ — so there is
    # ALWAYS something for the optimizer to read.
    traj_src = None
    try:
        traj_src = adapter.trajectories(split)
    except Exception:  # noqa: BLE001 — never let optional context break a step
        traj_src = None
    if not traj_src:
        traj_src = run_dir.rollout_dir(split)
    try:
        traj_src = Path(traj_src)
        if traj_src.is_dir() and any(traj_src.iterdir()):
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(traj_src, dst, copy_function=copy_rollout_for_optimizer)
    except Exception as e:  # noqa: BLE001
        run_dir.log_event("optimizer_context_warning", what="trajectories", error=str(e)[:300])


def stage_capability_guidance(run_dir: RunDir, dest: Path, *, capabilities=None,
                              capability_sources=None, project_dir: Path | None = None) -> None:
    """Copy each declared capability's edit-space skill, any ``capability_sources``, and
    the diagnose (failure-clustering) skill VERBATIM into ``dest/guidance/``.

    Extracted out of ``_inject_optimizer_context`` (which calls this with
    ``dest=workdir``, the per-iteration optimizer/agent's ephemeral working dir) so
    ``baseline`` can call it a SECOND time with ``dest=run_dir.root`` — once, at baseline
    time, for EVERY run regardless of ``orchestration_mode``. Agent mode has no
    per-iteration optimizer-subprocess step to piggyback the deterministic path's
    materialization on, so without this a driving agent that never invokes
    ``agent-optimize/scripts/host.py`` (which stages its own copy into its workdir) gets
    no ``guidance/`` at all. Same files both times — never a re-authored copy.
    """
    caps = [c for c in (capabilities or []) if c]
    if caps:
        for c in caps:
            src = _skill_dir("capabilities", c)
            if not src.is_dir():
                continue
            try:
                dst = dest / "guidance" / c
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(
                    src, dst,
                    ignore=shutil.ignore_patterns("__pycache__", "scripts", "*.pyc"),
                )
            except Exception as e:  # noqa: BLE001
                run_dir.log_event("optimizer_context_warning", what=f"guidance/{c}", error=str(e)[:300])

    # capability_sources — supporting source files (data models / types the tools
    # import) copied VERBATIM into ./guidance/sources/<basename> so the optimizer can
    # write correct code against them. Paths resolve relative to the project dir;
    # missing files are tolerated.
    sources = [s for s in (capability_sources or []) if s]
    if sources:
        sdst = dest / "guidance" / "sources"
        for s in sources:
            try:
                sp = Path(s)
                if not sp.is_absolute() and project_dir is not None:
                    sp = Path(project_dir) / s
                if not sp.is_file():
                    continue
                sdst.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(sp, sdst / sp.name)
            except Exception as e:  # noqa: BLE001
                run_dir.log_event("optimizer_context_warning",
                                  what=f"guidance/sources/{s}", error=str(e)[:300])

    # the diagnose phase skill (the failure-clustering method) as local guidance.
    repo_root = Path(__file__).resolve().parents[2]
    diag_src = _skill_dir("phases", "diagnose")
    if diag_src.is_dir():
        try:
            dst = dest / "guidance" / "diagnose"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(
                diag_src, dst,
                ignore=shutil.ignore_patterns("__pycache__", "scripts", "*.pyc"),
            )
            _scrub_history_guidance(dst)
        except Exception as e:  # noqa: BLE001
            run_dir.log_event("optimizer_context_warning", what="guidance/diagnose", error=str(e)[:300])


def _inject_optimizer_context(adapter, run_dir: RunDir, workdir: Path, *, split: str,
                              capabilities=None, optimizer_name: str | None = None,
                              capability_sources=None, project_dir: Path | None = None,
                              tag: str | None = None, memory_skill: str | None = None) -> None:
    """Give the optimizer everything it needs to read, inside its own working dir.

    Copies, VERBATIM and without parsing:
      - the CURRENT BEST/PARENT candidate's per-tag trajectories for the most recent
        ``split`` eval into ``workdir/trajectories/`` — ONLY the step the optimizer
        builds on, not the seed + every rejected candidate (see ``_copy_step_trajectories``);
      - the selected capability skill(s) into ``workdir/guidance/<cap>/`` so the
        optimizer can read the full edit-space guidance + examples without leaving
        its dir;
      - any ``capability_sources`` files (data models / types the tools import) into
        ``workdir/guidance/sources/<basename>`` so the optimizer can write correct code;
      - the diagnose phase skill into ``workdir/guidance/diagnose/`` (the
        failure-clustering method);
      - the resolved optimizer's features reference into
        ``workdir/guidance/optimizer/<optimizer_name>.md`` (parallel-subagent
        capabilities etc.), when ``optimizer_name`` is known and the file exists.
    No benchmark assumptions: the trajectory directory may be any structure / format.
    """
    # 1) trajectories (verbatim) — ONLY the current best/parent candidate's tag for
    # this split, so the optimizer analyzes the step it builds on (not seed + every
    # rejected candidate mixed together). Always preserves the "something to read"
    # guarantee via per-tag fallback then the native dir.
    _copy_step_trajectories(adapter, run_dir, workdir, split, tag=tag)

    # 2, 2b, 3) capability skills + capability_sources + the diagnose skill, as local
    # guidance under ./guidance/ — shared with ``stage_capability_guidance`` so baseline
    # (which materializes the SAME files into the run dir root, once, regardless of
    # orchestration mode) never re-authors this copy.
    stage_capability_guidance(run_dir, workdir, capabilities=capabilities,
                              capability_sources=capability_sources, project_dir=project_dir)
    caps = [c for c in (capabilities or []) if c]

    repo_root = Path(__file__).resolve().parents[2]

    # 4) the resolved optimizer's features reference (parallel subagents etc.).
    if optimizer_name:
        ref_src = (_skill_dir("optimizers", "run-optimizer")
                   / "references" / f"{optimizer_name}.md")
        if ref_src.is_file():
            try:
                dst_dir = workdir / "guidance" / "optimizer"
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ref_src, dst_dir / f"{optimizer_name}.md")
            except Exception as e:  # noqa: BLE001
                run_dir.log_event("optimizer_context_warning",
                                  what=f"guidance/optimizer/{optimizer_name}", error=str(e)[:300])

    # 5) NATIVE per-agent skill injection. The capability + diagnose skills live under
    # ./guidance/ for every agent (above), but a headless coding-agent CLI loads skills
    # most reliably from the path it NATIVELY scans (e.g. claude-code .claude/skills/),
    # plus its always-on instructions file. Resolve the optimizer row and, when it
    # declares those paths, place the skills natively and write a pointer into the
    # instructions file. All best-effort: a missing registry / unknown agent just skips
    # native placement (./guidance/ still works).
    if optimizer_name:
        _inject_native_skills(run_dir, workdir, caps, repo_root, optimizer_name,
                              memory_skill=memory_skill)


def _inject_memory_skill_guidance(run_dir: RunDir, workdir: Path, memory_skill: str) -> None:
    """Copy the non-default ``memory_skill``'s own skill directory into
    ``workdir/guidance/memory-<name>/``, the same way capability/diagnose skills are
    copied — so ``wiki``'s pointer text ("full format: ./guidance/memory-wiki/SKILL.md")
    resolves to a real file instead of a promise. Best-effort: a missing skill dir
    just means the inline pointer text is all the optimizer gets."""
    src = _skill_dir("memory", memory_skill)
    if not src.is_dir():
        return
    try:
        dst = workdir / "guidance" / f"memory-{memory_skill}"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "scripts", "*.pyc"))
    except Exception as e:  # noqa: BLE001
        run_dir.log_event("optimizer_context_warning",
                          what=f"guidance/memory-{memory_skill}", error=str(e)[:300])


def _inject_native_skills(run_dir: RunDir, workdir: Path, caps, repo_root: Path,
                          optimizer_name: str, memory_skill: str | None = None) -> None:
    """Place capability + diagnose skills where ``optimizer_name`` natively discovers
    them, and write a pointer into its always-on instructions file.

    Reads ``skills/optimizers/registry.yaml`` for the per-row ``skills_dir`` /
    ``instructions_file`` fields. Wholly best-effort — any failure (missing registry,
    unknown agent, unreadable row) is logged and skipped so guidance/ remains the
    guaranteed channel.
    """
    try:
        reg_path = _optimizer_registry_path()
        if not reg_path.is_file():
            return
        try:
            from .specfile import read_yaml
            registry = read_yaml(reg_path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return
        row = (registry.get(optimizer_name) or {}) if isinstance(registry, dict) else {}
        if not isinstance(row, dict):
            return
        skills_dir = str(row.get("skills_dir") or "").strip()
        instructions_file = str(row.get("instructions_file") or "").strip()

        diag_src = _skill_dir("phases", "diagnose")
        ignore = shutil.ignore_patterns("__pycache__", "scripts", "*.pyc")

        # Native skills dir: copy each chosen capability skill + the diagnose skill.
        if skills_dir:
            native_root = workdir / skills_dir
            for c in [x for x in (caps or []) if x]:
                src = _skill_dir("capabilities", c)
                if not src.is_dir():
                    continue
                try:
                    dst = native_root / c
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst, ignore=ignore)
                except Exception as e:  # noqa: BLE001
                    run_dir.log_event("optimizer_context_warning",
                                      what=f"{skills_dir}/{c}", error=str(e)[:300])
            if diag_src.is_dir():
                try:
                    dst = native_root / "diagnose"
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(diag_src, dst, ignore=ignore)
                    _scrub_history_guidance(dst)
                except Exception as e:  # noqa: BLE001
                    run_dir.log_event("optimizer_context_warning",
                                      what=f"{skills_dir}/diagnose", error=str(e)[:300])

        # Always-on instructions file: write a short, generic, idempotent pointer block.
        if instructions_file:
            try:
                _write_instructions_pointer(workdir / instructions_file, skills_dir,
                                            run_dir=run_dir, workdir=workdir,
                                            memory_skill=memory_skill)
            except Exception as e:  # noqa: BLE001
                run_dir.log_event("optimizer_context_warning",
                                  what=f"instructions/{instructions_file}", error=str(e)[:300])
    except Exception as e:  # noqa: BLE001 — native placement must never break a step
        run_dir.log_event("optimizer_context_warning", what="native_skills", error=str(e)[:300])


_NATIVE_POINTER_MARK = "<!-- cap-evolve:native-skills -->"


#: The cross-iteration files the pointer describes, in the order it lists them, each with
#: the one-line brief the optimizer needs. Only entries whose file actually exists in the
#: working dir are written into the pointer — see ``_write_instructions_pointer``.
_POINTER_FILES = (
    ("LEDGER.md",
     "`./LEDGER.md` — FACTS (framework, read-only): every iteration's outcome + the tasks "
     "it measurably broke/fixed, and the ones whose move was too small to resolve. Never "
     "re-introduce a change that broke a task."),
    ("JOURNAL.md",
     "`./JOURNAL.md` — HANDOVER (yours, append-only across the whole run): read its "
     "framework INDEX (one line per prior iteration with its measured RESULT), the last few "
     "entries in full and any older entry the index shows is relevant, then APPEND your "
     "entry for this iteration below the marker line. Do not edit earlier entries. Each "
     "entry carries the framework's RESULT stamp under it."),
    ("PROCESS.md",
     "`./PROCESS.md` — EXPLAINABILITY (yours, REQUIRED this iteration): fill it in as you "
     "work. It is snapshotted with your candidate."),
    ("RUNMAP.md",
     "`./RUNMAP.md` + `./prior_iterations/<id>/` — every prior iteration's PROCESS.md, "
     "capability `diff.patch` and its own `trajectories/`, copied in for you. Read the ones "
     "targeting your cluster BEFORE proposing, so you build on prior work instead of repeating it."),
    ("META_INSIGHTS.md",
     "`./META_INSIGHTS.md` — about the SEARCH PROCESS itself (yours, append-only): which "
     "strategies helped or stalled, what to try next. Update at least once."),
    ("FRAMEWORK_IMPROVEMENTS.md",
     "`./FRAMEWORK_IMPROVEMENTS.md` — cross-run suggestions for cap-evolve ITSELF, not this "
     "task (yours, append-only, optional)."),
)


def _write_instructions_pointer(path: Path, skills_dir: str, *, run_dir=None,
                                workdir: Path | None = None,
                                memory_skill: str | None = None) -> None:
    """Write (or append) a short generic pointer block into the agent's instructions
    file, idempotently (keyed on a marker comment so it is not duplicated).

    Given ``run_dir`` + ``workdir`` it first CREATES the cross-iteration files it is about
    to name (through the chosen ``memory_skill``, default ``md-files``) and then lists
    only the ones that exist. Both halves matter: the promise used to be unconditional
    prose, so an agent-driven run was told to read four files and a directory that
    nothing on its path ever created. Tying the text to the filesystem means the pointer
    cannot drift back into promising a file again — if a file stops being created, it
    stops being named, instead of silently sending the optimizer to a dead path.
    """
    present = set()
    memory = resolve_memory(memory_skill)
    if run_dir is not None and workdir is not None:
        present = set(memory.seed(workdir, run_dir))
    existing = ""
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            existing = ""
    if _NATIVE_POINTER_MARK in existing:
        return
    skills_note = (f"the optimization skills are available natively under `{skills_dir}/` and "
                   if skills_dir else "the optimization skills are available under ")
    files_note = ""
    if memory.name == "md-files":
        listed = [brief for name, brief in _POINTER_FILES if name in present]
        if listed:
            files_note = ("Cross-iteration files in this directory (clean ownership) — read "
                          "all of these before you start:\n"
                          + "".join(f"- {b}\n" for b in listed))
    else:
        # Non-default memory scheme (e.g. wiki): its own pointer text fully replaces the
        # md-files listing above, since it describes a different set of files/paths.
        memo_note = memory.augment_instructions("", workdir, run_dir).strip() if (
            run_dir is not None and workdir is not None) else ""
        if memo_note:
            files_note = memo_note + "\n"
    # ``rejected.jsonl`` has always existed in the run dir and was never mentioned: it is the
    # run's own record of approaches already refuted, written by every algorithm, and an
    # optimizer that does not know about it re-proposes what the run has already paid to rule
    # out. Named by absolute path because it lives in the run dir, not the working dir.
    rejected_note = ""
    if run_dir is not None:
        rejected_path = getattr(run_dir, "rejected_path", None)
        if rejected_path is not None:
            rejected_note = (
                f"Already-refuted approaches: `{rejected_path}` (JSON lines, one per rejected "
                "candidate: its id, a one-line summary and the gate's reason). Read it and make "
                "each proposal STRUCTURALLY different from what is in it — a re-proposal of a "
                "refuted edit spends an iteration to learn what the run already knows. Its "
                "sibling `history.jsonl` is the same record for accepts.\n")
    block = (
        f"{_NATIVE_POINTER_MARK}\n"
        "## cap-evolve optimization task\n"
        "You are running as the edit proposer for a cap-evolve optimization iteration.\n"
        "Read `./INSTRUCTIONS.md` in this directory FIRST and follow it — it states the "
        "capability to improve, the failures to fix, and how your edit is judged.\n"
        f"For method/edit-space guidance, {skills_note}under `./guidance/` "
        "(capability skill(s) + the diagnose failure-clustering method).\n"
        + files_note + rejected_note
    )
    sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing + sep + block, encoding="utf-8")


def _tamper_step(run_dir: RunDir, *, cid: str, parent_id, workdir: Path,
                 report, current_val: SplitResult, optimizer_seconds: float,
                 opt_cost_usd: float, opt_tokens: int, optimizer_error,
                 kind: str = "integrity", event: str = "tamper_detected",
                 detail_key: str = "tamper", rejected=None,
                 memory_skill: str | None = None) -> dict:
    """An INDECISIVE step for a candidate that was never validly measurable.

    Two causes share this path: the candidate edited a protected file (integrity),
    or it is invalid by its own capability's rules (validation). Neither is a
    rejection at 0.0: the candidate was never validly measured, so recording a
    reward would poison the split mean and the paired gate. ``accepted=None``
    leaves the stall counter alone, ``set_best`` is never called, and the workdir
    is snapshotted for forensics so an operator can see exactly what was edited.

    Unlike an infrastructure outage, an invalid edit IS the optimizer's doing — so
    when ``rejected`` memory is supplied the reason is filed there, and the next
    iteration is told what it broke instead of repeating it.
    """
    reason = f"indecisive ({kind}): " + report.reason
    run_dir.log_event(event, candidate=cid, parent=parent_id,
                      report=report.to_dict(), reason=report.reason)
    if rejected is not None:
        rejected.add(cid, f"candidate {cid} (not scored: invalid)", _hide_val_ids(run_dir, reason), None)
    run_dir.snapshot(cid, workdir, ignore=_SNAPSHOT_IGNORE)  # forensics only — never best
    record_iteration(run_dir, workdir, cid, parent_id=parent_id, accepted=False,
                     reason=reason, val=None, parent_val=current_val.reward,
                     indecisive=True, memory_skill=memory_skill,
                     optimizer_seconds=round(optimizer_seconds, 2),
                     opt_cost_usd=round(opt_cost_usd, 6), opt_tokens=opt_tokens)
    run_dir.log_event("step_indecisive", candidate=cid, reason=_hide_val_ids(run_dir, reason))
    run_dir.record_spend_warnings()
    return {
        "candidate_id": cid,
        "accepted": False,
        # delta 0.0 keeps the GateDecision shape; there is no measurement to report.
        "decision": {"accept": False, "reason": reason, "delta": 0.0, "threshold": 0.0,
                     "indecisive": True},
        "candidate_val": None,      # NO reward — an unmeasurable run is missing data
        "parent_val": current_val.to_dict(),
        detail_key: report.to_dict(),
        "regressions": [],
        # An unmeasured step has no composition to report. The keys exist so every
        # ``run_step`` return has ONE shape, and are empty because nothing was scored —
        # not because the candidate was measured and traded nothing.
        "broke": [],
        "fixed": [],
        "optimizer_seconds": optimizer_seconds,
        "optimizer_usd": opt_cost_usd,
        "optimizer_tokens": opt_tokens,
        "optimizer_error": optimizer_error,
        "workdir": str(workdir),
    }


_MAX_CONSECUTIVE_EVAL_ERRORS = 3  # N candidates in a row that gave up -> the environment, not the candidates
_EVAL_RETRIES_PER_CANDIDATE = 1    # extra attempts on the SAME candidate before giving up on it
_EVAL_RETRY_BACKOFF_S = 0.5        # short pause before a retry (a transient error); x attempt number
_MAX_CONSECUTIVE_OPTIMIZER_ERRORS = 3  # optimizer calls in a row that raised -> the optimizer itself is broken


class OptimizerBroken(RuntimeError):
    """The optimizer failed ``_MAX_CONSECUTIVE_OPTIMIZER_ERRORS`` times in a row.

    Raised BEFORE finalize so the sealed test split is never spent on a seed that no
    optimizer ever changed."""


def note_optimizer_outcome(run_dir, cid: str, error) -> None:
    """Track consecutive optimizer failures; raise ``OptimizerBroken`` on the Nth.

    The streak lives on the in-memory run_dir object, so it is not kept across ``--resume``."""
    if not error:
        run_dir._consecutive_optimizer_errors = 0
        return
    streak = getattr(run_dir, "_consecutive_optimizer_errors", 0) + 1
    run_dir._consecutive_optimizer_errors = streak
    if streak >= _MAX_CONSECUTIVE_OPTIMIZER_ERRORS:
        msg = (f"the optimizer failed {streak} times in a row, so the run was stopped before "
               f"finalize (the test split was not scored). Last optimizer error: {error}")
        run_dir.log_event("optimizer_broken", candidate=cid, consecutive=streak,
                          error=str(error)[:500], error_full=str(error))
        raise OptimizerBroken(msg)


def raise_if_optimizer_never_ran(run_dir, steps: list[dict]) -> None:
    """A loop that ends with EVERY step a failed no-edit optimizer call (a run too short to reach the
    streak, e.g. ``max_iterations: 1`` gives 2 turns) must not go on to finalize and score test on the seed."""
    if steps and all(s.get("optimizer_error") and s.get("eval_error") == s.get("optimizer_error")
                     for s in steps):
        err = str(steps[-1]["optimizer_error"])
        run_dir.log_event("optimizer_broken", candidate=steps[-1]["candidate_id"], consecutive=len(steps),
                          error=err[:500], error_full=err)
        raise OptimizerBroken(f"every optimizer call failed ({len(steps)} of {len(steps)}), so the run was "
                              f"stopped before finalize (the test split was not scored). Last optimizer error: {err}")


def _eval_error_step(run_dir: RunDir, *, cid: str, parent_id, workdir: Path, error: str,
                     current_val: SplitResult, optimizer_seconds: float,
                     opt_cost_usd: float, opt_tokens: int, optimizer_error,
                     memory_skill: str | None = None, what: str = "candidate evaluation raised") -> dict:
    """An INDECISIVE step for a candidate whose evaluation could not run —
    e.g. an adapter's ``live()``/rollout setup blew up (#286). The run keeps going
    (that is the whole point: one candidate's cost, not the run's) but the candidate
    was NEVER MEASURED, so it takes the same path as a 0%-coverage eval and a tamper:

      * ``indecisive=True`` leaves the stall counter alone — a failed evaluation is
        not evidence the optimizer ran out of ideas (unlike ``optimizer_error``,
        where the workdir stays == parent and the gate scores a real Δ of 0);
      * it is NOT filed in the rejected memory — that list is fed back as "these
        edits did not work", and an infra failure says nothing about the edit
        (``test_infra_errors_not_zeros``: the optimizer must not burn an iteration
        rediscovering that a rollout crash was not a content regression);
      * no reward is recorded, so nothing poisons the split mean or the paired gate.

    ``count_iteration=False`` on purpose: this step and the BudgetExhausted step (which also uses
    it) do not charge an iteration — nothing was measured, so no iteration of the budget was used.

    The hill-climb loop does not count such a step against ``max_iterations`` (it adds a turn, up to
    twice the limit in total), so a gave-up candidate does not shorten the run.

    A genuinely unrunnable environment is caught by ``_MAX_CONSECUTIVE_EVAL_ERRORS`` in the caller:
    ``run_step`` retries the candidate briefly, returns this step when it keeps failing, and raises
    only when that many DIFFERENT candidates in a row gave up — not by letting the stall counter guess.
    """
    reason = f"indecisive (evaluation error): {what}: {error}"
    run_dir.snapshot(cid, workdir, ignore=_SNAPSHOT_IGNORE)  # forensics only — never best
    record_iteration(run_dir, workdir, cid, parent_id=parent_id, accepted=False,
                     reason=reason, val=None, parent_val=current_val.reward,
                     indecisive=True, memory_skill=memory_skill, count_iteration=False,
                     optimizer_seconds=round(optimizer_seconds, 2),
                     opt_cost_usd=round(opt_cost_usd, 6), opt_tokens=opt_tokens)
    run_dir.log_event("step_indecisive", candidate=cid, reason=_hide_val_ids(run_dir, reason))
    run_dir.record_spend_warnings()
    return {
        "candidate_id": cid,
        "accepted": False,
        "decision": {"accept": False, "reason": reason, "delta": 0.0, "threshold": 0.0,
                     "indecisive": True},
        "candidate_val": None,
        "parent_val": current_val.to_dict(),
        "eval_error": error,
        "regressions": [],
        # See ``_tamper_step``: shape parity, and empty because nothing was scored.
        "broke": [],
        "fixed": [],
        "optimizer_seconds": optimizer_seconds,
        "optimizer_usd": opt_cost_usd,
        "optimizer_tokens": opt_tokens,
        "optimizer_error": optimizer_error,
        "workdir": str(workdir),
    }


def run_step(
    adapter,
    *,
    run_dir: RunDir,
    parent_dir: Path,
    optimizer: OptimizerFn,
    instructions: str,
    current_val: SplitResult,
    n_trials: int = 1,
    gate_kwargs: dict | None = None,
    candidate_id: str | None = None,
    parent_id: str | None = None,
    no_regression: bool = False,
    rejected=None,
    history=None,
    store=None,
    eval_split: str | None = None,
    ctx: "OptimizerContext | None" = None,
    protected_patterns=None,
    footprint_gate: bool = True,
    feedback_tag: str | None = None,
) -> dict:
    """Materialize parent → optimize → evaluate on val → gate → accept/reject.

    Returns a dict describing the step. On accept, the candidate is snapshotted
    and becomes the run's best.

    ``no_regression`` adds a SWE-bench-style dual gate: even if the mean improves,
    reject the candidate if it breaks any val task the parent already passed.

    ``protected_patterns`` (None = off, today's behavior) seals the evaluation
    surface: the protected files are content-hashed before the optimizer runs and
    re-verified BEFORE any rollout is paid for. On tamper the step is *indecisive*
    (``candidate_val`` is None, no reward is recorded, the stall counter is
    untouched, best is unchanged) — the same discipline the coverage guard and the
    infra-error path already use, because the score would measure a compromised
    harness, not the edit.

    ``footprint_gate`` (default on) restricts the paired delta vector to the val tasks the
    candidate's edit can causally reach, so tasks outside it stop contributing noise to the
    SE — see ``footprint`` and ``_paired_deltas``. It is a no-op whenever the footprint
    cannot be established, and ``footprint_gate=False`` forces the full-vector behaviour.

    ``eval_split`` (default ``feedback_split(run_dir)``) is the split whose parent rollouts are copied
    into the proposer's ``trajectories/``. Under ``hc_feedback_split: train`` it is train, and an
    ACCEPTED candidate is then measured once on train (``_champion_train``, budget-reserved) before its
    step is recorded, so the next proposer reads the champion's own train results; the step dict carries
    them as ``champion_train``. A refused reservation stops the loop (``budget_unfunded``). The gate is
    unchanged: val, against the parent's val. A rejected candidate is never run on train.

    ``feedback_tag``: the candidate whose rollouts become ``trajectories/`` (default: the parent). Under train
    feedback hill-climb passes the candidate whose train result the prompt's failure lists describe.
    """
    gate_kwargs = dict(gate_kwargs or {})
    sw = pop_paper_switches(gate_kwargs)
    if sw["footprint"] is not None:
        footprint_gate = sw["footprint"]
    gcfg = gatecfg.GateConfig.for_run(run_dir)
    cov_info = None
    if gcfg.coverage_policy == "tipping":
        # The 0.95 veto is replaced by a floor on the evaluable set plus the tipping-point check.
        sw["coverage"] = "joint"
        gate_kwargs["min_coverage"] = gcfg.min_joint_coverage
    p2 = pop_p2(gate_kwargs, run_dir)
    promo = pop_promotion(gate_kwargs)
    if eval_split is None:
        eval_split = feedback_split(run_dir)
    if p2 is not None:
        footprint_gate = False
        eval_split = "feedback"      # the proposer sees F only; C is the evaluator's
    if promo is not None:
        # Rule P screens on the full UNMASKED vector with the paired k_se gate and nothing else.
        footprint_gate = False
        gate_kwargs.update(mode="paired", k_se=promo.k_se)
    if candidate_id:
        cid = candidate_id
    else:
        # A gave-up (eval-error) step does not move ``spent.iterations``, so that count alone would hand
        # the NEXT candidate the same id and overwrite the failed one's snapshot. Skip ids already on
        # disk (a snapshot always exists for a gave-up candidate, so this is stable across --resume).
        n = run_dir.spent.iterations + 1
        while (run_dir.candidates / f"cand_{n:04d}").exists() or (run_dir.root / "work" / f"cand_{n:04d}").exists():
            n += 1
        cid = f"cand_{n:04d}"
    # Lineage edge for the dashboard/report: the parent is the candidate this step
    # was forked from (the current best by default in a global hill-climb). Captured
    # before any accept flips ``best_id`` so the edge points at the true parent.
    parent_id = parent_id or run_dir.best_id
    workdir = run_dir.root / "work" / cid
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(parent_dir, workdir)

    # Give the optimizer the full trajectories + capability guidance, in its own dir.
    # ``ctx`` is the SHARED assembler every algorithm passes; an absent one (a bare
    # unit-test call) injects the unconditional pieces only.
    ctx = ctx or OptimizerContext()
    ctx.inject(adapter, run_dir, workdir, split=eval_split, parent_dir=parent_dir, tag=feedback_tag)

    instructions = ctx.augment_instructions(instructions, workdir, run_dir)
    # The ./feedback_full/ files the prompt links to: written BEFORE the seal below.
    feedback_digest.provide_linked(instructions, workdir, run_dir)

    # Seal the eval surface (hash manifest + best-effort read-only bits) AFTER the
    # context injection wrote its scratch files, so nothing we add ourselves reads as
    # tampering. Host-independent: works for every optimizer CLI, not just the ones
    # with a PreToolUse hook.
    manifest = None
    if protected_patterns:
        manifest = integrity.snapshot(workdir, protected_patterns)
        integrity.write_manifest(run_dir.root / "work" / f"{cid}.integrity.json", manifest)
        integrity.set_readonly(workdir, manifest)

    optimizer_error = None
    opt_report = None
    opt_cost_usd, opt_tokens = 0.0, 0
    _opt_t0 = time.time()
    try:
        opt_report = optimizer(workdir, instructions)  # mutates workdir in place
        if isinstance(opt_report, dict):
            opt_cost_usd = float(opt_report.get("cost_usd") or 0.0)
            opt_tokens = int(opt_report.get("tokens") or 0)
            _note_unpriced_optimizer(run_dir, cid, opt_report)
            _record_optimizer_stderr(run_dir, cid, opt_report.get("stderr"))
    except Exception as e:  # noqa: BLE001
        # A failed proposal (e.g. a transient optimizer/API error) must not abort a
        # long run — leave the workdir as the parent copy so the candidate == parent
        # and the gate simply rejects it (a wasted iteration, not a crash).
        optimizer_error = str(e)
        run_dir.log_event("optimizer_error", candidate=cid,
                          error=optimizer_error[:500],
                          error_full=optimizer_error)
        # The optimizer may have already spent real money before failing (e.g. it
        # hit its own --usd-budget/--max-turns cap mid-session) — recover that cost
        # instead of letting it disappear as an unmeasured $0.
        recovered_cost = getattr(e, "cost", None)
        if isinstance(recovered_cost, dict):
            opt_cost_usd = float(recovered_cost.get("cost_usd") or 0.0)
            opt_tokens = int(recovered_cost.get("tokens") or 0)
    optimizer_seconds = time.time() - _opt_t0
    run_dir.update_spent(optimizer_seconds=optimizer_seconds, optimizer_usd=opt_cost_usd,
                         optimizer_tokens=opt_tokens)
    # A failed call that already edited the candidate (e.g. it hit its own budget cap after
    # writing a good change) keeps that edit and goes on to the normal checks and gate; only a
    # failed call that changed nothing is indecisive and counts toward the broken-optimizer streak.
    no_edit = bool(optimizer_error) and hash_candidate_dir(workdir) == hash_candidate_dir(parent_dir)
    note_optimizer_outcome(run_dir, cid, optimizer_error if no_edit else None)

    if no_edit:
        # The optimizer call raised, so the candidate is just the parent. That is not a reject (it
        # must not feed the stall rule: a broken optimizer is stopped by OptimizerBroken, not by
        # finalizing on the seed) and evaluating it would only spend rollouts on candidate == parent.
        return _eval_error_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                                error=optimizer_error, current_val=current_val,
                                optimizer_seconds=optimizer_seconds,
                                opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                                optimizer_error=optimizer_error, memory_skill=ctx.memory_skill,
                                what="the optimizer call raised")

    # Verify BEFORE evaluate_candidate: still before the gate, and it refuses to pay
    # for a rollout batch whose result is already void.
    if manifest is not None:
        report = integrity.verify(manifest, workdir)
        if not report.ok:
            return _tamper_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                                report=report, current_val=current_val,
                                optimizer_seconds=optimizer_seconds,
                                opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                                optimizer_error=optimizer_error, memory_skill=ctx.memory_skill)

    # A change to a file only an UNSELECTED capability owns is logged, never undone: the
    # optimizer was told the file is read-only, and the paid-for candidate is measured as
    # produced. A hard lock is ``protected_paths``.
    from . import capability_scope
    capability_scope.log_violations(run_dir, cid, ctx.capabilities, parent_dir, workdir)

    # The capability's OWN validity rules, checked here (still before the gate, and
    # before any rollout is paid for) rather than left to prose the optimizer may skip.
    # An invalid artifact's score measures a broken candidate, not the edit, so the
    # step is INDECISIVE — same discipline as the tamper path.
    validation = _capability_validate(ctx.capabilities, workdir, parent_dir=parent_dir,
                                      run_dir=run_dir)
    if validation is not None:
        if validation.warnings:
            run_dir.log_event("capability_validation_warnings", candidate=cid,
                              warnings=validation.warnings)
        if validation.problems:
            return _tamper_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                                report=validation, current_val=current_val,
                                optimizer_seconds=optimizer_seconds,
                                opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                                optimizer_error=optimizer_error, kind="validation",
                                event="capability_invalid", detail_key="validation",
                                rejected=rejected, memory_skill=ctx.memory_skill)

    # The helper gate (cap_evolve.helper_gate), still before any rollout is paid for: a candidate whose helper
    # scripts hard-code task ids, read gold paths or do not even import is not measured. Same INDECISIVE
    # discipline as the tamper and validation paths above, and the reason is filed for the next proposer.
    from . import helper_gate
    refusal = helper_gate.check_candidate(run_dir, workdir, parent_dir=parent_dir, parent_id=parent_id,
                                          project=ctx.project_dir)
    if refusal is not None:
        return _tamper_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                            report=refusal, current_val=current_val,
                            optimizer_seconds=optimizer_seconds,
                            opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                            optimizer_error=optimizer_error, kind="helper_gate",
                            event="helper_gate_refused", detail_key="helper_gate",
                            rejected=rejected, memory_skill=ctx.memory_skill)

    p2_out = None
    # An evaluation that raises is retried a bounded number of times on THIS candidate (#876): a transient
    # error then costs neither an iteration nor a new optimizer call. The P2 path is never retried: its
    # ``open_round`` opens a new round on every call, so a retry after rollouts ran would leave the first
    # attempt's rollouts behind and could charge the metric budget twice.
    max_attempts = 1 if p2 is not None else 1 + _EVAL_RETRIES_PER_CANDIDATE
    attempt = 0
    while True:
        attempt += 1
        try:
            if p2 is not None:
                cand_val, p2_out = _p2_evaluate(adapter, run_dir, workdir, cid, parent_id, p2,
                                                errored_policy=sw["errored_trial_policy"])
            else:
                cand_val = evaluate_candidate(adapter, workdir, run_dir=run_dir, split="val",
                                              n_trials=n_trials, tag=cid,
                                              errored_policy=sw["errored_trial_policy"])
            break
        except BudgetExhausted as e:
            # The reservation did not fit: nothing was dispatched. The candidate is unmeasured (pending),
            # not rejected, and the loop must stop rather than retry what cannot be paid for.
            # Like the eval-error step, this step does not charge an iteration (on purpose).
            run_dir.log_event("budget_reserved", candidate=cid, error=str(e)[:500])
            run_dir.mark_unfunded(str(e))
            stopped = _eval_error_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                                       error=str(e), current_val=current_val,
                                       optimizer_seconds=optimizer_seconds,
                                       opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                                       optimizer_error=optimizer_error, memory_skill=ctx.memory_skill)
            stopped["budget_unfunded"] = True
            return stopped
        except Exception as e:  # noqa: BLE001
            # Mirrors the optimizer-call protection above (#286): an adapter can raise from live()/rollout
            # setup for a reason specific to ONE candidate. Retry it briefly; if it keeps failing, give up
            # on THIS candidate (an indecisive step, no iteration charged, the next iteration proposes a
            # new one). Only N candidates in a row that all gave up mean the environment itself is
            # unrunnable, and that must still fail loudly.
            eval_error = str(e)
            _logged = _hide_val_ids(run_dir, eval_error)      # the val eval's error may name a val task
            prior = getattr(run_dir, "_consecutive_eval_errors", 0)
            run_dir.log_event("evaluate_error", candidate=cid, error=_logged[:500],
                              error_full=_logged, consecutive=prior + 1, attempt=attempt)
            if attempt < max_attempts:
                time.sleep(_EVAL_RETRY_BACKOFF_S * attempt)
                continue
            streak = prior + 1
            run_dir._consecutive_eval_errors = streak
            if streak >= _MAX_CONSECUTIVE_EVAL_ERRORS:
                raise RuntimeError(
                    f"{streak} consecutive candidate evaluations raised — this looks like "
                    f"a broken environment/adapter, not bad candidates. Last error: {eval_error}"
                ) from e
            return _eval_error_step(run_dir, cid=cid, parent_id=parent_id, workdir=workdir,
                                    error=eval_error, current_val=current_val,
                                    optimizer_seconds=optimizer_seconds,
                                    opt_cost_usd=opt_cost_usd, opt_tokens=opt_tokens,
                                    optimizer_error=optimizer_error, memory_skill=ctx.memory_skill)
    run_dir._consecutive_eval_errors = 0

    # Paired gate is the default when per-task data is available: candidate and
    # current were scored on the SAME val tasks, so the correct (and far more
    # powerful) test is mean(per-task Δ) vs the SE of those paired deltas. Build the
    # aligned delta vector here; fall back to the unpaired ``significant`` test when
    # the caller has pinned a different mode or the per-task data isn't aligned.
    #
    # Restricted to the candidate's FOOTPRINT when one can be established: a task the edit
    # cannot causally reach contributes Δ=0 by construction, so its measured wobble is
    # noise in the SE and nothing else. ``footprint.footprint`` returns None whenever it
    # cannot localize the edit, and ``_paired_deltas(footprint=None)`` is byte-identical to
    # the behaviour before this existed — so a capability whose surface cannot be detected
    # is measured exactly as it always was rather than restricted on a guess.
    if p2_out is None:
        fp = None
        if footprint_gate:
            fp = footprint_mod.footprint(
                run_dir, parent_dir=run_dir.candidate_dir(parent_id or "seed"),
                cand_dir=workdir, tags=(parent_id or "seed", cid), split="val",
                all_task_ids=[pt.get("task_id") for pt in (cand_val.per_task or [])])
            if fp is not None:
                # Under train feedback the footprint's (val) task ids are sealed with the step's detail.
                run_dir.log_event("gate_footprint", candidate=cid, parent=parent_id,
                                  n_in_footprint=len(fp), n_tasks=len(cand_val.per_task or []),
                                  **({} if eval_split == "train" else {"tasks": sorted(map(str, fp))[:60]}))
        paired_deltas = _paired_deltas(current_val, cand_val, footprint=fp)
        # Only when restricted: the zeros make the cross-task spread an unreliable SE estimate on
        # a small footprint, so it is floored by what per-task trial noise implies. Unrestricted
        # vectors keep the SE they always had, so no existing verdict moves.
        if fp is not None and paired_deltas:
            gate_kwargs.setdefault("paired_se_floor", paired_se_floor(
                run_dir, cid, parent_id or "seed", fp, len(paired_deltas)))
        if "mode" not in gate_kwargs and paired_deltas is not None:
            gate_kwargs["mode"] = "paired"
        # The COMPOSITION behind the mean, over the FULL val split — deliberately not restricted
        # to ``fp``. The footprint exists to keep tasks the edit cannot reach out of the SE; a task
        # that measurably went 1.0 → 0.0 did so whether or not the footprint expected it to, and
        # under-including here would hide exactly the trade this records. It never touches the
        # verdict unless the caller set ``gate_max_broke`` in ``gate_kwargs``.
        mv = movement(current_val.per_task, cand_val.per_task)
        # Multi-objective (#684 item 8): when the caller pinned ``mode="pareto"`` (via
        # ``gate_kwargs``, itself from ``capevolve.yaml``'s ``gate_mode``/``objectives``),
        # supply the non-reward metric gate.py's pareto mode needs. A no-op dict ({}) for
        # every other mode, so an existing single-metric config's gate call is unchanged.
        pareto_metrics = (_pareto_metrics_kwargs(current_val, cand_val)
                          if gate_kwargs.get("mode") == "pareto" else {})
        planned = planned_val_ids(run_dir)
        if gcfg.coverage_policy == "tipping":
            paired_deltas, cand_val, cov_info = _apply_tipping(
                adapter, run_dir, workdir, cid, current_val, cand_val, planned, paired_deltas, gcfg,
                k_se=float(gate_kwargs.get("k_se", 1.0)), n_trials=n_trials,
                errored_policy=sw["errored_trial_policy"], footprint=fp)
            mv = movement(current_val.per_task, cand_val.per_task)
        jcov = joint_coverage(current_val, cand_val, planned)
        decision = gate_mod.decide(
            current_val.reward, cand_val.reward, split="val",
            candidate_stderr=cand_val.stderr, current_stderr=current_val.stderr,
            paired_deltas=paired_deltas,
            coverage=jcov if sw["coverage"] == "joint" else cand_val.coverage, run_dir=run_dir,
            broke=mv["broke"], fixed=mv["fixed"],
            **pareto_metrics,
            **gate_kwargs,
        )

        if fp is not None and decision.accept:
            vetoed, full_mean = _footprint_mask_veto(
                current_val, cand_val, k_se=float(gate_kwargs.get("k_se", 1.0)))
            if vetoed:
                decision.accept = False
                decision.reason += (
                    f"; REJECTED by footprint-mask veto — masked Δ̄ accepted but the full "
                    f"unmasked mean Δ={full_mean:+.4f} is significantly negative")

        if (cov_info is not None and decision.accept
                and (cov_info.get("tipping") or {}).get("flips")):
            # Tipping is a verdict, not a note: the missing cells could change the answer and the retry
            # did not settle it, so the candidate is NOT accepted (pending, not filed as a failed edit).
            decision.accept, decision.indecisive = False, True
            decision.reason += ("; UNRESOLVED MISSING: imputing the missing pairs at "
                                f"{gcfg.missing_impute:g} flips the screen, and the retries did not recover them")
        accepted = decision.accept
        regressions = []
        if accepted and no_regression:
            # A regression is ANY task whose reward strictly dropped (works for graded
            # rewards too, not just binary pass/fail). Restricted to tasks BOTH sides
            # actually measured — an unscored task is missing data, and treating its
            # 0.0 as "broke a task the parent passed" would let a single image-pull
            # failure veto a genuinely better candidate.
            # The drop must clear 2*SE of its own per-task measurement (``move_is_resolved`` — the
            # ONE bar every broke/fixed claim in this framework uses). This veto has a STRONGER
            # consequence than the reported lists: it turns a gate-passing candidate into a
            # rejection, so a single flipped rollout out of ten used to be able to veto a
            # genuinely better edit outright.
            parent_reward = {pt["task_id"]: pt for pt in current_val.per_task
                             if has_valid_trials(pt)}
            cand_reward = {pt["task_id"]: pt for pt in cand_val.per_task
                           if has_valid_trials(pt)}
            regressions = sorted(
                t for t, pt in parent_reward.items()
                if t in cand_reward
                and (cand_reward[t].get("reward", 0.0) or 0.0) < (pt.get("reward", 0.0) or 0.0)
                and move_is_resolved(pt.get("reward", 0.0) or 0.0,
                                     cand_reward[t].get("reward", 0.0) or 0.0,
                                     pt.get("stderr") or 0.0,
                                     cand_reward[t].get("stderr") or 0.0))
            if regressions:
                accepted = False
                decision.reason += (f"; REJECTED by no-regression gate (broke {regressions})"
                                    if eval_split != "train" else
                                    f"; REJECTED by no-regression gate (broke {len(regressions)} val task(s))")
        promo_rec, baseline_val, promo_extra_cost = None, None, (0.0, 0)
        if promo is not None:
            import dataclasses
            from . import promotion as promotion_mod
            held: dict = {}
            fresh_from = 1000 + run_dir.spent.iterations * promo.n_conf

            class _Unconfirmed(Exception):
                """The confirmation (two fresh arms) does not fit the remaining budget."""

            def _fresh_deltas():
                if resolve_budget_reserve(None, run_dir):
                    need = 2 * len(paired_deltas or []) * promo.n_conf
                    if not run_dir.can_afford(need):
                        raise _Unconfirmed(f"confirmation needs {need} rollouts, "
                                           f"{run_dir.remaining_metric_calls()} remain")
                # New seeds on both sides (explicit trial_offset: independent of the eval ledger), under
                # fresh tags so the selection-era rollouts are never pooled into the confirmation.
                kw = dict(run_dir=run_dir, split="val", n_trials=promo.n_conf, trial_offset=fresh_from,
                          fixed_seeds=True, errored_policy=sw["errored_trial_policy"])
                held["cand"] = evaluate_candidate(adapter, workdir, tag=f"{cid}__conf", **kw)
                held["par"] = evaluate_candidate(adapter, parent_dir, tag=f"{cid}__confbase", **kw)
                return _paired_deltas(held["par"], held["cand"], footprint=None) or []

            if accepted:
                try:
                    pres = promotion_mod.decide(paired_deltas or [], _fresh_deltas, promo,
                                                n_planned=len(paired_deltas or []))
                except (_Unconfirmed, BudgetExhausted) as e:
                    # Never a reject and never an accept: the candidate passed its screen and the money ran
                    # out. Pending (indecisive), so it is not filed as an edit that "did not work".
                    pres = promotion_mod.PromotionResult(
                        False, "unconfirmed", promotion_mod.screen(paired_deltas or [], promo.k_se), None,
                        f"P confirm unfunded: {e}", dataclasses.asdict(promo))
                    decision.indecisive = True
            else:
                sc = promotion_mod.screen(paired_deltas or [], promo.k_se)
                pres = promotion_mod.PromotionResult(
                    False, "gate_veto" if sc["pass"] else "screen_reject", sc, None,
                    "P: " + decision.reason, dataclasses.asdict(promo))
            promo_rec = pres.to_dict()
            if "cand" in held:
                promo_rec["fresh_from_trial"] = fresh_from
                promo_extra_cost = (sum(float(h.cost_usd or 0.0) for h in held.values()),
                                    sum(int(h.tokens or 0) for h in held.values()))
            if accepted and not pres.promote:
                accepted = False
                decision.reason += ("; UNCONFIRMED (pending, not a reject): " if pres.stage == "unconfirmed"
                                    else "; REJECTED by promotion rule P: ") + pres.reason
            elif pres.promote:
                baseline_val = held["cand"]
            if eval_split == "train" and promo_rec.get("reason"):
                promo_rec["reason"] = _scrub_reason(run_dir, promo_rec["reason"], mv["broke"], mv["fixed"],
                                                    regressions)
            run_dir.log_event("promotion", candidate=cid, **{k: v for k, v in promo_rec.items() if k != "rule"})
    else:
        # Rule P2: the verdict came from the evaluator (rung 1 on F, then the group-sequential test on
        # C), not from the legacy paired gate on val.
        fp, paired_deltas, planned = None, None, run_dir.read_splits().ids("feedback")
        mv = movement(current_val.per_task, cand_val.per_task)
        decision = gate_mod.GateDecision(accept=p2_out["accept"], reason=p2_out["reason"],
                                         delta=p2_out["delta"], indecisive=p2_out["indecisive"])
        accepted, regressions = p2_out["accept"], []
        promo_rec, baseline_val, promo_extra_cost = p2_out["record"], None, (0.0, 0)
        run_dir.log_event("promotion", candidate=cid, **{k: v for k, v in promo_rec.items() if k != "rule"})
    # Snapshot EVERY candidate (accepted and rejected) so the dashboard can diff any
    # iteration's output against its parent. Exclude the optimizer's injected scratch
    # (trajectories/, guidance/, INSTRUCTIONS/MEMORY/STATE) so the stored candidate is
    # capability-only and the diff shows just the real edit. Only an accepted candidate
    # becomes the new best (parent for the next step).
    run_dir.snapshot(cid, workdir, ignore=_SNAPSHOT_IGNORE)
    
    # Validate DIAGNOSIS.json if present (advisory only, never blocks)
    val_task_ids = ([str(t) for t in run_dir.read_splits().train] if eval_split == "train"   # the ids it saw
                    else [str(t.get("task_id")) for t in (cand_val.per_task or [])])
    diag_validation = _validate_diagnosis_json(workdir, run_dir=run_dir, 
                                              val_tasks=val_task_ids)
    
    champ_train, champ_info = None, None
    if accepted:
        run_dir.set_best(cid)
        if p2_out is not None:
            baseline_val = _p2_champion_feedback(adapter, run_dir, cid, p2,
                                                 errored_policy=sw["errored_trial_policy"])
        elif eval_split == "train":
            # ``hc_feedback_split: train``: the new champion's own TRAIN results are what the next proposer
            # reads (trajectories, failure lists, LEDGER broke/fixed vs the parent's train results). Measured
            # before ``record_iteration`` so the JOURNAL stamp already compares them.
            champ_train, champ_info = _champion_train(adapter, run_dir, cid, n_trials=n_trials,
                                                      errored_policy=sw["errored_trial_policy"])
            if champ_info.get("unfunded"):
                run_dir.mark_unfunded("champion train eval: " + champ_info["unfunded"])
    # ``accepted=None`` leaves the stall counter untouched. An indecisive step is not
    # evidence that the optimizer has run out of ideas — the candidate was never
    # judged — so it must not push the run toward an early "stalled" stop.
    _step_extra = {}
    if isinstance(opt_report, dict):
        _step_extra["optimizer_report"] = opt_report
    # What this candidate TRADED, on the canonical step record — so an accepted step carries
    # its composition and not only a reward. Every downstream consumer reads this event
    # (LEDGER/RUNMAP, the dashboard graph, the TUI, ci/benchmarks/lib/metrics.py), and until
    # now none of them could see that an accept had broken a previously-solved task.
    # Only when both sides actually shared a measured task: an empty ``broke`` must mean
    # "measured, broke nothing", never "there was nothing to compare".
    # Both statistics, always: the unmasked mean paired delta and the one the gate used, with
    # the SE behind each and the joint (parent ∩ candidate) coverage. See ``gate_statistics``.
    _step_extra.update(gate_statistics(current_val, cand_val, fp,
                                       se_floor=gate_kwargs.get("paired_se_floor", 0.0),
                                       planned=planned))
    if promo_rec is not None:
        _step_extra["promotion"] = promo_rec
    if cov_info is not None:
        _step_extra["coverage_check"] = cov_info
    if mv["n_shared"]:
        _step_extra.update(broke=mv["broke"], fixed=mv["fixed"],
                           regressed=mv["regressed"], improved=mv["improved"],
                           unresolved=mv["unresolved"],
                           n_broke=len(mv["broke"]), n_fixed=len(mv["fixed"]),
                           n_regressed=len(mv["regressed"]), n_improved=len(mv["improved"]))
    # Under train feedback, per-task val detail that has no place in the logs (record_iteration seals the
    # broke/fixed/regressed/improved/unresolved lists and the raw reason itself).
    _sealed = ({"regressions": regressions, **({"footprint": sorted(map(str, fp))} if fp is not None else {})}
               if eval_split == "train" else None)
    if champ_info is not None:
        _step_extra["champion_train"] = {**champ_info, **({"reward": champ_train.reward,
                                                            "n_scored": champ_train.n_scored}
                                                           if champ_train is not None else {})}
    # Charge the budget, write the iteration record, fold the JOURNAL — the shared step
    # every algorithm routes through (see ``record_iteration``).
    record_iteration(run_dir, workdir, cid, parent_id=parent_id, accepted=accepted,
                     reason=decision.reason, val=cand_val.reward,
                     parent_val=current_val.reward, indecisive=decision.indecisive,
                     memory_skill=ctx.memory_skill,
                     optimizer_seconds=round(optimizer_seconds, 2),
                     runner_seconds=round(cand_val.seconds, 2),
                     cost_usd=(cand_val.cost_usd or 0.0) + promo_extra_cost[0] if promo_rec else cand_val.cost_usd,
                     tokens=(cand_val.tokens or 0) + promo_extra_cost[1] if promo_rec else cand_val.tokens,
                     opt_cost_usd=round(opt_cost_usd, 6), opt_tokens=opt_tokens,
                     sealed=_sealed, **_step_extra)
    run_dir.record_spend_warnings()
    # What reaches the logs and the proposer: no val id under train feedback (``decision`` itself, in the
    # returned dict, keeps the gate's full record).
    shown_reason = _scrub_reason(run_dir, decision.reason, mv["broke"], mv["fixed"], regressions)

    # update optimizer memory + commit the iteration to the version store so the
    # whole process stays inspectable (git log / LEDGER / JOURNAL).
    delta = cand_val.reward - current_val.reward
    summary = f"candidate {cid} (val {cand_val.reward:.3f}, Δ {delta:+.3f})"
    # ``record_iteration`` above already folded the optimizer's appended JOURNAL entry
    # into the run-level append-only journal.
    if accepted:
        if history is not None:
            history.add(cid, summary, cand_val.reward)
    elif decision.indecisive:
        # Do NOT record an indecisive step as a rejection. The rejected list is fed
        # back to the optimizer as "these edits did not work" guidance, and an
        # infrastructure outage says nothing about the edit — filing it there teaches
        # the optimizer to avoid a change that was never actually evaluated.
        run_dir.log_event("step_indecisive", candidate=cid, reason=shown_reason,
                          val=cand_val.reward, n_scored=cand_val.n_scored,
                          n_tasks=cand_val.n_tasks)
    else:
        if rejected is not None:
            reason = shown_reason
            if validation is not None and validation.warnings:
                # Authoring smells the candidate carries are part of why it is worth
                # revisiting — the next iteration should see them, not rediscover them.
                reason += " | validation warnings: " + "; ".join(validation.warnings[:5])
            rejected.add(cid, summary, _hide_val_ids(run_dir, reason), cand_val.reward)
    if store is not None:
        store.commit(f"iter {run_dir.spent.iterations}: "
                     f"{'ACCEPT' if accepted else 'reject'} {summary}",
                     tag=("best" if accepted else None), accepted=accepted)

    return {
        "candidate_id": cid,
        "accepted": accepted,
        "decision": decision.to_dict(),
        "candidate_val": cand_val.to_dict(),
        **({"promotion": promo_rec,
            "baseline_val": baseline_val.to_dict() if baseline_val is not None else None}
           if promo_rec is not None else {}),
        "parent_val": current_val.to_dict(),
        **({"coverage_check": cov_info} if cov_info is not None else {}),
        "regressions": regressions,
        # The composition of the change, always — distinct from ``regressions``, which is
        # populated only when the ``no_regression`` dual gate is on and uses a wider "any
        # measurable drop" rule for vetoing. These are the shared broke/fixed lists LEDGER.md
        # publishes (``movement``), recorded whether or not any veto is enabled.
        "broke": mv["broke"],
        "fixed": mv["fixed"],
        "regressed": mv["regressed"],
        "improved": mv["improved"],
        **({"champion_train": champ_train.to_dict() if champ_train is not None else None}
           if champ_info is not None else {}),
        **({"budget_unfunded": True} if (champ_info or {}).get("unfunded") else {}),
        "optimizer_seconds": optimizer_seconds,
        "optimizer_usd": opt_cost_usd,
        "optimizer_tokens": opt_tokens,
        "optimizer_error": optimizer_error,
        "workdir": str(workdir),
    }


# ---- memory + version store wiring ----------------------------------------

def _init_memory_store(run_dir: RunDir, store):
    """Create the optimizer memory (rejected + accepted history) and ensure a
    version store (default git) is initialized + holds an initial 'seed' commit."""
    from .memory import History, RejectedMemory
    from .store import VersionStore
    rejected = RejectedMemory(run_dir.rejected_path)
    history = History(run_dir.history_path)
    if store is None:
        store = VersionStore(kind="git", root=run_dir.root)
    store.init()
    # Only stamp the seed commit on a FRESH run; on --resume the store already has
    # history, so re-committing would add a duplicate 'seed' and move the seed tag
    # off the real baseline.
    if not store.log():
        store.commit("seed: baseline candidate", tag="seed")
    return rejected, history, store


# ---- shared hill-climb loop (parameterized by focus) ----------------------

def _is_infra(pt) -> bool:
    """Structured infra signal: did ANY of this task's trials carry ``error``?

    The harness records ``raw.errored = True`` when any trial's ``Rollout.error``
    was set (a timeout, API/run error, omitted batch result). This is the raw
    *signal* — true the moment a single trial errored. It does NOT by itself mean
    the task is uncontrollable; ``_is_infra_ignore`` adds the majority-errored +
    low-mean condition that justifies telling the optimizer to ignore the task.
    We use the STRUCTURED field — not substring-matching feedback prose, which
    dropped real "error" bugs and misfired on feedback that merely *mentions* an
    exception.
    """
    return bool((pt.get("raw") or {}).get("errored"))


def _is_infra_ignore(pt) -> bool:
    """Is this task TRULY uncontrollable (safe to tell the optimizer to ignore)?

    A task belongs in the ignore/infra bucket ONLY when MOST of its trials errored
    AND its mean reward is ≈ 0 — i.e. the failure is dominated by infrastructure
    noise, not by capability. A mostly-passing task that merely had ONE errored
    trial is solid/flaky and must be PROTECTED, never called "noise / no edit can
    fix it" — that misclassification is what let prior regressions hide.

    Trial-level data: ``raw.errored_trials`` / ``raw.n_trials`` give the exact
    counts when present. We fall back to the boolean ``raw.errored`` (any-trial
    errored) combined with the aggregate reward when the per-trial counts are not
    recorded (older rollouts), still requiring mean ≈ 0 so a passing task is never
    bucketed as ignore.
    """
    raw = pt.get("raw") or {}
    if not raw.get("errored"):
        return False
    eps = 1e-9
    mean_reward = float(pt.get("reward", 0) or 0)
    if mean_reward > eps:
        return False  # it passes (at least partially) — controllable, protect it
    errored_trials = raw.get("errored_trials")
    n_trials = raw.get("n_trials") or pt.get("n")
    if errored_trials is not None and n_trials:
        return int(errored_trials) * 2 > int(n_trials)  # strict majority errored
    # No per-trial counts: any-trial-errored + mean≈0 is the best we can do.
    return True


# Per-capability edit-space brief surfaced to the optimizer. Kept short and
# general; the long-form guidance lives in each capability skill's SKILL.md, which
# the optimizer can open via the pointer we emit. ``summary`` is read from the
# capability's meta.yaml at runtime so this never drifts from the skill.
_CAP_EDIT_SPACE = {
    "tools": "Edit tool names/descriptions, per-parameter docs, in-description examples, "
             "the JSON schema, and the handler code. HIGHEST-LEVERAGE EDIT: WRITE A NEW "
             "CODE-BEARING TOOL (a real body — loops, validation, calls to existing tools), "
             "because a deterministic tool can't be 'forgotten' the way a prompt rule can. "
             "Two patterns to prefer: (1) a VALIDATION/RULE-ENFORCEMENT tool that wraps a "
             "primitive — validate/normalize inputs, enforce a GENERAL rule, then delegate "
             "to the primitive (e.g. cancel_record_safely(id) checks cancellable then calls "
             "cancel_record), and REMOVE the raw primitive so the only path is the safe one; "
             "(2) a WORKFLOW/LOOP tool that collapses a recurring multi-step sequence or N "
             "repeated calls into ONE call with real loops (e.g. loop get_record over a list "
             "of ids). Keep the toolset LEAN — REPLACE/consolidate, don't accumulate. The "
             "body must be real code, never '...' or docstring-only. Selection is driven by "
             "the name+description; argument-filling by the parameter schema/enums.",
    "system-prompt": "Edit the prompt/policy text: instructions, decision policy, and the "
                     "output contract. Prefer sharpening rules the traces show the agent "
                     "breaking; do not just append more preamble.",
    "skill-package": "Edit ANY part of the package: the SKILL.md frontmatter (the "
                     "`description` decides whether the skill fires at all — the "
                     "highest-leverage text), the body, `references/*.md`, and the "
                     "bundled `scripts/`. HIGHEST-LEVERAGE EDIT: TURN A SKIPPED PROSE "
                     "STEP INTO A BUNDLED SCRIPT the body invokes by command line — a "
                     "step the agent runs can't be 'forgotten' the way a body rule can, "
                     "and a script's source never enters the agent's context (only its "
                     "output), so it is cheaper than the prose it replaces. Two patterns "
                     "to prefer: (1) the traces show the agent re-deriving the same "
                     "helper or doing a deterministic transform by hand — write it once "
                     "into scripts/ and say EXECUTE it, don't read it; (2) a check the "
                     "agent keeps skipping — make it a script that exits non-zero. The "
                     "script must be real working code (never '...' or docstring-only) "
                     "with a `--self-check` entry point, because validation RUNS it "
                     "before any rollout is paid for. Keep the body lean (<=500 lines) "
                     "and push depth into one-level references with explicit pointers; "
                     "the frontmatter/body/reference/script split is validated, so an "
                     "invalid package is not scored at all.",
    "mcp-tool": "ONLY safe edits: tool/parameter documentation, in-description examples, and "
                "adding/removing tools from the exposed set. The wire schema and tool code "
                "are owned by the external server and are NOT editable here.",
    "agent-harness": "Edit the harness AROUND the model: harness.json settings (loop and "
                     "stopping rules, context compaction, memory, tool-error retries, "
                     "sampling, sub-agents), the cross-run lessons in memory/lessons.jsonl, "
                     "and code hooks under hooks/. HIGHEST-LEVERAGE EDIT: DISTILL A LESSON "
                     "from a failure CLUSTER in the train/val traces (when -> do, with the "
                     "evidence), so the agent starts every task with what past runs learned; "
                     "then a context or loop change that removes the trace symptom (output "
                     "truncation, repeated calls, ending without acting). Memory is written "
                     "by YOU between iterations and is read-only while a rollout is scored; "
                     "never set memory.write_during_eval, never cite the test split. Only "
                     "change settings the adapter wires (harness_policy.json 'wired'), and "
                     "report the cost_factor next to any gain from sampling or verification.",
}


def _capability_brief(capabilities, root: Path | None = None) -> str:
    """A compact 'what you are allowed to edit' block for the optimizer prompt.

    ``capabilities`` is the list from the spec (e.g. ``["system-prompt", "tools"]``).
    For each we emit its one-line meta summary plus the allowed edit space, and a
    pointer to the full capability SKILL.md so the optimizer can use the whole
    edit space (e.g. composite tools) rather than guessing from the files alone.
    Returns "" when no capabilities are known (older callers) so behavior is additive.
    ``root`` (the parent candidate) lets the read-only note name real files, not globs.
    """
    caps = [c for c in (capabilities or []) if c]
    if not caps:
        return ""
    lines = ["## What you are editing (the allowed edit space)",
             "The capability under optimization is composed of these editable artifact(s). "
             "Use the FULL edit space below — do not limit yourself to trivial wording tweaks."]
    for c in caps:
        summary = ""
        meta = _skill_dir("capabilities", c) / "meta.yaml"
        if meta.exists():
            for ln in meta.read_text(encoding="utf-8").splitlines():
                if ln.startswith("summary:"):
                    summary = ln.split(":", 1)[1].strip()
                    break
        edit = _CAP_EDIT_SPACE.get(c, "")
        skill_md = _skill_dir("capabilities", c) / "SKILL.md"
        lines.append(f"- **{c}** — {summary}")
        if edit:
            lines.append(f"  - Allowed edits: {edit}")
        if skill_md.exists():
            # The full skill is copied into the workdir at ./guidance/<c>/ (see
            # run_step) so the optimizer can read it without leaving its dir.
            lines.append(f"  - Full guidance (read it): ./guidance/{c}/SKILL.md")
    # The files of every capability the spec did NOT select are read-only. Stated here, before
    # the turn, because a candidate is not changed after the optimizer has been paid for it.
    from . import capability_scope
    files = capability_scope.candidate_files(root) if root is not None and Path(root).is_dir() else None
    scope_note = capability_scope.brief(capability_scope.resolve(caps), files)
    if scope_note:
        lines += ["", scope_note]
    return "\n".join(lines)


def _algorithm_brief(current_val: SplitResult, algorithm: str, split: str = "val",
                     split_mode: str = "") -> str:
    """How acceptance works, so the optimizer aims for a real, significant gain.

    ``split="train"`` (``hc_feedback_split: train``): the failures shown are train tasks and the judge is
    val, whose per-task results the proposer is not shown; ``current_val`` is still the VAL result.
    ``split_mode="pooled"``: there is no separate val split to describe; the judge is a held-out
    stratum the proposer never sees, so say that instead (it takes precedence over ``split``)."""
    if split_mode == "pooled":
        scored = (
            "Your edited candidate is judged on held-out tasks you have NOT seen (no scores "
            "or feedback from them are shown to you), so fitting the visible feedback tasks "
            f"will not pass. The current best scores {current_val.reward:.3f} on the tasks "
            "you can see. "
        )
    elif split == "train":
        return (
            "## How your edit is judged\n"
            f"Algorithm: {algorithm}. The failures above are from the TRAIN split. Your edited "
            "candidate is scored on a separate, held-out VAL split and compared to the current best "
            f"(val reward {current_val.reward:.3f}). You are not shown val tasks or per-task val results: "
            "only the accept/reject verdict and the aggregate val numbers come back. It is ACCEPTED "
            "only if the per-task improvement on val clears a significance bar (a noise margin), so a "
            "tiny or lucky change is rejected. Aim for a real, generalizing gain across a CLASS of "
            "failures — a patch that only fits the train tasks you can see will not move val."
        )
    else:
        scored = (
            "Your edited candidate is re-scored on the SAME held-out "
            f"val tasks and compared to the current best (val reward {current_val.reward:.3f}). "
        )
    return (
        "## How your edit is judged\n"
        f"Algorithm: {algorithm}. " + scored +
        "It is ACCEPTED only if the per-task improvement clears a significance bar (a noise "
        "margin), so a tiny or lucky change is rejected. Aim for a real, generalizing gain "
        "across a CLASS of failures — not a one-off patch to a single task (that overfits "
        "and gets rejected or hurts the held-out test)."
    )


def _classify(per):
    """Split focus tasks into infra-ignore / always-failing / flaky / solid.

    Uses the AGGREGATE reward (mean over trials), so a task that passes only some
    of the time is 'flaky' (0 < reward < 1) — a sometimes-good behavior to make
    CONSISTENT — distinct from an always-failing task (reward ~ 0) whose root cause
    must be fixed. (Per-task feedback carries every trial's text, each under its own
    reward, and judges disagree between trials; the mean reward is the honest signal, so
    we classify by it.)

    The infra-IGNORE bucket is reserved for TRULY uncontrollable tasks
    (``_is_infra_ignore``: most trials errored AND mean ≈ 0). A task that merely had
    an errored trial but still mostly passes is NOT ignored — it falls through to
    solid/flaky and is therefore PROTECTED. Returns the four buckets; ``solid`` is
    the protected set callers must not regress."""
    errored = [pt for pt in per if _is_infra_ignore(pt)]
    rest = [pt for pt in per if not _is_infra_ignore(pt)]
    eps = 1e-9
    always_fail = [pt for pt in rest if (pt.get("reward", 0) or 0) <= eps]
    flaky = [pt for pt in rest if eps < (pt.get("reward", 0) or 0) < 1.0 - eps]
    solid = [pt for pt in rest if (pt.get("reward", 0) or 0) >= 1.0 - eps]
    return errored, always_fail, flaky, solid


def _fmt_head(pt) -> str:
    return f"- {pt.get('task_id')} (reward {float(pt.get('reward', 0) or 0):.2f}): "


def _fmt(pt) -> str:
    """One failure-index line with the task's feedback in full (``_failures_block`` bounds it)."""
    return feedback_digest.render(_fmt_head(pt), str(pt.get("feedback", "")).strip())


def _passing_block(solid, *, max_ids: int = 60) -> str:
    """A block listing currently-PASSING (solid, reward≈1) task ids to PROTECT.

    The optimizer is only ever shown failures; without the wins it cannot tell
    which behaviors its edit must preserve, and prior candidates fixed a few tasks
    while silently breaking many passing ones (net ≈ 0). Surfacing the passing ids
    makes non-regression a checkable, explicit constraint."""
    if not solid:
        return ""
    ids = [str(pt.get("task_id")) for pt in solid]
    shown = ", ".join(ids[:max_ids])
    more = f" … (+{len(ids) - max_ids} more)" if len(ids) > max_ids else ""
    return (
        f"## Currently PASSING ({len(solid)} task(s)) — your edit MUST NOT regress these\n"
        f"These tasks already score ~1.0. Preserve their behavior: any edit that changes "
        f"their trajectory is a regression and will be rejected. Protect: {shown}{more}\n"
    )


# The optimizer-instructions template ships in the repo as a project default and is
# what the intake phase copies + customizes per benchmark. The harness renders it by
# substituting the per-iteration dynamic blocks below; nothing benchmark-specific lives
# here. ``{{...}}`` placeholders: FOCUS_SUMMARY, FAILURES, PASSING, CAP_BRIEF, ALGO_BRIEF, BENCH_REPO.
_DEFAULT_INSTRUCTIONS_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "benchmarks" / "_scaffold" / "project" / "optimizer" / "INSTRUCTIONS.md"
)
# Big read-context the harness injects into the workdir that must NOT be stored as part
# of the candidate snapshot (it would bloat candidates/ and pollute diffs). NOTE we keep
# INSTRUCTIONS.md and PROCESS.md in the snapshot — PROCESS.md is the optimizer's
# per-iteration explainability, surfaced via RUNMAP/prior_iterations. INSTRUCTIONS/PROCESS
# (and the legacy MEMORY/STATE names) are instead filtered out at DIFF time
# (see dashboard._DIFF_SKIP) so iteration diffs show only real capability edits.
# Also exclude the NATIVE per-agent skill dirs and always-on instructions files the
# harness drops into the workdir (e.g. .claude/skills/, CLAUDE.md) — they are injected
# read-context, not part of the capability, so they must not bloat candidates/ or pollute diffs.
# PROCESS.md is deliberately NOT ignored — it is the per-candidate explainability we
# snapshot and surface via RUNMAP/prior_iterations. LEDGER/JOURNAL/RUNMAP + prior_iterations/
# are framework-injected read-context (LEDGER/RUNMAP regenerated, JOURNAL is run-level),
# so they must not bloat candidates/ or pollute diffs.
# FOCUS.md/REFLECTION.md are GEPA's own per-iteration scratch (gepa.py writes them into the
# workdir it snapshots); hill-climb never writes them, so listing them is a no-op there.
# The vendor dirs/files below mirror every skills_dir/instructions_file in
# skills/optimizers/registry.yaml, so a new row must be added here too —
# test_native_skills.test_snapshot_ignores_every_vendor_dir_the_registry_declares enforces that.
# (Kept literal rather than read from the registry: an installed core has no skills/ tree
# beside it, so the literal list has to be complete anyway.)
# The dirs come from ``types.NON_CAPABILITY_DIRS`` (minus .git/__pycache__, which a snapshot
# never had reason to drop), so a new read-context dir is added in ONE place.
_SNAPSHOT_IGNORE = tuple(sorted(NON_CAPABILITY_DIRS - {".git", "__pycache__"})) + (
                    "LEDGER.md", "JOURNAL.md", "RUNMAP.md",
                    "INSIGHTS.md", "META_INSIGHTS.md", "FRAMEWORK_IMPROVEMENTS.md",
                    "FOCUS.md", "REFLECTION.md",
                    "CLAUDE.md", "AGENTS.md", "GEMINI.md")


#: A template slot: ``{{NAME}}``. Optionally inside backticks, which marks a MENTION of the
#: slot in prose ("the `{{FAILURES}}` block below"), not a place to fill.
_SLOT_RE = re.compile(r"(`?)(\{\{[A-Z0-9_]+\}\})(`?)")


def _fill_slots(text: str, repl: dict) -> str:
    """Fill a template's ``{{NAME}}`` slots from ``repl`` in ONE pass.

    A backtick-quoted ```{{NAME}}``` is prose naming the slot, so it renders as ```NAME```
    instead of a second copy of the block — the default template's "The `{{FAILURES}}`
    block below…" line used to inline the whole failure index there too, doubling a
    460 KB prompt. One pass, so a filled value (judge feedback quoting
    ``{{X}}`` text, say) is never itself re-expanded. An unquoted unknown slot is left as-is;
    any backtick-quoted ```{{NAME}}``` renders as ```NAME```, known or not.
    """
    def sub(m: re.Match) -> str:
        lq, slot, rq = m.groups()
        if lq and rq:
            return f"`{slot[2:-2]}`"
        return lq + (repl[slot] if slot in repl else slot) + rq
    return _SLOT_RE.sub(sub, text)


def _failures_block(always_fail, flaky, errored, run_dir=None, optimizer=None,
                    budget: "feedback_digest.Budget | None" = None) -> str:
    """The per-iteration (a)/(b)/errored failure index for the prompt.

    The always-failing tasks, then the flaky ones (each worst first), share what is left of
    this prompt's feedback ``budget`` (``feedback_digest.fit``): all in full when they fit;
    otherwise the longest entries are condensed — a summary by the run's own ``optimizer``,
    else a deterministic cut, always representing the lowest-scoring trial — and tasks the
    budget cannot list are named. With ``run_dir`` a condensed entry's full text is written
    there and linked. Without ``run_dir`` (a unit render) long entries are cut, no link.
    """
    fd = feedback_digest
    budget = budget if budget is not None else fd.Budget()
    flaky = sorted(flaky, key=lambda pt: float(pt.get("reward", 0) or 0))
    got = fd.fit(list(always_fail) + flaky, budget.left, head=_fmt_head, run_dir=run_dir,
                 optimizer=optimizer)
    budget.spend(got.used)
    shown_ids = {str(pt.get("task_id")) for pt in got.shown}
    shown_af = [pt for pt in always_fail if str(pt.get("task_id")) in shown_ids]
    shown_fl = [pt for pt in flaky if str(pt.get("task_id")) in shown_ids]
    entry = lambda pt: got.entries[str(pt.get("task_id"))]
    lines: list[str] = []
    if got.condensed:
        lines.append("(Some entries are condensed to fit this prompt's feedback budget; each condensed "
                     "entry starts with every trial's reward and leads with the LOWEST-scoring trial. "
                     + ("Its full feedback, every trial, is in the linked file under ./"
                        f"{fd.DIR}/.)" if run_dir is not None else "Full traces are in ./trajectories/.)"))
        lines.append("")
    if always_fail:
        lines.append(f"## (a) {len(always_fail)} ALWAYS-failing task(s) — fix the shared "
                     "root cause (full traces in ./trajectories/):")
        lines += [entry(pt) for pt in shown_af]
        lines.append("")
    if flaky:
        lines.append(f"## (b) {len(flaky)} FLAKY task(s) — pass sometimes; make the good "
                     "behavior consistent (full traces in ./trajectories/):")
        lines.append("(reward is the mean over trials — the honest signal; listed lowest reward first. "
                     "Each [trial k reward r] block describes only those trials, not the whole task.)")
        lines += [entry(pt) for pt in shown_fl]
        lines.append("")
    if got.rest:
        lines.append(got.rest_line)
        lines.append("")
    if not always_fail and not flaky:
        lines.append("## No actionable failures in focus — seek a robustness/generalization gain "
                     "that does not regress the solid tasks.")
        lines.append("")
    if errored:
        ids = ", ".join(str(pt.get("task_id")) for pt in errored[:25])
        lines += [
            f"## Ignore — {len(errored)} task(s) are uncontrollable infrastructure errors",
            "These tasks had MOST of their trials abort with a run/infrastructure error "
            "AND a mean reward of ~0 — truly environment noise (timeouts/aborted runs), NOT "
            "a capability problem; no edit can fix them, so do not change anything on their "
            "account: " + ids,
            "(A task that merely had one errored trial but still mostly PASSES is NOT listed "
            "here — it is solid/flaky and must be protected, not ignored.)",
            "",
        ]
    return "\n".join(lines)


def _trials_of(pt: dict) -> int:
    """How many valid trials a per-task row was measured on (1 when it does not say)."""
    raw = pt.get("raw") or {}
    try:
        return max(1, int(raw.get("valid_trials") or pt.get("n") or 1))
    except (TypeError, ValueError):
        return 1


def _last_reject_verdict(cid: str, cand_val: SplitResult, current_val: SplitResult, last: dict) -> str:
    """``_last_reject_block`` under ``hc_feedback_split: train``: the verdict and the two val aggregates
    (the same numbers LEDGER.md shows), nothing per task. Built from scalars only, so no val task id,
    per-task reward or judge rationale can reach the prompt through it."""
    indecisive = bool((last.get("decision") or {}).get("indecisive"))
    outcome = ("was not accepted (the measurement could not decide; NOT evidence against the edit)"
               if indecisive else "was rejected")
    return "\n".join([
        f"## Last {'unaccepted' if indecisive else 'rejected'} candidate `{cid}` — the verdict only",
        f"`{cid}` scored {float(cand_val.reward or 0.0):.3f} on the held-out val split against the current "
        f"best's {float(current_val.reward or 0.0):.3f} and {outcome}; its edit was reverted. Val's per-task "
        "results are not shown to you, so this names no task and no judge feedback: do not guess which val "
        f"tasks moved. Its diff is in `./prior_iterations/{cid}/`; the train failures you can see are the "
        "current best's.",
    ])


def _last_reject_block(steps, current_val: SplitResult, run_dir=None, optimizer=None,
                       budget: "feedback_digest.Budget | None" = None) -> str:
    """The previous step's NOT-accepted candidate set against the current best, task by task.

    Hill-climb's prompt is built from the best's results only, and a rejected candidate's
    edits are reverted, so the next proposal never saw what its predecessor's edit actually
    did to the judge's verdicts: the rejected candidate's own feedback reached it only as raw
    trial files under ``./prior_iterations/<id>/trajectories/``. This block puts that feedback
    in the prompt for every task the candidate measurably moved (``movement`` — the same
    rule LEDGER.md uses): worse first, worst first, then better. The best's own feedback on
    the same tasks is in the failure index, so the two can be read side by side. Every task
    on the split is considered, whatever ``--focus`` narrows the failure index to.

    Kept consistent with the rest of the framework's per-task claims:
      * history ablation off (``history_enabled()`` false) → no block: it IS cross-iteration
        history, and ``prior_iterations/`` is not even created then;
      * ``ledger_noise_guard`` on and fewer than ``ledger_min_trials`` trials per task → the
        same "no causal claim" rule as LEDGER.md and the RESULT stamp: the changed tasks are
        listed under ONE neutral heading, never as worse/better;
      * an indecisive (unresolved) step is called "not accepted", not "rejected";
      * a pooled run's confirm stratum never reaches the prompt: only the proposer-visible
        split's rows are used, and if the splits cannot be read the block is dropped.
      * ``hc_feedback_split: train`` (``feedback_split == "train"``): the candidate was judged on
        val only, and val's per-task results are sealed from the proposer, so the block is the
        VERDICT alone (``_last_reject_verdict``): the two val aggregates, no task id, no per-task
        reward, no judge feedback.

    It takes about HALF of what is left of the prompt's feedback ``budget``
    (``feedback_digest.fit``, condensed + linked like the failure index), its own header lines
    included and charged; ``fit`` always lists at least one row, so a very small budget can be
    exceeded by that one entry. The failure index rendered after it gets ``budget.left``, so
    the prompt's feedback as a whole stays inside the budget. It sees only the steps of
    this ``hill_climb_loop`` call, so the first iteration after a resume has no block.
    """
    if not steps or not history_enabled():
        return ""
    last = steps[-1]
    if last.get("accepted") or not last.get("candidate_val"):
        return ""
    cid = str(last.get("candidate_id") or "the last candidate")
    cand_val = SplitResult.from_dict(last["candidate_val"])
    if run_dir is not None and feedback_split(run_dir) == "train":
        return _last_reject_verdict(cid, cand_val, current_val, last)
    cand_rows = list(cand_val.per_task or [])
    guard, min_trials, cfg_unread = False, 0, False
    if run_dir is not None:
        try:
            visible = set(map(str, run_dir.read_splits().ids(gate_split(run_dir))))
        except (OSError, ValueError, KeyError, AttributeError):
            return ""          # fail closed: cannot prove a row is not in the confirm stratum
        cand_rows = [pt for pt in cand_rows if str(pt.get("task_id")) in visible]
        try:
            gcfg = gatecfg.GateConfig.for_run(run_dir)
            guard, min_trials = bool(gcfg.ledger_noise_guard), int(gcfg.ledger_min_trials)
        except Exception:  # noqa: BLE001 — unreadable spec: assume the guard is on (no causal claim)
            cfg_unread = True
    mv = movement(current_val.per_task, cand_rows)
    if not mv["n_shared"]:
        return ""
    by_id = {str(pt.get("task_id")): pt for pt in cand_rows}
    par_by_id = {str(pt.get("task_id")): pt for pt in (current_val.per_task or [])}
    shared = [t for t in by_id if t in par_by_id and has_valid_trials(by_id[t])
              and has_valid_trials(par_by_id[t])]
    n_min = min([min(_trials_of(by_id[t]), _trials_of(par_by_id[t])) for t in shared] or [1])
    causal = not (cfg_unread or (guard and n_min < min_trials))
    rew = lambda rows, t: float(rows[t].get("reward", 0.0) or 0.0)
    vals = dict(mv["values"])
    if causal:
        worse = sorted(mv["broke"] + mv["regressed"], key=lambda t: vals[t][1] - vals[t][0])
        better = sorted(mv["fixed"] + mv["improved"], key=lambda t: vals[t][0] - vals[t][1])
        groups = [worse, better]
    else:
        changed = [t for t in shared if abs(rew(by_id, t) - rew(par_by_id, t)) > 1e-9]
        for t in changed:
            vals[t] = [rew(par_by_id, t), rew(by_id, t)]
        groups = [sorted(changed, key=lambda t: vals[t][1] - vals[t][0])]
    fd = feedback_digest
    budget = budget if budget is not None else fd.Budget()
    room = budget.left // 2
    indecisive = bool((last.get("decision") or {}).get("indecisive"))
    outcome = ("was not accepted (the measurement could not decide; NOT evidence against the "
               "edit)" if indecisive else "was rejected")
    head_lines = [
        f"## Last {'unresolved' if indecisive else 'rejected'} candidate `{cid}` vs the current "
        "best — ITS OWN judge feedback",
        f"`{cid}` scored {cand_val.reward:.3f} against the best's {current_val.reward:.3f} and "
        f"{outcome}; its edit was reverted. Below is ITS feedback on the tasks it moved "
        "(best → candidate reward in each head). The current best's feedback on the same "
        "tasks is in the failure index; compare the two to see which part of the edit did "
        f"what. Its diff and every trial are in `./prior_iterations/{cid}/`.",
    ]
    unres_ids = ", ".join(str(t) for t in mv["unresolved"][:40])
    unres_line = (("Moved by less than 2·SE (no claim either way): "
                   + (unres_ids if len(unres_ids) <= 1500 else f"{len(mv['unresolved'])} task(s)"))
                  if causal and mv["unresolved"] else "")
    fixed_cost = fd._size("\n".join(head_lines + [unres_line])) + 400   # + headings / rest line
    rows = [by_id[t] for g in groups for t in g]
    got = fd.fit(rows, max(0, room - fixed_cost),
                 head=lambda pt: (f"- {pt.get('task_id')} (best {vals[str(pt.get('task_id'))][0]:.2f}"
                                  f" → {cid} {vals[str(pt.get('task_id'))][1]:.2f}): "),
                 run_dir=run_dir, optimizer=optimizer)
    listed = lambda ids: [got.entries[t] for t in ids if t in got.entries]
    lines = head_lines + [""]
    if causal:
        lines.append(f"### Measurably WORSE than the best ({len(groups[0])}, moved > 2·SE) — "
                     "find what the edit broke here")
        lines += listed(groups[0]) or ["- (none)"]
        lines += ["", f"### Measurably BETTER than the best ({len(groups[1])}, moved > 2·SE) — "
                      "keep what caused these"]
        lines += listed(groups[1]) or ["- (none)"]
    else:
        why = ("the run's gate config could not be read" if cfg_unread else
               f"n={n_min} trial(s) per task is below ledger_min_trials={min_trials}")
        lines.append(f"### Changed vs the best ({len(groups[0])}) — {why}, so NO causal claim: "
                     "read these as context, not as what the edit broke or fixed")
        lines += listed(groups[0]) or ["- (none)"]
    if got.rest:
        lines += ["", f"(+{len(got.rest)} more moved task(s) not listed, over the feedback budget "
                      f"({fd.ENV_BUDGET}). Their trials are in `./prior_iterations/{cid}/trajectories/`.)"]
    if unres_line:
        lines += ["", unres_line]
    text = "\n".join(lines)
    budget.spend(fd._size(text))
    return text


def _optimizer_parallel(optimizer_name: str | None) -> bool:
    """Whether the resolved optimizer's harness can spawn parallel subagents.

    Reads the optional ``parallel: "true"`` flag from the optimizer registry row.
    Best-effort: an unknown agent / unreadable registry ⇒ False (sequential). This
    gates ONLY the parallel fan-out guidance in {{PARALLEL_NOTE}}.
    """
    if not optimizer_name:
        return False
    try:
        reg_path = _optimizer_registry_path()
        if not reg_path.is_file():
            return False
        from .specfile import read_yaml
        registry = read_yaml(reg_path.read_text(encoding="utf-8")) or {}
        row = registry.get(optimizer_name) or {}
        return str(row.get("parallel") or "").strip().lower() == "true"
    except Exception:  # noqa: BLE001
        return False


def _parallel_note(parallel: bool, optimizer_name: str | None) -> str:
    """The {{PARALLEL_NOTE}} block — gates the fan-out on the agent's capability."""
    if parallel:
        ref = f"./guidance/optimizer/{optimizer_name}.md" if optimizer_name else "./guidance/optimizer/"
        return ("Your agent supports parallel subagents/worktrees (see " + ref + "). FAN OUT to "
                "cover MANY clusters at once: one read-only subagent per trajectory-group to "
                "diagnose, then one edit-subagent per issue (each in its own worktree), then "
                "MERGE every edit into this ONE candidate with no conflicts. This is how a single "
                "iteration fixes many issues across many trajectories, not just the biggest one.")
    return ("Your agent runs single-threaded (no subagents). Still address as MANY clusters as you "
            "can in this ONE candidate — work through them in turn, drafting and keeping every "
            "real, safe fix, not just the biggest one.")


def _skill_dir(component: str, name: str) -> Path:
    """Folder of one skill, in either layout: ``<root>/<component>/<name>`` (source
    checkout) or flat ``<root>/<name>`` (what install.sh makes). Tries
    ``CAPEVOLVE_SKILLS_DIR`` first, then the repo's own ``skills/`` next to this file.
    Returns the source-layout path when nothing exists (callers check ``is_dir``)."""
    roots = []
    env = os.environ.get("CAPEVOLVE_SKILLS_DIR")
    if env:
        roots.append(Path(env))
    roots.append(Path(__file__).resolve().parents[2] / "skills")
    for root in roots:
        for cand in (root / component / name, root / name):
            if cand.is_dir():
                return cand
    return roots[-1] / component / name


def _own_skills_tree(here) -> Path | None:
    """The skills tree a script lives in: ``here`` is the script's folder. Flat install
    (``<root>/<skill>/scripts``) has the root at ``here.parents[1]``; a source checkout
    (``skills/<component>/<skill>/scripts``) at ``here.parents[2]``. Marked by
    ``_registry/manifest.json``."""
    here = Path(here).resolve()
    for i in (1, 2):
        if len(here.parents) > i:
            root = here.parents[i]
            if (root / "_registry" / "manifest.json").is_file():
                return root
    return None


def skills_root(here=None) -> Path:
    """The skills folder. An explicit ``CAPEVOLVE_SKILLS_DIR`` wins (the CLI and host set
    it on purpose so child scripts agree with the run). Otherwise the tree the calling
    script lives in (pass its folder as ``here``), then the source checkout's ``skills/``
    next to this package."""
    env = os.environ.get("CAPEVOLVE_SKILLS_DIR")
    if env:
        return Path(env)
    if here is not None:
        own = _own_skills_tree(here)
        if own is not None:
            return own
    return Path(__file__).resolve().parents[2] / "skills"


def skills_path(component: str, name: str, root=None) -> Path:
    """Layout-neutral folder of one skill (source ``<root>/<component>/<name>`` or the flat
    ``<root>/<name>`` install.sh makes). ``root`` overrides the search root; the source
    checkout is the last fallback."""
    if root is None:
        return _skill_dir(component, name)
    for cand in (Path(root) / component / name, Path(root) / name):
        if cand.is_dir():
            return cand
    return Path(root) / component / name


def optimizer_registry_path(here=None) -> Path:
    """``optimizers/registry.yaml``: ``$CAPEVOLVE_OPTIMIZER_REGISTRY`` when set and present (as the
    CLI and run-optimizer read it), then ``CAPEVOLVE_SKILLS_DIR``, then the tree the calling
    script lives in (``here``), then the source checkout."""
    reg = os.environ.get("CAPEVOLVE_OPTIMIZER_REGISTRY")
    if reg and Path(reg).is_file():
        return Path(reg)
    src = Path(__file__).resolve().parents[2] / "skills" / "optimizers" / "registry.yaml"
    roots = []
    env = os.environ.get("CAPEVOLVE_SKILLS_DIR")
    if env:
        roots.append(Path(env))
    own = _own_skills_tree(here) if here is not None else None
    if own is not None:
        roots.append(own)
    for r in roots:
        cand = r / "optimizers" / "registry.yaml"
        if cand.is_file():
            return cand
    return src


_optimizer_registry_path = optimizer_registry_path  # old private name, kept as an alias


def _load_capability_abstract(name: str, tag: str) -> tuple:
    """Import ``skills/capabilities/<name>/scripts/abstract.py``.

    Returns ``(module, None)`` or ``(None, why)``. The ``why`` exists because the
    failure mode here is SILENT-OFF: a moved skills tree or an import regression would
    otherwise disable enforcement with no trace, and the loop would go back to scoring
    invalid candidates while every test still passed. The caller logs it.
    """
    import importlib.util

    abstract_path = _skill_dir("capabilities", name) / "scripts" / "abstract.py"
    if not abstract_path.exists():
        return None, f"no abstract.py at {abstract_path}"
    try:
        spec = importlib.util.spec_from_file_location(f"capevolve_cap_{name}_{tag}",
                                                     abstract_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception as e:  # noqa: BLE001 — never abort the loop over an import
        return None, f"import failed: {type(e).__name__}: {e}"[:300]
    return mod, None


class _ValidationReport:
    """The {problems, warnings} a capability's ``validate()`` reported for a candidate."""

    def __init__(self, problems, warnings, by_capability):
        self.problems = list(problems)
        self.warnings = list(warnings)
        self.by_capability = dict(by_capability)

    @property
    def reason(self) -> str:
        shown = "; ".join(self.problems[:5])
        more = f" (+{len(self.problems) - 5} more)" if len(self.problems) > 5 else ""
        return f"candidate is not a valid {'/'.join(self.by_capability)}: {shown}{more}"

    def to_dict(self) -> dict:
        return {"problems": self.problems, "warnings": self.warnings,
                "by_capability": self.by_capability}


def _validate_diagnosis_json(cand_dir: Path, run_dir: RunDir | None = None,
                            val_tasks: list[str] | None = None) -> dict | None:
    """Validate DIAGNOSIS.json if present (advisory only, never blocks).
    
    Returns a dict with 'warnings' list, or None if file doesn't exist.
    Validation checks:
    - JSON is parseable
    - Task IDs in clusters are in val split
    - Edit cluster references exist
    - Edit file references exist in candidate
    
    All checks produce warnings only; validation never fails an iteration.
    """
    diag_path = cand_dir / "DIAGNOSIS.json"
    if not diag_path.exists():
        return None
    
    warnings: list[str] = []
    
    try:
        content = diag_path.read_text(encoding="utf-8")
        diag = json.loads(content)
    except json.JSONDecodeError as e:
        warnings.append(f"DIAGNOSIS.json is not valid JSON: {e}")
        if run_dir:
            run_dir.log_event("diagnosis_validation_warning", 
                            candidate=diag.get("candidate", "unknown"),
                            warning="Invalid JSON")
        return {"warnings": warnings}
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Could not read DIAGNOSIS.json: {e}")
        return {"warnings": warnings}
    
    # Validate structure
    if not isinstance(diag, dict):
        warnings.append("DIAGNOSIS.json root must be an object")
        return {"warnings": warnings}
    
    # Build cluster ID set for reference checking
    cluster_ids = set()
    clusters = diag.get("clusters", [])
    if not isinstance(clusters, list):
        warnings.append("'clusters' must be an array")
    else:
        for i, cluster in enumerate(clusters):
            if not isinstance(cluster, dict):
                warnings.append(f"clusters[{i}] must be an object")
                continue
            cid = cluster.get("id")
            if cid:
                cluster_ids.add(str(cid))
            
            # Check task IDs if val_tasks provided
            if val_tasks:
                tasks = cluster.get("tasks", [])
                if isinstance(tasks, list):
                    for task_id in tasks:
                        if str(task_id) not in val_tasks:
                            warnings.append(
                                f"Cluster '{cid}': task '{task_id}' not in val split"
                            )
    
    # Validate edits
    edits = diag.get("edits", [])
    if not isinstance(edits, list):
        warnings.append("'edits' must be an array")
    else:
        for i, edit in enumerate(edits):
            if not isinstance(edit, dict):
                warnings.append(f"edits[{i}] must be an object")
                continue
            
            # Check cluster references
            edit_clusters = edit.get("clusters", [])
            if isinstance(edit_clusters, list):
                for cref in edit_clusters:
                    if str(cref) not in cluster_ids:
                        warnings.append(
                            f"Edit '{edit.get('id', i)}': references unknown cluster '{cref}'"
                        )
            
            # Check file references
            files = edit.get("files", [])
            if isinstance(files, list):
                for fname in files:
                    fpath = cand_dir / fname
                    if not fpath.exists():
                        warnings.append(
                            f"Edit '{edit.get('id', i)}': references non-existent file '{fname}'"
                        )
    
    if warnings and run_dir:
        run_dir.log_event("diagnosis_validation_warnings",
                        candidate=diag.get("candidate", "unknown"),
                        warnings=warnings)
    
    return {"warnings": warnings, "diagnosis": diag}


def _parse_process_md_tables(process_text: str) -> dict | None:
    """Fallback: extract diagnosis from PROCESS.md tables when DIAGNOSIS.json absent.
    
    Parses the "Ranked issue list" and "Changes made this iteration" tables
    from PROCESS.md and returns a diagnosis-like structure.
    
    Returns None if tables cannot be parsed.
    """
    if not process_text:
        return None
    
    clusters = []
    edits = []
    
    # Extract "Ranked issue list" table
    # Format: | rank | cluster | tasks | shared root cause | tag | planned change class |
    ranked_match = re.search(
        r'##\s+Ranked issue list.*?\n\|[^\n]+\|\n\|[-\s|]+\|\n((?:\|[^\n]+\|\n)+)',
        process_text, re.IGNORECASE | re.DOTALL
    )
    if ranked_match:
        table_rows = ranked_match.group(1).strip().split('\n')
        for row in table_rows:
            if not row.strip():
                continue
            cells = [c.strip() for c in row.split('|')[1:-1]]  # Skip empty first/last
            if len(cells) >= 5:
                cluster_id = cells[1] if len(cells) > 1 else ""
                tasks_str = cells[2] if len(cells) > 2 else ""
                # Parse task IDs from various formats: "task1, task2" or "task1 task2"
                task_ids = [t.strip() for t in re.split(r'[,\s]+', tasks_str) if t.strip()]
                root_cause = cells[3] if len(cells) > 3 else ""
                tag = cells[4] if len(cells) > 4 else ""
                
                if cluster_id and cluster_id != "cluster":  # Skip header row
                    clusters.append({
                        "id": cluster_id,
                        "name": root_cause[:50] if root_cause else cluster_id,
                        "detail": root_cause,
                        "tasks": task_ids,
                        "tag": tag
                    })
    
    # Extract "Changes made this iteration" table
    # Format: | cluster | edit class | file / tool | what & why | protects passing? |
    changes_match = re.search(
        r'##\s+Changes made this iteration.*?\n\|[^\n]+\|\n\|[-\s|]+\|\n((?:\|[^\n]+\|\n)+)',
        process_text, re.IGNORECASE | re.DOTALL
    )
    if changes_match:
        table_rows = changes_match.group(1).strip().split('\n')
        for i, row in enumerate(table_rows):
            if not row.strip():
                continue
            cells = [c.strip() for c in row.split('|')[1:-1]]
            if len(cells) >= 4:
                cluster_ref = cells[0] if len(cells) > 0 else ""
                edit_class = cells[1] if len(cells) > 1 else ""
                files = cells[2] if len(cells) > 2 else ""
                what_why = cells[3] if len(cells) > 3 else ""
                
                if cluster_ref and cluster_ref != "cluster":  # Skip header row
                    # Parse file names from "file / tool" column
                    file_list = [f.strip() for f in files.split(',') if f.strip()]
                    if not file_list:
                        file_list = [files] if files else []
                    
                    edits.append({
                        "id": f"E{i+1}",
                        "title": what_why[:100] if what_why else edit_class,
                        "files": file_list,
                        "lever": edit_class,
                        "clusters": [cluster_ref] if cluster_ref else []
                    })
    
    if not clusters and not edits:
        return None
    
    return {
        "candidate": "unknown",
        "headline": "Parsed from PROCESS.md tables",
        "clusters": clusters,
        "edits": edits,
        "skipped": [],
        "techniques": [],
        "_source": "process_md_fallback"
    }


def _capability_validate(capabilities, cand_dir: Path,
                         parent_dir: Path | None = None,
                         run_dir: RunDir | None = None) -> _ValidationReport | None:
    """Validate a candidate against each capability's OWN rules (generic, per-capability).

    Calls ``validate(cand_dir)`` on every ``skills/capabilities/<name>/scripts/abstract.py``
    that defines it. Returns None when no capability offered a usable signal, so
    callers behave exactly as before for capabilities without the handler.

    Problems the PARENT already had are dropped: a pre-existing violation (a seed
    skill whose body is already over budget, say) is not something one edit can be
    blamed for, and voiding every step over it would wedge the run. What is
    reported is what this edit INTRODUCED. Numbers are normalized when comparing so
    "612 lines" → "615 lines" still counts as pre-existing.
    """
    caps = [c for c in (capabilities or []) if c]
    if not caps:
        return None

    def unavailable(name, why):
        # Enforcement that turns itself off quietly is the defect this hook exists to
        # remove, so say so in the run record rather than leaving it to be inferred.
        if run_dir is not None:
            run_dir.log_event("capability_validate_unavailable", capability=name, reason=why)

    def _run(name, mod, d):
        try:
            v = mod.validate(Path(d))
        except Exception as e:  # noqa: BLE001 — never let a handler abort the loop
            unavailable(name, f"validate() raised: {type(e).__name__}: {e}"[:300])
            return None
        if not isinstance(v, dict):
            unavailable(name, f"validate() returned {type(v).__name__}, expected dict")
            return None
        return v

    problems: list[str] = []
    warnings: list[str] = []
    by_cap: dict[str, dict] = {}
    got_signal = False
    for name in caps:
        mod, why = _load_capability_abstract(name, "validate")
        if mod is None:
            unavailable(name, why)
            continue
        if not hasattr(mod, "validate"):
            unavailable(name, "abstract.py defines no validate()")
            continue
        v = _run(name, mod, cand_dir)
        if v is None:
            continue
        got_signal = True
        pre = set()
        if parent_dir is not None:
            pv = _run(name, mod, parent_dir)
            if pv:
                pre = {_norm_problem(p) for p in pv.get("problems", [])}
        new = [p for p in v.get("problems", []) if _norm_problem(p) not in pre]
        problems += [f"{name}: {p}" for p in new]
        warnings += [f"{name}: {w}" for w in v.get("warnings", [])]
        by_cap[name] = {"ok": bool(v.get("ok")), "problems": new,
                        "warnings": v.get("warnings", []),
                        "pre_existing": sorted(pre)}
    if not got_signal:
        return None
    return _ValidationReport(problems, warnings, by_cap)


def _norm_problem(text: str) -> str:
    return re.sub(r"\d+", "N", str(text))


def _capability_is_empty(capabilities, cand_dir: Path) -> bool | None:
    """Whether the candidate is an EMPTY seed, from the capabilities' own ``is_empty()``.

    Imports each ``skills/capabilities/<name>/scripts/abstract.py`` (same loader pattern
    as ``check.py``) and calls ``is_empty(cand_dir)``. Returns True only if EVERY
    capability reports empty, False if ANY reports non-empty, and None when the signal
    can't be obtained (no capabilities, missing abstract, or no ``is_empty`` — older
    capabilities) so callers fall back to the reward heuristic.
    """
    caps = [c for c in (capabilities or []) if c]
    if not caps:
        return None
    import importlib.util

    complete = True  # did we get a usable is_empty() from EVERY requested capability?
    for name in caps:
        abstract_path = _skill_dir("capabilities", name) / "scripts" / "abstract.py"
        if not abstract_path.exists():
            complete = False
            continue
        try:
            mod, _why = _load_capability_abstract(name, "isempty")
            if mod is None:
                complete = False
                continue
            is_empty = getattr(mod, "is_empty", None)
            if is_empty is None:
                complete = False
                continue
            if not is_empty(cand_dir):
                return False  # any non-empty capability => definitely not an empty seed
        except Exception:  # noqa: BLE001 — never break the loop over instructions rendering
            complete = False
            continue
    # No capability reported non-empty. Only claim "empty" if we heard a reliable
    # signal from EVERY capability; otherwise return None so the caller falls back
    # to the reward heuristic rather than over-claiming emptiness.
    return True if complete else None


def _empty_seed_note(current_val: SplitResult, seed_empty: bool | None = None) -> str:
    """Return a guidance block when the capability started from an empty seed.

    ``seed_empty`` is the authoritative signal — computed from the capability's own
    ``is_empty()`` on the current best candidate (see ``_capability_is_empty``). When it
    is provided we trust it directly. Only when it is ``None`` (the abstract has no
    ``is_empty``, or the caller could not compute it) do we fall back to the reward
    heuristic: reward ≈ 0 with every task failing. That fallback is deliberately NOT
    used when we have the real signal, because a genuinely hard benchmark whose real
    (non-empty) seed scores 0 at baseline would otherwise be wrongly told the directory
    is empty and to "create from scratch".
    """
    if seed_empty is False:
        return ""
    if seed_empty is None:
        # No authoritative signal — fall back to the reward heuristic.
        if current_val.reward > 1e-9:
            return ""
        per = current_val.per_task
        if not per:
            return ""
        eps = 1e-9
        if any((pt.get("reward", 0) or 0) > eps for pt in per):
            return ""
    return (
        "## EMPTY SEED — create the capability from scratch\n"
        "The capability directory is EMPTY (no pre-existing content). This is the first "
        "iteration starting from a blank slate. Your job is to CREATE the initial capability "
        "content — not edit existing files (there are none). Analyze the failing trajectories "
        "in `./trajectories/` to understand what the agent needs, then create the capability "
        "files from scratch (e.g. SKILL.md, prompt.txt, tools.json, policy.md — whatever the "
        "capability type requires). Read `./guidance/<cap>/SKILL.md` for the expected file "
        "format and structure. A good initial capability addresses the most common failure "
        "patterns visible in the trajectories.\n"
    )


def _focus_instructions(current_val: SplitResult, focus_ids, label: str,
                        capabilities=None, algorithm: str = "hill-climb",
                        instructions_file=None, bench_repo: str | None = None,
                        optimizer_name: str | None = None,
                        seed_empty: bool | None = None,
                        target_reader: str = "", run_dir=None, optimizer=None,
                        feedback_budget: "feedback_digest.Budget | None" = None,
                        split: str = "val", gate_val: SplitResult | None = None,
                        parent_dir: Path | None = None) -> str:
    """Render one iteration's INSTRUCTIONS by substituting dynamic blocks into the
    optimizer-instructions template. ``run_dir`` enables the full-feedback files and, with the
    run's ``optimizer``, the feedback summaries (``feedback_digest``); without them long entries
    are cut, not summarized. ``feedback_budget`` is what is left of this prompt's feedback
    budget after the caller's own feedback blocks (default: all of it).

    ``current_val`` is the result the failure lists are built from, on ``split``. Under
    ``hc_feedback_split: train`` that is the parent's TRAIN result (``split="train"``) and ``gate_val``
    is its val result, of which only the aggregate reward reaches the prompt (the judged-by brief).

    The static framing (analyze → ideate → edit, the read-pointers, the code-bearing
    tools guidance, the economy footer) lives in the template file — authored by the
    intake phase per benchmark, with a generic default shipped in ``templates/``. Only
    the per-iteration data (the focus summary, the failure index, the capability/algorithm
    briefs, the benchmark-repo pointer) is computed here and substituted.
    """
    per_all = current_val.per_task
    per = ([pt for pt in per_all if pt.get("task_id") in set(focus_ids)]
           if focus_ids is not None else per_all)
    errored, always_fail, flaky, solid = _classify(per)
    n = len(per)
    # Non-regression is a constraint over the WHOLE val split, not just the focus set:
    # an edit aimed at one focused task must still not break a passing task outside it.
    # Classifying the focused subset alone made ``_passing_block`` empty for every
    # narrow focus, silently dropping the only explicit protect-these-ids instruction.
    protect = solid if focus_ids is None else _classify(per_all)[3]

    # The counts are over the FOCUS SET; ``_passing_block`` below counts the whole val
    # split. Say which, or a narrow focus renders "0 solid" one line above
    # "Currently PASSING (1 task(s))" and the prompt contradicts itself.
    on = "train" if split == "train" else "val"
    scope = "tasks" if focus_ids is None else f"focused task(s) of {len(per_all)} on {on}"
    focus_summary = (
        f"Focus: {label}. Current {on} reward {current_val.reward:.3f}: "
        f"{len(solid)} solid / {len(flaky)} flaky / {len(always_fail)} failing"
        + (f" / {len(errored)} infra-errored" if errored else "") + f" of {n} {scope}."
    )
    failures = _failures_block(always_fail, flaky, errored, run_dir=run_dir, optimizer=optimizer,
                               budget=feedback_budget)
    passing = _passing_block(protect) if history_enabled() else ""
    if parent_dir is None and run_dir is not None:
        parent_dir = run_dir.candidate_dir(run_dir.best_id or "seed")
    cap = _capability_brief(capabilities, root=parent_dir)
    split_mode = gatecfg.GateConfig.for_run(run_dir).split_mode if run_dir is not None else ""
    algo = _algorithm_brief(
        gate_val if (on == "train" and gate_val is not None) else current_val, algorithm,
        split="train" if on == "train" else "val", split_mode=split_mode)
    bench = (f"- The benchmark / runner source is at `{bench_repo}` — read-only context "
             "you may consult to understand tools, scoring, or task structure."
             if bench_repo else "")

    parallel_note = _parallel_note(_optimizer_parallel(optimizer_name), optimizer_name)
    empty_note = _empty_seed_note(current_val, seed_empty=seed_empty)
    repl = {
        "{{FOCUS_SUMMARY}}": focus_summary,
        "{{FAILURES}}": failures,
        "{{PASSING}}": passing,
        "{{CAP_BRIEF}}": cap,
        "{{ALGO_BRIEF}}": algo,
        "{{BENCH_REPO}}": bench,
        "{{PARALLEL_NOTE}}": parallel_note,
        "{{EMPTY_SEED}}": empty_note,
        "{{TARGET_READER}}": target_reader,
    }

    tmpl_path = Path(instructions_file) if instructions_file else _DEFAULT_INSTRUCTIONS_TEMPLATE
    tmpl = why = None
    try:
        if tmpl_path.exists():
            tmpl = tmpl_path.read_text(encoding="utf-8")
        else:
            why = "does not exist"
    except OSError as e:
        why = f"could not be read ({e})"
    if tmpl and "{{FOCUS_SUMMARY}}" in tmpl:
        return _fill_slots(tmpl, repl)
    if tmpl:
        why = "has no {{FOCUS_SUMMARY}} placeholder, so it cannot be rendered"
    # Falling back is a fact worth stating: the optimizer is about to read cap-evolve's
    # GENERIC template instead of the capability-scoped one the spec named, and a step
    # that did not get what it needed must not look like a step that had nothing to
    # propose (#252). Named file => always a diagnostic; unnamed => nothing to say.
    if instructions_file:
        print(f"warning: optimizer instructions template {tmpl_path} {why} — "
              f"falling back to cap-evolve's generic template", file=sys.stderr, flush=True)

    # Fallback (template unreadable): assemble a minimal but complete prompt so a run
    # never breaks just because the template file is missing.
    parts = [
        "# Optimize the capability — analyze this step's trajectories in ./trajectories/, "
        "then fix MANY root causes in this ONE candidate and STOP.",
        target_reader,
        focus_summary, "",
        empty_note,
        "FIRST read ./guidance/<cap>/SKILL.md for EVERY capability and "
        "./guidance/optimizer/<name>.md (your subagent/parallelism features) IN FULL "
        "before diagnosing. Then read ./trajectories/ (full traces), ./guidance/sources/ "
        "(data models/types — read before writing tool code)"
        + (", ./LEDGER.md (facts), the whole ./JOURNAL.md (handover) and ./RUNMAP.md + "
           "./prior_iterations/; fill ./PROCESS.md and APPEND your entry to ./JOURNAL.md. "
           if history_enabled() else "; fill ./PROCESS.md. ")
        + "The prompt and the tools are equally fair game.",
        bench, "", failures, passing, cap, "", algo, "",
        "Address EVERY failure cluster you found, not just the biggest. The DEFAULT fix "
        "for a violated rule/precondition/formula is to move it INTO THE CODE BODY of the "
        "EXISTING tool it governs — an in-body validation/normalization that raises an "
        "ACTIONABLE error — NOT a docstring or prompt restatement. Editing the CODE of "
        "MANY existing tools is the expected shape of a strong iteration; adding one new "
        "tool while leaving rules as prose is the failure mode to avoid. Prose/docstring "
        "edits are reserved for genuine KNOWLEDGE gaps (a format/criterion the agent "
        "cannot derive); rule VIOLATIONS go in code. A strong iteration also ships, where "
        "useful: validation/workflow/composite tools for behavioral clusters, enriched "
        "tool returns + actionable error messages, corrected handlers, and new tools. "
        "Non-regression is a design constraint on each INDIVIDUAL fix (scope each guard "
        "so it doesn't alter a passing task's code path), NOT a reason to make fewer "
        "fixes. If you edited the BODY of fewer than ~3 EXISTING tools or converted fewer "
        "than half the rule-violations you found into in-code checks, you under-used the "
        "iteration — new tools and docstring edits do NOT count toward that bar. The "
        "measure is how MANY real clusters you fix in-code, not how much you spend.",
    ]
    return "\n".join(p for p in parts if p is not None)


@dataclass
class OptimizerContext:
    """The optimizer's read-context for one iteration — assembled ONE way, for EVERY
    algorithm.

    ``docs/ARCHITECTURE.md`` ("What the optimizer receives each iteration") is a
    property of the *harness*, not of hill-climb: the capability skill(s) (as
    ``./guidance/<cap>/`` and natively placed), the diagnose method, the parent step's
    trajectories, the supporting sources, and the prior candidates' per-task impact.
    Every algorithm loop takes one of these and calls ``inject()`` + ``instructions()``,
    so an algorithm cannot silently run on a thinner prompt than its siblings.

    Deliberately algorithm-AGNOSTIC: nothing here branches on who is calling. The two
    genuinely per-algorithm inputs are parameters — ``algorithm`` (selects the algorithm
    brief) and ``extra`` (the caller's own block, e.g. gepa's reflective-dataset
    pointer).

    **Agent mode composes the blocks instead of the whole prompt.** ``instructions()``
    renders the per-iteration contract — "fix many root causes in this ONE candidate and
    STOP; the harness re-scores you" — which is false for an agent that owns the whole
    search, evaluates, and gates. So an agent-mode host must NOT call ``instructions()``;
    it calls ``inject()`` plus the ``*_brief()`` accessors below and frames its own loop.
    Those accessors exist because a host that hand-wrote equivalents ran without the
    measured guidance the deterministic path has always had — ``_CAP_EDIT_SPACE``'s
    "write a code-bearing tool" block and the target-reader block — and its optimizer
    correspondingly only ever edited prose.
    """

    capabilities: tuple = ()
    optimizer_name: str | None = None
    capability_sources: tuple = ()
    project_dir: Path | None = None
    instructions_file: str | None = None
    bench_repo: str | None = None
    target_reader: str = ""
    memory_skill: str = "md-files"

    # ---- construction from an algorithm run.py --------------------------------

    @staticmethod
    def add_arguments(p) -> None:
        """Declare the optimizer-context flags on an algorithm's argument parser.

        One definition, so `cap-evolve run` can forward the same flags to any
        algorithm instead of gating them to whichever one happened to implement them.
        """
        p.add_argument("--capabilities", default="",
                       help="comma-separated capability skills under optimization (e.g. "
                            "'system-prompt,tools'); surfaced to the optimizer so it knows "
                            "the allowed edit space")
        p.add_argument("--instructions-file", default=None,
                       help="optimizer-instructions template (intake-authored) to render the "
                            "per-iteration prompt from; defaults to the shipped template")
        p.add_argument("--bench-repo", default=None,
                       help="path to the benchmark/runner source, surfaced to the optimizer "
                            "as read-only context")
        p.add_argument("--optimizer-name", default=None,
                       help="resolved optimizer name (registry row); used to copy that "
                            "optimizer's features reference into the optimizer workdir and "
                            "to place the skills where it natively discovers them")
        p.add_argument("--capability-sources", default="",
                       help="comma-separated supporting source files (data models / types "
                            "the tools import) copied verbatim into the optimizer's "
                            "./guidance/sources/; resolved relative to --project")
        p.add_argument("--target-model", default="",
                       help="consuming/runtime model id or tier keyword (frontier|strong|mid|weak)")
        p.add_argument("--target-profile-file", default=None,
                       help="optional project-local brief overriding the tier's built-in brief")
        p.add_argument("--memory-skill", default=None,
                       help="cross-iteration memory scheme (md-files|wiki); defaults to md-files")

    @classmethod
    def from_args(cls, args, run_dir: RunDir | None = None) -> "OptimizerContext":
        """Build the context from a parsed ``argparse`` namespace (+ ``--project``).

        Resolves the consuming-LLM profile once and, when ``run_dir`` is given, logs it
        so report/dashboard surface it for every algorithm.
        """
        def _csv(v):
            if not v:
                return ()
            return tuple(x.strip() for x in str(v).split(",") if x.strip())

        from . import target_profile as _tp
        project = getattr(args, "project", None)
        profile = _tp.resolve(getattr(args, "target_model", "") or "",
                              getattr(args, "target_profile_file", None),
                              project_dir=project)
        if run_dir is not None and not profile.is_agnostic:
            run_dir.log_event("target_profile", model=profile.model, tier=profile.tier,
                              suggested_num_trials=profile.suggested_num_trials,
                              resolution_note=profile.resolution_note)
        return cls(
            capabilities=_csv(getattr(args, "capabilities", "")),
            optimizer_name=getattr(args, "optimizer_name", None),
            capability_sources=_csv(getattr(args, "capability_sources", "")),
            project_dir=Path(project) if project else None,
            instructions_file=getattr(args, "instructions_file", None),
            bench_repo=getattr(args, "bench_repo", None),
            target_reader=_tp.reader_block(profile),
            memory_skill=getattr(args, "memory_skill", None) or "md-files",
        )

    @classmethod
    def from_spec(cls, spec: dict, *, project_dir: Path | None = None,
                  optimizer_name: str | None = None) -> OptimizerContext:
        """Build a context from a ``capevolve.yaml`` dict rather than argparse args.

        The sibling of ``from_args`` for callers that hold a spec — an agent-mode host has
        one and no argparse namespace. Same fields, same target-profile resolution, so the
        two construction paths cannot drift into handing out different context.
        """
        from . import target_profile as _tp

        profile = _tp.resolve(str(spec.get("target_model") or ""), None,
                             project_dir=project_dir)
        return cls(
            capabilities=tuple(c for c in (spec.get("capabilities") or []) if c),
            optimizer_name=optimizer_name,
            capability_sources=tuple(s for s in (spec.get("capability_sources") or []) if s),
            project_dir=Path(project_dir) if project_dir else None,
            instructions_file=(str(spec.get("optimizer_instructions_file") or "") or None),
            bench_repo=(str(spec.get("bench_repo") or "") or None),
            target_reader=_tp.reader_block(profile),
            memory_skill=str(spec.get("memory_skill") or "md-files"),
        )

    # ---- reusable prompt blocks ----------------------------------------------
    # Public because agent mode needs the same measured guidance without the
    # per-iteration contract that instructions() wraps around it. Each returns "" when it
    # has nothing to say, so a caller can concatenate unconditionally.

    def capability_brief(self, root: Path | None = None) -> str:
        """What the capability is and the FULL allowed edit space, per declared capability.

        Carries ``_CAP_EDIT_SPACE`` — including the measured "highest-leverage edit is a new
        code-bearing tool, because a deterministic tool can't be forgotten the way a prompt
        rule can" guidance. A prompt that omits this is how an optimizer with tool code in
        scope spends every round rewording prose.
        """
        return _capability_brief(list(self.capabilities), root=root)

    def reader_brief(self) -> str:
        """Who consumes the capability at runtime, and what that implies for the edit.

        Resolved from ``target_model``: when the reader is weaker than the optimizer, prefer
        explicit rules, worked examples and code enforcement over terse prose. Empty for an
        agnostic profile.
        """
        return self.target_reader or ""

    def empty_seed_brief(self, parent_dir: Path | None,
                         current_val: SplitResult | None = None) -> str:
        """Guidance for a capability that starts EMPTY (author it, don't refine it).

        Uses the capability's own ``is_empty()`` when available and falls back to the reward
        heuristic only without it — the same precedence ``instructions()`` applies. Needed by
        any no-skill control (an arm that blanks the seed to measure "author from nothing").
        """
        seed_empty = (_capability_is_empty(list(self.capabilities), parent_dir)
                      if parent_dir is not None else None)
        if current_val is None:
            if seed_empty is not True:
                return ""
            return _empty_seed_note(SplitResult(split="val", reward=0.0, stderr=0.0,
                                                per_task=[]), seed_empty=True)
        return _empty_seed_note(current_val, seed_empty=seed_empty)

    def render_template(self, text: str, *, parent_dir: Path | None = None,
                        current_val: SplitResult | None = None) -> str:
        """Fill an instructions template's slots with what a NON-per-iteration caller knows.

        The per-iteration slots (``FOCUS_SUMMARY`` / ``FAILURES`` / ``PASSING`` /
        ``ALGO_BRIEF``) describe one scored step and one gate the caller does not own, so they
        render empty here — an agent-mode driver diagnoses and gates for itself and would be
        reading a stale snapshot of someone else's iteration. Everything else is filled from
        the same functions ``_focus_instructions`` uses.

        The alternative — passing the template through raw — reaches the agent as literal
        ``{{TARGET_READER}}`` braces, which the parity test already treats as a defect on the
        deterministic side.
        """
        repl = {
            "{{TARGET_READER}}": self.reader_brief(),
            "{{CAP_BRIEF}}": self.capability_brief(),
            "{{EMPTY_SEED}}": self.empty_seed_brief(parent_dir, current_val),
            "{{BENCH_REPO}}": (
                f"- The benchmark / runner source is at `{self.bench_repo}` — read-only "
                "context you may consult to understand tools, scoring, or task structure."
                if self.bench_repo else ""),
            "{{PARALLEL_NOTE}}": _parallel_note(_optimizer_parallel(self.optimizer_name),
                                                self.optimizer_name),
            # Per-iteration, deliberately blank — see the docstring.
            "{{FOCUS_SUMMARY}}": "",
            "{{FAILURES}}": "",
            "{{PASSING}}": "",
            "{{ALGO_BRIEF}}": "",
        }
        text = _fill_slots(text, repl)
        # Any slot the template carries that this method does not know about would otherwise
        # reach the reader as literal braces. Drop them rather than ship a broken document.
        return re.sub(r"\{\{[A-Z0-9_]+\}\}", "", text)

    # ---- the two things every algorithm needs --------------------------------

    def inject(self, adapter, run_dir: RunDir, workdir: Path, *, split: str,
               tag: str | None = None, parent_dir: Path | None = None) -> None:
        """Copy this context into ``workdir`` (trajectories + guidance + native skills).

        ``parent_dir``: the candidate ``workdir`` was copied from, for the helper gate's self-check (its lint and
        smoke compare against the parent). Callers whose ``workdir`` is not a copy of one parent pass None."""
        _inject_optimizer_context(adapter, run_dir, workdir, split=split,
                                  capabilities=list(self.capabilities),
                                  optimizer_name=self.optimizer_name,
                                  capability_sources=list(self.capability_sources),
                                  project_dir=self.project_dir, tag=tag,
                                  memory_skill=self.memory_skill)
        if self.memory_skill and self.memory_skill != "md-files":
            _inject_memory_skill_guidance(run_dir, workdir, self.memory_skill)
        # The helper gate's config for the optimizer's own check (nothing is written when the gate is off).
        from . import helper_gate
        helper_gate.write_self_check(run_dir, workdir, self.project_dir, parent_dir=parent_dir)

    def augment_instructions(self, instructions: str, workdir: Path, run_dir: RunDir) -> str:
        """Seed this run's chosen ``memory_skill``'s files and append its pointer text, and, when ``inject`` wrote
        the helper gate's self-check config, the note that tells the optimizer to run it."""
        from . import helper_gate
        text = resolve_memory(self.memory_skill).augment_instructions(instructions, workdir, run_dir)
        if (Path(workdir) / helper_gate.SELF_CHECK_CONFIG).is_file():
            text = f"{text}\n\n{helper_gate.SELF_CHECK_NOTE}"
        return text

    def write_handover(self, run_dir: RunDir, workdir: Path, cid: str, **kwargs) -> None:
        """Record this iteration's handover the way the chosen ``memory_skill`` wants it."""
        resolve_memory(self.memory_skill).write_handover(run_dir, workdir, cid, **kwargs)

    def instructions(self, current_val: SplitResult, focus_ids, label: str, *,
                     algorithm: str, parent_dir: Path | None = None,
                     extra: str = "", run_dir: RunDir | None = None,
                     optimizer: "OptimizerFn | None" = None,
                     feedback_budget: "feedback_digest.Budget | None" = None,
                     split: str = "val", gate_val: SplitResult | None = None) -> str:
        """Render this iteration's prompt from the shared template.

        ``parent_dir`` (the candidate being forked) enables the empty-seed note;
        ``extra`` is appended verbatim for the caller's own block. When ``extra`` carries
        feedback too (GEPA's reflection, SkillOpt's slow update), the caller builds it from a
        ``feedback_digest.Budget`` and passes the same object as ``feedback_budget``, so the
        whole prompt's feedback stays inside ONE budget.

        ``split``/``gate_val``: see ``_focus_instructions`` (hill-climb's ``hc_feedback_split: train``).
        """
        seed_empty = (_capability_is_empty(list(self.capabilities), parent_dir)
                      if parent_dir is not None else None)
        text = _focus_instructions(
            current_val, focus_ids, label, capabilities=list(self.capabilities),
            algorithm=algorithm, instructions_file=self.instructions_file,
            bench_repo=self.bench_repo, optimizer_name=self.optimizer_name,
            seed_empty=seed_empty, target_reader=self.target_reader, run_dir=run_dir,
            optimizer=optimizer, feedback_budget=feedback_budget, split=split, gate_val=gate_val,
            parent_dir=parent_dir)
        return (text.rstrip() + "\n\n" + extra.strip() + "\n") if extra.strip() else text


def parse_protected_paths(value) -> tuple[str, ...] | None:
    """Spec/CLI value → glob patterns, or ``None`` meaning the seal is OFF.

    Accepts a comma-separated string or a list. The literal ``default`` expands to
    ``integrity.DEFAULT_PATTERNS``, so a project can seal the usual eval surface
    without restating it. Empty/absent ⇒ ``None`` ⇒ unchanged behavior.
    """
    if not value:
        return None
    items = [v.strip() for v in value.split(",")] if isinstance(value, str) else [str(v).strip() for v in value]
    pats: list[str] = []
    for v in items:
        if not v:
            continue
        pats.extend(integrity.DEFAULT_PATTERNS if v == "default" else [v])
    return tuple(pats) or None


def _convergence_observations(steps) -> list:
    """Steps → ``convergence.Observation``s, in order.

    Steps with no ``candidate_val`` (a tampered/indecisive step) are SKIPPED, not
    counted as non-improving: the candidate was never measured, so it is no evidence
    about the trend either way.
    """
    out = []
    for s in steps:
        cv = s.get("candidate_val")
        if not cv:
            continue
        out.append(convergence_mod.Observation(
            id=s.get("candidate_id", ""), reward=float(cv.get("reward") or 0.0),
            accepted=bool(s.get("accepted")), stderr=float(cv.get("stderr") or 0.0)))
    return out


def hill_climb_loop(
    adapter,
    *,
    run_dir: RunDir,
    optimizer: OptimizerFn,
    current_val: SplitResult,
    focus: str = "all",
    max_iterations: int = 10,
    n_trials: int = 1,
    gate_kwargs: dict | None = None,
    algorithm: str = "hill_climb",
    no_regression: bool = False,
    store=None,
    capabilities=None,
    instructions_file=None,
    bench_repo: str | None = None,
    optimizer_name: str | None = None,
    capability_sources=None,
    project_dir: Path | None = None,
    target_model: str = "",
    target_profile_file: str | None = None,
    protected_patterns=None,
    convergence: bool = False,
    ctx: "OptimizerContext | None" = None,
) -> dict:
    """The loop behind the ``hill-climb`` skill's three ``--focus`` schedules
    (all / cyclic / hardest-first).

    They differ only in the *focus schedule* — which tasks each iteration's
    reflection emphasizes — and (for hardest-first) the order. Parent is always
    the current best (global hill-climb). The ``gepa`` algorithm uses its own
    per-instance frontier and parent selection (see ``cap_evolve.gepa``).

    ``protected_patterns`` seals the eval surface (see ``run_step``); ``convergence``
    turns on the graded plateau signal (warn → paradigm_shift → stop). Both default
    off, so a caller that passes neither runs exactly as before.

    ``ctx`` is the shared optimizer read-context. When it is given it WINS: the legacy
    per-piece kwargs below it (``capabilities`` … ``target_profile_file``) are then unused,
    kept only for the callers/tests that predate ``OptimizerContext``. Pass one or the
    other, not both.

    The proposer learns from ``hc_feedback_split`` (``resolve_hc_feedback_split``, once per run): by
    default TRAIN when the frozen train and val ids differ. Then the failure lists, the focus order and
    ``trajectories/`` come from the parent's train results (the seed's from baseline, each new champion's
    from one train eval after its accept), while every candidate is still gated on val against the
    parent's val (``current_val``); the proposer's inputs carry the val verdict and aggregates, not val task
    ids, and the val ids and per-task val results are sealed out of the run tree (``RunDir.seal_split``).
    ``hc_feedback_split: val`` (or train == val) is the loop as it always was.
    """
    gate_kwargs = dict(gate_kwargs or {})
    rejected, history, store = _init_memory_store(run_dir, store)
    _errored = gate_kwargs.get("errored_trial_policy")
    _pooled = (pop_p2(dict(gate_kwargs), run_dir) is not None
               or gatecfg.GateConfig.for_run(run_dir).split_mode == "pooled")
    fb = resolve_hc_feedback_split(run_dir, pooled=_pooled)
    on = "train" if fb == "train" else "val"     # what the prompt calls the split it shows
    # The parent's result on the split the proposer reads. Under train it is read (or, for a parent with
    # no train rollouts, measured) only once a step is actually going to run — see the loop.
    current_fb = None if fb == "train" else current_val
    # Under train: the candidate whose train result ``current_fb`` holds (the trajectories copied for the
    # proposer are that same candidate's), a champion whose train eval raised (retried ONCE at the next loop
    # entry), and the prompt note saying so when the two differ.
    fb_tag, retry_tag, fb_note = None, None, ""

    # The shared optimizer read-context (see ``OptimizerContext``). Callers that pass the
    # individual pieces instead of a ``ctx`` get one assembled from them, so hill-climb,
    # gepa and skillopt all end up on the SAME assembly path.
    if ctx is None:
        from . import target_profile as _tp
        _profile = _tp.resolve(target_model, target_profile_file, project_dir=project_dir)
        ctx = OptimizerContext(
            capabilities=tuple(c for c in (capabilities or []) if c),
            optimizer_name=optimizer_name,
            capability_sources=tuple(s for s in (capability_sources or []) if s),
            project_dir=project_dir, instructions_file=instructions_file,
            bench_repo=bench_repo, target_reader=_tp.reader_block(_profile))

    # Establish the focus order when a narrow focus is requested. It must be over the ids of
    # the split the PROPOSER reads (train, F, or val): ``_focus_instructions`` filters the
    # parent's per-task rows on that split, and the splits are disjoint slices of one shuffled
    # id list (``splits.py:117-119``), so a focus set from another split intersects those rows
    # in nothing at all and the optimizer prompt renders zero failures. ``current_fb`` already
    # holds every focused task's reward, so hardest-first orders straight off it.
    def _focus_order(cur: SplitResult) -> list:
        sp = run_dir.read_splits()
        ids = list(sp.train if fb == "train" else sp.feedback if sp.pooled else sp.val)
        if focus == "hardest-first":
            score_by = {pt.get("task_id"): float(pt.get("reward", 0.0) or 0.0) for pt in cur.per_task}
            ids.sort(key=lambda t: score_by.get(t, 0.0))  # hardest (lowest) first
        return ids

    order = _focus_order(current_fb) if current_fb is not None else None

    def _heal(cur: SplitResult) -> SplitResult:
        """Coverage policy ``tipping``: retry the incumbent's missing cells, quarantine what stays missing."""
        if gatecfg.GateConfig.for_run(run_dir).coverage_policy != "tipping":
            return cur
        nt = max([int(pt.get("n") or 1) for pt in (cur.per_task or [])] or [1])
        return retry_missing(adapter, run_dir, cur, candidate_dir=run_dir.candidate_dir(run_dir.best_id),
                             tag=str(run_dir.best_id), n_trials=nt, quarantine=True,
                             errored_policy=(gate_kwargs or {}).get("errored_trial_policy"))

    current_val = _heal(current_val)
    if fb != "train":
        current_fb = current_val
    steps = []
    baseline_val = current_val.reward   # the bar every candidate must clear, at loop entry
    convergence_stop = ""
    budget_stop = ""
    gave_up = 0   # candidates whose evaluation kept failing: they cost a turn but score no iteration
    for i in range(max_iterations * 2):    # hard cap on total steps, whatever the failures
        if i - gave_up >= max_iterations:
            break
        exhausted, why = run_dir.budget_exhausted()
        if exhausted:
            break
        if fb == "train" and (current_fb is None or retry_tag):
            # ``hc_feedback_split: train``: the parent's train result (the seed's from baseline, a resumed
            # champion's from its rollouts, topped up to n_trials when short; budget-reserved), or the retry
            # of a champion whose train eval raised on its accept.
            target = retry_tag or run_dir.best_id or "seed"
            res, _info = _champion_train(adapter, run_dir, target, n_trials=n_trials, errored_policy=_errored,
                                         reason="retry" if retry_tag else "loop_entry")
            retry_tag = None
            if res is not None:
                current_fb, fb_tag, fb_note = res, target, ""
            elif _info.get("unfunded"):
                run_dir.mark_unfunded("champion train eval: " + _info["unfunded"])
                budget_stop = "budget_reserved"
                break
            elif current_fb is None:
                raise RuntimeError(f"hc_feedback_split=train: measuring {target} on train raised: "
                                   f"{_info['error']}")
            else:
                # The retry failed too: the failure lists AND the trajectories stay those of ``fb_tag`` (the
                # previous champion), consistently, and the prompt says so.
                run_dir.log_event("hc_feedback_tag", tag=fb_tag, champion=target,
                                  reason="the champion's train eval raised twice", error=str(_info["error"])[:300])
                fb_note = (f"## Note: the failures and ./trajectories/ below are from `{fb_tag}`, not the "
                           "candidate you are editing\nThe current champion "
                           f"`{target}` (your starting point) "
                           "could not be measured on train, so its own train failures are unknown. The failures "
                           f"and trajectories shown are the TRAIN results of `{fb_tag}`, the champion before it.\n")
            if order is None:
                order = _focus_order(current_fb)
        if focus == "all":
            focus_ids, label = None, f"every failing task on the {on} split"
        elif focus in ("cyclic", "hardest-first"):
            focus_ids = [order[i % len(order)]] if order else None
            label = f"task {focus_ids[0]}" if focus_ids else f"the whole {on} split"
        else:
            focus_ids, label = None, focus
        parent_dir = run_dir.candidate_dir(run_dir.best_id)
        # ONE feedback budget: the last reject's per-task comparison, then the failure index. The reject is
        # compared with the champion's VAL result (what the gate compared); under train feedback the block
        # itself shows the verdict only (``_last_reject_block``).
        budget = feedback_digest.Budget()
        reject_block = _last_reject_block(steps, current_val, run_dir=run_dir,
                                          optimizer=optimizer, budget=budget)
        instructions = ctx.instructions(current_fb, focus_ids, label,
                                        algorithm=algorithm, parent_dir=parent_dir, run_dir=run_dir,
                                        optimizer=optimizer, split=on, gate_val=current_val,
                                        extra=reject_block, feedback_budget=budget)
        if fb_note:
            instructions = instructions.rstrip() + "\n\n" + fb_note
        if convergence:
            # Pure: recomputed from the steps so far, so a resumed run rebuilding the
            # same observation list gets the identical signal.
            signal = convergence_mod.assess(_convergence_observations(steps),
                                            baseline=baseline_val)
            if signal.level != "ok":
                run_dir.log_event("convergence", candidate_next=i + 1, **signal.to_dict())
                if signal.level == "stop":
                    convergence_stop = signal.advice
                    break
                # ``advice`` is written to be injected verbatim; appending to the
                # instructions string reaches every optimizer CLI without touching
                # the prompt template.
                instructions = instructions.rstrip() + "\n\n" + signal.advice + "\n"
        step = run_step(
            adapter, run_dir=run_dir, parent_dir=parent_dir,
            optimizer=optimizer, instructions=instructions, current_val=current_val,
            n_trials=n_trials, gate_kwargs=gate_kwargs, no_regression=no_regression,
            rejected=rejected, history=history, store=store, ctx=ctx,
            protected_patterns=protected_patterns, feedback_tag=fb_tag,
        )
        steps.append(step)
        if step.get("eval_error") and not step.get("budget_unfunded"):
            gave_up += 1
        if step.get("budget_unfunded"):
            if step["accepted"]:     # accepted, then its champion train eval could not be funded
                current_val = SplitResult.from_dict(step.get("baseline_val") or step["candidate_val"])
            budget_stop = "budget_reserved"
            break
        if step["accepted"]:
            # Under rule P the next baseline is the incumbent's FRESH confirmation measurement.
            current_val = _heal(SplitResult.from_dict(step.get("baseline_val") or step["candidate_val"]))
            if fb != "train":
                current_fb = current_val
            elif step.get("champion_train"):
                current_fb, fb_tag, fb_note = SplitResult.from_dict(step["champion_train"]), step["candidate_id"], ""
            else:
                # Its train eval raised (``champion_train_error``): retried once at the next loop entry; until
                # then the failure lists and the trajectories both stay the previous champion's (``fb_tag``).
                retry_tag = step["candidate_id"]

    raise_if_optimizer_never_ran(run_dir, steps)
    _, why = run_dir.budget_exhausted()
    internal = _internal_estimate(adapter, run_dir, gate_kwargs)
    return {
        "algorithm": algorithm,
        "best_id": run_dir.best_id,
        "best_val": current_val.reward,
        "iterations": len(steps),
        "accepts": sum(1 for s in steps if s["accepted"]),
        **({"internal_estimate": internal} if internal is not None else {}),
        "stop_reason": why or budget_stop or ("converged" if convergence_stop else "max_iterations"),
        "steps": steps,
    }


# ---- finalize -------------------------------------------------------------

def _finalize_train_val(adapter, run_dir: RunDir, cid: str, tag: str, *,
                        n_trials: int, ks=(1, 2)) -> dict:
    """TRAIN + VAL measurement of one candidate for the run's final bookend report.

    ``val`` is free: the candidate's val rollouts already exist on disk (baseline
    scored the seed there; the gate scored every accepted candidate there before it
    could become ``best``), so this is a pure read via ``split_result_from_rollouts``
    — never a re-evaluation.

    ``train`` is deduped: skipped when the frozen train ids are identical to val's
    (the numbers would be a copy — see ``_baseline_train``), reused when this tag's
    train rollouts already cover the whole split (e.g. because the seed's baseline
    train eval, or an earlier finalize/measure pass, already measured it under this
    exact tag — ``evaluate_candidate`` and this reuse check share the tag-scoped
    on-disk convention, so anyone measuring under the SAME tag is found), and
    evaluated fresh only when neither applies. This is what makes the guarantee
    "don't double-pay for rollouts already measured" hold generically, without
    parsing events.jsonl for what already ran.
    """
    splits = run_dir.read_splits()
    tr, va = set(splits.train), set(splits.val)

    val_sr = split_result_from_rollouts(run_dir, tag, "val")
    val_out = (val_sr.to_dict() if val_sr.per_task else
              {"status": "not measured — no val rollouts on disk for this candidate"})

    if not tr:
        train_out = {"status": "empty — no train ids in the frozen split"}
    elif tr == va:
        train_out = {"status": "skipped: train ids are identical to val — see the val entry"}
    else:
        have = split_result_from_rollouts(run_dir, tag, "train")
        if have.per_task and have.n_scored >= len(tr):
            train_out = have.to_dict()
            train_out["reused_rollouts"] = True
        else:
            result = evaluate_candidate(adapter, run_dir.candidate_dir(cid), run_dir=run_dir,
                                       split="train", n_trials=n_trials, ks=ks, tag=tag)
            train_out = result.to_dict()
    return {"train": train_out, "val": val_out}


def finalize(adapter, *, run_dir: RunDir, best_dir: Path, n_trials: int = 1, ks=(1, 2),
             baseline_dir: Path | None = None, spec: dict | None = None) -> dict:
    """Score the best candidate on the SEALED test split exactly once — and write the
    run's full seed-vs-best bookend report (train + val + test, both candidates).

    Also scores the BASELINE (seed) capability on the SAME sealed test split, so the
    headline is the honest *improvement* on held-out data — optimized vs. baseline —
    not just an absolute number that might equal the baseline. Both are scored inside
    this single sealed finalize: ``evaluate_candidate`` only *reserves* (checks) the
    seal, so scoring two candidates here is fine; the seal is *committed* once at the
    end. Pass ``baseline_dir`` (the ``seed`` candidate dir) to enable the comparison;
    if the best candidate IS the seed (no accepted gain), the two are equal by
    construction and the second eval is skipped.

    Seal-on-success: we compute + persist the test result(s) FIRST and only then
    ``commit_test`` to burn the seal, so a crash mid-scoring leaves the seal unused
    and a retry can still score test once.

    That retry allowance has one blind spot, which ``begin_test_attempt`` closes: it cannot tell a
    crash BEFORE test was scored from a crash AFTER. Once test rollouts exist the held-out set has
    been observed, so a retry would make the headline a second look — refused here, before anything
    is spent, unless deliberately overridden.

    Pass ``spec`` (the run's resolved spec dict) so ``final.json["optimizer"]["ablation"]``
    records which ablation switches produced this result (#1042); resolved live, same as
    every other reader of these switches (act.py, digest.py, ...) — resolved and validated
    BEFORE ``begin_test_attempt()`` so a bad ``CAPEVOLVE_*`` value or spec key raises before
    the seal window opens, not after test is scored and the seal can't be retried. If any
    in-run step logged (``optimizer_config.record``) a different vector than this process
    resolves, ``final.json["optimizer"]["ablation_mixed"]`` lists them — this process only
    ever KNOWS its own env, and a step elsewhere (another CLI call, host.py's fallback
    seal) may not share it.

    ``finalize`` is the ONE place ``final.json`` is written, and every path that ever
    produces a sealed run goes through it — the deterministic ``finalize`` phase, and
    agent-optimize's ``measure.py`` (called by the optimizer itself, or by ``host.py``'s
    guaranteed-seal fallback when the optimizer didn't). So making the train+val bookend
    a step here, rather than prose the optimizer is asked to run separately, makes it a
    CODE guarantee for every one of those callers at once — general, not benchmark- or
    algorithm-specific — instead of prompted behaviour that a run can skip.
    """
    # Resolve (and validate) the ablation switches BEFORE the seal window opens: a bad
    # CAPEVOLVE_* value or an unknown spec key raises here, while a retry is still allowed,
    # not after test has been scored and begin_test_attempt() refuses a second look.
    ablation = optimizer_config.resolve(spec)
    run_dir.begin_test_attempt()
    guard_eval_surface_at_finalize(run_dir)
    # A seed test score carried over by reuse_baseline (same seed bytes, same frozen split) stands
    # in for re-scoring the seed on test — the test rollouts of the seed are the costliest eval.
    reused = reused_seed_test(run_dir)
    best_is_seed = run_dir.best_id == "seed"
    if reused and best_is_seed:
        result = SplitResult.from_dict(reused["test"])
    else:
        result = evaluate_candidate(adapter, best_dir, run_dir=run_dir, split="test",
                                    n_trials=n_trials, ks=ks, tag="FINAL", _finalize=True)
    optimizer = {"ablation": ablation}
    # #1042 follow-up: a loop step (act.py, digest.py, ...) runs in its own process, and may
    # see different CAPEVOLVE_* env than this one (host.py's fallback seal runs measure.py in
    # the host's env; an agent's `export` does not survive to its next Bash call either). Flag
    # it instead of silently reporting only what THIS (sealing) process saw.
    mixed = [v for v in optimizer_config.seen(run_dir) if v != ablation]
    if mixed:
        optimizer["ablation_mixed"] = mixed
    payload = {"test": result.to_dict(), "best_id": run_dir.best_id, "optimizer": optimizer}
    if reused:
        payload["seed_test_reused_from"] = reused["prior_run_dir"]
        run_dir.log_event("seed_test_reused", prior_run_dir=reused["prior_run_dir"],
                          reward=reused["test"].get("reward"))

    # Baseline-on-test: the honest held-out comparison (optimized skills vs seed skills).
    if baseline_dir is not None and Path(baseline_dir).resolve() != Path(best_dir).resolve():
        if reused:
            base = SplitResult.from_dict(reused["test"])
        else:
            base = evaluate_candidate(adapter, baseline_dir, run_dir=run_dir, split="test",
                                      n_trials=n_trials, ks=ks, tag="FINAL_seed", _finalize=True)
        payload["test_baseline"] = base.to_dict()
        payload["baseline_id"] = "seed"
        payload["test_delta"] = round(result.reward - base.reward, 6)
    else:
        # Best IS the seed (no accepted improvement) → baseline == optimized on test.
        payload["test_baseline"] = result.to_dict()
        payload["baseline_id"] = run_dir.best_id
        payload["test_delta"] = 0.0

    # Full bookend: seed AND best on train + val too, so final.json shows the whole
    # seed-vs-best comparison across every split the run has, not only the held-out one.
    splits = run_dir.read_splits()
    if splits.pooled:
        # Pooled: train + val = F + the hidden confirm stratum C. Scoring them here would measure C and
        # write its per-task rollouts outside the sealed dir, so skip; C's estimate is internal_estimate.
        skipped = {"status": "skipped: split_mode pooled — train/val contain the hidden confirm stratum"}
        payload["best"] = {"train": dict(skipped), "val": dict(skipped), "test": payload["test"]}
        if baseline_dir is not None:
            payload["seed"] = {"train": dict(skipped), "val": dict(skipped),
                               "test": payload["test_baseline"]}
        est = run_dir.root / "internal_estimate.json"
        if not est.exists():     # agent-optimize's conductor saves the same P2 estimate under this name
            est = run_dir.root / "final_estimate.json"
        if est.exists():       # aggregate numbers only (no per-task C ids or scores)
            try:
                payload["internal_estimate"] = json.loads(est.read_text(encoding="utf-8"))
            except ValueError as e:     # corrupt file: say so, never hide it
                run_dir.log_event("internal_estimate_unreadable", path=str(est), error=str(e))
                payload["internal_estimate"] = {"status": "unreadable: internal_estimate.json is corrupt"}
        else:
            payload["internal_estimate"] = {"status": "not computed"}
    else:
        best_tv = _finalize_train_val(adapter, run_dir, run_dir.best_id, run_dir.best_id,
                                      n_trials=n_trials, ks=ks)
        payload["best"] = {**best_tv, "test": payload["test"]}
        if baseline_dir is not None:
            seed_tv = _finalize_train_val(adapter, run_dir, "seed", "seed",
                                          n_trials=n_trials, ks=ks)
            payload["seed"] = {**seed_tv, "test": payload["test_baseline"]}
    payload["train_equals_val"] = bool(splits.train) and set(splits.train) == set(splits.val)

    run_dir.write_record("final.json", payload)     # a sealed split's per-task results stay sealed
    run_dir.commit_test()  # burn the seal ONLY now that the result(s) are computed + written
    run_dir.log_event("finalize", test_reward=result.reward,
                      test_baseline_reward=payload["test_baseline"]["reward"],
                      test_delta=payload["test_delta"], best_id=run_dir.best_id)
    return payload
