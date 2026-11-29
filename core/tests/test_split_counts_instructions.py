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
