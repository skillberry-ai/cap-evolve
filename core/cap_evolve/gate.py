"""Acceptance gate — the rule that decides whether a candidate edit is kept.

**The default for every real run is the ``paired`` gate.** The optimization loop
builds the aligned per-task delta vector and selects ``paired`` unless the caller
pinned a mode (``harness.py:1524-1526``, ``gepa.py:741-743``), and the shipped
config says so (``benchmarks/_scaffold/project/capevolve.yaml``: ``gate_mode: paired``).
``decide``'s own ``mode=`` parameter defaults to ``significant`` only as the
fallback for a bare caller that has no per-task data.

The bar is ``Δ > k·SE``, not ``Δ > 0``, because search is a noise amplifier:
screen enough candidates and the best-looking one is best by luck, so a ``Δ > 0``
rule banks noise as progress and the val curve climbs while nothing improved.
Requiring the gain to clear ``k`` standard errors of its own measurement error is
what makes an accept mean something.

All gates compare on VAL and never on TRAIN — ``decide`` takes an explicit
``split`` and refuses anything but ``val``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import selection

#: Default objectives for ``mode="pareto"`` when the caller/config does not supply
#: ``objectives`` — reward is always maximized; cost is the default second objective,
#: subject to the fallback chain below.
_DEFAULT_PARETO_OBJECTIVES = [
    {"name": "reward", "direction": "maximize"},
    {"name": "cost", "direction": "minimize"},
]

#: cost -> latency -> tokens: if a declared/default objective named "cost" has no
#: value on this run, try these in order rather than silently dropping to
#: single-objective (the issue is explicit: refuse, don't silently degrade).
_COST_FALLBACK_CHAIN = ("cost", "latency", "tokens")

#: Below this a signed delta/SE comparison is treated as a tie rather than a win/loss
#: in either direction — avoids float-noise flipping a dominance verdict.
_PARETO_TIE_EPS = 1e-9


@dataclass
class GateDecision:
    accept: bool
    reason: str
    delta: float
    threshold: float = 0.0
    #: True when the gate declined to judge at all (not "the edit was bad"). The
    #: caller must not treat this as a content rejection: it should not count
    #: toward the stall counter and it says nothing about the candidate's quality.
    indecisive: bool = False
    #: The smallest true effect this verdict could have resolved, i.e. ``2 * SE`` of the
    #: measurement that produced ``delta``. ``None`` when no SE was computable (threshold/
    #: strict modes, or too few paired samples). Reported so the driver reads "this round can
    #: resolve ±X" BEFORE reading the delta — four runs of null results on tau2_airline were
    #: read as "the edits were bad" when the gate simply could not resolve anything that small
    #: (see docs/TAU2_SUMMARY.md).
    resolvable_effect_size: float | None = None
    #: The COMPOSITION of the change behind ``delta``: which val tasks this candidate broke
    #: (were passing under the parent, dropped measurably) and which it fixed. The gate
    #: decides on the MEAN, so a candidate that TRADES tasks passes whenever the net is
    #: positive — and until these were recorded, nothing said so. Run 36175707483's champion
    #: was accepted on a positive net while breaking a task against BOTH concurrent controls,
    #: and on the sealed 280-task split its composition was 54 improved / 17 regressed, every
    #: sampled regression a 1.000 → 0.000. They are DESCRIPTIVE: they do not move the verdict
    #: unless the caller opts in with ``gate_max_broke``. Classified by ``harness.movement``,
    #: which is also what LEDGER.md publishes, so a run cannot say two different things about
    #: what its accepted candidate did.
    broke: list = field(default_factory=list)
    fixed: list = field(default_factory=list)
    #: ``mode="reward_gated"`` only (#711): the full numbers behind the verdict, and whether the
    #: candidate is a TRADE-OFF (reward superior, matched cost over its constraint: archive and
    #: ownership only, never champion). Absent from ``to_dict`` for every other mode.
    evidence: dict | None = None
    tradeoff: bool = False

    def to_dict(self) -> dict:
        extra = {} if self.evidence is None else {"evidence": self.evidence, "tradeoff": self.tradeoff}
        return {**extra,
            "accept": self.accept,
            "reason": self.reason,
            "delta": self.delta,
            "threshold": self.threshold,
            "indecisive": self.indecisive,
            "resolvable_effect_size": self.resolvable_effect_size,
            "broke": list(self.broke),
            "fixed": list(self.fixed),
            "n_broke": len(self.broke),
            "n_fixed": len(self.fixed),
        }


class TrainGateError(RuntimeError):
    """Raised if someone tries to gate acceptance on the train split."""


class ParetoObjectiveError(ValueError):
    """Raised when ``mode="pareto"`` cannot resolve the metrics it needs.

    Deliberately a hard error, not a silent drop to single-objective: the issue this
    gate mode implements is explicit that an unresolvable secondary objective must
    refuse pareto mode rather than quietly gate on reward alone.
    """


def _resolve_pareto_objectives(objectives, metrics_candidate, metrics_current) -> list[dict]:
    """Normalize ``objectives`` and apply the cost->latency->tokens fallback chain.

    ``reward`` is always resolvable (it comes from ``current_val``/``candidate_val``,
    not from the metrics dicts). Any other named objective must have a value in
    ``metrics_candidate`` or ``metrics_current``; a missing ``cost`` tries ``latency``
    then ``tokens`` (same declared direction) before giving up.
    """
    objectives = objectives or _DEFAULT_PARETO_OBJECTIVES
    available = set(metrics_candidate or {}) | set(metrics_current or {})
    resolved = []
    for obj in objectives:
        name, direction = obj["name"], obj.get("direction", "maximize")
        if name == "reward" or name in available:
            resolved.append({"name": name, "direction": direction})
            continue
        if name == "cost":
            for fallback in _COST_FALLBACK_CHAIN[1:]:
                if fallback in available:
                    resolved.append({"name": fallback, "direction": direction})
                    break
            else:
                raise ParetoObjectiveError(
                    f"pareto gate: objective 'cost' has no value on this run and "
                    f"neither fallback ({', '.join(_COST_FALLBACK_CHAIN[1:])}) is "
                    f"present either (have metrics: {sorted(available)!r}) — refusing "
                    "pareto mode rather than silently gating on reward alone")
            continue
        raise ParetoObjectiveError(
            f"pareto gate: objective {name!r} has no value on this run "
            f"(have metrics: {sorted(available)!r})")
    return resolved


def _paired_mean_se(deltas: list[float], se_floor: float = 0.0) -> tuple[float, float]:
    """Mean and SE of a per-task delta vector — same estimator the ``paired`` mode uses."""
    n = len(deltas)
    mean_d = sum(deltas) / n
    if n >= 2:
        var = sum((d - mean_d) ** 2 for d in deltas) / (n - 1)
        se = math.sqrt(var / n)
    else:
        se = 0.0
    return mean_d, max(se, float(se_floor or 0.0))


def _objective_state(delta_signed: float, se: float, k_se: float) -> str:
    """"better" / "worse" / "tie" for one objective, already signed so + means improvement.

    Noise floor: with a usable ``se`` the bar is ``k_se * se`` in either direction (same
    bar the ``paired``/``significant`` modes use); with no ``se`` at all (e.g. a scalar
    metric with no stderr), fall back to a tiny epsilon so float noise doesn't register
    as a win/loss, but any real difference still does.
    """
    thresh = k_se * se if se > 0 else _PARETO_TIE_EPS
    if delta_signed > thresh:
        return "better"
    if -delta_signed > thresh:
        return "worse"
    return "tie"


def _warn_se_zero(run_dir, mode: str, context: str) -> None:
    """Log a ``gate_warning`` event when the SE collapses to 0.

    A 0 SE (e.g. ``n_trials=1`` so every per-task stderr is 0, or all tasks scored
    identically) makes the significance bar 0, so the gate silently degenerates to
    "any Δ>0 wins" — exactly the strict mode, but *unannounced*. We do NOT silently
    behave strict: we record a loud, auditable warning and then proceed with the
    documented strict fallback so the run still makes progress. Best-effort: a
    missing/limited run_dir just means no event is logged.
    """
    if run_dir is None:
        return
    log = getattr(run_dir, "log_event", None)
    if callable(log):
        log("gate_warning",
            mode=mode,
            reason=("combined/paired SE is 0 (likely n_trials=1 or identical trials) — "
                    "the significance gate cannot distinguish noise from signal and is "
                    "falling back to STRICT (accept any Δ>0). Increase n_trials and ensure "
                    "the runner forwards the per-trial seed to get real variance."),
            context=context)


def _warn_low_coverage(run_dir, *, coverage: float, min_coverage: float) -> None:
    """Log a ``gate_warning`` when too little of the split actually ran.

    Loud and auditable on purpose: a run that keeps producing indecisive steps is
    burning budget on an infrastructure fault, and the event stream is where an
    operator (or the CI assert) can see that rather than reading a plausible-looking
    val score that happens to be meaningless.
    """
    if run_dir is None:
        return
    log = getattr(run_dir, "log_event", None)
    if callable(log):
        log("gate_warning",
            mode="coverage",
            reason=("too few val tasks produced a valid score — the gate is "
                    "declining to judge this candidate. This is an infrastructure "
                    "failure (runner/environment), not a bad edit: fix the runner "
                    "before spending more budget."),
            context=f"coverage={coverage:.3f} < min_coverage={min_coverage:.3f}")


def decide(
    current_val: float,
    candidate_val: float,
    *,
    split: str = "val",
    mode: str = "significant",
    k_se: float = 1.0,
    candidate_stderr: float = 0.0,
    current_stderr: float = 0.0,
    threshold: float = 0.0,
    paired_deltas: list | None = None,
    paired_se_floor: float = 0.0,
    coverage: float | None = None,
    min_coverage: float = 0.6,
    run_dir=None,
    broke: list | None = None,
    fixed: list | None = None,
    gate_max_broke: int | None = None,
    objectives: list[dict] | None = None,
    metrics_candidate: dict | None = None,
    metrics_current: dict | None = None,
    metrics_stderr_candidate: dict | None = None,
    metrics_stderr_current: dict | None = None,
    constraints: list[dict] | None = None,
    task_records: tuple | None = None,
    reward_gated_cfg=None,
    cost_gating: bool = True,
    legacy_mode: str = "paired",
    candidate_id: str | None = None,
) -> GateDecision:
    """Decide whether to accept the candidate — see ``_verdict`` for the statistics.

    ``broke``/``fixed`` are the val tasks the candidate broke and fixed versus its parent
    (from ``harness.movement``). They are RECORDED on the decision and, unless
    ``gate_max_broke`` is set, change nothing: the verdict is exactly ``_verdict``'s. That
    split is the point of this function. The gate decides on the MEAN, so a candidate that
    trades tasks — fixing some, breaking others — is accepted whenever the net is positive,
    and run 36175707483's champion was accepted while breaking a task against BOTH of its
    concurrent controls. On the sealed 280-task split its composition was 54 improved / 17
    regressed, every sampled regression a 1.000 → 0.000. The net was genuinely positive, so
    the gate was not WRONG; it was indifferent to composition, and nothing forced the
    trade-off to be examined.

    ``gate_max_broke`` (None = off, today's behaviour) is the opt-in veto: at most this many
    broken tasks, or the candidate is rejected with a reason naming the ids. It only ever
    SUBTRACTS — it can turn an accept into a reject, never the reverse, and it never touches
    an ``indecisive`` verdict (an unjudged candidate has no composition to hold against it).

    Regressions deliberately do NOT auto-reject. On a 40-task val split with SE ≈ 0.079 a
    hard no-regression rule rejects nearly everything, and it would be noise-driven: these
    runs show tasks flipping 1.0 → 0.0 between two BYTE-IDENTICAL control replicates. The
    per-task ``2·SE`` bar in ``harness.move_is_resolved`` removes the worst of that, not all
    of it. So: measure and surface always, veto only on request.

    ``candidate_id`` (``mode="reward_gated"`` only, #1038): the one point every caller of this
    gate mode passes through, so the ``looks`` limit documented in ``objectives.decide_reward_gated``
    is enforced here rather than left to each caller. With ``run_dir`` also given, each call is a
    re-evaluation of this candidate (``run_dir.count_reward_gated_look``, persisted so it survives
    the separate ``gate_check.py`` subprocess each re-run is) UNLESS both sides' trial records
    (from ``task_records`` — ids AND reward/cost VALUES) hash identically to the last call: a
    re-read of the SAME evidence is the same statistic and cannot raise the false-accept rate, so
    it is free, but a re-run with the same trial ids and new values, or a reference that grew or
    was re-measured, is a new interim look at the SAME hypothesis and counts (#1038 review). Once
    the count of genuinely new looks passes ``reward_gated_cfg.looks`` the verdict is forced to
    ``indecisive``, but the MEASURED delta/SE/reason are kept (``_verdict`` always runs first) —
    a refusal is not a measurement of zero, and the round table / noise floor must not read one.
    Without ``candidate_id``/``run_dir`` (a direct caller with no durable identity, e.g. a unit
    test) nothing is counted, as before.

    Callers that re-gate data a DIFFERENT call already decided with this round (a duplicate or
    diagnostic cross-check: ``control_relative``, ``raw_vs_parent``, ``round.py``'s
    ``verdict_by_reference``, ``pooled_confirm``) must omit ``candidate_id`` rather than spend a
    second look on it — see ``gate_check.py``'s ``NON_DECIDING_ADVISORY_PURPOSES``. A call that
    DOES decide something but tests an INDEPENDENT hypothesis from the candidate's selection-era
    looks — ``act.py finalize``'s confirm, judged on fresh trials only against a fixed reference —
    gets its own separate budget via a plain ``candidate_id`` suffix the caller chooses (e.g.
    ``gate_check.py``'s ``--look-key-suffix``): the confirm is a new test on new data, so the
    trials spent selecting the champion must not be charged against it, and a champion that used
    its whole budget getting promoted must still be confirmable. This is independent of
    ``--advisory``/``NON_DECIDING_ADVISORY_PURPOSES`` on purpose: the confirm DOES decide
    something (whether test gets sealed) and must stay a real, non-advisory gate record — only
    its LOOK BUDGET is separated, not its standing as a decision.
    """
    if mode == "reward_gated" and not cost_gating:
        # ablation ``optimizer.ablation.cost_gating: false``: the reward_gated code is never entered.
        mode = legacy_mode
    d = _verdict(current_val, candidate_val, split=split, mode=mode, k_se=k_se,
                 candidate_stderr=candidate_stderr, current_stderr=current_stderr,
                 threshold=threshold, paired_deltas=paired_deltas,
                 paired_se_floor=paired_se_floor, coverage=coverage,
                 min_coverage=min_coverage, run_dir=run_dir,
                 objectives=objectives, metrics_candidate=metrics_candidate,
                 metrics_current=metrics_current,
                 metrics_stderr_candidate=metrics_stderr_candidate,
                 metrics_stderr_current=metrics_stderr_current,
                 constraints=constraints, task_records=task_records,
                 reward_gated_cfg=reward_gated_cfg)
    if mode == "reward_gated" and run_dir is not None and candidate_id is not None:
        import hashlib

        from . import objectives as _obj
        cfg = reward_gated_cfg or _obj.GateCfg()
        # Evidence = a hash of BOTH sides' (task, trial, reward, cost) records -- the hypothesis
        # under test is candidate vs reference, so new information on EITHER side (the candidate
        # re-run with the SAME trial ids but different outcomes; the reference topped up or
        # re-measured) is a new interim look at that hypothesis and must count (#1038 review: a
        # look is a new analysis TIME, not a candidate-only sample size -- Jennison & Turnbull).
        # Keyed on VALUES, not just ids: fingerprinting only (task, k) let a re-run with the same
        # trial ids but new rewards/costs through for free, which is exactly new evidence. Only
        # the hash is persisted (not the raw pair list) to keep state.json bounded.
        ref_trials = task_records[0] if task_records else ()
        cand_trials = task_records[1] if task_records else ()
        fp = sorted((0, str(r.task), int(r.k), r.reward, r.cost_usd) for r in ref_trials)
        fp += sorted((1, str(r.task), int(r.k), r.reward, r.cost_usd) for r in cand_trials)
        evidence = hashlib.sha256(repr(fp).encode()).hexdigest()
        look = run_dir.count_reward_gated_look(candidate_id, evidence)
        if look > cfg.looks:
            measured_reason = d.reason
            d.accept, d.indecisive = False, True
            d.reason = (f"reward_gated[indecisive] candidate {candidate_id!r} re-evaluated "
                        f"{look} times, past looks={cfg.looks} — refusing to judge further: "
                        "the false-accept bound only holds for at most `looks` re-runs "
                        f"(measured: {measured_reason})")
            d.evidence = {**(d.evidence or {}), "looks": look, "looks_max": cfg.looks,
                          "looks_exhausted": True}
    d.broke = [str(t) for t in (broke or [])]
    d.fixed = [str(t) for t in (fixed or [])]
    if gate_max_broke is None or d.indecisive or not d.accept:
        # Unset, unjudged, or already rejected: nothing to subtract. With the knob unset this
        # returns ``_verdict``'s decision untouched down to the reason STRING — which matters
        # beyond history comparability, because ``dashboard.reduce_run`` regexes the gate's
        # numbers back out of exactly that string.
        return d
    if len(d.broke) > int(gate_max_broke):
        d.accept = False
        d.reason += (f"; REJECTED by gate_max_broke={int(gate_max_broke)} — broke "
                     f"{d.broke} (fixed {d.fixed})")
    return d


def _verdict(
    current_val: float,
    candidate_val: float,
    *,
    split: str = "val",
    mode: str = "significant",
    k_se: float = 1.0,
    candidate_stderr: float = 0.0,
    current_stderr: float = 0.0,
    threshold: float = 0.0,
    paired_deltas: list | None = None,
    paired_se_floor: float = 0.0,
    coverage: float | None = None,
    min_coverage: float = 0.6,
    run_dir=None,
    objectives: list[dict] | None = None,
    metrics_candidate: dict | None = None,
    metrics_current: dict | None = None,
    metrics_stderr_candidate: dict | None = None,
    metrics_stderr_current: dict | None = None,
    constraints: list[dict] | None = None,
    task_records: tuple | None = None,
    reward_gated_cfg=None,
) -> GateDecision:
    """The gate's STATISTICS — the accept/reject test itself, and nothing else.

    Deliberately knows nothing about per-task composition: ``decide`` records that on top
    and applies the opt-in ``gate_max_broke`` veto afterwards, so reading this function is
    enough to know what the bar is, and a change to the reporting cannot move the bar.

    Modes:
      - ``paired``: accept iff mean(per-task Δ) > k * SE(Δ), where Δ[t] =
        cand_reward[t] - curr_reward[t] over the SAME val tasks. This is the
        correct, far more powerful test: candidate and current are scored on the
        same tasks, so the cross-task variance cancels and only the *paired*
        variance counts. Requires ``paired_deltas``; the loop uses it by default
        when per-task data is available, else falls back to ``significant``.
      - ``significant``: accept iff delta > k * combined_SE (treats cand & current
        as INDEPENDENT samples — correct only when they were not scored on the
        same tasks; less powerful than ``paired``).
      - ``threshold``:   accept iff delta > ``threshold`` (a flat margin).
      - ``strict``:      accept iff delta > 0 (any improvement). Only safe with a
        near-zero-variance scorer: with a noisy one it banks noise as progress.
      - ``pareto``:      multi-objective. Accept iff the candidate is NOT dominated by
        ``current`` on the declared ``objectives`` (default: reward maximize + cost
        minimize, with a cost -> latency -> tokens fallback — see
        ``_resolve_pareto_objectives``) AND it shows a real, noise-floor-clearing win on
        at least one of them. Each objective still has to clear its own ``k_se * SE``
        bar (reward reuses the ``paired``/``significant`` estimator; other objectives
        use ``metrics_stderr_candidate``/``metrics_stderr_current``) — nominal
        dominance from measurement noise alone does not count. See
        ``_objective_state`` / ``selection.dominates``, which this reuses rather than
        reimplementing. Requires ``metrics_candidate``/``metrics_current`` for any
        objective beyond ``reward``, with the key present on BOTH sides (one side
        missing raises ``ParetoObjectiveError`` rather than reading it as 0.0), and
        requires ``metrics_stderr_candidate``/``metrics_stderr_current`` for that same
        key on both sides too — without a real SE, a non-reward objective has no
        noise floor and pure float noise could flip the verdict.
      - ``epsilon_constraint``: the bounded-objective-function method (Haimes, Lasdon &
        Wismer 1971; cited by Marler & Arora's MOO survey as the simpler one-point
        alternative to a full Pareto frontier). Maximize the single primary objective
        (reward, via the SAME paired/significant test as the modes above) subject to
        each declared ``constraints`` entry (``{"name", "max"}``) staying under its
        ceiling. A constraint is satisfied only when the candidate's value PLUS
        ``k_se`` SEs of its own measurement error still clears the ceiling — so a cost
        that reads nominally under the ceiling only because of measurement noise does
        not count as satisfied, same discipline as ``pareto``'s per-objective
        significance floor. Requires ``metrics_candidate``/``metrics_stderr_candidate``
        for every constrained name (no fallback chain — a constraint names an exact
        metric); a missing value or stderr raises ``ParetoObjectiveError`` rather than
        reading a missing measurement as "satisfied" or a missing SE as 0.

    ``coverage`` is the fraction of val tasks that produced a real measurement
    (``SplitResult.coverage``). Below ``min_coverage`` the gate REFUSES TO JUDGE and
    returns an ``indecisive`` decision rather than a rejection: when most of the
    split never ran, the val number describes the infrastructure, not the edit, and
    calling that a regression both discards a possibly-good candidate and tells the
    optimizer to go fix content that was never evaluated. Pass ``min_coverage=0.0``
    to disable the guard.

    ``paired_se_floor`` (paired mode only, 0 = off) is a lower bound on the paired SE,
    for when the CROSS-TASK SPREAD of ``paired_deltas`` is known to understate the real
    uncertainty. The paired SE is estimated from how much the per-task deltas differ from
    each other, which silently assumes each per-task delta is measured precisely. On a few
    tasks it is not: a footprint-restricted vector of 4 real deltas whose values happen to
    be {0, +0.1, 0, +0.1} yields SE 0.0046 and an ACCEPT, while each of those +0.1 moves is
    one flipped rollout out of ten — moves ``harness.move_is_resolved`` refuses to call real
    at all. Pass ``sqrt(Σ_t (par_se_t² + cand_se_t²)) / n`` (see
    ``harness.paired_se_floor``) and the two tests stop contradicting each other. Measured
    on run_finalrun6's cand_7 — a docstring-only edit — this is the difference between a
    fabricated accept at SE 0.0046 and a reject at the floor's 0.0113.
    """
    if split.lower() != "val":
        raise TrainGateError(
            f"Acceptance must be gated on VAL, got split={split!r}. Gating on "
            "train overfits the optimizer to the data it edits against."
        )

    delta = candidate_val - current_val

    if coverage is not None and min_coverage > 0.0 and coverage < min_coverage:
        pct, bar = coverage * 100.0, min_coverage * 100.0
        reason = (
            f"INDECISIVE: only {pct:.0f}% of val tasks produced a valid score "
            f"(< {bar:.0f}% required). The evaluation measured the infrastructure, "
            "not the edit — not counted as a rejection."
        )
        _warn_low_coverage(run_dir, coverage=coverage, min_coverage=min_coverage)
        return GateDecision(accept=False, reason=reason, delta=delta,
                            threshold=0.0, indecisive=True)

    if mode == "reward_gated":
        # (parent_trials, candidate_trials) as ``objectives.TrialRec`` lists. Reward feasibility
        # first (undetermined => indecisive, never accept), then matched-success cost.
        if not task_records:
            raise ParetoObjectiveError(
                "reward_gated gate: needs task_records=(parent_trials, candidate_trials) — "
                "refusing to gate on aggregate numbers, matched cost is per-task")
        from . import objectives as _obj
        v = _obj.decide_reward_gated(task_records[0], task_records[1], objectives, reward_gated_cfg)
        return GateDecision(accept=v.accept, reason=f"reward_gated[{v.outcome}] {v.reason}",
                            delta=v.delta, indecisive=v.outcome == "indecisive",
                            evidence=v.evidence, tradeoff=v.outcome == "tradeoff",
                            resolvable_effect_size=round(2 * v.evidence["reward"]["se"], 6))

    if mode == "paired":
        deltas = list(paired_deltas or [])
        if not deltas:
            # No paired data — fall back to the independent significance test rather
            # than silently passing. (The loop should pass paired_deltas; this guards
            # a direct caller.)
            mode = "significant"
        else:
            n = len(deltas)
            mean_d = sum(deltas) / n
            if n >= 2:
                var = sum((d - mean_d) ** 2 for d in deltas) / (n - 1)
                se = math.sqrt(var / n)
            else:
                se = 0.0
            # The cross-task spread cannot go below what per-task trial noise implies.
            se = max(se, float(paired_se_floor or 0.0))
            if se == 0.0:
                # Paired SE collapsed (n=1, or every task moved identically). Do not
                # silently act strict — warn loudly, then apply the documented strict
                # fallback (accept any positive mean delta).
                _warn_se_zero(run_dir, "paired", context=f"n={n}")
                ok = mean_d > 0
                return GateDecision(
                    accept=ok,
                    reason=(f"paired Δ̄={mean_d:+.4f} {'>' if ok else '<='} 0 "
                            f"(SE=0 → STRICT fallback, warned; n={n})"),
                    delta=mean_d, threshold=0.0,
                )
            bar = k_se * se
            # A tie (mean_d == bar within float noise) is always a reject, so a
            # one-task gain at k_se=1.0 does not flip with n by rounding.
            ok = mean_d > bar and not math.isclose(mean_d, bar, rel_tol=1e-9, abs_tol=1e-12)
            return GateDecision(
                accept=ok,
                reason=(f"paired Δ̄={mean_d:+.4f} {'>' if ok else '<='} {k_se}·SE={bar:.4f} "
                        f"(SE={se:.4f}, n={n}, resolvable effect size 2·SE={2 * se:.4f})"),
                delta=mean_d, threshold=bar,
                resolvable_effect_size=round(2 * se, 6),
            )

    if mode == "significant":
        se = math.sqrt(candidate_stderr ** 2 + current_stderr ** 2)
        if se == 0.0:
            # Combined SE collapsed (typically n_trials=1). Warn + strict fallback
            # rather than a silent "any Δ>0 wins".
            _warn_se_zero(run_dir, "significant", context="combined_se=0")
            ok = delta > 0
            return GateDecision(
                accept=ok,
                reason=(f"Δ={delta:+.4f} {'>' if ok else '<='} 0 "
                        f"(SE=0 → STRICT fallback, warned)"),
                delta=delta, threshold=0.0,
            )
        bar = k_se * se
        ok = delta > bar
        return GateDecision(
            accept=ok,
            reason=(
                f"Δ={delta:+.4f} {'>' if ok else '<='} {k_se}·SE={bar:.4f} "
                f"(SE={se:.4f}, resolvable effect size 2·SE={2 * se:.4f})"
            ),
            delta=delta,
            threshold=bar,
            resolvable_effect_size=round(2 * se, 6),
        )

    if mode == "threshold":
        ok = delta > threshold
        return GateDecision(ok, f"Δ={delta:+.4f} {'>' if ok else '<='} {threshold:.4f}", delta, threshold)

    if mode == "strict":
        ok = delta > 0
        return GateDecision(ok, f"Δ={delta:+.4f} {'>' if ok else '<='} 0", delta, 0.0)

    if mode == "pareto":
        resolved = _resolve_pareto_objectives(
            objectives, metrics_candidate, metrics_current)

        states: dict[str, str] = {}
        reward_delta, reward_se, reward_threshold = delta, 0.0, 0.0
        for obj in resolved:
            name = obj["name"]
            if name == "reward":
                if paired_deltas:
                    reward_delta, reward_se = _paired_mean_se(
                        list(paired_deltas), paired_se_floor)
                else:
                    reward_delta = delta
                    reward_se = math.sqrt(candidate_stderr ** 2 + current_stderr ** 2)
                reward_threshold = k_se * reward_se
                states[name] = _objective_state(reward_delta, reward_se, k_se)
                continue
            mc, mcur = metrics_candidate or {}, metrics_current or {}
            if name not in mc or name not in mcur:
                # _resolve_pareto_objectives only checks the UNION of both sides, so a
                # key present on one side and absent on the other still passes that
                # check. Reading it as 0.0 here would fabricate a fake delta — refuse
                # instead (same "refuse, don't silently degrade" rule as the fallback
                # chain above).
                raise ParetoObjectiveError(
                    f"pareto gate: objective {name!r} is missing from "
                    f"metrics_candidate or metrics_current (present: "
                    f"candidate={name in mc}, current={name in mcur}) — refusing to "
                    "treat the missing side as 0.0")
            cand_v, cur_v = float(mc[name]), float(mcur[name])
            raw_delta = cand_v - cur_v
            signed_delta = raw_delta if obj["direction"] == "maximize" else -raw_delta
            msc, mscur = metrics_stderr_candidate or {}, metrics_stderr_current or {}
            if name not in msc or name not in mscur:
                # Without a real stderr, _objective_state falls back to a fixed
                # epsilon — fine for reward (SE is always derivable from the paired/
                # independent samples) but for cost/latency/tokens that silently lets
                # pure float noise flip the verdict. Refuse rather than lower the bar.
                raise ParetoObjectiveError(
                    f"pareto gate: objective {name!r} has no stderr supplied via "
                    "metrics_stderr_candidate/metrics_stderr_current — refusing to "
                    "fall back to a float-noise epsilon bar for a non-reward objective")
            se = math.sqrt(float(msc[name]) ** 2 + float(mscur[name]) ** 2)
            states[name] = _objective_state(signed_delta, se, k_se)

        # Reuse selection.dominates rather than reimplementing dominance: encode each
        # objective as a 0/1 "maximize" score (1 = this side is significantly ahead),
        # so a tie contributes to neither side and real noise never counts as a win.
        cur_score = {name: (1.0 if st == "worse" else 0.0) for name, st in states.items()}
        cand_score = {name: (1.0 if st == "better" else 0.0) for name, st in states.items()}
        current_dominates = selection.dominates(cur_score, cand_score)
        any_better = any(st == "better" for st in states.values())
        accept = (not current_dominates) and any_better

        summary = ", ".join(f"{name}={st}" for name, st in states.items())
        reason = (
            f"pareto[{summary}] -> {'ACCEPT (non-dominated, real win on >=1 objective)' if accept else ('REJECT (dominated by current)' if current_dominates else 'REJECT (no significant win on any objective)')}"
        )
        return GateDecision(
            accept=accept, reason=reason, delta=reward_delta, threshold=reward_threshold,
            resolvable_effect_size=(round(2 * reward_se, 6) if reward_se else None),
        )

    if mode == "epsilon_constraint":
        violations = []
        mc, msc = metrics_candidate or {}, metrics_stderr_candidate or {}
        for c in (constraints or []):
            name, ceiling = c["name"], float(c["max"])
            if name not in mc:
                raise ParetoObjectiveError(
                    f"epsilon_constraint gate: constraint {name!r} has no value in "
                    "metrics_candidate — refusing to treat a missing measurement as satisfied")
            if name not in msc:
                raise ParetoObjectiveError(
                    f"epsilon_constraint gate: constraint {name!r} has no stderr in "
                    "metrics_stderr_candidate — refusing to fall back to a float-noise "
                    "epsilon for a hard ceiling check")
            value, se = float(mc[name]), float(msc[name])
            worst_case = value + k_se * se
            if worst_case > ceiling:
                violations.append(
                    f"{name}={value:.4f} (+{k_se}·SE={worst_case:.4f}) > ceiling {ceiling:.4f}")
        if violations:
            return GateDecision(
                accept=False,
                reason=f"epsilon_constraint REJECT: constraint(s) not confidently cleared: "
                       f"{'; '.join(violations)}",
                delta=delta, threshold=0.0,
            )
        # Constraints cleared (or none declared) — the primary objective (reward) is still
        # gated on real evidence via the SAME paired test the ``paired`` mode uses; it
        # self-degrades to ``significant`` when no per-task vector is available (see the
        # ``paired`` branch above).
        inner = _verdict(current_val, candidate_val, split=split, mode="paired", k_se=k_se,
                         candidate_stderr=candidate_stderr, current_stderr=current_stderr,
                         paired_deltas=paired_deltas, paired_se_floor=paired_se_floor,
                         run_dir=run_dir)
        names = ", ".join(c["name"] for c in (constraints or [])) or "none declared"
        inner.reason = f"epsilon_constraint[constraints: {names}, all cleared] -> {inner.reason}"
        return inner

    raise ValueError(f"unknown gate mode: {mode!r}")
