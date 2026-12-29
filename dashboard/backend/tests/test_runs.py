from pathlib import Path

from conftest import BASE_EVENTS


def test_discover_finds_run_dirs(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS)
    make_run("run_b", events=BASE_EVENTS)
    (tmp_base / "not_a_run").mkdir()
    found = runs.discover(tmp_base)
    names = sorted(p.name for p in found)
    assert names == ["run_a", "run_b"]


def test_list_runs_projects_light_summary(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS,
             baseline={"val": {"reward": 0.25}, "best_id": "seed"})
    rows = runs.list_runs(tmp_base)
    assert len(rows) == 1
    row = rows[0]
    assert row["run_id"] == "run_a"
    assert row["baseline_val"] == 0.25
    assert row["best_val"] == 0.75
    assert row["iterations"] == 2
    # Status is the reducer's derived outcome, not a coarse live/done flag. The
    # fixture's events carry no timestamps and no finalize, so it is "interrupted":
    # the reducer will not call a run with no recent activity live.
    assert row["status"] == "interrupted"
    assert "cannot tell if it is still alive" in row["status_reason"]


def test_list_runs_carries_benchmark_and_intervention(tmp_base, make_run):
    """#410: the hub row surfaces both, straight from reduce_run's summary, and
    omits them (None) for an old run with no run_config evidence."""
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS + [
        {"kind": "run_config", "spec": "capevolve.yaml", "project": "p",
         "algorithm": "hill-climb", "optimizer": "claude-code",
         "orchestration_mode": "deterministic", "intervention": "blackbox",
         "benchmark": "tau2-bench"},
    ])
    make_run("run_b", events=BASE_EVENTS)  # old-style: no run_config event at all
    rows = {r["run_id"]: r for r in runs.list_runs(tmp_base)}
    assert rows["run_a"]["benchmark"] == "tau2-bench"
    assert rows["run_a"]["intervention"] == "blackbox"
    assert rows["run_b"]["benchmark"] is None
    assert rows["run_b"]["intervention"] is None


def test_load_run_returns_graph_and_summary(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS,
             baseline={"val": {"reward": 0.25}, "best_id": "seed"})
    data = runs.load_run(tmp_base, "run_a")
    assert data["run_id"] == "run_a"
    assert "graph" in data and "summary" in data
    assert data["graph"]["best_id"] == "cand_0001"


def test_load_run_missing_raises(tmp_base):
    import pytest
    from capevolve_dashboard import runs
    with pytest.raises(runs.RunNotFound):
        runs.load_run(tmp_base, "run_nope")


def test_resolve_run_accepts_valid_child(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS)
    p = runs.resolve_run(tmp_base, "run_a")
    assert p.name == "run_a"
    assert p.parent == tmp_base.resolve()


def test_resolve_run_rejects_traversal(tmp_base, make_run):
    import pytest
    from capevolve_dashboard import runs
    make_run("run_a", events=BASE_EVENTS)
    # A run dir one level up must not be reachable via traversal.
    (tmp_base.parent / "run_evil").mkdir(exist_ok=True)
    (tmp_base.parent / "run_evil" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    for evil in ("..", "../run_evil", "run_a/../../run_evil"):
        with pytest.raises(runs.RunNotFound):
            runs.resolve_run(tmp_base, evil)


def test_resolve_run_rejects_non_run_prefix(tmp_base):
    import pytest
    from capevolve_dashboard import runs
    (tmp_base / "notarun").mkdir()
    (tmp_base / "notarun" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(runs.RunNotFound):
        runs.resolve_run(tmp_base, "notarun")


def test_load_run_passes_through_test_rescore_override(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_ov", events=BASE_EVENTS, baseline={"val": {"reward": 0.25}, "best_id": "seed"},
             final={"test": {"reward": 0.5}, "test_rescore_override": {"used": True, "count": 2}})
    make_run("run_ok", events=BASE_EVENTS, baseline={"val": {"reward": 0.25}, "best_id": "seed"},
             final={"test": {"reward": 0.5}})
    assert runs.load_run(tmp_base, "run_ov")["summary"]["test_rescore_override"] == {"used": True, "count": 2}
    assert "test_rescore_override" not in runs.load_run(tmp_base, "run_ok")["summary"]


def test_load_run_passes_through_test_reuse_count(tmp_base, make_run):
    from capevolve_dashboard import runs
    make_run("run_re", events=BASE_EVENTS, baseline={"val": {"reward": 0.25}, "best_id": "seed"},
             final={"test": {"reward": 0.5}, "test_reuse_count": 2})
    make_run("run_ok", events=BASE_EVENTS, baseline={"val": {"reward": 0.25}, "best_id": "seed"},
             final={"test": {"reward": 0.5}})
    assert runs.load_run(tmp_base, "run_re")["summary"]["test_reuse_count"] == 2
    assert "test_reuse_count" not in runs.load_run(tmp_base, "run_ok")["summary"]
