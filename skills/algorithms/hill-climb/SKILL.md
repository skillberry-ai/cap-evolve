---
name: hill-climb
description: Runs a global hill-climb optimization loop where the parent is always the current best candidate and the val significance gate decides acceptance, while the proposer learns from train. Use as the algorithm for most runs — the first run on a new project, binary pass/fail scorers, and small task sets. Pick how each iteration's reflection is focused with --focus all (every failing task), cyclic (one task at a time), or hardest-first (lowest-scoring first). Switch to gepa when rollouts are expensive and per-task feedback is rich, or skillopt when you want an annealed edit budget.
component: algorithm
argument-hint: "--run-dir DIR --project DIR --optimizer CMD [--focus all|cyclic|hardest-first]"
allowed-tools: Read, Write, Bash
provides: [candidate]
needs: [scores, traces, candidate]
---

# hill-climb — one loop, three focus schedules

Greedy search over candidates: the parent is always the run's current best, and a
child replaces it only by clearing the val significance gate. The test split is
never touched here — that is `finalize`.

**Requires `baseline` first.** Without `--resume` the loop reads the seed's val
result from `<run-dir>/baseline.json` (`scripts/run.py:121-122`); with no run state
it raises `FileNotFoundError: no run state at .../state.json`. `--resume` instead
reads the current best's val from its stored rollouts, falling back to
`baseline.json` when the run has no best yet (`run.py:118-122`).

## One iteration, end to end

This is the mechanism the other algorithm skills vary; they describe only their
differences and point back here. One iteration is `harness.run_step`
(`core/cap_evolve/harness.py:1409`):

1. **Pick the parent — always the current best** (`harness.py:2224`,
   `run_dir.candidate_dir(run_dir.best_id)`). Copy it to `work/<cand_id>/`; the
   optimizer edits that copy in place, so the parent is never mutated
   (`harness.py:1454-1458`).
2. **Build the prompt.** The parent's per-task rows on the feedback split (train by
   default, see below) are split into
   always-failing / flaky / infra-errored / solid (`harness.py:1775-1795`), rendered
   as the failure index plus an explicit *protect these passing ids* block
   (`harness.py:1803-1879`), and substituted into the project's optimizer-instructions
   template. `--focus` narrows which failures are emphasized; nothing else changes.
   When the previous iteration of the same `hill_climb_loop` call was not accepted, a
   *last rejected candidate vs the current best* block is appended (`_last_reject_block`):
   that candidate's OWN judge feedback on every task it moved by more than 2·SE (all val
   tasks, whatever `--focus` is), worse first, so its edit can be compared with the best's
   feedback on the same tasks. It shares the failure index's feedback budget (at most half
   of it). It follows the same rules as LEDGER.md: no block with the history ablation off;
   under `ledger_noise_guard` below `ledger_min_trials` the changed tasks are listed with no
   worse/better claim; only proposer-visible (feedback-split) tasks are shown. Under
   `hc_feedback_split: train` the candidate was judged on val only, whose per-task results
   are sealed, so the block is the verdict alone (the two val aggregates, no task, no
   feedback). After a resume, the first iteration has no block.
3. **Inject context and memory.** Full trajectories, capability guidance, and the four
   cross-iteration files land in the workdir (`harness.py:1062-1094`) — see
   `references/run-step.md`.
4. **Optimize.** The optimizer command mutates the workdir. A crash is caught, logged,
   and left as an unchanged copy of the parent, so the gate simply rejects it — a
   wasted iteration, not a dead run (`harness.py:1486-1500`).
5. **Evaluate on val only** (`harness.py:1516`): the EDITED candidate is scored on every
   val task, at `--n-trials` trials per task. The parent is not re-measured: its side of
   the comparison is its STORED val result (the seed's from baseline, a champion's from
   the evaluation that accepted it; rule P's confirmation is the exception, it re-measures
   both arms on fresh seeds).
6. **Gate.** With per-task data on both sides the paired test is chosen automatically:
   accept iff mean per-task Δ (edited candidate − stored parent result, per val task) >
   `k`·SE of those paired deltas (`harness.py:1524-1532`). `--no-regression` adds a
   second, harder condition on top.
7. **Champion on train (train feedback only).** Under train feedback, an accepted
   candidate is run once on the full train split at `--n-trials` (budget-reserved; an
   unfunded eval stops the loop) so the next prompt shows its own train failures. A
   rejected candidate is never run on train. If this eval raises, it is retried once
   before the next prompt; if that fails too, the prompt's failures and `trajectories/`
   both stay the previous champion's, and the prompt says so.
8. **Commit.** *Every* candidate is snapshotted — accepted and rejected — so any
   iteration can be diffed (`harness.py:1557`); the version store commits it
   (`harness.py:1609-1612`). Only an accepted candidate calls `set_best` and becomes
   the next parent (`harness.py:1558-1559`); a rejected one is filed in the rejected
   memory that feeds the next prompt (`harness.py:1607-1608`).

**Why the parent is always the current best.** The gate already guarantees every
accepted candidate is a real improvement on val, so the best candidate is the only
one with evidence behind it — forking anything else spends budget on a lineage
already known to be worse. The cost is that a candidate which trades one task class
for another can never be kept as a specialist; wanting that is the reason to use
`gepa`, whose per-instance Pareto frontier keeps specialists on purpose.

**Why the bar is Δ > k·SE, not Δ > 0.** Rewards are estimates from a finite sample
of tasks and trials, so about half of all *no-op* edits measure as a small positive
Δ by chance. Accepting on Δ > 0 therefore ratchets on noise: val creeps up, the
sealed test does not move, and the run reports a gain that was never there. The bar
is the noise scale itself, so a win has to be larger than the measurement error that
produced it — but it is a screening heuristic, not a significance test with a chosen
alpha: a no-op candidate still clears the shipped default `k_se = 0.2` about 42% of
the time per iteration, ~99.6% over 10 accept-replaces-parent iterations (at
`k_se = 1.0`, ~16% per iteration, ~82% over 10); there is no multiplicity correction
across iterations. Measured in `core/tests/test_gate_false_accept_calibration.py`
(issue #756). `phases/gate` owns the full statement of the decision and its modes.

## Which split the proposer learns from (`hc_feedback_split`)

Spec key `hc_feedback_split` (env `CAPEVOLVE_HC_FEEDBACK_SPLIT` wins over the spec):
`train`, `val`, or `auto` (the default). It is resolved once per run from the frozen
splits, frozen in `state.json`, and logged as an `hc_feedback_split` event.

- **`auto`** is `train` when the train and val ids differ as sets, and `val` when they
  are the same set (then nothing changes).
- **`train`**: the trajectories, the failure index, the passing block, the focus order,
  LEDGER's broke/fixed columns and `prior_iterations/<id>/trajectories/` all come from
  TRAIN. The gate is unchanged: every candidate is measured on val against the parent's
  val. **The guarantee:** val task ids and per-task val results are not in the run tree and
  not in anything handed to the proposer (prompt, trajectories, LEDGER/JOURNAL/RUNMAP,
  `prior_iterations/`, `rejected.jsonl`/`history.jsonl`, events, `graph.jsonl`); it gets the
  val verdict and aggregates (reward, Δ). They live in the sealed dir instead: the val
  rollouts and ledger rows, the val id list (`splits_full.json`; the run tree's `splits.json`
  keeps train and test), the seed's and the finalists' per-task val results (`baseline.json`
  and `final.json` keep the aggregates), per-step broke/fixed lists with the gate's raw
  reason (`steps.jsonl`) and quarantine ids. Gate reasons and evaluation errors reach the logs
  with ids replaced; a purely numeric id is replaced only where it is quoted. The sealed dir
  is OUTSIDE the run tree but its path is recorded in `state.json`, so an unsandboxed proposer
  that deliberately follows it can still read it, as in pooled mode; enforcing read isolation
  (a sandbox that mounts only the work dir, or a read-deny hook) is separate hardening, not
  part of this. The report phase, which runs after the search, writes `report.md` /
  `dashboard.html` into the run dir for the operator; those may show per-task val results. The
  seed's train result comes from baseline. Each ACCEPTED candidate is run once on train (the run's
  `--n-trials`), so LEDGER compares the champion's train results with its parent's; a
  rejected candidate is never run on train. Cost: |train| × n_trials extra rollouts per
  accept, charged to `max_metric_calls` and always reserved first; a champion train eval
  that cannot be funded is logged (`champion_train_unfunded`) and stops the loop. A task id
  that is in BOTH train and val (an overlapping split, `n_overlap` in the event) is a train
  task too, so its train results are shown; the guarantee covers the val-only ids. The value
  is frozen: a later spec/env change is logged (`frozen: true`) but does not switch it. A
  run started before this key existed (iterations already spent, nothing frozen) stays
  `val`, even under an explicit `train`: its proposer has already read val.
- **`val`** is the loop as it was before: the proposer reads val, the gate decides on val.

Not used under rule P2 / `split_mode: pooled` / HC-2, which have their own F/C split: an
explicit `train` there is a logged no-op (`ignored: true`, logged once per run).

## Focus schedules

| `--focus` | what each iteration emphasizes | when to use |
|---|---|---|
| `all` (default) | every failing feedback-split task — find the one edit that lifts the most | broad capability gaps; the usual choice |
| `cyclic` | one task at a time, round-robin | many distinct, unrelated failure modes |
| `hardest-first` | tasks ordered by the parent's per-task reward ascending, then cycling | a few very hard tasks dominate the gap |

All three index the per-task results of the split the proposer reads (train by default,
val under `hc_feedback_split: val`). Non-regression protection covers that whole split
under every schedule, not just the focused task. `hardest-first` costs no extra
evaluation: it orders off the per-task rewards already in hand.

Back-compat: `--focus all-at-once` is accepted and treated as `all` (`run.py:35`).

## Key flags

Beyond `--run-dir` / `--project` / `--optimizer` / `--focus` / `--max-iterations` /
`--n-trials` / `--resume` (`scripts/run.py`):

- `--gate-mode` (default `auto`) + `--k-se` (default `0.2`) — `auto` lets the engine
  pick the paired gate; `significant|paired|strict|threshold` pin it. Raising `k-se`
  makes acceptance stricter.
- `--protected-paths` — globs sealing the eval surface (scorer, gold, tasks, splits;
  `default` expands to the built-in set). A candidate that edits one is *indecisive*,
  never scored: the measurement would grade a compromised harness, so no reward is
  recorded, the stall counter is untouched, and best is unchanged
  (`harness.py:1440-1446`). Leave this on for any run whose number you intend to
  quote.
- `--capabilities` — comma-separated capability skills under optimization. When empty
  the optimizer receives **no** allowed-edit-space block at all
  (`harness.py:1735-1737`), so it guesses the edit surface from the files.
- `--no-regression` — reject a candidate that lowers any val task the parent scored
  higher on, even when the mean improves.
- `--convergence` — graded plateau signal (`ok` → `warn` → `paradigm_shift` → `stop`)
  appended to the prompt, so a plateau escalates the ask instead of burning the
  remaining iterations on more of what failed.
- `--workers N` — concurrent rollouts per evaluation. Only safe when the adapter's
  `run_target` is thread-safe; a shared client, temp path, or cwd will corrupt scores
  rather than fail loudly.
- `--store git|copy|command` (+ `--store-commit-cmd`) — how each iteration is
  versioned; git is the default and every candidate becomes a commit.
- `--instructions-file`, `--bench-repo`, `--capability-sources`, `--optimizer-name`,
  `--target-model`, `--target-profile-file` — prompt and read-context wiring; `cap-evolve
  run` fills these from the spec.

## Standalone use

```bash
python scripts/run.py --run-dir .capevolve/run_X --project .capevolve/project \
  --optimizer 'python .../run-optimizer/scripts/run.py --name mock --workdir {workdir} --prompt {prompt}' \
  --focus hardest-first --max-iterations 10 --n-trials 4 --protected-paths default
```

## Known gate edge case (issue #351, #766)

Under the paired gate with `k_se = 1.0`, a candidate that improves **exactly one**
val task and changes nothing else has `Δ̄ == SE(Δ)` algebraically. The gate treats
such a tie (equal within a small relative tolerance) as a reject, at every split size.
The default `k_se = 0.2` banks such a one-task gain (the bar is `0.2·Δ̄`); at
`k_se = 1.0` it never banks. Prefer edits that generalize across a class of tasks, which is what the
loop is asking for anyway.

## Agent mode

When `orchestration_mode: agent`, drive the loop yourself with the same mechanism as
above (`hc_feedback_split` applies to the deterministic loop only): parent = current
best, one edit per iteration, evaluate on **val**, gate,
accept → snapshot / reject → revert, seal once with the finalize phase script
(`skills/phases/finalize/scripts/run.py`), then report. `orchestrate` owns the
agent-mode rules; the hill-climb-specific obligation
is that you must reproduce the handover surface `run_step` normally builds —
`LEDGER.md`, `JOURNAL.md`, `PROCESS.md`, `RUNMAP.md` + `prior_iterations/` — and carry
rejected edits into the next iteration's prompt. Skip it and the dashboard goes dark
and the optimizer re-proposes edits already refuted.

## Helpers in the surface (v2, off by default)

When `helpers.enabled` and the surface allows executable files, the proposer should **codify a recurring procedure
into a deterministic helper** once it fails or recurs in 2 or more distinct feedback traces, instead of adding more
prose. A helper must be a general, offline, deterministic function; the pregate lint and `helper_smoke` reject
task ids, copied answers, network use and nondeterminism before any rollout is charged. Details:
`references/helpers.md`.

## References

- `references/helpers.md` — when and how to write a helper, and the checks it must pass. Load when the surface
  allows scripts and a procedure recurs.
- `references/run-step.md` — the shared step's exact contract: the handover files and
  their ownership, the rejected/accepted memory, the version store, the snapshot
  filter, and the tamper path. Load it when you need the contract verbatim, or when
  writing an algorithm that reuses `run_step`. The sibling algorithm skills link this
  file rather than this body.
- `references/focus-schedules.md` — how each schedule builds its focus set. Load when
  choosing between the three or debugging a focus set.
