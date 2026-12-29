"""SkillOpt — a disciplined single-lineage climber with a textual learning rate.

SkillOpt (arXiv:2605.23904) sits *between* the two siblings already in the
engine:

  * ``hill_climb_loop`` proposes against the whole train set every iteration
    (one-shot, no notion of an epoch or a shrinking step), and
  * ``gepa`` maintains a Pareto FRONTIER of specialists and samples
    a parent from it.

SkillOpt keeps gepa's *epochs × mini-batches* economy but stays a STRICT
single-lineage climb (parent is always the current best, like hill-climb), and
adds three things straight out of the deep-learning analogy:

  1. **Textual learning rate** — an integer *edit budget* ``L`` per step on a
     ``constant | linear | cosine`` schedule (``lr_schedule.build_schedule``):
     many edits early (explore), few edits late (consolidate). ``L`` is
     communicated to the optimizer in NATURAL LANGUAGE only ("make at most L
     bounded edits") — the LLM is not mechanically clipped — so we log
     *requested vs applied* to detect an optimizer that ignores its budget.
  2. **Within-epoch rejected-edit buffer + failure-pattern block** — every step
     appends to a per-epoch buffer (accepted?, n_fail, clustered failure
     patterns, and the rejected candidate id + val delta on a reject). The buffer
     is injected into the next step's prompt ("avoid these rejected edits; these
     failure patterns remain unsolved") and is RESET + BOUNDED each epoch so the
     prompt cannot balloon.
  3. **Epoch-boundary slow / meta update** (paper §3.6) — at the end of each
     epoch (from epoch 2 on) the skill snapshot taken at the *start* of the epoch
     is re-evaluated against the current best on a small sampled TRAIN subset,
     each task categorised improved / regressed / persistent_fail / stable_success,
     and ONE extra step is run with a longitudinal instruction ("fix the
     regressions without breaking the stable successes"). This extra step is
     **GATED ON VAL exactly like a normal step** — never force-accepted, never
     bypassing the gate to mutate best.

Everything honesty-critical (materialize → optimize → eval-val → gate →
accept/reject → snapshot/best, RejectedMemory/History, the sealed test) is
delegated to ``harness.run_step`` / ``harness.evaluate_candidate``; this module
only owns the *schedule*, the *buffer*, and the *slow update*. The result-dict
shape mirrors ``hill_climb_loop`` (plus per-epoch stats + slow-update records).

Gated on val; test stays sealed.
"""

from __future__ import annotations

import math
import random
import re
from pathlib import Path

from . import feedback_digest, harness
from .lr_schedule import build_schedule
from .loop import SplitResult, has_valid_trials
from .rundir import RunDir

# Buffer bounds (PITFALL: the rejected-edit buffer must be reset + bounded per
# epoch so the optimizer prompt does not balloon).
_MAX_FAILURES_PER_STEP = 10      # failure-pattern clusters carried per step
_MAX_TASK_IDS_PER_PATTERN = 3    # task ids shown per cluster
_MAX_BUFFER_STEPS = 12           # most recent steps kept in the per-epoch buffer


# ---- failure-pattern clustering -------------------------------------------

def _failure_patterns(per_task: list, focus_ids=None) -> list[dict]:
    """Cluster the focus tasks' failing feedback by a normalized prefix.

    Returns ``[{pattern, task_ids, n}]`` — the common failure signatures across
    the (focused) failing tasks, so the buffer carries *patterns* not raw prose.
    Infra-errored tasks are excluded (no edit fixes environment noise). Mirrors
    the engine's structured ``raw.errored`` classification used by
    ``_focus_instructions``.
    """
    per = per_task or []
    if focus_ids is not None:
        keep = set(focus_ids)
        per = [pt for pt in per if pt.get("task_id") in keep]
    clusters: dict[str, list[str]] = {}
    for pt in per:
        if (pt.get("reward", 0.0) or 0.0) >= 1.0:
            continue
        if (pt.get("raw") or {}).get("errored"):
            continue  # infra noise, not an actionable failure pattern
        # The trial and evaluation labels (feedback_digest) are dropped first: they carry
        # per-trial rewards, so two tasks with the same failure would otherwise key apart,
        # and the label would crowd out the failure's own words.
        fb = feedback_digest.strip_labels(pt.get("feedback", ""))
        # Normalized signature: first ~8 words, lowercased — a cheap, deterministic
        # clustering key (same idea as diagnose's default signature fn).
        sig = " ".join(fb.lower().split()[:8]) or "(no feedback)"
        clusters.setdefault(sig, []).append(str(pt.get("task_id")))
    out = [{"pattern": sig, "task_ids": ids[:_MAX_TASK_IDS_PER_PATTERN], "n": len(ids)}
           for sig, ids in clusters.items()]
    # Most-frequent patterns first; cap the count.
    out.sort(key=lambda c: c["n"], reverse=True)
    return out[:_MAX_FAILURES_PER_STEP]


def _n_fail(per_task: list, focus_ids=None) -> int:
    per = per_task or []
    if focus_ids is not None:
        keep = set(focus_ids)
        per = [pt for pt in per if pt.get("task_id") in keep]
    return sum(1 for pt in per if (pt.get("reward", 0.0) or 0.0) < 1.0)


# ---- prompt building -------------------------------------------------------

def _buffer_block(edit_budget: int, step_buffer: list[dict], rejected_this_epoch: list[dict]) -> str:
    """The SkillOpt-specific block appended to the focus instructions.

    Carries: the textual learning rate L (edit budget), the previously-rejected
    edits to avoid (this epoch), and the failure patterns still unsolved.
    """
    lines = [
        "",
        "## SkillOpt step budget (textual learning rate)",
        f"You may make **at most L = {edit_budget}** bounded edits this step "
        "(an add, delete, or replace each count as one). Prefer fewer, surgical "
        "edits over a rewrite — this budget shrinks over the run to consolidate "
        "gains. Do not exceed L.",
    ]
    if rejected_this_epoch:
        lines += ["", "## Avoid these previously-rejected edits (this epoch)"]
        for r in rejected_this_epoch[-_MAX_BUFFER_STEPS:]:
            d = r.get("val_delta")
            dtxt = f" (val Δ {d:+.3f})" if isinstance(d, (int, float)) else ""
            lines.append(f"- {r.get('candidate_id')}: rejected{dtxt}")
    # Aggregate the unsolved failure patterns seen across the epoch's steps.
    patterns: dict[str, set] = {}
    for s in step_buffer[-_MAX_BUFFER_STEPS:]:
        for fp in s.get("failure_patterns", []):
            patterns.setdefault(fp["pattern"], set()).update(fp.get("task_ids", []))
    if patterns:
        lines += ["", "## Failure patterns still unsolved (cluster of focus tasks)"]
        for sig, ids in list(patterns.items())[:_MAX_FAILURES_PER_STEP]:
            shown = ", ".join(sorted(ids)[:_MAX_TASK_IDS_PER_PATTERN])
            lines.append(f"- {sig} — e.g. tasks: {shown}")
    return "\n".join(lines)


def _slow_update_instructions(epoch: int, categories: dict[str, list[dict]], run_dir=None,
                              optimizer=None, budget: "feedback_digest.Budget | None" = None) -> str:
    """Longitudinal (epoch N vs N-1) instruction for the gated slow update.

    The regressed, then the persistent tasks share HALF of what is left of the prompt's
    feedback ``budget`` (``feedback_digest.fit``); the failure index rendered after this block
    gets the rest, including whatever this block does not use.
    """
    regressed = categories.get("regressed", [])
    persistent = categories.get("persistent_fail", [])
    stable = categories.get("stable_success", [])
    fd = feedback_digest
    budget = budget if budget is not None else fd.Budget()
    got = fd.fit(regressed + persistent, budget.left // 2, head=lambda pt: f"- {pt.get('task_id')}: ",
                 run_dir=run_dir, optimizer=optimizer)
    budget.spend(got.used)
    shown = {str(pt.get("task_id")) for pt in got.shown}
    listed = lambda rows: [got.entries[str(pt.get("task_id"))] for pt in rows if str(pt.get("task_id")) in shown]

    lines = [
        f"# SkillOpt slow / meta update — epoch {epoch} vs epoch {epoch - 1}",
        "",
        "Comparing the skill at the START of this epoch to the current best on a "
        "sampled TRAIN subset, the tasks below changed. Make a CONSOLIDATING edit: "
        "fix the REGRESSIONS and chip at the PERSISTENT failures WITHOUT breaking "
        "any STABLE SUCCESS. This is a careful meta-step, so keep it small.",
        "",
        f"## REGRESSED — passed at epoch start, now failing ({len(regressed)})",
    ]
    lines += listed(regressed)
    if not regressed:
        lines.append("- (none — good; do not destabilize current passes)")
    lines += ["", f"## PERSISTENT failures — failing both epochs ({len(persistent)})"]
    lines += listed(persistent)
    if not persistent:
        lines.append("- (none)")
    if got.rest:
        lines += ["", got.rest_line]
    lines += ["", f"## STABLE SUCCESS — passing both epochs, DO NOT BREAK ({len(stable)})",
              "- " + ", ".join(str(pt.get("task_id")) for pt in stable[:25])
              if stable else "- (none)"]
    return "\n".join(lines)


def _categorize(prev_pt: list, cur_pt: list) -> dict[str, list[dict]]:
    """Categorize each task improved / regressed / persistent_fail / stable_success
    from two per-task reward maps (carrying the CURRENT feedback)."""
    prev = {pt.get("task_id"): pt for pt in (prev_pt or [])}
    cur = {pt.get("task_id"): pt for pt in (cur_pt or [])}
    cats: dict[str, list[dict]] = {"improved": [], "regressed": [],
                                   "persistent_fail": [], "stable_success": []}
    for tid, pt in cur.items():
        if tid not in prev:
            continue
        before = float(prev[tid].get("reward", 0.0) or 0.0)
        after = float(pt.get("reward", 0.0) or 0.0)
        # ``improved`` feeds the within-epoch buffer the optimizer prompt reads, so it must
        # clear 2*SE of its own per-task measurement (``harness.move_is_resolved`` — the ONE
        # shared bar). At 10 trials a 0.9 -> 1.0 move is one flipped rollout, and booking that
        # as an improvement teaches the next mini-batch to keep an edit that did nothing.
        resolved = harness.move_is_resolved(before, after,
                                            prev[tid].get("stderr") or 0.0,
                                            pt.get("stderr") or 0.0)
        passed_before = before >= 1.0
        passed_after = after >= 1.0
        if after > before and resolved:
            cats["improved"].append(pt)
        # Any resolved drop, not only a 1.0 -> <1.0 one: on a 0-1 reward (an LLM judge, partial
        # credit) a task that never reached 1.0 can still measurably regress, and requiring
        # ``passed_before`` filed a 0.70 -> 0.32 drop under persistent_fail instead. A side with
        # no valid trial is missing data, not a drop (``harness.movement``'s rule).
        if after < before and resolved and has_valid_trials(prev[tid]) and has_valid_trials(pt):
            cats["regressed"].append(pt)
        elif not passed_before and not passed_after:
            cats["persistent_fail"].append(pt)
        elif passed_before and passed_after:
            cats["stable_success"].append(pt)
    return cats



# ---- resume: never reuse a candidate id --------------------------------------

_STEP_ID_RE = re.compile(r"^so_e(\d+)s(\d+)")
_SLOW_ID_RE = re.compile(r"^so_e(\d+)_slow")


def _resume_position(run_dir: RunDir, steps_per_epoch: int) -> tuple[int, int]:
    """Where to (re)start the climb: ``(epoch, step_index)`` (1-based epoch, 0-based step).

    A resumed run must continue the epoch/step count from the candidates already on
    disk: ids depend only on position, and ``RunDir.snapshot`` replaces a folder with
    the same id — so restarting at ``so_e01s01`` would let a rejected edit overwrite
    the current best's files. A fresh run has no ``so_*`` candidates -> ``(1, 0)``.
    """
    last_epoch, last_step, slow_epochs = 0, 0, set()
    cands = run_dir.candidates
    names = [p.name for p in cands.iterdir() if p.is_dir()] if cands.is_dir() else []
    for name in names:
        m = _STEP_ID_RE.match(name)
        if m:
            pos = (int(m.group(1)), int(m.group(2)))
            if pos > (last_epoch, last_step):
                last_epoch, last_step = pos
            continue
        m = _SLOW_ID_RE.match(name)
        if m:
            slow_epochs.add(int(m.group(1)))
    if slow_epochs and max(slow_epochs) >= last_epoch:
        # The epoch-boundary slow update ran: that epoch is complete.
        return max(slow_epochs) + 1, 0
    if last_epoch == 0:
        return 1, 0
    if last_step >= steps_per_epoch:
        return last_epoch + 1, 0
    return last_epoch, last_step


def _unused_id(run_dir: RunDir, cid: str) -> str:
    """``cid`` if no candidate folder has it yet, else ``cid_r2``, ``cid_r3``, ...

    Last-line guard (e.g. the batch size changed between runs so the position math
    lands on a used id): an existing candidate folder is never overwritten."""
    if not run_dir.candidate_dir(cid).exists():
        return cid
    n = 2
    while run_dir.candidate_dir(f"{cid}_r{n}").exists():
        n += 1
    return f"{cid}_r{n}"


# ---- the loop --------------------------------------------------------------

def skillopt_loop(
    adapter,
    *,
    run_dir: RunDir,
    optimizer: harness.OptimizerFn,
    current_val: SplitResult,
    epochs: int = 4,
    batch_size: int | None = None,
    accumulation: int = 1,
    edit_budget: int = 4,
    min_edit_budget: int = 2,
    lr_schedule: str = "cosine",
    n_trials: int = 1,
    gate_kwargs: dict | None = None,
    no_regression: bool = False,
    slow_update: bool = True,
    slow_update_sample: int = 20,
    algorithm: str = "skillopt",
    store=None,
    protected_patterns=None,
    ctx: harness.OptimizerContext | None = None,
) -> dict:
    """Run the SkillOpt epochs × mini-batches climb.

    Parameters mirror the SkillOpt spec; the loop is modeled on
    ``harness.hill_climb_loop`` (single lineage, parent = current best) and reuses
    ``harness.run_step`` for the honesty-critical materialize→gate→accept cycle.

    Returns a result dict shaped like ``hill_climb_loop``'s, plus ``epochs`` /
    ``edit_budget_schedule`` / ``slow_updates`` / per-epoch ``epoch_stats``.

    ``ctx`` is the shared ``harness.OptimizerContext`` — the capability skills, the
    diagnose method, the sources, the optimizer features reference and the prompt
    template. It is the SAME object hill-climb and gepa get; skillopt owns only the
    schedule/buffer/slow-update blocks it appends.
    """
    gate_kwargs = dict(gate_kwargs or {})
    ctx = ctx or harness.OptimizerContext()
    rejected, history, store = harness._init_memory_store(run_dir, store)

    train_ids = list(run_dir.read_splits().train)
    n_train = len(train_ids)
    if batch_size is None:
        batch_size = min(8, n_train) or 1
    batch_size = max(1, int(batch_size))
    accumulation = max(1, int(accumulation))
    epochs = max(1, int(epochs))

    # steps_per_epoch over the accumulated mini-batch size; total_steps drives the
    # textual-LR schedule (one edit budget per *training* step; slow-update steps
    # reuse the epoch's final budget).
    group = batch_size * accumulation
    steps_per_epoch = max(1, math.ceil(n_train / group)) if n_train else 1
    total_steps = epochs * steps_per_epoch
    schedule = build_schedule(lr_schedule, max_lr=edit_budget, min_lr=min_edit_budget,
                              total_steps=total_steps)

    run_dir.log_event("skillopt_start", epochs=epochs, steps_per_epoch=steps_per_epoch,
                      total_steps=total_steps, batch_size=batch_size, accumulation=accumulation,
                      edit_budget=edit_budget, min_edit_budget=min_edit_budget,
                      lr_schedule=lr_schedule, schedule=schedule, slow_update=slow_update)

    # The per-step/slow-update focus content is the champion's TRAIN result, mirroring
    # hill-climb's ``hc_feedback_split: train`` (``harness._champion_train``): the gate still
    # runs on val (``current_val``, passed through as ``gate_val`` below), but no val id or
    # val failure feedback reaches the proposer's prompt (#371 was fixed at the wrong end by
    # sending val ids/rows instead — train rows are what the train-sourced mini-batch ids can
    # actually match). The seed's train result reuses baseline's own train rollouts (0 cost);
    # each later champion is re-measured once, right after its accept, below.
    current_train, _tr_info = (harness._champion_train(adapter, run_dir, run_dir.best_id, n_trials=n_trials)
                               if train_ids else (None, {}))

    steps: list[dict] = []
    slow_updates: list[dict] = []
    epoch_stats: list[dict] = []
    # On resume, continue from the steps already recorded so no id is reused.
    start_epoch, start_step = _resume_position(run_dir, steps_per_epoch)
    global_step = (start_epoch - 1) * steps_per_epoch + start_step
    stop_reason = None
    if start_epoch > 1 or start_step > 0:
        run_dir.log_event("skillopt_resume", epoch=start_epoch, step_in_epoch=start_step + 1,
                          global_step=global_step)

    for epoch in range(start_epoch, epochs + 1):
        exhausted, why = run_dir.budget_exhausted()
        if exhausted:
            stop_reason = why
            break

        # Per-epoch: shuffle ids (seeded by epoch for reproducibility), reset the
        # within-epoch rejected-edit buffer, snapshot the epoch-start skill.
        rng = random.Random(1000 + epoch)
        order = list(train_ids)
        rng.shuffle(order)
        step_buffer: list[dict] = []          # bounded, per-epoch
        rejected_this_epoch: list[dict] = []  # rejected candidate ids + deltas, per-epoch
        prev_epoch_skill = SplitResult.from_dict(current_val.to_dict())
        prev_epoch_best_id = run_dir.best_id
        epoch_accepts = 0
        epoch_steps = 0

        first_step = start_step if epoch == start_epoch else 0
        for s in range(first_step, steps_per_epoch):
            exhausted, why = run_dir.budget_exhausted()
            if exhausted:
                stop_reason = why
                break

            # mini-batch(es): the accumulation window of the shuffled TRAIN order — ``group``
            # and ``steps_per_epoch`` are both sized off ``n_train`` (above), so this slice
            # covers the epoch's train ids once each, with no wraparound needed. An empty
            # train split (``n_train == 0``) degrades to an unfocused step (``focus_ids=None``)
            # rather than breaking the epoch — breaking silently ran ZERO mini-batch steps.
            minibatch_ids = order[s * group:s * group + group] if order else None
            L = schedule[global_step] if global_step < len(schedule) else (schedule[-1] if schedule else edit_budget)

            label = f"epoch {epoch}/{epochs} step {s + 1}/{steps_per_epoch} "
            label += (f"(mini-batch of {len(minibatch_ids)} train tasks, L={L})" if minibatch_ids is not None
                      else f"(whole train split — train is empty, unfocused, L={L})")
            cid = _unused_id(run_dir, f"so_e{epoch:02d}s{s + 1:02d}")
            parent_dir = run_dir.candidate_dir(run_dir.best_id)  # single lineage: always best
            # Focus on the champion's TRAIN rows (``current_train``, see above) so the
            # train-sourced mini-batch ids actually match: val stays the gate only
            # (``gate_val=current_val``), its per-task rows and ids never reach the prompt.
            instructions = ctx.instructions(current_train if current_train is not None else current_val,
                                            minibatch_ids, label,
                                            algorithm=algorithm, parent_dir=parent_dir,
                                            extra=_buffer_block(L, step_buffer,
                                                                rejected_this_epoch),
                                            run_dir=run_dir, optimizer=optimizer,
                                            split="train" if current_train is not None else "val",
                                            gate_val=current_val)
            step = harness.run_step(
                adapter, run_dir=run_dir, parent_dir=parent_dir,
                optimizer=optimizer, instructions=instructions, current_val=current_val,
                n_trials=n_trials, gate_kwargs=gate_kwargs, candidate_id=cid,
                no_regression=no_regression, rejected=rejected, history=history, store=store,
                ctx=ctx, protected_patterns=protected_patterns,
            )
            if step.get("candidate_val") is None:
                # Indecisive (protected-path tamper): no measurement exists, so it must
                # not enter the failure/rejected buffers — those teach the optimizer
                # about edits that were actually evaluated.
                steps.append(step)
                epoch_steps += 1
                global_step += 1
                continue
            cand_val = SplitResult.from_dict(step["candidate_val"])
            accepted = bool(step["accepted"])
            if accepted:
                # The new champion's own train result, for the NEXT step's focus/buffer
                # (one budget-reserved train eval per accept, same cost hill-climb pays
                # under ``hc_feedback_split: train``).
                new_train, _tr_info = harness._champion_train(adapter, run_dir, run_dir.best_id,
                                                               n_trials=n_trials, reason="skillopt_accept")
                if new_train is not None:
                    current_train = new_train

            # Buffer the step (bounded + scoped to this epoch) — from TRAIN, never val.
            train_pt = current_train.per_task if current_train is not None else []
            patterns = _failure_patterns(train_pt, focus_ids=minibatch_ids)
            entry = {
                "step": global_step, "epoch": epoch, "step_in_epoch": s + 1,
                "accepted": accepted,
                "n_fail": _n_fail(train_pt, focus_ids=minibatch_ids),
                "failure_patterns": patterns,
            }
            if not accepted:
                delta = cand_val.reward - current_val.reward
                entry["rejected_candidate_id"] = step["candidate_id"]
                entry["val_delta"] = delta
                rejected_this_epoch.append({"candidate_id": step["candidate_id"],
                                            "val_delta": delta})
            step_buffer.append(entry)
            if len(step_buffer) > _MAX_BUFFER_STEPS:
                step_buffer = step_buffer[-_MAX_BUFFER_STEPS:]

            # requested-vs-applied (best-effort): did the optimizer change anything?
            # Compare the optimized workdir against the PARENT it was copied from
            # (not the post-accept best, which IS this candidate).
            applied = _changed_components(parent_dir, Path(step["workdir"]))
            run_dir.log_event("skillopt_step", epoch=epoch, step_in_epoch=s + 1,
                              global_step=global_step, edit_budget=L,
                              requested_edits=L, applied_changes=applied,
                              accept=accepted, candidate=step["candidate_id"],
                              val=cand_val.reward)

            step["epoch"] = epoch
            step["step_in_epoch"] = s + 1
            step["edit_budget"] = L
            step["applied_changes"] = applied
            steps.append(step)
            epoch_steps += 1
            if accepted:
                current_val = cand_val  # update best only on accept (read-back below is equiv)
                epoch_accepts += 1
            global_step += 1

        # ---- epoch-boundary slow / meta update (gated on val) --------------
        slow_rec = None
        if slow_update and epoch >= 2 and not run_dir.budget_exhausted()[0]:
            slow_rec = _run_slow_update(
                adapter, run_dir=run_dir, optimizer=optimizer, current_val=current_val,
                current_train=current_train,
                prev_epoch_skill=prev_epoch_skill, prev_epoch_best_id=prev_epoch_best_id,
                epoch=epoch, sample=slow_update_sample, edit_budget=schedule[-1] if schedule else edit_budget,
                n_trials=n_trials, gate_kwargs=gate_kwargs, no_regression=no_regression,
                rejected=rejected, history=history, store=store,
                protected_patterns=protected_patterns, ctx=ctx,
            )
            if slow_rec is not None:
                slow_updates.append(slow_rec)
                steps.append(slow_rec["step"])
                if slow_rec["step"]["accepted"] and slow_rec["step"].get("candidate_val"):
                    current_val = SplitResult.from_dict(slow_rec["step"]["candidate_val"])
                    epoch_accepts += 1
                    new_train, _tr_info = harness._champion_train(adapter, run_dir, run_dir.best_id,
                                                                   n_trials=n_trials, reason="skillopt_slow_accept")
                    if new_train is not None:
                        current_train = new_train

        epoch_stats.append({
            "epoch": epoch, "steps": epoch_steps, "accepts": epoch_accepts,
            "best_val": current_val.reward,
            "slow_update": (slow_rec["action"] if slow_rec else "skipped"),
        })

    harness.raise_if_optimizer_never_ran(run_dir, steps)
    if stop_reason is None:
        _, why = run_dir.budget_exhausted()
        stop_reason = why or "epochs_exhausted"

    return {
        "algorithm": algorithm,
        "best_id": run_dir.best_id,
        "best_val": current_val.reward,
        "epochs": epochs,
        "iterations": len(steps),
        "accepts": sum(1 for s in steps if s.get("accepted")),
        "rejects": sum(1 for s in steps if not s.get("accepted")),
        "edit_budget_schedule": schedule,
        "epoch_stats": epoch_stats,
        "slow_updates": [{"epoch": r["epoch"], "action": r["action"],
                          "accepted": r["step"]["accepted"]} for r in slow_updates],
        "stop_reason": stop_reason,
        "steps": steps,
    }


def _changed_components(parent_dir: Path, workdir: Path) -> int:
    """Best-effort count of files whose content differs between parent and the
    optimized workdir — a proxy for *applied* edits to compare against the
    *requested* budget L (PITFALL: the LLM is not mechanically clipped, so we log
    requested-vs-applied to surface an optimizer that ignores its budget)."""
    parent_dir, workdir = Path(parent_dir), Path(workdir)
    try:
        changed = 0
        seen = set()
        for f in workdir.rglob("*"):
            if not f.is_file() or ".git" in f.parts:
                continue
            rel = f.relative_to(workdir)
            # ignore harness-injected scaffolding files
            if rel.name in ("INSTRUCTIONS.md", "MEMORY.md", "STATE.md",
                            "LEDGER.md", "JOURNAL.md", "PROCESS.md", "RUNMAP.md"):
                continue
            if rel.parts[:2] == ("guidance", "helper_gate"):   # the helper gate's self-check copies (#895)
                continue
            seen.add(rel)
            pf = parent_dir / rel
            if not pf.exists() or pf.read_bytes() != f.read_bytes():
                changed += 1
        for f in parent_dir.rglob("*"):
            if f.is_file() and ".git" not in f.parts:
                rel = f.relative_to(parent_dir)
                if rel.name in ("INSTRUCTIONS.md", "MEMORY.md", "STATE.md",
                            "LEDGER.md", "JOURNAL.md", "PROCESS.md", "RUNMAP.md"):
                    continue
                if rel not in seen:
                    changed += 1  # a deletion
        return changed
    except Exception:  # noqa: BLE001
        return -1  # unknown


def _run_slow_update(
    adapter, *, run_dir: RunDir, optimizer, current_val: SplitResult,
    current_train: SplitResult | None = None,
    prev_epoch_skill: SplitResult, prev_epoch_best_id, epoch: int, sample: int,
    edit_budget: int, n_trials: int, gate_kwargs: dict, no_regression: bool,
    rejected, history, store, protected_patterns=None,
    ctx: harness.OptimizerContext | None = None,
) -> dict | None:
    """Re-evaluate the epoch-start skill vs current best on a small TRAIN subset,
    categorize, and run ONE extra gated step. Counted in budget; sample is small
    + toggleable. Returns a record or ``None`` if it could not run."""
    train_ids = list(run_dir.read_splits().train)
    if not train_ids:
        return None
    rng = random.Random(7000 + epoch)
    n = min(int(sample) if sample else len(train_ids), len(train_ids))
    sample_ids = rng.sample(train_ids, n) if n < len(train_ids) else list(train_ids)

    # Categorize using the per-task maps already on hand for current best, plus a
    # cheap re-eval of the epoch-start skill on the sampled subset. If the
    # epoch-start snapshot still exists, evaluate it on the sample; else fall back
    # to its stored per_task (prev_epoch_skill is the val result from epoch start).
    prev_dir = run_dir.candidate_dir(prev_epoch_best_id) if prev_epoch_best_id else None
    prev_pt = prev_epoch_skill.per_task
    cur_pt = current_val.per_task
    if prev_dir is not None and Path(prev_dir).exists() and prev_epoch_best_id != run_dir.best_id:
        # Re-eval BOTH on the same sampled TRAIN subset for an apples-to-apples
        # longitudinal comparison (a tiny, counted cost).
        prev_res = harness.evaluate_candidate(
            adapter, Path(prev_dir), run_dir=run_dir, split="train", n_trials=n_trials,
            tag=f"slow_prev_e{epoch}")
        cur_res = harness.evaluate_candidate(
            adapter, run_dir.candidate_dir(run_dir.best_id), run_dir=run_dir, split="train",
            n_trials=n_trials, tag=f"slow_cur_e{epoch}")
        keep = set(sample_ids)
        prev_pt = [pt for pt in prev_res.per_task if pt.get("task_id") in keep]
        cur_pt = [pt for pt in cur_res.per_task if pt.get("task_id") in keep]

    categories = _categorize(prev_pt, cur_pt)
    run_dir.log_event("skillopt_slow_eval", epoch=epoch, sample=len(sample_ids),
                      regressed=len(categories["regressed"]),
                      persistent_fail=len(categories["persistent_fail"]),
                      stable_success=len(categories["stable_success"]),
                      improved=len(categories["improved"]))

    ctx = ctx or harness.OptimizerContext()
    cid = _unused_id(run_dir, f"so_e{epoch:02d}_slow")
    parent_dir = run_dir.candidate_dir(run_dir.best_id)
    # Same shared read-context as a normal step; the longitudinal block is this step's
    # own addition (+ the consolidating L budget).
    budget = feedback_digest.Budget()      # ONE feedback budget for the whole prompt
    extra = (_slow_update_instructions(epoch, categories, run_dir, optimizer, budget) + "\n"
             + _buffer_block(edit_budget, [], []))
    # ``sample_ids`` are TRAIN ids (the longitudinal subset categorized above, already
    # fully rendered into ``extra``); focus_ids=None renders the whole-split failure
    # index too, so that must be TRAIN (``current_train``), never val — val stays the
    # gate only (``gate_val=current_val``).
    instructions = ctx.instructions(current_train if current_train is not None else current_val,
                                   None, f"epoch {epoch} slow/meta update",
                                   algorithm="skillopt", parent_dir=parent_dir, extra=extra,
                                   run_dir=run_dir, optimizer=optimizer, feedback_budget=budget,
                                   split="train" if current_train is not None else "val",
                                   gate_val=current_val)
    step = harness.run_step(
        adapter, run_dir=run_dir, parent_dir=parent_dir,
        optimizer=optimizer, instructions=instructions, current_val=current_val,
        n_trials=n_trials, gate_kwargs=gate_kwargs, candidate_id=cid,
        no_regression=no_regression, rejected=rejected, history=history, store=store,
        ctx=ctx, protected_patterns=protected_patterns,
    )
    step["epoch"] = epoch
    step["step_in_epoch"] = "slow"
    step["edit_budget"] = edit_budget
    if step.get("candidate_val") is None:
        action = "indecisive"   # never measured (tamper) — not a verdict on the edit
    else:
        action = "accepted" if step["accepted"] else "rejected"
    run_dir.log_event("skillopt_slow_update", epoch=epoch, candidate=cid,
                      accept=step["accepted"], action=action,
                      regressed=len(categories["regressed"]))
    return {
        "epoch": epoch,
        "action": action,
        "sample_size": len(sample_ids),
        "categories": {k: [pt.get("task_id") for pt in v] for k, v in categories.items()},
        "step": step,
    }
