"""The rfe_creator adapter's reward composition, pinned without a real pipeline run.

The judges are rfe-creator's own (its eval.yaml / eval-initiative.yaml); the adapter only
turns their verdicts into one reward: ``gate x check penalty x quality``. Pinned here:
the quality judge is normalized over the range the config DECLARES (the 1-5 holistic judge
through the convex SCORE_MAP, a 0-10 per-criterion judge linearly), evidence_fidelity is a
key check, and the diagnostic judges (self_score_calibration, first_review_expectation,
architecture_context_used) stay out of the reward and the optimizer's feedback while still
being reported as metrics.

`core[dev]` ships no PyYAML and a test that skips for a missing dep is worse than none, so
when `yaml` is absent a JSON-backed stand-in is installed before the adapter is imported
(JSON is valid YAML; no fixture here goes through it).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ADAPTER = REPO / "benchmarks" / "rfe_creator" / "template" / "adapter.py"

def _yaml_stub() -> types.ModuleType:
    stub = types.ModuleType("yaml")
    stub.safe_load = lambda s: json.loads(s.read() if hasattr(s, "read") else s)
    stub.safe_dump = lambda obj, *a, **k: json.dumps(obj)
    stub.YAMLError = ValueError
    return stub


def _load_adapter():
    """Import the adapter; without PyYAML, against the JSON stand-in for the import only.

    The stand-in is removed from ``sys.modules`` again as soon as the adapter is loaded
    (the adapter keeps its own reference). Left installed, it would be the ``yaml`` every
    later test in the same session imports, and modules that fall back to their own parser
    when PyYAML is absent (``cap_evolve.specfile``) would get the stand-in instead."""
    try:
        import yaml  # noqa: F401
        stubbed = False
    except ImportError:  # pragma: no cover - depends on the environment
        sys.modules["yaml"] = _yaml_stub()
        stubbed = True
    try:
        spec = importlib.util.spec_from_file_location("rfe_creator_adapter_under_test", ADAPTER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if stubbed:
            sys.modules.pop("yaml", None)


A = _load_adapter()

NEW_CFG = {"judges": [{"name": "files_exist", "check": "x"},
                      {"name": "rfe_quality", "prompt": "p", "score_range": [0, 10]},
                      {"name": "revision_quality", "prompt": "p", "score_range": [1, 5]},
                      {"name": "self_score_calibration", "prompt": "p", "score_range": [0, 5]}]}


def test_judge_ranges_from_config():
    assert A.judge_ranges(NEW_CFG) == {"rfe_quality": (0.0, 10.0), "revision_quality": (1.0, 5.0),
                                       "self_score_calibration": (0.0, 5.0)}


@pytest.mark.parametrize("value, rng, want", [
    (8, (0.0, 10.0), 0.8),          # per-criterion 0-10 judge: linear
    (4, (1.0, 5.0), 0.6),           # holistic 1-5 judge: convex SCORE_MAP
    (4, None, 0.6),                 # a config that declares no range: the 1-5 default
    (True, None, 1.0), (False, (0.0, 10.0), 0.0),
])
def test_as01(value, rng, want):
    assert A._as01({"value": value}, rng) == pytest.approx(want)


def test_quality_uses_declared_ranges():
    pj = {"rfe_quality": {"value": 8}, "revision_quality": {"value": 5}}
    reward, comp = A.compose_reward(pj, "rfe_quality", {}, A.judge_ranges(NEW_CFG))
    assert comp["quality"] == pytest.approx((3 * 0.8 + 1.0) / 4) and reward == pytest.approx(0.85)
    # the same verdicts read against today's 1-5 config would clamp 8 to a 5
    _, old = A.compose_reward(pj, "rfe_quality", {})
    assert old["quality"] == pytest.approx(1.0)


def test_evidence_fidelity_is_a_key_penalty_and_first_review_is_not():
    pj = {"rfe_quality": {"value": 10}, "revision_quality": {"value": 5},
          "evidence_fidelity": {"value": False}, "first_review_expectation": {"value": False}}
    reward, comp = A.compose_reward(pj, "rfe_quality", {}, A.judge_ranges(NEW_CFG))
    assert comp["failed_checks"] == ["evidence_fidelity"]
    assert reward == pytest.approx(0.85)


def test_older_configs_without_the_new_checks_are_unaffected():
    pj = {"rfe_quality": {"value": 5}, "revision_quality": {"value": 5}}
    reward, comp = A.compose_reward(pj, "rfe_quality", {})
    assert reward == pytest.approx(1.0) and comp["failed_checks"] == []


def test_calibration_is_never_in_the_reward_or_the_feedback():
    base = {"rfe_quality": {"value": 9, "rationale": "q"}, "revision_quality": {"value": 5}}
    low = {**base, "self_score_calibration": {"value": 0, "rationale": "SECRET-CALIBRATION"}}
    ranges = A.judge_ranges(NEW_CFG)
    r1, comp = A.compose_reward(base, "rfe_quality", {}, ranges)
    r2, _ = A.compose_reward(low, "rfe_quality", {}, ranges)
    assert r1 == r2
    fb = A.format_feedback(low, "rfe_quality", {}, comp, ranges)
    assert "SECRET-CALIBRATION" not in fb and "self_score_calibration" not in fb


def test_feedback_labels_use_the_declared_range_and_show_sampling():
    pj = {"rfe_quality": {"value": 8, "rationale": "q",
                          "stability": {"samples": 3, "values": [8, 8, 9]}},
          "evidence_fidelity": {"value": True, "rationale": "none", "stability": {"samples": 3}}}
    _, comp = A.compose_reward(pj, "rfe_quality", {}, A.judge_ranges(NEW_CFG))
    fb = A.format_feedback(pj, "rfe_quality", {}, comp, A.judge_ranges(NEW_CFG))
    assert "### rfe_quality — 8/10 (judge sampled 3x)" in fb
    assert "### evidence_fidelity — PASS (judge sampled 3x)" in fb
    assert fb.count("### evidence_fidelity") == 1


# ---- the reward policy: which judges may steer the search ---------------------------------

# Every judge rfe-creator's configs define (eval.yaml / eval-initiative.yaml), all passing.
ALL_CHECKS = ("files_exist", "frontmatter_valid", "run_report_exists", "recommendation_consistency",
              "revision_flag_consistency", "needs_attention_expectation", "classification_signal",
              "revision_coverage", "first_review_expectation", "pipeline_flow",
              "architecture_context_used", "evidence_fidelity")
ANNOTATED = {"expected_classification": "none", "expected_needs_attention": False,
             "tags": ["revision-expected"]}


def _all_pass(**overrides):
    pj = {c: {"value": True, "rationale": f"{c} ok"} for c in ALL_CHECKS}
    pj.update({"rfe_quality": {"value": 8, "rationale": "q"},
               "revision_quality": {"value": 5, "rationale": "r"},
               "self_score_calibration": {"value": 5, "rationale": "c"}})
    for name, value in overrides.items():
        pj[name] = {"value": value, "rationale": f"{name} RATIONALE"}
    return pj


def _reward(pj, annotations=None):
    return A.compose_reward(pj, "rfe_quality", annotations or {}, A.judge_ranges(NEW_CFG))


@pytest.mark.parametrize("overrides, annotations, want", [
    ({}, None, 0.85),
    ({"evidence_fidelity": False}, None, 0.85 * 0.85),
    ({"first_review_expectation": False}, None, 0.85),
    ({"architecture_context_used": False}, None, 0.85),
    ({"pipeline_flow": False}, None, 0.85 * 0.5 * 0.95),
    ({"files_exist": False}, None, 0.85 * 0.5 * 0.95),
    ({"recommendation_consistency": False}, None, 0.85 * 0.95),
    ({"classification_signal": False}, ANNOTATED, 0.85 * 0.85),
    ({"classification_signal": False}, None, 0.85),   # not annotated: not applicable
    ({"evidence_fidelity": False, "first_review_expectation": False}, None, 0.85 * 0.85),
    ({"pipeline_flow": False, "evidence_fidelity": False}, None, 0.85 * 0.5 * 0.95 * 0.85),
    ({"pipeline_flow": False, "files_exist": False}, None, 0.85 * 0.5 * 0.95 * 0.95),
    ({"first_review_expectation": False, "architecture_context_used": False}, None, 0.85),
    ({"pipeline_flow": False, "first_review_expectation": False,
      "architecture_context_used": False}, None, 0.85 * 0.5 * 0.95),
    ({"self_score_calibration": 0}, None, 0.85),
])
def test_reward_scenarios(overrides, annotations, want):
    reward, _ = _reward(_all_pass(**overrides), annotations)
    assert reward == pytest.approx(want)


@pytest.mark.parametrize("name", ["first_review_expectation", "architecture_context_used"])
@pytest.mark.parametrize("annotations", [None, ANNOTATED])
def test_diagnostic_check_cannot_move_the_reward(name, annotations):
    base, comp_base = _reward(_all_pass(), annotations)
    for verdict in (False, True):
        reward, comp = _reward(_all_pass(**{name: verdict}), annotations)
        assert reward == base and comp == comp_base
    # errored, or absent from the config: still the same reward
    errored = _all_pass()
    errored[name] = {"value": None, "error": "judge API error"}
    assert _reward(errored, annotations) == (base, comp_base)
    absent = _all_pass()
    del absent[name]
    assert _reward(absent, annotations) == (base, comp_base)
    # ... including on top of a failure that does count
    with_gate = _all_pass(pipeline_flow=False)
    assert _reward({**with_gate, name: {"value": False}}, annotations)[0] == _reward(
        {**with_gate, name: {"value": True}}, annotations)[0]


@pytest.mark.parametrize("name", ["first_review_expectation", "architecture_context_used"])
@pytest.mark.parametrize("verdict", [True, False])
def test_diagnostic_check_never_reaches_the_optimizer_feedback(name, verdict):
    pj = _all_pass(**{name: verdict})
    pj[name]["rationale"] = "SECRET-DIAGNOSTIC-RATIONALE"
    reward, comp = _reward(pj, ANNOTATED)
    fb = A.format_feedback(pj, "rfe_quality", ANNOTATED, comp, A.judge_ranges(NEW_CFG))
    assert name not in fb and "SECRET-DIAGNOSTIC-RATIONALE" not in fb
    assert name not in comp["failed_checks"]
    # the feedback still carries the judges that do count
    assert "### evidence_fidelity — PASS" in fb and "### pipeline_flow — PASS" in fb


@pytest.mark.parametrize("name, verdict, want", [
    ("first_review_expectation", True, 1.0), ("first_review_expectation", False, 0.0),
    ("architecture_context_used", True, 1.0), ("architecture_context_used", False, 0.0),
    ("self_score_calibration", 4, 4.0),
])
def test_diagnostic_judges_are_still_reported_as_metrics(name, verdict, want):
    assert name in A.DIAGNOSTIC_JUDGES
    metric = A.diagnostic_metric(_all_pass(**{name: verdict}), name)
    assert metric == {"name": name, "value": want, "direction": "higher", "primary": False,
                      "optimizer_hidden": True}


def test_a_diagnostic_with_no_value_reports_no_metric():
    pj = _all_pass()
    pj["first_review_expectation"] = {"value": None, "error": "x"}
    assert A.diagnostic_metric(pj, "first_review_expectation") is None
    assert A.diagnostic_metric(pj, "not_a_judge") is None


def test_policy_constants():
    # evidence_fidelity steers, the provisional / process checks do not
    assert "evidence_fidelity" in A.KEY_CHECKS and "evidence_fidelity" in A.BEHAVIOR_CHECKS
    for name in ("first_review_expectation", "architecture_context_used"):
        assert name not in A.KEY_CHECKS and name not in A.BEHAVIOR_CHECKS
        assert name not in A.applicable_checks(ANNOTATED)
    # pipeline_flow keeps both its gate and its per-check penalty
    assert "pipeline_flow" in A.GATE_CHECKS
    assert (A.GATE_FACTOR, A.OTHER_CHECK_FACTOR) == (0.5, 0.95)


def test_score_raw_carries_no_diagnostic_verdict_or_rationale():
    # Score.raw is copied verbatim into the optimizer's trajectories/: no diagnostic judge there
    pj = _all_pass(first_review_expectation=False, architecture_context_used=False)
    for name in A.DIAGNOSTIC_JUDGES:
        pj[name]["rationale"] = "SECRET-DIAGNOSTIC-RATIONALE"
    visible = A.optimizer_visible_judges(pj)
    assert not set(visible) & set(A.DIAGNOSTIC_JUDGES)
    assert "SECRET-DIAGNOSTIC-RATIONALE" not in json.dumps(visible)
    assert set(visible) == set(pj) - set(A.DIAGNOSTIC_JUDGES)


def test_score_builds_with_hidden_diagnostic_metrics():
    # the Score contract accepts the extra key: one primary metric equal to the reward
    from cap_evolve import Score
    pj = _all_pass()
    reward, _ = _reward(pj)
    metrics = [{"name": "reward", "value": reward, "direction": "higher", "primary": True}]
    metrics += [m for m in (A.diagnostic_metric(pj, k) for k in A.DIAGNOSTIC_JUDGES) if m]
    sc = Score(task_id="t", reward=reward, feedback="", n=1, metrics=metrics)
    assert {m["name"] for m in sc.metrics if m.get("optimizer_hidden")} == set(A.DIAGNOSTIC_JUDGES)


def _fake_reward_run(per_judge, harness_reward=0.0):
    """A stand-in for ``subprocess.run`` of ``agent_eval.harbor.reward``: writes the
    ``judges.json`` ``score()`` reads, wherever ``--out-dir`` points."""
    def fake_run(cmd, **kwargs):
        out_dir = Path(cmd[cmd.index("--out-dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "judges.json").write_text(
            json.dumps({"reward": harness_reward, "per_judge": per_judge}))
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")
    return fake_run


def test_score_marks_an_errored_quality_judge_unmeasured(tmp_path, monkeypatch):
    # rfe_quality always runs (no ``if:``): no usable value from it means the judge
    # errored, not that the case has nothing else to score. Drives score() end to end
    # with a fake harness subprocess, all applicable checks passing.
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    cfg = tmp_path / "eval.yaml"
    cfg.write_text(json.dumps({"judges": []}))
    per_judge = {c: {"value": True, "rationale": "ok"} for c in A.GATE_CHECKS}
    per_judge["rfe_quality"] = {"value": None, "error": "judge API error"}
    monkeypatch.setattr(A.subprocess, "run", _fake_reward_run(per_judge))

    task = A.Task(id="rfe-case-001-x", input={}, metadata={"type": "rfe", "annotations": {}})
    ro = A.Rollout(task_id=task.id, output=str(case_dir), metadata={"config": str(cfg), "run_id": "r"})
    sc = A.Adapter().score(task, ro)
    assert (sc.raw or {}).get("errored") is True, sc.raw


def test_score_raw_does_not_leak_the_harness_reward(tmp_path, monkeypatch):
    # Score.raw is copied verbatim into the optimizer's trajectories/; the harness's own
    # default reward (which averages every judge, self_score_calibration included) is not
    # what cap-evolve optimizes and must not leak there.
    case_dir = tmp_path / "case2"
    case_dir.mkdir()
    cfg = tmp_path / "eval2.yaml"
    cfg.write_text(json.dumps({"judges": []}))
    per_judge = {c: {"value": True, "rationale": "ok"} for c in A.GATE_CHECKS}
    per_judge["rfe_quality"] = {"value": 8, "rationale": "q"}
    monkeypatch.setattr(A.subprocess, "run", _fake_reward_run(per_judge, harness_reward=0.75))

    task = A.Task(id="rfe-case-002-x", input={}, metadata={"type": "rfe", "annotations": {}})
    ro = A.Rollout(task_id=task.id, output=str(case_dir), metadata={"config": str(cfg), "run_id": "r"})
    sc = A.Adapter().score(task, ro)
    assert "harness_reward" not in (sc.raw or {})


def test_annotation_reading_checks_redact_their_rationale():
    # classification_signal, needs_attention_expectation and revision_coverage read the gold
    # annotation and may quote it in their rationale (#1091); that rationale must not reach
    # the optimizer's feedback, only the PASS/FAIL label.
    ann = {"expected_classification": "SECRET-GOLD-LABEL", "expected_needs_attention": True,
           "tags": ["revision-expected"]}
    pj = _all_pass()
    pj["classification_signal"] = {"value": True,
                                   "rationale": "no review flagged the item as a misfiled SECRET-GOLD-LABEL"}
    pj["needs_attention_expectation"] = {"value": True, "rationale": "needs_attention expected SECRET-GOLD-LABEL"}
    pj["revision_coverage"] = {"value": True, "rationale": "revision covered SECRET-GOLD-LABEL"}
    _, comp = _reward(pj, ann)
    fb = A.format_feedback(pj, "rfe_quality", ann, comp, A.judge_ranges(NEW_CFG))
    assert "SECRET-GOLD-LABEL" not in fb
    for name in ("classification_signal", "needs_attention_expectation", "revision_coverage"):
        assert f"### {name} — PASS" in fb
    # a check that doesn't read annotations keeps its rationale
    assert "evidence_fidelity ok" in fb


def test_annotation_reading_checks_are_redacted_from_score_raw_too():
    # Score.raw["per_judge"] (optimizer_visible_judges) lands in the optimizer's
    # trajectories/ verbatim (harness.copy_rollout_for_optimizer) -- same leak as the
    # feedback string, through a different path (#1091 follow-up).
    pj = _all_pass()
    pj["classification_signal"] = {"value": True, "rationale": "misfiled as SECRET-GOLD-LABEL"}
    pj["needs_attention_expectation"] = {"value": True, "rationale": "expected SECRET-GOLD-LABEL"}
    pj["revision_coverage"] = {"value": True, "rationale": "covered SECRET-GOLD-LABEL"}
    visible = A.optimizer_visible_judges(pj)
    assert "SECRET-GOLD-LABEL" not in json.dumps(visible)
    for name in ("classification_signal", "needs_attention_expectation", "revision_coverage"):
        assert visible[name]["value"] is True and "rationale" not in visible[name]
    # a check that doesn't read annotations keeps its rationale
    assert visible["evidence_fidelity"]["rationale"] == "evidence_fidelity ok"


def test_format_feedback_labels_a_judge_not_in_any_reward_tuple():
    # a judge upstream defines that the adapter lists in no reward tuple (e.g. a newer
    # config's needs_attention_source_recorded) must say so, or the optimizer chases it
    # for nothing.
    pj = _all_pass()
    pj["needs_attention_source_recorded"] = {"value": False, "rationale": "x"}
    assert "needs_attention_source_recorded" not in A.GATE_CHECKS + A.BEHAVIOR_CHECKS
    _, comp = _reward(pj)
    fb = A.format_feedback(pj, "rfe_quality", {}, comp, A.judge_ranges(NEW_CFG))
    assert "### needs_attention_source_recorded — FAIL (not in the reward)" in fb


def test_the_yaml_stand_in_does_not_leak_into_other_tests():
    # without PyYAML the stand-in exists only while the adapter is imported
    try:
        import yaml  # noqa: F401
    except ImportError:
        assert "yaml" not in sys.modules
    else:
        assert getattr(sys.modules["yaml"], "__file__", None), "the real PyYAML, not a stand-in"


@pytest.mark.parametrize("task_id", ["case-001-model-signature-verification-at-serving",
                                     "unknown-case-001", ""])
def test_run_target_turns_a_bad_task_id_into_an_infra_error(tmp_path, task_id):
    # "Never raises": an id that is not <type>-<case> (e.g. a stale tier list from before the
    # rfe-/initiative- prefixes) becomes Rollout.error instead of an exception
    from cap_evolve import Task
    ro = A.Adapter().run_target(Task(id=task_id, input={}), tmp_path)
    assert ro.output is None and "is not <type>-<case>" in (ro.error or "")
    assert ro.task_id == task_id


@pytest.mark.parametrize("task_id, want", [
    ("rfe-case-001-model-signature-verification-at-serving",
     ("rfe", "case-001-model-signature-verification-at-serving")),
    ("initiative-case-005-notifications-platform", ("initiative", "case-005-notifications-platform")),
])
def test_split_id(task_id, want):
    assert A._split_id(task_id) == want


# ---- the in-repo CI arm (ci/benchmarks/rfe-creator + run_suite.sh) speaks the adapter's contract

CI = REPO / "ci" / "benchmarks"
TIERS = {t: json.loads((CI / "rfe-creator" / t / "tasks.json").read_text()) for t in ("smoke", "full")}


@pytest.mark.parametrize("tier", sorted(TIERS))
def test_tier_ids_are_the_adapters_type_prefixed_ids(tier):
    ids = [t["id"] for t in TIERS[tier]]
    assert len(ids) == len(set(ids)), "duplicate task id"
    for tid in ids:
        typ, case = A._split_id(tid)  # raises for an old bare case-NNN id
        assert typ in A.TYPES and case.startswith("case-")
    # both types are exercised, so a change that breaks one pipeline shows up in every tier
    assert {A._split_id(t)[0] for t in ids} == set(A.TYPES)


def test_smoke_is_a_subset_of_full():
    full = {t["id"] for t in TIERS["full"]}
    assert {t["id"] for t in TIERS["smoke"]} <= full


def _rfe_arm() -> str:
    text = (CI / "lib" / "run_suite.sh").read_text()
    start = text.index("  rfe-creator)\n")
    return text[start:text.index("\n    ;;\n", start)]


def test_run_suite_builds_the_seed_with_the_adapter_and_passes_the_overlay():
    arm = _rfe_arm()
    assert "adapter.py\" --make-seed \"$SEED\"" in arm
    assert "RFE_EVAL_OVERLAY=" in arm and "eval_overlay.yaml" in arm
    for stale in ("RFE_EVAL_CONFIG", "eval.merged.yaml", "rfe.speedrun", "rfe-feasibility-review"):
        assert stale not in arm, stale
    # the arm refuses an unbootstrapped clone, as the adapter would
    assert ".context/assess-rfe" in arm


def test_fetch_data_bootstraps_both_types_and_prints_the_overlay():
    text = (CI / "rfe-creator" / "utils" / "fetch_data.sh").read_text()
    for need in ("scripts/bootstrap.sh --type rfe", "scripts/bootstrap.sh --type initiative",
                 "scripts/fetch-architecture-context.sh", "github.com/fullsend-ai/rfe-creator",
                 "github.com/fullsend-ai/agent-eval-harness", 'echo "RFE_EVAL_OVERLAY='):
        assert need in text, need
    assert "RFE_EVAL_CONFIG" not in text


def test_eval_overlay_carries_no_reward():
    # the adapter composes the reward; a reward: here would only change the recorded
    # harness_reward, never what cap-evolve optimizes
    overlay = (CI / "rfe-creator" / "eval_overlay.yaml").read_text()
    assert "\nreward:" not in overlay and not overlay.startswith("reward:")
    assert not (CI / "rfe-creator" / "reward_overlay.yaml").exists()
