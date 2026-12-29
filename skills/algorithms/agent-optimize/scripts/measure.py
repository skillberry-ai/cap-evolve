"""measure — the run's FINAL, honest seed-vs-best table across every real split.

A val number is the thing the gate optimized against, so quoting it as the result is
quoting the training signal. This script produces the one table that is allowed to be
called "the improvement": ``seed`` vs ``best`` on **val** (from the rollouts the gate
actually used), on **train** when the spec defines a train split worth reporting, and
on the **sealed test** split — scored exactly once, through the same ``harness.finalize``
the finalize phase calls, and refused on a second attempt.

For every split it prints mean, stderr, n (tasks scored / tasks in split), the paired
per-task delta vector's mean + SE + n, and the gate decision recomputed on that vector.

What it refuses to pretend:

  * **No-holdout specs.** If ``test`` overlaps ``train``/``val`` (as some benchmarks ship by
    default, where all three are the same ids), the test column is a FIT
    metric, not generalisation, and the payload says so in ``holdout`` — with the
    overlap counted, not hand-waved.
  * **Empty splits.** A split with no ids gets ``"status": "empty"`` and no numbers,
    rather than a 0.0 that reads like a measured failure.
  * **best == seed.** Nothing cleared the gate; the deltas are 0 by construction and
    ``no_accepted_change`` says so, instead of presenting a 0.000 improvement as a
    measurement of anything.

Train is measured only when it adds information: ``--train auto`` (the default) skips
it when the train ids equal the val ids (the numbers would be a copy) and skips it when
there are no train ids. ``--train on`` forces it; ``--train off`` never pays for it.
Train and val evals here are ordinary un-sealed evaluations; only test is sealed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import _bootstrap  # noqa: F401

from cap_evolve import RunDir, harness
from cap_evolve.check import load_adapter
from cap_evolve.gate import decide
from cap_evolve.loop import SplitResult
from cap_evolve.specfile import spec_for_run

import merge_rejects
import merge_search


def _num(sr: SplitResult | None) -> dict:
    if sr is None:
        return {"status": "not measured"}
    return {"reward": round(sr.reward, 6), "stderr": round(sr.stderr, 6),
            "n_scored": sr.n_scored, "n_tasks": sr.n_tasks,
            "coverage": round(sr.coverage, 4), "pass_k": sr.pass_k}


def _override_count(run_dir, final: dict | None = None) -> int:
    """How many times the test split was re-scored with the seal guard overridden (0 = never)."""
    n = len(run_dir.test_rescore_overrides())
    if not n and isinstance(final, dict):
        ov = final.get("test_rescore_override")
        if isinstance(ov, dict) and ov.get("used"):
            try:
                n = int(ov.get("count") or 1)
            except (TypeError, ValueError):
                n = 1
    return n


def _reuse_count(run_dir, final: dict | None = None) -> int:
    """How many other runs already scored this test split (0 = none / not recorded)."""
    for fin in (final, None):
        if fin is None:
            try:
                fin = json.loads((run_dir.root / "final.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return 0
        if isinstance(fin, dict) and fin.get("test_reuse_count"):
            try:
                return int(fin["test_reuse_count"])
            except (TypeError, ValueError):
                return 0
    return 0


def _reuse_status(n: int) -> str:
    return (f"WARNING: this test split was already scored by {n} other run(s), so this is "
            "not a first, clean held-out score")


def _rescore_status(n: int) -> str:
    return (f"WARNING: the test split was re-scored {n} time(s) (seal override), so this is "
            "not a single clean held-out score")


def _compare(seed: SplitResult | None, best: SplitResult | None, *, split: str,
             k_se: float, mode: str, planned=None) -> dict:
    """Paired delta + the gate decision on one split. Gate is only meaningful on val."""
    row = {"split": split, "seed": _num(seed), "best": _num(best)}
    if seed is None or best is None:
        return row
    deltas = harness._paired_deltas(seed, best)
    row["mean_delta_unpaired"] = round(best.reward - seed.reward, 6)
    if not deltas:
        row["paired"] = {"status": "no aligned per-task data (tasks unscored on one "
                                  "side are dropped — missing data, not a 0.0)"}
        return row
    n = len(deltas)
    mean_d = sum(deltas) / n
    se = 0.0
    if n >= 2:
        var = sum((d - mean_d) ** 2 for d in deltas) / (n - 1)
        se = (var / n) ** 0.5
    # `improved`/`regressed` count the RESOLVED movers (`_per_task_movement`, which applies
    # `harness.move_is_resolved`), not every task whose reward differs by more than 1e-9.
    # Counting the latter put two bars in one output: this block would report a task as
    # improved while `val_per_task_movement` right beside it called the same task unresolved.
    mv = _per_task_movement(seed, best)
    row["paired"] = {"n": n, "mean_delta": round(mean_d, 6), "se": round(se, 6),
                     "improved": len(mv["fixed"]), "regressed": len(mv["broke"]),
                     "unresolved": len(mv["unresolved"]),
                     "counts_reading": "improved/regressed count only tasks whose move cleared "
                                       "2*SE of its own per-task measurement; smaller movers "
                                       "are in `unresolved` and are not evidence either way"}
    if split == "val":
        # Issue #758 (D04): gate on the JOINT paired coverage against the frozen val split
        # (`planned`), not `best.coverage` (the candidate's own marginal n_scored/n_tasks) --
        # this report must never show "accept" where the real gate (`harness.run_step`) would
        # have read `indecisive`.
        jcov = harness.joint_coverage(seed, best, planned)
        row["n_dropped_pairs"] = harness.n_dropped_pairs(seed, best, planned)
        d = decide(seed.reward, best.reward, split="val", mode=mode, k_se=k_se,
                   candidate_stderr=best.stderr, current_stderr=seed.stderr,
                   paired_deltas=deltas, coverage=jcov)
        row["gate"] = d.to_dict()
    else:
        row["gate"] = {"note": f"no gate on {split}: acceptance is val-only "
                               "(gate.decide refuses any other split)"}
    return row


def _per_task_movement(seed: SplitResult, best: SplitResult) -> dict:
    """Which tasks the whole run measurably fixed or broke, seed -> best.

    `fixed`/`broke` require the move to clear 2*SE of its own per-task measurement
    (``harness.move_is_resolved`` — the ONE bar every broke/fixed claim in the framework
    uses). A smaller move goes to `unresolved`: it is not `unchanged` (the reward did move)
    and it is not evidence the run changed that task's behaviour. This is the sealed report a
    human reads, so a task listed here as fixed or broken had better be a claim the
    measurement supports — at 10 trials the old ``1e-9`` test promoted a single flipped
    rollout to a headline behavioural change.
    """
    from cap_evolve.loop import has_valid_trials
    s = {pt["task_id"]: pt for pt in (seed.per_task or []) if has_valid_trials(pt)}
    b = {pt["task_id"]: pt for pt in (best.per_task or []) if has_valid_trials(pt)}
    shared = sorted(set(s) & set(b))

    def _r(d, t):
        return d[t].get("reward", 0.0) or 0.0

    def _resolved(t):
        return harness.move_is_resolved(_r(s, t), _r(b, t),
                                        s[t].get("stderr") or 0.0, b[t].get("stderr") or 0.0)

    return {
        "fixed": [t for t in shared if _r(b, t) > _r(s, t) and _resolved(t)],
        "broke": [t for t in shared if _r(b, t) < _r(s, t) and _resolved(t)],
        "unresolved": [t for t in shared
                       if abs(_r(b, t) - _r(s, t)) > 1e-9 and not _resolved(t)],
        "unchanged": [t for t in shared if abs(_r(b, t) - _r(s, t)) <= 1e-9],
        "unpaired": sorted((set(s) | set(b)) - set(shared)),
    }


def _screen_ledger(run_dir: RunDir) -> dict:
    """Sum every recorded subset screen. MEASURED integers, no estimates.

    ``net_rollouts`` is what the ladder actually bought: ``+ (full_val − fired)`` for each
    kill, ``− fired`` for each promote. A negative total is an honest report that screening
    cost more than it saved on this run — which is what happens when nothing gets killed.
    """
    d = run_dir.root / "screens"
    rows = []
    for f in sorted(d.glob("*.json")):
        try:
            rows.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    kills = [r for r in rows if r.get("decision") == "kill"]
    return {
        "screens": len(rows),
        "kills": len(kills),
        "promotes": len(rows) - len(kills),
        "rollouts_fired_by_screens": sum(int(r["savings"]["fired"]) for r in rows),
        "rollouts_avoided_by_kills": sum(int(r["savings"]["avoided"]) for r in rows),
        "net_rollouts": sum(int(r["savings"]["net_rollouts"]) for r in rows),
        "screen_usd": round(sum(float(r["savings"].get("screen_cost_usd") or 0.0)
                                for r in rows), 6),
        "note": ("net_rollouts > 0 means the ladder paid for itself; <= 0 means every "
                 "candidate was promoted, so screening was pure overhead this run"),
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="measure")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--n-trials", type=int, default=0,
                   help="trials per eval; default = the spec's num_trials")
    p.add_argument("--k-se", type=float, default=None,
                   help="gate bar; default = the spec's gate_k_se")
    p.add_argument("--gate-mode", default=None,
                   help="gate mode; default = the spec's gate_mode (else paired)")
    p.add_argument("--train", default="auto", choices=["auto", "on", "off"])
    p.add_argument("--skip-test", action="store_true",
                   help="report train/val only; do NOT touch the seal (audit use)")
    p.add_argument("--workers", type=int, default=None)
    args = p.parse_args(argv)

    run_dir = RunDir.open(Path(args.run_dir))
    project = Path(args.project)

    # Compliance signal (SKILL.md: merge disjoint-cluster accepted candidates before any
    # end-of-run measurement) — see merge_search.check_merge_compliance's own docstring.
    # Never blocks; just makes an ignored requirement visible in events.jsonl/dashboard.
    merge_warning = merge_search.check_merge_compliance(run_dir)
    if merge_warning:
        run_dir.log_event("merge_compliance_warning", **merge_warning)

    # Same signal, one step earlier: 3+ REJECTED candidates whose own recorded evidence was
    # zero-regression and non-negative-delta, with disjoint targets, never tried together —
    # see merge_rejects.check_rejects_compliance's own docstring.
    rejects_warning = merge_rejects.check_rejects_compliance(run_dir)
    if rejects_warning:
        run_dir.log_event("merge_rejects_compliance_warning", **rejects_warning)

    spec = spec_for_run(run_dir, project)
    n_trials = args.n_trials or int(spec.get("num_trials") or 1)
    k_se = args.k_se if args.k_se is not None else float(spec.get("gate_k_se") or 0.2)
    mode = args.gate_mode or str(spec.get("gate_mode") or "paired")

    splits = run_dir.read_splits()
    best_id = run_dir.best_id or "seed"
    tr, va, te = set(splits.train), set(splits.val), set(splits.test)
    holdout = {
        "n_train": len(tr), "n_val": len(va), "n_test": len(te),
        "test_overlaps_train": len(te & tr), "test_overlaps_val": len(te & va),
        "val_overlaps_train": len(va & tr),
    }
    held_out = bool(te) and not (te & tr) and not (te & va)
    holdout["test_is_held_out"] = held_out
    holdout["verdict"] = (
        "TEST IS HELD OUT: the test column measures generalisation."
        if held_out else
        ("NO TEST SPLIT: there is no held-out number in this run at all."
         if not te else
         "NOT HELD OUT: test overlaps train/val, so the test column is a FIT metric, "
         "not generalisation. Do not report it as a held-out result.")
    )

    rows: list = []
    override_n = 0
    reuse_n = 0

    # ---- val: free, straight off the rollouts the gate used ------------------
    if not va:
        rows.append({"split": "val", "status": "empty — no val ids in the frozen split"})
        seed_val = best_val = None
    else:
        seed_val = harness.split_result_from_rollouts(run_dir, "seed", "val")
        best_val = harness.split_result_from_rollouts(run_dir, best_id, "val")
        rows.append(_compare(seed_val, best_val, split="val", k_se=k_se, mode=mode, planned=va))

    # ---- train: only when it adds information -------------------------------
    do_train = args.train == "on" or (args.train == "auto" and tr and tr != va)
    if not tr:
        rows.append({"split": "train", "status": "empty — no train ids in the frozen split"})
    elif not do_train:
        rows.append({"split": "train",
                     "status": ("skipped: train ids are identical to val, so the numbers "
                                "would be a copy of the val row (pass --train on to "
                                "measure anyway)" if tr == va else
                                "skipped by --train off")})
    else:
        adapter = load_adapter(project)

        def _train(cid: str, tag: str):
            """Train result for candidate ``cid``, REUSING its rollouts when complete.

            A candidate dir is an immutable snapshot, so rollouts already persisted under
            its own tag are measurements of exactly this capability — re-running them buys
            nothing and costs a full train split. (The agent-mode loop pays one
            ``evaluate --split train`` for the seed to get a diagnosis signal, so this
            reuse is the common case, not a corner case.)
            """
            have = harness.split_result_from_rollouts(run_dir, cid, "train")
            if have.per_task and have.n_scored >= len(tr):
                have.reused_rollouts = True  # type: ignore[attr-defined]
                return have, True
            return harness.evaluate_candidate(adapter, run_dir.candidate_dir(cid),
                                              run_dir=run_dir, split="train",
                                              n_trials=n_trials, tag=tag,
                                              workers=args.workers), False

        # Tags match the ones `evaluate_candidate`/`harness.finalize` use elsewhere
        # ("seed" and the candidate's own id) — not a "MEASURE_*" alias — so this eval
        # and `finalize`'s own train+val bookend (below, via measure.py's test section)
        # see the SAME rollouts on disk and never pay for the same measurement twice.
        s, s_reused = _train("seed", "seed")
        if best_id == "seed":
            b, b_reused = s, s_reused
        else:
            b, b_reused = _train(best_id, best_id)
        row = _compare(s, b, split="train", k_se=k_se, mode=mode)
        row["rollouts_reused"] = {"seed": s_reused, "best": b_reused}
        rows.append(row)

    # ---- test: the sealed split, exactly once -------------------------------
    final_path = run_dir.root / "final.json"
    if not te:
        rows.append({"split": "test", "status": "empty — no test ids; this run has no "
                                                "held-out number"})
    elif args.skip_test:
        rows.append({"split": "test", "status": "skipped by --skip-test (seal untouched)"})
    elif splits.test_used and final_path.is_file():
        fin = json.loads(final_path.read_text(encoding="utf-8"))
        override_n = _override_count(run_dir, fin)
        reuse_n = _reuse_count(run_dir, fin)
        _st = (_rescore_status(override_n) if override_n else "")
        if reuse_n:
            _st = (_st + "; " if _st else "") + _reuse_status(reuse_n)
        rows.append({"split": "test",
                     "status": (_st + " — reporting final.json"
                                if _st else "already sealed — reporting final.json"),
                     "seed": _num(SplitResult.from_dict(fin["test_baseline"])),
                     "best": _num(SplitResult.from_dict(fin["test"])),
                     "test_delta": fin.get("test_delta"),
                     "paired": (_compare(SplitResult.from_dict(fin["test_baseline"]),
                                         SplitResult.from_dict(fin["test"]),
                                         split="test", k_se=k_se, mode=mode)
                                .get("paired"))})
    else:
        adapter = load_adapter(project)
        fin = harness.finalize(adapter, run_dir=run_dir,
                               best_dir=run_dir.candidate_dir(best_id),
                               n_trials=n_trials,
                               baseline_dir=run_dir.candidate_dir("seed"), spec=spec)
        row = _compare(SplitResult.from_dict(fin["test_baseline"]),
                       SplitResult.from_dict(fin["test"]),
                       split="test", k_se=k_se, mode=mode)
        row["test_delta"] = fin.get("test_delta")
        override_n = _override_count(run_dir, fin)
        reuse_n = _reuse_count(run_dir)
        _st = _rescore_status(override_n) if override_n else ""
        if reuse_n:
            _st = (_st + "; " if _st else "") + _reuse_status(reuse_n)
        row["status"] = _st or "sealed now (once)"
        rows.append(row)

    payload = {
        "run_dir": str(run_dir.root),
        "seed_id": "seed",
        "best_id": best_id,
        "no_accepted_change": best_id == "seed",
        "n_trials": n_trials,
        "gate": {"mode": mode, "k_se": k_se},
        "holdout": holdout,
        "splits": rows,
        "val_per_task_movement": (_per_task_movement(seed_val, best_val)
                                  if seed_val and best_val else None),
        "spent": run_dir.spent.to_dict(),
        "screen_ledger": _screen_ledger(run_dir),
    }
    if reuse_n:
        payload["test_reuse_count"] = reuse_n
    if override_n:
        payload["test_rescore_override"] = {"used": True, "count": override_n}
    if best_id == "seed":
        payload["warning"] = ("best_id == 'seed': nothing cleared the val gate, so every "
                              "delta below is 0 by construction. Report this as a null "
                              "result with a diagnosed cause, not as a 0.000 improvement.")
    (run_dir.root / "measure.json").write_text(json.dumps(payload, indent=2),
                                               encoding="utf-8")
    # the static export copies dashboard.html; a failure must not fail measure (or the seal)
    from cap_evolve import dashboard
    dashboard.write_dashboard_safe(run_dir)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
