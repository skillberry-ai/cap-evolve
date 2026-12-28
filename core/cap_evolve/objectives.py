"""Reward-gated multi-objective decision (issue #711): cost is only comparable on the same job.

The old cost objective was the mean over ALL trials, which is confounded by pass rate (failures
cost ~1.7x passes), so a candidate that gives up early looks cheap and one that solves a bit more
looks cheaper than it is. ``decide_reward_gated`` asks two questions in order:

1. **Reward feasibility** (cost can never buy its way past): paired reward delta ``dR`` with SE
   floored at the within-task trial noise of the data in hand (no fixed constant; it shrinks with
   more tasks and trials). Clearly worse than ``-m`` -> reject; cannot tell yet
   -> ``indecisive`` (grow trials, NEVER accept); feasible -> stage 2.
2. **Cost, only when the spec declares a cost objective** (``has_cost_objective``: a non-display
   objective named ``cost`` or ``cost_usd``, or with ``source: cost_usd``; no other name counts); with
   none, a reward-superior candidate is accepted on reward alone. **Epsilon-constraint ordering** on
   matched-success cost (tasks both arms solve): reward superior -> cost is a constraint
   (``<= +eps_c`` accept, else TRADE-OFF: archive only, never champion); otherwise only a real
   cost win (``< -delta_c``, z <= -1.65, coverage >= 0.7, cost per success not worse) is accepted.

Sequential validity: the verdict is re-run as trials grow (indecisive -> grow). Each ACCEPT branch
(reward superior; cost win) must clear ``z_accept = Z(1 - alpha_accept / (branches * looks))`` -- a
one-sided Bonferroni split of ``alpha_accept`` (0.05) over ``looks`` (8) evaluations and the accept
branches that are on: 1 without a cost objective (z = 2.50), 2 with one (z = 2.73). So the cumulative false-accept rate over up to ``looks`` re-evaluations is <= alpha_accept by the
union bound -- IF the candidate is not re-evaluated more than ``looks`` times. This module is
pure and does NOT count looks itself: ``gate.decide`` does, with a per-candidate counter that
returns ``indecisive`` once a candidate's re-evaluations pass ``looks`` (see ``gate.py``, #1038).
``looks`` is kept at the real maximum: trials
per task grow 1 -> 8, i.e. 7 checkpoints (2..8), tested on byte-identical null pairs. Cost-per-
success and overall cost must also be confidently NOT worse (upper confidence bound), and a
candidate whose cost was not recorded is INDECISIVE (missing cost is not free).

Evidence source: the caller supplies the task records (``load_trials`` reads rollouts by tag);
this module does not consult the ``eval_index`` ledger, so top-up trials recorded under another tag
must be passed in by the caller.

Pure: the only I/O is ``load_trials``. Returns a plain ``RGVerdict``; ``gate.py`` wraps it in a
``GateDecision`` (this module must not import gate, which imports it).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from statistics import NormalDist, stdev

_Z_WIN = 1.65
_ROLES = ("gate", "pareto", "display")
_BASES = ("all", "matched_success", "per_success")


@dataclass
class TrialRec:
    task: str
    k: int
    reward: float
    cost_usd: float | None   # None = not recorded (NOT free)
    n_msgs: float = 0.0
    latency_s: float = float("nan")
    extras: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"task": self.task, "k": self.k, "reward": self.reward, "cost_usd": self.cost_usd,
                "n_msgs": self.n_msgs, "latency_s": None if math.isnan(self.latency_s) else self.latency_s,
                "extras": dict(self.extras)}

    @classmethod
    def from_dict(cls, d: dict) -> "TrialRec":
        lat = d.get("latency_s")
        return cls(task=str(d["task"]), k=int(d.get("k", 0)), reward=float(d["reward"]),
                   cost_usd=None if d.get("cost_usd") is None else float(d["cost_usd"]), n_msgs=float(d.get("n_msgs") or 0.0),
                   latency_s=float("nan") if lat is None else float(lat),
                   extras=dict(d.get("extras") or {}))


@dataclass
class GateCfg:
    m: float = 0.03            # reward feasibility margin (~1 task of 30)
    alpha: float = 0.2         # feasibility confidence 1-alpha (not superiority)
    k_sup: float | None = None  # reward-superior bar on dR/SE; None = z_accept (sequential)
    alpha_accept: float = 0.05  # cumulative false-accept budget over ``looks`` re-evaluations
    looks: int = 8             # max re-evaluations of one candidate (trials/task 2..8 = 7 checkpoints, 1 spare)
    min_cost_coverage: float = 0.9
    max_reward: float = 1.0
    eps_c: float = 0.05        # max relative matched-cost rise for a reward-superior accept
    delta_c: float = 0.03      # min relative matched-cost drop for a cost-win accept
    min_coverage: float = 0.7
    theta: float | None = None  # success bar; None = 0.8 * max_reward (never data-dependent)
    noise_floor: float | None = None  # None = derive from the data (within-task trial noise)


def cfg_from_spec(spec: dict | None) -> GateCfg:
    raw = (spec or {}).get("reward_gated") or {}
    return GateCfg(**{k: v for k, v in raw.items() if k in GateCfg.__dataclass_fields__})


def z_accept(cfg: GateCfg, branches: int = 1) -> float:
    # one-sided tests; the union bound splits alpha over the looks AND the accept branches that are on
    # (reward superior; cost win only when a cost objective is declared)
    return NormalDist().inv_cdf(1 - cfg.alpha_accept / (branches * cfg.looks))


def has_cost_objective(objectives) -> bool:
    """True when the spec asks for cost to be controlled: an objective on ``cost_usd`` (explicit
    ``source: cost_usd``, or a plain ``cost`` entry) that is not display-only. Without one, cost
    must not block or buy an accept."""
    for o in objectives or []:
        if o.get("role") == "display":
            continue
        if o.get("source") == "cost_usd" or (o.get("source") is None and o.get("name") in ("cost", "cost_usd")):
            return True
    return False


def cost_gating_enabled(spec: dict | None) -> bool:
    """``optimizer.ablation.cost_gating`` / env ``CAPEVOLVE_COST_GATING`` (env wins; default on).
    False => the legacy gate mode."""
    from .optimizer_config import enabled
    return enabled("cost_gating", spec)


# ---- loading ---------------------------------------------------------------------------------

def _latency(trace) -> float:
    try:
        ts = [datetime.fromisoformat(x["timestamp"]) for x in trace if x.get("timestamp")]
        return (max(ts) - min(ts)).total_seconds() if len(ts) > 1 else float("nan")
    except (ValueError, TypeError):
        return float("nan")


def load_trials(run_dir, tags, split: str = "val", min_trial: int = 0) -> list[TrialRec]:
    """Errored trials are kept as reward 0 (an unmeasured trial is a failure, not a shed task).
    Per-trial records from ``rollouts/<split>/<task>__<tag>__t<k>.json``, POOLED over ``tags``
    (byte-identical replicates are one arm). Errored trials are skipped, as in
    ``harness.split_result_from_rollouts``. ``min_trial`` (default 0 = all) keeps only trials with
    index ``k >= min_trial``: the FRESH trials of a top-up, excluding the evidence that selected the
    candidate."""
    tags = [tags] if isinstance(tags, str) else list(tags)
    vdir = run_dir.rollout_dir(split) if hasattr(run_dir, "rollout_dir") else run_dir.rollouts / split
    out: list[TrialRec] = []
    if not vdir.exists():
        return out
    for tag in tags:
        for f in sorted(vdir.glob(f"*__{tag}__t*.json")):
            rec = json.loads(f.read_text(encoding="utf-8"))
            sc, ro = rec.get("score") or {}, rec.get("rollout") or {}
            errored = bool(ro.get("error") or (sc.get("raw") or {}).get("errored"))
            metrics = {m["name"]: m["value"] for m in sc.get("metrics") or []
                       if isinstance(m, dict) and "name" in m}
            tid = str(sc.get("task_id") or f.name.split("__")[0])
            k = int(f.stem.rsplit("__t", 1)[1]) if "__t" in f.stem else 0
            if k < min_trial:
                continue
            out.append(TrialRec(
                task=tid, k=k, reward=0.0 if errored else float(sc.get("reward", 0.0)),
                cost_usd=None if ro.get("cost_usd") is None else float(ro["cost_usd"]),
                n_msgs=float(metrics.get("num_messages", len(ro.get("trace") or []))),
                latency_s=_latency(ro.get("trace") or []),
                extras={**metrics, **({"errored": 1} if errored else {})}))
    return out


# ---- estimators ------------------------------------------------------------------------------

def _mean(xs):
    return sum(xs) / len(xs)


def _se(xs) -> float:
    return stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else float("nan")


def _by_task(trials) -> dict[str, list[TrialRec]]:
    out: dict[str, list[TrialRec]] = {}
    for t in trials:
        out.setdefault(t.task, []).append(t)
    return out


def _z(d: float, se: float) -> float:
    return d / se if se and se == se else 0.0


def success_theta(cfg: GateCfg) -> float:
    return cfg.theta if cfg.theta is not None else 0.8 * cfg.max_reward


def _within_se(P, C, tasks) -> float:
    """SE of dR implied by trial-to-trial noise inside each task (0 when every task has 1 trial)."""
    p, c = _by_task(P), _by_task(C)

    def var_over_k(trs):
        xs = [t.reward for t in trs]
        return stdev(xs) ** 2 / len(xs) if len(xs) > 1 else 0.0
    tot = sum(var_over_k(p[i]) + (var_over_k(c[i]) if i in c else 0.0) for i in tasks)
    return math.sqrt(tot) / len(tasks) if tasks else 0.0


def paired_reward(P, C, noise_floor: float | None = None, max_reward: float = 1.0) -> dict:
    """``dR = mean_i(R_i^c - R_i^p)`` over tasks in the parent arm; SE across tasks, floored at the
    within-task trial noise derived from this data (``noise_floor`` overrides; no fixed constant)."""
    p, c = _by_task(P), _by_task(C)
    tasks = sorted(p)
    # tasks the candidate has no trial for count as reward 0: shedding a task is a failure
    d = [(_mean([t.reward for t in c[i]]) if i in c else 0.0) - _mean([t.reward for t in p[i]])
         for i in tasks]
    se = _se(d) if d else float("nan")
    if noise_floor is None:
        # data-derived floor: trial noise inside tasks, plus a small resolution term that shrinks with n
        # (the exponent 1.5 is a choice, not a measurement: it only keeps the SE above 0)
        # the scale is the reward RANGE (not the observed values): a few tasks that all moved by the same
        # tiny amount must not produce a tiny SE and a huge z
        scale = max(abs(max_reward), 1e-9)
        within = _within_se(P, C, tasks)
        floor = max(within, scale / max(len(tasks), 1) ** 1.5 if tasks else 1e-9)
        se_sup = floor
        one_trial = all(len(p[i]) == 1 and len(c.get(i, [])) <= 1 for i in tasks)
        if tasks and within == 0.0 and (one_trial or se != se or se == 0.0):
            # NO trial noise is observable: with one trial per task (always),
            # or with more trials only when the lift is exactly constant.
            # A constant or almost constant lift then looks far too precise,
            # so for the CLAIM "this candidate is better" assume the worst
            # case: one trial of a reward in [0, scale] has SD at most
            # scale / 2, so the mean over n tasks has SE at most
            # scale / (2 sqrt(n)). The "no worse than the parent" test keeps
            # the small floor, so identical results (dR = 0) still pass it.
            se_sup = max(floor, scale / (2.0 * math.sqrt(len(tasks))))
    else:
        floor = se_sup = noise_floor
    if not d:
        return {"d": 0.0, "se": floor, "se_sup": se_sup, "se_raw": float("nan"), "n": 0}
    return {"d": _mean(d), "se_raw": se, "se": max(0.0 if se != se else se, floor),
            "se_sup": max(0.0 if se != se else se, se_sup), "n": len(d)}


def matched_cost(P, C, theta: float, value=lambda t: t.cost_usd) -> dict:
    """Cost on tasks with >=1 passing trial in BOTH arms (``C_i`` = mean over passing trials).
    ``strict`` repeats it on tasks where EVERY trial passes in both (sensitivity)."""
    p, c = _by_task(P), _by_task(C)
    passing = lambda trs: [value(t) for t in trs if t.reward >= theta and value(t) is not None]
    parent_pass = [i for i in p if passing(p[i])]
    M = sorted(i for i in parent_pass if i in c and passing(c[i]))
    out = _paired_stat([_mean(passing(p[i])) for i in M], [_mean(passing(c[i])) for i in M])
    out.update(tasks=M, coverage=len(M) / len(parent_pass) if parent_pass else 0.0)
    allpass = lambda trs: all(t.reward >= theta for t in trs)
    S = [i for i in M if allpass(p[i]) and allpass(c[i])]
    mv = lambda trs: _mean([value(t) for t in trs if value(t) is not None] or [0.0])
    strict = _paired_stat([mv(p[i]) for i in S], [mv(c[i]) for i in S])
    out["strict"] = strict
    out["sensitivity_disagree"] = bool(S) and strict["n"] > 1 and (strict["d"] > 0) != (out["d"] > 0)
    return out


def _paired_stat(x, y) -> dict:
    n = len(x)
    if not n:
        return {"n": 0, "d": 0.0, "rel": 0.0, "se": float("nan"),
                "se_rel": float("nan"), "z": 0.0}
    d = [b - a for a, b in zip(x, y)]
    ma = _mean(x)
    se = _se(d)
    return {"n": n, "mean_p": ma, "mean_c": _mean(y), "d": _mean(d), "rel": _mean(d) / ma if ma else 0.0,
            "se": se, "se_rel": se / ma if ma else float("nan"), "z": _z(_mean(d), se)}


def _ratio(arm, tasks, value):
    """Ratio estimator ``sum value / sum reward`` with per-task (cluster) influence values."""
    g = _by_task(arm)
    c = [_mean([value(t) for t in g[i]]) for i in tasks]
    r = [_mean([t.reward for t in g[i]]) for i in tasks]
    rb = _mean(r)
    if rb <= 0:
        return float("inf"), [0.0] * len(tasks)
    E = sum(c) / sum(r)
    return E, [(ci - E * ri) / rb for ci, ri in zip(c, r)]


def cost_per_success(P, C, value=lambda t: t.cost_usd) -> dict:
    """``E = sum cost / sum reward`` (partial credit falls out), paired delta-method CI. A cheap
    failure cuts numerator AND denominator, so E does not reward it."""
    ts = sorted(set(_by_task(P)) & set(_by_task(C)))
    if not ts:
        return {"n": 0, "d": 0.0, "rel": 0.0, "se": float("nan"), "z": 0.0}
    Ep, up = _ratio(P, ts, value)
    Ec, uc = _ratio(C, ts, value)
    if math.isinf(Ep) or math.isinf(Ec):
        worse = math.isinf(Ec) and not math.isinf(Ep)
        return {"n": len(ts), "E_p": Ep, "E_c": Ec, "d": float("inf") if worse else 0.0, "rel": 0.0,
                "se": float("nan"), "z": 99.0 if worse else 0.0}
    se = _se([b - a for a, b in zip(up, uc)])
    return {"n": len(ts), "E_p": Ep, "E_c": Ec, "d": Ec - Ep, "rel": (Ec - Ep) / Ep if Ep else 0.0,
            "se": se, "se_rel": se / Ep if Ep else float("nan"), "z": _z(Ec - Ep, se)}


# ---- plug-in metrics -------------------------------------------------------------------------

def _value_fn(spec: dict):
    src = spec.get("source", "cost_usd")
    if src == "cost_usd":
        return lambda t: t.cost_usd
    if src == "latency":
        return lambda t: None if math.isnan(t.latency_s) else t.latency_s
    key = src.split(":", 1)[1] if src.startswith("metric:") else spec["name"]
    return lambda t: t.extras.get(key)


def _validate(objs):
    out = []
    for o in objs or []:
        if o.get("role") is None:
            continue  # legacy pareto/epsilon entries (reward, cost, ...) carry no role
        if o.get("direction") not in ("min", "max", "minimize", "maximize"):
            raise ValueError(f"reward_gated objective {o.get('name')!r}: unknown direction "
                             f"{o.get('direction')!r} (expected min|max)")
        if o["role"] not in _ROLES:
            raise ValueError(f"reward_gated objective {o.get('name')!r}: unknown role {o['role']!r}")
        if o.get("basis", "all") not in _BASES:
            raise ValueError(f"reward_gated objective {o.get('name')!r}: unknown basis {o['basis']!r}")
        out.append(o)
    return out


def metric_delta(P, C, spec: dict, theta: float) -> dict:
    """Parent->candidate delta of one plug-in metric, sign-adjusted so ``worse > 0`` always
    means the candidate got worse in the declared direction."""
    f = _value_fn(spec)
    basis = spec.get("basis", "all")
    keep = lambda arm: [t for t in arm if f(t) is not None]
    P, C = keep(P), keep(C)
    if basis == "matched_success":
        r = matched_cost(P, C, theta, f)
    elif basis == "per_success":
        r = cost_per_success(P, C, f)
    else:
        p, c = _by_task(P), _by_task(C)
        ts = sorted(set(p) & set(c))
        r = _paired_stat([_mean([f(t) for t in p[i]]) for i in ts], [_mean([f(t) for t in c[i]]) for i in ts])
    lower_better = spec["direction"] in ("min", "minimize")
    sign = 1.0 if lower_better else -1.0
    r["worse"] = sign * r["d"]
    r["worse_rel"] = sign * r["rel"]
    r["worse_z"] = sign * r["z"]
    return r


# ---- the decision ----------------------------------------------------------------------------

@dataclass
class RGVerdict:
    outcome: str            # accept | reject | indecisive | tradeoff
    reason: str
    delta: float            # dR
    evidence: dict

    @property
    def accept(self) -> bool:
        return self.outcome == "accept"


def decide_reward_gated(P, C, objectives=None, cfg: GateCfg | None = None) -> RGVerdict:
    cfg = cfg or GateCfg()
    objs = _validate(objectives)
    za = NormalDist().inv_cdf(1 - cfg.alpha)
    theta = success_theta(cfg)
    cost_on = has_cost_objective(objectives)
    zacc = z_accept(cfg, 2 if cost_on else 1)
    k_sup = zacc if cfg.k_sup is None else cfg.k_sup
    R = paired_reward(P, C, cfg.noise_floor, cfg.max_reward)
    d, se, se_sup = R["d"], R["se"], R.get("se_sup", R["se"])
    # Both tests are on (dR + m)/SE. (The design text wrote (dR - m) for infeasible, which would
    # reject a byte-identical candidate sitting at the noise floor.)
    zf = (d + cfg.m) / se
    ev: dict = {"reward": {**R, "z_feasible": zf, "z_superior": d / se_sup}, "theta": theta,
                "displays": {}}

    def out(outcome, reason, stage="ordering"):
        ev["stage"] = stage
        return RGVerdict(outcome, reason, d, ev)

    cov = lambda arm: sum(t.cost_usd is not None for t in arm) / len(arm) if arm else 0.0
    ev["cost_coverage"] = {"parent": cov(P), "candidate": cov(C)}
    # cost estimators only see trials whose cost was recorded; reward stays on all trials
    Pc, Cc = ([t for t in a if t.cost_usd is not None] for a in (P, C))
    Pc, Cc = list(Pc), list(Cc)
    M = matched_cost(Pc, Cc, theta)
    E = cost_per_success(Pc, Cc)
    A = _all_cost(Pc, Cc)
    ev["cost_matched"], ev["ecps"], ev["cost_all"] = M, E, A
    for o in objs:
        if o["role"] == "display":
            ev["displays"][o["name"]] = metric_delta(P, C, o, theta)

    if zf <= -za:
        return out("reject", f"reward infeasible: dR={d:+.4f} (SE {se:.4f}) is worse than -{cfg.m}"
                             f" at {1 - cfg.alpha:.0%} confidence; cost cannot buy this back", "feasibility")
    if zf < za:
        return out("indecisive", f"reward undetermined: dR={d:+.4f}, z_feasible={zf:.2f} < {za:.2f}"
                                 " -> grow trials, never accept", "feasibility")
    ev["cost_gated"] = cost_on
    if cost_on and min(ev["cost_coverage"].values()) < cfg.min_cost_coverage:
        return out("indecisive", f"cost unmeasured: coverage {ev['cost_coverage']} < "
                                 f"{cfg.min_cost_coverage}; a missing cost is not free", "feasibility")
    for g in (o for o in objs if o["role"] == "gate"):
        r = ev["displays"][g["name"]] = metric_delta(P, C, g, theta)
        margin = float(g.get("margin", 0.0))
        gse = r["se"] if r["se"] == r["se"] else 0.0
        if ((r["worse"] - margin) / gse >= za) if gse > 0 else (r["worse"] > margin):
            return out("reject", f"gate metric {g['name']} breached margin {margin}: "
                                 f"worse by {r['worse']:+.4g}", "feasibility")

    pareto = ([("matched_cost", M, cfg.eps_c)] if cost_on else []) + [
        (o["name"], ev["displays"].setdefault(o["name"], metric_delta(P, C, o, theta)),
         float(o.get("eps", cfg.eps_c)))
        for o in sorted((o for o in objs if o["role"] == "pareto"), key=lambda o: o.get("order", 0))]
    over = [n for n, r, eps in pareto if _rel(r) > eps]
    # one-sided non-inferiority: upper confidence bound (at z=2) of the relative delta
    # (cost_per_success returns no se_rel when a parent's reward total is 0: unknown bound)
    ub = lambda r: (r["rel"] + 2.0 * r["se_rel"]
                    if r.get("n", 0) > 1 and r.get("se_rel", float("nan")) == r.get("se_rel", float("nan"))
                    else float("inf"))
    # a parent that solves nothing has no cost per success to compare against: not a cost rise
    parent_unsolved = math.isinf(E.get("E_p", 0.0)) and not math.isinf(E.get("E_c", float("inf")))
    e_ok_sup = (ub(E) <= cfg.eps_c or parent_unsolved) if cost_on else True
    if d / se_sup > k_sup:
        if cost_on and M["sensitivity_disagree"]:
            return out("indecisive", "matched vs strict (all-pass) cost disagree in sign: "
                                     "success-conditioning bias cannot be ruled out -> grow trials")
        if not over and e_ok_sup:
            if not cost_on:
                return out("accept", f"reward superior (dR={d:+.4f}, z={d / se_sup:.2f}); no cost objective "
                                     "declared, so cost is not gated")
            if parent_unsolved and M["n"] == 0:
                # cost per success: infinite for the parent, finite for the candidate; say so instead of
                # quoting a matched cost over zero shared successes
                return out("accept", f"reward superior (dR={d:+.4f}, z={d / se_sup:.2f}); the parent solves no "
                                     f"task, so cost is not compared (overall cost {A['rel']:+.1%})")
            return out("accept", f"reward superior (dR={d:+.4f}, z={d / se_sup:.2f}) and matched cost "
                                 f"{M['rel']:+.1%} within +{cfg.eps_c:.0%}")
        ev["tradeoff"] = True
        return out("tradeoff", f"reward superior but {over or ['cost_per_success']} exceed their constraint "
                               f"(matched cost {M['rel']:+.1%}): archive only, not champion")
    win = (cost_on and M["n"] > 1 and M["rel"] < -cfg.delta_c and M["z"] <= -zacc
           and M["coverage"] >= cfg.min_coverage and not over
           and d >= -cfg.m / 3                  # the point estimate must not be a loss either
           and ub(E) <= 0 and ub(A) <= 0)       # E and overall cost confidently NOT worse
    if win and M["sensitivity_disagree"]:
        return out("indecisive", "matched vs strict (all-pass) cost disagree in sign: "
                                 "success-conditioning bias cannot be ruled out -> grow trials")
    if win:
        return out("accept", f"non-inferior reward and matched cost win {M['rel']:+.1%} "
                             f"(z={M['z']:.2f}, coverage {M['coverage']:.0%})")
    return out("reject", f"no reward gain and no cost win (matched cost {M['rel']:+.1%}, "
                         f"z={M['z']:.2f}, coverage {M['coverage']:.0%}, E z={E['z']:.2f})")


def _all_cost(P, C) -> dict:
    p, c = _by_task(P), _by_task(C)
    ts = sorted(set(p) & set(c))
    return _paired_stat([_mean([t.cost_usd for t in p[i]]) for i in ts],
                        [_mean([t.cost_usd for t in c[i]]) for i in ts])


def _rel(r: dict) -> float:
    return r.get("worse_rel", r.get("rel", 0.0)) if r.get("n") else 0.0
