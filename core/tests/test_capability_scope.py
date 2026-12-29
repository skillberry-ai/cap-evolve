"""A spec's ``capabilities:`` bounds what the optimizer is told it may edit.

Proved here, zero-API:

* each capability declares the files it owns; a file only an UNSELECTED capability owns is
  out of scope, unclaimed files (reference sources, scratch) are not this module's business;
* the optimizer's capability brief — the one every algorithm and agent-optimize's host use —
  names the out-of-scope files as read-only BEFORE the turn;
* agent-optimize's editable-surface listing no longer offers them as "fair game";
* a candidate that edits one anyway is LOGGED and otherwise measured exactly as produced:
  nothing changes a candidate after its optimizer turn was paid for.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
HOST = REPO / "skills" / "algorithms" / "agent-optimize" / "scripts" / "host.py"
sys.path.insert(0, str(CORE))

from cap_evolve import capability_scope as cs


@pytest.fixture(autouse=True)
def _env():
    old = dict(os.environ)
    os.environ["CAPEVOLVE_CORE"] = str(CORE)
    os.environ["CAPEVOLVE_TOY_DATA"] = str(EXAMPLE)
    yield
    os.environ.clear()
    os.environ.update(old)


# --- the scope ---------------------------------------------------------------

def test_every_capability_declares_its_files():
    for cap in cs.known_capabilities():
        assert cs.default_owns(cap), f"{cap}/meta.yaml has no owns: list"


def test_prompt_only_run_puts_tools_out_of_scope():
    s = cs.resolve(["system-prompt"])
    assert s.active
    assert s.classify("tools/tools.py") == "out"
    assert s.classify("tools.json") == "out"
    assert s.classify("policy/policy.md") == "in"
    assert s.classify("prompt.txt") == "in"
    # unclaimed: protected_paths' job, not this one
    assert s.classify("reference/data_model.py") == "unclaimed"
    # harness scratch is never a capability file
    assert s.classify("CLAUDE.md") == "unclaimed"
    assert s.classify("guidance/tools/SKILL.md") == "unclaimed"


def test_tools_only_run_puts_the_policy_out_of_scope():
    s = cs.resolve(["tools"])
    assert s.classify("policy/policy.md") == "out"
    assert s.classify("tools/tools.py") == "in"


def test_nothing_to_enforce():
    assert not cs.resolve([]).active                              # no selection
    assert not cs.resolve(["skill-package"]).active               # the package is everything
    both = cs.resolve(["system-prompt", "tools"])
    assert both.classify("tools/x.py") == "in" and both.classify("policy/p.md") == "in"
    # an unselected skill-package's catch-all must not lock every file
    assert cs.resolve(["tools"]).classify("README.md") == "unclaimed"


def test_out_of_scope_lists_added_modified_deleted(tmp_path):
    p, c = tmp_path / "p", tmp_path / "c"
    for d in (p, c):
        (d / "tools").mkdir(parents=True)
        (d / "prompt.txt").write_text("x")
    (p / "tools" / "a.py").write_text("a")
    (p / "tools" / "gone.py").write_text("g")
    shutil.copy(p / "tools" / "gone.py", c / "tools" / "gone.py")
    (c / "tools" / "a.py").write_text("A")
    (c / "tools" / "new.py").write_text("n")
    (c / "tools" / "gone.py").unlink()
    (c / "prompt.txt").write_text("y")                            # in scope: not reported
    got = {h["path"]: h["change"] for h in cs.out_of_scope(cs.resolve(["system-prompt"]), p, c)}
    assert got == {"tools/a.py": "modified", "tools/new.py": "added", "tools/gone.py": "deleted"}


# --- lineage_violations: the winner's own bytes, not a replay of the event log ------------------

def _run_with_seed(tmp_path) -> "object":
    from cap_evolve import Budget, RunDir
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="t1", budget=Budget(max_iterations=5))
    seed = run_dir.candidate_dir("seed")
    seed.mkdir(parents=True)
    (seed / "prompt.txt").write_text("p")
    return run_dir


def test_lineage_violations_ignores_an_edit_the_winner_reverted(tmp_path):
    """#1041 reopen r1 finding 2 / r2 finding 2: an ancestor's out-of-scope edit that a LATER
    child reverted must not show up as a warning about the winner's (clean) bytes."""
    from cap_evolve import graph

    run_dir = _run_with_seed(tmp_path)
    a_dir = run_dir.candidate_dir("A")
    shutil.copytree(run_dir.candidate_dir("seed"), a_dir)
    (a_dir / "tools").mkdir()
    (a_dir / "tools" / "extra.py").write_text("# out of scope")
    run_dir.log_event("capability_scope_violation", candidate="A", capabilities=["system-prompt"],
                      files=[{"path": "tools/extra.py", "change": "added", "owners": ["tools"]}], n_files=1)
    graph.append_node(run_dir, node_id="A", parents=["seed"], status="accepted")
    # B (the winner) reverts A's out-of-scope edit: its bytes are byte-identical to the seed
    b_dir = run_dir.candidate_dir("B")
    shutil.copytree(run_dir.candidate_dir("seed"), b_dir)
    graph.append_node(run_dir, node_id="B", parents=["A"], status="accepted")

    assert cs.lineage_violations(run_dir, "B") == []


def test_lineage_violations_does_not_double_count_a_re_proposed_tag(tmp_path):
    """#1041 reopen r1 finding 2: two ``capability_scope_violation`` events logged for the SAME
    out-of-scope file (e.g. agent-optimize re-proposing one tag) must not double the count."""
    from cap_evolve import graph

    run_dir = _run_with_seed(tmp_path)
    winner_dir = run_dir.candidate_dir("W")
    shutil.copytree(run_dir.candidate_dir("seed"), winner_dir)
    (winner_dir / "tools").mkdir()
    (winner_dir / "tools" / "extra.py").write_text("# out of scope")
    for _ in range(2):  # the same tag re-proposed logs the same violation twice
        run_dir.log_event("capability_scope_violation", candidate="W", capabilities=["system-prompt"],
                          files=[{"path": "tools/extra.py", "change": "added", "owners": ["tools"]}], n_files=1)
    graph.append_node(run_dir, node_id="W", parents=["seed"], status="accepted")

    violations = cs.lineage_violations(run_dir, "W")
    assert len(violations) == 1 and violations[0]["n_files"] == 1


# --- what the optimizer is told ------------------------------------------------

def test_capability_brief_names_the_read_only_files(tmp_path):
    from cap_evolve import harness
    b = harness._capability_brief(["system-prompt"])
    assert "Read-only" in b and "`tools/*`" in b and "`policy/*`" not in b.split("Read-only")[1]
    # prompt + tools: mcp-tool's files are the same as tools', so they are NOT read-only
    assert "`tools/*`" not in harness._capability_brief(["system-prompt", "tools"])
    # with the parent candidate: the REAL files, and silence when none is read-only
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "tools.py").write_text("t")
    (tmp_path / "prompt.txt").write_text("p")
    b = harness._capability_brief(["system-prompt"], root=tmp_path)
    assert "`tools/tools.py`" in b and "harness.json" not in b
    # "do not create" needs the globs too: a new tools/x.py is not in the parent
    assert "any new file matching" in b and "`tools/*`" in b
    assert "overrides any guidance file" in b
    (tmp_path / "tools" / "tools.py").unlink()
    assert "Read-only" not in harness._capability_brief(["system-prompt"], root=tmp_path)


def test_capability_brief_names_protected_paths(tmp_path):
    """#1041 item 1: `protected_paths` (a hard lock, no owning capability) must be named in
    the brief too, not just capability_scope's read-only note."""
    from cap_evolve import harness
    # glob-only (no candidate root): names the pattern itself
    b = harness._capability_brief(["system-prompt"], protected_patterns=("reference/*",))
    assert "Hard-locked" in b and "`reference/*`" in b
    assert "Hard-locked" not in harness._capability_brief(["system-prompt"])
    # with a real candidate: the actual files, silent when none match
    (tmp_path / "reference").mkdir()
    (tmp_path / "reference" / "data_model.py").write_text("x")
    (tmp_path / "prompt.txt").write_text("p")
    b = harness._capability_brief(["system-prompt"], root=tmp_path, protected_patterns=("reference/*",))
    assert "`reference/data_model.py`" in b and "discards your WHOLE candidate" in b
    # a glob with no current match must still be named: the seal voids a candidate for ADDING a
    # file that matches it, which no current file could ever show (#1041 r1 finding 1 / r2 finding 1)
    b_nomatch = harness._capability_brief(["system-prompt"], root=tmp_path, protected_patterns=("nomatch/*",))
    assert "Hard-locked" in b_nomatch and "`nomatch/*`" in b_nomatch
    # also reachable with capabilities=[] (no selected capability, but protected_paths still set)
    b = harness._capability_brief([], root=tmp_path, protected_patterns=("reference/*",))
    assert "`reference/data_model.py`" in b
    assert harness._capability_brief([], root=tmp_path) == ""


def test_protected_brief_warns_about_a_glob_a_new_file_would_hit(tmp_path):
    """#1041 reopen, r1 finding 1 / r2 finding 1: the brief must not go silent just because no
    file matches a protected glob YET — the seal (integrity.verify) voids a candidate that ADDS
    one just as surely as one that edits an existing match."""
    from cap_evolve import harness, integrity

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "prompt.txt").write_text("p")
    patterns = integrity.DEFAULT_PATTERNS  # includes "tests/*", and seed has no tests/ dir

    b = harness._capability_brief(["system-prompt"], root=seed, protected_patterns=patterns)
    assert "Hard-locked" in b and "`tests/*`" in b

    # the seal really does void a NEW matching file, proving the brief's silence (pre-fix) was a lie
    manifest = integrity.snapshot(seed, patterns)
    (seed / "tests").mkdir()
    (seed / "tests" / "test_added.py").write_text("x")
    report = integrity.verify(manifest, seed)
    assert not report.ok and report.added == ["tests/test_added.py"]


def _host_editable(run: Path, project: Path, caps: list[str]) -> list[str]:
    """host._editable_files, in a subprocess: its scripts/ dir holds generic module names
    (policy.py, run.py, check.py) that would shadow other tests' imports in this process."""
    import subprocess
    code = ("import json, sys, importlib.util; from pathlib import Path\n"
            f"sys.path[:0] = [{str(HOST.parent)!r}, {str(CORE)!r}]\n"
            f"s = importlib.util.spec_from_file_location('h', {str(HOST)!r})\n"
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
            f"print(json.dumps(m._editable_files(Path({str(run)!r}), Path({str(project)!r}), "
            f"{{'capabilities': {caps!r}}})))\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_agent_optimize_surface_leaves_out_of_scope_files_out(tmp_path):
    seed = tmp_path / "run" / "candidates" / "seed"
    (seed / "policy").mkdir(parents=True)
    (seed / "tools").mkdir()
    (seed / "reference").mkdir()
    (seed / "policy" / "policy.md").write_text("p")
    (seed / "tools" / "tools.py").write_text("t")
    (seed / "reference" / "data_model.py").write_text("r")
    run = tmp_path / "run"
    files = _host_editable(run, tmp_path, ["system-prompt"])
    assert files == ["policy/policy.md", "reference/data_model.py"]
    assert "tools/tools.py" in _host_editable(run, tmp_path, ["system-prompt", "tools"])


# --- an out-of-scope edit is logged, never undone ------------------------------

def test_run_step_logs_and_does_not_touch_the_candidate(tmp_path):
    """A prompt-only spec and an optimizer that also rewrites a tools file."""
    from cap_evolve import Budget, RunDir, harness
    spec = importlib.util.spec_from_file_location("toy_calc_adapter", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    adapter = mod.Adapter()
    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    (seed / "tools").mkdir()
    (seed / "tools" / "tools.json").write_text('{"tools": []}\n')
    rd = RunDir.create(tmp_path / ".capevolve", ts="r", budget=Budget(max_iterations=3, stall=2))
    harness.ensure_splits(adapter, rd, seed=0)
    base = harness.baseline(adapter, seed, run_dir=rd)
    def opt(wd, instructions):
        p = wd / "prompt.txt"
        p.write_text(p.read_text() + "\n[CALC] Compute and output only the number.\n")
        (wd / "tools" / "tools.json").write_text('{"tools": [{"name": "OUT_OF_SCOPE"}]}\n')

    ctx = harness.OptimizerContext(capabilities=("system-prompt",))
    step = harness.run_step(adapter, run_dir=rd, parent_dir=seed, optimizer=opt,
                            instructions="fix", current_val=base, ctx=ctx)
    events = [json.loads(ln) for ln in (rd.root / "events.jsonl").read_text().splitlines() if ln.strip()]
    viol = [e for e in events if e.get("kind") == "capability_scope_violation"]
    assert len(viol) == 1 and viol[0]["files"][0]["path"] == "tools/tools.json"
    assert viol[0]["files"][0]["owners"] == ["mcp-tool", "tools"]
    # measured as produced: the out-of-scope bytes are still in the scored candidate
    assert step.get("accepted") is True
    assert "OUT_OF_SCOPE" in (rd.candidate_dir(rd.best_id) / "tools" / "tools.json").read_text()


def test_in_scope_edit_logs_nothing(tmp_path):
    from cap_evolve import Budget, RunDir, harness
    spec = importlib.util.spec_from_file_location("toy_calc_adapter2", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    adapter = mod.Adapter()
    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    rd = RunDir.create(tmp_path / ".capevolve", ts="r", budget=Budget(max_iterations=3, stall=2))
    harness.ensure_splits(adapter, rd, seed=0)
    base = harness.baseline(adapter, seed, run_dir=rd)

    def opt(wd, instructions):
        p = wd / "prompt.txt"
        p.write_text(p.read_text() + "\n[CALC] Compute and output only the number.\n")

    harness.run_step(adapter, run_dir=rd, parent_dir=seed, optimizer=opt, instructions="fix",
                     current_val=base, ctx=harness.OptimizerContext(capabilities=("system-prompt",)))
    assert "capability_scope_violation" not in (rd.root / "events.jsonl").read_text()


def test_a_string_capabilities_value_is_read_as_names_not_characters():
    s = cs.resolve("system-prompt")
    assert s.selected == ("system-prompt",) and s.classify("tools/x.py") == "out"
    assert cs.resolve("system-prompt, tools").classify("tools/x.py") == "in"


def test_capabilities_root_follows_capevolve_skills_dir(tmp_path, monkeypatch):
    """An installed tree keeps skills/ away from core: CAPEVOLVE_SKILLS_DIR is where they are."""
    alt = tmp_path / "skills" / "capabilities"
    for cap in ("system-prompt", "tools"):
        (alt / cap).mkdir(parents=True)
        shutil.copy(REPO / "skills" / "capabilities" / cap / "meta.yaml", alt / cap / "meta.yaml")
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(tmp_path / "skills"))
    assert cs.capabilities_root() == alt
    assert cs.known_capabilities() == ["system-prompt", "tools"]
    assert cs.resolve(["system-prompt"]).classify("tools/x.py") == "out"


def test_a_flat_install_finds_its_capabilities(tmp_path, monkeypatch):
    """install.sh puts every skill side by side (<root>/<skill>); only capabilities count."""
    for cap in ("system-prompt", "tools"):
        (tmp_path / cap).mkdir()
        shutil.copy(REPO / "skills" / "capabilities" / cap / "meta.yaml", tmp_path / cap / "meta.yaml")
    (tmp_path / "gepa").mkdir()
    shutil.copy(REPO / "skills" / "algorithms" / "gepa" / "meta.yaml", tmp_path / "gepa" / "meta.yaml")
    monkeypatch.setenv("CAPEVOLVE_SKILLS_DIR", str(tmp_path))
    assert cs.capabilities_root() == tmp_path
    assert cs.known_capabilities() == ["system-prompt", "tools"]
    assert cs.resolve(["system-prompt"]).classify("tools/x.py") == "out"


def test_an_unchanged_symlink_is_not_a_change(tmp_path):
    p, c = tmp_path / "p", tmp_path / "c"
    for d in (p, c):
        (d / "tools").mkdir(parents=True)
        (d / "data").mkdir()
        (d / "tools" / "lib").symlink_to(d / "data", target_is_directory=True)
    # the links point at different absolute targets: that IS a change
    assert cs.changed_files(p, c) == {"tools/lib": "modified"}
    (c / "tools" / "lib").unlink()
    (c / "tools" / "lib").symlink_to(p / "data", target_is_directory=True)
    assert cs.changed_files(p, c) == {}


def test_the_brief_lists_the_parent_it_is_given(tmp_path):
    """gepa forks a frontier member, not the best: the read-only list comes from that parent."""
    from cap_evolve import harness
    parent = tmp_path / "parent"
    (parent / "tools").mkdir(parents=True)
    (parent / "tools" / "only_in_parent.py").write_text("x")
    (parent / "prompt.txt").write_text("p")
    ctx = harness.OptimizerContext(capabilities=("system-prompt",))
    from cap_evolve.loop import SplitResult
    text = ctx.instructions(SplitResult(split="val", reward=0.0, stderr=0.0, per_task=[]), None,
                            "all", algorithm="gepa", parent_dir=parent)
    assert "`tools/only_in_parent.py`" in text


def test_gepa_logs_an_out_of_scope_change_and_measures_the_child(tmp_path):
    from cap_evolve import Budget, RunDir, gepa, harness
    spec = importlib.util.spec_from_file_location("toy_calc_adapter3", EXAMPLE / "adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    adapter = mod.Adapter()
    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    (seed / "tools").mkdir()
    (seed / "tools" / "tools.json").write_text('{"tools": []}\n')
    rd = RunDir.create(tmp_path / ".capevolve", ts="g", budget=Budget(max_iterations=2,
                                                                     max_metric_calls=400))
    harness.ensure_splits(adapter, rd, seed=0)
    base = harness.baseline(adapter, seed, run_dir=rd)

    def opt(wd, instructions):
        p = wd / "prompt.txt"
        p.write_text(p.read_text() + "\n[CALC] Compute and output only the number.\n")
        (wd / "tools" / "tools.json").write_text('{"tools": [{"name": "OUT_OF_SCOPE"}]}\n')

    gepa.gepa_loop(adapter, run_dir=rd, optimizer=opt, seed_val=base, max_metric_calls=300,
                   max_iterations=1, minibatch_size=3, max_merges=0, seed=0,
                   gate_kwargs={"mode": "significant", "k_se": 1.0},
                   ctx=harness.OptimizerContext(capabilities=("system-prompt",)))
    text = (rd.root / "events.jsonl").read_text()
    events = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    viol = [e for e in events if e.get("kind") == "capability_scope_violation"]
    assert len(viol) == 1 and viol[0]["files"][0]["path"] == "tools/tools.json"
    assert "tamper_detected" not in text and "step_indecisive" not in text


def test_prompt_md_is_the_system_prompt():
    """swe_bench/template keeps its system prompt in prompt.md."""
    assert cs.resolve(["tools"]).classify("prompt.md") == "out"
    assert cs.resolve(["system-prompt"]).classify("prompt.md") == "in"


def test_hc2_tells_and_logs_an_out_of_scope_edit(tmp_path):
    """hill-climb with hc2: true proposes through hc2._propose_round, not run_step: it must log too."""
    sys.path.insert(0, str(Path(__file__).parent))
    import test_hc2 as T
    from cap_evolve import Budget, RunDir, harness, hc2
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(max_iterations=5))
    seed = tmp_path / "seed"
    (seed / "tools").mkdir(parents=True)
    (seed / "prompt.txt").write_text("base rule one\n")
    (seed / "tools" / "helpers.py").write_text("def f():\n    return 1\n")
    rd.snapshot("seed", seed)
    rd.set_best("seed")
    for t in T.F_IDS:
        T._write(rd, "feedback", t, "seed", 0, 0.0, T.FEEDBACK[t])
    seen = []

    def opt(workdir, instructions):
        seen.append(instructions)
        n = Path(workdir).name
        (Path(workdir) / "tools" / "helpers.py").write_text(f"def f():\n    return 2  # {n}\n")
        (Path(workdir) / "prompt.txt").write_text(f"edit {n} " + "x" * len(n) + "\n")
        return {"cost_usd": 0.0, "tokens": 1}

    ev = T.FakeEvaluator()
    ev.run_dir = rd
    hc2.hc2_loop(None, run_dir=rd, optimizer=opt, evaluator=ev,
                 params=hc2.HC2Params(k=2, per_cluster=2),
                 ctx=harness.OptimizerContext(capabilities=("system-prompt",)), max_iterations=1, workers=2)
    assert any("Read-only" in s and "tools/helpers.py" in s for s in seen)
    events = [json.loads(ln) for ln in (rd.root / "events.jsonl").read_text().splitlines()]
    viol = [e for e in events if e["kind"] == "capability_scope_violation"]
    assert viol and viol[0]["files"][0]["path"] == "tools/helpers.py"


@pytest.mark.parametrize("refusal", ["hypothesis", "pregate"])
def test_act_propose_logs_out_of_scope_once_after_a_refusal(tmp_path, capsys, monkeypatch, refusal):
    """agent-optimize: a refused propose makes the agent re-run it; the violation is logged once."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_digest_and_act_verbs import SWITCHES, Sh, _act, _args
    from test_round_requires_screen_ladder import _staged_run_dir
    for k in SWITCHES:  # what that module's autouse _env fixture does
        monkeypatch.delenv(f"CAPEVOLVE_{k}", raising=False)
    monkeypatch.setenv("CAPEVOLVE_OPTIMIZER_COST", "off")
    monkeypatch.delenv("CAPEVOLVE_HOST_METER", raising=False)
    rd, project, work = _staged_run_dir(tmp_path, extra="capabilities: [system-prompt]\n")
    cur = rd.candidate_dir("cur")
    (cur / "tools").mkdir(exist_ok=True)
    (cur / "tools" / "helpers.py").write_text("x = 1\n")
    shutil.rmtree(work / "cand_1")
    shutil.copytree(cur, work / "cand_1")
    (work / "cand_1" / "tools" / "helpers.py").write_text("x = 2\n")
    (work / "cand_1" / "prompt.txt").write_text("changed\n")
    good = Sh(**{"pregate.py": (0, json.dumps({"ok": True}), "")})
    if refusal == "hypothesis":   # failure clustering on and no hypothesis: refused
        monkeypatch.setenv("CAPEVOLVE_FAILURE_CLUSTERING", "1")
        first = good
    else:                         # pregate fails
        monkeypatch.setenv("CAPEVOLVE_FAILURE_CLUSTERING", "0")
        first = Sh(**{"pregate.py": (1, json.dumps({"ok": False, "failure": "x"}), "")})
    rc, _ = _act(monkeypatch, capsys, ["propose", "cand_1", "--parent", "cur", *_args(rd, project)], first)
    assert rc == 2
    monkeypatch.setenv("CAPEVOLVE_FAILURE_CLUSTERING", "0")          # the agent re-runs propose
    rc, out = _act(monkeypatch, capsys, ["propose", "cand_1", "--parent", "cur", *_args(rd, project)], good)
    assert rc == 0, out
    assert (out.get("result") or out).get("capability_scope_violation") == ["tools/helpers.py"]
    ev = [ln for ln in (rd.root / "events.jsonl").read_text().splitlines() if '"capability_scope_violation"' in ln]
    assert len(ev) == 1
