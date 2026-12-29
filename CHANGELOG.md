# Changelog

All notable changes to cap-evolve are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project adheres to
[Semantic Versioning](https://semver.org/) (currently `0.x` — anything may change).

[Unreleased]: https://github.com/skillberry-ai/cap-evolve/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/skillberry-ai/cap-evolve/releases/tag/v0.1.0

## [Unreleased]
### Fixed
- `SB_REUSE_LATEST_BASELINE=1` no longer leaves a prior run's per-task sealed-test detail readable
  anywhere under the CI job's `$WORK` (#784). `rescore_run.py` needs the per-task test rollouts on
  disk to rebuild `final.json`'s test score, and `harness.reuse_baseline` needs that same detail
  (task id, feedback text, raw, metrics) to keep a later chained reuse re-scorable and this run's
  own seed-vs-best test comparison paired — so the reuse copy (`$WORK/reused_seed_run/run_suite`)
  keeps it rather than stripping it. Instead, `baseline`'s new `--reuse-baseline-cleanup` flag
  (spec key `reuse_baseline_cleanup`, set by `run_suite.sh`) deletes that copy once
  `harness.reuse_baseline` has read it — inside baseline's own step, before the optimizer's first
  iteration starts.

  The seed's carried-over test record (`reused_seed_test.json`) moves outside the run tree too,
  since `run_suite.sh`'s `gate_mode: paired` never seals a run on its own, which would otherwise
  leave it under `private_dir`, still inside the tree an optimizer with filesystem access to
  `$WORK` can read. Rather than sealing the whole run to move it — which also moves the
  eval-surface manifest and TAMPERED marker, breaking a later chained reuse's on-time seal carry
  (#762) — `reuse_baseline` computes only this one record's path at the location a `seal()` would
  default to (a sibling of the project) without calling `seal()`, and trusts a record found there
  only when this run's own events say it actually reused a baseline — since that path is shared by
  every run of the same name and isn't wiped by `rm -rf "$WORK"` alone (`run_suite.sh` now also
  removes `$WORK.sealed`).

### Added
- `final.json["optimizer"]["ablation"]` now records the resolved ablation switch vector
  (`optimizer_config.resolve`) that produced the sealed result (#1042), written wherever
  `final.json` is written: `harness.finalize` (the deterministic finalize phase and
  agent-optimize's `measure.py`) and agent-optimize's crash-recovery `complete_finalize`.
  Resolved live, the same way every reader of these switches already does (`act.py`'s
  `ctx.cfg`, `digest.py`, ...) — a pinned-at-baseline snapshot was tried and dropped: no
  step of the loop reads such a pin, so it would record what the baseline process saw,
  not what the run's iterations (or finalize itself) actually ran with. `harness.finalize`
  resolves (and validates) the switches BEFORE `begin_test_attempt()`, so a bad
  `CAPEVOLVE_*` value or spec key raises before the seal window opens, not after test is
  scored and a retry is refused. A live resolve only knows the sealing process's own env,
  which can still differ from what the loop's steps ran with — `host.py`'s fallback seal
  runs `measure.py` in the host's env, and an agent's Bash-call `export` does not survive
  to its next call either. Each in-run resolve site (`act.py`, `digest.py`, `round.py`,
  `merge_search.py`'s `--nway`, `plan_round.py`, `host.py`'s briefing) now logs the vector
  it saw via `optimizer_config.record`, once per distinct vector; `final.json["optimizer"]
  ["ablation_mixed"]` lists any logged vector that differs from what the sealing process
  itself resolved, instead of silently hiding the mismatch.
- The optimizer's copy of `JOURNAL.md` opens with a framework-written index: one line per prior iteration (id,
  verdict, val, Δ, fixed/broke/regressed counts, headline), built from the RESULT stamps, and the optimizer is told
  to read it plus the last few entries in full instead of the whole journal. The run-level `JOURNAL.md` is unchanged.
- `agent-harness` capability (`skills/capabilities/agent-harness`): optimizes the harness around the model
  (loop and stopping rules, context compaction, cross-run memory, tool-error retries, sampling, sub-agents) through
  `harness.json`, `memory/lessons.jsonl` and `hooks/*.py`. Memory is written by the optimizer from train/val traces
  and is read-only during scored rollouts; `validate()` fails `memory.write_during_eval: true` and lessons from the
  test split.
### Changed
- `INSIGHTS.md` is no longer seeded, folded or named to the optimizer (#1066): its lessons were written before the
  candidate was measured, never carried a RESULT, and repeated the journal entry. Lessons go in the `JOURNAL.md`
  entry, under the RESULT that measures them. Older run dirs keep their file; it stays out of capability hashes
  and diffs, and the dashboard still shows it. `META_INSIGHTS.md` and `FRAMEWORK_IMPROVEMENTS.md` are unchanged.
- The journal's RESULT stamp writes `{unknown}` (not `{—}`, which means an empty list) for `fixed`/`broke`/
  `improved`/`regressed`/`unresolved` when there is no per-task comparison, e.g. one side has no rollouts or a rejected
  candidate under train feedback. The JOURNAL.md index says `per-task moves unknown` for such an entry.
- `reward_gated` (#780): cost gates an accept only when the spec declares a cost objective; with none, a
  reward-superior candidate is accepted on reward alone. The accept bar is a one-sided split of 5% over 8
  re-evaluations and the accept branches that are on: with no cost objective the cost-win path is off, so
  the reward bar drops from z 2.73 to 2.50; with a cost objective both branches stay on and the bar stays 2.73. `gate_check.py --mode reward_gated` now reads `objectives`
  from the spec when `--objectives` is not given.
- **Behaviour change for hill-climb runs whose split has distinct `train` and `val` ids:** the proposer now
  learns from TRAIN and the gate still decides on VAL. Before, plain hill-climb (no `hc2` / P2 / `split_mode:
  pooled`) used val for both: the proposer's trajectories, failure lists, focus order, LEDGER broke/fixed lists
  and `prior_iterations/` were val, and train was only scored for the seed at baseline and at finalize. New
  spec key `hc_feedback_split` (`train` | `val` | `auto`, default `auto`; env `CAPEVOLVE_HC_FEEDBACK_SPLIT`
  wins), resolved once per run from the frozen splits and logged as an `hc_feedback_split` event: `auto` is
  `train` when train and val differ as sets, `val` when they are the same set; a run started before the key
  existed (iterations spent, nothing frozen) stays `val`. Under `train` the proposer is given the val verdict and
  aggregates: val task ids and per-task val results are not in the run tree and not in anything handed to the
  proposer (prompt, work-dir files, `rejected.jsonl`/`history.jsonl`, events, `graph.jsonl`; reasons name counts,
  a bare numeric id in free text is left as is). They go to the sealed dir outside the run tree (as for pooled
  mode: by default `<project>.sealed/<run>`, a sibling of the project dir; `CAPEVOLVE_SEALED_DIR` overrides): val
  rollouts and evidence-ledger rows, the val id list (`splits.json` keeps train/test; `read_splits` merges it
  back), the per-task val results of `baseline.json` and `final.json` (they keep the aggregates;
  `RunDir.read_baseline`/`read_record` merge them back, and an old-layout record is migrated once), per-step
  broke/fixed lists with the raw gate reason (`steps.jsonl`), quarantine ids. The sealed dir's path is in
  `state.json`, so an unsandboxed proposer that deliberately follows it can still read it (as in pooled mode);
  read isolation (a work-dir-only sandbox or a read-deny hook) is separate hardening. The report phase's
  `report.md`/`dashboard.html`, written after the search for the operator, may show per-task val results. Each accepted champion is run once on train
  (tagged with its candidate id) so LEDGER compares its train results with its parent's; a rejected candidate is
  never run on train. Cost: |train| x num_trials extra rollouts per accepted candidate, charged to
  `max_metric_calls` and always reserved first (`champion_train_unfunded` stops the loop instead of
  overspending); finalize then reuses the champion's train rollouts. `hc_feedback_split: val` restores the old
  behaviour. Not used under P2 / pooled / HC-2 (they have F/C), where an explicit `train` is a logged no-op.
  Under P2 the cyclic/hardest-first focus order now also comes from the proposer's split (F) instead of val.
- The vendored SpreadsheetBench harness moved from `third_party/spreadsheetbench` to
  `benchmarks/spreadsheetbench/harness`, next to the adapter that uses it. CI sets
  `SPREADSHEETBENCH_HARNESS_DIR` to the new path; a local run that set it to the old path must update it.
  `NOTICE.md` describes the new upstream refresh procedure.
### Removed
- `examples/tau2_custom` (the direct and blackbox approaches on the Skillberry tau2 fork). It is superseded by
  `examples/tau2_sierra_airline`, the same two approaches on vanilla tau2 pinned at `TAU2_REFERENCE_SHA`, which the
  `tau2_sierra` / `tau2_sierra_blackbox` CI legs already run (#937).
### Reverted (V4 hill-climb changes, #880)
- Removed the cost-aware acceptance (`cost_lambda`, `cost_accept`, `costaware.py`), the compress operators (`hc_compress_every`,
  `hc2_compress_every`, `ao_compress_every`), the budget-driven iteration cap (`max_iterations` omitted), the shrunk direct final HC-2 round,
  `hc2_plateau_rounds`, the `p2_extend_z` / `p2_reuse_control` options and the widened proposer edit-kinds guidance. Stock hill-climb,
  HC-2 and agent-optimize behave as at a7a83846f / ac1f1f40c. On tau2 airline the V4 held-out gain was +0.080 against +0.131 for V3.
- Kept from #880: the diversity gate compares ADDED lines, a P2 job gets one in-thread retry, tau2 native-sim result files are named by
  process, thread and a random suffix.
### Fixed
- **Gate coverage is now joint, not marginal (#758, D04):** the acceptance gate's `min_coverage` floor
  was checked against the CANDIDATE's own marginal coverage (`gate_coverage` default `"candidate"`), so
  a candidate that errors on tasks the parent passed could clear the floor off a small paired subset —
  marginals 0.70/0.70 both pass the 0.6 default while the joint paired coverage (tasks with a valid
  measurement on BOTH sides) was only 0.40, and the step was decided, not refused. `gate_coverage`
  now defaults to `"joint"` (`harness.pop_paper_switches`, `gepa.py`); the old marginal reading is still
  available as an explicit `gate_coverage: "candidate"` opt-out. `gate_check.py`'s `coverage_of_frozen_val`
  (used by the agent-optimize accept gate) is computed the same way, via `harness.joint_coverage`, instead
  of `min()` of each side's own frozen coverage. Joint coverage is never higher than either side's marginal
  coverage over the same denominator, so this can only turn an old accept/reject into `indecisive`, never
  the reverse. The step/gate record now also reports `n_dropped_pairs` (`harness.gate_statistics`,
  `gate_check.py`'s JSON output) — how many planned val tasks had no valid paired comparison — so a dropped
  pair is visible on the record instead of only showing up as a smaller `paired_n`. `gate.DEFAULT_MIN_COVERAGE`
  is the one named constant behind both of `gate.decide`/`gate._verdict`'s `min_coverage=0.6` defaults, still
  overridable per run via the existing `gate_min_coverage` spec key. Not addressed here (needs an owner
  decision, changes the adapter contract for every benchmark): scoring a non-infrastructure exception as
  reward 0 / tagging it `error_kind: infra` vs `candidate` by default — `adapter.py`'s contract that `Rollout.error`
  is for infrastructure failures only is unchanged.
- **Remaining #758/D04 callers closed:** `grow.py` (re-gating a provisional candidate at the pooled n),
  `skills/phases/gate/scripts/run.py` (rollout mode), and `measure.py` (the final seed-vs-best report) all
  still passed the candidate's/pooled's own marginal coverage to `gate.decide`. All three now gate on
  `harness.joint_coverage` against the run's planned/frozen val ids and report `n_dropped_pairs`
  alongside the verdict, the same discipline `run_step`/`gepa.py`/`gate_check.py` already had.
  `gate_check.py`'s own `planned=frozen_ids or None` additionally stopped falling back to the union of
  attempted ids when the frozen split was empty — `joint_coverage`/`n_dropped_pairs` already read an empty
  `planned` correctly, so `frozen_ids` is passed as-is.
- tau2 feedback reports an ACTION check as a defect only when ACTION is in the trial's `reward_basis`. At the
  pinned tau2 every airline task is scored on DB + COMMUNICATE, and the ACTION check compares arguments exactly, so
  it also fails on harmless extra keys (`origin` on a flight, `type` on a payment). In all four tau2 adapters
  (`examples/sierra_airline/direct`, `examples/sierra_airline/blackbox`, `examples/airline`, `template`) a passing
  trial carries no action lines and a failing one labels them as not counting. With no basis recorded, actions
  count.
  - `examples/sierra_airline/direct` and `/blackbox`: an argument that holds every gold value and only adds keys is
    not reported as wrong, and only calls the tool accepted are judged (refused ones when every call was refused).
  - `examples/airline`: "See the per-action detail below" appears only when such detail follows; otherwise the
    feedback lists the agent's own writes, as the template does.
  - `examples/airline` and `template`: a trial with no graded check (e.g. MAX_STEPS) states tau2's
    `reward_info.info.note`, whatever its `reward_basis`, but only when `reward < 1.0` — a reward-1.0 trial is
    not a zero.
  - All four adapters: when ACTION isn't scored and the DB matched (the trial failed only on COMMUNICATE), no
    write is wrong, so action-check lines are dropped instead of printed as a clue.
  - `examples/sierra_airline/blackbox`: the extra-fields message says "your last call" when every call to the
    tool was refused, instead of misnaming it "your last accepted call".
- `harness.evaluate_candidate(split="test")` is no longer callable outside `finalize` (#361). It
  raises `TestSealError` unless the caller passes the private `_finalize=True` that only
  `harness.finalize` passes; before, any other caller could observe the held-out split without
  burning the seal, and the orphaned rollouts then permanently blocked the run's real finalize
  (`rundir.begin_test_attempt` could not tell that apart from a finalize that died mid-score).
- `harness.finalize` now refuses to score the sealed test split when the project's eval surface
  (adapter/scorer/tasks) changed since the run's baseline-time seal (#1087). Before, that check
  (`integrity.verify_eval_surface`) was only run by agent-optimize's own `act.py guard_eval_surface`:
  hill-climb, gepa and skillopt called `harness.finalize` directly and never checked it, so an edit
  made between baseline and finalize went unnoticed for every algorithm except agent-optimize. A
  manifest that was recorded but is now missing (the seal itself removed) is treated as tamper too,
  not as nothing-to-check. Fixed alongside it: `RunDir.seal()` now migrates any `private/` content
  already on disk (the eval-surface manifest baseline writes before a legacy hill-climb run first
  seals its val split under `hc_feedback_split: train`) into the sealed dir instead of orphaning it
  — without this, the new finalize check misread that orphaning as the seal having been removed.
  That migration now also runs on EVERY `seal()` call, not only the first, and before `sealed_dir`
  is committed to state: a move interrupted by a crash, EXDEV or a permission error used to commit
  `sealed_dir` anyway and then never retry (every later `seal()` call short-circuited on it already
  being set), permanently orphaning the manifest and making the new finalize check refuse a clean
  run as tampered. A move that still fails is logged (`private_dir_migration_incomplete`), not
  swallowed.
- `tool_surface.apply` enforced the `mcp-tool` / `tools` edit policy by the edit's LABEL only, so two allowed
  edit kinds could carry a forbidden change through unrefused (#372): a `params` value was shallow-merged into
  the wire `parameters`, so a value containing `properties`, `type`, `required`, or `enum` rewrote the schema
  without a refusal; an `add`/`compose` value was appended verbatim, so a `code` key on it landed unrefused.
  `apply` now refuses a `params` value outside a string `properties.<field>.description` on a field the schema
  already declares, an `add`/`compose` value carrying `code`, and a `remove` + `add` that re-adds an existing
  tool with different `parameters`. Each refusal applies only when `schema`/`code` is not itself in the
  effective policy, so the `tools` capability's default policy, which allows both, is unaffected. A `tools`
  policy tightened to exclude `schema` now refuses a `params` `default`. A description-only `params` edit now
  merges per field. Before, it replaced `properties` wholesale and erased each field's `type`. The loop still
  calls only `validate()`, so `tools.json` edits made outside `apply()` stay unchecked (rest of #372).
- The helper gate now refuses, for free, what the target's sandbox would refuse on every rollout. A SpreadsheetBench
  target receives `skills/` as a staged text tree defined in its kernel, and the gate did not check it that way:
  - The smoke test imported each skill script (`skills/<skill>/scripts/*.py`) from its file. It now runs the
    candidate's whole skills tree through `helpers.kernel_bootstrap`, as the target does (`skills.<skill>.<script>`,
    from text, in file-name order, no file on disk), and a `call` fixture runs on that module. Before, a sibling
    import with a `sys.path.insert(dirname(__file__))` fallback passed the gate and failed every rollout (a
    hill-climb run spent a full 360-rollout evaluation on one: `No module named 'targets'`), while a relative
    sibling import the target can load was refused. A changed helper that breaks an unchanged sibling is now
    refused too. Other helper files and `cli` fixtures still run from the file.
  - The surface check now applies the adapter's `skills_tree_problems` (no symlink, no gold-looking file name such
    as `answers.py`, only text file types, no two files importing as one module). Before, an HC-2 candidate with a
    helper named `answers.py` passed the gate and all its rung-1 rollouts were refused.
  Deleting a skill script that an unchanged sibling imports is refused as well. New `helpers.skills_loader`: `kernel`
  (default; the documented contract for a skill surface, "preloaded as `skills.<skill>.<script>`") or `file`, for a
  target that runs skill scripts as files (then neither applies). It only matters for a candidate with a `skills/`
  tree: in this repo that is SpreadsheetBench; tau2's helper surface is `tools.py`. The optimizer's self-check uses
  the same config, so it reports the same findings.
- Under `promotion_rule: P2` the proposer now reads the CURRENT champion's own feedback-split (F) trials. Before, it
  read the seed's F trajectories in every iteration: P2 tags a candidate's F trials `<round>__<cid>__<stage>`,
  and the trajectory copier only looked for the bare `<cid>` tag, so it fell back to the seed. The same lookup
  also made the next iteration's failure list empty after an accept ("0 solid / 0 flaky / 0 failing of 0
  tasks"). On an accept, the new champion is topped up to `p2_champion_trials` F trials per task (default 2,
  pooled with its rung trials, fresh seeds; `0` turns it off). That measurement becomes the next iteration's
  traces and failure list. A resumed pooled run pools the champion's F trials over every P2 round.
- `prior_iterations/<cid>/` now holds that candidate's own `trajectories/` on the split the proposer may read
  (F when pooled, else val), next to `PROCESS.md` and `diff.patch`. A rejected candidate's traces show how
  the agent behaved under the failed edit. Confirm and test trials are never copied.
- AO-2 no longer ends a search on hypothesis paperwork: the proposer prompt lists the valid `cluster_ids` (with
  labels); an unknown or empty `cluster_ids`, out-of-cluster `predicted_tasks`, or a missing/unreadable
  `hypothesis.json` is repaired with a warning and the candidate is evaluated (`act.py propose
  --lenient-hypothesis`, passed by the conductor; `ao_strict_hypothesis: true` restores the refusal); such
  refusals and the size rule no longer count toward `ao_max_idle_proposals` (a runaway guard of 5x that many in
  a row remains).
- AO-2 proposer and merge jobs now receive the project's own `optimizer/INSTRUCTIONS.md` (its benchmark facts
  and constraints) as a delimited section of the job prompt, as the hill-climb path and the agent host already
  did; template placeholders are dropped and the section is capped at 6 KiB. `ao_project_instructions: false`
  turns it off.
### Added
- **HC-2/AO-2 gain fixes (search-time diagnosis)**: `hc2_broad_slot` (one proposal per round sees the failing
  traces of ALL clusters), `hc2_cross_traces` (cluster slots also see traces of the other clusters; the
  "address only the cluster below" instruction is gone), `hc2_merge_survivors` (positive-screen candidates of a
  round are 3-way merged into one candidate of the next), `hc2_cheap_accept` (accept on the rung-2 screen and
  validate the accepted chain once on C at the end; default off), and `num_trials` honoured by every P2 stage
  (rung sizes are tasks, each run `num_trials` times; control, incumbent draws and confirmation get at least
  that many per task). AO-2: proposals are bounded to one round by default (`ao_pipeline: 1`), near-duplicate
  proposals are refused (`ao_diversity_threshold` 0.6), the derived plateau stop is gone (only an explicit `ao_plateau_n` stops a run early).
### Changed
- The default optimizer `INSTRUCTIONS.md`, the capability skills and the AO proposer prompt ask for the edit with
  the largest expected reward gain on the whole task distribution (REAL and GENERAL), drop the
  SAFE / narrowest-lever / "never loosen" framing and the demand to run what the sandbox cannot run, and apply the
  tools.py checklist to code surfaces only.
### Fixed
- `helper_smoke` no longer rejects helpers that import numpy, pandas or openpyxl (`import ctypes` opens the
  interpreter's own handle, which fired the `ctypes.dlopen` audit event).
- `P2Evaluator.plan_round` degrades the incumbent's F top-up before reporting a round unfundable (after a
  promotion the new incumbent has few F draws; the full top-up used to end the search with up to 40% of the
  budget unspent).
- The derived AO-2 plateau rule reduced to `spent_frac >= floor` while no champion existed and stopped every
  unaccepted search at 41% of the budget; it is removed.
- **Deterministic helper code in editable surfaces (opt-in)**: spec `helpers.enabled` (or
  `CAPEVOLVE_HELPERS=1`) and `surface.executable_dirs`. Adds `cap_evolve.helpers` (surface manifest,
  lint, kernel bootstrap of skills, `@candidate_helper` fault tag, per-task reward variance) and the
  pregate stages `helper_surface`, `helper_lint` and `helper_smoke` (import, two deterministic runs on
  recorded-trace fixtures, writes only to declared outputs, no network, no gold; a failure costs 0
  rollouts). The SpreadsheetBench adapter runs only the current candidate's `skills/*/scripts` once, as text,
  in the rollout's own kernel (modules `skills.<skill>.<script>`; nothing mounted), appends each SKILL.md to
  the system prompt and resolves a `{skills_root}` token; a helper's own crash is tagged `error_kind=candidate` (every helper function re-raises with a
  `CANDIDATE_HELPER_FAULT` marker that survives IPython's traceback formatting). The kernel records the inputs of
  helper calls that returned; only `feedback`/`train` rollouts of the parent become smoke fixtures, never confirm or test.
  The tau2 airline adapter tags `@candidate_helper` faults the same way, and `skill-package` validation treats
  risky imports as errors and validates a nested `skills/` root while helpers are on. Off by default: v1 runs are
  unchanged. See `skills/algorithms/agent-optimize/references/helpers.md` and
  `templates/adapters/spreadsheetbench/SEED_V2.md`.
- **Opt-in measurement switches for the acceptance gate** (#755, #758, #759): spec keys
  `gate_footprint`, `gate_min_coverage`, `gate_coverage: joint`, `errored_trial_policy: fail|drop`,
  `confirm_fresh_only`, plus step-event fields `delta_full`, `delta_masked`, `se_full`,
  `se_masked`, `joint_coverage`. Absent keys change nothing. `errored_trial_policy: fail` counts
  trials tagged `Rollout.metadata.error_kind = "candidate"` as reward 0 (the SpreadsheetBench adapter
  tags its unusable-template error as `candidate` and provider/sandbox failures as `infra`); one
  rule applies to baseline, candidates, resume, `gate_check` and finalize, and a run logs how many
  trials were reclassified (and warns when it is 0).
- **Rule P promotion** (opt-in): `--promotion-rule` and `--promotion-{k-se,n-conf,dmin,z-conf,min-coverage}` on
  hill-climb, skillopt and gepa, set from the spec keys `promotion_rule` and `promotion_*`. Off by default.
  Under rule P the harness forces `footprint_gate=False` and `mode=paired`.
- **Screen accounting** (`cap_evolve.screen_accounting`): seeded screen/control construction and
  Horvitz-Thompson estimates, recorded alongside the screen so a screened gate's decision can be audited.
- **`optimizer.ablation.history` / `CAPEVOLVE_HISTORY`** (default on): turning it off withholds the
  LEDGER / JOURNAL / RUNMAP / prior-iteration / insights files and the currently-passing block from the
  proposer. It changes only what the proposer sees; gate, evaluator and scoring are untouched.
### Changed
- **Intentional default change: SpreadsheetBench runs now use a gold-free agent view**
  (`SB_AGENT_VIEW=1`, #782). The gold answers were readable by the optimizer through the shared sandbox
  mount; the agent now sees only a view without them, and scoring reads gold from the data directory. The
  old behaviour needs `SB_AGENT_VIEW=0` together with `SB_ALLOW_GOLD_IN_MOUNT=1`; `SB_AGENT_VIEW=0` alone
  is refused.
- **`cap-evolve run` now forwards `gate_no_regression` and `gate_max_broke`** from the spec to
  hill-climb, skillopt and gepa (`--no-regression`, `--gate-max-broke`). Before, those flags existed
  on the algorithm scripts but the CLI never passed them, so a spec could not enable them. Both are
  off unless the spec sets them, so existing specs behave as before; a spec that already carried
  either key (previously ignored) will now take effect.
### Fixed
- **Leaked dashboard servers exhausted the port range, so a run got no live dashboard at
  all** (#628). Every run spawned a new server on a new port and none ever exited, so 25
  orphans filled `[7878, 7903)`. The launcher now reuses a server that already serves the same
  base dir with the same dashboard code, scans 100 ports instead of 25, and, only when the
  range is full, reaps a listener that is provably dead: it identifies itself as a cap-evolve
  dashboard over `/api/health`, reports its pid, and serves a base dir that no longer exists.
  It never kills anything ambiguous. A bound dashboard prints a banner with its URL and the
  base dir it serves.
- **The dashboard's Process tab was empty (a 404) in every static export** (#525). Two defects,
  both needed to break it. The iframe loaded `/api/runs/<id>/process-html`, a route only the
  live backend has; on GitHub Pages the absolute path resolved outside `/cap-evolve/`. And
  `export_static` never shipped the page: the run's `dashboard.html` only reached the bundle
  through the generic `/file` dump, cut at 256 KiB (1.3 MB on run 36175707483). The exporter
  now copies `dashboard.html` unchanged to `data/runs_<id>_process_html.html` and sets
  `capabilities.process_html` from what it wrote, not from what the run dir had. In static mode
  the panel fetches that file from the data base and renders it through `srcdoc`, so it also
  works under a live `?dataBase=` on raw.githubusercontent.com, which serves `.html` as
  `text/plain`. The live backend (a local `cap-evolve dashboard`) is unchanged: it still loads
  the `/api/*` route directly. Forward-only: bundles already published keep their old UI.
- **The gate accepted candidates that destroyed previously-solved tasks, and its own record
  said nothing about it.** Acceptance is decided on the MEAN paired Δ, so a candidate that
  TRADES tasks — fixing some, breaking others — passes whenever the net is positive. That is
  not a bug in the statistics; it is that nothing forced the trade-off to be looked at.
  `r3_decide` was accepted in run 36175707483 and became the champion with its own gate notes
  reading "BROKE vs both controls `[33722]`" — so the accept was booked *knowing* it had
  destroyed a task against both concurrent controls, and that sentence existed only in the
  agent's prose. On the 280-task sealed test split that champion scored 0.764 against the
  seed's 0.632, a real and large gain, but the composition was **54 improved / 17 regressed /
  209 unchanged** and every regression sampled went **1.000 → 0.000** (`60-7`, `384-4`,
  `82-38`, `183-8`, `192-22`, `387-16`, `524-31`, `560-12`, `45635`, `48643`). A 40-task val
  split structurally cannot see a 17-task trade on a 280-task population, so this recurs
  silently on every `full_verified` run. The signal was never missing: `_candidate_task_impact`
  has always computed broke/fixed for `LEDGER.md` and the journal RESULT stamp. It simply never
  reached the `step` record that every other consumer reads — and the dashboard's own
  fixed/broke columns read `val_per_task.json`, a file nothing in this framework writes, so
  they were empty on every real run. Three changes, none of which touch how Δ̄ or SE are
  computed: the classification moves into one shared `harness.movement` (the same rule the
  ledger publishes, the same `2·SE` per-task bar, and the same "no valid trial on either side
  ⇒ DROPPED, not broke" rule that exists because a Docker Hub 429 storm once produced
  `paired Δ̄=-0.6400` out of infrastructure); `gate.decide` now RECORDS `broke`/`fixed` plus
  counts on the decision and on the step event, through both engine gate call sites
  (`run_step` and gepa's `_full_val_gate`, which deliberately does not route through it) and
  through agent mode's `gate_check` → `round.py` table → `commit.py`; and the suite report grows
  a `traded` column (`+3 fixed / -1 broke`) plus a prose line naming every accepted candidate
  that broke something. `gate.decide` is now a thin wrapper whose statistics live untouched in
  `_verdict`, so "the default decision did not move" is structural rather than a claim —
  pinned by a 20-case fixture captured from the previous gate covering all four modes, both
  SE-collapse strict fallbacks, the paired SE floor and the low-coverage indecisive guard.
- **Added, off by default: `gate_max_broke`** (`--gate-max-broke` on `hill-climb`, `gepa` and
  `skillopt`, alongside the `--no-regression` it sits next to) — at most N broken val tasks, or
  the candidate is rejected with a reason naming the ids. Unset is today's behaviour exactly.
  Deliberately NOT auto-reject: on a 40-task val split with SE ≈ 0.079 a hard no-regression
  rule rejects nearly everything and would often be noise-driven — these runs show tasks
  flipping 1.0 → 0.0 between two BYTE-IDENTICAL control replicates. Measure and surface
  always; veto only when asked. The knob only ever subtracts (it cannot turn a reject into an
  accept) and never touches an `indecisive` verdict, and a source-walking test asserts every
  `gate_mod.decide` call site hands it the movement, because a veto that reaches the gate with
  an empty list rejects nothing and says nothing — strictly worse than not existing.
- **The `>>> plan:` rollout projection called a floor an "upper bound", and in agent mode that
  floor was 45% of what the run actually spent.** The line exists so an over-budget dispatch is
  visible in the first minute rather than at the 24h `timeout-minutes`, but its model
  (`per_val + iters*per_val + 2*test*trials`) described only the rollouts every algorithm pays
  for. Run 36175707483 (`agent-optimize`, `iterations=8 trials=1`, val 40 / train 80 / test 280)
  printed **920** and spent **1,943**: the model is exactly right about what it models — seed +
  candidate val evals 360, finalize 560 — and silently omitted 1,023 rollouts the agent buys
  itself, namely two null-control replicates per round (640), train-split diagnostics (240),
  cheap subset screens (103) and one `grow` replicate (40). The deterministic path was wrong in
  the other direction *and* the same one: run 36261022325 (`hill-climb-all`, `iterations=1`)
  printed **640** and spent **440** — over by 280 because the model assumes `finalize` always
  scores test twice, when nothing was accepted so `best == seed` and it scored one capability;
  under by 80 because the baseline also evaluates the **train** split, which it modelled nowhere
  and which on that split holds twice as many ids as val. A projection that is 45% of reality in
  the mode the suite mostly runs cannot do the one job it has, and labelling it an upper bound
  invites exactly the dispatch it was added to prevent. It now prints a **range** and names both
  ends: the floor is baseline val + the baseline's train eval (over the train split's own id
  count, and omitted when the train ids *are* the val ids — the dedup in
  `harness._baseline_train`) + one val eval per booked iteration + **one** finalize pass; the
  upper end adds the second finalize pass and, under `agent-optimize` only, a per-round allowance
  for what the agent buys and the deterministic path never does — 2 null controls, one more
  val-sized eval (a `grow` replicate, a re-run diagnostic) and a subset screen. Against the two
  runs above that prints `720-2040` (actual 1,943) and `440-720` (actual 440, which the floor
  now hits exactly). The coefficients are a judgement call sized off those runs, so the claim is
  deliberately the weaker one: the range CONTAINS what the run spends, it does not predict it.
  Still advisory, still one line, still printed only once the split is resolved so the numbers
  come from the real partition — it reports, it never refuses, because a deliberate long run is
  legitimate. The two actuals were counted off the runs' event logs keyed by `(tag, split)`, not
  by tag: `seed` is evaluated on both val and train under one tag, so keying by tag alone drops
  one entry and double-counts the other, which is what produced the 2,023/480 figures first
  published on the issue.

### Fixed
- **`Stop live snapshot poller` could hang for tens of minutes, hiding the failure it was
  cleaning up after and holding the runner for up to a day.** In run 36304767214
  (`full_verified / spreadsheetbench`) "Setup runner env" failed ~3 minutes in, so "Start live
  snapshot poller" and "Run suite" were both *skipped* — and the stop step, the only one with
  `if: always()`, was still `in_progress` 20+ minutes later. The poller had never started, so
  there was no process to kill and no `live/` dir to delete; the step hung because it called
  `live_push.sh --cleanup` unconditionally, and cleanup clones the `benchmark-history` branch —
  whose tip is ~1.4 GB across 24k files, and grows with every recorded run — with no bound on
  the clone, the push, or the three retries around them. That cost twice: GitHub serves no step
  log until the job ends, so the "Setup runner env" error was unreachable for as long as the
  hang lasted and was discarded when the run was cancelled to force the flush, and the step
  inherited the job's `timeout-minutes: 1440` (sized for a 912-task suite) on an `ibm-vpc`
  runner that serves one leg at a time, so anything queued behind it could have waited 24h.
  Three bounds now, innermost first: `--cleanup` takes the poller's pidfile as an argument and
  returns immediately when it is absent — no pidfile means the poller never ran, so there is
  nothing to clean up; every git call runs under a wall-clock cap (`LIVE_PUSH_GIT_TIMEOUT`,
  60s) with `GIT_TERMINAL_PROMPT=0`, so neither a stalled transfer nor a credential prompt on a
  tty-less runner can wedge it; and cleanup takes one attempt rather than three, which keeps its
  worst case (~2min) inside the `timeout-minutes: 3` the step now declares. The step timeout is
  only a backstop, deliberately: a step *killed* by `timeout-minutes` is a failed step, and a
  failed best-effort cleanup must not fail a job — so the inner bounds are the ones meant to
  fire, and a cleanup that gives up still costs exactly one `::warning::`. The kill moved out of
  the workflow's inline shell and into `live_push.sh`, where it happens before the delete (a
  surviving poller can push its `live/` dir straight back) and where pytest can reach it. The
  bound is not free: a `--depth 1` clone of a 1.4 GB branch can legitimately need more than 60s,
  so cleanup will now sometimes give up and leave a stale "Running now" row on the benchmarks
  page. That is the intended trade — the branch's size is the real problem, and a cleanup that
  cannot finish is worth far less than a runner that is never held hostage by one.

### Fixed
- **The provider preflight probe had no retry, so one transient upstream stall killed a whole
  dispatch before any work started.** `ci_setup.sh`'s `probe_model` fired a single
  `curl -sS -m 60`; runs 36259218074 and 36297602993 both died in "Setup runner env" at exactly
  60s with `RITS probe ... failed (HTTP 000000)` and the log's two stated causes ("lite-rits may
  be down", "this model id is not in its scraped rits.json") were both false. Diagnosed by hand
  on skillberry-1 minutes after each: the container was up with zero restarts, `/health` and
  `/v1/models` answered 200, and a real completion answered **200 in 1s** on one day and **200 in
  6s** on the other. A refused connection returns instantly, so the probe had *hung* — an
  endpoint whose own good answers vary 6x cannot be judged by one shot, and a re-dispatch 20
  minutes later passed preflight and ran to completion. The probe now retries only plausibly
  transient outcomes — `000` (connect failure or timeout) and `5xx` — 3 attempts with 5s/15s
  backoff, logging every attempt so a transient that heals stays visible, and naming the attempt
  count plus the last observed code when it finally gives up. Definitive answers are unchanged
  and still abort on the FIRST response: `429` + `budget` (over budget), `not allowed to access
  model` (entitlement refusal) and any other `4xx` — retrying those would burn the backoff to
  reach the same conclusion and make a decision read as flakiness. Worst-case wall time does not
  grow: the per-attempt timeout drops to 25s and a total 60s deadline refuses an attempt that
  could not finish inside it, so three instant failures cost ~20s of backoff and a hung endpoint
  stops at 55s instead of 95s. Both roles are still probed concurrently, so the worst case is
  still one probe, not two. Also fixed en route: `-w '%{http_code}'` already prints `000` on a
  connect failure, so the old `|| echo 000` fallback concatenated a second one — that is where
  the mystifying `000000` came from.

### Fixed
- **The entitlement check compared CI aliases against wire model ids, blocking every benchmark
  dispatch with a gateway model.** #536 renamed the dispatch ids to `ibm-ete-int/…`, `ibm-ete/…`,
  `ibm-rits/…` and added `resolve_provider.sh` to rewrite each alias into the id the provider
  answers to. The completion probe used that rewrite; the entitlement check did not — it passed
  `PF_AGENT`/`PF_OPTIMIZER` straight to `check_models.py`, which compares against the gateway's
  `GET /models` listing. That listing uses wire ids, so every `ibm-ete*` model looked unserved:
  `optimizer model 'ibm-ete-int/aws/claude-opus-5' is NOT served by this gateway (prefix
  mismatch)`. The default optimizer is `ibm-ete-int/claude-opus-4-8`, so a dispatch with no
  inputs failed too — run 36300445911 died there, and it was the only benchmark dispatch since
  the rename. A new `wire_model` does the rewrite **alone**, with no credentials required (which
  is why `resolve_provider` could not be reused — it aborts without the provider's secrets), and
  `resolve_provider` now delegates to it so the probe and the entitlement check cannot disagree
  about what the wire id is.

### Fixed
- **`SB_EMPTY_SEED` left 72% of the capability in place, so every "no-skill control" it produced
  was mislabelled.** The flag blanked `prompt.md` (965 bytes) and left `task_template.md`
  (2,453 bytes) untouched. It was correct when written in #281, where `prompt.md` was the whole
  capability; **#282 — the very next PR — made `task_template.md` optimizable** and the flag was
  never revisited. #282's own rationale was that "~60% of the text the agent reads" had been
  frozen in code, which is precisely the fraction the no-skill flag then missed. Run 36261022325
  was dispatched as a no-skill control and actually measured *no system prompt but keep the full
  tuned task template* — and that surface is the more load-bearing of the two (in the smoke run
  the same knowledge scored 0.600 on `task_template.md` versus 0.511 as `prompt.md` prose, and
  the `full_verified` champion was a `task_template.md` edit). Its 0.668 must not be quoted as a
  no-skill baseline. The flag now clears both surfaces, asymmetrically and deliberately:
  `prompt.md` is **blanked** (empty means no system message; a missing file would fall back to
  the adapter's built-in default and measure that instead), while `task_template.md` is
  **removed** (a shipped file overrides the built-in `_TASK_TEMPLATE`, so blanking it would hand
  the agent an empty user message and score every task 0). A new guard enumerates the capability
  files the adapter actually reads and fails if the flag does not handle all of them — the test
  #282 would have tripped.

### Changed
- **`benchmark-history`'s `benchmarks.json`/`meta.json` are no longer committed to git — they're
  rendered fresh from `records/` at GitHub Pages deploy time instead.** That aggregate over every
  run ever recorded was being rewritten in full and committed on every completed run/leg
  (~126-129 times), making it responsible for 69.6 of the branch's 73.7 MiB compressed size — an
  O(n²) cost in total run count, versus `records/`'s O(n). `.github/workflows/pages.yml` now
  clones `benchmark-history` and runs `ci/benchmarks/lib/record.py aggregate` against its
  `records/` on every deploy, the same deploy-time-render pattern already used for
  `skillsbench-history`. `site/benchmarks.js` fetches the result same-origin instead of via
  `raw.githubusercontent.com`. **A push to `benchmark-history` is no longer enough to update the
  live page on its own** — a manual publish (see `ci/benchmarks/PUBLISHING.md`) now also needs a
  `pages.yml` `workflow_dispatch` to render it. The live-watch feed and per-run frozen UI
  snapshots read unrelated data paths and are unaffected. See #532/#533.

### Fixed
- **A blank-`trials` dispatch of a whole-set tier was guaranteed to be killed by the job
  timeout.** `NUM_TRIALS` defaulted to 10 on every non-smoke tier, which plans 22,790 rollouts
  for `full` (91 val / 639 test) and 10,000 for `full_verified` (40 / 280) — roughly 167h and
  73h at the measured 2.28 rollouts/min, against `timeout-minutes: 1440`. It also contradicted
  the cost model both tiers' READMEs publish, which quote `trials=1` (2,279 and 1,000). The
  whole-set tiers now default to **1 trial**; smoke keeps 3, `pilot` keeps 10, and an explicit
  `trials` still wins on every tier. This is not a loss of rigour — task count, not trials,
  dominates the noise (val SE 0.158 at 10 tasks x 3 trials vs ~0.079 projected at 40 x 1), and
  `grow.py` exists to buy replication only for candidates that look promising. `run_suite.sh`
  now also prints the planned rollout count next to the split it was computed from, so an
  over-budget dispatch is visible in the first seconds of the log instead of at hour 24.
- **`optimizer_usd_per_iter`'s `"0"` default made every spend ceiling unreachable.** In a
  GitHub `||` chain only the EMPTY string is falsy — `"0"` is truthy — so the input always won
  and `${{ inputs.optimizer_usd_per_iter || (matrix.tier == 'smoke' && '50' || '0') }}` could
  never reach its own smoke branch. Smoke's $50/iteration cap was dead code, and since `0`
  means *unlimited* (`run_suite.sh` omits the spend clause from the derived agent-mode
  `stop_condition` entirely at 0) every blank dispatch ran with **no dollar ceiling** — on run
  35861572021 the operator had to pass the cap by hand to bound an Opus 5 agent loop. The
  default is now `""`, so blank means "the tier default" ($50 on smoke, unlimited elsewhere,
  unchanged) while an explicit `0` still disables the cap deliberately. This is the rule
  `iterations`/`trials` already followed and that `test_an_explicit_iterations_dispatch_reaches_smoke`
  documents; a new test pins it for **every** input in the file, so the next one added cannot
  repeat it.
- **An agent-optimize wave of parallel siblings silently spent the whole `iterations` budget.**
  The derived `stop_condition` defines a round as "one candidate taken to a full-val gate
  decision", so siblings gated together each consume one — but nothing said so, and the very
  next clause reads as encouragement to go wide ("Use every round the budget allows"). On run
  35861572021 (`iterations=3`) the agent proposed three siblings in one wave, booked all three
  rounds, and finished with none left — having produced a clear result it could not act on: the
  same knowledge scored 0.511 on the `prompt.md` prose surface (with two task regressions) and
  0.600 on `task_template.md`, with the composition between them at 0.556. The obvious next
  round, re-testing the winning surface alone, was unavailable. The briefing now states that
  siblings each cost a round and asks the agent to keep rounds in reserve for what a wave
  shows; the `iterations` input description now says what one iteration buys in each
  orchestration mode. No change to the accounting itself — `iterations` still bounds gate
  decisions, which is what bounds cost and what `spend.py`/`grow.py` reason about.

### Added
- **`full_verified`: a tier on a benchmark's verified/curated re-release — for SpreadsheetBench,
  the verified 400-task set that recent work actually reports on.** The tier name is deliberately
  generic rather than count-bearing (`full400`), so any other benchmark that gains such a release
  reuses it instead of inventing a name that goes stale when upstream re-cuts the set. The task
  count is asserted by the tier's tests, not encoded in its name. `full` runs the original 912-task set; WikiSkill (arXiv
  2608.27454v1) Table 6 reports SpreadSheet as Train **80** / Val **40** / Test **280** — 400
  tasks at exactly 2:1:7 — and states its splits are "strictly matched with prior work
  (Yang et al., 2026 [SkillOpt]; Alzubi et al., 2026 [EvoSkill])". So every baseline number in
  that paper is on 400 tasks, and no `full` result can be placed beside them. 80/40/280 also
  **confirms the 2:1:7 reading** `full`'s split was already built on, which retires the
  `--ratios 4,1,5` hedge. The new tier is a separate download (`SPREADSHEETBENCH_VARIANT=
  verified_400`), a committed 80/40/280 split from the same seed-42 generator `full` uses, and
  `SB_SCORING=hard` with a pristine seed. It runs only when named (`tier=full_verified`), for cost
  rather than honesty reasons: `tier=all` already launches `full` at ~2,279 rollouts/seed, and
  full_verified is 1,000 — **~44%** of it, which is what makes the paper's 3-seed protocol affordable.
  New `utils/make_full_verified.py` generates the tier from the fetched archive and refuses to run
  against the wrong one.

### Fixed
- **A whole SpreadsheetBench variant scored 0.000 on every task, with no error anywhere.** The
  adapter hardcoded `for idx in (1, 2, 3)` and the 912 set's `_input`/`_answer` filenames. The
  verified 400-task release grades **one** case per task, named `1_<id>_init.xlsx` /
  `_golden.xlsx` (and five tasks ship bare `initial.xlsx` / `golden.xlsx`), so pointing the
  adapter at it failed three ways at once: case 1's answer resolved to a nonexistent
  `_answer.xlsx` so even a perfect solve mismatched; cases 2 and 3 were missing and scored 0;
  and `hard = all(test_results)` was therefore 0.0 for all 400 tasks. The mount-readability
  probe globbed `*/*_input.xls*` and silently matched nothing, disabling the very guard that
  exists because an unusable bind mount once cost $77 and ~3h at 0.000 (run 30691123806). This
  is the shape of failure that looks like a bad prompt and is not. The case list now comes from
  disk (`_case_indices`, floored at `[1]` so a broken task dir stays an honest missing-file miss
  rather than `all([]) is True`), `_resolve_case_file` knows both naming schemes while keeping
  the 912 set's `.xlsm`/stray-space quirks, the probe globs every layout, and the prompt's
  "OTHER GRADED COPIES" paragraph states the real count and vanishes when there is only one.
  Corollary worth having: with a single graded case `soft` and `hard` coincide by construction,
  so a `full_verified` number is directly comparable to a published native-hard score with no caveat
  about which metric is quoted.
- **Four tasks in `full`'s sealed test split were unwinnable, and nobody knew.** Reading the
  case count off disk turned up an upstream defect in the 912-task set itself: `43026`, `46444`
  and `4714` ship ONE test case, `52964` ships two — and all four are in the **test** split. The
  old hardcoded `(1, 2, 3)` scored their absent cases as misses, so at `SB_SCORING=hard` those
  four tasks scored 0 in every `full` run to date no matter what the agent produced, and at
  `soft` they were capped at 1/3 and 2/3. They are now graded on the cases that exist.
  **This shifts `full`'s numbers**: up to +0.63pp on the sealed test score (4 of 639) and
  +0.44pp on the whole set, from the fix alone and independent of any prompt change. A new
  `full` result is therefore very slightly optimistic against older `full` rows on the
  benchmarks page — the old denominator was too harsh, not the new one too kind.
- **One verified-400 task could never score, from a digit typo upstream.** Task `42930` ships
  its golden as `1_43930_golden.xlsx`, and `43930` is not a task id in any release. It is the
  only such file among the 400. `_resolve_case_file` now accepts a uniquely-matching
  `*_<kind>` file within the task's own directory as a last resort — uniqueness being the
  safety property, since two candidates would mean guessing which one grades the task. Verified
  end to end: all 1,312 tasks across both datasets now resolve every graded file they claim.
- **A `full_verified` run would have been invisible on the benchmarks page while it executed.**
  `site/benchmarks.js`'s `JOB_RE` matched the tier as `[a-z][a-z0-9-]*` — digits but no
  underscore — so `full_verified / spreadsheetbench` did not match and the run would get no
  entry in the "Running now" panel and no "Open UI" link. That is precisely the `pilot`-tier
  incident the matcher's own comment documents, about to repeat for the first tier name with an
  underscore in it; `test_site_live_panel_tiers` caught it on the rename. The class now admits
  underscores, and every `TIERS` x `BENCHES` job name is asserted to match.

### Changed
- **Tiers are documented as suite dimensions, not as features of one benchmark.** The shared CI
  files had drifted into explaining tiers in spreadsheetbench's terms: the dispatch combobox's
  help text described `full_verified` as "the 400-task set recent papers report on", the
  planner's comments quoted "~2,279 rollouts/seed", the job-timeout rationale cited "912 tasks",
  and the suite README restated one benchmark's dataset variants, split sizes and concurrency.
  Every operator of every benchmark reads that combobox, and the second benchmark to populate
  `full_verified` would inherit documentation that is simply wrong for it. All of it is now
  generic and points at `ci/benchmarks/<bench>/README.md` for per-benchmark sizes, datasets,
  splits, turn budgets and costs; the tier list no longer names which benchmarks populate which
  tier, since that is exactly the set of `<bench>/<tier>/tasks.json` files the planner reads.
  Benchmark-specific wiring stays where it belongs — inside the `<bench>)` arms of the shared
  shell libs, and under `ci/benchmarks/<bench>/`. `test_tiers_are_benchmark_agnostic` enforces
  the split: generic files may not name a benchmark on a tier line, may not state any single
  benchmark's data or cost facts, and the shell libs may only reference a tier inside a
  per-benchmark arm. Nothing was lost in the move — `rfe-creator`'s cost figure was already
  documented more precisely in its own README.
- **The smoke tier's tasks are now part of `full_verified`, and a dropped task is now an error.**
  Smoke is the cheap signal guarding the tiers we report, but its 10 tasks were an arbitrary draw
  from the 200-task sample: only **3 of 10** were in `full_verified` at all, and 2 of those 3 sat
  in that tier's sealed test split. That is precisely how the verified-release scoring bug
  survived — smoke ran three graded cases on `sample_200` and passed green while `full_verified`
  would have scored 0.000 on all 400 tasks. Smoke is now drawn deterministically (seed 42) from
  `sample_200 ids` INTERSECT `full_verified TRAIN ids`, so all 10 are in the reported roster and
  **none** touch that tier's selection or sealed-test splits, with both instruction types kept
  represented (6 Cell-Level / 4 Sheet-Level). New `utils/make_smoke.py` generates it. Smoke
  deliberately stays on `sample_200`, which keeps cheap coverage of the THREE-graded-case path
  `full` and `pilot` depend on — so smoke tasks are part of `full_verified` by **id**, not by
  content. Only 5 of the 17 candidates also avoid `full`'s sealed test split, so 5 of the 10
  overlap it (4 did before); widening the pool reaches just 9 of 10 clean, which is not worth
  touching a second reported split for.
- **A requested task absent from the dataset no longer shrinks the run silently.** `_load_dataset`
  filtered to `SPREADSHEETBENCH_TASK_IDS` and complained only when NONE matched, so a tier listing
  10 ids of which 3 were absent ran 7 and looked healthy — `assert_run.py` checks the
  infra-failure *fraction*, not the task count, so there was nothing to notice. Survivable while
  every tier's roster came from its own dataset; not survivable now that smoke's roster is derived
  from a DIFFERENT archive's roster. It now raises and names every missing id.
- **A gate that never ran was published as a gate that decided nothing.** On run 33492876620
  round 3 the whole round table came back with `reward`, `gate_delta`, `gate_threshold` and
  `verdict` `null` for all three candidates *and* for the control, `control_replicates: []` and
  `evidence_bar: null` — while `eval_rc: 0` and all 100 rollouts sat on disk, fully scored. The
  round was booked anyway, and only the driver noticing by hand kept a garbage verdict out of
  the ledger. Three things had to line up: `round.py`'s `--mode` had no `choices=` at all, so
  argparse accepted `--mode val` (the caller meant `--split val`, which is the default and a
  no-op); `gate_check.py` *does* validate `--mode`, so it exited 2 with empty stdout; and
  `_gate` caught the `json.loads` failure and returned `{"error": ...}` — a dict with every
  verdict key **missing**, which the caller `.get()`s into `None`. A row that reads "this
  candidate did not move" for a candidate nothing judged is the most expensive kind of wrong
  this script can be. Fixed at all three levels: `--mode`'s `choices=` is now imported from
  `gate_check.GATE_MODES` rather than repeated, so the two cannot drift apart again; `_gate`
  raises `GateCheckFailed` on any non-zero rc, which also closes the **second** path to the same
  silent table — the two `return 2` branches in `gate_check.py` print well-formed JSON, so
  `json.loads` *succeeded* on them and `_gate` never noticed it had failed; and
  `assert_rows_were_judged` refuses to publish any row with no reward whose evaluation
  succeeded, as a backstop independent of the cause. The one case where a missing verdict is
  honest is preserved: a candidate whose own **evaluation** failed has no rollouts to gate, so
  `gate_unless_eval_failed` keeps that row in the table carrying its `eval_rc`/`eval_error`
  instead of killing the round — a real infrastructure failure stays a report rather than
  becoming a crash.
- **A live run was reported as `failed` for as long as it was scoring its baseline.** Run
  33492876620's live snapshot showed a red `failed` badge, "no baseline and no candidate was
  ever evaluated" and `0s elapsed` on a smoke-spreadsheetbench job that had been healthy and
  working for 37 minutes. `_derive_status` decided "nothing has been scored" *before* reading
  the clock, so every snapshot taken between `splits` and the first `baseline` event — the
  whole baseline, minutes on smoke and hours on the full tier — announced an outcome the run
  had not reached. Three fixes, all of them making the reducer state only what the log
  supports: (1) freshness is read first, so a moving log with nothing scored yet is `running`
  and says *why* ("the seed's baseline is still being scored"); (2) `evaluate_candidate` now
  brackets itself with an **`eval_start`** event (split, tag, task/trial counts, rollout
  count), because an evaluation is the longest silent stretch in a run and until now that
  silence carried no evidence at all — an open `eval_start` gets an 8-hour staleness window
  instead of 45 minutes, and a run that dies inside one is `interrupted` ("scoring the seed on
  the val split (10 rollouts) and never returned"), never `failed — nothing ran`; (3) a live
  run's `elapsed_seconds` is measured to *now* rather than to its last event, with a new
  `elapsed_open` flag so the header renders "9m 17s elapsed **so far**" instead of a false
  total of `0s`. The Δ-val KPI also stopped blaming "a zero baseline" for a null relative %
  when the real reason is that no baseline exists yet.

- **Review follow-ups (PR #399).** Three findings from code review, all in the agent-optimize
  host: (1) `_CODE_SUFFIXES` was a 14-entry allowlist, so a capability whose code is C, C++, C#,
  PHP, Swift, Kotlin or Objective-C was treated as prose and never got the "the form that works
  is a guard in the code" advice — the same silent miss this host was fixed for on `.py`/`.js`,
  relocated to whichever language nobody listed. The set is broadened across scripting, shell,
  compiled, functional and query languages and is now documented as **known-good, not
  exhaustive**, so absence reads as a gap to fill rather than a decision that the language is
  prose. (2) A *declared* capability with no matching skill package was skipped by
  `harness._stage_context` while the payload still said `staged: True`, making
  some-capabilities-missing indistinguishable from everything-staged — while the all-missing case
  had always been loud. The context now carries `guidance_missing` and emits a `::warning::`
  naming the capability, since silently optimizing a surface with no allowed-edit-space brief is
  the exact defect this host was opened to fix. (3) A stray blank line after the concurrency
  guard's `return 2`.

- **The end_turn diagnosis accused a complete run of abandoning work.** Run 32871360361 booked 4
  of 10 rounds, investigated a round-5 lever, judged the residual failure unfixable by the
  surfaces it owned, **sealed test itself**, wrote its report and stopped at 121 of 1650 turns.
  The host told the operator it had "stopped of its own accord … which is what a turn ending on
  outstanding work looks like … a backgrounded job … cannot resume a non-interactive run" —
  the exact defect the warning was written for, on a run that was complete and honest. Two facts
  already in the payload disprove it: `seal == "agent"` (a loop that dies mid-turn leaves the
  host to seal, as run 32814848187 did) and an empty `unbooked_rounds`. The diagnosis now
  branches on both and reports unspent rounds as **under-use** — "it stopped when it ran out of
  edits it trusted, not when it ran out of rounds" — while the foreground explanation is kept for
  the case that actually produced it. The "a candidate may never have been committed" hedge no
  longer fires when the backstop came back clean, since it sent readers hunting for a candidate
  that provably did not exist.

- **A parent-gated round discarded the drift-free comparison it had already paid to measure.**
  Run 32871360361 round 4 gated in `parent` mode: `cand4` at 0.53 against the seed's *stored* 0.38
  = +0.15, bar 0.11 (drift), so 1.4x — marginal. The same round's two concurrent controls both
  read **exactly 0.27**, so the drift-free answer from the identical rollouts is **+0.26 against a
  bar of 0.00**. The 0.11 belongs to *when* the seed was measured, not to `cand4`; parent-mode
  gating understated the effect and inflated the bar simultaneously. Each candidate now also
  carries `control_relative` — the same gate re-run against the concurrently-measured control,
  costing no rollouts since the controls are already evaluated — so where the two comparisons
  disagree, the difference is visibly drift rather than the edit. Reported rather than made the
  default: changing the default gate mode on one benchmark's drift would be a guess about every
  other workload, while an extra comparison is strictly more information and agrees with the
  primary one wherever there is no drift.

- **A reject that overrode the gate was recorded as the gate's own verdict.** `--reject-basis
  gate` is documented as "full-val paired gate ran", and run 32871360361 booked it for `cand2` —
  which `round_i1.json` recorded as `verdict: accept` at +0.19 against a concurrent control. So
  `events.jsonl`, the run's audit record, said the gate had rejected the best candidate of the
  run when the driver had in fact overridden it. Overriding is legitimate — `round.py` leaves the
  decision to the driver deliberately — but misattributing it is not, and provenance is the one
  thing that log exists to get right. `commit.py` now reads the candidate's verdict from the
  persisted round table (possible only because `round.py` stopped leaving stdout the sole copy),
  refuses `--reject-basis gate` when the gate accepted, and offers `driver_judgement` as the
  truthful basis for an override. Every booked decision now carries `gate_verdict` and
  `overrode_gate`, so a divergence is visible rather than lost.

- **A round's verdict could be decided by which control replicate happened to be the
  reference.** On run 32871360361 round 3, two byte-identical control replicates measured two
  minutes apart read **0.32 and 0.20** — a 0.12 gap. The gate reference was whichever carried the
  round-scoped tag (0.20), so `cand3` at 0.37 scored +0.17 and **accepted**; against the other
  replicate it is +0.05 and rejects. Nothing in the table said the verdict rested on that coin
  flip. Each candidate is now re-gated against *every* control replicate — which costs no new
  rollouts, since `gate_check.py` reads what is already stored — and the table reports
  `verdict_by_reference` plus `verdict_stable`. A verdict that flips is downgraded to
  `inconclusive`, because a round that cannot tell an edit from re-measurement has not measured
  anything, whatever the delta looked like against the replicate that happened to be picked.

  For context on why this matters at this scale, the same run's replicate gaps were 0.00, 0.01
  and 0.12 across three rounds: with two replicates the gap is itself a poor estimate of the
  noise, so the stability check — a direct observation rather than an estimate — is the more
  reliable signal.

- **The round table gave the driver two incompatible noise bars, and it rejected the run's best
  candidate on the wrong one.** On run 32871360361 round 2, `cand2` was gated against a control
  measured in that same round (0.24, its replicate 0.25 — agreeing to 0.01) and beat it by
  **+0.19**, three times the `k_se=1.0` threshold. The table also reported
  `noise_floor_from_control = 0.14`, which is the control-vs-**stored**-parent gap — temporal
  drift — and its `reading` said to treat any candidate at or below the floor as no evidence.
  Those are different baselines, so the driver resolved the contradiction conservatively:
  re-derived `+0.05` against the stored best and booked a **reject**, with the note *"round noise
  floor 0.14 > margin"*. A real improvement was discarded because the instrument asked it to
  compare a control-relative delta against a drift-derived floor. The table now reports a single
  `evidence_bar` matched to how the round actually gated — the replicate gap under
  `--gate-against control`, where drift is already cancelled; the larger of the replicate gap and
  the drift under `--gate-against parent`, where every delta carries it — and the `reading` says
  that drift bounds how far the **absolute** rewards can be trusted rather than being a bar a
  concurrently-gated candidate must clear, and explicitly tells the driver not to re-derive a
  delta against the stored parent and reject on that.

- **`round.py` reported the control's reward under the parent's tag, hiding the round's own
  drift.** Line 214 loaded `parent` from `gate_ref` — which under `--gate-against control` is
  the concurrently-measured control — while the output block emitted it with `"tag": best`. On
  run 32871360361 that printed `parent: {tag: "seed", reward: 0.34}` while `baseline.json`
  recorded the seed at 0.38, a discrepancy no reader could reconcile. Not cosmetic: the gap
  between the parent's stored reward and a byte-identical control measured *now* IS the round's
  temporal drift, and on this benchmark the same seed bytes scored 0.24 / 0.44 / 0.38 across
  three runs the same day (sd 0.103, ~3.7x the acceptance bar) — so collapsing the two erased
  the one number that says whether any delta in the table means anything. The table now carries
  `parent` (the candidate being climbed from, read from `best`), `gate_reference` (what deltas
  and thresholds are actually measured against), and `parent_vs_gate_ref_drift` with a reading
  that names it as re-measurement, not progress. `delta_vs_parent` is renamed
  `delta_vs_gate_ref`, because under control-mode gating it never was a delta against the
  parent.

- **Every candidate eval in agent mode could die `ModuleNotFoundError`, and did.** An arm's
  adapter deps are installed into exactly one venv, and `run_suite.sh` runs `cap-evolve run`
  with that interpreter — so on run 32861747778 the baseline scored 0.44 while *every* round-1
  eval (candidate and control alike) crashed importing the adapter, scoring `null` rather than
  zero. CI's `PATH` never contains that venv's bin, and SKILL.md tells the agent to run
  `python "$A/round.py"`, so bare `python` could never resolve to the interpreter that works;
  the run before it had survived on luck, and with no transcript kept not even the luck was
  inspectable. Fixed as a guard rather than as prose — the interpreter that launched the host
  *is* the correct one (`run_suite.sh` invokes `"$PY" host.py`), so its bin dir now goes first
  on the agent's `PATH` and every existing `python …` command in the skill becomes correct by
  construction. The briefing also names it as `$PY` and says not to substitute another
  interpreter, `uv run`, or a fresh venv.

- **A gate too coarse to resolve its own verdict is now refused, not warned about.** The same
  run gated at `--concurrency 100` *after* SKILL.md had told it "do not raise it to buy wall
  clock", and `round.py`'s own table then carried "a verdict from this round can therefore not
  resolve an effect smaller than roughly 0.08" while the run continued and booked decisions
  regardless. This skill's own edit-form rule applies to the skill itself: where the agent has
  the criterion and violates it anyway, the form that works is a guard in code, not a further
  restatement in prose. `round.py` now exits 2 above concurrency 25 — where the measured
  degradation is established — naming the value to use instead, with
  `--allow-high-concurrency` to record the trade deliberately. Refusal, not a silent clamp, is
  already this script's idiom for an incoherent request. The briefing states the concurrency
  alongside `num_trials` and `gate_k_se`, because a number it never states is a number the
  agent picks.

### Added
- **The run now keeps the agent's own transcript.** Four hours of run 32814848187 were
  unaccounted for *and unaccountable*: its 900 metric calls account for every evaluation in
  `events.jsonl` and none fall in the gap, so nothing was being measured — but the only record
  of what the agent itself did was an 800-char `stdout_tail`, which narrows the cause to
  "something hit the 4-hour Bash ceiling" and no further. `--output-format json` cannot close
  that: it returns one result object with the final text and the totals, never the turns. So
  `run-optimizer` takes `--transcript <path>`, and the registry carries a separate
  `transcript_flag` (`--output-format stream-json --verbose`, verified against Claude Code
  2.1.241) used *instead of* `json_flag` only when a transcript is requested — its last line is
  the same result object, so cost and stop parsing are unchanged and the deterministic
  per-iteration path is untouched. `host.py` points it at `$R/host/transcript.jsonl`, beside
  the `driver_prompt.md` it already writes, so the run dir holds both what was asked for and
  what was done. Secret values are scrubbed before the file is written: a transcript records
  tool results verbatim and the run dir is a published artifact, so one `env` the agent
  happened to run would otherwise leak the gateway token. It is published into the uploaded
  dir directly (gzipped), *not* through the UI export: the artifact path is `$OUT/**` while the
  run dir sits elsewhere, and `export_static` caps every file at 256 KiB keeping the FIRST
  chunk — one turn of stream-json is already 17 KB, so the cap would have discarded exactly the
  end-of-run evidence the transcript exists to provide. `terminal_reason` and
  `permission_denials` join the captured stop fields — the latter distinguishes "blocked by the
  tool allowlist" from "chose to stop", which were previously the same observation.

### Fixed
- **An explicit `iterations` dispatch was silently ignored on the smoke tier.**
  `ITERATIONS: ${{ matrix.tier == 'smoke' && '3' || inputs.iterations || '10' }}` put the tier
  pin first, and GitHub's `||` yields the first truthy operand — so dispatching smoke with
  `iterations: 10` ran 3, discoverable only by reading `ITERATIONS` in the job log after the
  budget had been spent on the wrong round count. Smoke is the tier the algorithm itself gets
  iterated on, which makes it the worst one to pin unreachably. `NUM_TRIALS` already had this
  right, including why its input default is `""` (with a non-empty default there is no way to
  tell "asked for 10" from "asked for nothing"); `iterations` now has the same shape, and a
  test asserts the two agree so the next edit to either notices.

- **The hosted agent ended its turn to wait for a notification, and the process exited under
  it.** With the turn budget raised to 600, run 32814848187 no longer ran out of turns — it
  used 78 and stopped anyway, on `subtype: success` / `stop_reason: end_turn`, rc 0. It had
  launched round 2's full-val gate in the background and ended its turn to await word back.
  In a non-interactive run there is nothing to come back to: ending a turn ends the process
  and orphans its children. The gate finished **14 minutes after the agent was gone**, wrote a
  real verdict (`r2_comm_search` val 0.44 vs parent 0.58 → reject) that nobody read, and left
  2 of 3 rounds unspent — while the orphaned evals were still hitting the runner as
  `measure.py` measured the seal. Three changes, none of which restricts concurrency: the
  briefing now states that the *main loop* runs in the foreground and that the turn which
  launched work is the turn that collects it — fanning out subagents or a whole round's evals
  stays encouraged, since delegating the work is not the same as detaching the wait; `round.py`
  persists its gate table under `$R/work/` instead of leaving stdout the only copy, so an
  abandoned round's verdict is evidence rather than a redirect the driver may have skipped; and
  the host reports `unbooked_rounds` — candidates a round gated to a verdict that no
  `commit.py` ever booked — which `spent.iterations` cannot distinguish from a round never
  attempted. It reports rather than books: which decision a verdict deserves is the driver's
  judgement, and booking an accept after `measure.py` had sealed against the old `best_id`
  would turn a visible gap into a wrong headline number.

- **`incomplete` gave turn-budget advice to an agent that was not turn-starved.** One message
  served both stop causes and fit only the first. Run 32733635494 died on `error_max_turns`,
  where "raise `optimizer_max_turns` or lower the round count" was exactly right; run
  32814848187 stopped at 78 of 600 turns, and the same sentence pointed the operator at a knob
  already 7× larger than what the agent used. The diagnosis now splits on the stop cause, and
  reads the agent's own `stop_reason` alongside the harness's `subtype` — the discriminator is
  the former (`end_turn`), while the latter says only `success`, which is why a voluntary stop
  was indistinguishable from a clean finish. `--seal-only`, the path an operator reaches for on
  a run that died mid-loop, reports abandoned rounds too.

- **Agent-mode optimizer cost was reported as $0.00 on every run.** `run-optimizer` nests the
  figure under `cost.total_cost_usd`; the host read a flat `cost_usd`/`usd` and booked `0.0`.
  Smoke run 32733635494 spent **$8.37** (68,432 tokens) and recorded nothing — and because that
  is indistinguishable from the genuinely-unmetered gateway the skill warns about, the wrong
  conclusion was drawn from it twice. A dollar ceiling cannot bind what it cannot see: with 0.0
  booked, `max_usd` and `spend.py`'s dollar predicates were inert for the whole run.

- **The host now says WHY the agent stopped, and refuses to let an unfinished run look
  finished.** `run-optimizer` passes through the agent CLI's termination fields (`subtype`,
  `num_turns`, `is_error`, …) — vendor-neutral, like its cost parsing, and useful to the
  deterministic path too, where an exit code of 0 also covers both "finished" and "hit
  `--max-turns` with work outstanding". The host reports `stop_reason` / `num_turns` /
  `rounds_booked` / `rounds_budget`, and emits an `incomplete` field plus a `::warning::` when
  rounds were left unspent. On the run that prompted this, that state had to be reconstructed
  from a truncated stdout tail.

- **Agent mode was starved of turns.** `optimizer_max_turns` (default 80) is a
  *deterministic-path* unit: there one optimizer invocation means "propose one edit and stop",
  and the harness owns diagnosis, evaluation and gating. In agent mode the same allowance must
  also cover Phase 0, diagnose, the null-control replicates, `round.py` orchestration,
  `gate_check` and `commit.py` — per round. At 240 turns (80 × 3) run 32733635494 bought **1.9
  rounds**: the agent stopped on `error_max_turns` having just evaluated a candidate at val
  **0.530**, the best of the run, and never reached the `commit.py` that would have booked it.
  So it reported 1 of 3 rounds and discarded its best result. The host budget is now
  `max(optimizer_max_turns, 150) × (rounds + 1)` — a floor of 150/round against the ~126
  measured, with the `+1` paying for the work that is not a round (Phase 0 and the seal). A
  raised `optimizer_max_turns` still wins, so the floor is not a clamp.

### Changed
- **`OptimizerContext` gained a public seam, and the agent-mode host now reuses it instead of
  hand-rolling equivalents.** The class docstring already said it exists so "an algorithm cannot
  silently run on a thinner prompt than its siblings"; the host was the one caller that
  re-authored the blocks, and the measured consequence was an optimizer that only ever edited
  prose. Two of those blocks turn out to be exactly the guidance it was missing:
  `harness._CAP_EDIT_SPACE["tools"]` ("HIGHEST-LEVERAGE EDIT: WRITE A NEW CODE-BEARING TOOL …
  a deterministic tool can't be 'forgotten' the way a prompt rule can") and the target-reader
  block ("when the reader is weaker than you, prefer explicit rules, worked examples, and code
  enforcement over terse prose") — the CI agent under test being `aws/gpt-oss-120b`, precisely
  that weak reader.

  New public surface, all additive: `OptimizerContext.from_spec()` (construct from a
  `capevolve.yaml` dict rather than argparse args, resolving the target profile the same way),
  `capability_brief()`, `reader_brief()`, `empty_seed_brief()`, and `render_template()` (fills a
  template's slots for a caller that is not a per-iteration one, blanking only the four
  genuinely per-iteration slots). Plus `specfile.resolve_instructions_file()`, now the single
  resolver for `optimizer_instructions_file` — `cli.py` calls it too, so the rule and its #252
  warning exist once.

  What the host deliberately does **not** reuse is `instructions()`: it renders the
  per-iteration contract ("fix many root causes in this ONE candidate and STOP; the harness
  re-scores you"), which is false where the agent owns the search, the evaluation and the gate.
  The blocks are composed instead. Recorded on the class so the next reader does not "fix" it.

  Net: three hand-rolled duplicates deleted from `host.py` (`_guidance_section`,
  `_arm_instructions`, `_strip_template_slots`), its registry lookup delegated to
  run-optimizer's own `load_registry`, and its code-vs-prose advice removed in favour of the
  shared block that states it better. `empty_seed_brief` also closes a real gap: a no-skill
  control arm (one that blanks the seed to measure "author from nothing") previously got no
  author-from-scratch guidance in agent mode at all.

### Fixed
- **Three ways the agent-mode host was accidentally shaped around one benchmark.** Found by
  auditing it against the repo's other workloads rather than by a failing run:

  - **A project's `optimizer_instructions_file` was silently dropped.** `cli.py` applies that key
    only for `algorithm_name in OPTIMIZER_CONTEXT_ALGORITHMS` (hill-climb / gepa / skillopt), so
    agent mode ignored it. That is dangerous, not merely lossy: one arm uses that file to state
    that the `{placeholders}` in its second editable file are load-bearing and that breaking one
    makes EVERY task score 0 (the agent is never told where to write its answer). An agent that
    never saw the warning could wipe the run's whole signal with an edit that looks harmless. The
    host now reads and includes it — and reports a spec-named path that does not exist instead of
    silently downgrading to generic guidance (the #252 failure mode).

    Included with its **scope stated**, not pasted in: that file is written for the deterministic
    per-iteration optimizer and tells the agent to stop after editing and not to evaluate, because
    there the harness re-scores the candidate. In agent mode the agent owns the evaluation and the
    gate, so an agent obeying that line would never gate anything. Benchmark facts bind; the
    process half is explicitly superseded. Its unrendered `{{SLOT}}` template markers are stripped
    too — the parity test already treats those as a defect on the deterministic side.

  - **Code-vs-prose advice was offered to capabilities with no code.** The briefing told every
    multi-file capability that "a rule the agent violates usually belongs in code as a guard".
    For a two-prose-file capability (a system prompt plus a task template) that sends the agent
    looking for code it does not own — how a prompt-only run once ended up editing `adapter.py`.
    Now conditional on the surface actually containing code.

  - **A large capability would have had every file listed.** A skill-package capability runs to
    dozens of files; enumerating them crowded out the rest of the briefing. Now grouped by
    directory above 20 files, stating the true total and how many are not listed individually,
    and telling the agent to enumerate the rest itself — a bounded listing that never reads as
    the complete surface.
- **The hosted agent now gets the same optimizer read-context as every other algorithm.** Two
  agent-optimize CI runs on a `[system-prompt, tools]` capability edited **only the prompt file**
  across 4 of 4 candidates; the tool code sat writable and unopened in the same candidate dir. The
  cause was not the spec and not the file list. `harness.OptimizerContext` exists so "an algorithm
  cannot silently run on a thinner prompt than its siblings" — it stages each declared
  capability's skill as `./guidance/<cap>/` *and* where the agent natively discovers skills, plus
  the diagnose method, `capability_sources`, and the agent's features reference. The host never
  called it, so the agent had guidance for prose and **none at all** for the tool code beside it,
  and did what it had guidance for.

  `test_optimizer_context_parity.py` had already named this hole in its own docstring:
  agent-optimize "declares none of the context flags and drives its own loop… an algorithm absent
  from [ALGORITHMS] is NOT covered — it can still run blind while this file stays green." It ran
  blind. `host.py` now calls `inject()` with the agent as the optimizer row, and reports whether
  staging succeeded — silently-off is indistinguishable from working while quietly optimizing less
  surface, which is exactly how this went unnoticed.

  Two consequences of reusing that path, both handled: the briefing points at the staged guidance
  (unread guidance is not guidance), and the always-on `CLAUDE.md` it writes opens with "read
  `./INSTRUCTIONS.md` FIRST" — true for the deterministic optimizer, which has one, so the host
  writes the briefing there too (same bytes as the run-dir audit copy) and states that
  `LEDGER.md` / `RUNMAP.md` / `prior_iterations/` belong to the other loop and are legitimately
  absent.

### Added
- **The benchmarks suite can run `agent-optimize`.** Until now `run_suite.sh` hardcoded
  `algorithm_skill: hill-climb`, so the fully-agentic algorithm was unreachable from CI — and
  selecting it by hand would have failed anyway, because it refuses a deterministic invocation and
  nothing in CI could pick up the agent-mode handoff. Three pieces close that:

  - **`scripts/host.py` in the `agent-optimize` skill** — the headless host for agent mode. It
    renders a driver briefing from the spec + handoff (absolute paths, `num_trials`, `gate_k_se`,
    the free-text `stop_condition`, the four primitives every round must go through, and an
    instruction not to ask questions) and delegates the CLI invocation to the existing
    `optimizers/run-optimizer` runner, so registry rows, `{model}` substitution, budget-flag
    mapping, cost capture and the CLI-present hard fail are the ones the deterministic path
    already uses rather than a second copy. `--agent` takes any registry row; `--prompt-only`
    renders the briefing free; `--seal-only` seals a run a previous host left open.

    Two failure modes it exists to prevent. It raises `BASH_DEFAULT_TIMEOUT_MS` and
    `BASH_MAX_TIMEOUT_MS` to 4h: at Claude Code's 10-minute default ceiling every full-val eval on
    a real benchmark is killed mid-flight, and a perfectly healthy run reads as a broken runner.
    And it **guarantees the seal** — an agent that exhausts its turns leaves no `final.json`, which
    is both unreportable and indistinguishable from a crash, so the host runs `measure.py` itself
    and labels the result `seal: host` so it is never mistaken for the agent's own judgement that
    it was finished. An already-sealed run reports `seal: agent` instead of raising
    `TestSealError`.

  - **An `algorithm` dispatch input**, replacing `algorithm_focus`:
    `hill-climb-all` (default, unchanged behaviour) | `hill-climb-cyclic` |
    `hill-climb-hardest-first` | `agent-optimize`. One token carries both algorithm and focus
    because `workflow_dispatch` caps a workflow at 10 inputs and that list is full. `ALGORITHM_FOCUS`
    is still honoured when `ALGORITHM` is unset, so committed `overrides.env` files and hand-run
    invocations keep producing the same run; `ALGORITHM` wins when both are set, so a stale alias
    can never override a deliberate dispatch choice. `runmeta.json` now records the algorithm — a
    hill-climb number and an agent-optimize number are not a like-for-like comparison, and the
    history page should not present them as one.

  - **A `stop_condition` derived from the same dispatch inputs**, since agent mode is bounded by
    free-text prose rather than a round schedule: `iterations` → max rounds,
    `optimizer_usd_per_iter` × rounds → a whole-loop $ ceiling (0 stays unlimited, as everywhere
    else in the workflow), `gate_k_se`/`trials` → the gate. `optimizer_max_turns` becomes a
    whole-loop turn cap the same way, because the entire search is one agent process instead of one
    call per iteration. It is emitted through `json.dumps`: interpolated raw, a paragraph
    containing `:` and `$` yields a spec that silently truncates at the first colon and hands the
    agent a stopping rule nobody wrote.

  `host.py` is deliberately **not** documented in `SKILL.md`. That file is the hosted agent's
  recurring per-trigger context with ~150 characters of headroom under the 5000-token budget, and
  the agent never invokes the host — the host invokes the agent. It is documented in
  `docs/AGENT_ORCHESTRATION.md` and `ci/benchmarks/README.md` instead, following the same
  convention as the skill's other non-loop scripts (`linkcheck.py`, `abstract.py`).

### Deprecated
- **`evograph`, the fifth algorithm.** It advertised one distinctive capability — a
  collaborative weakness graph with one solver agent per weakness — and neither half survived
  comparison with its siblings. The fan-out is `agent-optimize`'s: N sibling candidates from one
  parent, one diagnosed failure cluster each, every sibling in its own working copy (a git
  worktree when the capability is in git), gated one at a time with a re-gate after each accept,
  so several fixes accumulate into one lineage *honestly*. evograph instead kept a merge on a raw
  delta over a frozen ~3-task subset of **train**, self-reported by the solver subagent that made
  the edit — no val split, no standard error, no `Δ > k·SE`. Between `baseline` and `finalize` an
  evograph run took **no held-out measurement at all**, so the sealed test number was the first
  honest signal anyone saw; whole-round revert existed only as a one-round-late substitute for the
  gate it lacked. What is genuinely unique is the run-dir `wiki/`, but the dashboard renders the
  Weakness-graph tab from `wiki/` presence alone for any algorithm that writes the format — an
  output contract, not a search strategy, and not a reason to make agent-mode users choose between
  two algorithms whose difference is a file format.

  The skill and its code stay in place (deprecation is reversible; removal is not). `cap-evolve
  algorithms` lists it last and labelled `DEPRECATED`, `cap-evolve init` no longer offers it, and
  `cap-evolve doctor` now *warns* instead of reporting `ok` for an existing evograph spec — but
  `algorithm_skill: evograph` still resolves so an old spec and an old run dir keep working.
  Follow-up for the maintainer: move the wiki format contract into `agent-optimize` as an optional
  output, stop `dashboard.py` inferring `algorithm = "evograph"` from `wiki/` presence, then delete
  the directory.

### Fixed
- **Four of the repo's ref→ref authoring violations**, all in `evograph`: `clustering.md`,
  `graph.md` and `dashboard.md` cross-linked each other, so an agent that loaded one file got half
  a rule (the `affected_tasks` freeze rule was split across two files in opposite directions). The
  schemas each file needs are now inline; references are one level deep.
- **A root `conftest.py` excluding a path that no longer exists.** It skipped
  `skills/algorithms/evograph/dashboard/backend/tests/test_app_security.py`, deleted with the
  evograph dashboard in `bac04ebd` (#317). Also drops `custom_view.json` from `evograph`'s
  `meta.yaml` summary and `"custom dashboard view"` from `branding.py` — both named the extension
  point removed in that same commit.
- **`agent-optimize`'s gate rejected byte-identical copies of the seed.**
  `gate_check.regressions()` vetoed on *any* strictly lower per-task reward from *any* parent
  level, while its docstring claimed to "mirror the harness's no-regression rule exactly".
  `harness` vetoes only when the parent measured-and-**passed** (`par >= 1.0`), which is what
  `SKILL.md` specifies — so agent-optimize's gate was silently stricter than every other
  algorithm's, and uniquely broken above one trial. At `num_trials: 1` rewards are 0/1 and
  the rules coincide; above that a reward is a fraction and the parent's is frozen from one
  draw, so a task whose true rate is 0.45 that drew 4/5 vetoes almost any re-measurement of
  the same capability. Measured P(veto fires on a null edit): 0.983 at 5 trials and 0.990 at
  10 under the old rule — it got *worse* with more trials — versus 0.428 and 0.129 under the
  harness rule, which converges. Pinned by a test that compares both rules across every
  fifth and asserts the harness predicate's source text.
- **`diagnose` was hardcoded to `rollouts/val`**, making a train split unreachable as a
  learning surface for all five algorithms. Now takes `--split train|val`, default unchanged,
  with `test` excluded so the seal cannot be diagnosed against.
- **`spend.py`/`measure.py` located the run's spec by filename**, so every agent-mode run of
  a variant spec silently reported `predicates: []` — the entire re-read-your-constraints
  discipline no-opped without a word.
- **`commit.py` accepted duplicate candidate ids**, which is how two rejects came to share one
  set of rollouts (one edit judged on another's evidence). It now refuses a tag that already
  has an accept/reject event, read from `events.jsonl` so it holds across processes.
- **`cap-evolve check --project X` checked garbage.** `Path(argv[0])` made the path the
  literal string `--project`, so the hard gate reported "no adapter" for a project whose
  adapter was present — a false failure on the one command whose job is to be trustworthy
  before you spend money.
- **`cap-evolve run` printed two JSON documents on stdout**, so `| jq` failed. Invisible
  because the suite runs `--dashboard off`.
- **Every run leaked a second dashboard server**: `maybe_launch` ran twice and the port
  helper steps past an occupied port, so the "idempotent" second call spawned another server
  and reported *that* URL.
- **`diff --side-by-side` marked the wrong side**, putting `+` in the left column for lines
  that exist only on the right.
- **The home screen scrolled and wrapped at 80×24** (36 rows × 88 cols), losing the capybara,
  tagline and golden path — the branding was exactly what got lost. `home()` is adaptive in
  both axes now: 19–22 rows at 80×24 with all 14 command names kept, full table at ≥40 rows.
- **The dashboard could not name the algorithm on a real agent run.** The agent-optimize
  markers listed event kinds a real run never emits; its distinguishing event is `screen`.
- **Gate rationales rendered blank** — agent-mode commits record them in `note`, the reducer
  read only `reason`.
- **A candidate correctly killed by a cheap screen rendered as a red `failed` badge.** An
  explicit reject is a recorded verdict even with `val: null`.
- **Spend read `$0.000` for runs whose runner reports no per-call cost**, presenting missing
  data as a measurement. Now "not reported", worded so it is true both for a genuinely free
  zero-API adapter and for real-but-unpriced spend, which the run dir cannot distinguish.
- Plus: the per-task matrix never read `val_per_task.json`; the sealed test had no baseline
  to be read against; GEPA's minibatch tab read fields the event never wrote; Compare
  disagreed with the hub on candidate counts and mixed incomparable splits silently; the
  Memory tab was a 3,530px wall of harness bookkeeping; `convergence: true` was silently
  ignored by gepa/skillopt; agent mode drew 23 blank chart rows inside labelled axes; and
  `export_run_artifacts.sh` collapsed per-trial rollouts so `pass^k` was not real.
- **The self-contained `dashboard.html` rendered a seventh of its content.**
  `el.append(svg('text', …)).textContent = x` — `ParentNode.append()` returns `undefined`, so a
  `TypeError` on the first axis label aborted the inline script and silently dropped the heatmap,
  diffs, lineage, cost, evaluations and candidates. Measured on one run: 941 → 6,782 characters of
  rendered body text, zero JS errors. This is why costs and logs were invisible.
- **Run status was always wrong.** Everything unfinalized collapsed to `"live"`, so a run that died
  weeks ago reported as running. Now derived from event evidence, with `awaiting_agent` for the
  agent-mode handoff — which is a normal state, not a failure.
- **Indecisive verdicts rendered as `rejected`**, conflating "could not measure" with "measured and
  lost". Now a first-class status that never sets `best_so_far`.
- **Missing data rendered as confident values**: `pass^k NaN%` (a dict reached a percent
  formatter), a red `failed` badge for an absent status, and "nothing has been charged yet" for an
  absent cost ledger. All now degrade to an explicit missing state.
- **`cap-evolve run --project X` silently read a different project's `capevolve.yaml`**, which
  also changed `orchestration_mode` and so whether a paid optimizer subprocess ran at all.
- **Dashboard deep links returned HTTP 404** (`/runs/<id>`, `/compare`) — only in-app navigation
  worked; a shared link or page refresh broke.
- `agent-optimize`'s documented gate, commit and copy steps could not run; `check.py` now executes
  every command the skill documents. Prose budget parsing turned `$1,200` into `$1.00` and
  `2,000 USD` into `$0.00`.

### Added
- **`skill-package` optimizes the WHOLE package, and its rules are now enforced by the loop.**
  `materialize()` exposed only `SKILL.md` + `references/*.md`, so `scripts/` and `assets/` were
  not components of the artifact the capability claimed to own, and `validate()` — the entire
  "edits stay valid skills" story — was never called from `harness`/`gepa`/`skillopt`. Now:
  every file in the package is a component (binary assets as inventory stubs); `apply()` can
  create or rewrite any of them (a NEW bundled script included), refuses writes escaping the
  package, and honors an action policy (`policy.json`:
  `frontmatter|body|reference|script|asset|add|remove`) so a run can allow prose but forbid new
  code; `validate()` `ast.parse()`s every bundled script, rejects a stub body, and RUNS a
  declared `--self-check` with a timeout and a stripped env. `harness.run_step` calls each
  capability's own `validate()` after the optimizer returns and **before any rollout is paid
  for** (generic per-capability hook, no capability special-cased): hard problems make the step
  **indecisive** — no reward, stall counter untouched, best unchanged — with the reason filed in
  the rejected memory and the LEDGER's new "Not scored" section, and warnings carried into the
  optimizer's feedback. Problems the parent already had are excluded, so a pre-existing
  violation cannot wedge a run. Also: block-scalar (`description: >`) frontmatter is parsed
  instead of silently bypassing every description lint; body >500 lines is a hard problem;
  nested/orphan references and fake TOCs warn; `scripts/trigger_eval.py` makes held-out
  trigger-rate selection a deterministic script instead of prose; `examples/toy_skill/` is a
  zero-API run whose capability IS a skill package and whose score can only rise by adding
  bundled code. `skill-package/SKILL.md` shrank 122 → 100 lines while gaining the script lever.
- **Four real τ²-bench airline runs** on `aws/gpt-oss-120b` (agent + user simulator) with
  `aws/claude-opus-5` proposing edits, committed with `events.jsonl` at
  `examples/tau2_airline/run_agentopt_v{2,3,4}/`. **All four are null results** — `best_id =
  seed`, so every delta is 0 *by construction*, and train reached 0.5308 against a 0.90 target.
  They are kept because the diagnosis is the finding: a byte-identical copy of the seed,
  measured through the real gate, is rejected. At `num_trials: 1` the run-to-run noise is
  **1.7× what a single val task flip is worth** (SD 0.1423 vs 0.0833), so no edit of any
  quality could have been recognised. `num_trials: 5` cut that to SD 0.0479 exactly as
  predicted (3.0×), which then exposed that `gate_k_se: 0.2` sets a bar ~3.6× *below* the
  noise floor. Two defects were cancelling: an over-permissive significance bar and an
  over-strict regression veto. `gate_k_se` was deliberately **not** changed — the right value
  follows from a measured noise floor, which now exists.
- **`subsample.full_val_ceiling()`** — when a screen covers every failing val task, the
  candidate's best *conceivable* full-val mean is computable; if it is below the parent, no
  full-val eval can accept, so a promote escalates to a **provable** kill. No path to accept.
- **`commit.py --reject-basis {gate|screen_kill|ceiling|budget|infra}`** — a screen's
  `decision` is authoritative only as its own statistical verdict ("promote" = could not prove
  harm, never "reached full val"); the driver's disposition is now a separate machine-readable
  field, so the audit trail can no longer contradict itself.
- **A Screens tab** in the dashboard: agent-optimize's cheap-screening mechanism had no
  representation at all — subset ids, holdout/informative split, and kill/promote decisions
  were written to disk and never surfaced.
- **A background music bed for the demo video**, synthesised from a chord table with the
  stdlib `wave` module (`scripts/demo-video/music.py`) — nothing downloaded, no licence to
  clear, byte-reproducible, with a `--check` self-test.
- **`ci/e2e_all_algorithms.sh`** asserts the two algorithm classes differently, because
  conflating them is how a broken loop hides: the three deterministic algorithms must accept a
  candidate and seal test at 1.0, while the two agent-mode ones must hand off after baseline
  with `final.json` absent.
- **A real CLI surface**: branded home screen, `help <command>` with runnable examples, `init`,
  `doctor` (readiness check that names the fix for each failure), `algorithms`, and `cap-evolve
  diff` to read the edit that moved the number. Help was previously one usage line.
- **An algorithm-agnostic live view and dashboard.** The same panels and tabs for all five
  algorithms, with per-algorithm extras derived from event kinds that were already emitted and
  previously ignored. Includes a reconciled cost ledger that reports *unattributed* spend rather
  than hiding it, and a full event log.
- **Subset screening for `agent-optimize`** — a cheap tier that can only `kill` or `promote`, never
  accept; deterministic, recorded, and biased against false kills.
- `ci/e2e_all_algorithms.sh`, which drives every algorithm end to end on the zero-API example.

### Removed
- **The evograph dashboard iframe, and with it the `custom_view` extension point.** The
  weakness graph used to be a separate bundled React app + FastAPI backend
  (`skills/algorithms/evograph/dashboard/`, `scripts/view.py`) mounted into the main
  dashboard through `custom_view.py`. Every algorithm now renders in the *same* dashboard
  with the same visual language, and per-algorithm detail is a first-class tab rather than
  an embedded document — the weakness graph reads the run dir's `wiki/` directly. This
  supersedes the `custom_view` mechanism described under 0.1.0 below: an algorithm no
  longer ships its own view.
- **The "Insights" panel** and three duplicated cost sections in the static dashboard.

### Added
- **Live terminal progress: `cap-evolve run --follow` and `cap-evolve tail` (#116).** A
  classic run was silent for its whole duration — a hung multi-hour run looked exactly
  like a working one. Both new surfaces render human-readable progress (stage, baseline,
  per-candidate accept/reject + reason, budget warnings, optimizer errors, finalize, plus
  a running cost/token meter) from the run's `events.jsonl`. The byte-offset tail is now
  ONE shared helper — `cap_evolve.eventstream` — consumed by the CLI *and* by the
  dashboard's SSE route, so the terminal and the web view can never disagree. `--follow`
  writes to stderr, leaving stdout as the machine-readable final JSON; output is plain
  text on any non-TTY (piped, CI, `NO_COLOR`). Default behavior is unchanged.

  Hardened after review: a malformed event can no longer kill the follower (and if the
  follower does stop, it says so on stderr instead of going dark); every rendered line is
  stripped of control characters, so an optimizer's stderr cannot drive the terminal or
  forge a progress line; the cost meter counts runner spend from `evaluate` and optimizer
  spend from `step` exactly once, matching the run's own `Spent.total_usd`; `--follow` is
  disabled rather than falling back to stdout when stderr is closed (`2>&-`); and
  `follow_events` yields a typed `_follow_end` sentinel naming *why* it stopped
  (`stop_kind` / `idle` / `should_stop`). `cap-evolve tail` exits `2` on an impossible run
  dir and `3` on an idle timeout with no events.

### Fixed
- **The COVERAGE diagnostic measured the agent against the wrong denominator, and so scolded
  correct answers.** It compared how many cells the agent filled against the SIZE of
  `answer_position`, and complained when the ratio was low. But measured across all 912 tasks,
  the expected output fills **under a quarter of that range on 90 of them (10.1%)** and under 60%
  on 203 (22.8%) — so on a tenth of the benchmark a *perfect* answer was told *"Most of the target
  range was left unfilled — check where the data actually ends"*. Task `56427` in pilot
  30906175891 got exactly that: it filled 15 cells, the expected output fills 20, the span is 324.
  It was scolded for ~300 cells it was never meant to write while its real defects (14 numbers
  written as text, 5 cells left empty) went unnamed. Conversely `50051` filled 32 of 32 and was
  told nothing at all, when the expected output fills **3** — its whole bug was writing 29 cells
  that should stay empty. COVERAGE now states the expected fill alongside the span, and the
  "mostly unfilled" warning is measured against that expected fill. When the gold cannot be read
  no fill claim is made at all, rather than guessed — guessing is what made this wrong. Same
  defect class as the TYPE-direction bug below, and 10× the blast radius.
- **`answer_position` strings the parser could not read made a task silently invisible.** 23 of
  the 912 tasks (2.5%) quote their range in ways the strict pattern rejected, in seven families:
  `'Vendor!'A1:D101` (the `!` quoted with the sheet, 16 tasks), `'Data'!'A2:C150` (quote before
  the range), `'T_Data!A1:AB700'` (quotes wrapping sheet and range together),
  `'Received'!'Received!A1:G16'` (sheet named twice), `'Sheet1'!BD2:308` (end *column* omitted,
  not the row), and `G12：J15` (a full-width U+FF1A colon). Every localization signal AND the
  agent-facing `TARGET SIZE` line route through `_range_cells`, so those tasks received the
  one-sentence feedback PR #289 existed to eliminate — and their prompts carried no target size
  at all. Verified on the real dataset: **23 unparseable → 1**, the remaining case being bare
  `A:G`, which names no rows and is deliberately left skipped rather than given an invented bound.
  Task `450-9` goes from zero diagnostics to a full localization (212 of 447 cells differing, 38
  empty, 32 written past the end).
- **`pass^k` / `pass@k` report as N/A, never a fake `0.0`, when `k > num_trials` (#112).**
  The default `num_trials: 1` run used to print `pass^2 = 0.0`, which reads as "0%
  reliable" when the statistic is simply undefined — and `pass_at_k` was worse, since
  `stats.pass_at_k` clamps `k → n` and so reported a k=2 capability measured from a
  single trial. `aggregate_scores` now omits any `k` outside `1..min(trials per task)` (a
  missing key IS the N/A representation), and `stats.pass_k` returns `None` instead of a
  plausible `0.0` for an undefined `k` so a direct caller can't re-derive the bug. Two
  rendering surfaces that hardcoded `k in (1, 2)` — `report.md` and the dashboard KPI
  strip — would have dropped a measured `pass^3` while fabricating a `pass^2 N/A` nobody
  requested; both now render exactly the measured ks. The SPA KPI hint also showed
  `pass^k NaN%` because `types.ts` declared `test_pass_k` as `number | null` while the
  backend has always sent the `{k: value}` dict. CI now fails on a stale committed
  `dashboard/frontend/dist` bundle (see #188).
- **The TYPE diagnostic's advice was unconditionally backwards half the time.** PR #289 appended
  one static clause to every type mismatch — *"write real numbers/dates, not their text form"* —
  regardless of direction. On pilot 30890657732 it fired on 6 tasks and was **wrong on two**:
  `57232` held `float where str was expected` and `50630` held `datetime where str was expected`,
  and both were told to write real numbers. Pilot 30799393875's own `PROCESS.md` had already
  root-caused `50630` correctly — *"GT keeps the fragment as the original text string"* — so the
  optimizer was reading its correct diagnosis and our contradictory advice at once. Feedback that
  points the wrong way is worse than none: the optimizer writes capability rules from it, and a
  rule pushing the wrong direction can regress a passing task. Advice is now direction-aware, and
  a mismatch between two non-textual types (`int` vs `float`) gets no directional claim at all.

### Added
- **A `MISMATCH` diagnostic: how many cells differ, and in which named class.** Replaying each of
  pilot 30906175891's champion failures against the gold shows that **11 of its 17 failures
  received the line "the target range spans N cell(s); your output has a value in N of them" and
  nothing else** — full coverage, matching types, so every existing signal was silent. What that
  silence hid: task `56637` differed in **1 cell of 146**, `5192` in 1 of 3, `53367` in 1 of 1,
  `11842` in 2 of 96. "1 of 146 cells differs" and "wrong" are different instructions to an
  optimizer. Each differing cell is now assigned exactly one class, so the counts cannot
  double-count: the correct value stored as text (`325-44` ×15, `56427` ×14), an Excel error text
  the agent wrote out (`55931` ×8 `#N/A`), a cell whose expected value *is* an error marker while
  the agent computed a number (`57232` ×15), values written where the expected output has none
  (`50051` ×29), text that is a prefix of the expected text (`5192`), and numeric direction when
  every difference agrees (`11842`, `59743` low; `57090` high). A separate subset count names the
  cells CHANGED although the expected value equals the cell's own input — which is the entire bug
  in `56637`. Cheap because it reuses the pass the other signals already make; capped at 50,000
  cells (4 tasks of 912 span more), and the cap is disclosed in the note rather than silently
  truncating.
- **Learning now carries across runs (opt-in warm start).** Every run began from the pristine
  seed, so each explored a different subset of rules and forgot the rest. Measured across the two
  pilots' champions: 30799393875 learned "spill/volatile functions do not survive LibreOffice
  recalculation — write the literal" (`_xlfn`×4, `TEXTJOIN`×3) and fixed tasks `47741` and
  `51958`; 30890657732 carried **zero** of it and both regressed. That is 2 tasks (0.04 val) lost
  to forgetting, which also means part of the apparent run-to-run noise was lost knowledge rather
  than variance. `SB_WARM_SEED=1` now starts from `seed_capability_warm/` — a **verbatim optimizer
  artifact, never hand-edited** (see its `PROVENANCE.md`), because hand-authoring rules there
  would make the next measured "optimizer gain" partly ours (#276). A warm-started run's
  `base→opt` delta is **not** comparable to a pristine run's — absolute score higher, measured
  gain smaller — so it is opt-in, mutually exclusive with the `SB_EMPTY_SEED` no-skill control,
  disclosed in the log, and recorded as `"warm_seed"` in `runmeta.json`. Enabled for `pilot`;
  `full` deliberately stays pristine so the headline stays a from-scratch measurement, pinned by
  a test.
- **A loud warning when the acceptance gate is too strict for hard scoring.** The committed
  overrides already documented that hard scoring makes per-task reward Bernoulli, widening the
  gate's SE, and that it must be paired with `gate_k_se=0.2` — but `GATE_K_SE` is always set by
  the workflow, so `overrides.env` cannot enforce it and nothing warned. Both pilots consequently
  ran `k_se=1.0` against hard scoring, and 30890657732's `cand_0003` scored **0.600 — above its
  accepted champion's 0.580 — and was rejected** on a delta of 0.020. `run_suite.sh` now emits a
  `::warning::` whenever `SB_SCORING=hard` meets `gate_k_se >= 0.5`. `runmeta.json` also records
  `gate_k_se`, so a run's strictness travels with its number.
- **The agent is now told where the other two graded copies are, and how big its target is.**
  PR #289 fixed the *signal* — the optimizer duly named coverage as failure cluster rank 2 and
  added a "count non-empty cells versus range size" rule. It changed no behaviour: over pilot
  30799393875 turn usage went **3.52 → 3.32 against a cap of 30**, and −0.21 on the very tasks
  where reconnaissance was the prescribed fix. Prose cannot buy reconnaissance, so these facts
  are now stated rather than requested. Of the champion's 22 failures on 50 val tasks, **8
  passed only 1/3 or 2/3** — right for copy 1, wrong for the two other graded copies. The agent
  is told 201 times across 150 rollouts that its code is "replayed on two other copies" and
  referenced them **zero** times: nothing ever said where they are, and it never enumerated the
  directory, though they sit beside its input in the mount. `spreadsheet_content` now carries
  (a) `TARGET SIZE`, computed with `_range_cells` — the same helper the scorer grades with, so
  the agent sees exactly the denominator `COVERAGE` will hold it to; (b) the paths of copies 2
  and 3; and (c) each sheet's real data extent, from the already-parsed frame's shape and
  explicitly **not** `openpyxl`'s `max_row`, which counts formatted-but-empty cells and would
  teach overfilling. Task `110-2` is the archetype: it wrote 9 of 39 target cells, exactly
  `3 rows × 3 cols`, from a five-row preview; it is now told *39 cells* and *rows 1-13*.
  Deliberately **factual, not prescriptive** — nothing instructs the agent to self-test on the
  copies, so if that strategy emerges the gain belongs to the optimizer rather than to us
  (cf. #276). One hazard closed: cases 2 and 3 are produced by replaying the agent's *final*
  code block with filenames substituted, so a final block looping over copies would have those
  names rewritten and corrupt the graded outputs — the injected text states that the final
  block must read exactly one input. The added facts are computed after the preview and inside
  a `try`, because this call site was previously unwrapped and a pandas/PyArrow `SIGSEGV` here
  once cost a whole algorithm process (run 30634898569, ~68 min and ~$6).

### Fixed
- **`openpyxl`/`pandas` are now dev extras, so the spreadsheetbench tests actually run.** They
  were declared nowhere, so every test that builds or reads a real `.xlsx` hit
  `pytest.importorskip` and vanished — including the whole of PR #289's
  `test_spreadsheetbench_failure_localization.py`, in CI as well as locally. Enabling them
  surfaced a stale test: `test_preview_text_is_unchanged_by_the_backend_switch` re-implemented
  the preview's format string inline and compared against that, so it tested the format rather
  than the python-vs-pyarrow invariant the file exists to pin. It now compares
  `_spreadsheet_preview` against itself under both backends, and skips when `pyarrow` is absent.
- **Scoring now localizes a failure instead of only saying "values did not match".** On run
  30762167950, **197 of 639 sealed tasks failed all three test cases**, and the entire signal
  the optimizer got for each was one bit — *wrong* — plus the range name. So it could learn
  generic discipline ("do not hardcode", "verify your work") but had no way to discover that
  **locating and covering** the target range was the failing sub-step: our champion learned six
  of the nine rules comparable published work reports and missed exactly the two about full
  range coverage and cross-sheet location. Task `19-7` is the archetype — `answer_position` of
  `MINUS'!B2:E11,'PLUS'!B2:E5200`, two sheets and ~5,200 rows, and the agent spent two turns
  (write, then "Done.") from a five-row preview. A miss now reports **coverage** (cells written
  vs the span of the range it was given), **unchanged sheets** (parts of `answer_position`
  byte-identical to the input), and **type mismatches** (*"text where a date was expected"*).
  Gold safety: coverage and unchanged-sheet notes never open the gold file at all — they use
  the agent's own input and the range it was handed, both already known to it — and a test
  proves that by deleting the gold file. The type note discloses a value's *type*, never a
  value; that narrow disclosure is a deliberate judgment, being the most actionable diagnostic
  for this benchmark. Runs only on a miss, only on one test case, and is wrapped so a
  diagnostic can never cost a score.

### Fixed
- **The agent could not check its own answer: the loop ended the instant a file appeared.**
  Measured on run 30740145597, the agent used **2.2 of 30 available turns** (seed: 1.9) because
  the CodeAct loop did `if case1_path.exists(): break`. Every behaviour that has to happen
  *after* writing was therefore unreachable — and not hypothetically: that run's champion had
  itself rewritten the job description to add *"3. Verification code: re-open output_path …
  You are done only once that verification looks correct"*, and turn usage moved 1.9 → 2.2. The
  optimizer wrote the right skill and the harness refused to run it. It also explains the
  dominant failure mode, 40% of tasks producing a file whose values were wrong while **0%**
  failed to produce a file at all. The loop now continues after the first write, ending when the
  agent replies without code (its way of saying it is finished), when `VERIFY_TURNS` idle rounds
  have passed (default 3), or at `MAX_TURNS`. Two traps came with it, both covered by tests:
  cases 2 and 3 are scored by **replaying** the agent's code, so replay now uses the code that
  actually *wrote* the answer (tracked by an mtime/size stamp) rather than whatever ran last —
  replaying a trailing verification snippet writes nothing and would have scored 0 on two of
  three test cases, turning the fix into a large regression; and the post-answer phase is
  **bounded**, because each round is an LLM call and an unbounded 30-turn loop is ~15× the token
  cost per rollout. The seed job description was updated to match, since it still told the agent
  the old rule.
- **The editable job description was inert: the optimizer was never told it existed.** #282
  made `task_template.md` optimizable, and pilot 30736646559 showed the optimizer ignoring it
  entirely — its `PROCESS.md` reported *"Changes made this iteration (all in `prompt.md` — the
  system prompt)"*. Both files were in its workdir; the rendered instructions mentioned
  **neither filename**, and the shared prompt-only template speaks of "the prompt" in the
  singular, so editing only the obvious artifact was the reasonable reading. The
  spreadsheetbench arm now appends a section naming both files, stating what share of the
  agent's words each accounts for (~40% / ~60%), inviting deletion of unhelpful guidance
  (pointing at the "you are done once the file exists" line specifically), and spelling out the
  placeholder contract so the optimizer learns it from instructions rather than from a rejected
  candidate. Appended to the per-benchmark copy, so the shared template stays benchmark-neutral
  — a test asserts that.
- **A broken `task_template.md` would have aborted the whole run instead of costing one
  candidate.** #282's guard raised from `live()`, and `harness.run_step` wraps the *optimizer*
  call in `try/except` — with a comment saying a bad proposal "must not abort a long run" —
  but leaves the `evaluate_candidate` call directly below it unprotected. So one bad text edit
  would have propagated out and killed a multi-hour run, destroying the sealed evaluation it
  existed to produce. The validation now RETURNS the reason instead of raising: `live()` logs
  it once, loudly, and `run_target` returns it as each rollout's error before any LLM call,
  container or turn loop — so the candidate scores 0, the gate rejects it, the run continues,
  and the optimizer reads the reason in its next trajectories and learns the contract. Tests
  now assert `live()` cannot raise, including through the real `harness._live()` path, and that
  the check precedes `import litellm`/`_get_sandbox()` so a rejected candidate costs nothing.

### Added
- **The agent's job description is optimizable capability text now, not frozen code.** On run
  30714307266 the SpreadsheetBench agent read 359 words before starting a task: 144 in
  `prompt.md` (optimizable) and **215 frozen in `adapter.py`** — so 60% of its instruction
  surface could not be optimized. That frozen text is not boilerplate: it defines what
  `instruction_type` means (Cell-Level = exact cells, Sheet-Level = the *maximum* range you may
  modify), it defines the interaction contract, and it tells the agent **"once that file
  exists, you are done"** — which is the precise behaviour behind that run's dominant failure
  mode (40 of 91 val tasks produced an output file whose values were wrong). The one accepted
  candidate added a *"verify before you save"* checklist to `prompt.md`, i.e. it was arguing
  with a sentence it was not allowed to delete. Comparable published work optimizes a single
  skill document which, in a Claude Code / Codex harness, covers this same ground, so freezing
  it made our editable surface strictly smaller than what we were comparing against. A
  capability may now ship `task_template.md`; absent, the built-in is used, so existing
  capabilities are unchanged. Because a bad edit here would tell every rollout to write its
  answer to a path it was never given, `live()` validates the placeholder contract **once per
  evaluation** and rejects the candidate before any task runs — missing required placeholders,
  invented ones (a `KeyError` on every task), and unbalanced braces are all fatal, while the
  cosmetic `{max_turns}` may be dropped. The optimizer-facing contract is documented in an
  HTML comment inside the file, which is stripped before the agent sees it.
- **Two knobs for comparing SpreadsheetBench against published skill-optimization results**,
  both defaulting to existing behaviour so no current run changes.
  `BENCH_SB_SCORING=hard` optimizes and reports the benchmark's **hard** score (all three
  OJ-style test cases must match) instead of the default **soft** score (`matches/3`).
  Published comparisons report a benchmark's "native hard score", and the two are not
  interchangeable — soft ≥ hard by construction, so quoting soft against someone else's hard
  silently flatters us. On run 30714307266 the same champion is **63.4% soft but 56.0% hard**.
  Both metrics were already recorded on every rollout and still are, so either number is
  recoverable from any past run without re-running it; only which one is `reward` (and hence
  the gate's target) changes. `BENCH_SB_EMPTY_SEED=1` blanks the seed prompt to reproduce a
  "no skill" control: the committed seed is already a short expert prompt — it states the
  `answer_position` restriction, literal-values-over-formulas, the exact `output_path` and
  error recovery — so the default configuration measures *refining an existing prompt*, not
  *authoring a skill from nothing*, and the two have very different headroom. An **empty**
  `prompt.md` now means no system message at all and deliberately does **not** fall back to
  the adapter's built-in default, which would otherwise measure that prompt while the run
  claimed to measure an unskilled agent (a missing file still falls back — absent and
  deliberately-blank are different situations). Both are repo variables rather than workflow
  inputs because `workflow_dispatch` caps inputs at 10 and that list is full, following the
  existing `BENCH_SPLIT_SEED` precedent. Gate strictness needed no new knob — `gate_k_se` is
  already a dispatch input.

### Fixed
- **Held-out runs published no base→opt reward at all — the benchmarks page showed "—" for
  exactly the runs whose numbers matter.** `metrics.suite_report` paired per-task baseline
  from `baseline.json` (the **val** split) against optimized from `final.json` (the **test**
  split). That was correct while every tier was no-holdout, which its docstring stated
  outright — but #266 gave `full`/`pilot` genuinely disjoint splits, after which no task id
  could ever match. Every `reward_opt` came back `null`, `record.rollup` then returned `None`
  for the whole suite (it requires both sides), and `benchmarks.js` renders `—` when
  `suite` is null. Verified on the published record for run 30708908659: 50/50 tasks with
  `reward_baseline`, **0/50** with `reward_opt`, `suite: null`. The honest pairing was
  available all along: `final.json` carries `test_baseline` (the seed) and `test` (the best
  candidate) over the **same sealed tasks**, which is the comparison a held-out run exists to
  produce, so that is what a held-out run now reports — and the report stops claiming
  `train==val==test` on runs where it is false. Conditioned on the val and test splits being
  genuinely disjoint, so no-holdout `smoke` keeps byte-identical behaviour (a test pins
  this; an earlier draft of the fix would have quietly shifted smoke's numbers).
- **`ci/benchmarks/utils/rebuild_record.py`** repairs records that were already published,
  reconstructing the per-task rows and suite rollup from the run's artifact (which retains
  `final.json`) using the aggregate job's own `rollup`. Needed because the aggregate job
  checks out at the dispatch SHA, so a run already in flight when this merges still publishes
  a stale record. It refuses to touch any record whose rows already carry an opt reward, so it
  is safe to point at the whole directory, and it is idempotent.
- **tau2 runs reported $0.0000 of eval spend despite real rollouts, so they could not be
  costed at all.** `sim.agent_cost`/`sim.user_cost` come from tau2's `get_cost`, which is
  **all-or-nothing**: it returns `None` the moment any non-tool message lacks a per-message
  `cost`. The adapter's `sim.agent_cost or 0.0` collapsed that `None` into `0.0`, so "the
  provider did not price this" and "this was free" produced the identical number — and
  `litellm_proxy/...` gateway aliases, which is what every CI benchmark uses, are exactly the
  unpriced case. Run 30684845463 spent real money across 10 tasks × 3 iterations and reported
  eval $0.00, with only the $25.90 optimizer cost visible. The adapter now (a) recovers
  **tokens**, which tau2 exposes per message and which the adapter was discarding with a
  hardcoded `tokens=0` — the honest fallback unit, since spend can be derived from them
  out-of-band; (b) salvages a **partial** cost from whatever the provider did price, instead
  of dropping the whole run's cost over one unpriced message; and (c) records `cost_source`
  (`tau2` / `partial_messages` / `unpriced`) plus the missing-cost and missing-usage counts in
  the rollout metadata, so a `0.0` can be read as *unpriced* rather than *free*. It
  deliberately does **not** price tokens from a public rate table — the gateway's real rates
  are not knowable client-side, and a fabricated dollar figure sitting next to measured ones
  is worse than an absent one; a test enforces that. `Rollout.cost_usd` is a non-optional
  float that coerces `None` to `0.0`, so representing "unknown" in the field itself would
  need a `core/` change and is left alone.
- **Sandbox containers were never released, and the leftovers ran forever.** The vendored
  server reclaims a container only on a hardcoded 10-minute idle timeout
  (`api.py`'s `KERNEL_TIMEOUT`) or on a force-cleanup at SIGINT, and nothing released a
  kernel when its rollout ended — every rollout mints a fresh `conv_id`. At 8-way
  concurrency that leaves ~50 containers alive at all times, and the ones still alive when
  the server is asked to stop are stopped **serially** inside the adapter's flat 60s
  shutdown budget: whatever the budget doesn't reach is orphaned and then runs forever,
  because the only process that knew about it is gone. Run 30691123806 left **176**
  `conv-capevolve-*` containers running on the self-hosted runner (all "unhealthy", load
  average 14), with `ConnectionRefusedError: Failed to reconnect to kernel websocket`
  throughout its sandbox log — at three full seeds (2,279 rollouts each) that is a
  runner-health problem, not a cosmetic one. The adapter now releases each rollout's
  container in a `finally`, so the live count tracks concurrency instead of run length, and
  the shutdown budget scales with however many are actually left (~0 now) instead of being a
  flat 60s. Done **without touching `third_party/`** — that directory is a filtered subtree
  which must stay byte-identical to upstream for `git subtree pull` to work, so the adapter
  serves a small wrapper that imports the vendored `ExecuteHandler`/`cleanup_kernels`
  unchanged and adds `/release` (plus `/health`, which is what lets shutdown size its
  budget). Verified live on the runner: container created → released → `live_kernels: 0` →
  shutdown in 0.1s with nothing left to stop.
- **The 912-task dataset's own top-level directory locked the sandbox out of everything.**
  The upstream `spreadsheetbench_912_v0.1.tar.gz` stores its top-level dir as `drwx------`
  (the 200-task sample stores `0755`), and `tar` preserves stored modes. The adapter
  bind-mounts exactly that dir at `/mnt/data` in a container running as uid 1000, so a
  non-traversable root makes every path under the mount unreachable — **reads too, not just
  writes**: `open()` on an input workbook and even `Path.exists()` raise `EACCES`, because a
  missing search bit is not a missing file. Only the `full`/`pilot` tiers were affected;
  `smoke` uses the 200-task sample. Pilot run 30691123806 spent **$77.49 and ~3h** to
  discover this, scored 0.000 across 50 tasks with an EACCES traceback in all 50 rollouts,
  and blamed "the output dir is not writable" — a diagnosis that costs hours, because the
  output dir was fine and so were `spreadsheet/` and the workbooks (0755/0644). Fixed at
  three levels: `fetch_data.sh` normalizes modes on extract (`chmod -R a+rX` — traverse and
  read only; the dataset is read-only INPUT) and re-normalizes the root for trees cached by
  an older revision; the adapter widens the root it can own and then **verifies the mount
  before the first LLM call** (`_preflight_mount`), so an unusable mount aborts in seconds at
  ~$0 instead of burning a full eval; and the denial classifier now recognizes denied
  *reads* anywhere under the mount and reports the traverse fault distinctly from the
  output-dir fault, since the two need different fixes.
- **The optimizer was told to edit `tools.py` on a benchmark that has no tools.** The shared
  `templates/project/optimizer/INSTRUCTIONS.md` is written for a capability that includes
  tool CODE: it instructs "prefer code", names `tools.py` and tau2's `get_*_details`, and its
  self-check demands "edits across BOTH policy.md AND tools.py". SpreadsheetBench's
  capability is `[system-prompt]` — a single `prompt.md` — so that guidance contradicts the
  correctly-rendered "what you are editing" block and sends the optimizer hunting for code.
  In run 30691123806 it found some: `cand_0002` scored 0.567 by patching **`adapter.py`** to
  chmod the data root while leaving `prompt.md` byte-identical to the seed, so that run's
  apparent 0.000 → 0.567 gain was infrastructure repair, not capability. A prompt-only
  instructions template (`INSTRUCTIONS.prompt-only.md`) now ships alongside the default:
  prompt-appropriate levers (output contract, ordered/unavoidable step, worked method,
  narrowing predicate, consolidation), an explicit boundary that the adapter/harness/scorer
  are not editable, and a rule that an ENVIRONMENT fault is to be *diagnosed and handed
  back*, not worked around. `run_suite.sh` selects it for the spreadsheetbench arm at the
  path `cli.py` already defaults to, and additionally pins it by ABSOLUTE path — a relative
  `optimizer_instructions_file` resolves against different cwds in check vs run and can
  silently fall back to the generic template (#252), which would erase this fix with no
  error. That spec line is empty (a verified no-op in both the PyYAML and the fallback
  parser) for every other benchmark, so no `core/` change was needed and tau2's
  code-bearing guidance is untouched.
- **A running `pilot` leg was invisible on the benchmarks page.** `site/benchmarks.js`'s
  `JOB_RE` hardcoded `smoke|full`, so it never matched the `pilot / spreadsheetbench` job name:
  no "Running now" entry and no way to open the run's UI while it executed. Nothing errored —
  the run simply could not be seen. The tier is now matched generically (the bench allowlist
  stays explicit so "plan legs"/"aggregate history" still never match), and the history table's
  tier filter offers `pilot`. A test ties the site's matcher to the workflow's `TIERS` list so
  adding a tier cannot silently hide it again.

### Fixed
- **gpt-5.x rejected our temperature override, failing every rollout at $0.00 spend.** The
  gateway answers `400 Unsupported value: 'temperature' does not support 0.0 with this model.
  Only the default (1) value is supported.` — so run 30682720920 lost an entire pilot: all 60
  tasks errored on their first LLM call, the run finished in 9 minutes having billed nothing,
  and reported **success** with a clean-looking 0.000. `model_config` (shared by five adapters)
  now sends no `temperature` for model families that pin it, making the effective temperature
  the model's own default — 1 for gpt-5.x, the only value they accept. Safer than sending the
  value the error names, since a deployment may reject the parameter outright. A blank or
  `default`/`model`/`none` TEMPERATURE now also means "use the model default"; every other
  model still gets 0.0, so this is a no-op for tau2/swebench/skillsbench.
- **An infra-dominated run reported success.** Completion is not sufficient: a run whose every
  rollout died on infrastructure still writes `baseline.json`/`final.json`, records iterations,
  passes the gate, and publishes 0.000 to `benchmark-history` as though it measured something.
  `assert_run.py` now FAILS when more than `--max-infra-frac` (default 0.5) of baseline tasks
  are infrastructure errors, reusing `metrics.py`'s existing `_infra_task` rule — which already
  rendered those tasks as `⚠️ infra-error` in the report while the job went green. Verified by
  replaying run 30682720920's real `baseline.json`: the old gate exits 0, the new one exits 1.
  A genuine all-zero run with no infra errors still passes.

### Added
- **`pilot` tier — a cost/runtime measurement rig for SpreadsheetBench.** Answers the three
  things a ~$450 full run depends on and nobody has measured: cost and wall-clock per rollout at
  `MAX_TURNS=30` (every existing anchor is smoke at 5 turns, so it does not transfer), whether
  `azure/gpt-5.5` works on the gateway at all, and recalc throughput at non-trivial volume.
  60 tasks drawn **only from `full`'s train ids**, so `full`'s selection and test splits stay
  untouched. Its split is deliberately not 2:1:7 but 5/50/5 — `val` sized to be a solid anchor
  (full's is 91, so one pilot iteration extrapolates directly), `test` tiny because `finalize`
  evaluates it twice and teaches nothing new. **Pilot rewards are not comparable to anything**,
  which is why the tier is excluded from `tier=all`: the aggregate job publishes every leg to
  `benchmark-history` and sweeping it in would put meaningless rows on the benchmarks page.
- **Tiers are now populated per benchmark.** The planner only emits a leg when
  `ci/benchmarks/<bench>/<tier>/tasks.json` exists. `run_suite.sh` already no-opped on a missing
  file, but emitting the leg anyway claimed a slot on the single serialized self-hosted runner
  just to warn and exit — the waste the planner was introduced to remove. A partially-populated
  tier (only one benchmark ships `pilot/`) now costs the others nothing. Verified no-op: all 30
  pre-existing dispatch/label selections produce byte-identical legs.

### Added
- **SpreadsheetBench full tier can now produce a SkillOpt-comparable number.** Four gaps closed,
  all without touching `core/`:
  - **Held-out split.** A tier that commits `<bench>/<tier>/split_ids.json` now gets that exact
    disjoint split instead of the default no-holdout FIT split (`train == val == test`), so
    `finalize` yields a real generalization number rather than a fit. `full/split_ids.json` ships
    182/91/639 over all 912 tasks, generated by `spreadsheetbench/utils/make_split.py`, which
    reconstructs SkillOpt's *stated default* (`split_seed=42`, 2:1:7 — arXiv 2605.23904). Their
    SpreadsheetBench-specific split and task count are not published, so this is a documented
    reconstruction, **not** a reproduction; the tier README says so. The loader fails loudly on a
    split that overlaps, omits tier tasks, or has an empty val/test — a stale split silently
    evaluating a different task set would invalidate a whole comparison.
  - **Seeds.** `split_seed` is threaded into the generated spec (default 0 = previous behaviour).
    With a committed split the partition is fixed, so it varies only per-trial rollout seeding,
    which is what makes the "≥3 seeds" requirement possible on one split. Driven by the repo
    variable `BENCH_SPLIT_SEED` because `workflow_dispatch` caps inputs at 10 and that list is full.
  - **Agent turns.** SkillOpt runs SpreadsheetBench with up to **30** turns; the adapter default
    is 5, a real handicap on a multi-round benchmark. Full now uses 30; smoke stays at 5 so its
    numbers remain comparable to its own history.
  - **Scope labeling.** `actions: [edit]` is *not* machine-enforced (nothing in `core/` or
    `skills/` reads it); scope comes from `capabilities: [system-prompt]` over a single
    `prompt.md`, which is a closer match to "skill text only" than `skill-package` would be.

### Changed
- **SpreadsheetBench formula recalculation is no longer serialized.** The vendored
  `just_open_libreoffice` lets soffice use its default user profile, so concurrent instances
  conflict and it had to run behind a process-global lock — the full tier's scoring bottleneck at
  912 x 3 = 2,736 serialized soffice startups per evaluation, unaffected by
  `SPREADSHEETBENCH_CONCURRENCY`. `_recalc_workbook` replaces it, giving each invocation its own
  `-env:UserInstallation` profile, capturing output (the vendored helper printed on every failure
  path), leaving the workbook untouched when recalc fails, and reporting failure rather than
  raising. Verified against a fake soffice for profile uniqueness, concurrency, in-place
  replacement, timeout/exit/missing-binary handling and stdout silence.

### Fixed
- **SpreadsheetBench rollouts could segfault the whole run (pandas 3.x + PyArrow strings).**
  `_spreadsheet_preview` builds its preview with `pd.read_excel`; pandas 3.x makes `str`
  columns `ArrowStringArray`, so construction goes through pyarrow's C++ layer. Called
  concurrently from the rollout thread pool that crashed with SIGSEGV in
  `ArrowStringArray._from_sequence` — uncatchable, so one bad preview killed the algorithm
  process and every completed iteration with it (run 30634898569 lost 68 minutes and ~$6
  after an accepted baseline). The adapter now pins `mode.string_storage = "python"` once per
  process, so the crashing frame is never reached; verified on pandas 3.0.5 / pyarrow 25.0.0
  that the preview text is byte-identical to the default, so the agent's prompt — and result
  comparability — are unchanged. Set once at import rather than per call, because
  `pd.option_context` restores a process-global option on exit and would race the other
  rollout threads. Guarded by both runtime tests and dependency-free AST checks, since
  `core[dev]` has no pandas and a skipped guard is no guard.
- **A failed benchmark run was recorded as `"conclusion": "success"`.** The completion gate
  (`Assert the suite run completed`) ran *after* `Write run metadata`, and `job.status` is
  evaluated when a step runs — so a run that crashed mid-optimization and failed the gate still
  wrote `success` into `runmeta.json`, which the aggregate job then published to
  `benchmark-history`. Runs 30553822478 and 30608405812 are both recorded as successes on the
  history page despite failing. The gate now runs before the publishing steps; everything
  downstream is `if: always()`, so metrics/UI/artifacts/PR-comment are still published on
  failure — only the recorded conclusion changes.
- **Command-injection vector in the benchmark job's metadata step.** `github.head_ref` (an
  attacker-controlled PR branch name) was interpolated straight into an inline script on a
  **self-hosted** runner. It now travels via the environment, and both free-form fields
  (`branch`, `source`) are emitted as JSON string literals — shell quoting alone let a branch
  name containing a double quote produce an unparseable `runmeta.json`. Verified against 24
  combinations of hostile branch name x event x job status. `benchmarks.yml` is now
  actionlint-clean.

- **SpreadsheetBench formula recalculation was silently never running (#256).** #240 widened the
  *directories* the adapter creates so the uid-1000 container could write its output; the output
  *file* it writes is still owned by uid 1000 at ~0644, so the host-side scorer could not rewrite
  it. `just_open_libreoffice` recalculates into a `/tmp` tempdir and moves the result back —
  cross-filesystem, so `shutil.move` falls back to `copy2`, which opens the container-owned file
  for writing and dies with `[Errno 13] Permission denied: <n>_<id>_output.xlsx`. The adapter
  swallowed that with `except Exception: pass`, so comparisons ran on **stale cached values** and
  formula-only cells read as empty — every score a floor, and the noise looked like model variance
  (baseline 0.293 vs 0.393 on two runs of the same 10 tasks). `chmod` cannot fix this (you may not
  chmod a file you do not own), so `_reclaim_container_file` replaces the file with a byte-identical
  copy we own — the create and rename need write+execute on the *directory*, which is already
  `0o777` and deliberately non-sticky for per-rollout dirs. A recalc that still fails is now
  reported as an `INFRASTRUCTURE:` line in the task feedback instead of being swallowed, so the
  optimizer is told not to spend budget on it.
- **A native crash in a phase process left no evidence (#257).** Run 30608405812's algorithm step
  died with `{"returncode": -11, "signal": "SIGSEGV"}` and nothing usable: a segfault has no Python
  traceback, and `_step_failure` captured only `stderr[-8000:]` — a window filled entirely with
  routine per-rollout scoring chatter emitted long after the crash-relevant output. Now:
  `cap_evolve` enables `faulthandler` on import (stderr only, so the stdout JSON contract is
  untouched; opt out with `CAPEVOLVE_NO_FAULTHANDLER=1`), the captured stderr keeps a head *and* a
  tail with an explicit omission marker, and the signal hint is signal-specific — SIGSEGV no longer
  misdirects the reader to the OOM killer and `dmesg`.
- **A printing scorer no longer destroys a completed run (`cap-evolve run` stdout contract).**
  `harness.evaluate_candidate` now wraps the whole run+score body in
  `redirect_stdout(sys.stderr)`, not just the rollout pool. Only the RUN phase was guarded
  (`run_trials_pool`, for tau2's progress output); SCORING was free to print, and
  SpreadsheetBench's vendored comparator prints `"Cell values in the specified range are
  identical."` on every *passing* check (its LibreOffice recalc helper prints on every
  failure path). That prose landed on the baseline phase's stdout, so `cap-evolve run`'s
  `json.loads(proc.stdout)` died with `Expecting value: line 1 column 1` — *after* an
  11-minute, $2.65 baseline had already succeeded and been written to disk, and before any
  optimization iteration ran ([run 30553822478](https://github.com/skillberry-ai/cap-evolve/actions/runs/30553822478)).
  The bug was latent until spreadsheetbench first scored above zero: no passing comparison,
  no print. As a second line of defense, `cli._json_payload` now extracts a phase's JSON
  payload from stdout newest-object-first instead of assuming the buffer is pure JSON, so
  one stray `print` anywhere under an adapter can no longer discard finished work — while
  stdout carrying no JSON at all still fails loudly.
- **Benchmark CI robustness (skillberry-1 self-hosted runner).** Three fixes so a broken
  runner or gateway is *loud*, not a silent all-0.000 "success": (1) `ci_setup.sh` now
  installs + hard-verifies the `claude-code` optimizer CLI — when it was missing the
  optimizer failed every iteration (`cli_present:false`) and every task reported
  `best=seed`/0.000; (2) `ci_setup.sh` adds a **model-gateway budget preflight** — one
  tiny gpt-oss call that aborts with a clear error on `429 budget_exceeded` (the shared
  LiteLLM gateway hitting its spend cap 429s both the agent and the optimizer, killing
  every rollout with `INFRASTRUCTURE_ERROR`); (3) `run_suite.sh` iterates the task list on
  FD 3 (+ `run_task </dev/null`) so the optimizer subprocess reading stdin can no longer
  DRAIN the here-string and cut the suite off after one task. `metrics.py` now detects an
  infra-dominated eval (majority trials errored + reward≈0) and renders it as
  `⚠️ infra-error`, excluding it from the suite mean/flip counts so a gateway outage no
  longer looks like a capability regression.

### Added
- **`evograph` — evo-graph weakness-graph algorithm and dashboard view.** New agent-mode
  algorithm skill (`skills/algorithms/evograph/`, the 20th skill) that clusters failing
  tasks into a weakness graph to steer edits, plus its own mounted dashboard view
  (`scripts/view.py` + a self-contained frontend bundle) surfaced inside the cap-evolve
  dashboard.
- **Per-algorithm custom dashboard views.** The dashboard backend gains
  `custom_view.py`; an algorithm skill may ship its own view, iframe-mounted into the
  run deep-dive alongside the default template.
- **SWE-bench oracle mode + calibrated smoke selection.** The SWE-bench adapter gains
  `SWEBENCH_ORACLE=1`, which attaches the "Oracle" retrieval context (the file[s] the
  gold patch touches, from `princeton-nlp/SWE-bench_Lite_oracle`'s `text` field) to the
  prompt so a single-shot mid-tier reader (gpt-oss-120b) can produce a diff that actually
  applies — blind problem-statement-only prompting is near-hopeless for weaker readers.
  Scoring still runs on the base dataset (eval path unchanged); off by default. Adds
  `<patch>…</patch>` extraction for the oracle output contract. New offline dev tool
  `ci/benchmarks/swebench/utils/select_candidates.py` builds a candidate pool (Verified∩Lite,
  Easy `<15 min` difficulty, single-file/small-patch, oracle-context under a token budget)
  used to pick the swebench smoke tier's 5 tasks (`ci/benchmarks/swebench/smoke/tasks.json`),
  which now run through the same `run_suite.sh` path (baseline + optimized in one run) as
  every other benchmark's smoke tier. `select_candidates.py` and its output
  (`utils/smoke_candidates.json`) live under `utils/` — not read by CI, only for
  re-picking tasks later.
- **SkillsBench smoke tier aligned with tau2/swebench.** `ci/benchmarks/skillsbench/smoke/tasks.json`
  grows from 2 tasks (tag `hard`) to all 10 tasks the adapter's `TASK_IDS` allowlist
  supports (tag `repr`, matching tau2's count and the tau2/swebench tag convention) —
  the same pool already used and baselined in `docs/REPRODUCE_skillsbench.md` (baseline
  pass rate 0.333, not 0). `ci/benchmarks/README.md`'s "Hard-only suite" framing is
  reworded to "Calibrated-headroom suite" to match this and swebench's own
  `select_candidates.py` selection goal (nonzero but not saturated at baseline), rather
  than the stricter "every curated task has baseline reward 0" claim neither benchmark
  actually satisfies.
- **Adapter-native batch scoring (`score_batch`).** New optional adapter hook,
  `score_batch(tasks, rollouts) -> {task_id: Score}` — the scoring-side counterpart to
  `run_batch`/`run_trials` (see `docs/ADAPTER_CONTRACT.md`). The harness calls it once
  per trial instead of looping `score()` per task; any task id it omits falls back to a
  single `score()` call, so a partial implementation can never silently drop a score.
  The SWE-bench adapter now implements it, batching a trial's instances into **one**
  `swebench.harness.run_evaluation` call with a comma-separated `--instance_ids` list —
  previously every trial ran one Docker-harness subprocess per instance with nothing for
  `--max_workers` to parallelize over, so `SWEBENCH_MAX_WORKERS=10` (already set in CI)
  was a no-op. Adapters that don't implement `score_batch` are unaffected.

### Fixed
- **tau2 adapter no longer races tau2's global RNG seed** across concurrent trials
  (`templates/adapters/tau2_bench/adapter.py`), so per-trial `seed` is honest under
  parallelism.
- **Optimizer cost is recovered on a non-zero optimizer exit** (`core/cap_evolve/harness.py`)
  instead of being dropped, so a crashed optimizer iteration still reports its spend.

## [0.1.0] - 2026-07-27

Initial release. Tag [`v0.1.0`](https://github.com/skillberry-ai/cap-evolve/releases/tag/v0.1.0)
at commit `1a24604`; `core/pyproject.toml` version `0.1.0`. The date is the GitHub
release's `publishedAt` (`2026-07-27`), not the tag-commit date (`2026-07-26`), because
Keep a Changelog dates the *release*.

### Added
- Honest-eval core (`cap_evolve`): seeded splits with a sealed test set,
  significance gate, multi-trial variance, pass^k + pass@k, bootstrap CIs.
- **19 Agent Skills**: phases (intake, implement-and-check, baseline, evaluate,
  diagnose, gate, finalize, report), capabilities (system-prompt, tools, mcp-tool,
  skill-package), algorithms (**hill-climb** with `--focus all|cyclic|hardest-first`,
  **gepa**, **skillopt**, **agent-optimize**), one **run-optimizer** skill backed by
  `optimizers/registry.yaml` (claude-code, codex, gemini-cli, opencode, openclaw,
  ibm-bob, generic, mock), and orchestrate + a `using-cap-evolve` session-start router.
- **`gepa`** (flagship): real GEPA — two-stage minibatch-then-full-val economy,
  per-instance Pareto frontier with frequency-weighted parent sampling, trace-based
  reflective dataset, round-robin component focus, system-aware merge across lineages,
  rollout/metric-call budget, eval cache (arXiv:2507.19457).
- **`skillopt`** (flagship): epochs × mini-batches with a textual learning rate
  (integer edit budget on a constant|linear|cosine schedule), within-epoch
  rejected-edit buffer, and a gated epoch-boundary slow/meta update (arXiv:2605.23904).
- Git-backed iteration store (default) + optimizer memory (MEMORY.md/STATE.md/rejected.jsonl).
- **Self-contained** `dashboard.html` (no CDN): KPI strip, cumulative-best stair,
  tasks×iterations pass/fail heatmap, per-iteration diff, lineage tree (merges as
  multi-parent), optimizer-vs-runner cost/tokens/latency, annotations — plus the
  `report` phase's `--terminal` ANSI report for in-chat progress.
- **Claude Code plugin** (`plugins/cap-evolve/`, install `claude --plugin-dir
  ./plugins/cap-evolve`): every skill as `/cap-evolve:<skill>` (dual-mode: standalone
  slash command + orchestrator-callable + headless JSON), honesty **hooks** (PreToolUse
  denies edits to the sealed test/gold; Stop/SubagentStop block until `cap-evolve check`/
  the gate is green) in **core-owned scripts**, read-only diagnoser + writer proposer
  subagents, and the `using-cap-evolve` router.
- Host-agnostic installer.
- Examples: toy_calc, skillsbench, tau2_airline — the last a
  real 50-task × 10-trial run, val **0.536 → 0.712** (best candidate `cand_0007`,
  +0.176 / +32.8% relative; *fit metric*, `train == val == test`, so the test number
  0.694 pass@1 is not held out). Baseline val, best val and the delta come from
  [`benchmarks/tau2/examples/airline/run_full/ui/data/runs_run_full.json`](benchmarks/tau2/examples/airline/run_full/ui/data/runs_run_full.json)
  (`summary.baseline_val = 0.536`, `summary.best_val = 0.712`, `best_id = cand_0007`,
  `delta_abs = 0.176`, `delta_pct = 32.8`); the sealed-test `0.694` comes from
  [`benchmarks/tau2/examples/airline/run_full/final.json`](benchmarks/tau2/examples/airline/run_full/final.json)
  (`test.reward` / `test.pass_at_k.1`). Canonical prose:
  [`docs/RESULTS.md`](docs/RESULTS.md).
- **`cap-evolve run --resume`** — continue an interrupted run (pod eviction, crash,
  timeout) from its last completed state instead of starting over. Reopens the run dir
  (`--run-ts`, else the latest under the base) via `RunDir.create(exist_ok=True)` so it
  no longer fails with `FileExistsError`; skips the baseline when it already ran; picks
  the loop up at iteration N+1 from the current best (spend, journal, git history, and
  the test seal are all preserved); and skips a re-finalize when the test seal is already
  burned. Explicit budget flags (`--max-iterations`, …) **extend** a resumed run. Works
  across every algorithm — `hill-climb`/`skillopt` already resumed from rollouts, and
  **`gepa` now reconstructs its full pool/lineage/frontier** from the run dir (a tiny
  `gepa_state.json` checkpoint + rollouts) so its Pareto search continues where it stopped.
- **Consuming-LLM profiles.** Declare the runtime/consuming model via `target_model`
  (a concrete model id or a capability tier: `frontier|strong|mid|weak`) in
  `capevolve.yaml`. The optimizer prompt (new `{{TARGET_READER}}` block) and the
  capability guidance now adapt their proposed edits to that reader — a weaker reader
  gets more explicit rules, worked examples, literal slot-filling docs, and code
  enforcement; a frontier reader gets leaner prose that explains the *why*. This is
  DISTINCT from `optimizer_model` (which proposes the edits). `cap-evolve check` warns
  (non-blocking) when the declared consuming model's tier differs from the runner's
  actual model (via an optional `adapter.runner_model()` hook). Report + dashboard
  surface the consuming model alongside the optimizer model. Blank `target_model`
  preserves prior behavior exactly; optional `target_profile_file` overrides a tier's
  built-in brief. The tau2-airline example opts in (`gpt-oss-120b`, tier `mid`).
- **Six more coding agents as optimizers** — `cursor` (Cursor `cursor-agent`),
  `droid` (Factory Droid), `copilot` (GitHub Copilot CLI), `kimi` (Moonshot Kimi),
  `pi` (earendil-works Pi), and `antigravity` (Google `agy`, a configurable wrapper).
  This brings cap-evolve's supported coding-agent set to parity with
  [obra/superpowers](https://github.com/obra/superpowers). Each is **one row** in
  `skills/optimizers/registry.yaml` (verified headless command, except `antigravity`
  which reads `CAPEVOLVE_ANTIGRAVITY_CMD` because its auth is Google-Sign-In-only and
  its non-interactive approve flag is unconfirmed) plus a per-CLI
  `run-optimizer/references/<name>.md`. `install.sh --host` learns each one's skills
  dir. No core/runner changes — the registry-driven `run-optimizer` already generalizes.
- **Per-iteration optimizer dollar cap** (`optimizer_usd_per_iter` in `capevolve.yaml`):
  threaded through `run-optimizer --usd-budget` into a new registry `usd_budget_flag`,
  enforced natively by the optimizer CLI where supported (claude-code →
  `--max-budget-usd N`). Optimizers without a native $ cap (e.g. ibm-bob) ignore it and
  are bounded by `optimizer_max_turns` / the cumulative `max_optimizer_usd`.
- intake `INPUTS.md` now covers the **runner model + credentials + custom
  OpenAI-compatible/RITS endpoint** and **obtaining/installing a benchmark repo** (with
  the resolved commit recorded), aligning the interview contract with the README.

### Fixed
- Scaffolded project adapter template (`templates/project/adapters/adapter.py`) matched
  the real `CapabilityAdapter` contract: abstract `tasks` / `run_target(task, ctx, *, seed)`
  / `score`, with `materialize`/`live`/`apply`/`run_batch` documented as optional
  overrides. The old stub used a stale `run_target(task, candidate_dir, split)` signature
  and presented `apply` as a 4th abstract method, which a filled-in body could make the
  stub-probe silently pass.
- Honest-eval core (`cap_evolve`): seeded splits with a sealed test set,
  significance gate, multi-trial variance, pass^k + pass@k, bootstrap CIs.
- **20 Agent Skills** (one per `skills/<component>/<name>/SKILL.md`): phases (intake,
  implement-and-check, baseline, evaluate, diagnose, gate, finalize, report), capabilities
  (system-prompt, tools, mcp-tool, skill-package), 5 algorithms — 3 run-executable
  (**hill-climb** with `--focus all|cyclic|hardest-first`, **gepa**, **skillopt**) plus 2
  agent-mode (**agent-optimize**, **evograph**) — one **run-optimizer** skill backed by
  `optimizers/registry.yaml` (claude-code, codex, gemini-cli, opencode, openclaw, ibm-bob,
  generic, mock), and orchestrate + a `using-cap-evolve` session-start router.
- **`gepa`** (flagship): real GEPA — two-stage minibatch-then-full-val economy,
  per-instance Pareto frontier with frequency-weighted parent sampling, trace-based
  reflective dataset, round-robin component focus, system-aware merge across lineages,
  rollout/metric-call budget, eval cache (arXiv:2507.19457).
- **`skillopt`** (flagship): epochs × mini-batches with a textual learning rate
  (integer edit budget on a constant|linear|cosine schedule), within-epoch
  rejected-edit buffer, and a gated epoch-boundary slow/meta update (arXiv:2605.23904).
- Git-backed iteration store (default) + optimizer memory (MEMORY.md/STATE.md/rejected.jsonl).
- **Self-contained** `dashboard.html` (no CDN): KPI strip, cumulative-best stair,
  tasks×iterations pass/fail heatmap, per-iteration diff, lineage tree (merges as
  multi-parent), optimizer-vs-runner cost/tokens/latency, annotations — plus a
  `cap-evolve report --terminal` ANSI report for in-chat progress.
- **Claude Code plugin** (`plugins/cap-evolve/`, install `claude --plugin-dir
  ./plugins/cap-evolve`): every skill as `/cap-evolve:<skill>` (dual-mode: standalone
  slash command + orchestrator-callable + headless JSON), honesty **hooks** (PreToolUse
  denies edits to the sealed test/gold; Stop/SubagentStop block until `cap-evolve check`/
  the gate is green) in **core-owned scripts**, read-only diagnoser + writer proposer
  subagents, and the `using-cap-evolve` router.
- Host-agnostic installer.
- Examples: toy_calc, json_extract, date_tool, skills_bench, tau2_airline
  (real run: 0.46 → 0.80 on 50 tasks).
- `--resume` to continue a run from its current best.

### Changed
- **Skill library collapsed (26 → 19).** The 8 per-CLI optimizer skills became one
  `run-optimizer` skill + a one-row-per-optimizer `optimizers/registry.yaml`; the
  three hill-climb algorithm clones (all-at-once / cyclic / hardest-first) became one
  `hill-climb` skill with `--focus`. Adding an optimizer is now one YAML row.
- **Adapter contract changed** to `tasks(split)` · `run_target(task, ctx, *, seed)` ·
  `score(task, rollout)` · pure `materialize(candidate_dir, edits)` + a `live(candidate_dir)`
  context manager. `apply()` is retained as a back-compat hook. A per-trial `seed` is
  threaded into `run_target`, so pass^k measures real variance.
- **Honest-eval upgrades:** the **paired** significance gate is the default (the engine
  auto-selects it because candidate & current share the val tasks); test seal is now
  **seal-on-success** (a finalize crash no longer burns the headline); infra-vs-capability
  failures use a structured `Rollout.error` signal instead of substring-matching feedback.

### Fixed
- **Benchmark CI robustness (skillberry-1 self-hosted runner).** Three fixes so a broken
  runner or gateway is *loud*, not a silent all-0.000 "success": (1) `ci_setup.sh` now
  installs + hard-verifies the `claude-code` optimizer CLI — when it was missing the
  optimizer failed every iteration (`cli_present:false`) and every task reported
  `best=seed`/0.000; (2) `ci_setup.sh` adds a **model-gateway budget preflight** — one
  tiny gpt-oss call that aborts with a clear error on `429 budget_exceeded` (the shared
  LiteLLM gateway hitting its spend cap 429s both the agent and the optimizer, killing
  every rollout with `INFRASTRUCTURE_ERROR`); (3) `run_suite.sh` iterates the task list on
  FD 3 (+ `run_task </dev/null`) so the optimizer subprocess reading stdin can no longer
  DRAIN the here-string and cut the suite off after one task. `metrics.py` now detects an
  infra-dominated eval (majority trials errored + reward≈0) and renders it as
  `⚠️ infra-error`, excluding it from the suite mean/flip counts so a gateway outage no
  longer looks like a capability regression.
- Scaffolded project adapter template (`templates/project/adapters/adapter.py`) matched
  the real `CapabilityAdapter` contract: abstract `tasks` / `run_target(task, ctx, *, seed)`
  / `score`, with `materialize`/`live`/`apply`/`run_batch` documented as optional
  overrides. The old stub used a stale `run_target(task, candidate_dir, split)` signature
  and presented `apply` as a 4th abstract method, which a filled-in body could make the
  stub-probe silently pass.
- Skill names are hyphenated to comply with the Agent Skills `[a-z0-9-]` rule.
