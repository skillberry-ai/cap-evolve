"""baseline — create the run dir, freeze the splits, score the seed on val.

This establishes the starting point every algorithm compares against. It is the
first step that touches data, so it owns split creation (seeded, written once).
Prints the run-dir path and the baseline val score as JSON.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import _bootstrap  # noqa: F401

from cap_evolve import Budget, RunDir, harness
from cap_evolve.check import load_adapter, run_check
from cap_evolve.rundir import (baseline_already_ran, existing_run_error, missing_resume_error,
                               reuse_baseline_error)


def _refuse_degenerate_split(splits, run_dir) -> bool:
    """Refuse a ratio split with no val or no test; warn on a tiny val (#113).

    A val-gated run with zero val tasks has nothing to decide on, and a sealed-test
    run with zero test tasks produces its headline number over nothing — both fail
    silently today because ``make_splits`` clamps sizes without a floor
    (``splits.py:113-119``). Failing here costs nothing; failing at finalize costs the
    whole run. A pinned ``--split-ids`` may be deliberately degenerate (the no-holdout
    case), so only the ratio path is guarded.
    """
    if not splits.val or not splits.test:
        msg = (f"degenerate ratio split: train={len(splits.train)} val={len(splits.val)} "
               f"test={len(splits.test)} — the val gate and the sealed test number both "
               "need at least one task. Add tasks, change --ratios, or pin --split-ids "
               "deliberately.")
        run_dir.log_event("splits_warning", msg=msg)
        print(json.dumps({"step": "baseline", "error": msg}, indent=2), file=sys.stderr)
        return True
    if len(splits.val) < 5:
        run_dir.log_event(
            "splits_warning",
            msg=(f"val has only {len(splits.val)} task(s) — the gate's Δ > k·SE bar is "
                 "optimistic at this n, and a one-task improvement cannot reliably clear "
                 "it at all (#351). Prefer >= 5 val tasks."))
    return False


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="baseline")
    p.add_argument("--base", default=".capevolve", help="dir under which run_* is created")
    p.add_argument("--project", required=True, help="dir with adapters/adapter.py")
    p.add_argument("--capability", required=True, help="seed capability dir")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--ratios", default="0.5,0.25,0.25")
    p.add_argument("--split-ids", default=None,
                   help="JSON file {train:[],val:[],test:[]} to pin the split explicitly")
    p.add_argument("--reuse-baseline", default=None,
                   help="prior run dir: reuse its splits/baseline/seed/val-rollouts and "
                        "SKIP the baseline eval (algorithm starts at iter 1 on it)")
    p.add_argument("--reuse-baseline-cleanup", action="store_true", default=False,
                   help="delete --reuse-baseline's dir once this step has read it (for a "
                        "caller-built disposable copy, not a run dir a human still wants)")
    p.add_argument("--n-trials", type=int, default=1)
    p.add_argument("--workers", type=int, default=None,
                   help="concurrent rollouts for the seed evaluation (unset = CAPEVOLVE_WORKERS or serial)")
    p.add_argument("--max-iterations", type=int, default=10)
    p.add_argument("--stall", type=int, default=0)
    p.add_argument("--max-metric-calls", type=int, default=0, help="0 = unlimited")
    p.add_argument("--max-usd", type=float, default=0.0,
                   help="0 = unlimited; total spend cap (runner + optimizer + intake)")
    p.add_argument("--max-optimizer-usd", type=float, default=0.0,
                   help="0 = off; separate cap on optimizer spend alone")
    p.add_argument("--stop-at-reward", type=float, default=0.0,
                   help="0 = off; stop the loop as soon as the best val reward reaches this")
    p.add_argument("--run-ts", default=None, help="fixed timestamp for reproducible run dirs")
    p.add_argument("--resume", action="store_true",
                   help="reopen an existing run dir instead of failing; skip the baseline "
                        "eval when it already ran (baseline.json present)")
    p.add_argument("--spec", default=None,
                   help="path to capevolve.yaml spec (for observer config)")
    args = p.parse_args(argv)

    # A broken capevolve.yaml (e.g. `max_usd: "5`) must stop here with the file and line,
    # before a run dir exists — not be read quietly as wrong values further down.
    spec_file = Path(args.spec) if args.spec else Path(args.project, "capevolve.yaml")
    if spec_file.is_file():
        from cap_evolve.specfile import SpecError, read_spec_file
        try:
            read_spec_file(spec_file)  # a syntax error, not UTF-8, or unreadable
        except SpecError as e:
            print(json.dumps({"step": "baseline", "error": str(e)}), file=sys.stderr)
            return 1

    # The hard gate, on THIS path too. `cap-evolve run` checks the adapter before it
    # calls us (cli.py:721-726), but /cap-evolve:baseline is reachable directly and the
    # needs/provides DAG validates declared order, not runtime state — so without this
    # the standalone chain would freeze a split against a knowingly-broken adapter and
    # every number in the run would be measured against it (#358). Gate before the run
    # dir exists so a red check leaves nothing behind.
    rep = run_check(Path(args.project))
    if not rep.ok:
        print(json.dumps({"step": "baseline", "error": "check failed",
                          "report": rep.to_dict()}, indent=2), file=sys.stderr)
        return 1

    # --resume with a named run that does not exist must not quietly start a fresh run
    # (new split, paid baseline). Same check `cap-evolve run --resume` makes; repeated
    # here because this script can be called on its own.
    if args.resume and args.run_ts:
        resume_err = missing_resume_error(Path(args.base), args.run_ts)
        if resume_err:
            print(json.dumps({"step": "resume", "error": resume_err}), file=sys.stderr)
            return 1

    # A fresh run on a --run-ts that already exists: stop with a plain message rather
    # than letting RunDir.create raise FileExistsError.
    if not args.resume:
        exists_err = existing_run_error(Path(args.base), args.run_ts)
        if exists_err:
            print(json.dumps({"step": "baseline", "error": exists_err}), file=sys.stderr)
            return 1

    # --reuse-baseline must name a real prior run dir; check it before RunDir.create so a
    # bad path leaves no empty run_* behind (one `--resume` and the dashboard would pick up).
    # Skipped when resuming a run whose baseline already ran: that path returns early
    # below and never reads the prior run dir, which may be cleaned up by now.
    if args.reuse_baseline and not (args.resume and baseline_already_ran(Path(args.base), args.run_ts)):
        reuse_err = reuse_baseline_error(Path(args.reuse_baseline))
        if reuse_err:
            print(json.dumps({"step": "baseline", "error": reuse_err}), file=sys.stderr)
            return 2   # same code as the other --reuse-baseline refusals below (#1074)

    Path(args.base).mkdir(parents=True, exist_ok=True)
    budget = Budget(max_iterations=args.max_iterations, stall=args.stall,
                    max_metric_calls=args.max_metric_calls, max_usd=args.max_usd,
                    max_optimizer_usd=args.max_optimizer_usd, stop_at_reward=args.stop_at_reward)
    run_dir = RunDir.create(Path(args.base), ts=args.run_ts, budget=budget, exist_ok=args.resume)

    # Pin the spec to the run NOW. Everything that reads config through specfile.spec_for_run (split_mode,
    # coverage/budget switches, the P2 keys) resolves the spec from the run dir's events, and the CLI logs
    # its run_config only AFTER this phase, so without this the baseline silently takes the legacy path.
    try:
        _spec = Path(args.spec) if args.spec else Path(args.project, "capevolve.yaml")
        if _spec.is_file() and not any(
                '"spec"' in ln and ('"run_config"' in ln or '"spec_resolved"' in ln)
                for ln in (run_dir.events_path.read_text(encoding="utf-8").splitlines()
                           if run_dir.events_path.exists() else [])):
            run_dir.log_event("spec_resolved", spec=str(_spec.resolve()), project=str(Path(args.project).resolve()))
    except Exception:  # noqa: BLE001 — provenance must never block a baseline
        pass

    # Freeze the resolved ablation switches NOW, once, at the moment the run first uses them
    # (#1042): resolve() consults CAPEVOLVE_* env, which can differ between this process and a
    # later `finalize` process/shell — recording the live value only at finalize time would
    # misreport what the run actually executed with. Readers of final.json fall back to a live
    # resolve() only for a run dir with no such event (started before this fix).
    try:
        from cap_evolve import optimizer_config
        from cap_evolve.specfile import spec_for_run
        if not any('"ablation_resolved"' in ln
                  for ln in (run_dir.events_path.read_text(encoding="utf-8").splitlines()
                             if run_dir.events_path.exists() else [])):
            run_dir.log_event("ablation_resolved",
                              ablation=optimizer_config.resolve(spec_for_run(run_dir, Path(args.project))))
    except Exception:  # noqa: BLE001 — provenance must never block a baseline
        pass

    # The helper gate (cap_evolve.helper_gate), checked before the first rollout of the run: a gate that cannot
    # run (unreadable ids_file, missing fixtures file, an invalid helpers table) stops the run HERE, not after
    # the baseline was paid for; a run with helpers on and the gate off is warned about and logged.
    from cap_evolve import helper_gate
    helper_gate.for_run(run_dir, Path(args.project))

    discard_run_dir = False
    try:
        try:
            from cap_evolve.specfile import read_yaml
            from capevolve_telemetry import load_observers, load_observers_from_state
            spec_path = Path(args.spec) if args.spec else Path(args.project, "capevolve.yaml")
            spec_text = spec_path.read_text(encoding="utf-8")
            full_spec = read_yaml(spec_text, source=str(spec_path), strict=True)
            obs_config = full_spec.get("observers")
            caps = full_spec.get("capabilities")
            run_name = str(full_spec.get("run_name", "")).strip()
            if not run_name:
                parts = [run_dir.root.name]
                for key in ("algorithm_skill", "optimizer_skill", "target_model"):
                    v = str(full_spec.get(key, "")).strip()
                    if v:
                        parts.append(v)
                if isinstance(caps, list):
                    parts.append("+".join(str(c) for c in caps))
                elif caps:
                    parts.append(str(caps))
                run_name = " | ".join(parts)
            run_tags = {}
            for key in ("algorithm_skill", "optimizer_skill", "optimizer_model",
                         "target_model", "max_iterations", "gate_mode", "num_trials",
                         "dataset_source"):
                v = full_spec.get(key)
                if v is not None and str(v).strip():
                    run_tags[key] = str(v)
            if caps:
                run_tags["capabilities"] = "+".join(str(c) for c in caps) if isinstance(caps, list) else str(caps)
            observers = (
                load_observers_from_state(run_dir.load_observer_state())
                if args.resume
                else load_observers(
                    obs_config,
                    run_dir_root=str(run_dir.root),
                    run_name=run_name,
                    run_tags=run_tags,
                )
            )
            for obs in observers:
                run_dir.add_observer(obs)
        except Exception:  # noqa: BLE001
            pass

        # Resume fast-path: baseline already ran → the split is frozen, the seed is scored,
        # best_id is set. Re-print the recorded baseline and skip the (expensive) eval so the
        # algorithm resumes straight from the current best. state.json is left untouched.
        if args.resume and (run_dir.root / "baseline.json").exists():
            splits = run_dir.read_splits()
            recorded = run_dir.read_baseline()
            print(json.dumps({
                "run_dir": str(run_dir.root),
                "splits": {"train": len(splits.train), "val": len(splits.val), "test": len(splits.test)},
                "baseline_val": recorded.get("val", {}),
                "resumed": True,
            }, indent=2))
            return 0

        adapter = load_adapter(Path(args.project))

        # --reuse-baseline: copy a prior run's frozen split + baseline + seed snapshot +
        # seed val rollouts into this fresh run dir and SKIP the (expensive) baseline eval.
        if args.reuse_baseline:
            prior = Path(args.reuse_baseline)
            if not (prior / "baseline.json").is_file() or not (prior / "splits.json").is_file():
                print(f"error: --reuse-baseline {prior} is not a finished run folder "
                      "(needs baseline.json and splits.json); check the path or drop --reuse-baseline.",
                      file=sys.stderr)
                discard_run_dir = not args.resume
                return 2
            cap_now = Path(args.capability)
            if not cap_now.exists() and (Path(args.project) / args.capability).exists():
                cap_now = Path(args.project) / args.capability
            from cap_evolve import gatecfg
            changed = harness.reuse_baseline_mismatches(
                prior, cap_now, n_trials=args.n_trials,
                split_seed=None if args.split_ids else args.seed,
                split_mode=gatecfg.GateConfig.for_run(run_dir).split_mode)
            if changed:
                print("error: refusing --reuse-baseline: " + "; ".join(changed)
                      + ". Drop --reuse-baseline to re-score the seed.", file=sys.stderr)
                discard_run_dir = not args.resume  # leave no half-made run dir for using-cap-evolve
                return 2
            result = harness.reuse_baseline(Path(args.reuse_baseline), run_dir=run_dir,
                                           cleanup=args.reuse_baseline_cleanup)
            splits = run_dir.read_splits()
            print(json.dumps({
                "run_dir": str(run_dir.root),
                "splits": {"train": len(splits.train), "val": len(splits.val), "test": len(splits.test)},
                "baseline_val": result.to_dict(),
                "reused_baseline_from": str(args.reuse_baseline),
            }, indent=2))
            return 0

        ratios = tuple(float(x) for x in args.ratios.split(","))
        split_ids = None
        if args.split_ids:
            # Resolve the split-ids path robustly: as given (absolute or cwd-relative),
            # else relative to the project dir. `cap-evolve run` invokes baseline with
            # cwd=workdir, so a project-relative `split_ids_file: split_ids.json` in
            # capevolve.yaml would otherwise miss — this lets users author it naturally.
            sp = Path(args.split_ids)
            if not sp.exists():
                cand = Path(args.project) / args.split_ids
                if cand.exists():
                    sp = cand
            split_ids = json.loads(sp.read_text(encoding="utf-8"))
        splits = harness.ensure_splits(adapter, run_dir, seed=args.seed, ratios=ratios,
                                       split_ids=split_ids)
        if split_ids is None and _refuse_degenerate_split(splits, run_dir):
            return 1
        # Resolve the seed capability dir robustly: as given (absolute/cwd-relative),
        # else relative to the project dir. `cap-evolve run` invokes baseline with
        # cwd=workdir, so a project-relative `capability_path: seed_capability` in
        # capevolve.yaml would otherwise miss — let users author it naturally.
        cap_path = Path(args.capability)
        if not cap_path.exists():
            cand = Path(args.project) / args.capability
            if cand.exists():
                cap_path = cand
        from cap_evolve import gatecfg
        if gatecfg.GateConfig.for_run(run_dir).split_mode == "pooled":
            # split_mode: pooled -> pool = train + val, partitioned once into F and C; the seed is
            # measured on F only (incumbent_trials per task), never on the hidden confirm stratum.
            from cap_evolve import promotion as _promotion
            from cap_evolve.specfile import spec_for_run as _spec_for_run
            _p2 = _promotion.P2Params.from_spec({**(_spec_for_run(run_dir) or {}), "promotion_rule": "P2"})
            result = harness.baseline_pooled(adapter, cap_path, run_dir=run_dir,
                                             n_trials=max(args.n_trials, _p2.incumbent_trials),
                                             workers=args.workers)
        else:
            result = harness.baseline(adapter, cap_path, run_dir=run_dir, n_trials=args.n_trials,
                                       workers=args.workers)

        # Materialize ./guidance/<cap>/SKILL.md (+ diagnose + capability_sources) into the
        # RUN dir itself, once, here — regardless of orchestration_mode. Deterministic mode
        # already gets these per-iteration into the optimizer subprocess's workdir
        # (harness._inject_optimizer_context); agent mode has no such per-iteration step to
        # piggyback on, so without this a driving agent gets no capability-specific edit-menu
        # guidance unless it happens to go through agent-optimize/scripts/host.py. Re-reads
        # the spec rather than reusing `full_spec` above: that read is wrapped in its own
        # best-effort try/except and may not have completed.
        try:
            from cap_evolve.specfile import read_yaml as _read_yaml
            guidance_spec_path = Path(args.spec) if args.spec else Path(args.project, "capevolve.yaml")
            guidance_spec = _read_yaml(guidance_spec_path.read_text(encoding="utf-8"))
            harness.stage_capability_guidance(
                run_dir, run_dir.root,
                capabilities=guidance_spec.get("capabilities"),
                capability_sources=guidance_spec.get("capability_sources"),
                project_dir=Path(args.project),
            )
        except Exception as e:  # noqa: BLE001 — guidance is a nicety, baseline is the point
            run_dir.log_event("optimizer_context_warning", what="guidance (baseline)",
                              error=str(e)[:300])

        # Headroom: the budget decision this phase exists to make. Saturated => every
        # later Δ chases noise; floor => usually a broken adapter, not a hard task.
        # Emitted, not just advised, so `cap-evolve run` / orchestrate can stop on it
        # without a human reading the number. Non-fatal: recording it is the job.
        headroom = round(max(0.0, 1.0 - result.reward), 4)
        verdict = ("saturated" if result.reward + max(result.stderr, 0.0) >= 1.0
                   else "floor" if result.reward <= 0.0 else "ok")
        run_dir.log_event("headroom", headroom=headroom, verdict=verdict, val=result.reward)

        print(json.dumps({
            "run_dir": str(run_dir.root),
            "splits": {"train": len(splits.train), "val": len(splits.val), "test": len(splits.test)},
            "baseline_val": result.to_dict(),
            "headroom": headroom,
            "headroom_verdict": verdict,
        }, indent=2))
        return 0
    finally:
        close_observers = getattr(run_dir, "close_observers", None)
        if callable(close_observers):
            close_observers()
        # Must come after close_observers(): it writes observer_state.json into the run dir.
        if discard_run_dir:
            shutil.rmtree(run_dir.root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
