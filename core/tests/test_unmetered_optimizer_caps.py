"""Unmetered optimizers (ibm-bob etc.): the $ and turn caps must not claim to bound them."""

import importlib.util
import sys
from pathlib import Path

from cap_evolve import cli, pricing

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "skills" / "optimizers" / "run-optimizer" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("run_optimizer_run_unmetered", _SCRIPTS / "run.py")
run_optimizer_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_optimizer_run)


def test_helpers():
    assert pricing.is_metered_optimizer({"json_flag": "--output-format json", "reports_usd": "true"})
    assert not pricing.is_metered_optimizer({"json_flag": "--json"})
    assert not pricing.is_metered_optimizer({"json_flag": ""})
    assert pricing.takes_turn_cap({"budget_flag": "--max-turns {budget}"})
    assert not pricing.takes_turn_cap({"budget_flag": ""})


def test_estimate_unmetered_is_not_bounded_by_usd(tmp_path):
    spec = {"max_iterations": 4, "optimizer_model": "x", "optimizer_skill": "ibm-bob",
            "max_optimizer_usd": 20}
    oc = cli._estimate_core(spec, tmp_path)["optimizer_cost"]
    assert oc["bounded_by"] is None
    assert "NOT enforced" in oc["note"]
    ok = cli._estimate_core({**spec, "optimizer_skill": "claude-code"}, tmp_path)["optimizer_cost"]
    assert ok["cost_reported_by_cli"] is True and "NOT enforced" not in ok["note"]


def test_doctor_warns_for_unmetered_caps(tmp_path):
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "capevolve.yaml").write_text(
        "algorithm_skill: hill-climb\noptimizer_skill: ibm-bob\nmax_iterations: 3\n"
        "optimizer_max_turns: 30\nmax_optimizer_usd: 20\n", encoding="utf-8")
    rows = [r for r in cli._doctor_checks(proj) if r["name"] == "optimizer-caps"]
    assert len(rows) == 2 and all(r["status"] == "warn" for r in rows)


def test_run_warns_when_budget_is_dropped(tmp_path, capsys):
    (tmp_path / "p.md").write_text("hi", encoding="utf-8")
    try:
        run_optimizer_run.main(["--name", "ibm-bob", "--workdir", str(tmp_path),
                                "--prompt", str(tmp_path / "p.md"), "--model", "m",
                                "--budget", "30", "--usd-budget", "5"])
    except Exception:  # noqa: BLE001 — bob is not installed; only the warning matters
        pass
    err = capsys.readouterr().err
    assert "--budget 30 ignored" in err and "--usd-budget 5 ignored" in err


def test_codex_is_unmetered_in_estimate_and_doctor(tmp_path):
    spec = {"max_iterations": 4, "optimizer_model": "x", "optimizer_skill": "codex",
            "max_optimizer_usd": 20}
    oc = cli._estimate_core(spec, tmp_path)["optimizer_cost"]
    assert oc["bounded_by"] is None and "NOT enforced" in oc["note"]
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "capevolve.yaml").write_text(
        "algorithm_skill: hill-climb\noptimizer_skill: codex\nmax_iterations: 3\n"
        "max_optimizer_usd: 20\n", encoding="utf-8")
    rows = [r for r in cli._doctor_checks(proj) if r["name"] == "optimizer-caps"]
    assert rows and all(r["status"] == "warn" for r in rows)


def test_unpriced_parse_and_event_logged_once():
    from cap_evolve.harness import _parse_optimizer_cost
    out = '{"cost": {"total_cost_usd": null, "tokens": 50}}'
    r = _parse_optimizer_cost(out)
    assert r == {"cost_usd": 0.0, "tokens": 50, "unpriced": True}
    assert "unpriced" not in _parse_optimizer_cost('{"cost": {"total_cost_usd": 0.1, "tokens": 5}}')


def test_unpriced_event_is_logged_once():
    from cap_evolve.harness import _note_unpriced_optimizer

    class RD:
        events = []

        def log_event(self, name, **kw):
            self.events.append(name)

    rd = RD()
    rep = {"cost_usd": 0.0, "tokens": 50, "unpriced": True}
    _note_unpriced_optimizer(rd, "c1", rep)
    _note_unpriced_optimizer(rd, "c2", rep)
    assert rd.events == ["optimizer_cost_unpriced"]


def _prior_run(tmp_path, optimizer, usd, iters=4):
    import json
    proj = tmp_path / ".capevolve" / "project"
    proj.mkdir(parents=True)
    run = tmp_path / ".capevolve" / "run_1"
    run.mkdir()
    (run / "state.json").write_text(json.dumps(
        {"spent": {"iterations": iters, "optimizer_usd": usd}}), encoding="utf-8")
    spec = run / "spec.yaml"
    spec.write_text(f"optimizer_skill: {optimizer}\n", encoding="utf-8")
    (run / "events.jsonl").write_text(
        json.dumps({"kind": "run_config", "spec": str(spec), "optimizer": optimizer}) + "\n", encoding="utf-8")
    return proj


def test_estimate_unmetered_ignores_prior_priced_runs(tmp_path):
    proj = _prior_run(tmp_path, "claude-code", 8.0)
    for name in ("ibm-bob", "codex"):
        spec = {"max_iterations": 4, "optimizer_model": "x", "optimizer_skill": name,
                "max_optimizer_usd": 20}
        out = cli._estimate_core(spec, proj)
        assert out["optimizer_cost"]["bounded_by"] is None
        assert "NOT enforced" in out["optimizer_cost"]["note"]
        assert out["cost_usd"]["optimizer_usd"] is None


def test_estimate_claude_not_lowered_by_mock_run(tmp_path):
    spec = {"max_iterations": 4, "optimizer_model": "x", "optimizer_skill": "claude-code"}
    proj = _prior_run(tmp_path, "claude-code", 8.0)
    base = cli._calibrate(proj, "claude-code")["usd_per_optimizer_call"]
    run2 = tmp_path / ".capevolve" / "run_2"
    run2.mkdir()
    import json
    (run2 / "state.json").write_text(json.dumps(
        {"spent": {"iterations": 10, "optimizer_usd": 0.0}}), encoding="utf-8")
    (run2 / "spec.yaml").write_text("optimizer_skill: mock\n", encoding="utf-8")
    (run2 / "events.jsonl").write_text(
        json.dumps({"kind": "run_config", "spec": str(run2 / "spec.yaml"),
                    "optimizer": "mock"}) + "\n", encoding="utf-8")
    assert cli._calibrate(proj, "claude-code")["usd_per_optimizer_call"] == base == 2.0
    assert cli._estimate_core(spec, proj)["cost_usd"]["optimizer_usd"] == 8.0


def test_calibrate_shared_spec_uses_recorded_optimizer(tmp_path):
    import json
    proj = tmp_path / ".capevolve" / "project"
    proj.mkdir(parents=True)
    shared = tmp_path / "capevolve.yaml"
    shared.write_text("optimizer_skill: claude-code\n", encoding="utf-8")

    def mk(name, iters, usd, events):
        r = tmp_path / ".capevolve" / name
        r.mkdir()
        (r / "state.json").write_text(json.dumps(
            {"spent": {"iterations": iters, "optimizer_usd": usd}}), encoding="utf-8")
        (r / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    sp = str(shared)
    mk("run_1", 10, 0.0, [{"kind": "spec_resolved", "spec": sp},
                          {"kind": "run_config", "spec": sp, "optimizer": "mock"}])
    mk("run_2", 4, 8.0, [{"kind": "run_config", "spec": sp, "optimizer": "claude-code"}])
    assert cli._calibrate(proj, "claude-code")["usd_per_optimizer_call"] == 2.0
    mk("run_3", 20, 0.0, [{"kind": "spec_resolved", "spec": sp}])
    assert cli._run_optimizer_name(tmp_path / ".capevolve" / "run_3") is None
    assert cli._calibrate(proj, "claude-code")["usd_per_optimizer_call"] == 2.0


def test_estimate_turn_cap_note_when_no_budget_flag(tmp_path):
    spec = {"max_iterations": 4, "optimizer_skill": "ibm-bob", "optimizer_max_turns": 10}
    assert "is ignored too" in cli._estimate_core(spec, tmp_path)["optimizer_cost"]["note"]


# ---- review r1 fixes -------------------------------------------------------

from test_gepa import _env, _setup  # noqa: E402,F401  (fixtures/helpers reused)
from test_hc2 import FakeEvaluator, _loop, _optimizer, run_dir  # noqa: E402,F401


def _unpriced_events(run_dir):
    import json
    p = Path(run_dir.root) / "events.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()
            if '"optimizer_cost_unpriced"' in x]


def test_hc2_logs_unpriced_optimizer_once(run_dir):
    inner = _optimizer([])

    def opt(workdir, instructions):
        inner(workdir, instructions)
        return {"cost_usd": 0.0, "tokens": 500, "unpriced": True}

    _loop(run_dir, FakeEvaluator(), opt)
    assert len(_unpriced_events(run_dir)) == 1


def test_gepa_logs_unpriced_optimizer_once(tmp_path):
    from cap_evolve import gepa
    adapter, rd, base = _setup(tmp_path, "gu", max_iterations=4, max_metric_calls=500)

    def opt(workdir, instructions):  # noqa: ARG001
        return {"cost_usd": 0.0, "tokens": 500, "unpriced": True}

    gepa.gepa_loop(adapter, run_dir=rd, optimizer=opt, seed_val=base, max_metric_calls=400,
                   max_iterations=3, minibatch_size=3, max_merges=0, seed=0,
                   gate_kwargs={"mode": "significant", "k_se": 1.0})
    assert len(_unpriced_events(rd)) == 1


def test_takes_turn_cap_handles_null_flag():
    from cap_evolve.specfile import read_yaml
    assert not pricing.takes_turn_cap({"budget_flag": None})
    assert not pricing.takes_turn_cap(read_yaml("budget_flag:\n"))
    assert pricing.takes_turn_cap({"budget_flag": "--max-turns {budget}"})


def test_estimate_note_calibrate_only_when_metered(tmp_path):
    spec = {"max_iterations": 4, "optimizer_model": "x", "max_optimizer_usd": 20}
    codex = cli._estimate_core({**spec, "optimizer_skill": "codex"}, tmp_path)["optimizer_cost"]["note"]
    assert "calibrate from real spend" not in codex and "max_iterations" in codex
    cc = cli._estimate_core({**spec, "optimizer_skill": "claude-code"}, tmp_path)["optimizer_cost"]["note"]
    assert "calibrate" in cc


def test_cap_args_only_for_rows_that_take_them():
    bob = cli._optimizer_cap_args({"optimizer_max_turns": 10}, "ibm-bob")
    assert "--budget" not in bob
    cc = cli._optimizer_cap_args({"optimizer_max_turns": 10}, "claude-code")
    assert "--budget 10" in cc
