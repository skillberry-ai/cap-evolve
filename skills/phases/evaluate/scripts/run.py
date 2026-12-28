"""evaluate — score a candidate on a split with multi-trial honesty + pass^k.

Thin wrapper over the shared harness so any host can evaluate by parsing the JSON
on stdout. Never scores the test split (that is finalize's sealed job).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import _bootstrap  # noqa: F401

from cap_evolve import RunDir, harness
from cap_evolve.check import load_adapter


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="evaluate")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--candidate", required=True, help="candidate id or dir to evaluate")
    p.add_argument("--split", default="val", choices=["train", "val"])
    p.add_argument("--n-trials", type=int, default=1)
    p.add_argument("--ks", default=None,
                   help="comma-separated k values for pass^k/pass@k "
                        "(default: 1..n-trials, so the k you paid for is reported)")
    p.add_argument("--ids", default=None,
                   help="comma-separated task ids to restrict this eval to (default: the "
                        "whole split). For agent-optimize: evaluate on train freely, on any "
                        "subset you chose yourself — by your own trajectory-similarity "
                        "clustering, or any other method — cap_evolve.harness.evaluate_candidate "
                        "already supports it. Use a tag unique to this subset eval (a fresh "
                        "candidate dir name), never one a full-split eval also writes to. NEVER "
                        "pass this for the full-val accept gate: a subset result's coverage "
                        "looks like 1.0 to gate_check.py, exactly the case its coverage guard "
                        "cannot see through.")
    p.add_argument("--trial-offset", type=int, default=0,
                   help="first trial index to write (default 0). A top-up of an existing tag "
                        "passes the trials it already has, so new rollouts add t<offset>.. with "
                        "fresh seeds instead of replacing t0..")
    p.add_argument("--fixed-seeds", action="store_true",
                   help="seed trial k exactly base_seed + --trial-offset + k, ignoring the ledger's next "
                        "free index (paired comparisons give every arm the same offset)")
    p.add_argument("--topup-to", type=int, default=0,
                   help="evidence-ledger top-up: run only the tasks whose pooled trials for this "
                        "candidate's bytes are below N, for just the missing trials (ids and "
                        "--n-trials are derived; nothing runs when the ledger already has N)")
    args = p.parse_args(argv)
    ids = [i.strip() for i in args.ids.split(",") if i.strip()] if args.ids else None
    offset = args.trial_offset

    # ks defaults to every k the trials can support. The harness default is (1, 2),
    # which silently drops pass^3 from a --n-trials 3 run — the exact reliability
    # figure the extra trial was bought for. A k above a task's trial count is
    # omitted by aggregate_scores, so over-wide ks is safe, never a misleading 0.0.
    ks = (tuple(int(x) for x in args.ks.split(",") if x.strip()) if args.ks
          else tuple(range(1, max(1, args.n_trials) + 1)))

    if args.n_trials <= 1:
        # Loud and auditable rather than a silently falsely-confident number: with one
        # trial every per-task stderr is 0, so the combined SE is between-task only and
        # pass^k is undefined beyond k=1. Same posture as gate._warn_se_zero.
        print("evaluate: --n-trials=1 — within-task variance is unmeasured (per-task "
              "stderr=0) and pass^k is only defined at k=1. Honest only for a "
              "deterministic target; pass --n-trials 3+ for a stochastic one.",
              file=sys.stderr)

    run_dir = RunDir.open(Path(args.run_dir))
    adapter = load_adapter(Path(args.project))
    cand = Path(args.candidate)
    cand_dir = cand if cand.exists() else run_dir.candidate_dir(args.candidate)
    if args.topup_to:
        from functools import reduce

        from cap_evolve import eval_index
        from cap_evolve.loop import pool_split_results
        want = ids or [t.id for t in harness._tasks_for(adapter, run_dir, args.split)]
        need = eval_index.missing(run_dir, eval_index.cap_hash(cand_dir), want, args.topup_to, args.split)
        if not need:
            print(json.dumps({"topup": "nothing missing", "reward": None}))
            return 0
        # Tasks need different numbers of trials to reach topup_to (some already have a few).
        # Grouping by exact count and evaluating each group separately means every task pays
        # for exactly its missing trials, never max(need.values()) for all of them (#781:
        # that launched 90 rollouts for 46 missing cells, and could overshoot topup_to too).
        by_count: dict[int, list[str]] = {}
        for t, n in need.items():
            by_count.setdefault(n, []).append(t)
        results = []
        for n_trials, task_ids in sorted(by_count.items()):
            have = list((run_dir.rollouts / args.split).glob(f"*__{cand_dir.name}__t*.json"))
            offset = 1 + max((int(f.stem.rsplit("__t", 1)[1]) for f in have), default=-1)
            results.append(harness.evaluate_candidate(
                adapter, cand_dir, run_dir=run_dir, split=args.split, n_trials=n_trials,
                ks=ks, tag=cand_dir.name, ids=task_ids, trial_offset=offset,
                fixed_seeds=args.fixed_seeds))
        result = reduce(lambda a, b: pool_split_results(a, b, ks=ks), results)
        print(json.dumps(result.to_dict(), indent=2))
        return 0
    result = harness.evaluate_candidate(adapter, cand_dir, run_dir=run_dir,
                                        split=args.split, n_trials=args.n_trials,
                                        ks=ks, tag=cand_dir.name, ids=ids,
                                        trial_offset=offset, fixed_seeds=args.fixed_seeds)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
