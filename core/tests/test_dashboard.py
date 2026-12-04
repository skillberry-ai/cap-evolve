"""Wave-4 observability: the reducer folds events → a well-formed candidate graph
+ run-summary, the HTML renderer is self-contained and parseable, secrets are
redacted before they reach the artifact, and optional panels degrade silently.
"""

import html.parser
import json
import re
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))


def _mk_run(tmp: Path, *, events, baseline=None, final=None):
    """Build a minimal run dir with a state.json + events.jsonl (+ optional
    baseline/final) without running an optimizer."""
    from cap_evolve import Budget, RunDir
    rd = RunDir.create(tmp, ts="t", budget=Budget())
    rd.events_path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    if baseline is not None:
        (rd.root / "baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    if final is not None:
        (rd.root / "final.json").write_text(json.dumps(final), encoding="utf-8")
    return rd


def _parse_html(text: str):
    class _P(html.parser.HTMLParser):
        def error(self, message):  # py<3.10 compat: surface malformed markup
            raise AssertionError(message)
    _P().feed(text)


_BASE_EVENTS = [
    {"kind": "splits", "train": 4, "val": 2, "test": 2, "seed": 0},
    {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.25,
     "stderr": 0.0, "cost_usd": 0.0, "tokens": 0, "seconds": 0.0},
    {"kind": "baseline", "val": 0.25, "stderr": 0.0},
    {"kind": "step", "candidate": "cand_0001", "accept": True, "reason": "up",
     "val": 0.75, "parent": "seed", "parent_val": 0.25,
     "optimizer_seconds": 1.2, "runner_seconds": 0.5, "cost_usd": 0.01, "tokens": 500},
    {"kind": "gate_warning", "mode": "paired", "reason": "SE collapsed to 0", "context": "se=0"},
    {"kind": "step", "candidate": "cand_0002", "accept": False, "reason": "down",
     "val": 0.6, "parent": "cand_0001", "parent_val": 0.75,
     "optimizer_seconds": 1.0, "runner_seconds": 0.4, "cost_usd": 0.008, "tokens": 400},
]

_BASELINE = {"val": {"reward": 0.25, "per_task": [
    {"task_id": "t1", "reward": 0.0, "feedback": "wrong"},
    {"task_id": "t2", "reward": 0.5, "feedback": ""}]}, "best_id": "seed"}


# ---- reducer: well-formed graph ------------------------------------------

def test_reduce_run_builds_well_formed_graph():
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE,
                     final={"test": {"reward": 0.8, "stderr": 0.05, "pass_k": {"1": 0.8}},
                            "best_id": "cand_0001"})
        r = dashboard.reduce_run(rd)
        g, s = r["graph"], r["summary"]

        # graph shape
        assert set(g.keys()) == {"nodes", "root", "best_id"}
        nodes = {n["id"]: n for n in g["nodes"]}
        assert set(nodes) == {"seed", "cand_0001", "cand_0002"}
        # every node carries the required fields
        for n in g["nodes"]:
            for k in ("id", "parent", "children", "status", "val", "per_task",
                      "cost_usd", "tokens", "seconds", "optimizer_seconds",
                      "runner_seconds", "iteration", "reason", "best_so_far"):
                assert k in n, f"node {n['id']} missing {k}"
            assert n["status"] in ("seed", "accepted", "rejected", "indecisive", "failed")

        # parent → child edges are wired both ways
        assert nodes["seed"]["children"] == ["cand_0001"]
        assert nodes["cand_0001"]["parent"] == "seed"
        assert nodes["cand_0002"]["parent"] == "cand_0001"
        assert nodes["seed"]["status"] == "seed"
        assert nodes["cand_0001"]["status"] == "accepted"
        assert nodes["cand_0002"]["status"] == "rejected"

        # running-best is monotonic non-decreasing
        bests = [n["best_so_far"] for n in sorted(g["nodes"], key=lambda x: x["iteration"])]
        assert bests == sorted(bests)

        # summary KPIs
        assert s["baseline_val"] == 0.25
        assert s["best_val"] == 0.75
        assert s["best_id"] == "cand_0001"
        assert s["counts"] == {"accepted": 1, "rejected": 1, "indecisive": 0, "failed": 0,
                                   "seed": 1, "total": 3}
        assert s["test_reward"] == 0.8
        assert s["delta_pct"] == 200.0  # (0.75-0.25)/0.25*100
        assert s["frontier"] >= 1
        assert len(s["gate_warnings"]) == 1
        # optimizer vs runner split is preserved
        assert s["optimizer_seconds"] == 2.2
        assert s["runner_seconds"] == 0.9
        assert s["tokens"] == 900


def test_failed_candidate_status():
    """A step with no val and no rollouts is classified 'failed', not 'rejected'."""
    from cap_evolve import dashboard
    evs = _BASE_EVENTS[:3] + [
        {"kind": "optimizer_error", "candidate": "cand_0001", "error": "boom"},
        {"kind": "step", "candidate": "cand_0001", "accept": False, "reason": "opt error",
         "val": None, "parent": "seed"},
    ]
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=evs, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        node = {n["id"]: n for n in r["graph"]["nodes"]}["cand_0001"]
        assert node["status"] == "failed"
        # the optimizer_error became a diagnosis annotation
        assert any(diag["kind"] == "optimizer_error" for diag in r["summary"]["diagnoses"])


# ---- redaction ------------------------------------------------------------

def test_redact_scrubs_secrets():
    from cap_evolve.dashboard import redact
    obj = {
        "RITS_API_KEY": "rits-abcdef1234567890",
        "nested": {"BOBSHELL_API_KEY": "sk-verysecretkey0123456789", "ok": "fine"},
        "WATSONX_APIKEY": "zzzzzzzz",
        "note": "authorization: Bearer abcdef1234567890token",
        "hexblob": "deadbeef" * 8,
        "list": [{"openai_api_key": "sk-aaaaaaaaaaaaaaaaaa"}],
        "plain": "hello world",
        "reward": 0.5,
    }
    r = redact(obj)
    assert r["RITS_API_KEY"] == "«redacted»"
    assert r["nested"]["BOBSHELL_API_KEY"] == "«redacted»"
    assert r["nested"]["ok"] == "fine"
    assert r["WATSONX_APIKEY"] == "«redacted»"
    assert "«redacted»" in r["note"]          # bearer token masked in-string
    assert r["hexblob"] == "«redacted»"        # long hex blob masked
    assert r["list"][0]["openai_api_key"] == "«redacted»"
    assert r["plain"] == "hello world"                   # innocent values untouched
    assert r["reward"] == 0.5


def test_reducer_output_is_redacted():
    """A secret leaking into an event field must not survive into the reduced run."""
    from cap_evolve import dashboard
    evs = _BASE_EVENTS + [
        {"kind": "optimizer_error", "candidate": "cand_0002",
         "error": "auth failed RITS_API_KEY=rits-supersecret0123456789 retrying"},
    ]
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=evs, baseline=_BASELINE)
        blob = json.dumps(dashboard.reduce_run(rd))
        assert "supersecret" not in blob


# ---- HTML rendering: self-contained + parseable ---------------------------

def test_render_html_self_contained_and_parseable():
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE,
                     final={"test": {"reward": 0.8}, "best_id": "cand_0001"})
        out = dashboard.write_dashboard(rd)
        text = out.read_text(encoding="utf-8")
        # parses as HTML
        _parse_html(text)
        # no external network resource (the only allowed http is the SVG XML namespace)
        for marker in ('src="http', 'href="http', "<link", "cdn.", "fetch("):
            assert marker not in text, f"dashboard pulls an external resource: {marker}"
        # The panel set the self-contained artifact must always carry. "Annotations &
        # diagnoses" was folded into the Activity log, which shows the same optimizer
        # stderr / diagnosis text with a timestamp, phase and candidate attached.
        for panel in ("Summary", "Run status", "Score over iterations",
                      "Per-task pass/fail", "Lineage", "Candidates",
                      "Cost ledger", "Gate decisions", "Activity log"):
            assert panel in text, f"missing panel: {panel}"


def test_render_html_shows_per_iteration_latency():
    """``summary.per_iteration`` (optimizer vs runner seconds per step) is COMPUTED
    by the reducer regardless of rendering — this asserts the HTML artifact actually
    renders it as a visible panel, not just carries it in the embedded JSON payload."""
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE,
                     final={"test": {"reward": 0.8}, "best_id": "cand_0001"})
        r = dashboard.reduce_run(rd)
        assert [n["optimizer_seconds"] for n in r["summary"]["per_iteration"]] == [1.2, 1.0]
        text = dashboard.render_html(r, rd)
        _parse_html(text)
        assert "Per-iteration timing" in text
        assert "S.per_iteration" in text


# ---- #589: eval_progress heartbeat surfaces in the live status reason ----------

def test_eval_progress_enriches_running_status_reason(tmp_path):
    """While a split is mid-flight (an open ``eval_start``), the status reason must
    show the latest ``eval_progress`` heartbeat's real numbers instead of just
    'still going' — the whole point of #589's heartbeat existing at all."""
    import time
    from cap_evolve import dashboard
    now = time.time()
    evs = [
        {"kind": "splits", "train": 4, "val": 300, "test": 2, "seed": 0, "t": now - 100},
        {"kind": "eval_start", "split": "val", "tag": "seed", "n_tasks": 300,
         "n_trials": 1, "workers": 8, "rollouts": 300, "t": now - 90},
        {"kind": "eval_progress", "split": "val", "tag": "seed",
         "completed": 142, "total": 300, "t": now - 30},
    ]
    rd = _mk_run(tmp_path, events=evs)
    r = dashboard.reduce_run(rd)
    assert r["summary"]["status"] == "running"
    assert "142/300 rollouts done" in r["summary"]["status_reason"]


def test_eval_busy_omits_progress_when_none_seen_yet():
    """No ``eval_progress`` heartbeat has landed yet — the message must not
    fabricate one."""
    from cap_evolve.dashboard import _eval_busy
    ev = {"split": "val", "tag": "seed", "rollouts": 300}
    assert "rollouts done" not in _eval_busy(ev, None)
    assert "scoring the seed on the val split (300 rollouts)" == _eval_busy(ev, None)


# ---- #676: live in-flight rollout-progress status instead of stale milestone ---

def test_rollout_files_on_disk_override_stale_milestone_status_reason(tmp_path):
    """A candidate's eval is genuinely in flight -- rollout files are landing on disk
    every few minutes -- but no ``eval_progress`` heartbeat was ever logged (the
    serial/pool path can be slow to fire one, or an older run predates #589). The
    dashboard must still report the real completed/total count and freshness by
    polling the rollout files directly, not the stale ``eval_start`` timestamp
    (#676)."""
    import os
    import time
    from cap_evolve import dashboard
    now = time.time()
    evs = [
        {"kind": "splits", "train": 4, "val": 10, "test": 2, "seed": 0, "t": now - 9000},
        {"kind": "eval_start", "split": "val", "tag": "cand_3", "n_tasks": 10,
         "n_trials": 1, "workers": 1, "rollouts": 10, "t": now - 8554},
    ]
    rd = _mk_run(tmp_path, events=evs)
    vdir = rd.rollouts / "val"
    vdir.mkdir(parents=True, exist_ok=True)
    # Only 4 of the 10 expected rollouts have landed so far; the newest 23s ago.
    for i, task in enumerate(["t0", "t1", "t2", "t3"]):
        p = vdir / f"{task}__cand_3__t0.json"
        p.write_text("{}", encoding="utf-8")
        mtime = now - 23 if task == "t3" else now - (300 - i * 30)
        os.utime(p, (mtime, mtime))

    r = dashboard.reduce_run(rd)
    assert r["summary"]["status"] == "running"
    reason = r["summary"]["status_reason"]
    assert "4/10 rollouts done" in reason
    assert "last rollout written 23s ago" in reason
    assert "8554s ago" not in reason  # the stale milestone age must not leak through


def test_native_sims_checkpoint_overrides_stale_milestone_status_reason(tmp_path):
    """The real-world case this issue was filed for: a tau2 adapter's
    ``run_batch``/``run_trials`` fast path hands the whole grid back in ONE call, so
    the harness's own per-rollout files (above) stay dark for the entire eval -- but
    tau2 checkpoints its OWN ``native_sims/<tag>/<split>/results_*.json`` after every
    simulation. The dashboard must fall back to that file when the harness's rollout
    files are empty (#676)."""
    import os
    import time
    from cap_evolve import dashboard
    now = time.time()
    evs = [
        {"kind": "splits", "train": 4, "val": 90, "test": 2, "seed": 0, "t": now - 9000},
        {"kind": "eval_start", "split": "val", "tag": "cand_3", "n_tasks": 90,
         "n_trials": 1, "workers": 1, "rollouts": 90, "t": now - 8554},
    ]
    rd = _mk_run(tmp_path, events=evs)
    sims_dir = rd.root / "native_sims" / "cand_3" / "val"
    sims_dir.mkdir(parents=True, exist_ok=True)
    results = sims_dir / "results_20260101_000000_123.json"
    results.write_text(json.dumps({"simulations": [{"task_id": str(i)} for i in range(47)]}),
                        encoding="utf-8")
    mtime = now - 23
    os.utime(results, (mtime, mtime))

    r = dashboard.reduce_run(rd)
    assert r["summary"]["status"] == "running"
    reason = r["summary"]["status_reason"]
    assert "47/90 rollouts done" in reason
    assert "last rollout written 23s ago" in reason
    assert "8554s ago" not in reason


def test_rollout_progress_ignores_stale_files_from_prior_abandoned_attempt(tmp_path):
    """Re-evaluating a tag REPLACES its files in place rather than clearing the
    directory first (harness.py's ``rollout_overwrite_warning``). So a tag that was
    fully evaluated once, abandoned/crashed, and is now being re-run from scratch
    still has ALL of its old rollout files sitting on disk -- with old mtimes --
    the instant the new ``eval_start`` fires. Those must not be misreported as the
    new eval's progress; only files written since the new eval_start count."""
    import os
    import time
    from cap_evolve import dashboard
    now = time.time()
    evs = [
        {"kind": "splits", "train": 4, "val": 10, "test": 2, "seed": 0, "t": now - 9000},
        {"kind": "eval_start", "split": "val", "tag": "cand_3", "n_tasks": 10,
         "n_trials": 1, "workers": 1, "rollouts": 10, "t": now - 100},
    ]
    rd = _mk_run(tmp_path, events=evs)
    vdir = rd.rollouts / "val"
    vdir.mkdir(parents=True, exist_ok=True)
    # Prior attempt's full 10/10 rollouts, written long BEFORE the new eval_start.
    for task in [f"t{i}" for i in range(10)]:
        p = vdir / f"{task}__cand_3__t0.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (now - 5000, now - 5000))

    ev = evs[1]
    progress = dashboard._rollout_progress(rd, ev, now)
    assert progress is None  # all 10 files predate this eval_start -> no progress yet

    # Two fresh rollouts land after the new eval_start: only those should count.
    for task in ["t0", "t1"]:
        os.utime(vdir / f"{task}__cand_3__t0.json", (now - 10, now - 10))
    progress = dashboard._rollout_progress(rd, ev, now)
    assert progress == {"completed": 2, "total": 10, "age": 10.0}

    r = dashboard.reduce_run(rd)
    reason = r["summary"]["status_reason"]
    assert "2/10 rollouts done" in reason
    assert "10/10 rollouts done" not in reason


def test_dashboard_degrades_without_rollouts_or_finalize():
    """No rollouts, no finalize, no candidate dirs → still reduces + renders."""
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)  # no final.json
        r = dashboard.reduce_run(rd)
        assert r["summary"]["test_reward"] is None
        assert r["summary"]["test_sealed"] in (False, True)
        text = dashboard.render_html(r, rd)
        _parse_html(text)
        # diffs empty (no candidate dirs) — panel hides client-side, doesn't crash
        assert '"diffs": {}' in text or '"diffs":{}' in text


# ---- Process narrative: template-only detection ---------------------------

def test_narrative_flags_an_unedited_seed_template():
    """A run-level accumulator file that is STILL byte-for-byte its seed instructional
    template (no real handover was ever appended) must not be presented as populated
    narrative — it needs its own ``template_only`` flag so the renderer can flag it."""
    from cap_evolve import dashboard, harness
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        (rd.root / "JOURNAL.md").write_text(harness._JOURNAL_SEED, encoding="utf-8")
        r = dashboard.reduce_run(rd)
        (journal,) = [f for f in r["summary"]["narrative"]["files"]
                      if f["title"].startswith("Journal")]
        assert journal["template_only"] is True

        html = dashboard.render_html(r, rd)
        _parse_html(html)
        assert "template only" in html


def test_narrative_does_not_flag_a_real_appended_entry():
    """The moment a real entry is appended below the marker, the file is no longer
    byte-identical to its seed — must not be flagged."""
    from cap_evolve import dashboard, harness
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        real = harness._JOURNAL_SEED + "\n## Iteration cand_0001 — a real handover\n- did X\n"
        (rd.root / "JOURNAL.md").write_text(real, encoding="utf-8")
        r = dashboard.reduce_run(rd)
        (journal,) = [f for f in r["summary"]["narrative"]["files"]
                      if f["title"].startswith("Journal")]
        assert journal["template_only"] is False


# ---- Config tab: full run configuration ------------------------------------

def _mk_project(base: Path, *, extra_spec: str = "", write_project_md: bool = True):
    """A minimal project dir mirroring the real tau2_airline layout (capevolve.yaml,
    PROJECT.md, adapters/, seed_capability/) without depending on the live path."""
    proj = base / "project"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "capevolve.yaml").write_text(
        "capabilities:       [system-prompt, tools]\n"
        "capability_path:    seed_capability\n"
        "algorithm_skill:    agent-optimize\n"
        "optimizer_skill:    claude-code\n"
        "gate_mode:          paired\n"
        "gate_k_se:          1.0\n"
        "split_ids_file:     split_ids.json\n"
        + extra_spec, encoding="utf-8")
    if write_project_md:
        (proj / "PROJECT.md").write_text(
            "# Project\n\n- num_trials=1 — single-trial scores\n", encoding="utf-8")
    (proj / "adapters").mkdir(exist_ok=True)
    (proj / "adapters" / "adapter.py").write_text(
        "def run_target():\n    pass\n", encoding="utf-8")
    (proj / "seed_capability" / "policy").mkdir(parents=True, exist_ok=True)
    (proj / "seed_capability" / "policy" / "policy.md").write_text(
        "# Policy\nBe helpful.\n", encoding="utf-8")
    return proj


def test_config_reads_spec_groups_project_md_and_files():
    """A future, unrecognised spec key must still show up (in 'Other'), never vanish."""
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        _mk_project(base, extra_spec="future_input:      some-new-thing\n")
        rd = _mk_run(base, events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        cfg = r["summary"]["config"]
        assert r["summary"]["capabilities"]["config"] is True

        groups = {g["group"]: {i["key"]: i["value"] for i in g["items"]}
                   for g in cfg["spec_groups"]}
        assert groups["Capability"]["capability_path"] == "seed_capability"
        assert groups["Algorithm & optimizer"]["algorithm_skill"] == "agent-optimize"
        assert groups["Budget & gate"]["gate_mode"] == "paired"
        # unrecognised key lands in "Other", not dropped
        assert groups["Other"]["future_input"] == "some-new-thing"

        assert "single-trial scores" in cfg["project_md"]

        files = {f["path"]: f for f in cfg["files"]}
        assert "adapters/adapter.py" in files
        assert "def run_target" in files["adapters/adapter.py"]["preview"]
        assert "seed_capability/policy/policy.md" in files
        # capevolve.yaml / PROJECT.md are shown separately, not duplicated in the tree
        assert "capevolve.yaml" not in files
        assert "PROJECT.md" not in files

        html = dashboard.render_html(r, rd)
        _parse_html(html)
        assert "Config — run configuration" in html
        assert "future_input" in html


def test_config_groups_objectives_and_pareto_gate_mode():
    """#676: a multi-objective run's `objectives`/`gate_mode: pareto` must land in
    'Metrics & display' / 'Budget & gate' (not fall through to 'Other') so the
    dashboard's Config tab can surface them plainly. Uses the block-sequence
    `objectives:` shape benchmarks/_scaffold/project/capevolve.yaml documents (a real run's
    project yaml, not a flat list) — this format used to be unparseable by the
    tolerant YAML fallback (see test_specfile.py)."""
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        _mk_project(base, extra_spec=(
            "gate_mode:          pareto\n"
            "objectives:\n"
            "  - name: reward\n"
            "    direction: maximize\n"
            "  - name: cost\n"
            "    direction: minimize\n"
        ))
        rd = _mk_run(base, events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        cfg = r["summary"]["config"]

        groups = {g["group"]: {i["key"]: i["value"] for i in g["items"]}
                   for g in cfg["spec_groups"]}
        # the second `gate_mode:` line in extra_spec overrides _mk_project's "paired"
        assert groups["Budget & gate"]["gate_mode"] == "pareto"
        assert groups["Metrics & display"]["objectives"] == [
            {"name": "reward", "direction": "maximize"},
            {"name": "cost", "direction": "minimize"},
        ]


def test_config_degrades_binary_and_oversized_files():
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        proj = _mk_project(base)
        (proj / "seed_capability" / "reference").mkdir(parents=True, exist_ok=True)
        (proj / "seed_capability" / "reference" / "blob.bin").write_bytes(bytes(range(256)) * 4)
        big = proj / "seed_capability" / "reference" / "huge.py"
        big.write_text("x = 1\n" * 60000, encoding="utf-8")  # > 200_000 bytes

        rd = _mk_run(base, events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        files = {f["path"]: f for f in r["summary"]["config"]["files"]}

        blob = files["seed_capability/reference/blob.bin"]
        assert blob["binary"] is True
        assert blob["preview"] is None

        huge = files["seed_capability/reference/huge.py"]
        assert huge["binary"] is False
        assert huge["preview"] is None  # too large to preview — size + path only
        assert huge["size"] > 200_000

        html = dashboard.render_html(r, rd)
        _parse_html(html)  # renders without trying to dump the huge/binary file


def test_config_absent_without_a_project_dir():
    """No sibling project/ at all → the panel's data is absent, not faked."""
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        assert r["summary"]["config"] == {}
        assert r["summary"]["capabilities"]["config"] is False
        # The Config panel's JS guards on `CFG.project_dir`, not on `CFG` itself: `{}` is
        # truthy in JS, so a bare `if(!CFG)return` would render an empty panel claiming to
        # have read the config "straight off undefined". (Can't be asserted from the HTML
        # text — the section title is a JS string literal that is always present.)
        assert "project_dir" not in r["summary"]["config"]


# ---- ANSI terminal --------------------------------------------------------

def test_render_ansi_kpis_and_no_color():
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE,
                     final={"test": {"reward": 0.8}, "best_id": "cand_0001"})
        r = dashboard.reduce_run(rd)
        plain = dashboard.render_ansi(r, color=False)
        assert "\033[" not in plain                  # color=False → no ANSI codes
        assert "cap-evolve report" in plain
        assert "best val" in plain and "0.750" in plain
        assert "top" in plain                        # candidate table header


def test_render_ansi_claudecode_margin(monkeypatch):
    """Under CLAUDECODE=1 the report stays within the framed width."""
    from cap_evolve import dashboard
    monkeypatch.setenv("CLAUDECODE", "1")
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        # width is clamped; just assert it renders and respects a narrow margin
        w = dashboard._term_width()
        assert 40 <= w <= 200
        out = dashboard.render_ansi(r, color=False)
        assert out  # non-empty


def test_target_profile_event_surfaces_in_summary_and_ansi():
    from cap_evolve import dashboard
    events = _BASE_EVENTS + [
        {"kind": "target_profile", "model": "gpt-oss-120b", "tier": "mid",
         "suggested_num_trials": 5, "resolution_note": ""}]
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=events, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        assert r["summary"]["target_profile"] == {
            "model": "gpt-oss-120b", "tier": "mid", "resolution_note": ""}
        plain = dashboard.render_ansi(r, color=False)
        assert "consuming model gpt-oss-120b (tier mid)" in plain


def test_no_target_profile_event_leaves_summary_none():
    from cap_evolve import dashboard
    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        r = dashboard.reduce_run(rd)
        assert r["summary"]["target_profile"] is None
        assert "consuming model" not in dashboard.render_ansi(r, color=False)


# ---- SPA + shipped bundles: offline/air-gapped (no CDN) -------------------

def _shipped_bundle_dirs(root):
    """Every ``dist/`` and ``ui/`` folder under ``root`` that cap-evolve ships."""
    out = []
    for pat in ("**/dist", "**/ui"):
        for p in root.glob(pat):
            if not p.is_dir() or "node_modules" in p.parts:
                continue
            rel = p.relative_to(root).parts
            top = rel[0]
            if top in ("site", "vendor"):   # site/ is issue #123; vendor/ = third-party clones
                continue
            # Local copies of the whole repo, not shipped bundles: .claude/worktrees/
            # (review-cycles reviewer checkouts), .symcc/ (symcc task copies), .git/.
            # Scanning them re-audits site/ and fails on noise. Any other dot folder
            # (e.g. a bundle under .claude/skills/...) is still checked.
            if top in (".symcc", ".git") or tuple(rel[:2]) == (".claude", "worktrees"):
                continue
            out.append(p)
    return sorted(out)


def test_bundle_discovery_skips_hidden_top_level_worktree_folders(tmp_path):
    """A reviewer checkout under .claude/worktrees/ (or a symcc copy under .symcc/)
    carries its own site/.../ui with external scripts; discovery must not see it."""
    bad = '<script src="https://example.com/a.js"></script>'
    for hidden in (".claude", ".symcc"):
        f = tmp_path / hidden / "worktrees" / "x" / "site" / "foo" / "ui" / "a.html"
        f.parent.mkdir(parents=True)
        f.write_text(bad)
        d = tmp_path / hidden / "worktrees" / "x" / "dashboard" / "dist"
        d.mkdir(parents=True)
        (d / "b.js").write_text(bad)
    g = tmp_path / ".git" / "x" / "dist"
    g.mkdir(parents=True)
    kept = tmp_path / "benchmarks" / "b" / "ui"
    kept.mkdir(parents=True)
    # Only .claude/worktrees is skipped, not all of .claude/: other bundles there ship.
    other = tmp_path / ".claude" / "skills" / "s" / "ui"
    other.mkdir(parents=True)
    assert _shipped_bundle_dirs(tmp_path) == sorted([kept, other])


def test_bundle_discovery_still_skips_site_vendor_and_node_modules(tmp_path):
    for rel in ("site/a/ui", "vendor/clone/dist", "pkg/node_modules/x/dist"):
        (tmp_path / rel).mkdir(parents=True)
    (tmp_path / "dashboard" / "frontend" / "dist").mkdir(parents=True)
    (tmp_path / "notadir").mkdir()
    (tmp_path / "notadir" / "ui").write_text("a file named ui, not a bundle dir")
    assert _shipped_bundle_dirs(tmp_path) == [tmp_path / "dashboard" / "frontend" / "dist"]


def test_bundle_discovery_on_empty_tree_finds_nothing(tmp_path):
    assert _shipped_bundle_dirs(tmp_path) == []


def test_shipped_spa_bundles_have_no_external_cdn_reference():
    """The self-contained dashboard.html is guarded above; the React SPA and the
    committed prebuilt bundles served at runtime need the same guarantee, or the
    "zero runtime deps / offline" story silently breaks in air-gapped evals.
    Regression guard for issue #120 (a CDN webfont @import in index.css).

    Deliberately NOT a denylist of known CDN hosts: that only ever catches the
    CDNs someone already thought of (fonts.bunny.net, typekit.net, the next one).
    We ban the *shape* — any absolute http(s) subresource — with a tiny allowlist.
    Targets are discovered by glob, so a bundle added later is covered by
    construction, and a floor on the discovered count fails loudly if one vanishes.

    ``vendor/`` is excluded: it holds gitignored third-party CLONES an example's setup
    pulls down at onboarding time (a benchmark checkout, the Skillberry services), not
    assets cap-evolve ships. Auditing those made this guard fail on whatever a cloned
    dependency happens to have in its own ``ui/`` — a finding about someone else's
    frontend, which says nothing about our offline story.

    Three dot folders are excluded too: ``.claude/worktrees/`` (reviewer checkouts),
    ``.symcc/`` (symcc task copies) and ``.git/``. They hold local copies of the whole
    repo, not shipped bundles. Any other dot folder (e.g. ``.claude/skills/...``) is
    still checked.
    """
    exts = {".css", ".js", ".jsx", ".ts", ".tsx", ".html"}
    # Every shipped/served bundle dir, discovered — not enumerated.
    bundles = _shipped_bundle_dirs(REPO)
    # Glob alone can't notice a bundle that MOVED (it just stops finding it), so the
    # known served bundles are also named and asserted to exist. Glob = new coverage,
    # this list = no silent loss of coverage.
    required = [
        REPO / "dashboard" / "frontend" / "src",
        REPO / "dashboard" / "frontend" / "index.html",
        REPO / "dashboard" / "frontend" / "dist",
        REPO / "benchmarks" / "tau2" / "examples" / "airline" / "run_full" / "ui",
    ]
    targets = sorted(set(bundles) | set(required))
    # Anything absolute in a subresource position: @import, url(), href=, src=, import from.
    external = re.compile(
        r"""(?:@import\s+|url\(|href\s*=\s*|src\s*=\s*|from\s+)['"]?\s*"""
        r"""(https?://([A-Za-z0-9.\-]+)[^'"\s)]*)""")
    allowed = {"localhost", "127.0.0.1", "www.w3.org", "w3.org"}  # SVG/XML ns, dev server
    checked = 0
    for t in targets:
        assert t.exists(), f"guard target vanished (renamed/moved?): {t}"
        files = [t] if t.is_file() else sorted(
            p for p in t.rglob("*") if p.is_file() and p.suffix in exts)
        for p in files:
            text = p.read_text(encoding="utf-8", errors="ignore")
            checked += 1
            for url, host in external.findall(text):
                assert host in allowed, (
                    f"{p.relative_to(REPO)} loads an external subresource: {url[:120]}")
    # Floors: a vanished bundle dir or an emptied bundle must fail, not silently pass.
    assert len(bundles) >= 4, f"expected >=4 bundle dirs, discovered {len(bundles)}: {bundles}"
    assert checked >= 60, f"expected >=60 shipped SPA files, checked only {checked} — paths moved?"


def test_gate_fields_read_both_prefixed_and_unprefixed_conventions(tmp_path):
    """The gate-decisions table must find the numbers under EITHER naming convention.

    Both are real and both are on disk: current ``commit.py`` writes ``gate_delta`` &co on
    the accept/reject event, older revisions wrote ``delta``/``stderr``/``n``/``k_se``/
    ``threshold``/``resolvable_effect_size`` directly. Reading only the prefixed spelling
    made every already-completed run of the older kind render "—" for every gate stat and
    fall back to regexing the prose ``reason`` — with the real numbers in the same event.
    """
    from cap_evolve.dashboard import reduce_run
    numbers = {"delta": 0.05, "stderr": 0.0705, "n": 30, "k_se": 1.0,
               "threshold": 0.0295, "resolvable_effect_size": 0.0589}
    for prefixed in (False, True):
        payload = ({"gate_" + k: v for k, v in numbers.items()} if prefixed
                   else dict(numbers))
        rd = _mk_run(tmp_path / ("pre" if prefixed else "un"), events=[
            {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
            {"kind": "evaluate", "split": "val", "tag": "c1", "reward": 0.55},
            # No parseable numbers in the prose: the structured fields are the only source.
            {"kind": "accept", "candidate": "c1", "val": 0.55,
             "note": "accepted on the driver's judgement", **payload},
        ])
        row = next(r for r in reduce_run(rd)["summary"]["gate_decisions"]
                   if r["candidate"] == "c1")
        for field, want in numbers.items():
            assert row[field] == want, (
                f"{'prefixed' if prefixed else 'unprefixed'} {field!r}: "
                f"got {row[field]!r}, want {want!r}")


def test_gate_prefixed_field_wins_over_unprefixed(tmp_path):
    """When an event carries both, the PREFIXED (current-convention) value is used."""
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
        {"kind": "accept", "candidate": "c1", "val": 0.55, "note": "ok",
         "gate_delta": 0.05, "delta": 0.99},
    ])
    row = next(r for r in reduce_run(rd)["summary"]["gate_decisions"]
               if r["candidate"] == "c1")
    assert row["delta"] == 0.05


def test_gate_regex_on_prose_is_still_the_last_resort(tmp_path):
    """Even-older data has neither convention — the prose scrape must still work."""
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
        {"kind": "step", "candidate": "c1", "val": 0.55, "accept": True,
         "reason": "accept: Δ̄ = 0.0500 > 1.0·SE=0.0295 (SE=0.0295, n=30)"},
    ])
    row = next(r for r in reduce_run(rd)["summary"]["gate_decisions"]
               if r["candidate"] == "c1")
    assert row["delta"] == 0.05 and row["n"] == 30


def test_control_replicates_are_detected_by_tag_prefix(tmp_path):
    """Null-control replicates are identifiable ONLY by their ``ctl_null`` tag today.

    Nothing in round.py/commit.py sets ``role``/``is_control``, so requiring either dropped
    the entire noise-floor section on every real run that measured one — including a run
    whose controls swung 0.06, more than the accepted candidate's own delta. Controls must
    reach the ``controls`` list AND the evaluations table, labelled as controls.
    """
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.50},
        {"kind": "evaluate", "split": "val", "tag": "ctl_null_i0", "reward": 0.58,
         "stderr": 0.069, "n_scored": 30},
        {"kind": "evaluate", "split": "val", "tag": "ctl_null_i0r1", "reward": 0.57},
        {"kind": "evaluate", "split": "val", "tag": "ctl_null_i3a1", "reward": 0.65},
        {"kind": "evaluate", "split": "val", "tag": "cand_1", "reward": 0.61},
    ])
    S = reduce_run(rd)["summary"]
    assert [c["tag"] for c in S["controls"]] == ["ctl_null_i0", "ctl_null_i0r1", "ctl_null_i3a1"]
    assert S["controls"][0]["reward"] == 0.58 and S["controls"][0]["n"] == 30
    assert S["capabilities"]["controls"] is True
    # ...and they are not invisible in the eval table either (the old bug put them in NEITHER).
    ctl_rows = [e for e in S["evaluations"] if e["kind"] == "control"]
    assert [e["candidate"] for e in ctl_rows] == [c["tag"] for c in S["controls"]]
    assert "cand_1" not in [e["candidate"] for e in ctl_rows]


def test_control_replicates_still_detected_by_explicit_role_field(tmp_path):
    """Forward-compatibility: an explicit ``role``/``is_control`` marker also counts."""
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
        {"kind": "evaluate", "split": "val", "tag": "replay_a", "reward": 0.51,
         "role": "control"},
        {"kind": "evaluate", "split": "val", "tag": "replay_b", "reward": 0.49,
         "is_control": True},
    ])
    assert [c["tag"] for c in reduce_run(rd)["summary"]["controls"]] == ["replay_a", "replay_b"]


def test_a_plain_candidate_eval_is_not_mistaken_for_a_control(tmp_path):
    """The prefix must not swallow ordinary tags — no controls means an absent section."""
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
        {"kind": "evaluate", "split": "val", "tag": "controller_fix", "reward": 0.55},
        {"kind": "evaluate", "split": "val", "tag": "cand_1", "reward": 0.55},
    ])
    S = reduce_run(rd)["summary"]
    assert S["controls"] == [] and S["capabilities"]["controls"] is False


def test_optimizer_spend_recorded_only_in_state_json_is_attributed(tmp_path):
    """Money and time must land in the SAME bucket.

    An agent-mode run whose proposer spend reaches only state.json's Spent attributed $0 of
    it, so the KPI strip showed one dollar figure as both "cost" and "unattributed" (100%
    unattributed) while the wall-clock KPI put every second in the other bucket.
    """
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5, "cost_usd": 0.0},
        {"kind": "accept", "candidate": "c1", "val": 0.6, "note": "ok"},
    ])
    rd.update_spent(optimizer_usd=4.8, optimizer_tokens=69224, optimizer_seconds=12.0)
    L = reduce_run(rd)["summary"]["cost_ledger"]
    assert abs(L["unattributed_usd"]) < 0.001, L
    recon = [r for r in L["rows"] if r["kind"] == "optimizer_reconciliation"]
    assert len(recon) == 1 and abs(recon[0]["usd"] - 4.8) < 1e-6


def test_reduce_run_enriches_nodes_from_graph_jsonl():
    """graph.jsonl (#446) carries cluster_ids/subset/micro_tests that events.jsonl alone
    cannot -- the reducer must copy them onto the matching node, additively (#446 follow-up:
    wire the candidate DAG's extra fields into the dashboard)."""
    from cap_evolve import dashboard, graph

    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        graph.append_node(rd, node_id="cand_0001", parents=["seed"], status="accepted",
                           val_mean=0.75, cluster_ids=["missing_tool_call"],
                           micro_tests=["mt_1"])
        (rd.root / "screens").mkdir()
        (rd.root / "screens" / "cand_0001__screen1.json").write_text(json.dumps(
            {"tag": "cand_0001", "tier": 1, "subset": {"ids": ["t1", "t2"]},
             "decision": "promote", "mean_delta": 0.1, "se": 0.02}), encoding="utf-8")
        graph.append_node(rd, node_id="cand_0001", parents=["seed"], status="accepted",
                           val_mean=0.75, cluster_ids=["missing_tool_call"],
                           micro_tests=["mt_1"])  # re-append: last write wins, subset now set

        nodes = {n["id"]: n for n in dashboard.reduce_run(rd)["graph"]["nodes"]}
        assert nodes["cand_0001"]["cluster_ids"] == ["missing_tool_call"]
        assert nodes["cand_0001"]["micro_tests"] == ["mt_1"]
        assert nodes["cand_0001"]["subset"]["task_ids"] == ["t1", "t2"]
        # cand_0002 has no graph.jsonl node at all -- enrichment must not fabricate one.
        assert "cluster_ids" not in nodes["cand_0002"]
        assert "subset" not in nodes["cand_0002"]


def test_process_html_capability_reflects_dashboard_html_presence():
    """The optimizer regenerates ``dashboard.html`` mid-run (``cap-evolve dashboard
    --export``); the live UI's "Process" tab is gated on this flag, not on the algorithm."""
    from cap_evolve.dashboard import reduce_run, write_dashboard

    with tempfile.TemporaryDirectory() as d:
        rd = _mk_run(Path(d), events=_BASE_EVENTS, baseline=_BASELINE)
        assert reduce_run(rd)["summary"]["capabilities"]["process_html"] is False
        write_dashboard(rd)
        assert reduce_run(rd)["summary"]["capabilities"]["process_html"] is True


def test_config_section_survives_a_project_dir_with_no_spec(tmp_path):
    """No capevolve.yaml is a NOTE, not a reason to omit every project artifact."""
    from cap_evolve.dashboard import reduce_run
    rd = _mk_run(tmp_path, events=[
        {"kind": "evaluate", "split": "val", "tag": "seed", "reward": 0.5},
    ])
    proj = rd.root.parent / "project"
    (proj / "adapters").mkdir(parents=True)
    (proj / "adapters" / "adapter.py").write_text("# real adapter\n", encoding="utf-8")
    cfg = reduce_run(rd)["summary"]["config"]
    assert cfg["spec_missing"] is True
    assert [f["path"] for f in cfg["files"]] == ["adapters/adapter.py"]


def test_broken_project_spec_does_not_crash_reduce_or_export(tmp_path, capsys):
    """A YAML syntax error in the project's capevolve.yaml must not crash the reducer
    or `dashboard --export` (which would leave the run with no dashboard and drop it
    from the hub). The spec is shown empty and the error is recorded with file + line."""
    from cap_evolve import cli, dashboard
    proj = _mk_project(tmp_path)
    spec = proj / "capevolve.yaml"
    spec.write_text('max_usd: "5\nsplits: [a, b\n', encoding="utf-8")
    rd = _mk_run(tmp_path, events=_BASE_EVENTS, baseline=_BASELINE)

    r = dashboard.reduce_run(rd)
    cfg = r["summary"]["config"]
    assert cfg["project_dir"] == str(proj)
    assert cfg["spec_missing"] is False
    assert cfg["spec_error"] and str(spec) in cfg["spec_error"]
    assert "line" in cfg["spec_error"]
    # no spec values leaked in from a lenient re-read, and no default `intervention: direct`
    # row that would look like the spec's own value
    assert cfg["spec_groups"] == []
    page = dashboard.render_html(r, rd)
    _parse_html(page)
    assert "CFG.spec_error" in page  # the static export shows the error too

    rc = cli.main(["dashboard", "--export", str(rd.root)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Traceback" not in captured.err
    out = json.loads(captured.out.strip().splitlines()[-1])
    assert Path(out["dashboard_html"]).exists()


@pytest.mark.parametrize("events", [
    [{"kind": "intake", "note": "started"}],
    [{"kind": "run_config", "algorithm": "agent-optimize"}, {"kind": "intake", "note": "started"}],
], ids=["no-algorithm-label", "algorithm-label"])
def test_non_utf8_project_spec_does_not_crash_reduce(tmp_path, events):
    """A capevolve.yaml that is not UTF-8 must not crash the reducer (which would
    hide the run from the web list and show a stack trace elsewhere). The spec is
    treated as unreadable, just like a missing one."""
    from cap_evolve import dashboard
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "capevolve.yaml").write_bytes(b"\xff\xfe")
    rd = _mk_run(tmp_path, events=events)
    r = dashboard.reduce_run(rd)
    assert r["summary"] is not None
    assert dashboard._algorithm_from_spec(rd.root) is None
    assert dashboard._orchestration_mode(rd.root) is None


def test_good_project_spec_has_no_spec_error(tmp_path):
    from cap_evolve import dashboard
    _mk_project(tmp_path)
    rd = _mk_run(tmp_path, events=_BASE_EVENTS, baseline=_BASELINE)
    assert dashboard.reduce_run(rd)["summary"]["config"]["spec_error"] is None


def test_reduce_run_never_writes_into_a_run_with_a_broken_spec(tmp_path, monkeypatch, capsys):
    """reduce_run (every dashboard view, and --export) reads the run's spec through
    split_result_from_rollouts -> resolve_errored_policy. As a viewer it must not write a
    spec_unreadable event into the run, nor print the run's warning."""
    from cap_evolve import cli, dashboard, harness
    monkeypatch.delenv(harness.ERRORED_POLICY_ENV, raising=False)
    proj = _mk_project(tmp_path)
    spec = proj / "capevolve.yaml"
    spec.write_text('split_mode: pooled\nrun_name: "oops\n', encoding="utf-8")
    rd = _mk_run(tmp_path, events=_BASE_EVENTS + [{"kind": "spec_resolved", "spec": str(spec)}],
                 baseline=_BASELINE)
    before = rd.events_path.read_bytes()
    dashboard.reduce_run(rd)
    assert cli.main(["dashboard", "--export", str(rd.root)]) == 0
    assert rd.events_path.read_bytes() == before
    assert "cannot be read strictly" not in capsys.readouterr().err
    # control: a run step (warn=True, the default) on the same run does warn and log
    harness.split_result_from_rollouts(rd, "seed", "val")
    assert b"spec_unreadable" in rd.events_path.read_bytes()


def test_cli_export_missing_run_dir_is_a_clean_error(tmp_path, capsys):
    from cap_evolve import cli
    missing = tmp_path / "nonexistent"
    rc = cli.main(["dashboard", "--export", str(missing)])
    err = capsys.readouterr().err
    assert rc == 2
    assert f"no run state at {missing}" in err
    assert "Traceback" not in err


def test_cli_export_writes_dashboard_for_a_real_run(tmp_path, capsys):
    from cap_evolve import cli
    rd = _mk_run(tmp_path, events=[])
    rc = cli.main(["dashboard", "--export", str(rd.root)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert Path(out["dashboard_html"]).exists()
