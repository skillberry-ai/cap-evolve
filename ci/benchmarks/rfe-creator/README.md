# rfe-creator

**RFE-Creator** ([`fullsend-ai/rfe-creator`](https://github.com/fullsend-ai/rfe-creator), formerly
`opendatahub-io/rfe-creator`) turns a raw feature request into a well-formed work item, for two
types: an RFE (Request For Enhancement) and an Initiative. It is a Claude Code skill pipeline:
`rfe-speedrun` orchestrating `rfe-create`, `rfe-review`, `rfe-auto-fix`, `rfe-split` and
`rfe-submit`, with per-type prompt rules under `types/<type>/prompts/`. It drafts, scores,
auto-revises, splits and files the result.

This benchmark evaluates cap-evolve's ability to optimize those skills and prompt rules
together (`benchmarks/rfe_creator/template/adapter.py`). It is scored by rfe-creator's own
[agent-eval-harness](https://github.com/fullsend-ai/agent-eval-harness) evals: `eval.yaml` over
the RFE dataset and `eval-initiative.yaml` over the Initiative dataset. Both use deterministic
checks plus LLM judges (the per-type quality judge, `revision_quality`, `evidence_fidelity` and
diagnostics). The adapter composes the verdicts into cap-evolve's reward itself
(`compose_reward`, see the adapter docstring).

Task ids carry the type: `rfe-case-NNN-…` and `initiative-case-NNN-…`.

## Unlicensed, so nothing is vendored

`fullsend-ai/rfe-creator` is **public but carries no LICENSE file**, so there is no grant to
copy its code or data into this repo. Same convention as `spreadsheetbench/fetch_data.sh` and
the `parsec` local-shadow pattern:

- **Nothing upstream is committed here.** `utils/fetch_data.sh` clones rfe-creator and
  agent-eval-harness at run time into a cache dir and bootstraps rfe-creator for both types
  (`scripts/bootstrap.sh --type rfe|initiative`: the assess-rfe rubric and scorer agents;
  `scripts/fetch-architecture-context.sh`: the architecture context). The adapter reads the
  cases from that clone, and builds the seed from it (`adapter.py --make-seed`: `skills/<name>/`
  and `types/<type>/prompts/`). `RFE_CREATOR_REF` / `AGENT_EVAL_HARNESS_REF` pin a commit
  (default: `ci/benchmarks/lib/bench_pins.sh`'s pins — each a `main` HEAD resolved when #513
  pinned this bench; override to deliberately test a newer ref), re-checked-out every run.
- **`eval_overlay.yaml` in this directory is this repo's own original content**: a runner
  model downgrade for CI cost. The adapter deep-merges it onto both eval configs through
  `RFE_EVAL_OVERLAY`. It carries no `reward:`: the adapter, not the eval config, composes the
  reward.
- Only `<tier>/tasks.json` (ids + tags + provenance agent) is committed, same as every other
  bench here.
- **Keeping `self_score_calibration` out of the quality judge depends on an open upstream PR.**
  `self_score_calibration` is already excluded from the adapter's reward and feedback
  (`DIAGNOSTIC_JUDGES`), but upstream's own calibration isolation —
  [`fullsend-ai/rfe-creator#314`](https://github.com/fullsend-ai/rfe-creator/pull/314) — is
  still **open**. `RFE_CREATOR_REF`'s pin predates it: CI must not pin to an unmerged PR, so
  bumping the pin to pick up #314 once it merges is a deliberate, separate change, not implied
  by this one.

## Tiers

- `smoke` (7 tasks): the 5 RFE cases of the original smoke tier, calibrated for headroom from
  the first run's per-task baseline rewards, plus 2 Initiative cases with the most headroom in
  the 2026-11 baseline (`case-021` at 0.725 and `case-005` at 0.765; `case-005` also exercises
  the split path). This is the cheap regression signal for both types.
- `full` (52 tasks): every case of both datasets (29 RFE + 23 Initiative) at the time of writing.
  The case lists are fixed in `tasks.json`; a case added upstream needs an entry here.

## Cost

This is not a cheap smoke test. A `full` run of the original 25-RFE tier
(25 tasks x `num_trials` x `max_iterations`) measured **$234.64 runner + $34.77 optimizer, 6.4
runner-hours** for just 3 of a 10-iteration budget. With both types the `full` tier has 52
tasks, so expect roughly twice that. Dispatch `full` deliberately, not routinely.

## Reward comparability

Rewards from the current adapter composition are not comparable with runs before it (the
original run below, and the v2/v3 runs): re-score the baseline under it before comparing.

## Reproducing the original run

The run that established this bench's first baseline->champion numbers
(0.897 -> 0.925 val reward, in progress: 3 of 10 iterations, not sealed, RFEs only, old adapter
and reward) lives in the private `cap-evolve-internal` repo under
`cap-evolve-agent-eval-harness/integration/.capevolve/run_20260909_092628/`, including its own git
history (bundled) and a dashboard export. It predates this benchmark's CI wiring and was run
directly against a local checkout, not through `run_suite.sh`. A fresh CI dispatch of
`rfe-creator`/`full` is the way to get a *sealed*, dashboard-published result.
