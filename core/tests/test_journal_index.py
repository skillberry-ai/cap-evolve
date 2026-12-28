"""The optimizer's copy of JOURNAL.md opens with a framework-written index: one line per
iteration, read off its RESULT stamp. The run-level JOURNAL.md stays pure accumulated
entries, and INSIGHTS.md is neither seeded nor folded by core."""

import json
import shutil

from cap_evolve import Budget, RunDir, harness
from cap_evolve.harness import MdFilesMemory


def _run_dir(tmp_path, ts="idx"):
    return RunDir.create(tmp_path / ".capevolve", ts=ts, budget=Budget(max_iterations=5))


def _book(tmp_path, run_dir, cid, headline, **kw):
    """One iteration: seed a workdir, append an entry below the marker, reconcile it."""
    work = tmp_path / f"work_{cid}"
    work.mkdir()
    harness._seed_journal(work, run_dir)
    j = work / "JOURNAL.md"
    j.write_text(j.read_text(encoding="utf-8") + f"\n## Iteration {cid} — {headline}\n- body\n",
                 encoding="utf-8")
    kw.setdefault("accepted", False)
    kw.setdefault("val", 0.5)
    kw.setdefault("delta", -0.02)
    harness._reconcile_journal(work, run_dir, cid, reason=f"{cid} reason", **kw)
    return work


def _seeded(tmp_path, run_dir, name="next"):
    work = tmp_path / name
    work.mkdir()
    harness._seed_journal(work, run_dir)
    return work, (work / "JOURNAL.md").read_text(encoding="utf-8")


def test_first_iteration_has_no_index(tmp_path):
    rd = _run_dir(tmp_path)
    _, text = _seeded(tmp_path, rd)
    assert harness._JOURNAL_INDEX_OPEN not in text
    assert text.rstrip().endswith(harness._JOURNAL_MARK)


def test_index_lists_every_result_in_order_with_its_verdict(tmp_path):
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_0001", "prompt rule for X", accepted=False, val=0.62, delta=0.08)
    _book(tmp_path, rd, "cand_0002", "helper Y", accepted=True, val=0.70, delta=0.10)
    _book(tmp_path, rd, "cand_0003", "noisy retry", accepted=False, val=None, delta=None,
          indecisive=True)
    _, text = _seeded(tmp_path, rd)

    assert text.count(harness._JOURNAL_INDEX_OPEN) == 1
    index = text.split(harness._JOURNAL_INDEX_OPEN, 1)[1].split(harness._JOURNAL_INDEX_CLOSE, 1)[0]
    lines = [ln for ln in index.splitlines() if ln[:1].isdigit()]
    assert len(lines) == 3
    assert lines[0].startswith("1. `cand_0001` · REJECTED val=0.620 Δ=+0.080")
    assert lines[0].endswith("prompt rule for X")
    assert lines[1].startswith("2. `cand_0002` · ACCEPTED val=0.700 Δ=+0.100")
    assert lines[2].startswith("3. `cand_0003` · UNRESOLVED val=— Δ=—")
    assert "entries 1–3 in full" in index

    # The index sits after the seed header and before the first entry, above the marker.
    assert text.index("# JOURNAL") < text.index(harness._JOURNAL_INDEX_OPEN)
    assert text.index(harness._JOURNAL_INDEX_CLOSE) < text.index("## Iteration cand_0001")
    assert text.index(harness._JOURNAL_INDEX_CLOSE) < text.index(harness._JOURNAL_MARK)


def test_index_points_at_the_last_three_entries(tmp_path):
    rd = _run_dir(tmp_path)
    for i in range(1, 6):
        _book(tmp_path, rd, f"cand_{i}", f"edit {i}")
    _, text = _seeded(tmp_path, rd)
    assert "entries 3–5 in full" in text


def test_run_level_journal_never_holds_the_index(tmp_path):
    rd = _run_dir(tmp_path)
    for i in range(1, 4):
        _book(tmp_path, rd, f"cand_{i}", f"edit {i}")
    run_journal = (rd.root / "JOURNAL.md").read_text(encoding="utf-8")
    assert harness._JOURNAL_INDEX_OPEN not in run_journal
    assert "### Index" not in run_journal
    # Every entry was booked once, with its own stamp.
    for i in range(1, 4):
        assert run_journal.count(f"## Iteration cand_{i} — edit {i}") == 1
        assert run_journal.count(f"<!-- cand_{i}:") == 1


def test_reseeding_a_copy_never_doubles_the_index(tmp_path):
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_1", "edit 1")
    work, first = _seeded(tmp_path, rd)
    harness._seed_journal(work, rd)
    again = (work / "JOURNAL.md").read_text(encoding="utf-8")
    assert again == first
    assert again.count(harness._JOURNAL_INDEX_OPEN) == 1
    assert harness._with_journal_index(harness._with_journal_index(first)) == \
        harness._with_journal_index(first)


def test_index_is_not_part_of_the_pending_handover(tmp_path):
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_1", "edit 1")
    work, _ = _seeded(tmp_path, rd)
    assert harness.pending_handover(work, rd, "cand_2") == ""
    j = work / "JOURNAL.md"
    j.write_text(j.read_text(encoding="utf-8") + "\n## Iteration cand_2 — edit 2\n- body\n",
                 encoding="utf-8")
    pending = harness.pending_handover(work, rd, "cand_2")
    assert pending.startswith("## Iteration cand_2 — edit 2")
    assert harness._JOURNAL_INDEX_OPEN not in pending


def test_stale_clone_with_an_index_is_still_deduped(tmp_path):
    """A working copy cloned from a seeded one (index + prior entry, nothing new) books no
    duplicate of the prior entry and writes no index into the run-level file."""
    rd = _run_dir(tmp_path)
    w1 = _book(tmp_path, rd, "cand_1", "edit 1")
    clone = tmp_path / "clone"
    shutil.copytree(w1, clone)
    harness._seed_journal(clone, rd)  # now holds the index and cand_1's booked entry
    stale = (clone / "JOURNAL.md").read_text(encoding="utf-8").replace(harness._JOURNAL_MARK, "")
    (clone / "JOURNAL.md").write_text(stale + "\n## Iteration cand_1 — edit 1\n- body\n",
                                      encoding="utf-8")
    harness._reconcile_journal(clone, rd, "cand_2", accepted=False, val=0.4, delta=-0.1,
                               reason="cand_2 reason")
    run_journal = (rd.root / "JOURNAL.md").read_text(encoding="utf-8")
    assert run_journal.count("## Iteration cand_1 — edit 1") == 1
    assert "duplicate handover" in run_journal
    assert harness._JOURNAL_INDEX_OPEN not in run_journal


def test_rewritten_journal_without_marker_books_the_entry_not_the_index(tmp_path):
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_1", "edit 1")
    work, text = _seeded(tmp_path, rd)
    rewritten = text.replace(harness._JOURNAL_MARK, "") + "\n## Iteration cand_2 — edit 2\n- x\n"
    (work / "JOURNAL.md").write_text(rewritten, encoding="utf-8")
    assert harness._journal_tail(work).startswith("## Iteration cand_2 — edit 2")


def test_stamp_counts():
    line = ("**RESULT (framework, measured):** REJECTED · fixed={a, b, c} · broke={—} · "
            "regressed={n/a (too few trials per task for a causal claim)}")
    assert harness._stamp_count(line, "fixed") == "3"
    assert harness._stamp_count(line, "broke") == "0"
    assert harness._stamp_count(line, "regressed") == "n/a"
    assert harness._stamp_count(line, "improved") is None


def test_counts_and_headline_truncation_from_a_stamped_journal():
    long_head = "x" * 300
    text = (harness._JOURNAL_SEED.rstrip()
            + f"\n\n## Iteration cand_1 — {long_head}\n- body\n## a sub-heading in the entry\n"
            "\n> **RESULT (framework, measured):** REJECTED (champion unchanged) · val=0.500 "
            "Δ=-0.040 · fixed={t1, t2} · broke={t3} · improved={—} · regressed={t4, t5} · "
            "unresolved={—} (...)\n<!-- cand_1: rejected val=0.500 Δ=-0.040 -->\n"
            "\n## Iteration cand_2 — tiny trials\n"
            "\n> **RESULT (framework, measured):** ACCEPTED (new champion) · val=0.600 Δ=+0.100 · "
            "fixed={n/a (too few trials per task for a causal claim)} · "
            "broke={n/a (too few trials per task for a causal claim)} · improved={n/a (…)} · "
            "regressed={n/a (…)} · unresolved={4 tasks differ}\n"
            "<!-- cand_2: ACCEPTED val=0.600 Δ=+0.100 -->\n")
    index = harness._journal_index(text)
    first, second = [ln for ln in index.splitlines() if ln[:1].isdigit()]
    assert "fixed 2 · broke 1 · regressed 2" in first
    assert first.endswith("…")
    assert len(first.rsplit(" · ", 1)[1]) == harness._INDEX_HEADLINE_MAX
    assert "per-task moves n/a" in second and second.endswith("tiny trials")


def test_a_journal_without_stamps_gets_no_index():
    text = harness._JOURNAL_SEED + "\n## Iteration cand_1 — never reconciled\n"
    assert harness._journal_index(text) == ""
    assert harness._with_journal_index(text) == text


def test_index_failure_still_seeds_the_journal(tmp_path, monkeypatch):
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_1", "edit 1")

    def boom(_text):
        raise RuntimeError("index broke")
    monkeypatch.setattr(harness, "_journal_index", boom)
    work, text = _seeded(tmp_path, rd)
    assert "## Iteration cand_1 — edit 1" in text
    assert text.rstrip().endswith(harness._JOURNAL_MARK)
    events = [json.loads(ln) for ln in (rd.root / "events.jsonl").read_text().splitlines() if ln]
    assert any(e.get("kind") == "optimizer_context_warning"
               and e.get("what") == "JOURNAL.md index" for e in events)


def test_insights_md_is_not_seeded_or_folded(tmp_path):
    rd = _run_dir(tmp_path)
    # An older run dir may already hold a run-level INSIGHTS.md: it is not copied in.
    (rd.root / "INSIGHTS.md").write_text("# old insights\n", encoding="utf-8")
    work = tmp_path / "w"
    work.mkdir()
    written = harness.seed_framework_memory(work, rd)
    assert "INSIGHTS.md" not in written
    assert not (work / "INSIGHTS.md").exists()
    assert "META_INSIGHTS.md" in written and "FRAMEWORK_IMPROVEMENTS.md" in written

    # An optimizer that still writes one: nothing is folded into the run-level file.
    (work / "INSIGHTS.md").write_text(harness._INSIGHTS_SEED + "\n" + harness._INSIGHTS_MARK
                                      + "\n## a lesson\n", encoding="utf-8")
    j = work / "JOURNAL.md"
    j.write_text(j.read_text(encoding="utf-8") + "\n## Iteration cand_1 — edit\n", encoding="utf-8")
    MdFilesMemory().write_handover(rd, work, "cand_1", accepted=False, val=0.5, parent_val=0.6,
                                   reason="r")
    assert (rd.root / "INSIGHTS.md").read_text(encoding="utf-8") == "# old insights\n"


def test_no_per_task_comparison_reads_unknown_not_zero(tmp_path):
    """A candidate with no comparable rollouts has UNKNOWN moves. The stamp and the index must
    not print them as an empty list / "fixed 0 · broke 0", which reads as "harmless"."""
    rd = _run_dir(tmp_path)
    _book(tmp_path, rd, "cand_1", "no rollouts on disk")
    stamp = rd.root.joinpath("JOURNAL.md").read_text(encoding="utf-8")
    stamp = stamp[stamp.rindex("RESULT (framework"):]
    assert "fixed={unknown}" in stamp and "broke={unknown}" in stamp, stamp
    _, text = _seeded(tmp_path, rd)
    line = next(ln for ln in text.splitlines() if ln.startswith("1. `cand_1`"))
    assert "per-task moves unknown" in line and "broke 0" not in line, line
    assert harness._stamp_count("broke={unknown}", "broke") == "unknown"


def test_an_empty_headline_does_not_take_the_next_line():
    text = (harness._JOURNAL_SEED.rstrip()
            + "\n\n## Iteration cand_1\nfirst body line\n"
            "\n> **RESULT (framework, measured):** REJECTED (champion unchanged) · val=0.500 "
            "Δ=-0.040 · fixed={—} · broke={t3} · improved={—} · regressed={—} · unresolved={—}\n"
            "<!-- cand_1: rejected val=0.500 Δ=-0.040 -->\n")
    line = next(ln for ln in harness._journal_index(text).splitlines() if ln.startswith("1."))
    assert "first body line" not in line, line
    assert "fixed 0 · broke 1 · regressed 0" in line, line
