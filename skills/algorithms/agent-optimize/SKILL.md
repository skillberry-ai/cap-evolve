---
name: agent-optimize
description: 'Free-form optimization algorithm for agent orchestration mode: the conversational agent owns the whole search — reading a digest, proposing big coherent capability edits against failure-cluster hypotheses, probing only missing cells, promoting or pruning on a posterior, merging complementary branches, and sealing test once. Use when orchestration_mode is agent and algorithm_skill is agent-optimize. For a deterministic loop use hill-climb, gepa or skillopt instead.'
component: algorithm
argument-hint: "agent-mode only — set orchestration_mode: agent + algorithm_skill: agent-optimize"
allowed-tools: Read, Write, Edit, Bash, Task
provides: [candidate]
needs: [scores, traces, candidate]
---

# agent-optimize — the loop you own

You are the optimizer. `cap-evolve run` (agent mode) does check -> baseline and hands you `R`. Everything
else is six `act.py` verbs and one `digest.py`; the scripts decide, you judge.

## Honest statistics (read twice)

1. Noise sd of a full-val mean is ~0.05 (30 tasks x 3 trials): only big effects are resolvable. Never
   re-test a within-noise delta; make a bigger edit instead.
2. Never view test traces. Test is sealed, scored ONCE at finalize, and development-exposed after use.

Details only when needed: [`references/stats.md`](references/stats.md).

## Setup

This loop (`digest.py` / `act.py`) is used only when `dag_parallel` AND `active_eval` are both on. With the
stock defaults (`active_eval` is OFF) the host briefs the legacy loop instead
(`docs/archive/agent-optimize-legacy/legacy-SKILL.md`), not this file. To use this loop, put this in
`capevolve.yaml` (or export `CAPEVOLVE_<NAME>=1`):

```yaml
optimizer:
  ablation: {dag_parallel: true, active_eval: true, smart_merge: true, cost_gating: true,
             failure_clustering: true, pregate: true, context_digest: true}
```

What `act.py promote` does when this engine is on: `cost_gating` on judges a candidate with the
`reward_gated` test (`gate_check --mode reward_gated`; its accept threshold is split for `looks` (default 8), but nothing
counts re-runs, so the 8-look limit is not enforced). With `cost_gating` off it uses the posterior rule
(`posterior.py`) instead; the legacy loop's `gate_check` falls back to its legacy mode. The posterior rule's
low false-accept rate (1.6-3.6% in simulation, see issue #764) holds for ONE fixed candidate/champion pair
judged repeatedly as evidence grows. It does not cover many candidates, merges, adaptive proposals or
generalization to test. Report the resolved switches with any result. The digest prints `!! CONFIG: ...` at
the top (after any INFRA line) when any switch is off; fix it before looping if you want the full engine. With
`promotion_rule: P`, `promote` uses the screen-and-confirm rule from `cap_evolve.promotion` instead of either
test above. Switches: [`references/ablation.md`](references/ablation.md).

```bash
R="<run_dir from the handoff>"; P="<project dir>"
S="${CAPEVOLVE_SKILLS_DIR:?set to the skills/ dir}"; A="$S/algorithms/agent-optimize/scripts"
mkdir -p "$R/work"
python "$A/spend.py" --run-dir "$R" --project "$P"      # parses stop_condition; ask the user if constraints.ambiguous
python "$A/digest.py" --run-dir "$R" --project "$P"     # first line must NOT start with "!! CONFIG"
BEST=$(python "$A/digest.py" --run-dir "$R" --project "$P" --format json | python -c 'import json,sys;print(json.load(sys.stdin)["champion"]["id"])')
```

`BEST` is the digest's champion (re-read it after every promote). Read once: `PROJECT.md`,
`capevolve.yaml`, the adapter, the files under `capability_path`, `optimizer/INSTRUCTIONS.md` if
present (benchmark facts only; ignore its "one edit" advice).

## The loop

```bash
python "$S/phases/diagnose/scripts/run.py" --run-dir "$R" --tag "$BEST" --split val --cluster v2 > /dev/null
python "$A/digest.py" --run-dir "$R" --project "$P"
```

Diagnose writes a SLIM `$R/clusters.json` (ids, labels, exemplar trace ids) and the heavy
`clusters_full.json`. Never `cat`/Read `clusters_full.json` (MBs of embedded traces).

1. **Digest.** One screen: budget, noise, clusters (with hypothesis status), branch tips (posterior,
   coverage, P(beat parent/champion)), merge opportunities, pregate warnings, suggestions. Act on it.
2. **Read RAW evidence** for the chosen cluster's exemplar trials: full tool-call args and the full
   conversation, never clips. Split deterministic tool bugs (fix in code) from policy failures.
   [`references/forensics.md`](references/forensics.md) has the dump command and subagent hand-off.
3. **Pick a hypothesis** covering >= 2 tasks (or headroom >= 0.06), or a deterministic tool bug. Write
   it to a JSON file ([`references/clusters.md`](references/clusters.md) for the schema).
4. **Make a BIG coherent edit** under `work/TAG`: policy and tools together when the failure needs both.
   General rules only, never a task id or answer. No single-task edits (their ceiling is below noise).
   Never hide write calls inside a composite tool. Form by failure type:
   [`references/tool-edit-lessons.md`](references/tool-edit-lessons.md).
5. **Propose, probe, decide:**

```bash
python "$A/act.py" propose cand_1 --run-dir "$R" --project "$P" --parent "$BEST"     # 1st call: creates work/cand_1
python "$A/act.py" propose cand_1 --run-dir "$R" --project "$P" --parent "$BEST" --hypothesis-file "$R/work/h1.json"   # 2nd: rule + pre-gate + record
python "$A/act.py" probe cand_1 --run-dir "$R" --project "$P" --auto --plan          # missing cells, spends nothing
python "$A/act.py" probe cand_1 --run-dir "$R" --project "$P" --auto --n 3 --budget 60
python "$A/act.py" promote cand_1 --run-dir "$R" --project "$P"                      # needs full-val coverage
python "$A/act.py" prune cand_1 --run-dir "$R" --project "$P" --reason "<why>"
```

   Pre-gate failure: fix the edit (the text says what), propose again. Probe runs only cells the ledger
   lacks, on the hypothesis tasks plus sentinels (`--tasks a,b` to choose). The digest posterior says
   promote (P(beat champion) high at full coverage), prune (clearly worse) or continue (probe more).
   `promote` that does not accept leaves the node `alive`; best_id does not move. Full-val probes need `--yes`.
   When the budget is EXHAUSTED even `propose` refuses (`--over-budget REASON` is recorded).
   Before each promote/prune append `## Iteration TAG` to `work/TAG/JOURNAL.md`: what changed (file ->
   cluster), expected effect, what the numbers said, next focus.
6. **Merge** complementary branches (digest `merge_opps`):

```bash
python "$A/act.py" merge cand_1 cand_2 --run-dir "$R" --project "$P" --tag cand_m
```

   then probe and promote `cand_m` like any node. [`references/merge.md`](references/merge.md).
7. **Repeat** from the digest until it says stop (budget, goal met, or `stop_condition`). Then finalize.

## Conductor engine (opt-in: `ao_engine: conductor`)

With `ao_engine: conductor` in `orchestration_mode: agent`, `cap-evolve run` starts
`scripts/conductor.py supervise` instead of handing the loop to a conversational agent. Code runs a tick
loop (reap, promote, merge or rebase, rungs, propose, stop); the LLM only runs bounded one-shot jobs
(propose, merge-resolve) with a per-job token cap, and never polls or waits. Evaluations are chunked
(`ao_chunk`, default 20 rollouts) in a shared slot pool, with `promotion_rule: P2` going through the shared
P2 evaluator. State is `graph.jsonl` plus `conductor.json`; a killed run resumes and `finalize` is
idempotent. Stopping is structured only (rollouts, tokens, wall `deadline_utc`, `stop_at_reward`, plateau
with a floor); prose in `stop_condition` is never parsed into a cap. A `cost` objective (minimize) adds cost per
success: promote on reward with cost per success at most `eps` (default 0.10) worse, or on cost per
success at least `eps` lower with reward non-inferior. Any other gating objective is refused (exit 2). `ao_focus: true` judges a
candidate only on the champion's failing tasks plus `ao_focus_canary` passing ones (1-3 trials), with a
stratified full-set gain; it promotes directly (no full-val screen or fresh confirm), gives proposers the
parent's pass rates and failing traces, merges near misses, and runs one fresh full-val estimate at finalize. With K=1, rungs off and merge off it makes the same decisions as hill-climb. When PR-3 helper
checks are importable and `helpers.enabled`, each proposal gets `lint_candidate` and `run_smoke` before any
rollout. Without the flag, nothing here runs and the loop below is unchanged.

## If the digest says X, do Y

| digest says | do |
| --- | --- |
| cluster open, >= 2 tasks or headroom >= 0.06 | hypothesis + big edit + `propose` |
| cluster stuck (2 failed attempts) | re-read raw full traces (never test), change the edit FORM, not wording |
| same tool-error signature across tasks | fix it in tool code; no multi-task argument needed |
| pregate warning (tool fixture fails, policy growth) | fix before any probe; it is free |
| same procedure fails or is redone by hand in >= 2 distinct traces, surface allows scripts | codify it into a helper ([`references/helpers.md`](references/helpers.md)); 1 trace never justifies one |
| tip at full coverage, P(beat champion) high | `promote` |
| tip P(beat parent) low after full probe | `prune` with the numbers |
| tip partial coverage, undecided | `probe --auto` for more cells |
| gate verdict inconclusive (low coverage / unstable) | not a reject: `probe` more cells (legacy `commit.py --decision inconclusive`); never `prune` on it |
| delta within noise (`noise.sd_est`) | do not re-test; make a bigger or different edit |
| `noise.stale` | buy a seed duplicate probe, then re-read noise |
| merge_opps listed | `merge`, probe the union of wins, `promote` |
| budget EXHAUSTED | stop; `finalize` (spending verbs refuse; `--over-budget REASON` is recorded) |
| infra warnings | read them; `--strict` makes them refusals |
| objectives / cost constraints | [`references/objectives-cost.md`](references/objectives-cost.md) |
| need to turn a switch off or run legacy | [`references/ablation.md`](references/ablation.md) |

## Finalize (once)

```bash
python "$A/act.py" finalize --run-dir "$R" --project "$P" --n-confirm 3
python "$S/phases/report/scripts/run.py" --run-dir "$R"
```

Confirms the champion on full val with fresh seeds (with `cost_gating` on, the default, the
confirmation is judged on those fresh trials only, not pooled with the selection-era trials that
picked it, and the pooled verdict is recorded as a secondary field `pooled_verdict_vs_seed`; with
`cost_gating` off the confirmation stays pooled, uses the posterior judge, is marked
`fresh_only: false`, and records no `pooled_verdict_vs_seed`), tests it against the seed, seals test ONCE, writes
`final.json`. If the confirm does not accept, finalize refuses to seal (`--seal-anyway REASON` records
"no accepted change"). Report refusals unsoftened: `best_id == seed` is a null result with a diagnosed
cause; an empty split is `empty`, not 0.0; a no-holdout spec is a FIT metric. No finalize, no result.

## Invariants

Enforced by the scripts: test is scored once, by `finalize` only (the split seal); promote and the
confirmation gate read val only. Eval-surface guard: the baseline step (seed snapshot) records the manifest for the project the run was started with (the `project` of its `spec_resolved`/`run_config` event, else the standard sibling `<work>/.capevolve/project`; if neither is found nothing is recorded); otherwise the first `act.py` call that names `--project` does, with a
late-seal warning if the baseline is already scored. If it is still missing at promote/finalize it is recorded then,
with a loud `late` warning and event (it cannot catch earlier edits). It hashes the project's `adapters/` and `tasks/` folders and its top-level `adapter.py`, `*scorer*.py`
and `tasks*` files into the run's private area; `promote` (and every accept) and `finalize` re-hash
them and refuse with a `tamper` event naming the changed files if any was edited, added, removed or
re-pointed (`best_id` and the test seal untouched). Symlinks (a linked `adapters/` folder or a linked
`adapter.py`, also to outside the project) are followed: the target's content and resolved path are
sealed. A project with none of these files refuses promote/finalize as tamper-unknown (rc 2). Not
covered: files elsewhere in the project (or imported from outside these folders), `__pycache__`/`.pyc`,
and a run whose manifest (`private/eval_surface.json`) was itself edited (a deleted one is
re-recorded from the current files, flagged late). Also not covered: the gate record `commit.py` trusts
(`_newest_gate_record`) is read from `events.jsonl` and any `work/*.json` round table, files the agent can
write, so a forged record bypasses the check; and the re-use ledger identifies runs by folder name, so
a run in another base folder (or a renamed one) is not seen. Yours: never hand a subset result to
`gate_check.py`; every round leaves run-dir artifacts (JOURNAL.md entry in `work/TAG`, DIAGNOSIS.json);
report a broken framework file, do not work around it. Wait for finalize to exit or the seal is wasted.

## References

One level deep; load only when the digest points there.

- [`references/forensics.md`](references/forensics.md) — raw-trace dump, subagent diagnosis, composite-tool pitfall. **Load** before your first edit and when stuck.
- [`references/clusters.md`](references/clusters.md) — hypothesis schema, per-task rates. **Load** when picking or writing a hypothesis.
- [`references/merge.md`](references/merge.md) — merge flow and conflicts. **Load** when `merge_opps` is non-empty.
- [`references/objectives-cost.md`](references/objectives-cost.md) — cost gating, budget, stop_condition. **Load** when objectives are set or budget is tight.
- [`references/ablation.md`](references/ablation.md) — the seven switches. **Load** before disabling any.
- [`references/tool-edit-lessons.md`](references/tool-edit-lessons.md) — edit forms, guard closure. **Load** before editing a surface the first time or after a stuck cluster.
- [`references/helpers.md`](references/helpers.md) — when to codify a procedure into a deterministic helper, and the lint/smoke it must pass. **Load** when the surface allows scripts and a procedure recurs.
- [`references/stats.md`](references/stats.md) — what the numbers resolve, sign test. **Load** when a result surprises you.
- [`references/legacy.md`](references/legacy.md) — all switches off: pointer to the archived round-loop docs. **Load** only in legacy mode (old SKILL sections live in docs/archive/agent-optimize-legacy/legacy-SKILL.md).
