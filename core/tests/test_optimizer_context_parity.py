"""EVERY algorithm receives the SAME optimizer context — the guard for issue #109.

`docs/ARCHITECTURE.md` ("What the optimizer receives each iteration") describes a
property of the harness, not of hill-climb. Before this test, hill-climb was the only
algorithm that got the full context: gepa never injected any of it and skillopt called
the prompt renderer bare (no capability brief, no template, no bench repo — and a
PARALLEL_NOTE that actively told a parallel-capable optimizer it was sequential).

So the assertions below are parametrized over each of the three algorithms that thread the
context (``hill-climb``, ``gepa``, ``skillopt``), driving one real iteration of each with
the mock (zero-API) optimizer on toy_calc and checking the assembled optimizer working dir
+ rendered prompt piece by piece. Each failure names the algorithm and the missing piece.

SCOPE: ``ALGORITHMS`` below is DISCOVERED from ``skills/algorithms/*/`` — the same registry
``cli._resolve_algorithm``/``skill_run`` resolves against — minus an explicit, reasoned
exemption list (``EXEMPT_FROM_CONTEXT_PARITY``). ``agent-optimize`` and ``evograph`` drive
their own loops rather than ``hill_climb_loop``/``gepa_loop``/``skillopt_loop`` and are
exempted there, by name, with a reason each. A new algorithm directory therefore either
threads the context (lands in ``cli.OPTIMIZER_CONTEXT_ALGORITHMS`` and passes the parity
assertions below) or is added to the exemption list with a reason — it cannot silently run
blind while this file stays green, because ``test_context_algorithms_match_discovery`` below
asserts the three sets (discovered, context-threading, exempt) partition exactly.
"""

import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
EXAMPLE = REPO / "benchmarks" / "toy" / "examples" / "calc"
MOCK_RUN = REPO / "skills" / "optimizers" / "run-optimizer" / "scripts" / "run.py"
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(EXAMPLE))

#: Every algorithm the CLI can resolve — the same registry ``cli._resolve_algorithm`` /
#: ``skill_run`` uses. Discovered, not enumerated: adding a directory here changes what
#: this guard checks without anyone editing this file.
DISCOVERED_ALGORITHMS = tuple(sorted(
    p.name for p in (REPO / "skills" / "algorithms").iterdir() if p.is_dir()))

#: Algorithms exempted from the optimizer-context guarantee, each with a reason. They
#: drive their own loop rather than ``hill_climb_loop``/``gepa_loop``/``skillopt_loop``,
#: so ``OptimizerContext`` injection doesn't apply — this is a deliberate, visible carve-out
#: a reviewer can challenge, not a silent skip. Anything NOT here and NOT in
#: ``cli.OPTIMIZER_CONTEXT_ALGORITHMS`` fails ``test_context_algorithms_match_discovery``.
EXEMPT_FROM_CONTEXT_PARITY = {
    "agent-optimize": "drives its own agent-mode conversational loop; assembles its own "
                       "read-context rather than going through hill_climb_loop/gepa_loop/"
                       "skillopt_loop",
    "evograph": "drives its own evolutionary-graph loop outside hill_climb_loop/gepa_loop/"
                "skillopt_loop",
}

#: The algorithms that take a ``harness.OptimizerContext`` — every discovered algorithm
#: minus the explicit exemptions above.
ALGORITHMS = tuple(a for a in DISCOVERED_ALGORITHMS if a not in EXEMPT_FROM_CONTEXT_PARITY)


def test_context_algorithms_match_discovery():
    """The three-way split (threads context / exempt / neither) must be exhaustive.

    ``cli.OPTIMIZER_CONTEXT_ALGORITHMS`` is the single source of truth for which
    algorithms get the full read-context — this asserts ``ALGORITHMS`` (derived from the
    skills/algorithms/ registry minus EXEMPT_FROM_CONTEXT_PARITY) matches it exactly, and
    that every discovered algorithm lands in exactly one of the two buckets. A new
    algorithm directory that is in neither bucket fails here by name.
    """
    from cap_evolve import cli

    assert set(ALGORITHMS) == cli.OPTIMIZER_CONTEXT_ALGORITHMS, (
        set(ALGORITHMS) ^ cli.OPTIMIZER_CONTEXT_ALGORITHMS)
    assert set(DISCOVERED_ALGORITHMS) == set(ALGORITHMS) | set(EXEMPT_FROM_CONTEXT_PARITY)
# A parallel-capable optimizer row: exercises the features reference, the native skills
# dir and the {{PARALLEL_NOTE}} that skillopt used to get wrong.
OPTIMIZER_NAME = "claude-code"
CAPABILITY = "system-prompt"
SOURCE_FILE = "adapter.py"          # a real file under the toy project dir
BENCH_REPO = "/tmp/some-bench-repo"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CAPEVOLVE_CORE", str(CORE))
    monkeypatch.setenv("CAPEVOLVE_TOY_DATA", str(EXAMPLE))
    monkeypatch.setenv("CAPEVOLVE_MOCK_SCRIPT", str(EXAMPLE / "mock_script.json"))


def _toy_adapter():
    import importlib.util
    spec = importlib.util.spec_from_file_location("toy_calc_adapter_parity", EXAMPLE / "adapter.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.Adapter()


def _run_one_iteration(algorithm: str, tmp_path: Path):
    """Run ONE iteration of ``algorithm`` with the shared context.

    Returns ``(run_dir, workdir)`` — the run and that iteration's optimizer working dir.
    """
    from cap_evolve import Budget, RunDir, gepa, harness, skillopt

    adapter = _toy_adapter()
    seed = tmp_path / "seed"
    shutil.copytree(EXAMPLE / "capability", seed)
    run_dir = RunDir.create(tmp_path / ".capevolve", ts="parity",
                            budget=Budget(max_iterations=1, stall=3))
    harness.ensure_splits(adapter, run_dir, seed=0)
    base = harness.baseline(adapter, seed, run_dir=run_dir)

    optimizer = harness.optimizer_from_command(
        ["python3", str(MOCK_RUN), "--name", "mock", "--workdir", "{workdir}",
         "--prompt", "{prompt}"])
    ctx = harness.OptimizerContext(
        capabilities=(CAPABILITY,), optimizer_name=OPTIMIZER_NAME,
        capability_sources=(SOURCE_FILE,), project_dir=EXAMPLE, bench_repo=BENCH_REPO)
    common = dict(run_dir=run_dir, optimizer=optimizer, ctx=ctx,
                  gate_kwargs={"mode": "significant", "k_se": 1.0})

    if algorithm == "hill-climb":
        harness.hill_climb_loop(adapter, current_val=base, focus="all", max_iterations=1,
                                algorithm="hill-climb", **common)
    elif algorithm == "gepa":
        gepa.gepa_loop(adapter, seed_val=base, max_iterations=1, minibatch_size=2, **common)
    elif algorithm == "skillopt":
        skillopt.skillopt_loop(adapter, current_val=base, epochs=1, batch_size=2,
                               slow_update=False, algorithm="skillopt", **common)
    else:  # pragma: no cover - guard for a future algorithm added to ALGORITHMS
        raise AssertionError(f"no driver for {algorithm}")

    workdirs = sorted(p for p in (run_dir.root / "work").iterdir() if p.is_dir())
    assert workdirs, f"{algorithm} produced no iteration workdir"
    return run_dir, workdirs[0]


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_every_algorithm_gets_the_same_optimizer_context(algorithm, tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    _run_dir, workdir = _run_one_iteration(algorithm, tmp_path)

    # 1) the parent step's verbatim trajectories
    assert (workdir / "trajectories").is_dir(), f"{algorithm}: no ./trajectories/"
    assert any((workdir / "trajectories").iterdir()), f"{algorithm}: empty ./trajectories/"

    # 2) the selected capability skill — as guidance AND placed natively for the agent
    assert (workdir / "guidance" / CAPABILITY / "SKILL.md").exists(), \
        f"{algorithm}: no ./guidance/{CAPABILITY}/"
    assert (workdir / ".claude" / "skills" / CAPABILITY / "SKILL.md").exists(), \
        f"{algorithm}: capability skill not placed natively"

    # 3) the diagnose method (failure clustering)
    assert (workdir / "guidance" / "diagnose" / "SKILL.md").exists(), \
        f"{algorithm}: no ./guidance/diagnose/"

    # 4) supporting sources / data model
    assert (workdir / "guidance" / "sources" / SOURCE_FILE).exists(), \
        f"{algorithm}: no ./guidance/sources/{SOURCE_FILE}"

    # 5) the resolved optimizer's own features reference
    assert (workdir / "guidance" / "optimizer" / f"{OPTIMIZER_NAME}.md").exists(), \
        f"{algorithm}: no ./guidance/optimizer/{OPTIMIZER_NAME}.md"

    # 6) per-task IMPACT of prior candidates + the protect-set
    for name in ("LEDGER.md", "JOURNAL.md", "RUNMAP.md"):
        assert (workdir / name).exists(), f"{algorithm}: no ./{name}"

    # 7) the prompt itself: rendered from the shared template, with the capability brief,
    # the bench-repo pointer and a PARALLEL note that matches the real optimizer.
    instr = (workdir / "INSTRUCTIONS.md").read_text(encoding="utf-8")
    assert "{{" not in instr, f"{algorithm}: unrendered placeholder in the prompt"
    assert BENCH_REPO in instr, f"{algorithm}: bench repo not surfaced"
    assert CAPABILITY in instr, f"{algorithm}: no capability brief"
    assert "fan out" in instr.lower(), \
        f"{algorithm}: parallel-capable optimizer not told it can fan out"


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_injected_context_never_lands_in_a_candidate(algorithm, tmp_path):
    """Snapshotted candidates carry the capability, never the read-context we injected.

    What actually secures this is the ``ignore=`` on each algorithm's ``snapshot()`` call
    (``harness._SNAPSHOT_IGNORE``); the ignore-lists in ``types`` are defence-in-depth for
    the hash/component/diff paths. Asserted per algorithm because gepa snapshots from its
    own loop rather than through ``run_step``, so it needs the exclusion separately.
    """
    if shutil.which("git") is None:
        pytest.skip("git not available")
    run_dir, _workdir = _run_one_iteration(algorithm, tmp_path)

    cand_root = run_dir.root / "candidates"
    cands = [p for p in cand_root.iterdir() if p.is_dir()] if cand_root.is_dir() else []
    assert cands, f"{algorithm}: no candidate was snapshotted"
    for cand in cands:
        for injected in ("trajectories", "guidance", ".claude"):
            assert not (cand / injected).exists(), \
                f"{algorithm}: injected {injected}/ leaked into candidate {cand.name}"


def test_ignore_lists_cover_everything_injection_writes():
    """Every path ``OptimizerContext.inject()`` creates is declared non-capability, so it
    perturbs neither the eval-cache hash, the component list, nor a capability diff."""
    from cap_evolve.types import NON_CAPABILITY_DIRS, NON_CAPABILITY_FILES

    for d in ("trajectories", "guidance", "prior_iterations",
              ".claude", ".agents", ".gemini", ".opencode", ".bob", ".cursor"):
        assert d in NON_CAPABILITY_DIRS, d
    for f in ("LEDGER.md", "JOURNAL.md", "RUNMAP.md", "INSTRUCTIONS.md",
              "CLAUDE.md", "AGENTS.md", "GEMINI.md"):
        assert f in NON_CAPABILITY_FILES, f
