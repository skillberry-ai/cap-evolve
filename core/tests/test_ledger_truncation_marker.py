"""Regression test for #1065: LEDGER.md and the JOURNAL.md RESULT line silently drop
task ids past their 20 / 30 cutoff, with no marker that the list was cut.

A candidate that moves more tasks than the cutoff must still tell the optimizer the
list is incomplete (e.g. "+N more"), not just stop after the first 20/30 ids.
"""

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))


def _write_rollout(run_dir, tag, task_id, reward, split="val"):
    vdir = run_dir.rollouts / split
    vdir.mkdir(parents=True, exist_ok=True)
    rec = {
        "input": {},
        "rollout": {"task_id": task_id, "error": None},
        "score": {"task_id": task_id, "reward": reward, "feedback": "", "raw": {"errored": False}},
    }
    (vdir / f"{task_id}__{tag}__t0.json").write_text(json.dumps(rec), encoding="utf-8")


def _make_run_with_broken_tasks(n):
    """Seed where N tasks pass; cand_0001 breaks all of them."""
    from cap_evolve import RunDir

    tmp = Path(tempfile.mkdtemp())
    rd = RunDir.create(tmp / ".capevolve", ts="trunc")
    task_ids = [f"t{i:03d}" for i in range(n)]
    for tid in task_ids:
        _write_rollout(rd, "seed", tid, 1.0)
        _write_rollout(rd, "cand_0001", tid, 0.0)
    rd.log_event("step", candidate="cand_0001", parent="seed", accept=False)
    return rd, task_ids


def test_ledger_marks_truncated_broke_list():
    """LEDGER.md's broke{} column must say how many ids were cut, not just stop at 20."""
    from cap_evolve import harness

    rd, task_ids = _make_run_with_broken_tasks(25)
    workdir = Path(tempfile.mkdtemp())
    harness._build_ledger(workdir, rd)
    ledger = (workdir / "LEDGER.md").read_text(encoding="utf-8")
    row = [ln for ln in ledger.splitlines() if "cand_0001" in ln][0]

    # All 25 broke ids exist, but only 20 are shown inline -- the row must say 5 more exist.
    assert task_ids[0] in row
    assert task_ids[19] in row
    assert task_ids[20] not in row  # still cut at 20 -- that's unchanged
    assert "+5 more" in row, f"no truncation marker in row: {row!r}"


def test_journal_result_line_marks_truncated_broke_list():
    """The JOURNAL.md RESULT line's broke={} must say how many ids were cut past 30."""
    from cap_evolve import harness

    rd, task_ids = _make_run_with_broken_tasks(35)
    workdir = Path(tempfile.mkdtemp())
    harness._reconcile_journal(workdir, rd, "cand_0001", accepted=False, val=0.0, delta=-1.0,
                                reason="broke everything", indecisive=False)
    journal = (rd.root / "JOURNAL.md").read_text(encoding="utf-8")
    result_line = [ln for ln in journal.splitlines() if "RESULT (framework, measured)" in ln][0]

    assert task_ids[0] in result_line
    assert task_ids[29] in result_line
    assert task_ids[30] not in result_line  # still cut at 30 -- that's unchanged
    assert "+5 more" in result_line, f"no truncation marker in RESULT line: {result_line!r}"


def test_stamp_count_adds_the_more_marker_instead_of_counting_it_as_one_task():
    """``_stamp_count`` reads a RESULT line's ``key={...}`` list for the JOURNAL.md index.

    The ``+N more`` marker _fmt_ids/_fmt_moves append (#1065) is itself a comma-separated
    token, so a naive comma-split undercounts: 35 broken tasks rendered as "t000, ..., t029,
    +5 more" must still report 35, not 31 (30 shown tokens, the last of which is the marker
    counted as one task)."""
    from cap_evolve import harness

    shown = ", ".join(f"t{i:03d}" for i in range(30))
    result_line = f"broke={{{shown}, +5 more}}"
    assert harness._stamp_count(result_line, "broke") == "35"


def test_journal_index_counts_the_full_broke_total_past_the_cutoff():
    """End-to-end: the ``## Index`` line built from a truncated RESULT stamp must show the
    TRUE broke count (35), not the number of ids literally printed inline (30)."""
    from cap_evolve import harness

    rd, task_ids = _make_run_with_broken_tasks(35)
    workdir = Path(tempfile.mkdtemp())
    harness._reconcile_journal(workdir, rd, "cand_0001", accepted=False, val=0.0, delta=-1.0,
                                reason="broke everything", indecisive=False)
    journal = (rd.root / "JOURNAL.md").read_text(encoding="utf-8")
    index = harness._journal_index(journal)
    assert "broke 35" in index, f"index undercounted broke: {index!r}"
