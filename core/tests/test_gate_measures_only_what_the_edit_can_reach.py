"""The gate's four statistical-honesty defects, each with the run data that exposed it.

Audited on run_finalrun6 (7 candidates, 30 val tasks, agent-optimize):

1. **No statistical power.** SE(paired Δ) ran 0.022-0.035 while real per-edit effects were
   0.011-0.05, because the delta was measured across ALL 30 val tasks even though each edit
   touched a handful. The 7-way null-control replicate spread (0.567-0.603) was
   statistically indistinguishable from the 7-way across-candidate spread (0.570-0.607).
2. **False broke/fixed.** ``eps = 1e-9`` stamped a single flipped rollout (1.0 → 0.9 at 10
   trials) as a behavioural break. Byte-identical code measured twice (cand_2, and its
   fresh-tag re-measurement cand_4) got different broke/fixed labels, and the optimizer
   reasoned from them across three rounds.
3. **Stale gate_stderr.** ``gate_stderr`` was published as 0.0738 on rounds i0, i3 and i6 —
   identical — while the ``gate_threshold`` it is supposed to generate moved 0.0222 →
   0.0244 → 0.0346 at ``k_se = 1.0``.
4. **Promised memory files that never existed.** The staged instructions pointer told the
   optimizer to read ``LEDGER.md`` / ``PROCESS.md`` / ``RUNMAP.md`` / ``prior_iterations/``;
   on disk the working dir held only ``INSTRUCTIONS.md``, ``CLAUDE.md``, ``guidance/``,
   ``project/`` and ``trajectories/``. ``rejected.jsonl`` DID exist and was never mentioned.
"""

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core"))


def _rollout(run_dir, tag, task_id, k, reward, *, split="val", text=""):
    """One synthetic per-trial rollout file in the harness's on-disk format.

    ``text`` lands in the trace, which is where footprint detection looks for the names the
    edit touched — the same flat search it runs over a real adapter's rollout.
    """
    vdir = run_dir.rollouts / split
    vdir.mkdir(parents=True, exist_ok=True)
    rec = {"input": {}, "rollout": {"task_id": task_id, "error": None, "trace": text},
           "score": {"task_id": task_id, "reward": reward, "feedback": "", "raw": {}}}
    (vdir / f"{task_id}__{tag}__t{k}.json").write_text(json.dumps(rec), encoding="utf-8")


def _fresh(name):
    from cap_evolve import RunDir
    return RunDir.create(Path(tempfile.mkdtemp()) / ".capevolve", ts=name)


# --- 1. footprint-restricted measurement ------------------------------------------------

def test_a_real_effect_on_three_tasks_survives_the_noise_of_twenty_seven_others():
    """The defect, at the scale it was measured at: a genuine +0.1 on the three tasks the
    edit can reach is INVISIBLE when the other 27 tasks contribute their measurement wobble
    to the SE, and RESOLVED when they contribute the 0.0 they have by construction.

    Same rewards, same gate, same k_se — the only difference is which tasks the delta vector
    treats as capable of having moved.
    """
    from cap_evolve import harness
    from cap_evolve.gate import decide
    from cap_evolve.loop import Score, aggregate_scores

    reached = [f"t{i}" for i in range(3)]
    # Parent and candidate agree everywhere except the three in-footprint tasks (+0.1 each).
    # The 27 others carry ±0.1 re-measurement wobble in alternating directions: identical
    # code, different draw — exactly what the null-control replicates showed.
    par, cand = {}, {}
    for i in range(30):
        t = f"t{i}"
        par[t] = 0.5
        cand[t] = 0.6 if t in reached else (0.6 if i % 2 else 0.4)

    def _sr(d):
        return aggregate_scores("val", [Score(task_id=t, reward=r, n=10) for t, r in d.items()])

    cur_sr, cand_sr = _sr(par), _sr(cand)

    full = harness._paired_deltas(cur_sr, cand_sr)
    restricted = harness._paired_deltas(cur_sr, cand_sr, footprint=set(reached))

    # Both vectors describe the same 30 tasks and the same mean movement over them...
    assert len(full) == len(restricted) == 30
    mean_full = sum(full) / 30
    mean_restricted = sum(restricted) / 30
    assert round(mean_restricted, 10) == 0.01              # 3 tasks x +0.1 over 30
    # ...but the unrestricted mean is dominated by the wobble, not by the edit.
    assert mean_full > mean_restricted

    unres = decide(0.5, mean_full + 0.5, split="val", mode="paired", paired_deltas=full)
    res = decide(0.5, 0.51, split="val", mode="paired", paired_deltas=restricted)

    # THE defect: the noisy vector cannot resolve the effect it is measuring — its
    # significance bar is wider than the whole effect, which is the run_finalrun6 shape
    # (SE 0.022-0.035 against effects of 0.011-0.05).
    assert not unres.accept, unres.reason
    assert unres.threshold > mean_restricted, unres.reason
    # Restricted, the same +0.01 clears its own bar: the 27 tasks the edit cannot reach
    # stopped contributing variance, and the bar fell ~4x with them.
    assert res.accept, res.reason
    assert res.threshold < unres.threshold / 3, (res.threshold, unres.threshold)


def test_footprint_is_the_tasks_whose_rollouts_exercise_the_edited_surface():
    """Which tasks the edit can reach is read from the diff + the persisted rollouts —
    generically, with no knowledge of the capability, the benchmark or the adapter."""
    from cap_evolve import footprint

    rd = _fresh("fp")
    parent = rd.candidate_dir("seed")
    cand = rd.candidate_dir("cand_1")
    parent.mkdir(parents=True, exist_ok=True)
    cand.mkdir(parents=True, exist_ok=True)
    (parent / "tools.py").write_text("def cancel_reservation(rid):\n    return rid\n")
    (cand / "tools.py").write_text(
        "def cancel_reservation(rid):\n    return rid\n\n"
        "def cancel_reservations(rids):\n    return rids\n")

    # t0/t1 route through the new surface; t2 never mentions it.
    for tag in ("seed", "cand_1"):
        _rollout(rd, tag, "t0", 0, 1.0, text="called cancel_reservations([1,2])")
        _rollout(rd, tag, "t1", 0, 1.0, text="cancel_reservations again")
        _rollout(rd, tag, "t2", 0, 1.0, text="searched for a flight")

    fp = footprint.footprint(rd, parent_dir=parent, cand_dir=cand,
                             tags=("seed", "cand_1"), all_task_ids=["t0", "t1", "t2"])
    assert fp == {"t0", "t1"}


def test_no_footprint_data_measures_the_full_split_rather_than_guessing():
    """Every unknowable case degrades to today's full-vector behaviour, never to a crash and
    never to a restriction invented from nothing."""
    from cap_evolve import footprint

    rd = _fresh("fpnone")
    d = rd.candidate_dir("seed")
    d.mkdir(parents=True, exist_ok=True)
    (d / "tools.py").write_text("x = 1\n")

    # Identical snapshots -> no diff -> no symbols -> no footprint.
    assert footprint.footprint(rd, parent_dir=d, cand_dir=d, tags=("seed",)) is None
    # A snapshot that does not exist at all must not raise.
    assert footprint.footprint(rd, parent_dir=d, cand_dir=rd.candidate_dir("ghost"),
                              tags=("seed",)) is None
    # A footprint covering every measured task is not a restriction, so it is not reported.
    cand = rd.candidate_dir("cand_1")
    cand.mkdir(parents=True, exist_ok=True)
    (cand / "tools.py").write_text("x = 1\n\ndef widget_helper():\n    pass\n")
    for t in ("t0", "t1"):
        _rollout(rd, "cand_1", t, 0, 1.0, text="widget_helper ran")
    assert footprint.footprint(rd, parent_dir=d, cand_dir=cand, tags=("cand_1",),
                              all_task_ids=["t0", "t1"]) is None
    # A rewrite-sized diff names too many surfaces to localize anything.
    syms, unloc = footprint.touched_symbols(
        "@@ -1 +1 @@\n" + "\n".join(f"+def surface_{i}(x):" for i in range(200)))
    assert syms == set() and not unloc
    # And docstring PROSE is not a surface: an English word before a parenthesis is not a
    # call, which is the distinction that kept "cancelled"/"flights"/"user" out of the set.
    # With no enclosing definition in view, this changed line also makes the diff
    # UNLOCALIZABLE (issue #755) — the prose could affect anything, so the honest answer is
    # "no footprint", not "empty footprint = no symbols, mask away".
    syms, unloc = footprint.touched_symbols(
        '@@ -1 +1 @@\n+        """Cancel MULTIPLE reservations (e.g. ABC and XYZ) at once."""'
    )
    assert syms == set() and unloc
    syms, unloc = footprint.touched_symbols(
        "@@ -1 +1 @@\n+        self.cancel_reservation(rid)")
    assert syms == {"cancel_reservation"} and not unloc


def test_a_broadly_reached_edit_is_never_footprinted_to_a_rare_helper_it_calls():
    """The one direction the restriction must never fail in: UNDER-inclusion.

    An edit inside a broadly-reached function (`book_reservation`, exercised by 28 of 30
    tasks) that adds a call to a rare helper (`audit_trace`, 3 tasks) really reaches all 28.
    Footprinting it to the helper's 3 tasks zero-pads 25 tasks that DID move, and the bias
    is not symmetric: zero-padding an out-of-footprint regression raises Δ̄ *and* lowers the
    SE, both pushing toward accept. A candidate whose true full-split Δ is NEGATIVE can
    therefore be accepted — a fabricated gain, which is strictly worse than the low-power
    measurement the restriction exists to fix.

    Two rules keep it out, and both are needed:
      * the enclosing definition is ALWAYS part of the footprint, not only when the hunk
        happens to name nothing else;
      * a surface reaching ≥ ``_UBIQUITOUS_FRACTION`` of tasks makes the edit UNLOCALIZABLE
        (fall back to the full vector) rather than being dropped so that the remaining rare
        symbols can define a confident, narrow, wrong footprint.
    """
    from cap_evolve import footprint, harness
    from cap_evolve.gate import decide
    from cap_evolve.loop import Score, aggregate_scores

    rd = _fresh("under")
    parent, cand = rd.candidate_dir("seed"), rd.candidate_dir("cand_1")
    parent.mkdir(parents=True, exist_ok=True)
    cand.mkdir(parents=True, exist_ok=True)
    (parent / "tools.py").write_text(
        "def book_reservation(self, rid):\n"
        "    total = self.price(rid)\n"
        "    return total\n")
    # The edit is INSIDE book_reservation; the only name it adds is the rare helper.
    (cand / "tools.py").write_text(
        "def book_reservation(self, rid):\n"
        "    total = self.price(rid)\n"
        "    audit_trace(rid)\n"
        "    return total\n")

    broad = {f"t{i}" for i in range(28)}       # exercise book_reservation
    rare = {"t0", "t1", "t2"}                  # ALSO exercise audit_trace
    par_r, cand_r = {}, {}
    for i in range(30):
        t = f"t{i}"
        text = ("book_reservation ran " if t in broad else "searched flights ")
        if t in rare:
            text += "audit_trace logged"
        par_r[t] = 1.0
        # Net HARMFUL: every task reached by the edit lost 0.15.
        cand_r[t] = 0.85 if t in broad else 1.0
        _rollout(rd, "seed", t, 0, par_r[t], text=text)
        _rollout(rd, "cand_1", t, 0, cand_r[t], text=text)

    fp = footprint.footprint(rd, parent_dir=parent, cand_dir=cand,
                             tags=("seed", "cand_1"), all_task_ids=list(par_r))
    # NOT the rare helper's 3 tasks: either the whole broad reach, or no footprint at all.
    assert fp is None or len(fp) >= len(broad), fp

    def _sr(d):
        return aggregate_scores("val", [Score(task_id=t, reward=r, n=10) for t, r in d.items()])

    true_delta = (sum(cand_r.values()) - sum(par_r.values())) / 30
    assert true_delta < 0, true_delta                     # the candidate is harmful

    deltas = harness._paired_deltas(_sr(par_r), _sr(cand_r), footprint=fp)
    d = decide(1.0, 1.0 + true_delta, split="val", mode="paired", paired_deltas=deltas)
    # A net-harmful candidate must never leave the footprint-restricted gate accepted.
    assert not d.accept, (d.reason, fp)
    assert sum(deltas) / len(deltas) < 0, (sum(deltas) / len(deltas), fp)


def test_an_edit_inside_a_body_takes_its_enclosing_definition_as_its_surface():
    """run_finalrun6's cand_7 rewrote one tool's docstring and nothing else. Its changed lines
    name no surface at all, so on the changed lines alone it has no footprint and gets measured
    against the whole split — where its SE was 0.0346, against a real effect of 0.0067.

    The enclosing definition IS the surface for an edit inside a body, and it is taken ONLY
    when the hunk named nothing of its own: a hunk that does name its surfaces must not drag in
    every neighbouring definition that happens to sit inside the diff's context window.
    """
    from cap_evolve import footprint

    docstring_only = (
        "@@ -1,6 +1,6 @@\n"
        "     def update_reservation_passengers(self, rid, passengers):\n"
        '-        """Update the passengers."""\n'
        '+        """Update the passengers on an existing reservation."""\n'
        "         return rid\n")
    syms, unloc = footprint.touched_symbols(docstring_only)
    assert syms == {"update_reservation_passengers"} and not unloc

    # A hunk that names its own surface keeps the enclosing definition ANYWAY. Taking only
    # what the hunk named is what let a broadly-reached edit be footprinted to a rare helper
    # it calls (see the under-inclusion test above); over-including a neighbour that merely
    # sits in the context window costs power, which is the direction that cannot fabricate a
    # gain.
    both = (
        "@@ -1,6 +1,6 @@\n"
        "     def some_unrelated_neighbour(self):\n"
        "         pass\n"
        "+    def cancel_reservations(self, ids):\n"
        "+        return ids\n")
    syms, unloc = footprint.touched_symbols(both)
    assert syms == {"cancel_reservations", "some_unrelated_neighbour"} and not unloc


def test_control_replicates_pool_into_one_lower_variance_parent_reference():
    """The parent-side power gain that costs no rollouts: two byte-identical control
    replicates already on disk are draws from one distribution, so pooling their TRIALS per
    task (not averaging their means) is a better estimate of the same parent."""
    from cap_evolve import harness

    rd = _fresh("pool")
    # Two replicates of the same parent, each 1 trial per task, disagreeing on t0.
    _rollout(rd, "ctl_a", "t0", 0, 1.0)
    _rollout(rd, "ctl_b", "t0", 0, 0.0)

    one = harness.split_result_from_rollouts(rd, "ctl_a", "val")
    pooled = harness.split_result_from_rollouts(rd, ["ctl_a", "ctl_b"], "val")
    assert [pt["n"] for pt in one.per_task] == [1]
    assert [pt["n"] for pt in pooled.per_task] == [2]      # trials merged, not means averaged
    assert pooled.per_task[0]["reward"] == 0.5


# --- 2. broke/fixed thresholded at the measurement's own resolution ----------------------

def test_one_flipped_rollout_in_ten_is_not_a_behavioural_break():
    """The exact shape that poisoned the optimizer's reasoning: 1.0 -> 0.9 at 10 trials.

    That is one rollout out of ten, well inside the task's own measurement error, and it was
    being asserted as a task the candidate BROKE. It must land in ``unresolved`` — a real,
    supra-threshold regression on the same run must still land in ``broke``.
    """
    from cap_evolve import harness

    rd = _fresh("bf")
    # t_noise: parent 10/10, candidate 9/10 -> Δ = -0.1, inside 2·SE (SE_cand = 0.095).
    # t_real:  parent 10/10, candidate 0/10 -> Δ = -1.0, far outside any SE.
    for k in range(10):
        _rollout(rd, "seed", "t_noise", k, 1.0)
        _rollout(rd, "seed", "t_real", k, 1.0)
        _rollout(rd, "cand_1", "t_noise", k, 0.0 if k == 0 else 1.0)
        _rollout(rd, "cand_1", "t_real", k, 0.0)

    imp = harness._candidate_task_impact(rd, "cand_1", "val", parent_of={"cand_1": "seed"})
    assert imp["broke"] == ["t_real"], imp
    assert imp["unresolved"] == ["t_noise"], imp


def test_a_single_trial_run_classifies_exactly_as_it_always_did():
    """At one trial per task there is no variance estimate, the bar collapses to eps, and the
    one draw is all the evidence there is — so the old behaviour is preserved exactly."""
    from cap_evolve import harness

    rd = _fresh("bf1")
    for tid, r in (("1", 1.0), ("2", 1.0), ("3", 0.0)):
        _rollout(rd, "seed", tid, 0, r)
    for tid, r in (("1", 1.0), ("2", 0.0), ("3", 1.0)):
        _rollout(rd, "cand_1", tid, 0, r)

    imp = harness._candidate_task_impact(rd, "cand_1", "val", parent_of={"cand_1": "seed"})
    assert imp["broke"] == ["2"]
    assert imp["fixed"] == ["3"]
    assert imp["unresolved"] == []


def test_an_unresolved_move_is_named_as_such_where_the_optimizer_reads_it():
    """Both places the classification reaches the optimizer must carry the distinction, and
    neither may keep calling the classification 'objective' — a 1-in-10 rollout flip stamped
    as a break was the opposite of objective."""
    from cap_evolve import harness

    rd = _fresh("bfdoc")
    for k in range(10):
        _rollout(rd, "seed", "t_noise", k, 1.0)
        _rollout(rd, "cand_1", "t_noise", k, 0.0 if k == 0 else 1.0)
    rd.log_event("step", candidate="cand_1", parent="seed", accept=False, val=0.99)

    work = Path(tempfile.mkdtemp())
    harness._build_ledger(work, rd)
    ledger = (work / "LEDGER.md").read_text(encoding="utf-8")
    row = [ln for ln in ledger.splitlines() if "cand_1" in ln][0]
    assert "unresolved" in ledger
    assert "2·SE" in ledger
    assert "objective" not in ledger
    # The noisy task is in the row's unresolved cell, and NOT claimed as broken.
    assert "t_noise" in row
    assert row.index("t_noise") > row.index("|", row.index("reject"))

    harness._reconcile_journal(work, rd, "cand_1", accepted=False, val=0.99, delta=-0.01,
                              reason="docstring-only edit")
    journal = (rd.root / "JOURNAL.md").read_text(encoding="utf-8")
    assert "unresolved={t_noise}" in journal
    assert "broke={—}" in journal
    assert "RESULT (framework, objective)" not in journal


def test_a_small_footprint_cannot_call_a_few_flipped_rollouts_significant():
    """The trap the footprint restriction opens, and the floor that closes it.

    run_finalrun6's cand_7 restricts to 4 tasks whose deltas are {0, +0.1, 0, +0.1}. The
    CROSS-TASK SPREAD of those four numbers is small, so the paired SE reads 0.0046 and the
    gate ACCEPTS — on two moves of one flipped rollout each at 10 trials, the very moves
    ``move_is_resolved`` refuses to call real. Unfloored, the two halves of this change
    contradict each other: the ledger says ``unresolved``, the gate says ``significant``.
    """
    from cap_evolve import harness
    from cap_evolve.gate import decide

    deltas = [0.1, 0.0, 0.1, 0.0] + [0.0] * 26        # 4 in footprint, 26 zero-padded
    unfloored = decide(0.5, 0.5067, split="val", mode="paired", paired_deltas=deltas)
    assert unfloored.accept, unfloored.reason          # the trap, reproduced

    # Each of those tasks carries a per-task SE of ~0.1 at 10 trials (one flip in ten).
    se_floor = (4 * (0.1 ** 2 + 0.1 ** 2)) ** 0.5 / 30
    floored = decide(0.5, 0.5067, split="val", mode="paired", paired_deltas=deltas,
                     paired_se_floor=se_floor)
    assert not floored.accept, floored.reason
    # The ledger's bar calls the same per-task move unresolved — the two now agree.
    assert not harness.move_is_resolved(0.9, 1.0, 0.1, 0.1)
    # An UNRESTRICTED vector keeps the SE it always had: the floor defaults to 0.
    assert decide(0.5, 0.5067, split="val", mode="paired",
                  paired_deltas=deltas).threshold == unfloored.threshold


def test_the_no_regression_veto_cannot_fire_on_one_flipped_rollout():
    """The veto REJECTS a candidate the gate had accepted, so it is the strongest consequence
    of the broke/fixed bar — and both the hill-climb and gepa copies were still at 1e-9."""
    from cap_evolve import harness

    assert not harness.move_is_resolved(1.0, 0.9, 0.0, 0.1)   # one flipped rollout of ten
    assert harness.move_is_resolved(1.0, 0.0, 0.0, 0.0)       # a real break clears it
    assert not harness.move_is_resolved(1.0, 1.0, 0.0, 0.0)   # no move at all


# --- 3. the published SE is this round's own, not a constant -----------------------------

def test_the_published_gate_stderr_is_the_se_the_threshold_was_built_from():
    """Three rounds of run_finalrun6 published gate_stderr 0.0738, 0.0738, 0.0738 against
    thresholds 0.0222, 0.0244, 0.0346 at k_se 1.0 — a constant beside three different bars
    derived from it. The published SE must satisfy ``threshold == k_se · SE`` for its own
    round, which is what makes the two numbers readable in one row.
    """
    sys.path.insert(0, str(REPO / "skills" / "algorithms" / "agent-optimize" / "scripts"))
    import commit as commit_mod

    rd = _fresh("se")
    work = rd.root / "work"
    work.mkdir(parents=True, exist_ok=True)
    for it, (thr, res) in enumerate([(0.022173, 0.044347), (0.024361, 0.048721),
                                     (0.034646, 0.069292)]):
        (work / f"round_i{it}.json").write_text(json.dumps({
            # The mean-over-tasks SE the old code published: identical every round, and
            # several times the bar it was printed beside.
            "parent": {"tag": "seed", "reward": 0.5933, "stderr": 0.0737942671874435,
                       "n_tasks": 30},
            "gated_against": {"mode": "parent"},
            "candidates": [{"tag": f"cand_{it}", "stderr": 0.0737942671874435,
                            "gate_delta": 0.001, "gate_threshold": thr, "k_se": 1.0,
                            "n": 30, "resolvable_effect_size": res}],
        }), encoding="utf-8")

    seen = []
    for it in range(3):
        rd.update_spent(iterations=1) if it else None
        # spent.iterations names the round table _round_gate_numbers reads.
        while int(rd.spent.iterations) < it:
            rd.update_spent(iterations=1)
        g = commit_mod._round_gate_numbers(rd, f"cand_{it}")
        # approx, not exact: gate_stderr is rounded to 6dp, so `k_se · stderr == threshold`
        # holds to that precision but not bit-for-bit, and would be fragile at a
        # non-integer k_se where the rounding error is scaled rather than preserved.
        assert abs(g["gate_stderr"] * g["gate_k_se"] - g["gate_threshold"]) < 1e-6, g
        seen.append(g["gate_stderr"])
    # The whole point: it MOVES with the round instead of being one frozen number.
    assert len(set(seen)) == 3, seen


# --- 4. every promised memory file exists, and the ones that exist are promised ----------

def test_the_instructions_pointer_promises_exactly_the_files_it_creates():
    """The pointer told the optimizer to read four files and a directory that nothing on the
    agent-mode path created. Now the code that writes the promise also creates the files, and
    names only what exists — so the promise cannot drift away from the filesystem again."""
    from cap_evolve import harness

    rd = _fresh("mem")
    rd.candidate_dir("seed").mkdir(parents=True, exist_ok=True)
    rd.log_event("step", candidate="cand_1", parent="seed", accept=False, val=0.5)

    work = Path(tempfile.mkdtemp())
    harness._write_instructions_pointer(work / "CLAUDE.md", ".claude/skills",
                                        run_dir=rd, workdir=work)
    pointer = (work / "CLAUDE.md").read_text(encoding="utf-8")

    for name in ("LEDGER.md", "JOURNAL.md", "PROCESS.md", "RUNMAP.md",
                 "META_INSIGHTS.md", "FRAMEWORK_IMPROVEMENTS.md"):
        assert name in pointer, f"{name} not promised"
        assert (work / name).is_file(), f"{name} promised but not created"
    assert not (work / "INSIGHTS.md").exists()
    assert "INSIGHTS.md" not in pointer.replace("META_INSIGHTS.md", "")
    # JOURNAL.md's own seed text points every prior candidate's exact edit at this path.
    assert (work / "prior_iterations").is_dir()
    assert "prior_iterations" in pointer
    # rejected.jsonl always existed on disk and was never mentioned to the optimizer.
    assert "rejected.jsonl" in pointer
    assert str(rd.rejected_path) in pointer


def test_the_pointer_names_no_file_it_could_not_create():
    """Called without a run dir there is nothing to build from, so the pointer must promise
    no cross-iteration file at all rather than name files that are not there."""
    from cap_evolve import harness

    work = Path(tempfile.mkdtemp())
    harness._write_instructions_pointer(work / "CLAUDE.md", ".claude/skills")
    pointer = (work / "CLAUDE.md").read_text(encoding="utf-8")
    for name in ("LEDGER.md", "RUNMAP.md", "prior_iterations", "PROCESS.md"):
        assert name not in pointer, f"{name} promised with nothing to create it from"
    assert "INSTRUCTIONS.md" in pointer      # the one file staging always writes


def test_agent_mode_carries_the_memory_forward_every_round():
    """Not just at staging: ``seed_framework_memory`` writes into the candidate snapshot the
    next round copies from, the same mechanism JOURNAL.md already relied on. A round-1-only
    seed leaves a LEDGER that never mentions any round."""
    from cap_evolve import harness

    rd = _fresh("mem2")
    rd.candidate_dir("seed").mkdir(parents=True, exist_ok=True)
    rd.set_best("seed")
    rd.log_event("step", candidate="cand_1", parent="seed", accept=True, val=0.7)

    written = harness.seed_framework_memory(rd.candidate_dir("seed"), rd)
    assert {"LEDGER.md", "JOURNAL.md", "PROCESS.md", "RUNMAP.md"} <= set(written)
    ledger = (rd.candidate_dir("seed") / "LEDGER.md").read_text(encoding="utf-8")
    assert "cand_1" in ledger and "ACCEPT" in ledger


# --- 5. unlocalizable (non-symbol) content must not be masked away (issue #755) ----------

def test_issue_755_prose_only_hunk_is_not_zero_padded_into_an_accept():
    """Reproduction of issue #755: a tool edit (fixes 4 tasks) bundled with a prose-only
    policy-line edit (breaks 6 tasks, names no code symbol) used to be footprinted to just
    the 4 tool tasks — the prose hunk named no surface and sat outside any enclosing
    definition, so it silently contributed nothing to the footprint while still being part
    of the diff. The 6 broken tasks were zero-padded out of the gate's delta vector and a
    net-negative candidate (true mean -0.2) was ACCEPTED on the masked mean (+0.4).

    Fixed: a changed line that names no surface and has no enclosing definition marks the
    whole diff UNLOCALIZABLE, so ``footprint.footprint`` abandons (returns None) and the
    gate falls back to measuring every task — full and masked agree, and reject.
    """
    from cap_evolve import footprint, harness
    from cap_evolve.gate import decide

    rd = _fresh("i755")
    parent, cand = rd.candidate_dir("seed"), rd.candidate_dir("cand_1")
    parent.mkdir(parents=True, exist_ok=True)
    cand.mkdir(parents=True, exist_ok=True)
    (parent / "tools.py").write_text(
        "def refund_order(order_id):\n    return do_refund(order_id)\n")
    (parent / "prompt.md").write_text(
        "# Policy\nAlways confirm the shipping address before refunding.\n")
    (cand / "tools.py").write_text(
        "def refund_order(order_id):\n    return do_refund(order_id, fast=True)\n")
    (cand / "prompt.md").write_text(
        "# Policy\nNever confirm the shipping address before refunding.\n")

    # t0-t3 call refund_order (the tool edit fixes them); t4-t9 never call it at all — their
    # outcome is decided purely by the policy prose, which names no code symbol.
    reach_tool = {"t0", "t1", "t2", "t3"}
    for i in range(10):
        t = f"t{i}"
        text = "called refund_order" if t in reach_tool else "followed the shipping policy"
        _rollout(rd, "seed", t, 0, (0.0 if t in reach_tool else 1.0), text=text)
        _rollout(rd, "cand_1", t, 0, (1.0 if t in reach_tool else 0.0), text=text)

    fp = footprint.footprint(rd, parent_dir=parent, cand_dir=cand, tags=("seed", "cand_1"),
                             all_task_ids=[f"t{i}" for i in range(10)])
    assert fp is None, fp     # the prose hunk makes the whole diff unlocalizable

    cur_sr = harness.split_result_from_rollouts(rd, "seed", "val")
    cand_sr = harness.split_result_from_rollouts(rd, "cand_1", "val")
    full = harness._paired_deltas(cur_sr, cand_sr, footprint=None)
    masked = harness._paired_deltas(cur_sr, cand_sr, footprint=fp)
    assert full == masked                                   # no restriction was applied
    assert sum(full) / len(full) < 0                         # the candidate is net-harmful

    d = decide(cur_sr.reward, cand_sr.reward, split="val", mode="paired", paired_deltas=masked)
    assert not d.accept, d.reason


def test_a_comment_only_edit_is_neutral_and_keeps_the_footprint():
    """A pure comment line cannot change behaviour, so it must not make the diff
    unlocalizable — unlike a docstring/description line (see the test right below), a
    comment is never read by the model or executed, so it is safe to ignore rather than
    fall back on. It also must not itself localize anything new: ``touched_symbols`` must
    keep the footprint exactly as narrow as the code-only part of the diff would have made
    it on its own."""
    from cap_evolve import footprint

    # A comment-only hunk, with no enclosing def in its own context, beside a hunk that
    # names a real surface — both in the SAME .py file, so the comment's syntax is known.
    diff = (
        "--- a/tools.py\n"
        "+++ b/tools.py\n"
        "@@ -10,2 +10,2 @@\n"
        "-    # old note about rate limiting\n"
        "+    # updated note: rate limiting now uses a token bucket\n"
        "@@ -1,2 +1,2 @@\n"
        "+def refund_order(order_id):\n"
        "+    return do_refund(order_id)\n")
    syms, unloc = footprint.touched_symbols(diff)
    assert syms == {"refund_order", "do_refund"} and not unloc


def test_a_json_description_edit_is_unlocalizable_even_though_a_comment_is_not():
    """Issue #755 review: a tool schema's ``"description"`` line (and, equally, a
    docstring) is NOT a comment — many tool frameworks hand that exact text to the model as
    the string that drives tool SELECTION, so it can change which tasks route through which
    tool no matter which function or tool it sits under. Unlike a comment (never read by the
    model, never executed), it cannot be ruled safe, so it must still make the diff
    unlocalizable and fall back to the full vector."""
    from cap_evolve import footprint

    json_description = (
        '@@ -3,3 +3,3 @@\n'
        '   "name": "refund_order",\n'
        '-  "description": "Refund an order for a customer, fully or partially.",\n'
        '+  "description": "Refund an order for a customer, in full or in part, same day.",\n')
    syms, unloc = footprint.touched_symbols(json_description)
    assert unloc

    docstring_only = '@@ -1,2 +1,2 @@\n-"""Tools for refunds."""\n+"""Tools for refunds and partial refunds."""\n'
    syms, unloc = footprint.touched_symbols(docstring_only)
    assert unloc


def test_a_markdown_bullet_policy_edit_is_unlocalizable_not_a_comment():
    """Follow-up review of #755: comment-neutrality must be FILE-AWARE. ``*`` at the start
    of a line is a comment-continuation marker in a C-style block comment, but it is a
    BULLET in Markdown, and a policy rule written as a bullet list item is exactly the kind
    of content issue #755 needs to stay unlocalizable — a blanket "``*`` is a comment" rule
    would mask it again."""
    from cap_evolve import footprint

    diff = (
        "--- a/prompt.md\n"
        "+++ b/prompt.md\n"
        "@@ -1,1 +1,1 @@\n"
        "-* Always confirm the shipping address before refunding.\n"
        "+* Never confirm the shipping address before refunding.\n")
    syms, unloc = footprint.touched_symbols(diff)
    assert syms == set() and unloc


def test_a_markdown_heading_edit_is_unlocalizable_not_a_comment():
    """``#`` opens a comment in Python/shell/YAML but is a HEADING in Markdown — prose, not
    a comment. A policy document's section heading can change which policy a task follows,
    so it must stay unlocalizable, not be waved through as a neutral comment line."""
    from cap_evolve import footprint

    diff = (
        "--- a/prompt.md\n"
        "+++ b/prompt.md\n"
        "@@ -1,1 +1,1 @@\n"
        "-# Refund Policy\n"
        "+# Refund Policy (revised)\n")
    syms, unloc = footprint.touched_symbols(diff)
    assert syms == set() and unloc


def test_a_python_hash_comment_edit_stays_neutral():
    """The same ``#`` punctuation IS a comment in a ``.py`` file (known from the diff's own
    ``+++ b/tools.py`` header), so it stays neutral — the file-aware fix must not have
    swung all the way to treating every ``#``/``*``/``--`` line as unlocalizable."""
    from cap_evolve import footprint

    diff = (
        "--- a/tools.py\n"
        "+++ b/tools.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-# old note about rate limiting\n"
        "+# updated note: rate limiting now uses a token bucket\n")
    syms, unloc = footprint.touched_symbols(diff)
    assert syms == set() and not unloc


def test_footprint_mask_veto_catches_a_net_negative_candidate_even_with_a_footprint():
    """Defense in depth (issue #755, step 2): even where a footprint WAS established, a
    masked accept whose full unmasked mean is non-positive must still be vetoed — see
    ``harness._footprint_mask_veto``, which ``run_step`` applies right after the gate's
    masked decision."""
    from cap_evolve import harness
    from cap_evolve.gate import decide
    from cap_evolve.loop import Score, aggregate_scores

    # 2 in-footprint tasks move +0.5 each; 8 out-of-footprint tasks move -0.5 each.
    # True full mean = (2*0.5 - 8*0.5) / 10 = -0.3; masked mean = (2*0.5 + 8*0) / 10 = +0.1.
    par = {f"t{i}": 0.5 for i in range(10)}
    cand = {f"t{i}": (1.0 if i < 2 else 0.0) for i in range(10)}
    fp = {"t0", "t1"}

    def _sr(d):
        return aggregate_scores("val", [Score(task_id=t, reward=r, n=1) for t, r in d.items()])

    cur_sr, cand_sr = _sr(par), _sr(cand)
    masked = harness._paired_deltas(cur_sr, cand_sr, footprint=fp)
    d = decide(cur_sr.reward, cand_sr.reward, split="val", mode="paired", paired_deltas=masked)
    assert d.accept, d.reason        # the masked gate alone is fooled, same as issue #755

    vetoed, full_mean = harness._footprint_mask_veto(cur_sr, cand_sr)
    assert vetoed and full_mean < 0
    if vetoed:
        d.accept = False
    assert not d.accept


def test_property_footprint_mask_never_accepts_a_significantly_negative_full_mean():
    """Property (Hypothesis, installed in this venv): for random paired deltas and a random
    footprint mask, the combined footprint-masked gate + ``_footprint_mask_veto`` backstop
    never accepts when the FULL (unmasked) paired-delta mean is SIGNIFICANTLY negative
    (``mean_full < -k_se * SE_full``, the same bar and estimator the paired gate itself uses).

    NOT restated as "full mean <= 0": a correctly-footprinted, genuinely-improving candidate's
    full mean legitimately lands slightly negative from sampling noise on tasks the edit
    cannot reach (their Δ=0 by construction, but one noisy draw is not exactly 0) — vetoing
    on any negative full mean over-rejects real wins (see ``_footprint_mask_veto``'s
    docstring and the reviewer's probe). Only a mean that clears the gate's own significance
    bar in the negative direction is required to reject.
    """
    import pytest
    pytest.importorskip("hypothesis")
    from hypothesis import given, settings, strategies as st

    from cap_evolve import harness
    from cap_evolve.gate import decide, _paired_mean_se
    from cap_evolve.loop import Score, aggregate_scores

    def _sr(d):
        return aggregate_scores("val", [Score(task_id=t, reward=r, n=1) for t, r in d.items()])

    @given(st.lists(
        st.tuples(st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
                  st.booleans()),
        min_size=2, max_size=25))
    @settings(max_examples=300, deadline=None)
    def _check(rows):
        n = len(rows)
        par = {f"t{i}": 0.5 for i in range(n)}
        cand = {f"t{i}": 0.5 + d for i, (d, _) in enumerate(rows)}
        fp = {f"t{i}" for i, (_, in_fp) in enumerate(rows) if in_fp}

        cur_sr, cand_sr = _sr(par), _sr(cand)
        full = harness._paired_deltas(cur_sr, cand_sr, footprint=None)
        masked = harness._paired_deltas(cur_sr, cand_sr, footprint=fp)
        d = decide(cur_sr.reward, cand_sr.reward, split="val", mode="paired", paired_deltas=masked)
        vetoed, full_mean = harness._footprint_mask_veto(cur_sr, cand_sr, k_se=1.0)
        if vetoed:
            d.accept = False
        assert full_mean is not None
        full_mean_check, full_se_check = _paired_mean_se(full)
        assert full_mean_check == full_mean
        if full_mean < -1.0 * full_se_check:
            assert not d.accept, (full_mean, full_se_check, fp, full, masked, d.reason)

    _check()
