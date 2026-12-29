#!/usr/bin/env python3
"""Build & aggregate benchmark records for the skillberry-runs dashboard.

  record.py build <metrics.jsonl> --runmeta <runmeta.json> [--steps <steps.jsonl>]
                [--has-ui] [--report-url <url>]              # -> record JSON on stdout
  record.py aggregate <records_dir> --now <iso> --out <dir>  # -> benchmarks.json + meta.json

One record per (run x benchmark): the run metadata (from runmeta.json) merged with the
per-task reward rows (from the suite's metrics.jsonl), the per-iteration latency/cost
timeline (from steps.jsonl), and a suite rollup. The aggregate step concatenates all
committed records into benchmarks.json (newest first); the dashboard runs it at deploy time
(skillberry-runs/dashboard keeps a copy as scripts/record.py).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA = 1


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def rollup(tasks: list[dict], steps: list[dict] | None = None) -> dict | None:
    """Suite rollup: mean rewards, n, total eval (runner) $/seconds, total optimizer $/seconds.

    Cost/latency totals come from ``steps`` (one row per suite iteration — baseline,
    each hill-climb step, finalize), NOT from summing a per-task field: every task row
    in ``tasks`` shares the SAME run-level reward only, it never carried real per-task
    cost/latency, so summing over tasks previously double/N-counted a constant value.

    Summing ``steps`` is only honest because ``metrics.iteration_rows`` emits an
    ``unattributed`` row for metered spend that no phase owns. Without it this rollup published
    ``optimizer_usd: 0`` for every agent-mode run (one optimizer process drives the whole loop,
    so no round can own a share of it) and silently dropped every control replicate and re-gate
    from ``eval_usd`` — run 33046360451 went out as $5.25 against a metered $21.66.
    """
    # Infra-errored tasks are EXCLUDED from both means. An ungradeable task is missing data,
    # not a reward of 0.0 — the same principle the harness enforces via n_scored. Averaging
    # them in as zeros is exactly what made pilot run 31331458168 publish `0.680 -> 0.620`
    # while its own report and per-run UI said 0.680 -> 0.705: six of fifty tasks failed on
    # infrastructure, and 0.7045 * 44/50 = 0.62. The dashboard understated the optimized
    # result by 8.5 points purely because of failed containers.
    #
    # Both sides are filtered by the SAME flag on purpose. `opt_infra` is set when EITHER
    # measurement was ungradeable (metrics.py: `_infra_task(o) or _infra_task(b)`), so a task
    # that lost one side is not a valid paired sample. Filtering only the opt side would leave
    # `reward_base` averaged over 50 tasks and `reward_opt` over 44 — a delta between two
    # different populations, which is worse than either number alone.
    scored = [t for t in tasks if not t.get("opt_infra")]
    rb = [t["reward_baseline"] for t in scored if _num(t.get("reward_baseline"))]
    ro = [t["reward_opt"] for t in scored if _num(t.get("reward_opt"))]
    if not (rb and ro):
        return None
    steps = steps or []
    return {
        "reward_base": round(sum(rb) / len(rb), 6),
        "reward_opt": round(sum(ro) / len(ro), 6),
        "n": len(tasks),
        # How many of `n` actually produced a paired measurement. Published so a consumer can
        # tell 0.705-over-44-of-50 from 0.705-over-50-of-50 instead of assuming full coverage.
        "n_scored": len(ro),
        # totals across the run's iteration timeline (baseline + each hill-climb
        # step + finalize) — 0 when steps data is absent (e.g. older records).
        "eval_usd": round(sum(s.get("eval_usd") or 0 for s in steps), 6),
        "optimizer_usd": round(sum(s.get("optimizer_usd") or 0 for s in steps), 6),
        "eval_seconds": round(sum(s.get("eval_seconds") or 0 for s in steps), 2),
        "optimizer_seconds": round(sum(s.get("optimizer_seconds") or 0 for s in steps), 2),
    }


def build_record(
    metrics_jsonl: Path,
    runmeta: dict,
    steps_jsonl: Path | None = None,
    has_ui: bool = False,
) -> dict:
    tasks: list[dict] = []
    if metrics_jsonl.exists():
        for line in metrics_jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                tasks.append(json.loads(line))
    steps: list[dict] = []
    if steps_jsonl and steps_jsonl.exists():
        for line in steps_jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                steps.append(json.loads(line))
    rec = dict(runmeta)
    rec["schema"] = SCHEMA
    rec["tasks"] = tasks
    rec["steps"] = steps
    rec["suite"] = rollup(tasks, steps) if runmeta.get("conclusion") == "success" else None
    rec["has_ui"] = has_ui
    return rec


def aggregate(records_dir: Path, now: str) -> tuple[list[dict], dict]:
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(records_dir.glob("*.json"))]
    recs.sort(key=lambda r: (r.get("date", ""), r.get("run_id", 0)), reverse=True)
    meta = {"count": len(recs), "runs": len({r.get("run_id") for r in recs}), "updated": now}
    return recs, meta


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("metrics")
    b.add_argument("--runmeta", required=True)
    b.add_argument("--steps", default=None)
    b.add_argument("--has-ui", action="store_true")
    b.add_argument("--report-url", default=None,
                   help="the run's page (its ci_runs/ folder README), shown as the row's Report link")
    a = sub.add_parser("aggregate")
    a.add_argument("records_dir")
    a.add_argument("--now", required=True)
    a.add_argument("--out", required=True)
    ns = ap.parse_args(argv[1:])

    if ns.cmd == "build":
        runmeta = json.loads(Path(ns.runmeta).read_text(encoding="utf-8"))
        # run_suite.sh (spreadsheetbench) leaves gold_separate_from_agent_mount next to runmeta.json: whether the
        # agent's sandbox could see the gold answers (#782). Folded in here so the record carries it.
        gold_flag = Path(ns.runmeta).parent / "gold_separate_from_agent_mount"
        if "gold_separate_from_agent_mount" not in runmeta and gold_flag.is_file():
            runmeta["gold_separate_from_agent_mount"] = gold_flag.read_text(encoding="utf-8").strip() == "true"
        # run_suite.sh leaves bench_source_sha next to runmeta.json: the resolved commit (or,
        # for spreadsheetbench's tarball, sha256) of the pinned external benchmark source this
        # run used (bench_pins.sh, #513). Folded in here so every published record can be
        # attributed to a benchmark version.
        source_sha = Path(ns.runmeta).parent / "bench_source_sha"
        if "bench_source_sha" not in runmeta and source_sha.is_file():
            runmeta["bench_source_sha"] = source_sha.read_text(encoding="utf-8").strip()
        # Whether bench_source_sha was actually checked against the pin, or a *_REF override
        # made that check meaningless (review of #513: without this an overridden run's record
        # is indistinguishable from a verified-pinned one). Absent for a leg with no source
        # (bench_source_sha absent too), present (true/false) for every pinned leg.
        source_verified = Path(ns.runmeta).parent / "bench_source_verified"
        if "bench_source_verified" not in runmeta and source_verified.is_file():
            runmeta["bench_source_verified"] = source_verified.read_text(encoding="utf-8").strip() == "true"
        steps_path = Path(ns.steps) if ns.steps else None
        rec = build_record(Path(ns.metrics), runmeta, steps_path, has_ui=ns.has_ui)
        if ns.report_url:
            rec["report_url"] = ns.report_url
        print(json.dumps(rec))
        return 0
    if ns.cmd == "aggregate":
        recs, meta = aggregate(Path(ns.records_dir), ns.now)
        out = Path(ns.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "benchmarks.json").write_text(json.dumps(recs, indent=2), encoding="utf-8")
        (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
