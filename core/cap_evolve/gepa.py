"""GEPA — the sample-efficient reflective Pareto optimizer (arXiv:2507.19457).

This is the *real* GEPA loop, distinct from a plain hill-climb: it
adds the economy that makes GEPA sample-efficient — a cheap **minibatch** stage in
front of the expensive full-val gate — plus a **reflective dataset** built from
traces, a **per-instance Pareto frontier** with frequency-weighted parent
sampling, **round-robin component focus**, **system-aware merge**, an **eval
cache**, and a **rollout/metric-call budget**.

Why it lives here and not in ``harness.py``: the task spec asks for all the new
loop logic in one module that only *imports* from harness/loop/selection. So this
file owns the GEPA control flow and reuses the honesty-critical primitives
(``evaluate_candidate``, ``run_step``, ``gate.decide``, the seal) unchanged.

The shape of the loop (each numbered step maps to GEPA §3):

  1. Seed the pool with the baseline candidate (already val-scored = ``seed_val``)
     and build a per-instance Pareto frontier over its per-task val rewards.
  2. **Select a parent** by sampling the frontier weighted by how many val
     instances each non-dominated candidate is best at (``pareto_per_instance``),
     with a seeded, logged RNG.
  3. Sample a **minibatch** of train ids.
  4. Eval the parent on the minibatch (with traces) — cheap, cached.
  5. Build a **reflective dataset** over the parent's FAILING minibatch tasks
     (input + output/trajectory + feedback) → ``REFLECTION.md``, plus a round-robin
     **component focus** → ``FOCUS.md``, then invoke the optimizer.
  6. Eval the **child on the same minibatch**; **local gate** ``sum(child) >
     sum(parent)``. Only on pass do we spend more.
  7. On local-gate pass: pay for a **full val** eval and apply the honest
     significance ``gate.decide`` (val-only, paired) via ``run_step``'s accept
     path; on accept the child joins the pool + frontier.
  8. Budget is in **metric-calls** (primary) with a secondary iteration cap; both
     minibatch and full-val evals count via ``run_dir.update_spent``.
  9. The **eval cache** dedupes ``(candidate-hash, task_id)`` rollouts.
 10. **System-aware merge** (gated by ``--max-merges``/cadence): after an accept,
     occasionally find two frontier dominators sharing a common ancestor that both
     beat, build a merged candidate component-wise, minibatch-gate it, then
     full-val + standard gate.
 11. Test is never touched; minibatch/merge evals draw from train/val only.

Pure stdlib + the cap_evolve engine.
"""

from __future__ import annotations

import json
import random
import shutil
import time
from pathlib import Path
from typing import Callable

from . import feedback_digest
from . import gate as gate_mod
from . import integrity
from . import selection
from .cache import EvalCache, hash_candidate_dir
from .harness import (
    note_optimizer_outcome,
    OptimizerContext,
    _note_unpriced_optimizer,
    move_is_resolved,
    _init_memory_store,
    _live,
    _paired_deltas,
    _resolve_workers,
    _SNAPSHOT_IGNORE,
    evaluate_candidate,
    gate_statistics,
    joint_coverage,
    movement,
    planned_val_ids,
    pop_paper_switches,
    record_iteration,
    split_result_from_rollouts,
)
from .loop import SplitResult, aggregate_scores, has_valid_trials
from .rundir import RunDir
from .trials import run_trials_pool
from .types import NON_CAPABILITY_DIRS, NON_CAPABILITY_FILES, Rollout, Score

OptimizerFn = Callable[[Path, str], None]

# Optimizer-scratch / non-capability files that must NOT count as editable
# "components" (they perturb neither the capability nor the content hash).
_NON_COMPONENT = NON_CAPABILITY_FILES
_NON_COMPONENT_DIRS = NON_CAPABILITY_DIRS


# ---- components (editable capability files) -------------------------------

def _components(candidate_dir: Path) -> list[str]:
    """Editable capability files of a candidate, as sorted relative paths.

    These are GEPA's "components": the units the optimizer edits and the merge
    recombines. Scratch/memory files and vcs dirs are excluded (same exclusions
    the eval cache uses) so the component list is the *capability* surface only.
    For a monolithic single-file capability this returns one path; the merge step
    degrades gracefully in that case.
    """
    cdir = Path(candidate_dir)
    out: list[str] = []
    if not cdir.exists():
        return out
    for p in sorted(cdir.rglob("*"), key=lambda x: str(x)):
        if not p.is_file():
            continue
        rel = p.relative_to(cdir)
        if p.name in _NON_COMPONENT:
            continue
        if any(part in _NON_COMPONENT_DIRS for part in rel.parts):
            continue
        out.append(str(rel).replace("\\", "/"))
    return out


# ---- minibatch evaluation (subset of train, with traces + cache) ----------

def _eval_minibatch(
    adapter,
    candidate_dir: Path,
    task_ids: list[str],
    *,
    run_dir: RunDir,
    cache: EvalCache | None,
    tag: str,
    seed: int = 0,
    workers: int | None = None,
) -> SplitResult:
    """Run + score a candidate on a SPECIFIC set of train task ids (one trial).

    ``evaluate_candidate`` always scores a whole split, so the minibatch stage —
    which is the entire point of GEPA's economy — gets a focused evaluator here.
    It mirrors ``evaluate_candidate``'s mechanics (``_live`` ctx, persisted
    rollouts in the same on-disk shape, ``update_spent(metric_calls=...)``,
    ``aggregate_scores``) and additionally:

      * keeps full traces in the per-task ``raw`` (``output`` + ``trace``) so the
        reflective dataset can show the agent's actual behavior, and
      * consults the **eval cache** keyed on ``(candidate-hash, task_id)`` to skip
        a rollout that was already scored for byte-identical candidate files.

    Minibatch tasks are drawn from TRAIN only (test stays sealed; val is for the
    honest gate). One trial per task — the minibatch is a cheap signal, not the
    significance test.
    """
    # ``workers`` > 1 (default ``harness.DEFAULT_WORKERS``) pools the ROLLOUTS of the
    # cache-missing tasks; scoring, rollout files and — critically — every
    # ``cache.put`` (which rewrites the whole cache file) stay serial, in task order.
    workers = _resolve_workers(workers)
    all_train = {t.id: t for t in adapter.tasks("all")}
    tasks = [all_train[tid] for tid in task_ids if tid in all_train]
    out_dir = run_dir.rollouts / "train"
    out_dir.mkdir(parents=True, exist_ok=True)

    chash = hash_candidate_dir(candidate_dir) if cache is not None else None
    scores: list[Score] = []
    run_cost, run_tokens, n_called = 0.0, 0, 0
    t0 = time.time()

    with _live(adapter, candidate_dir) as ctx:
        pooled = None
        if workers > 1:
            misses = [t for t in tasks
                      if cache is None or cache.get(chash, t.id) is None]
            grid = run_trials_pool(lambda t, s: adapter.run_target(t, ctx, seed=s),
                                   misses, n_trials=1, base_seed=seed, max_workers=workers)
            pooled = {tid: (rs[0] if rs else None) for tid, rs in grid.items()}
        for task in tasks:
            cached = cache.get(chash, task.id) if cache is not None else None
            if cached is not None:
                reward = float(cached.get("reward", 0.0))
                fb = str(cached.get("feedback", ""))
                # Replay the reflective payload: without it a hit feeds
                # _write_reflection an empty output/trace and misclassifies a cached
                # infra failure as an actionable capability defect.
                scores.append(Score(task_id=task.id, reward=reward, feedback=fb,
                                    n=1, stderr=0.0, trial_rewards=[reward],
                                    raw={"cached": True,
                                         "errored": bool(cached.get("errored")),
                                         "output": str(cached.get("output", "")),
                                         "trace": str(cached.get("trace", ""))}))
                continue
            rollout = (pooled.get(task.id) if pooled is not None
                       else adapter.run_target(task, ctx, seed=seed))
            if rollout is None:
                rollout = Rollout(task_id=task.id, error="no rollout")
            errored = bool(getattr(rollout, "error", None))
            run_cost += float(getattr(rollout, "cost_usd", 0.0) or 0.0)
            run_tokens += int(getattr(rollout, "tokens", 0) or 0)
            sc = adapter.score(task, rollout)
            n_called += 1
            out_s = _short(getattr(rollout, "output", None))
            trace_s = _short(getattr(rollout, "trace", None))
            scores.append(Score(
                task_id=task.id, reward=sc.reward, feedback=sc.feedback or "",
                n=1, stderr=0.0, trial_rewards=[sc.reward],
                raw={"errored": errored, "output": out_s, "trace": trace_s},
            ))
            (out_dir / f"{task.id}__{tag}__t0.json").write_text(
                json.dumps({"input": task.input, "rollout": rollout.to_dict(),
                            "score": sc.to_dict()}, default=str),
                encoding="utf-8",
            )
            if cache is not None:
                cache.put(chash, task.id, sc.reward, sc.feedback or "",
                          output=out_s, trace=trace_s, errored=errored)

    elapsed = time.time() - t0
    # Count ONLY rollouts actually fired (cache hits cost nothing) toward budget.
    run_dir.update_spent(metric_calls=n_called, usd=run_cost,
                         runner_tokens=run_tokens, runner_seconds=elapsed)
    result = aggregate_scores("train", scores, ks=(1,))
    result.cost_usd, result.tokens, result.seconds = run_cost, run_tokens, elapsed
    run_dir.log_event("minibatch", tag=tag, ids=list(task_ids),
                      reward=result.reward, fired=n_called,
                      cached=len(task_ids) - n_called,
                      **({"workers": workers} if workers > 1 else {}))
    return result


def _short(x, n: int = 1500) -> str:
    if x is None:
        return ""
    s = x if isinstance(x, str) else json.dumps(x, default=str)
    return s if len(s) <= n else s[:n] + " …[truncated]"


def _sum_reward(result: SplitResult) -> float:
    return sum(float(pt.get("reward", 0.0)) for pt in result.per_task)


# ---- reflective dataset + focus (files in the optimizer workdir) ----------

def _write_reflection(workdir: Path, parent_mb: SplitResult, *, run_dir=None, optimizer=None,
                      budget: "feedback_digest.Budget | None" = None) -> str:
    """Write ``REFLECTION.md`` — GEPA's reflective dataset for the FAILING minibatch.

    Each failing task contributes its input, the agent's output/compacted
    trajectory, and the scorer's feedback. Agents read a file far better than a
    giant inlined prompt, so the rich dataset goes to disk and the prompt points at
    it. Returns a short prompt-side summary.

    The tasks' feedback takes HALF of what is left of this iteration's feedback ``budget``
    (``feedback_digest.fit``); the prompt's failure index gets the rest. A condensed entry's
    full text is linked, and the linked files are copied into ``workdir``.
    """
    per = parent_mb.per_task
    failing = [pt for pt in per if (pt.get("reward", 0) or 0) < 1.0]
    passing = [pt for pt in per if (pt.get("reward", 0) or 0) >= 1.0]
    # Worst first: ``fit`` expects rows most important first and names the tail when short.
    actionable = sorted((pt for pt in failing if not (pt.get("raw") or {}).get("errored")),
                        key=lambda pt: ((pt.get("reward", 0) or 0), str(pt.get("task_id"))))
    errored = [pt for pt in failing if (pt.get("raw") or {}).get("errored")]

    lines = [
        "# Reflective dataset (GEPA)",
        "",
        f"Parent minibatch reward: {parent_mb.reward:.3f} "
        f"({len(passing)}/{len(per)} sampled tasks pass). Below are the FAILING "
        "tasks with the agent's actual output/trajectory and the scorer's feedback. "
        "Diagnose the COMMON root cause and edit the capability to fix the general "
        "pattern — not one task.",
        "",
    ]
    if errored:
        ids = ", ".join(str(pt.get("task_id")) for pt in errored[:25])
        lines += [
            f"## Ignore — {len(errored)} task(s) failed with run/infra errors",
            "Environment noise (a flaky/aborted run), not a capability problem: " + ids,
            "",
        ]
    fd = feedback_digest
    budget = budget if budget is not None else fd.Budget()
    got = fd.fit(actionable, budget.left // 2, head=lambda pt: "- Feedback: ", run_dir=run_dir,
                 optimizer=optimizer)
    budget.spend(got.used)
    lines.append(f"## {len(actionable)} actionable failing task(s)")
    for pt in got.shown:
        raw = pt.get("raw") or {}
        lines += [
            f"### task {pt.get('task_id')}",
            f"- Agent output: {str(raw.get('output', ''))[:800]}",
        ]
        if raw.get("trace"):
            lines.append(f"- Trajectory: {str(raw.get('trace'))[:800]}")
        lines.append(got.entries[str(pt.get("task_id"))])
        lines.append("")
    if got.rest:
        lines += [got.rest_line, ""]
    if not actionable:
        lines.append("- (no actionable failures sampled; pursue robustness/generalization)")
    text = "\n".join(lines)
    (workdir / "REFLECTION.md").write_text(text, encoding="utf-8")
    fd.provide_linked(text, workdir, run_dir)
    return (f"{len(actionable)} actionable failing minibatch task(s); "
            "full reflective dataset in REFLECTION.md")


def _write_focus(workdir: Path, components: list[str], focus: list[str] | None) -> str:
    """Write ``FOCUS.md`` — which component(s) this iteration should edit.

    ``round_robin`` focuses one component per iteration (cycled by the caller);
    ``all`` lists every component. A targeted focus is GEPA's way of making each
    proposal a small, attributable change rather than a sprawling rewrite.
    """
    if focus is None:
        focus = components
    lines = [
        "# Component focus",
        "",
        "Edit ONLY the component(s) below this iteration (other files exist but are "
        "out of scope right now):",
        "",
    ]
    lines += [f"- {c}" for c in focus] or ["- (no components detected; edit the capability files)"]
    lines += ["", "## All components in this capability", ""]
    lines += [f"- {c}" for c in components] or ["- (none)"]
    (workdir / "FOCUS.md").write_text("\n".join(lines), encoding="utf-8")
    return ", ".join(focus) if focus else "(all)"


def _instructions(reflection_summary: str, focus_label: str, mb_ids: list[str]) -> str:
    return (
        "# GEPA reflective optimization step\n\n"
        f"Minibatch task ids: {', '.join(map(str, mb_ids))}\n"
        f"Component focus: {focus_label}\n\n"
        "Read `REFLECTION.md` (the reflective dataset over the parent's failing "
        "minibatch tasks: inputs, the agent's output/trajectory, and feedback) and "
        "`FOCUS.md` (which component(s) to edit). Diagnose the common root cause and "
        "make ONE targeted edit to the focused component(s) that should fix the "
        "general pattern.\n\n"
        f"Summary: {reflection_summary}\n"
    )


# ---- candidate pool entry --------------------------------------------------

def _entry(cid: str, candidate_dir: Path, result: SplitResult, parent: str | None) -> dict:
    """A pool/frontier entry. ``per_task`` drives the per-instance frontier; the
    full ``result`` is kept for re-prompting; ``parent`` is the lineage edge."""
    return {
        "id": cid,
        "dir": str(candidate_dir),
        "val": result.reward,
        "per_task": result.per_task,
        "result": result,
        "parent": parent,
    }


# ---- merge (system-aware crossover across complementary lineages) ---------

def _ancestors(cid: str, lineage: dict[str, str | None]) -> list[str]:
    """Chain of ancestor ids from ``cid`` up to (and including) the root."""
    out, cur = [], cid
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = lineage.get(cur)
    return out


def _find_merge_pair(frontier: list[dict], lineage: dict[str, str | None],
                     pool: list[dict] | None = None):
    """Two frontier dominators sharing a common ancestor that BOTH improved on.

    GEPA's system-aware merge crosses two complementary descendants of a shared
    ancestor (each fixed different components). We pick the first frontier pair
    whose lineages meet at a common ancestor with strictly lower val than both —
    so the merge genuinely recombines two independent gains. Returns
    ``(a, b, ancestor_id)`` or ``None``.

    The ancestor's val is looked up in the FULL ``pool`` (not just ``frontier``):
    a shared ancestor has almost always been superseded by its own children, so it
    is no longer on the frontier — looking it up in ``frontier`` alone would always
    miss and the merge would never fire. ``pool`` defaults to ``frontier`` only for
    backward compatibility with direct callers.
    """
    lookup = pool if pool is not None else frontier
    by_id = {c["id"]: c for c in frontier}
    ids = [c["id"] for c in frontier]
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = by_id[ids[i]], by_id[ids[j]]
            anc_a = _ancestors(a["id"], lineage)
            anc_b = set(_ancestors(b["id"], lineage))
            common = [x for x in anc_a if x in anc_b]
            for anc in common:
                if anc in (a["id"], b["id"]):
                    continue
                av = _val_of(anc, lookup, lineage)
                if av is None:
                    continue
                if a["val"] > av and b["val"] > av:
                    return a, b, anc
    return None


def _val_of(cid: str, candidates: list[dict], lineage: dict[str, str | None]) -> float | None:
    for c in candidates:
        if c["id"] == cid:
            return c["val"]
    return None


# ---- system-aware merge ELIGIBILITY, as a reusable rule (#638) ------------
#
# The single formalization of GEPA's (arXiv:2507.19457) merge-disjointness criterion:
# two candidates are merge-eligible at a common ancestor iff EACH improved a non-empty,
# DISJOINT set of val tasks relative to it. agent-optimize (round.py's ``mergeable_pairs``,
# merge.py) shares this instead of keeping its own notion of "disjoint" -- see each
# caller's wiring for why a module-level (file/function) fallback still applies when no
# per-task evidence exists for one side.

def ancestors_dag(cid: str, parents_of: dict[str, list[str] | None]) -> list[str]:
    """Nearest-first BFS ancestor ids of ``cid`` over a DAG where a node may have 2+ parents
    (a merge node) -- the multi-parent generalization of ``_ancestors`` above (which assumes
    one parent per id) for callers whose candidate graph allows merges, e.g. agent-optimize's
    ``graph.jsonl`` (``cap_evolve.graph.build_dag``)."""
    out, seen, frontier = [], set(), [cid]
    while frontier:
        nxt = []
        for cur in frontier:
            if cur in seen or cur is None:
                continue
            seen.add(cur)
            out.append(cur)
            nxt.extend(p for p in (parents_of.get(cur) or []) if p not in seen)
        frontier = nxt
    return out


def common_ancestor_dag(a: str, b: str, parents_of: dict[str, list[str] | None]) -> str | None:
    """Nearest common ancestor of ``a``/``b`` in a (possibly multi-parent) candidate DAG: the
    first id in ``a``'s BFS ancestor order that is also an ancestor of ``b``. Mirrors
    ``_find_merge_pair``'s single-parent lineage walk above, generalized to DAG nodes with
    2+ parents (merges of merges). ``None`` when the two share no recorded ancestor."""
    anc_b = set(ancestors_dag(b, parents_of))
    for anc in ancestors_dag(a, parents_of):
        if anc in anc_b and anc not in (a, b):
            return anc
    return None


def task_disjoint_merge_check(run_dir, a: str, b: str, ancestor: str, split: str = "val") -> dict:
    """GEPA's System-aware Merge eligibility (arXiv:2507.19457): ``a``/``b`` are merge-eligible
    at ``ancestor`` iff EACH improved a non-empty, DISJOINT set of val tasks relative to it --
    stricter than "touched different files/functions" (module-level), which is this project's
    pre-existing fallback for when no per-task evidence exists (see each caller's module-check
    fallback, e.g. ``merge_search.is_mergeable``).

    NOTE (#638's scope): this is agent-optimize's rule. GEPA's own merge (``_find_merge_pair``/
    ``_try_merge`` above) does not call it yet -- it still decides on aggregate val vs the
    ancestor, not per-task disjointness; bringing GEPA itself onto this rule is #434, not here.

    "Improved" is ``harness.movement``'s ``fixed`` union ``improved`` for ``a``/``b`` vs
    ``ancestor`` -- built from each side's ALREADY-RECORDED val rollouts (``screen.py``'s
    subset evaluations count: they are real val rollouts, just not the full split), so this
    costs no new evaluation.

    Disjointness is judged ONLY on tasks measured on ALL THREE of ``a``, ``b`` and ``ancestor``
    (``common``) -- NOT on each side's own improved set independently. Two candidates screened
    on disjoint task SUBSETS (``a`` on {t0,t1}, ``b`` on {t2,t3}) have improved sets that are
    disjoint BY CONSTRUCTION, with zero actual evidence either fix is compatible with the
    other's subset; judging them on their own measured ids alone would call every such pair
    eligible for free. Restricting to ``common`` is what prevents that.

    Returns ``{"eligible": bool, "rule": "task_disjoint", "ancestor": ..., "common_tasks": [...],
    "improved_a": [...], "improved_b": [...], "overlap": [...], "reason": ...}`` (the two
    ``improved_*`` lists and ``overlap`` are already restricted to ``common_tasks``). When
    ``common`` is empty (returns ``rule: "no_common_tasks"``) -- including the case where
    either side shares no measured task with the ancestor at all -- or neither side shows an
    improvement inside it, there is no USABLE evidence to decide from, and the caller MUST fall
    back to the module-level check rather than treat the absence of evidence as "allow":
    returns ``{"eligible": None, "rule": "no_common_tasks", "ancestor": ancestor,
    "common_tasks": [...]}``.
    """
    anc_val = split_result_from_rollouts(run_dir, ancestor, split)
    a_val = split_result_from_rollouts(run_dir, a, split)
    b_val = split_result_from_rollouts(run_dir, b, split)
    anc_ids = {str(pt.get("task_id")) for pt in (anc_val.per_task or []) if has_valid_trials(pt)}
    a_ids = {str(pt.get("task_id")) for pt in (a_val.per_task or []) if has_valid_trials(pt)}
    b_ids = {str(pt.get("task_id")) for pt in (b_val.per_task or []) if has_valid_trials(pt)}
    common = anc_ids & a_ids & b_ids
    if not common:
        return {"eligible": None, "rule": "no_common_tasks", "ancestor": ancestor,
                "common_tasks": []}
    mv_a = movement(anc_val.per_task, a_val.per_task)
    mv_b = movement(anc_val.per_task, b_val.per_task)
    imp_a = sorted((set(mv_a["fixed"]) | set(mv_a["improved"])) & common)
    imp_b = sorted((set(mv_b["fixed"]) | set(mv_b["improved"])) & common)
    overlap = sorted(set(imp_a) & set(imp_b))
    common_tasks = sorted(common)
    if overlap:
        return {"eligible": False, "rule": "task_disjoint", "ancestor": ancestor,
                "common_tasks": common_tasks, "improved_a": imp_a, "improved_b": imp_b,
                "overlap": overlap, "reason": f"improved task sets overlap on {overlap}"}
    if imp_a and imp_b:
        return {"eligible": True, "rule": "task_disjoint", "ancestor": ancestor,
                "common_tasks": common_tasks, "improved_a": imp_a, "improved_b": imp_b,
                "overlap": overlap,
                "reason": "each lineage improved a disjoint, non-empty set of val tasks"}
    # No overlap, but neither side (or only one) shows a fix WITHIN the common set: absence
    # of evidence, not evidence of a safe merge -- fall back rather than assert eligibility.
    return {"eligible": None, "rule": "no_common_tasks", "ancestor": ancestor,
            "common_tasks": common_tasks, "improved_a": imp_a, "improved_b": imp_b}


def _build_merge(ancestor_dir: Path, a_dir: Path, b_dir: Path, dst: Path) -> dict:
    """Component-wise merge: start from the ancestor, then for each component take
    whichever descendant CHANGED it relative to the ancestor.

    If both changed the same component, keep ``a``'s version (deterministic tie).
    For a monolithic single-component capability there is nothing to recombine
    independently; the caller skips the merge gracefully in that case. Returns a
    small report of which side each component came from.
    """
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(ancestor_dir, dst)
    comps = sorted(set(_components(a_dir)) | set(_components(b_dir)) | set(_components(ancestor_dir)))
    origin: dict[str, str] = {}
    for rel in comps:
        anc_f, a_f, b_f, d_f = (ancestor_dir / rel, a_dir / rel, b_dir / rel, dst / rel)
        anc_b = anc_f.read_bytes() if anc_f.exists() else None
        a_b = a_f.read_bytes() if a_f.exists() else None
        b_b = b_f.read_bytes() if b_f.exists() else None
        a_changed = a_b is not None and a_b != anc_b
        b_changed = b_b is not None and b_b != anc_b
        src_b, who = (anc_b, "ancestor")
        if a_changed:
            src_b, who = a_b, "a"
        elif b_changed:
            src_b, who = b_b, "b"
        origin[rel] = who
        if src_b is not None:
            d_f.parent.mkdir(parents=True, exist_ok=True)
            d_f.write_bytes(src_b)
    return {"origin": origin,
            "recombined": any(v == "b" for v in origin.values())
                          and any(v == "a" for v in origin.values())}


# ---- resume: persist + reconstruct the search state -----------------------

def _persist_gepa_state(run_dir: RunDir, *, lineage: dict, accepts: int,
                        merges_done: int, comp_cursor: int, n_steps: int) -> None:
    """Checkpoint the reconstructable search state after each step.

    Only the lineage + counters are stored — each accepted candidate's val is
    re-read for free from its persisted rollouts on resume, so the file stays tiny.
    Atomic write (a torn checkpoint would mislead resume).
    """
    from .rundir import _atomic_write
    _atomic_write(run_dir.root / "gepa_state.json", json.dumps({
        "lineage": lineage, "accepts": accepts, "merges_done": merges_done,
        "comp_cursor": comp_cursor, "steps": n_steps}, indent=2))


class GepaStateError(ValueError):
    """``gepa_state.json`` can't be used for ``--resume``.

    A plain exception (not ``SystemExit``), so code running gepa in-process can catch
    it. The gepa skill's ``run.py`` catches it and prints just the message to stderr
    with exit 1 (no traceback), the way other resume errors read.
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _read_gepa_state(state_path: Path) -> dict:
    """Load ``gepa_state.json`` for resume, or stop with a plain error.

    A crash can leave the file truncated or garbled. Falling back to a seed-only pool
    would quietly drop the saved lineage, so instead name the file and the way out.
    """
    def _fail(why: str) -> GepaStateError:
        return GepaStateError(
            f"--resume: {state_path} {why}, so the GEPA search state (pool, lineage, "
            f"counters) can't be restored. Restore that file from a backup, or delete it "
            f"to resume from the seed only (accepted candidates are then dropped from the "
            f"pool), or start a new run without --resume.")
    try:
        raw = state_path.read_bytes()
    except OSError as e:
        raise _fail(f"can't be read ({e.strerror or e})") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _fail("is not UTF-8 text") from None
    try:
        st = json.loads(text)
    except ValueError as e:
        raise _fail(f"is not valid JSON ({e})") from None
    if not isinstance(st, dict):
        kind = {list: "array", str: "string", bool: "boolean", type(None): "null",
                int: "number", float: "number"}.get(type(st), type(st).__name__)
        raise _fail(f"holds a JSON {kind}, not the expected object")
    return st


def _reconstruct_gepa(run_dir: RunDir, seed_val: SplitResult):
    """Rebuild (pool, lineage, accepts, merges_done, comp_cursor, step_offset).

    Seeds the pool from ``seed`` and re-adds every accepted candidate recorded in
    ``gepa_state.json``, reconstructing each one's val ``SplitResult`` from its
    persisted rollouts (no re-eval). A candidate whose snapshot is missing (a torn
    accept) is skipped so the frontier stays consistent. No ``gepa_state.json`` (an
    older run, or a crash before the first checkpoint) → seed-only pool, i.e. exactly
    today's fresh behavior. An unreadable or invalid one stops with ``GepaStateError``.
    """
    seed_dir = run_dir.candidate_dir("seed")
    pool: list[dict] = [_entry("seed", seed_dir, seed_val, parent=None)]
    lineage: dict[str, str | None] = {"seed": None}
    state_path = run_dir.root / "gepa_state.json"
    if not state_path.exists():
        return pool, lineage, 0, 0, 0, 0
    st = _read_gepa_state(state_path)
    for cid, parent in (st.get("lineage") or {}).items():
        if cid == "seed":
            continue
        cdir = run_dir.candidate_dir(cid)
        if not cdir.exists():
            continue
        pool.append(_entry(cid, cdir, split_result_from_rollouts(run_dir, cid, "val"), parent=parent))
        lineage[cid] = parent
    return (pool, lineage, int(st.get("accepts") or 0), int(st.get("merges_done") or 0),
            int(st.get("comp_cursor") or 0), int(st.get("steps") or 0))


# ---- the GEPA loop ---------------------------------------------------------

def gepa_loop(
    adapter,
    *,
    run_dir: RunDir,
    optimizer: OptimizerFn,
    seed_val: SplitResult,
    max_metric_calls: int = 0,
    max_iterations: int = 50,
    minibatch_size: int = 4,
    n_trials: int = 1,
    component_selector: str = "round_robin",
    selection_strategy: str = "pareto_per_instance",
    max_merges: int = 2,
    merge_cadence: int = 3,
    gate_kwargs: dict | None = None,
    no_regression: bool = False,
    seed: int = 0,
    store=None,
    resume: bool = False,
    protected_patterns=None,
    ctx: OptimizerContext | None = None,
) -> dict:
    """Run GEPA's sample-efficient reflective Pareto loop.

    Parameters
    ----------
    seed_val : the baseline candidate's full val ``SplitResult`` (it is already
        eval'd on val; the loop seeds the pool/frontier from it without re-scoring).
    max_metric_calls : PRIMARY budget — total rollouts (minibatch + full-val).
        ``0`` means unlimited (then ``max_iterations`` bounds the run).
    max_iterations : SECONDARY cap on propose→gate iterations.
    minibatch_size : train ids sampled per iteration for the cheap local gate.
    component_selector : ``round_robin`` (one component/iteration) or ``all``.
    selection_strategy : frontier parent picker (default ``pareto_per_instance``,
        frequency-weighted as GEPA prescribes).
    max_merges / merge_cadence : system-aware merge budget + how often to attempt
        a merge (every Nth accept).

    Returns a result dict in the same shape as ``hill_climb_loop`` /
    ``hill_climb_loop`` (plus GEPA-specific fields). The run's ``best_id`` is set to the
    highest-val pool member; the test split is never touched.
    """
    gate_kwargs = dict(gate_kwargs or {})
    if gate_kwargs.get("gate_footprint") is True:
        # Refuse up front (before any paid minibatch): this gate never masks, so an explicit
        # "footprint on" would silently measure a different statistic than the spec asked for.
        raise ValueError("gate_footprint: true is not supported by gepa (its val gate never masks "
                         "the delta vector); use false/unset, or hill-climb/skillopt")
    ctx = ctx or OptimizerContext()   # the SAME read-context assembly as its siblings
    rejected, history, store = _init_memory_store(run_dir, store)
    cache = EvalCache(run_dir.root / "eval_cache.json")
    rng = random.Random(seed)
    run_dir.log_event("gepa_start", seed=seed, minibatch_size=minibatch_size,
                      max_metric_calls=max_metric_calls, max_iterations=max_iterations,
                      component_selector=component_selector,
                      selection_strategy=selection_strategy)

    # Fresh vs resume: on resume rebuild the pool/lineage/counters from the run dir so
    # the Pareto search continues where it stopped; otherwise seed-only (a fresh run).
    if resume:
        pool, lineage, accepts, merges_done, comp_cursor, step_offset = _reconstruct_gepa(
            run_dir, seed_val)
        run_dir.log_event("gepa_resume", pool=len(pool), accepts=accepts,
                          merges_done=merges_done, step_offset=step_offset)
    else:
        seed_dir = run_dir.candidate_dir("seed")
        pool = [_entry("seed", seed_dir, seed_val, parent=None)]
        lineage = {"seed": None}
        accepts = merges_done = comp_cursor = step_offset = 0
    train_ids = list(run_dir.read_splits().train) or list(run_dir.read_splits().val)

    steps: list[dict] = []

    def _budget_left() -> tuple[bool, str]:
        exhausted, why = run_dir.budget_exhausted()
        if exhausted:
            return False, why
        if max_metric_calls and run_dir.spent.metric_calls >= max_metric_calls:
            return False, f"max_metric_calls reached ({run_dir.spent.metric_calls}/{max_metric_calls})"
        if max_iterations and step_offset + len(steps) >= max_iterations:
            return False, f"max_iterations reached ({step_offset + len(steps)}/{max_iterations})"
        return True, ""

    def _save() -> None:
        _persist_gepa_state(run_dir, lineage=lineage, accepts=accepts,
                            merges_done=merges_done, comp_cursor=comp_cursor,
                            n_steps=step_offset + len(steps))

    while True:
        ok, why = _budget_left()
        if not ok:
            break

        # Global step index across resumes: names candidates/tags/commits so a resumed
        # run never collides with the ids already on disk (step_offset = prior steps).
        n = step_offset + len(steps)

        # 2. select a parent from the per-instance frontier (frequency-weighted).
        sel_seed = rng.randrange(2 ** 31)
        ranked, _ = selection.pick(pool, selection_strategy, seed=sel_seed)
        parent = ranked[0]
        run_dir.log_event("gepa_select", parent=parent["id"], strategy=selection_strategy,
                          sel_seed=sel_seed, pool=len(pool))
        parent_dir = Path(parent["dir"])

        # 3. sample a minibatch of TRAIN ids.
        mb = _sample_minibatch(train_ids, minibatch_size, rng)
        if not mb:
            run_dir.log_event("gepa_stop", reason="no train ids for minibatch")
            why = why or "no train ids for minibatch"
            break

        # 4. eval parent on the minibatch (cheap, cached, traced).
        parent_mb = _eval_minibatch(adapter, parent_dir, mb, run_dir=run_dir,
                                    cache=cache, tag=f"mb_p_{n:04d}", seed=seed)

        # 5. build the reflective dataset + component focus, then optimize a child.
        cid = f"gepa_{n + 1:04d}"
        workdir = run_dir.root / "work" / cid
        if workdir.exists():
            shutil.rmtree(workdir)
        workdir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(parent_dir, workdir)

        comps = _components(workdir)
        if component_selector == "round_robin" and comps:
            focus = [comps[comp_cursor % len(comps)]]
            comp_cursor += 1
        else:
            focus = None  # 'all'
        # The shared optimizer read-context (capability skill(s) natively + under
        # ./guidance/, the diagnose method, sources, the optimizer features ref). The
        # trajectories are tagged with THIS parent's minibatch eval — gepa's parent is a
        # frontier member, not the run's best, so the untruncated traces behind
        # REFLECTION.md are the ones to hand over.
        ctx.inject(adapter, run_dir, workdir, split="train", tag=f"mb_p_{n:04d}", parent_dir=parent_dir)
        budget = feedback_digest.Budget()      # ONE feedback budget: reflection + failure index
        refl_summary = _write_reflection(workdir, parent_mb, run_dir=run_dir, optimizer=optimizer,
                                         budget=budget)
        focus_label = _write_focus(workdir, comps, focus)
        instructions = ctx.instructions(
            parent_mb, mb, f"GEPA minibatch of {len(mb)} train tasks, component focus "
                           f"{focus_label}",
            algorithm="gepa", parent_dir=parent_dir,
            extra=_instructions(refl_summary, focus_label, mb), run_dir=run_dir,
            optimizer=optimizer, feedback_budget=budget)
        instructions = ctx.augment_instructions(instructions, workdir, run_dir)
        # The ./feedback_full/ files the prompt links to: written BEFORE the seal below, so
        # the framework's own files never read as tampering.
        feedback_digest.provide_linked(instructions, workdir, run_dir)

        # Seal the eval surface for this child. GEPA runs the optimizer itself rather
        # than via ``harness.run_step``, so it needs the same two calls. None = off.
        manifest = (integrity.snapshot(workdir, protected_patterns)
                    if protected_patterns else None)
        if manifest is not None:
            integrity.set_readonly(workdir, manifest)

        opt_error = None
        opt_cost_usd, opt_tokens = 0.0, 0
        _t0 = time.time()
        try:
            opt_report = optimizer(workdir, instructions)
            if isinstance(opt_report, dict):
                opt_cost_usd = float(opt_report.get("cost_usd") or 0.0)
                opt_tokens = int(opt_report.get("tokens") or 0)
                _note_unpriced_optimizer(run_dir, cid, opt_report)
        except Exception as e:  # noqa: BLE001
            opt_error = str(e)
            run_dir.log_event("optimizer_error", candidate=cid, error=opt_error[:500])
        run_dir.update_spent(optimizer_seconds=time.time() - _t0, optimizer_usd=opt_cost_usd,
                             optimizer_tokens=opt_tokens)
        # An edit made before the call failed is kept and goes on to the normal checks.
        no_edit = bool(opt_error) and hash_candidate_dir(workdir) == hash_candidate_dir(parent_dir)
        note_optimizer_outcome(run_dir, cid, opt_error if no_edit else None)

        if no_edit:
            # The child is just the parent: indecisive, and no rollouts are spent on it.
            _reason = "indecisive (evaluation error): the optimizer call raised: " + opt_error
            record_iteration(run_dir, workdir, cid, parent_id=parent["id"],
                             accepted=False, reason=_reason, indecisive=True,
                             memory_skill=ctx.memory_skill, count_iteration=False)
            run_dir.log_event("step_indecisive", candidate=cid, reason=_reason)
            steps.append({"candidate_id": cid, "parent_id": parent["id"], "minibatch": mb,
                          "accepted": False, "candidate_val": None, "optimizer_error": opt_error,
                          "focus": focus_label, "workdir": str(workdir)})
            run_dir.record_spend_warnings()
            _save()
            continue

        # Verify BEFORE the child minibatch eval — the first rollout spend of this
        # iteration. A tampered child is INDECISIVE: no reward is recorded (not even
        # the minibatch one), it never enters the pool or the rejected memory, and
        # ``accepted=None`` leaves the stall counter untouched.
        if manifest is not None:
            report = integrity.verify(manifest, workdir)
            if not report.ok:
                run_dir.log_event("tamper_detected", candidate=cid, parent=parent["id"],
                                  report=report.to_dict(), reason=report.reason)
                _reason = "indecisive (integrity): " + report.reason
                record_iteration(run_dir, workdir, cid, parent_id=parent["id"],
                                 accepted=False, reason=_reason, indecisive=True,
                                 memory_skill=ctx.memory_skill)
                run_dir.log_event("step_indecisive", candidate=cid, reason=_reason)
                steps.append({"candidate_id": cid, "parent_id": parent["id"], "minibatch": mb,
                              "accepted": False, "candidate_val": None,
                              "tamper": report.to_dict(), "optimizer_error": opt_error,
                              "focus": focus_label, "workdir": str(workdir)})
                run_dir.record_spend_warnings()
                _save()
                continue

        # A change to a file only an UNSELECTED capability owns is logged, never undone (the
        # same record ``harness.run_step`` keeps): the child is measured as produced.
        from . import capability_scope
        capability_scope.log_violations(run_dir, cid, ctx.capabilities, parent_dir, workdir)

        # The helper gate (cap_evolve.helper_gate), before the child's first rollout: refused helper scripts are
        # INDECISIVE like a tampered child (no reward, never in the pool), with the reason in the event log.
        from . import helper_gate
        refusal = helper_gate.check_candidate(run_dir, workdir, parent_dir=parent_dir, parent_id=parent["id"],
                                              project=ctx.project_dir)
        if refusal is not None:
            run_dir.log_event("helper_gate_refused", candidate=cid, parent=parent["id"],
                              report=refusal.to_dict(), reason=refusal.reason)
            _reason = "indecisive (helper_gate): " + refusal.reason
            record_iteration(run_dir, workdir, cid, parent_id=parent["id"],
                             accepted=False, reason=_reason, indecisive=True,
                             memory_skill=ctx.memory_skill)
            run_dir.log_event("step_indecisive", candidate=cid, reason=_reason)
            steps.append({"candidate_id": cid, "parent_id": parent["id"], "minibatch": mb,
                          "accepted": False, "candidate_val": None,
                          "helper_gate": refusal.to_dict(), "optimizer_error": opt_error,
                          "focus": focus_label, "workdir": str(workdir)})
            run_dir.record_spend_warnings()
            _save()
            continue

        # 6. eval child on the SAME minibatch; cheap LOCAL gate sum(child)>sum(parent).
        child_mb = _eval_minibatch(adapter, workdir, mb, run_dir=run_dir,
                                   cache=cache, tag=f"mb_c_{n:04d}", seed=seed)
        local_pass = _sum_reward(child_mb) > _sum_reward(parent_mb)
        run_dir.log_event("gepa_local_gate", candidate=cid, parent=parent["id"],
                          child_sum=_sum_reward(child_mb), parent_sum=_sum_reward(parent_mb),
                          passed=local_pass)

        step: dict = {
            "candidate_id": cid, "parent_id": parent["id"], "minibatch": mb,
            "parent_mb": parent_mb.reward, "child_mb": child_mb.reward,
            "local_gate": local_pass, "accepted": False, "optimizer_error": opt_error,
            "focus": focus_label, "workdir": str(workdir),
        }

        if not local_pass:
            # Cheap rejection — no full-val spend, so ``val`` stays None: the minibatch
            # reward is NOT a val number and must never be written into that field.
            record_iteration(run_dir, workdir, cid, parent_id=parent["id"], accepted=False,
                             reason="local minibatch gate: sum(child) <= sum(parent)",
                             parent_val=parent["result"].reward, focus=focus_label,
                             memory_skill=ctx.memory_skill,
                             mb_child=child_mb.reward, mb_parent=parent_mb.reward)
            rejected.add(cid, f"candidate {cid} (mb {child_mb.reward:.3f} vs parent "
                              f"{parent_mb.reward:.3f})",
                         "local minibatch gate: sum(child) <= sum(parent)", child_mb.reward)
            if store is not None:
                store.commit(f"iter {n+1}: reject(local) {cid}", accepted=False)
            steps.append(step)
            run_dir.record_spend_warnings()
            _save()
            continue

        # 7. local gate PASSED → pay for full val + the honest significance gate.
        parent_result: SplitResult = parent["result"]
        decision_dict, accepted, cand_val = _full_val_gate(
            adapter, run_dir=run_dir, workdir=workdir, parent_result=parent_result,
            cid=cid, n_trials=n_trials, gate_kwargs=gate_kwargs,
            no_regression=no_regression, parent_id=parent["id"],
            memory_skill=ctx.memory_skill,
        )
        step["decision"] = decision_dict
        step["candidate_val"] = cand_val.to_dict()
        step["accepted"] = accepted
        # NB: the iteration was charged inside ``_full_val_gate`` (record_iteration).

        summary = (f"candidate {cid} (val {cand_val.reward:.3f}, "
                   f"Δ {cand_val.reward - parent_result.reward:+.3f})")
        if accepted:
            run_dir.snapshot(cid, workdir, ignore=_SNAPSHOT_IGNORE)
            child_dir = run_dir.candidate_dir(cid)
            pool.append(_entry(cid, child_dir, cand_val, parent=parent["id"]))
            lineage[cid] = parent["id"]
            history.add(cid, summary, cand_val.reward)
            accepts += 1
            if store is not None:
                store.commit(f"iter {n+1}: ACCEPT {summary}", tag="best", accepted=True)
        else:
            rejected.add(cid, summary, decision_dict.get("reason", "val gate"), cand_val.reward)
            if store is not None:
                store.commit(f"iter {n+1}: reject(val) {summary}", accepted=False)
        steps.append(step)
        run_dir.record_spend_warnings()

        # 10. system-aware merge (gated by cadence + budget).
        if (accepted and merges_done < max_merges and accepts % max(1, merge_cadence) == 0):
            merge_step = _try_merge(
                adapter, run_dir=run_dir, pool=pool, lineage=lineage, cache=cache,
                mb_size=minibatch_size, rng=rng, n_trials=n_trials,
                gate_kwargs=gate_kwargs, no_regression=no_regression,
                store=store, history=history, rejected=rejected, train_ids=train_ids,
                idx=step_offset + len(steps), seed=seed, ctx=ctx,
            )
            if merge_step is not None:
                steps.append(merge_step)
                merges_done += 1
                if merge_step.get("accepted"):
                    accepts += 1
        _save()

    _save()
    best = max(pool, key=lambda c: c["val"])
    run_dir.set_best(best["id"])
    _, why2 = run_dir.budget_exhausted()
    return {
        "algorithm": "gepa",
        "best_id": best["id"],
        "best_val": best["val"],
        "frontier_size": len(selection.pareto_frontier(pool)),
        "pool_size": len(pool),
        "iterations": step_offset + len(steps),
        "accepts": accepts,
        "merges": merges_done,
        "metric_calls": run_dir.spent.metric_calls,
        "stop_reason": why or why2 or "max_iterations",
        "steps": steps,
    }


def _sample_minibatch(train_ids: list[str], size: int, rng: random.Random) -> list[str]:
    if not train_ids:
        return []
    k = min(max(1, size), len(train_ids))
    return rng.sample(train_ids, k)


def _full_val_gate(
    adapter, *, run_dir: RunDir, workdir: Path, parent_result: SplitResult,
    cid: str, n_trials: int, gate_kwargs: dict, no_regression: bool,
    parent_id: str | None = None, memory_skill: str | None = None,
) -> tuple[dict, bool, SplitResult]:
    """Full-val eval + the honest significance gate (the same path ``run_step``
    uses, replicated WITHOUT bypassing gate/seal).

    We don't call ``run_step`` because it re-runs the optimizer and re-copies the
    parent; here the child already exists in ``workdir`` (the optimizer ran in the
    minibatch stage). So we eval the existing child on full val and apply the
    identical paired/significance gate + optional no-regression dual gate.
    """
    gk = dict(gate_kwargs or {})
    sw = pop_paper_switches(gk)   # gate_footprint=false is a no-op here: this gate never masks
    planned = planned_val_ids(run_dir)
    cand_val = evaluate_candidate(adapter, workdir, run_dir=run_dir, split="val",
                                  n_trials=n_trials, tag=cid,
                                  errored_policy=sw["errored_trial_policy"])
    paired = _paired_deltas(parent_result, cand_val)
    if "mode" not in gk and paired is not None:
        gk["mode"] = "paired"
    # The composition behind the mean — which val tasks this child broke and which it fixed.
    # Wired here and not only in ``run_step`` because this is a SECOND gate call site: without
    # it a caller's ``gate_max_broke`` would reach ``decide`` with an empty ``broke`` list and
    # silently never fire, which is worse than the knob not existing.
    mv = movement(parent_result.per_task, cand_val.per_task)
    decision = gate_mod.decide(
        parent_result.reward, cand_val.reward, split="val",
        candidate_stderr=cand_val.stderr, current_stderr=parent_result.stderr,
        paired_deltas=paired,
        coverage=(joint_coverage(parent_result, cand_val, planned) if sw["coverage"] == "joint"
                  else cand_val.coverage), run_dir=run_dir,
        broke=mv["broke"], fixed=mv["fixed"], **gk,
    )
    accepted = decision.accept
    if accepted and no_regression:
        # Compare only tasks BOTH sides actually measured: an unscored candidate
        # task is missing data, and reading its 0.0 as "broke a task the parent
        # passed" would let one image-pull failure veto a genuinely better edit.
        # The drop must also clear 2*SE of its own per-task measurement
        # (``harness.move_is_resolved``): this veto REJECTS a gate-passing candidate, so a
        # single flipped rollout out of ten must not be able to do it.
        pr = {pt["task_id"]: pt for pt in parent_result.per_task if has_valid_trials(pt)}
        cr = {pt["task_id"]: pt for pt in cand_val.per_task if has_valid_trials(pt)}
        regressions = sorted(
            t for t, pt in pr.items()
            if t in cr
            and (cr[t].get("reward", 0.0) or 0.0) < (pt.get("reward", 0.0) or 0.0)
            and move_is_resolved(pt.get("reward", 0.0) or 0.0,
                                 cr[t].get("reward", 0.0) or 0.0,
                                 pt.get("stderr") or 0.0, cr[t].get("stderr") or 0.0))
        if regressions:
            accepted = False
            decision.reason += f"; REJECTED by no-regression gate (broke {regressions})"
    # The iteration record + journal reconcile, through the ONE shared step (#216/#224).
    # Both callers (the main loop and ``_try_merge``) end their iteration here, so
    # neither charges the budget itself.
    # Only when both sides shared a measured task, so ``broke: []`` cannot be read as
    # "broke nothing" on a step where there was nothing to compare (see ``movement``).
    _mv_extra = ({"broke": mv["broke"], "fixed": mv["fixed"],
                  "regressed": mv["regressed"], "improved": mv["improved"],
                  "n_broke": len(mv["broke"]), "n_fixed": len(mv["fixed"]),
                  "n_regressed": len(mv["regressed"]), "n_improved": len(mv["improved"])}
                 if mv["n_shared"] else {})
    # Same statistics hill-climb logs (masked == full here: gepa never masks).
    _mv_extra.update(gate_statistics(parent_result, cand_val, None, planned=planned))
    record_iteration(run_dir, workdir, cid, parent_id=parent_id, accepted=accepted,
                     reason=decision.reason, val=cand_val.reward,
                     parent_val=parent_result.reward, memory_skill=memory_skill,
                     runner_seconds=round(cand_val.seconds, 2),
                     cost_usd=cand_val.cost_usd, tokens=cand_val.tokens, **_mv_extra)
    return decision.to_dict(), accepted, cand_val


def _try_merge(
    adapter, *, run_dir: RunDir, pool: list[dict], lineage: dict[str, str | None],
    cache: EvalCache, mb_size: int, rng: random.Random, n_trials: int,
    gate_kwargs: dict, no_regression: bool, store, history, rejected,
    train_ids: list[str], idx: int, seed: int, ctx: "OptimizerContext | None" = None,
) -> dict | None:
    """Find a complementary frontier pair, build a component-wise merge, minibatch-
    gate it (>= max(parents) on the minibatch), then full-val + standard gate.

    Returns a step dict (or ``None`` if no eligible pair / nothing to recombine).
    """
    frontier = selection.pareto_frontier(pool)
    if len(frontier) < 2:
        return None
    pair = _find_merge_pair(frontier, lineage, pool=pool)
    if pair is None:
        return None
    a, b, anc = pair
    by_id = {c["id"]: c for c in pool}
    anc_dir = Path(by_id[anc]["dir"]) if anc in by_id else run_dir.candidate_dir(anc)
    mid = f"merge_{idx + 1:04d}"
    workdir = run_dir.root / "work" / mid
    report = _build_merge(anc_dir, Path(a["dir"]), Path(b["dir"]), workdir)
    if not report.get("recombined"):
        # Monolithic / single-side change — nothing independent to merge. Skip.
        run_dir.log_event("gepa_merge_skip", a=a["id"], b=b["id"], ancestor=anc,
                          reason="no independent components to recombine")
        shutil.rmtree(workdir, ignore_errors=True)
        return None

    # The helper gate (cap_evolve.helper_gate), before the merge's first rollout. Each parent passed it, but the
    # merge is a new tree: it is checked against the shared ancestor, so every change either side made is checked
    # together (two helpers may now import each other). Refused like a merge that fails its local gate.
    from . import helper_gate
    refusal = helper_gate.check_candidate(run_dir, workdir, parent_dir=anc_dir, parent_id=anc,
                                          project=(ctx.project_dir if ctx else None))
    if refusal is not None:
        run_dir.log_event("helper_gate_refused", candidate=mid, parent=anc, merge_of=[a["id"], b["id"]],
                          report=refusal.to_dict(), reason=refusal.reason)
        rejected.add(mid, f"merge {a['id']}+{b['id']}", refusal.reason)
        if store is not None:
            store.commit(f"merge {mid}: reject(helper_gate)", accepted=False)
        shutil.rmtree(workdir, ignore_errors=True)
        return {"candidate_id": mid, "merge_of": [a["id"], b["id"]], "ancestor": anc,
                "origin": report["origin"], "local_gate": False, "accepted": False,
                "candidate_val": None, "helper_gate": refusal.to_dict()}

    mb = _sample_minibatch(train_ids, mb_size, rng)
    merged_mb = _eval_minibatch(adapter, workdir, mb, run_dir=run_dir, cache=cache,
                                tag=f"mb_merge_{idx:04d}", seed=seed)
    a_mb = _eval_minibatch(adapter, Path(a["dir"]), mb, run_dir=run_dir, cache=cache,
                           tag=f"mb_ma_{idx:04d}", seed=seed)
    b_mb = _eval_minibatch(adapter, Path(b["dir"]), mb, run_dir=run_dir, cache=cache,
                           tag=f"mb_mb_{idx:04d}", seed=seed)
    local_ok = _sum_reward(merged_mb) >= max(_sum_reward(a_mb), _sum_reward(b_mb))
    run_dir.log_event("gepa_merge_local", candidate=mid, a=a["id"], b=b["id"],
                      ancestor=anc, merged_sum=_sum_reward(merged_mb),
                      a_sum=_sum_reward(a_mb), b_sum=_sum_reward(b_mb), passed=local_ok)
    step = {"candidate_id": mid, "merge_of": [a["id"], b["id"]], "ancestor": anc,
            "origin": report["origin"], "local_gate": local_ok, "accepted": False}
    if not local_ok:
        rejected.add(mid, f"merge {a['id']}+{b['id']}", "merge local gate: < max(parents)")
        if store is not None:
            store.commit(f"merge {mid}: reject(local)", accepted=False)
        shutil.rmtree(workdir, ignore_errors=True)
        return step

    # Compare the merge against the BETTER parent on full val (the honest gate).
    base_parent = a if a["val"] >= b["val"] else b
    decision_dict, accepted, cand_val = _full_val_gate(
        adapter, run_dir=run_dir, workdir=workdir, parent_result=base_parent["result"],
        cid=mid, n_trials=n_trials, gate_kwargs=gate_kwargs, no_regression=no_regression,
        parent_id=base_parent["id"], memory_skill=(ctx.memory_skill if ctx else None),
    )
    step["decision"] = decision_dict
    step["candidate_val"] = cand_val.to_dict()
    step["accepted"] = accepted
    # NB: the iteration was charged inside ``_full_val_gate`` (record_iteration).
    summary = f"merge {mid} of {a['id']}+{b['id']} (val {cand_val.reward:.3f})"
    if accepted:
        run_dir.snapshot(mid, workdir, ignore=_SNAPSHOT_IGNORE)
        pool.append(_entry(mid, run_dir.candidate_dir(mid), cand_val, parent=base_parent["id"]))
        lineage[mid] = base_parent["id"]
        history.add(mid, summary, cand_val.reward)
        if store is not None:
            store.commit(f"merge {mid}: ACCEPT {summary}", tag="best", accepted=True)
    else:
        rejected.add(mid, summary, decision_dict.get("reason", "val gate"), cand_val.reward)
        if store is not None:
            store.commit(f"merge {mid}: reject(val)", accepted=False)
    return step
