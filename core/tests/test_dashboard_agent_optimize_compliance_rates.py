"""Issue #639: agent-optimize's optimizer self-compliance rate, as a MEASURED metric.

Computed once in ``dashboard.reduce_run`` (``algo_extra["compliance_rates"]``) from data
the run dir already records: ``agent_optimize_round_batch``/``agent_optimize_compliance``
events for the screening/merge rates, and each non-merge candidate's own
``candidates/<id>/PROCESS.md`` "Ranked issue list" table for the failure-reclustering rate
(the same count ``commit.py``'s own precondition uses, via ``harness.ranked_issue_rows``).
The report (skills/phases/report/scripts/run.py) renders the same numbers as an
"Optimizer compliance" section.
"""

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core"))


def _process_md(filled: bool) -> str:
    header = ("## Ranked issue list (clusters by # failing tasks x trials, biggest first)\n"
              "| rank | cluster | tasks | shared root cause | tag | planned change class |\n"
              "|---|---|---|---|---|---|\n")
    if not filled:
        return header
    return header + "| 1 | cluster_a | 12,14 | timeout on cancel path | cand_x | policy |\n"


def _make_run(events, candidate_process_md: dict[str, bool] | None = None):
    from cap_evolve import Budget, RunDir, dashboard
    tmp = Path(tempfile.mkdtemp())
    rd = RunDir.create(tmp, ts="t", budget=Budget())
    rd.events_path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    for cid, filled in (candidate_process_md or {}).items():
        cdir = rd.root / "candidates" / cid
        cdir.mkdir(parents=True)
        (cdir / "PROCESS.md").write_text(_process_md(filled), encoding="utf-8")
    return rd, dashboard


# A realistic 3-round, 5-candidate + 1-merge agent-optimize run with known, hand-counted
# compliance numbers:
#   round 1: cand_1 alone, screened                              -> screening used
#   round 2: cand_2+cand_3, both screened, 1 eligible pair,
#            no_merge=False                                      -> screening used, merge attempted
#   round 3: cand_4+cand_5, both UNSCREENED, 1 eligible pair,
#            no_merge=True (--no-merge)                          -> screening NOT used, merge NOT attempted
#   cand_m: merge of cand_2+cand_3 (excluded from the ranked-table denominator, like commit.py)
_EVENTS = [
    {"t": 1.0, "kind": "splits", "train": 1, "val": 1, "test": 1, "seed": 0},
    {"t": 2.0, "kind": "agent_optimize_round_batch", "batch_id": "b1", "candidates": ["cand_1"],
     "n_candidates": 1, "no_merge": False, "merge_eligible_pairs": []},
    {"t": 2.1, "kind": "agent_optimize_compliance", "tag": "cand_1", "iteration": 1,
     "screened_before_fullval": True},
    {"t": 3.0, "kind": "step", "candidate": "cand_1", "accept": True, "parent": "seed"},

    {"t": 4.0, "kind": "agent_optimize_round_batch", "batch_id": "b2",
     "candidates": ["cand_2", "cand_3"], "n_candidates": 2, "no_merge": False,
     "merge_eligible_pairs": [["cand_2", "cand_3"]]},
    {"t": 4.1, "kind": "agent_optimize_compliance", "tag": "cand_2", "iteration": 2,
     "screened_before_fullval": True},
    {"t": 4.2, "kind": "agent_optimize_compliance", "tag": "cand_3", "iteration": 2,
     "screened_before_fullval": True},
    {"t": 5.0, "kind": "step", "candidate": "cand_2", "accept": False, "parent": "cand_1"},
    {"t": 5.1, "kind": "step", "candidate": "cand_3", "accept": False, "parent": "cand_1"},
    {"t": 5.2, "kind": "step", "candidate": "cand_m", "accept": True, "parent": "cand_2",
     "merge_of": ["cand_2", "cand_3"]},

    {"t": 6.0, "kind": "agent_optimize_round_batch", "batch_id": "b3",
     "candidates": ["cand_4", "cand_5"], "n_candidates": 2, "no_merge": True,
     "merge_eligible_pairs": [["cand_4", "cand_5"]]},
    {"t": 6.1, "kind": "agent_optimize_compliance", "tag": "cand_4", "iteration": 3,
     "screened_before_fullval": False, "skip_screen_ladder": True},
    {"t": 6.2, "kind": "agent_optimize_compliance", "tag": "cand_5", "iteration": 3,
     "screened_before_fullval": False, "skip_screen_ladder": True},
    {"t": 7.0, "kind": "step", "candidate": "cand_4", "accept": False, "parent": "cand_m"},
    {"t": 7.1, "kind": "step", "candidate": "cand_5", "accept": False, "parent": "cand_m"},
]

# cand_1, cand_2, cand_5 have a filled table; cand_3, cand_4 and the merge cand_m don't.
_PROCESS = {"cand_1": True, "cand_2": True, "cand_3": False, "cand_4": False,
            "cand_5": True, "cand_m": False}


def test_compliance_rates_exact_numerators_and_denominators():
    rd, dashboard = _make_run(_EVENTS, _PROCESS)
    reduced = dashboard.reduce_run(rd)
    rates = reduced["summary"]["algo_extra"]["compliance_rates"]

    assert rates["screening_used"] == {"numerator": 2, "denominator": 3, "rate": round(2 / 3, 4)}
    assert rates["merge_attempted_when_eligible"] == {
        "numerator": 1, "denominator": 2, "rate": 0.5}
    # ranked list: filled for cand_1, cand_2, cand_5 (3) out of 5 non-merge candidates
    # (cand_m excluded) = 3/5. cand_m's own (empty) table must NOT affect the count.
    assert rates["ranked_issue_list_filled"] == {
        "numerator": 3, "denominator": 5, "rate": 0.6}
    assert reduced["summary"]["capabilities"]["compliance_rates"] is True


def test_empty_agent_optimize_run_reports_null_not_zero():
    rd, dashboard = _make_run([
        {"t": 1.0, "kind": "splits", "train": 1, "val": 1, "test": 1, "seed": 0},
        # one agent-optimize marker event so the run is identified as agent-optimize,
        # with no rounds/candidates behind it at all.
        {"t": 2.0, "kind": "agent_optimize_compliance", "tag": "cand_1", "iteration": 1,
         "screened_before_fullval": True},
    ])
    reduced = dashboard.reduce_run(rd)
    rates = reduced["summary"]["algo_extra"]["compliance_rates"]
    # screening_used's own denominator (round batches) is 0 here — no agent_optimize_round_batch
    # event was logged — so it is null, not 0, even though a compliance event exists.
    assert rates["screening_used"] == {"numerator": 0, "denominator": 0, "rate": None}
    assert rates["merge_attempted_when_eligible"] == {
        "numerator": 0, "denominator": 0, "rate": None}
    assert rates["ranked_issue_list_filled"] == {
        "numerator": 0, "denominator": 0, "rate": None}


def test_hill_climb_run_has_no_compliance_rates_at_all():
    rd, dashboard = _make_run([
        {"t": 1.0, "kind": "splits", "train": 1, "val": 1, "test": 1, "seed": 0},
        {"t": 2.0, "kind": "step", "candidate": "cand_1", "accept": True, "parent": "seed"},
        {"t": 3.0, "kind": "convergence", "candidate": "cand_1"},
    ])
    reduced = dashboard.reduce_run(rd)
    assert "compliance_rates" not in reduced["summary"]["algo_extra"]
    assert reduced["summary"]["capabilities"]["compliance_rates"] is False


def _run_report(run_dir):
    scripts = REPO / "skills" / "phases" / "report" / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        spec = importlib.util.spec_from_file_location("report_run_test_compliance", scripts / "run.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            assert mod.main(["--run-dir", str(run_dir), "--no-dashboard"]) == 0
    finally:
        sys.path.remove(str(scripts))
    return (run_dir / "report.md").read_text()


def test_report_md_shows_optimizer_compliance_section_for_agent_optimize():
    rd, _dashboard = _make_run(_EVENTS, _PROCESS)
    md = _run_report(rd.root)
    assert "## Optimizer compliance" in md, md
    assert "Screening used: 67% (2/3) of rounds" in md, md
    assert "Merge attempted when eligible: 50% (1/2)" in md, md
    assert "Ranked issue list filled: 60% (3/5)" in md, md


def test_report_md_renders_null_rate_as_not_recorded_not_zero():
    # No agent_optimize_round_batch / step events behind the one compliance marker event:
    # every rate's denominator is 0, so report.md must say "not recorded" rather than a
    # fraction like "null (0/0)", which would read as a measured zero.
    rd, _dashboard = _make_run([
        {"t": 1.0, "kind": "splits", "train": 1, "val": 1, "test": 1, "seed": 0},
        {"t": 2.0, "kind": "agent_optimize_compliance", "tag": "cand_1", "iteration": 1,
         "screened_before_fullval": True},
    ])
    md = _run_report(rd.root)
    assert "## Optimizer compliance" in md, md
    assert "Screening used: not recorded" in md, md
    assert "Merge attempted when eligible: not recorded" in md, md
    assert "Ranked issue list filled: not recorded" in md, md
    assert "null" not in md, md
    assert "0/0" not in md, md


def test_report_md_omits_optimizer_compliance_section_for_hill_climb():
    rd, _dashboard = _make_run([
        {"t": 1.0, "kind": "splits", "train": 1, "val": 1, "test": 1, "seed": 0},
        {"t": 2.0, "kind": "step", "candidate": "cand_1", "accept": True, "parent": "seed"},
        {"t": 3.0, "kind": "convergence", "candidate": "cand_1"},
    ])
    md = _run_report(rd.root)
    assert "Optimizer compliance" not in md, md
