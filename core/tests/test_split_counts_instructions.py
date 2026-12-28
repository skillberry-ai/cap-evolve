"""#868: check shows tasks per split and flags instructions that claim otherwise."""
import json

from cap_evolve import check

SINGLE = ("This project's `train`, `val`, and `test` splits are all the *same single task* "
          "(see `split_ids.json`) — there is no cross-task generalization question.\n")


def _project(tmp_path, instructions):
    proj = tmp_path / "proj"
    (proj / "adapters").mkdir(parents=True)
    (proj / "optimizer").mkdir()
    ids = [f"t{i}" for i in range(34)]
    (proj / "split_ids.json").write_text(
        json.dumps({"train": ids, "val": ids, "test": ids}), encoding="utf-8")
    (proj / "capevolve.yaml").write_text(
        "capabilities: [system-prompt]\nsplit_ids_file: split_ids.json\n"
        "optimizer_instructions_file: optimizer/INSTRUCTIONS.md\n", encoding="utf-8")
    (proj / "optimizer" / "INSTRUCTIONS.md").write_text(instructions, encoding="utf-8")
    (proj / "adapters" / "adapter.py").write_text(
        "from cap_evolve.adapter import CapabilityAdapter, Task\n"
        "class Adapter(CapabilityAdapter):\n"
        "    def tasks(self, split): return [Task(id=f't{i}', input='x') for i in range(34)]\n"
        "    def run_target(self, task, ctx, *, seed=0): return None\n"
        "    def score(self, task, rollout):\n"
        "        from cap_evolve.adapter import Score\n"
        "        return Score(reward=1.0)\n", encoding="utf-8")
    return proj


def test_check_prints_per_split_counts(tmp_path):
    rep = check.run_check(_project(tmp_path, "Be careful.\n"))
    assert any("train 34" in n and "val 34" in n and "test 34" in n for n in rep.notes)


def test_single_task_claim_warns(tmp_path):
    rep = check.run_check(_project(tmp_path, SINGLE))
    assert any(n.startswith("WARNING") and "single task" in n for n in rep.notes)


def test_no_claim_no_warning(tmp_path):
    rep = check.run_check(_project(tmp_path, "Edit one task at a time; tasks are varied.\n"))
    assert not any(n.startswith("WARNING") and "instructions" in n for n in rep.notes)


def test_ordinary_advice_is_not_flagged():
    from cap_evolve.specfile import _SINGLE_TASK_RE as r
    for s in ["Do not overfit to a single task.", "Fix a single task failure",
              "this is not a single-task project", "never edit only one task at a time"]:
        assert not r.search(s), s
    assert r.search(SINGLE)


def test_ordinary_advice_more_false_positives():
    from cap_evolve.specfile import _find_single_task_claim as f
    for s in ["Each val item is one task, so score per item.",
              "Do NOT assume the splits are the same single task.",
              "Never say train and test are the same single task.",
              "The test split is one task per spreadsheet",
              "Don't treat the splits as the same single task."]:
        assert f(s) is None, s
    assert f("The train, val and test splits are one task.") is not None


def _write_proj(tmp_path, spec_extra, instructions, ids_json=None):
    proj = tmp_path / "p"
    (proj / "optimizer").mkdir(parents=True)
    (proj / "capevolve.yaml").write_text(
        "capabilities: [system-prompt]\noptimizer_instructions_file: optimizer/I.md\n"
        + spec_extra, encoding="utf-8")
    (proj / "optimizer" / "I.md").write_text(instructions, encoding="utf-8")
    if ids_json is not None:
        (proj / "ids.json").write_text(json.dumps(ids_json), encoding="utf-8")
    return proj


def test_split_counts_ratios_and_all_ids(tmp_path):
    from cap_evolve.specfile import split_counts
    c = split_counts({"split_seed": 1}, tmp_path, lambda: [f"t{i}" for i in range(20)])
    assert c == {"train": 10, "val": 5, "test": 5}
    assert split_counts({}, tmp_path, None) is None


def test_split_counts_pooled_file(tmp_path):
    from cap_evolve.specfile import format_split_counts, split_counts
    proj = _write_proj(tmp_path, "split_mode: pooled\nsplit_ids_file: ids.json\n", "x",
                       {"feedback": ["a", "b", "c"], "confirm": ["d", "e"], "test": ["f"]})
    c = split_counts({"split_ids_file": "ids.json", "split_mode": "pooled"}, proj)
    assert c == {"train": 3, "val": 2, "test": 1}
    assert format_split_counts(c).split(": ")[1].startswith("train 3, val 2, test 1")


def test_split_counts_unknown_file_shape_and_pooled_fallback(tmp_path):
    from cap_evolve.specfile import split_counts
    proj = _write_proj(tmp_path, "", "x", {"other": [1]})
    assert split_counts({"split_ids_file": "ids.json"}, proj) is None
    assert split_counts({"split_mode": "pooled"}, proj, lambda: ["a", "b"]) is None


def test_n_tasks_claim_warns_and_matching_does_not(tmp_path):
    from cap_evolve.specfile import instructions_task_count_warning as w
    ids = {"train": ["a", "b"], "val": ["c"], "test": ["d"]}
    proj = _write_proj(tmp_path, "split_ids_file: ids.json\n",
                       "There are 10 tasks in every split.\n", ids)
    spec = {"optimizer_instructions_file": "optimizer/I.md"}
    counts = {"train": 2, "val": 1, "test": 1}
    assert "10 tasks in every split" in w(spec, proj, counts)
    assert w(spec, proj, {"train": 10, "val": 10, "test": 10}) == ""


def test_pooled_file_gives_no_false_warning(tmp_path):
    from cap_evolve.specfile import instructions_task_count_warning as w, split_counts
    proj = _write_proj(tmp_path, "", "There are 2 tasks in every split.\n",
                       {"feedback": ["a", "b"], "confirm": ["c", "d"], "test": ["e", "f"]})
    spec = {"optimizer_instructions_file": "optimizer/I.md", "split_ids_file": "ids.json",
            "split_mode": "pooled"}
    assert w(spec, proj, split_counts(spec, proj)) == ""


def _doctor_rows(proj):
    from cap_evolve import cli
    return {r["name"]: r for r in cli._doctor_checks(proj)}


def test_doctor_rows_with_contradicting_file(tmp_path):
    ids = {"train": ["a", "b"], "val": ["c", "d"], "test": ["e", "f"]}
    proj = _write_proj(tmp_path, "split_ids_file: ids.json\n", SINGLE, ids)
    rows = _doctor_rows(proj)
    assert rows["task-counts"]["detail"] == "tasks per split: train 2, val 2, test 2, distinct ids: 6"
    assert rows["instructions-task-count"]["status"] == "warn"


def test_doctor_rows_without_contradiction(tmp_path):
    ids = {"train": ["a", "b"], "val": ["c", "d"], "test": ["e", "f"]}
    proj = _write_proj(tmp_path, "split_ids_file: ids.json\n", "Be careful.\n", ids)
    rows = _doctor_rows(proj)
    assert "task-counts" in rows and "instructions-task-count" not in rows


def test_report_split_counts_prints_and_warns(tmp_path, capsys):
    from cap_evolve import cli
    ids = {"train": ["a", "b"], "val": ["c", "d"], "test": ["e", "f"]}
    proj = _write_proj(tmp_path, "", SINGLE, ids)
    spec = {"optimizer_instructions_file": "optimizer/I.md", "split_ids_file": "ids.json"}
    cli._report_split_counts(spec, proj)
    err = capsys.readouterr().err
    assert "tasks per split: train 2, val 2, test 2, distinct ids: 6" in err
    assert "warning:" in err and "same single task" in err


def test_report_split_counts_does_not_load_adapter(tmp_path, capsys, monkeypatch):
    from cap_evolve import cli, check
    monkeypatch.setattr(check, "load_adapter",
                        lambda p: (_ for _ in ()).throw(AssertionError("adapter loaded")))
    proj = _write_proj(tmp_path, "", "x")
    cli._report_split_counts({"optimizer_instructions_file": "optimizer/I.md"}, proj)
    assert capsys.readouterr().err == ""


def test_missing_split_ids_file_gives_no_counts(tmp_path):
    from cap_evolve.specfile import split_counts
    proj = _write_proj(tmp_path, "split_ids_file: nope.json\n", SINGLE)
    spec = {"split_ids_file": "nope.json", "optimizer_instructions_file": "optimizer/I.md"}
    assert split_counts(spec, proj, lambda: [f"t{i}" for i in range(20)]) is None
    rows = _doctor_rows(proj)
    assert "task-counts" not in rows and "instructions-task-count" not in rows


def test_warning_wording(tmp_path):
    from cap_evolve.specfile import instructions_task_count_warning as w
    ids = {"train": ["a", "b"], "val": ["c", "d"], "test": ["e", "f"]}
    proj = _write_proj(tmp_path, "", SINGLE, ids)
    msg = w({"optimizer_instructions_file": "optimizer/I.md"}, proj,
            {"train": 34, "val": 34, "test": 34})
    assert "but the splits have train 34, val 34, test 34 " in msg
    assert "tasks per split" not in msg


def test_distinct_ids_shown_for_duplicates_and_overlap(tmp_path):
    from cap_evolve.specfile import format_split_counts, split_counts
    proj = _write_proj(tmp_path, "", "x",
                       {"train": ["a", "a", "a"], "val": ["a", "b"], "test": ["b"]})
    c = split_counts({"split_ids_file": "ids.json"}, proj)
    assert c == {"train": 3, "val": 2, "test": 1}
    assert format_split_counts(c) == "tasks per split: train 3, val 2, test 1, distinct ids: 2"
    c = split_counts({}, tmp_path, lambda: [f"t{i}" for i in range(20)])
    assert format_split_counts(c).endswith("distinct ids: 20")


def test_more_single_task_claims():
    from cap_evolve.specfile import _find_single_task_claim as f
    for s in ["The splits are a single task.",
              "Every split contains only one task.",
              "Each split is a single task.",
              "There is no holdout, so the splits are the same single task."]:
        assert f(s) is not None, s
    for s in ["The splits are not a single task.",
              "Don't assume each split is a single task.",
              "Never claim every split contains only one task."]:
        assert f(s) is None, s


def test_more_n_task_claims():
    from cap_evolve.specfile import _find_n_tasks_claim as f
    for s in ["Each split has 34 tasks.", "The splits have 34 tasks each.",
              "Every split contains 34 tasks."]:
        assert f(s).group(1) == "34", s
    for s in ["Edit 3 tasks each iteration.", "It is not true that each split has 34 tasks.",
              "Run 5 tasks each.", "Splits are shuffled; 5 tasks each iteration run",
              "Compare splits with 3 tasks each round."]:
        assert f(s) is None, s


def test_tightened_wordings():
    from cap_evolve.specfile import _find_n_tasks_claim as n, _find_single_task_claim as one
    for s in ["Each split has one task per domain.", "Every split has a single task type."]:
        assert one(s) is None, s
    for s in ["In the train split, pick 3 tasks each.", "For each split, sample 5 tasks each."]:
        assert n(s) is None, s
    m = n("Don't write 10 tasks in every split. The truth: 5 tasks in every split.")
    assert m is not None and m.group(1) == "5"
