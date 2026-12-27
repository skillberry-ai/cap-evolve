"""``--extra-dir`` makes one more folder writable, only for a row with ``extra_dir_flag`` (#1046).

codex runs with ``--sandbox workspace-write``, so its shell may write only under its cwd.
agent-optimize's agent works in ``<run>/work`` while its loop scripts write ``<run>/``, so the
host passes the run dir as ``--extra-dir`` and the codex row renders it as ``--add-dir``.
Every other row must keep the exact command it had.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUN = REPO / "skills" / "optimizers" / "run-optimizer" / "scripts" / "run.py"

sys.path.insert(0, str(RUN.parent))  # run.py imports its sibling _bootstrap
_spec = importlib.util.spec_from_file_location("run_optimizer_run", RUN)
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

CODEX = {"extra_dir_flag": "--add-dir {dir}", "offline": "false"}


def test_the_flag_is_rendered_once_per_dir_with_an_absolute_path(tmp_path):
    a, b = tmp_path / "a", tmp_path / "with space"
    assert run.extra_dir_args(CODEX, [a, b]) == [
        "--add-dir", str(a.resolve()), "--add-dir", str(b.resolve())]


def test_no_dirs_no_flag_or_offline_render_nothing(tmp_path):
    assert run.extra_dir_args(CODEX, []) == []
    assert run.extra_dir_args({}, [tmp_path]) == []
    assert run.extra_dir_args({"extra_dir_flag": ""}, [tmp_path]) == []
    assert run.extra_dir_args(dict(CODEX, offline="true"), [tmp_path]) == []


def test_only_codex_has_the_flag_in_the_registry():
    sys.path.insert(0, str(REPO / "core"))
    from cap_evolve.specfile import read_yaml
    reg = read_yaml((REPO / "skills" / "optimizers" / "registry.yaml").read_text())
    with_flag = sorted(k for k, v in reg.items() if isinstance(v, dict) and v.get("extra_dir_flag"))
    assert with_flag == ["codex"]


def _fake_cli(tmp_path: Path, name: str) -> Path:
    """A ``name`` on PATH that records its argv and exits 0."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / name
    exe.write_text(f"#!{sys.executable}\nimport json,sys\n"
                   f"open({str(tmp_path / 'argv.json')!r},'w').write(json.dumps(sys.argv[1:]))\n")
    exe.chmod(0o755)
    return bindir


def _run(tmp_path: Path, name: str, *extra: str) -> list[str]:
    bindir = _fake_cli(tmp_path, name)
    prompt = tmp_path / "p.md"
    prompt.write_text("hi")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
               OPENAI_API_KEY="x", CAPEVOLVE_SKILLS_DIR=str(REPO / "skills"))
    env.pop("CAPEVOLVE_OPTIMIZER_REGISTRY", None)
    subprocess.run([sys.executable, str(RUN), "--name", name, "--workdir", str(work),
                    "--prompt", str(prompt), *extra],
                   env=env, capture_output=True, text=True, timeout=60)
    return json.loads((tmp_path / "argv.json").read_text())


def test_run_optimizer_passes_add_dir_to_codex(tmp_path):
    run_dir = tmp_path / "run"
    argv = _run(tmp_path, "codex", "--extra-dir", str(run_dir))
    i = argv.index("--add-dir")
    assert argv[i + 1] == str(run_dir.resolve())
    assert "workspace-write" in argv


def test_run_optimizer_without_extra_dir_leaves_codex_unchanged(tmp_path):
    assert "--add-dir" not in _run(tmp_path, "codex")
