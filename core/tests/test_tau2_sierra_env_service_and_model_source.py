"""#461: `cap-evolve run` must be self-sufficient for tau2's env service (:8004), and a silent
agent-model fallback must become a visible, recorded one.

No network, no real tau2, no real models: tau2_tailoring.py and both arms' adapter.py import
clean without ``tau2`` installed (neither imports it at module scope), so these tests load them
directly and stub the only two things that would otherwise touch the network: the health check
and the process spawn.
"""

import importlib.util
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BLACKBOX_DIR = REPO / "benchmarks/tau2/examples/sierra_airline/blackbox/adapters"
DIRECT_DIR = REPO / "benchmarks/tau2/examples/sierra_airline/direct/adapters"


def _load(path: Path, name: str, monkeypatch):
    monkeypatch.syspath_prepend(str(path.parent))
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _clean_modules():
    yield
    for name in ("tau2_tailoring", "adapter", "adapter_direct", "blackbox_env"):
        sys.modules.pop(name, None)


@pytest.fixture
def tailoring(monkeypatch):
    return _load(BLACKBOX_DIR / "tau2_tailoring.py", "tau2_tailoring", monkeypatch)


class _FakeBlackboxEnv:
    """Stands in for the real ``blackbox_env`` module: records calls, never touches the network."""

    def __init__(self, healthy_from_start=False, conflict=None):
        self.healthy = healthy_from_start
        self.conflict = conflict
        self.rotate_calls = 0
        self.reachable_checks = 0
        self.wait_calls = []

    def url_reachable(self, url):
        self.reachable_checks += 1
        return self.healthy

    def port_owner_conflict(self, port, markers):
        return self.conflict

    def rotate_if_large(self, logfile):
        self.rotate_calls += 1

    def wait_for_health_url(self, url, timeout=45, interval=2.0):
        self.wait_calls.append((url, timeout))
        return self.healthy


# --------------------------------------------------------------------------- env service

def test_skips_spawn_when_already_healthy(tailoring, monkeypatch):
    """CI's run_suite.sh (or a prior run.sh) already started it: no process should be spawned."""
    fake = _FakeBlackboxEnv(healthy_from_start=True)
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    spawned = []
    monkeypatch.setattr(tailoring.subprocess, "Popen",
                        lambda *a, **k: spawned.append((a, k)) or pytest.fail("should not spawn"))

    tailoring.ensure_env_service(timeout=5)

    assert fake.reachable_checks == 1
    assert not spawned
    assert tailoring._env_service_ready is True

    # A second call does not even re-probe: the per-process cache short-circuits it.
    tailoring.ensure_env_service(timeout=5)
    assert fake.reachable_checks == 1


def test_starts_it_when_unreachable_then_confirms_healthy(tailoring, monkeypatch, tmp_path):
    """Unhealthy -> spawn the same EnvironmentManager invocation run.sh uses -> poll -> healthy."""
    fake = _FakeBlackboxEnv(healthy_from_start=False)
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    monkeypatch.setattr(tailoring, "ENV_LOG", tmp_path / "env_manager.log")
    spawned = []

    class _Proc:
        pass

    def _popen(cmd, **kwargs):
        spawned.append((cmd, kwargs))
        fake.healthy = True          # the spawn is what makes the service come up
        return _Proc()

    monkeypatch.setattr(tailoring.subprocess, "Popen", _popen)

    tailoring.ensure_env_service(timeout=5)

    assert fake.rotate_calls == 1
    assert len(spawned) == 1
    cmd, kwargs = spawned[0]
    assert cmd[0] == sys.executable and cmd[1] == "-c"
    assert "EnvironmentManager" in cmd[2] and f"port={tailoring.ENV_PORT}" in cmd[2]
    assert kwargs["start_new_session"] is True
    assert fake.wait_calls and fake.wait_calls[0][1] == 5
    assert tailoring._env_service_ready is True


def test_raises_one_clear_error_when_it_never_comes_up(tailoring, monkeypatch, tmp_path):
    """Never silently continue with a dead service (that produced an infra error per trial)."""
    fake = _FakeBlackboxEnv(healthy_from_start=False)   # stays unhealthy even after "spawn"
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    monkeypatch.setattr(tailoring, "ENV_LOG", tmp_path / "env_manager.log")
    monkeypatch.setattr(tailoring.subprocess, "Popen", lambda *a, **k: object())

    with pytest.raises(RuntimeError, match="did not come up"):
        tailoring.ensure_env_service(timeout=5)
    assert tailoring._env_service_ready is False


def test_a_stranger_on_the_port_fails_fast_without_spawning(tailoring, monkeypatch, tmp_path):
    """Port 8004 held by something that isn't the env manager: name it, don't spawn, don't wait."""
    fake = _FakeBlackboxEnv(healthy_from_start=False, conflict="PID 42 (nc -l 8004)")
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    monkeypatch.setattr(tailoring, "ENV_LOG", tmp_path / "env_manager.log")
    spawned = []
    monkeypatch.setattr(tailoring.subprocess, "Popen", lambda *a, **k: spawned.append(a))

    with pytest.raises(RuntimeError, match="PID 42"):
        tailoring.ensure_env_service(timeout=5)
    assert spawned == [] and fake.wait_calls == []


def test_a_failed_start_is_sticky_for_later_candidates(tailoring, monkeypatch, tmp_path):
    """Once it failed to come up, later candidates fail at once instead of re-paying the timeout."""
    fake = _FakeBlackboxEnv(healthy_from_start=False)
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    monkeypatch.setattr(tailoring, "ENV_LOG", tmp_path / "env_manager.log")
    spawned = []
    monkeypatch.setattr(tailoring.subprocess, "Popen", lambda *a, **k: spawned.append(a))

    for _ in range(3):
        with pytest.raises(RuntimeError, match="did not come up"):
            tailoring.ensure_env_service(timeout=5)
    assert len(spawned) == 1 and len(fake.wait_calls) == 1


def test_concurrent_rollouts_start_it_at_most_once(tailoring, monkeypatch, tmp_path):
    """Several threads calling ensure_env_service() concurrently must spawn exactly once."""
    fake = _FakeBlackboxEnv(healthy_from_start=False)
    monkeypatch.setitem(sys.modules, "blackbox_env", fake)
    monkeypatch.setattr(tailoring, "ENV_LOG", tmp_path / "env_manager.log")
    spawn_count = [0]
    lock = threading.Lock()

    def _popen(cmd, **kwargs):
        with lock:
            spawn_count[0] += 1
        fake.healthy = True
        return object()

    monkeypatch.setattr(tailoring.subprocess, "Popen", _popen)
    # ensure_env_service has no lock of its own (install() supplies one); callers here take the
    # module's existing _install_lock the same way install() does, to prove that lock suffices.
    errors = []

    def _worker():
        try:
            with tailoring._install_lock:
                tailoring.ensure_env_service(timeout=5)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert spawn_count[0] == 1


# --------------------------------------------------------------------------- model-source recording

def test_blackbox_adapter_records_fallback_source_and_warns_once(monkeypatch, caplog):
    mod = _load(BLACKBOX_DIR / "adapter.py", "adapter", monkeypatch)
    monkeypatch.delenv("TAU2_AGENT_MODEL", raising=False)
    monkeypatch.delenv("SPA_MODEL_NAME", raising=False)
    mod._agent_model_warned = False
    a = mod.Adapter.__new__(mod.Adapter)

    with caplog.at_level("WARNING", logger="tau2_sierra_blackbox_adapter"):
        model, source = a._resolve_agent_model()
        a._resolve_agent_model()  # second call: must not warn again

    assert model == mod.FALLBACK_MODEL
    assert source == "fallback"
    assert sum("falls back to" in r.message for r in caplog.records) == 1


def test_blackbox_adapter_prefers_explicit_env_over_fallback(monkeypatch):
    mod = _load(BLACKBOX_DIR / "adapter.py", "adapter", monkeypatch)
    monkeypatch.setenv("TAU2_AGENT_MODEL", "aws/claude-opus-5")
    monkeypatch.delenv("SPA_MODEL_NAME", raising=False)
    a = mod.Adapter.__new__(mod.Adapter)

    model, source = a._resolve_agent_model()

    assert model == "aws/claude-opus-5"
    assert source == "TAU2_AGENT_MODEL"


def test_blackbox_adapter_falls_back_to_spa_model_name(monkeypatch):
    mod = _load(BLACKBOX_DIR / "adapter.py", "adapter", monkeypatch)
    monkeypatch.delenv("TAU2_AGENT_MODEL", raising=False)
    monkeypatch.setenv("SPA_MODEL_NAME", "openai/aws/claude-opus-5")
    a = mod.Adapter.__new__(mod.Adapter)

    model, source = a._resolve_agent_model()

    assert source == "SPA_MODEL_NAME"


def test_direct_adapter_records_fallback_source_and_warns_once(monkeypatch, caplog):
    mod = _load(DIRECT_DIR / "adapter.py", "adapter_direct", monkeypatch)
    monkeypatch.delenv("TAU2_AGENT_MODEL", raising=False)
    monkeypatch.delenv("SPA_MODEL_NAME", raising=False)
    mod._agent_model_warned = False

    with caplog.at_level("WARNING", logger="tau2_sierra_direct_adapter"):
        model, source = mod._resolve_agent_model()
        mod._resolve_agent_model()  # second call: must not warn again

    assert model == mod.FALLBACK_MODEL
    assert source == "fallback"
    assert sum("falls back to" in r.message for r in caplog.records) == 1


def test_direct_adapter_prefers_explicit_env_over_fallback(monkeypatch):
    mod = _load(DIRECT_DIR / "adapter.py", "adapter_direct", monkeypatch)
    monkeypatch.setenv("TAU2_AGENT_MODEL", "aws/claude-opus-5")

    model, source = mod._resolve_agent_model()

    assert (model, source) == ("aws/claude-opus-5", "TAU2_AGENT_MODEL")


