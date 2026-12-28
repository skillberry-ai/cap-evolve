"""The scaffold capevolve.yaml states each gate key's default in a comment; it must match the code (#971/#972)."""
import re
from dataclasses import fields
from pathlib import Path

from cap_evolve.gatecfg import GateConfig
from cap_evolve.promotion import PromotionParams

SCAFFOLD = Path(__file__).resolve().parents[2] / "benchmarks/_scaffold/project/capevolve.yaml"


def _line_for(key):
    for ln in SCAFFOLD.read_text().splitlines():
        if re.match(rf"#?\s*{re.escape(key)}:", ln):
            return ln
    raise AssertionError(f"{key} missing from scaffold")


def _stated_default(key):
    m = re.search(r"\(default: ([^;)]+?)[;)]", _line_for(key))
    assert m, f"{key}: no '(default: ...)' in its scaffold line"
    return m.group(1).strip()


def _norm(v):
    return str(v).lower()


def test_gate_config_defaults_match_scaffold():
    d = GateConfig()
    for f in fields(GateConfig):
        stated = _stated_default(f.name)
        want = getattr(d, f.name)
        if isinstance(want, bool) or isinstance(want, str):
            assert _norm(want) in _norm(stated), (f.name, stated)
        else:
            assert float(stated) == float(want), (f.name, stated, want)


def test_promotion_defaults_match_scaffold():
    d = PromotionParams()
    for name, want in (("promotion_k_se", d.k_se), ("promotion_n_conf", d.n_conf),
                       ("promotion_dmin", d.dmin), ("promotion_z_conf", d.z_conf)):
        assert float(_stated_default(name).split(";")[0]) == float(want), name


def test_scaffold_calls_the_gate_promotion_rule():
    text = SCAFFOLD.read_text().lower()
    assert "acceptance gate" not in text
    assert "promotion rule" in text


def test_every_active_scaffold_key_states_a_default():
    lines = SCAFFOLD.read_text().splitlines()
    for i, ln in enumerate(lines):
        m = re.match(r"([a-z_]+):", ln)
        if not m:
            continue
        block = [ln]
        j = i - 1
        while j >= 0 and lines[j].startswith("#"):
            block.append(lines[j])
            j -= 1
        # a required key, or one only the adapter reads, says so instead of inventing a default
        assert any(t in b for b in block for t in ("(default", "(required", "(no default")), \
            f"{m.group(1)}: no '(default ...)', '(required)' or '(no default ...)' note"


def test_other_gate_keys_defaults_match_code(monkeypatch):
    import inspect

    from cap_evolve import cli, gate, harness

    # gate_mode: the scaffold says "paired"; cli passes "auto" which resolves to paired
    assert _stated_default("gate_mode") == "paired"
    assert '"gate_mode", "auto (paired)"' in inspect.getsource(cli)
    # gate_k_se: the literal fallback in cli.py
    m = re.search(r'spec\.get\("gate_k_se", ([0-9.]+)\)', inspect.getsource(cli))
    assert m and float(_stated_default("gate_k_se")) == float(m.group(1))
    # gate_min_coverage: gate.decide's own default
    sig = inspect.signature(gate.decide).parameters
    assert float(_stated_default("gate_min_coverage")) == sig["min_coverage"].default
    # gate_max_broke: None = off
    assert sig["gate_max_broke"].default is None
    assert "off" in _stated_default("gate_max_broke")
    # gate_coverage: "candidate" when absent
    assert 'gate_kwargs.pop("gate_coverage", None) or "candidate"' in inspect.getsource(harness)
    assert _stated_default("gate_coverage") == "candidate"
    # errored_trial_policy: drop when nothing is set
    monkeypatch.delenv(harness.ERRORED_POLICY_ENV, raising=False)
    assert harness.resolve_errored_policy(None, None, warn=False) == _stated_default("errored_trial_policy")
    # booleans that are off when absent
    for k in ("gate_no_regression", "confirm_fresh_only"):
        assert _stated_default(k).startswith("false"), k
    # gate_footprint is the exception: on by default, matching harness's footprint_gate default
    found = [(n, p.default) for n, p in
             ((n, p) for fn in vars(harness).values() if callable(fn)
              for n, p in _safe_params(fn)) if n == "footprint_gate"]
    assert found and all(d is True for _, d in found)
    assert _stated_default("gate_footprint").startswith("true")


def _safe_params(fn):
    import inspect
    try:
        return inspect.signature(fn).parameters.items()
    except (TypeError, ValueError):
        return []
