"""Pin the code facts the four merged skill PRs (#368/#369/#373/#380) ASSERT.

A skill that describes behavior the code does not have is the exact failure mode
those PRs were written to remove — and three of them came straight back when #386
and #350 restructured the code afterwards. These tests are the mechanical half of
"the skill and the code cannot drift silently": each one fails the day the code
changes, so whoever changes it is told which SKILL.md sentence is now a lie.

Deliberately NOT a doc linter. Each test pins ONE behavior a skill states in
plain language, and names the sentence it is pinning.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

CORE = str(Path(__file__).resolve().parents[1])
if CORE not in sys.path:
    sys.path.insert(0, CORE)

from cap_evolve import tool_surface  # noqa: E402
from cap_evolve.types import NON_CAPABILITY_DIRS, NON_CAPABILITY_FILES  # noqa: E402

SKILLS = Path(__file__).resolve().parents[2] / "skills"


# ---- #373 / #352: the policy path ----------------------------------------

def test_load_policy_reads_the_capability_dir_not_inputs(tmp_path):
    """`mcp-tool/SKILL.md`: "the effective policy is `policy.json` **in the
    capability dir** (not `inputs/policy.json`)". Seven doc surfaces used to claim
    `inputs/`, so a policy written as documented was silently ignored (#352). It must
    never again be silently ignored: with no real `policy.json`, a stray
    `inputs/policy.json` now raises instead of falling back to the default."""
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "policy.json").write_text(json.dumps({"allow": ["schema"]}))
    default = {"allow": ["description"]}
    try:
        tool_surface.load_policy(tmp_path, default)
    except ValueError as e:
        assert "inputs" in str(e) and "policy.json" in str(e)
    else:
        raise AssertionError("a stray inputs/policy.json with no real policy.json must raise, "
                              "not silently fall back to the default (#352)")

    # the real path takes precedence once it exists, even with the stray file present
    (tmp_path / "policy.json").write_text(json.dumps({"allow": ["schema"]}))
    assert tool_surface.load_policy(tmp_path, default)["allow"] == ["schema"]


def test_load_policy_default_when_genuinely_absent(tmp_path):
    """No policy.json anywhere (not even at the stray inputs/ path) -> the default, no error."""
    default = {"allow": ["description"]}
    assert tool_surface.load_policy(tmp_path, default) == default


def test_load_policy_docstrings_name_the_path_it_actually_reads():
    """The loader's own docstrings are the most authoritative surface there is; both used to
    name `inputs/policy.json` while the code read `<capability_dir>/policy.json` (#352).

    Naming the wrong path is fine when it is being ruled OUT — what must never happen again
    is a docstring that presents `inputs/policy.json` as the file the loader reads.
    """
    for where, text in (("load_policy docstring", tool_surface.load_policy.__doc__),
                        ("module docstring", tool_surface.__doc__)):
        flat = " ".join((text or "").split())
        assert "<capability_dir>/policy.json" in flat, \
            f"{where} does not name <capability_dir>/policy.json, the path load_policy reads"
        if "inputs/policy.json" in flat:
            assert ("NOT ``inputs/policy.json``" in flat or "silently ignored" in flat), \
                f"{where} names inputs/policy.json without ruling it out"


# ---- #373/#372: apply() filters the LABEL, not the effect ----------------

def test_apply_refuses_a_schema_rewrite_smuggled_through_params(tmp_path):
    """`mcp-tool/SKILL.md`: when a policy does not allow `schema`, a `params` value
    may only touch `properties.<field>.description` — a value carrying `type`,
    `required`, `enum`, or a bare `properties` replacement is refused, not
    shallow-merged into the wire schema (#372)."""
    (tmp_path / "tools.json").write_text(json.dumps({"tools": [
        {"name": "t", "description": "d",
         "parameters": {"type": "object", "properties": {"n": {"type": "integer"}},
                        "required": ["n"]},
         "examples": []}]}))
    policy = {"allow": ["description", "params", "examples", "add", "remove"]}
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "params",
         "value": {"type": "array", "required": ["x"], "properties": {}}}])
    assert report["refused"], "a params value carrying type/required must be refused"
    params = json.loads((tmp_path / "tools.json").read_text())["tools"][0]["parameters"]
    assert params == {"type": "object", "properties": {"n": {"type": "integer"}},
                       "required": ["n"]}, "the wire schema must NOT be rewritten"

    # the documented safe shape - a per-field description - still applies.
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "params",
         "value": {"properties": {"n": {"description": "count of items"}}}}])
    assert report["refused"] == []
    params = json.loads((tmp_path / "tools.json").read_text())["tools"][0]["parameters"]
    assert params["properties"]["n"] == {"type": "integer", "description": "count of items"}

    # a policy that DOES allow schema (the `tools` capability) keeps the full merge.
    full_policy = {"allow": ["params", "schema"]}
    report = tool_surface.apply(tmp_path, full_policy, [
        {"tool": "t", "kind": "params", "value": {"type": "array", "required": ["x"]}}])
    assert report["refused"] == []
    params = json.loads((tmp_path / "tools.json").read_text())["tools"][0]["parameters"]
    assert params["type"] == "array" and params["required"] == ["x"]


def test_apply_refuses_a_code_key_smuggled_through_add(tmp_path):
    """`mcp-tool/SKILL.md`: `add` means "expose a tool the server already serves" —
    a value carrying a `code` key is refused when `code` is not in the policy,
    instead of landing on the artifact verbatim (#372)."""
    (tmp_path / "tools.json").write_text(json.dumps({"tools": []}))
    policy = {"allow": ["add"]}
    report = tool_surface.apply(tmp_path, policy, [
        {"kind": "add",
         "value": {"name": "u", "description": "d", "parameters": {}, "code": "x"}}])
    assert report["refused"], "an add carrying a 'code' key must be refused"
    assert not json.loads((tmp_path / "tools.json").read_text())["tools"]

    # a policy that DOES allow code (the `tools` capability) keeps add/compose+code.
    full_policy = {"allow": ["add", "code"]}
    report = tool_surface.apply(tmp_path, full_policy, [
        {"kind": "add",
         "value": {"name": "u", "description": "d", "parameters": {}, "code": "x"}}])
    assert report["refused"] == []
    added = [t for t in json.loads((tmp_path / "tools.json").read_text())["tools"]
             if t["name"] == "u"][0]
    assert "code" in added


def _one_tool(tmp_path):
    (tmp_path / "tools.json").write_text(json.dumps({"tools": [
        {"name": "t", "description": "d",
         "parameters": {"type": "object", "properties": {"n": {"type": "integer"}},
                        "required": ["n"]},
         "examples": []}]}))
    return {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def test_apply_refuses_a_params_edit_that_adds_or_mistypes_a_field(tmp_path):
    """#372 review: a description-only `params` edit must not create a field the server does
    not serve, and its description must be a string."""
    seed = _one_tool(tmp_path)
    policy = {"allow": ["description", "params", "examples", "add", "remove"]}
    for value in ({"properties": {"new_field": {"description": "x"}}},
                  {"properties": {"n": {"description": 0}}},
                  {"properties": {"n": {"description": {"type": "string"}}}}):
        report = tool_surface.apply(tmp_path, policy, [{"tool": "t", "kind": "params", "value": value}])
        assert report["refused"], value
        assert json.loads((tmp_path / "tools.json").read_text())["tools"][0]["parameters"] == seed


def test_apply_refuses_remove_then_add_that_rewrites_a_schema(tmp_path):
    """#372: `remove` + `add` in one batch must not replace an existing tool's schema."""
    seed = _one_tool(tmp_path)
    policy = {"allow": ["description", "params", "examples", "add", "remove"]}
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "remove"},
        {"kind": "add", "value": {"name": "t", "description": "d2",
                                  "parameters": {"type": "array", "required": ["x"]}}}])
    assert report["refused"], "re-adding t with new parameters must be refused"
    # same parameters (a re-describe) still goes through
    report = tool_surface.apply(tmp_path, policy, [
        {"kind": "add", "value": {"name": "t", "description": "d3", "parameters": seed}}])
    assert report["refused"] == []
    # a policy that allows schema keeps the old behaviour
    report = tool_surface.apply(tmp_path, {"allow": ["add", "remove", "schema"]}, [
        {"tool": "t", "kind": "remove"},
        {"kind": "add", "value": {"name": "t", "parameters": {"type": "array"}}}])
    assert report["refused"] == []


def test_remove_then_add_that_changes_only_a_description_keeps_the_tool(tmp_path):
    """#372 review r2: a re-add differing only in a field description is an allowed edit; refusing
    it after the remove applied would delete the tool. Same after a params edit in the batch."""
    seed = _one_tool(tmp_path)
    policy = {"allow": ["description", "params", "examples", "add", "remove"]}
    described = {**seed, "properties": {"n": {"type": "integer", "description": "count"}}}
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "remove"},
        {"kind": "add", "value": {"name": "t", "description": "d", "parameters": described}}])
    assert report["refused"] == []
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "params", "value": {"properties": {"n": {"description": "new"}}}},
        {"tool": "t", "kind": "remove"},
        {"kind": "add", "value": {"name": "t", "description": "d", "parameters": seed}}])
    assert report["refused"] == []
    assert [t["name"] for t in json.loads((tmp_path / "tools.json").read_text())["tools"]] == ["t"]


def test_readd_cannot_land_a_non_string_description(tmp_path):
    seed = _one_tool(tmp_path)
    policy = {"allow": ["params", "add", "remove"]}
    bad = {**seed, "properties": {"n": {"type": "integer", "description": {"type": "string"}}}}
    report = tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "remove"},
        {"kind": "add", "value": {"name": "t", "description": "d", "parameters": bad}}])
    assert report["refused"]


def test_empty_params_spec_keeps_the_existing_description(tmp_path):
    _one_tool(tmp_path)
    policy = {"allow": ["params"]}
    tool_surface.apply(tmp_path, policy, [
        {"tool": "t", "kind": "params", "value": {"properties": {"n": {"description": "count"}}}}])
    tool_surface.apply(tmp_path, policy, [{"tool": "t", "kind": "params", "value": {"properties": {"n": {}}}}])
    params = json.loads((tmp_path / "tools.json").read_text())["tools"][0]["parameters"]
    assert params["properties"]["n"]["description"] == "count"


def test_accepted_params_edit_never_changes_the_schema_property(tmp_path_factory):
    """Property (#372 review): under a policy without `schema`, any `params` edit that is accepted
    leaves `parameters` equal to the seed once descriptions are stripped, with str descriptions."""
    hypothesis = pytest.importorskip("hypothesis")
    st = hypothesis.strategies
    leaf = st.one_of(st.text(max_size=3), st.integers(), st.none())
    spec = st.dictionaries(st.sampled_from(["description", "type", "default", "enum"]), leaf, max_size=3)
    value = st.one_of(
        st.dictionaries(st.sampled_from(["properties", "type", "required"]),
                        st.dictionaries(st.sampled_from(["n", "m", "z"]), spec, max_size=3), max_size=2),
        leaf)

    def strip(params):
        out = json.loads(json.dumps(params))
        for f in out.get("properties", {}).values():
            f.pop("description", None)
        return out

    @hypothesis.settings(max_examples=300, deadline=None)
    @hypothesis.given(value)
    def check(v):
        d = tmp_path_factory.mktemp("p")
        seed = _one_tool(d)
        report = tool_surface.apply(d, {"allow": ["params"]}, [{"tool": "t", "kind": "params", "value": v}])
        after = json.loads((d / "tools.json").read_text())["tools"][0]["parameters"]
        if not report["refused"]:
            assert strip(after) == seed
            assert all(isinstance(f.get("description", ""), str) for f in after["properties"].values())
        else:
            assert after == seed
    check()


def test_validate_does_not_consult_the_policy():
    """`mcp-tool/SKILL.md`: "`validate()` will not catch either — it checks
    well-formedness only ... and reports `ok: true` on a schema-rewritten artifact"."""
    assert "load_policy" not in inspect.getsource(tool_surface.validate)


# ---- #369: what gepa's component list excludes ---------------------------

def test_optimizer_read_context_is_never_an_editable_component():
    """`gepa/SKILL.md` no longer claims round-robin can burn an iteration on
    `.claude/`/`CLAUDE.md`: #386 added the injected read-context to the exclusions,
    which is what makes that claim false. If it is removed again, restore the gap."""
    for name in ("CLAUDE.md", "AGENTS.md", "GEMINI.md", "REFLECTION.md", "FOCUS.md"):
        assert name in NON_CAPABILITY_FILES, f"{name} is an editable gepa component again"
    for name in (".claude", ".agents", "guidance", "trajectories", "prior_iterations"):
        assert name in NON_CAPABILITY_DIRS, f"{name}/ is an editable gepa component again"


# ---- #380: the gap skillopt's SKILL.md documents (#371) ------------------

def test_skillopt_minibatch_focus_is_still_empty_by_construction():
    """`skillopt/SKILL.md` § Known gaps: train mini-batch ids filter the parent's **val**
    rows, so the focus summary classifies ZERO tasks and the failure index is empty (#371).

    This test FAILS the day #371 is fixed — on purpose. The gap is documented in the
    skill, so the fix must delete that paragraph in the same change.

    Asserts the PROPERTY (nothing classified, no failure index), not the sentence: an
    earlier version pinned the literal "of 0 tasks" and #391 reworded the summary to
    "of 0 focused task(s) of N on val" while the gap stayed exactly as real. A tripwire
    that fires on rewording is a false alarm, which is worse than none.
    """
    from cap_evolve import harness
    from cap_evolve.loop import SplitResult

    val = SplitResult.from_dict({
        "split": "val", "reward": 0.5, "stderr": 0.0,
        "per_task": [{"task_id": "v1", "reward": 0.0, "feedback": "boom"},
                     {"task_id": "v2", "reward": 1.0, "feedback": ""}]})
    # train ids, against a val result — exactly what skillopt hands ctx.instructions().
    rendered = harness._focus_instructions(val, ["t1", "t2"], "mini-batch of 2 train tasks, L=4",
                                           algorithm="skillopt")
    summary = next(ln for ln in rendered.splitlines() if ln.startswith("Focus:"))
    assert "0 solid / 0 flaky / 0 failing" in summary, (
        "the mini-batch focus block classifies tasks now — #371 looks fixed, so remove the "
        f"'mini-batch never reaches the optimizer' gap from skillopt/SKILL.md. Got: {summary}")
    assert "boom" not in rendered, (
        "a val task's feedback reached a train-focused prompt — #371 looks fixed; update "
        "skillopt/SKILL.md")


# ---- #368: the reference pointer must not promise a missing rule ---------

def test_agent_optimize_reference_pointers_are_not_empty_promises():
    """`agent-optimize/SKILL.md` names the sign test as living in
    `references/stats.md`. #368 moved the section but dropped the rule."""
    # Both files are hard-wrapped, so any multi-word phrase can straddle a newline; and the
    # reference emphasises rules in caps, so compare case-insensitively.
    body = " ".join((SKILLS / "algorithms/agent-optimize/SKILL.md")
                    .read_text(encoding="utf-8").lower().split())
    lessons = " ".join((SKILLS / "algorithms/agent-optimize/references/stats.md")
                       .read_text(encoding="utf-8").lower().split())
    if "sign test" in body:
        assert "sign test" in lessons, \
            "SKILL.md points at stats.md for the sign test; it is not there"


# ---- #665 ws3: SKILL.md's rewritten loop must be mechanically followable -------

AO_SCRIPTS = SKILLS / "algorithms/agent-optimize/scripts"
AO_SKILL_MD = SKILLS / "algorithms/agent-optimize/SKILL.md"


def _load_script(name: str, modname: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(modname, AO_SCRIPTS / name)
    mod = importlib.util.module_from_spec(spec)
    if str(AO_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(AO_SCRIPTS))
    spec.loader.exec_module(mod)
    return mod


def test_plan_round_output_shape_matches_what_skill_md_tells_the_driver_to_read():
    """SKILL.md step 2 reads `plan_round.py`'s stdout for `slots[].{cluster_ids,affected_tasks,
    estimated_branches}` and `total_estimated_branches`, and feeds that number straight into
    `spend.py --n-siblings`. If `plan_round` ever renames or drops one of those keys, the step
    is no longer followable as written."""
    plan_round = _load_script("plan_round.py", "_ao_claims_plan_round")
    clusters = [
        {"signature": "timeout tool_a", "tasks": ["1", "2"], "score_lost": 1.2, "tag": "c1"},
        {"signature": "wrong_field tool_b", "tasks": ["3"], "score_lost": 0.3, "tag": "c2"},
    ]
    out = plan_round.plan_round(clusters, candidate_graph=None, afford=None)
    assert "slots" in out and "total_estimated_branches" in out, (
        "SKILL.md step 2 reads these two top-level keys; plan_round() no longer returns one")
    for slot in out["slots"]:
        for key in ("cluster_ids", "affected_tasks", "estimated_branches", "hypothesis_stub"):
            assert key in slot, f"SKILL.md step 2 reads slots[].{key}; a slot no longer has it"
    assert out["total_estimated_branches"] == sum(s["estimated_branches"] for s in out["slots"]), \
        "SKILL.md step 2 passes total_estimated_branches straight to spend.py --n-siblings"


def test_model_routing_roles_match_the_table_skill_md_prints():
    """the archived algorithm.md's "Model routing" section prints a table naming exactly these seven roles
    against `resolve_model`'s own `ROLES`. A role added or renamed in the module without
    updating the table makes the table describe a role `resolve_model` doesn't accept, or
    silently omits one it does."""
    from cap_evolve.model_routing import ROLES

    body = (SKILLS.parent / "docs/archive/agent-optimize-legacy/algorithm.md").read_text(encoding="utf-8")
    for role in ROLES:
        assert f"`{role}`" in body, (
            f"model_routing.ROLES includes {role!r}; SKILL.md's Model routing table doesn't "
            "name it")


def test_gate_check_pareto_mode_is_reachable_as_skill_md_describes():
    """SKILL.md's "Pareto acceptance" section calls `gate_check.py --mode pareto` with
    `--objectives`/`--metrics-candidate`/`--metrics-current`/`--metrics-stderr-candidate`/
    `--metrics-stderr-current`. All five flags, and the mode itself, must actually exist on
    the script's parser — a prose instruction naming a flag the CLI refuses is the exact
    "capability exists, behavior doesn't" gap this rewrite exists to close."""
    gate_check = _load_script("gate_check.py", "_ao_claims_gate_check")
    assert "pareto" in gate_check.GATE_MODES, \
        "SKILL.md tells the driver to pass --mode pareto; gate_check.py does not accept it"
    parser = gate_check.build_parser()
    flags = {opt for a in parser._actions for opt in getattr(a, "option_strings", [])}
    for flag in ("--objectives", "--metrics-candidate", "--metrics-current",
                 "--metrics-stderr-candidate", "--metrics-stderr-current"):
        assert flag in flags, f"SKILL.md's Pareto acceptance section names {flag}; gate_check.py lacks it"


def test_gate_check_pareto_wiring_actually_reaches_gate_decide(tmp_path, monkeypatch):
    """Not just a CLI flag: the pareto-mode values gate_check.py parses must reach
    `cap_evolve.gate.decide`'s `objectives`/`metrics_*` kwargs, or the flags SKILL.md
    documents would be accepted and silently ignored."""
    gate_check = _load_script("gate_check.py", "_ao_claims_gate_check_wiring")
    captured = {}

    def _fake_decide(current_val, candidate_val, **kwargs):
        captured.update(kwargs)
        from cap_evolve.gate import GateDecision
        return GateDecision(accept=True, reason="stub", delta=0.0)

    monkeypatch.setattr(gate_check, "decide", _fake_decide)

    class _Res:
        reward, stderr, coverage = 0.5, 0.0, 1.0
        per_task = [{"task_id": "1", "reward": 1.0}]

    monkeypatch.setattr(gate_check.harness, "split_result_from_rollouts",
                        lambda *a, **k: _Res())
    monkeypatch.setattr(gate_check.harness, "_paired_deltas", lambda *a, **k: [])
    monkeypatch.setattr(gate_check.harness, "movement",
                        lambda *a, **k: {"broke": [], "fixed": [], "unresolved": []})
    monkeypatch.setattr(gate_check, "regressions", lambda *a, **k: [])
    monkeypatch.setattr(gate_check, "_frozen_coverage", lambda *a, **k: 1.0)

    class _FakeRunDir:
        best_id = "seed"
        def read_splits(self):
            class _S:
                def ids(self, split):
                    return []
            return _S()
        def candidate_dir(self, tag):
            return tmp_path / tag
        def log_event(self, *a, **k):
            pass

    monkeypatch.setattr(gate_check.RunDir, "open", staticmethod(lambda p: _FakeRunDir()))

    rc = gate_check.main([
        "--run-dir", str(tmp_path), "--candidate", "cand_1", "--mode", "pareto",
        "--no-footprint",
        "--objectives", '[{"name": "reward", "direction": "maximize"}]',
        "--metrics-candidate", '{"cost": 1.0}', "--metrics-current", '{"cost": 2.0}',
        "--metrics-stderr-candidate", '{"cost": 0.1}', "--metrics-stderr-current", '{"cost": 0.1}',
    ])
    assert rc == 0
    assert captured.get("objectives") == [{"name": "reward", "direction": "maximize"}]
    assert captured.get("metrics_candidate") == {"cost": 1.0}
    assert captured.get("metrics_current") == {"cost": 2.0}
    assert captured.get("metrics_stderr_candidate") == {"cost": 0.1}
    assert captured.get("metrics_stderr_current") == {"cost": 0.1}


def test_evaluation_plan_stage_constants_are_stable():
    """The archived legacy docs name stages 0-5 by number; renumbering must be deliberate."""
    from cap_evolve import evaluation_plan as ep

    for value, name in enumerate(("STAGE_STATIC", "STAGE_TARGETED_SMALL", "STAGE_EXPANDED_CLUSTER",
                                  "STAGE_REGRESSION", "STAGE_BROAD_PARTIAL", "STAGE_FULL")):
        assert getattr(ep, name) == value


def test_merge_search_check_merge_compliance_is_the_function_skill_md_requires():
    """SKILL.md's "Stop & seal" section makes an unaddressed `merge_compliance_warning` a
    reportable violation, citing `measure.py`'s automatic `check_merge_compliance` call. Pin
    that the function still exists under that name and is still what `measure.py` calls."""
    merge_search = _load_script("merge_search.py", "_ao_claims_merge_search")
    assert hasattr(merge_search, "check_merge_compliance")
    measure_src = (AO_SCRIPTS / "measure.py").read_text(encoding="utf-8")
    assert "check_merge_compliance" in measure_src, (
        "SKILL.md says measure.py runs merge_search.check_merge_compliance at finalize time; "
        "measure.py no longer calls it")
