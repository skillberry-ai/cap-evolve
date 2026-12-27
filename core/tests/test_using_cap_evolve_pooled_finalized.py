"""using-cap-evolve: a finished pooled run must not be sent to --reuse-baseline."""
import importlib.util
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "skills/orchestrate/using-cap-evolve/scripts"


def _load():
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("uce_run_pooled", SCRIPTS / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _finished(tmp_path, splits, baseline=None):
    base = tmp_path / ".capevolve"
    (base / "project").mkdir(parents=True)
    run = base / "run_20260101_000000"
    run.mkdir()
    (run / "state.json").write_text("{}", encoding="utf-8")
    (run / "splits.json").write_text(json.dumps(splits), encoding="utf-8")
    if baseline is not None:
        (run / "baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    return base


def test_pooled_flag_gets_plain_run(tmp_path):
    out = _load().resolve_state(_finished(tmp_path, {"test_used": True, "pooled": True}))
    assert out["state"] == "finalized"
    assert "--reuse-baseline" not in out["next"]
    assert out["next"].startswith("cap-evolve run --spec")


def test_feedback_baseline_gets_plain_run(tmp_path):
    out = _load().resolve_state(_finished(tmp_path, {"test_used": True}, {"split": "feedback"}))
    assert out["state"] == "finalized"
    assert "--reuse-baseline" not in out["next"]


def test_non_pooled_still_reuses_baseline(tmp_path):
    out = _load().resolve_state(_finished(tmp_path, {"test_used": True}, {"split": "val"}))
    assert out["state"] == "finalized"
    assert "--reuse-baseline" in out["next"]
