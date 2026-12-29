"""The human CLI surface: home screen, help, doctor, init, diff — plus the two
contracts that must not bend for any of them.

1. **stdout belongs to machines.** Chrome goes to stderr; only a command's actual
   payload (JSON, or the diff itself) reaches stdout.
2. **``--spec`` belongs to ``--project``.** A spec resolved relative to the cwd let
   ``cap-evolve run --project OTHER`` optimize a different project's capability while
   looking perfectly healthy — including, because the foreign spec said
   ``orchestration_mode: deterministic``, spawning a paid optimizer subprocess that
   should never have started.
"""

import io
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "core"
sys.path.insert(0, str(CORE))

_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def _run(*argv):
    """(rc, stdout, stderr) for one ``cap-evolve`` invocation, in-process."""
    from cap_evolve import cli
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


# ---- home screen / help -----------------------------------------------------

def test_no_args_prints_the_home_screen_to_stderr():
    rc, out, err = _run()
    assert rc == 0
    assert out == ""                        # stdout stays clean for machines
    assert "cap-evolve" in err and "Golden path" in err
    assert "cap-evolve init" in err and "cap-evolve run --tui" in err
    assert not _ANSI.search(err)            # captured stream is not a TTY


def test_help_for_a_command_lists_runnable_examples():
    rc, out, err = _run("help", "diff")
    assert rc == 0 and out == ""
    assert "cap-evolve diff --best" in err
    assert "usage" in err


def test_help_index_and_dash_h_agree():
    _, _, a = _run("help")
    _, _, b = _run("--help")
    assert a == b
    assert "inspect" in a and "set up" in a


def test_unknown_command_exits_2_and_shows_the_command_index():
    rc, out, err = _run("frobnicate")
    assert rc == 2 and out == ""
    assert "unknown command: frobnicate" in err
    assert "diff" in err and "doctor" in err


def test_every_command_answers_help_with_exit_0():
    from cap_evolve import branding
    for name in branding.COMMANDS:
        try:
            rc, _out, err = _run(name, "--help")
        except SystemExit as e:             # argparse-backed subcommands
            assert e.code == 0, name
            continue
        assert rc == 0, name
        assert err.strip(), name


def test_argparse_subcommands_show_examples_in_their_help():
    """``--help`` on a real subcommand carries the same examples as the catalog."""
    from cap_evolve import cli
    for name in ("run", "watch", "diff", "replay", "tail", "estimate", "dashboard"):
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                cli.main([name, "--help"])
        except SystemExit as e:
            assert e.code == 0, name
        text = out.getvalue()
        assert "examples:" in text, name
        assert cli._epilog(name).splitlines()[1].strip() in text, name


def test_version_stays_machine_readable():
    rc, out, _err = _run("version")
    assert rc == 0 and json.loads(out)["cap-evolve"]
    rc, out, _err = _run("--version")
    assert rc == 0 and json.loads(out)["cap-evolve"]


def test_algorithms_json_is_machine_readable():
    rc, out, _err = _run("algorithms", "--json")
    assert rc == 0
    assert "gepa" in json.loads(out)


# ---- the --spec / --project regression -------------------------------------

def _project(root: Path, name: str, mode: str) -> Path:
    proj = root / name / "project"
    proj.mkdir(parents=True)
    (proj / "capevolve.yaml").write_text(
        "algorithm_skill: hill-climb              # comment survives\n"
        f"orchestration_mode: {mode}\n"
        "optimizer_skill: mock\n"
        "capability_path: seed_capability\n"
        "max_iterations: 3\n", encoding="utf-8")
    return proj


def test_spec_defaults_relative_to_project_not_the_cwd(tmp_path, monkeypatch):
    """The exact bug: a decoy spec at the cwd default must never be read.

    A foreign spec does not merely point at the wrong files — it carries the wrong
    ``orchestration_mode``, which decides whether a paid optimizer subprocess is
    spawned at all. So this is checked on the resolver AND through ``--plan-only``.
    """
    from cap_evolve import cli

    decoy = _project(tmp_path, ".capevolve", "deterministic")
    real = _project(tmp_path, ".capevolve-agentopt", "agent")
    monkeypatch.chdir(tmp_path)

    path, err = cli._resolve_spec(None, str(real))
    assert err is None
    assert path == (real / "capevolve.yaml").resolve()
    assert path != (decoy / "capevolve.yaml").resolve()

    rc, out, _err = _run("run", "--project", str(real), "--dashboard", "off",
                         "--plan-only")
    assert rc == 0
    plan = json.loads(out)
    assert plan["spec_path"] == str((real / "capevolve.yaml").resolve())
    assert plan["orchestration_mode"] == "agent"       # NOT the decoy's deterministic
    assert "<handoff" in " ".join(plan["sequence"])    # so no optimizer is spawned


def test_spec_outside_the_project_is_refused_naming_both_paths(tmp_path):
    from cap_evolve import cli
    a = _project(tmp_path, "a", "deterministic")
    b = _project(tmp_path, "b", "agent")
    path, err = cli._resolve_spec(str(b / "capevolve.yaml"), str(a))
    assert path is None
    assert "outside" in err["error"]
    assert str(a.resolve()) in err["project"] and str(b.resolve()) in err["spec"]
    assert err["fix"].startswith("cap-evolve run --project")

    rc, out, err_text = _run("run", "--project", str(a), "--dashboard", "off",
                             "--spec", str(b / "capevolve.yaml"))
    assert rc == 1
    assert json.loads(out)["step"] == "spec"
    assert "→ cap-evolve run --project" in err_text     # actionable next command


def test_missing_spec_names_the_command_that_creates_it(tmp_path):
    from cap_evolve import cli
    path, err = cli._resolve_spec(None, str(tmp_path / "nothing"))
    assert path is None
    assert "no spec at" in err["error"]
    assert err["fix"].startswith("cap-evolve init")


def test_run_and_estimate_report_a_missing_spec_the_same_way(tmp_path):
    """Both commands share one find-and-read-the-spec helper: same error, same output."""
    proj = str(tmp_path / "nothing")
    rc_run, out_run, err_run = _run("run", "--project", proj, "--dashboard", "off")
    rc_est, out_est, err_est = _run("estimate", "--project", proj)
    assert rc_run == rc_est == 1
    assert json.loads(out_run) == json.loads(out_est)
    assert json.loads(out_run)["step"] == "spec"
    assert "no spec at" in err_run and err_run == err_est
    assert "→ cap-evolve init" in err_run


def _assert_clean_spec_error(rc, out, err, words):
    assert rc == 1
    payload = json.loads(out)
    assert payload["step"] == "spec" and words in payload["error"]
    assert "→ " in err and "Traceback" not in out + err


def test_spec_that_is_a_folder_fails_cleanly_for_run_and_estimate(tmp_path):
    proj = _project(tmp_path, "a", "deterministic")
    (proj / "sub").mkdir()
    for argv in (("run", "--dashboard", "off"), ("estimate",)):
        rc, out, err = _run(*argv, "--project", str(proj), "--spec", "sub")
        _assert_clean_spec_error(rc, out, err, "not a file")
        assert "capevolve.yaml" in err


def test_spec_that_is_not_utf8_fails_cleanly(tmp_path):
    proj = _project(tmp_path, "a", "deterministic")
    (proj / "capevolve.yaml").write_bytes(b"algorithm_skill: \xff\xfe bad\n")
    rc, out, err = _run("estimate", "--project", str(proj))
    _assert_clean_spec_error(rc, out, err, "not UTF-8")
    assert "→ save the spec as UTF-8" in err


def test_load_spec_reports_an_unreadable_path(tmp_path):
    from cap_evolve import cli
    spec, err = cli._load_spec(tmp_path, str(tmp_path))
    assert spec is None and err["step"] == "spec" and str(tmp_path) in err["error"]
    assert "is unreadable" in err["error"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="root can read a chmod 000 file")
def test_spec_without_read_permission_fails_cleanly(tmp_path):
    proj = _project(tmp_path, "a", "deterministic")
    spec = proj / "capevolve.yaml"
    spec.chmod(0)
    try:
        for argv in (("run", "--dashboard", "off"), ("estimate",)):
            rc, out, err = _run(*argv, "--project", str(proj))
            _assert_clean_spec_error(rc, out, err, "is unreadable")
            assert str(spec) in err and "→ point --spec at a readable" in err
    finally:
        spec.chmod(0o644)


def test_relative_spec_resolves_under_project_for_run_and_estimate(tmp_path, monkeypatch):
    """``--spec capevolve.yaml`` means ``<project>/capevolve.yaml``, not ``<cwd>/...``."""
    from cap_evolve import cli
    proj = _project(tmp_path, "work", "agent")
    monkeypatch.chdir(tmp_path)                 # no capevolve.yaml here
    rel_proj = str(proj.relative_to(tmp_path))

    path, err = cli._resolve_spec("capevolve.yaml", rel_proj)
    assert err is None and path == (proj / "capevolve.yaml").resolve()

    rc, out, _e = _run("run", "--project", rel_proj, "--spec", "capevolve.yaml",
                       "--dashboard", "off", "--plan-only")
    assert rc == 0
    assert json.loads(out)["spec_path"] == str((proj / "capevolve.yaml").resolve())

    rc, out, err_text = _run("estimate", "--project", rel_proj, "--spec", "capevolve.yaml")
    assert "no spec at" not in out + err_text and "outside" not in out + err_text


def test_absolute_and_cwd_relative_spec_still_work(tmp_path, monkeypatch):
    from cap_evolve import cli
    proj = _project(tmp_path, "work", "agent")
    monkeypatch.chdir(tmp_path)
    rel_proj = str(proj.relative_to(tmp_path))
    want = (proj / "capevolve.yaml").resolve()
    path, err = cli._resolve_spec(str(proj / "capevolve.yaml"), rel_proj)
    assert err is None and path == want
    # the older documented spelling, relative to the cwd, still lands in the project
    path, err = cli._resolve_spec(f"{rel_proj}/capevolve.yaml", rel_proj)
    assert err is None and path == want


def test_cwd_relative_spec_in_another_project_says_outside_project(tmp_path, monkeypatch):
    from cap_evolve import cli
    mine = _project(tmp_path, "mine", "agent")
    other = _project(tmp_path, "other", "agent")
    monkeypatch.chdir(tmp_path)
    rel_other = str((other / "capevolve.yaml").relative_to(tmp_path))
    (mine / "capevolve.yaml").rename(mine / "kept.yaml")  # so <mine>/<rel_other> is missing
    path, err = cli._resolve_spec(rel_other, str(mine))
    assert path is None
    assert "outside --project" in err["error"] and str(other / "capevolve.yaml") in err["error"]
    assert f"--project {other}" in err["fix"]


def test_estimate_fix_hints_name_estimate(tmp_path):
    a = _project(tmp_path, "a", "deterministic")
    b = _project(tmp_path, "b", "agent")
    rc, _out, err_text = _run("estimate", "--project", str(a), "--spec", "missing.yaml")
    assert rc == 1 and "no spec at" in err_text
    assert "→ cap-evolve estimate --project" in err_text
    rc, _out, err_text = _run("estimate", "--project", str(a), "--spec", str(b / "capevolve.yaml"))
    assert rc == 1 and "outside" in err_text
    assert "→ cap-evolve estimate --project" in err_text


# ---- doctor ----------------------------------------------------------------

def test_doctor_reports_a_missing_spec_with_its_fix(tmp_path):
    rc, out, err = _run("doctor", "--project", str(tmp_path / "absent"), "--json")
    assert rc == 1
    rep = json.loads(out)
    assert rep["ok"] is False
    row = rep["checks"][0]
    assert row["name"] == "spec" and row["status"] == "fail"
    assert row["fix"].startswith("cap-evolve init")
    assert err == ""


def test_doctor_human_output_shows_every_fix_as_a_command(tmp_path):
    proj = _project(tmp_path, ".capevolve", "deterministic")
    rc, out, err = _run("doctor", "--project", str(proj))
    assert rc == 1                       # no adapter → blocking
    assert out == ""
    assert "readiness check" in err
    assert "adapter" in err and "capability" in err
    # every blocking row offers a command to run next
    assert "→ " in err


def test_doctor_flags_an_agent_algorithm_in_deterministic_mode(tmp_path):
    from cap_evolve.cli import _doctor_checks
    proj = _project(tmp_path, ".capevolve", "deterministic")
    (proj / "capevolve.yaml").write_text(
        "algorithm_skill: agent-optimize\norchestration_mode: deterministic\n"
        "optimizer_skill: mock\n", encoding="utf-8")
    rows = {r["name"]: r for r in _doctor_checks(proj)}
    assert rows["algorithm"]["status"] == "fail"
    assert "agent-driven" in rows["algorithm"]["detail"]


def test_doctor_warns_that_reserved_metric_keys_have_no_effect(tmp_path):
    """metric_primary / metrics_display / metric_directions are reserved: doctor
    warns (never fails) when one is set, and is silent for the plain scaffold."""
    from cap_evolve.cli import _doctor_checks
    proj = tmp_path / ".capevolve" / "project"
    rc, _out, err = _run("init", "--project", str(proj), "--algorithm", "gepa",
                         "--optimizer", "mock", "--yes")
    assert rc == 0, err
    assert not [r for r in _doctor_checks(proj) if r["name"] == "metrics"]

    spec = proj / "capevolve.yaml"
    plain = spec.read_text(encoding="utf-8")
    # null / ~ (bare or quoted as strings) count as blank: no warning row.
    for blank in ("null", "~", '"null"', "'~'", '" null "'):
        spec.write_text(plain.replace('metric_primary: ""', f"metric_primary: {blank}"),
                        encoding="utf-8")
        assert not [r for r in _doctor_checks(proj) if r["name"] == "metrics"], blank
    spec.write_text(plain, encoding="utf-8")

    spec.write_text(spec.read_text(encoding="utf-8").replace(
        'metric_primary: ""', "metric_primary: accuracy"), encoding="utf-8")
    rows = [r for r in _doctor_checks(proj) if r["name"] == "metrics"]
    assert len(rows) == 1 and rows[0]["status"] == "warn"
    assert "metric_primary" in rows[0]["detail"] and "no effect" in rows[0]["detail"]
    assert "primary" in rows[0]["detail"]
    assert "metric_primary has no effect" in rows[0]["detail"]
    assert not [r for r in _doctor_checks(proj)
                if r["status"] == "fail" and "metric" in r["detail"]]

    # Two keys set: one row naming both, with plural grammar.
    spec.write_text(spec.read_text(encoding="utf-8").replace(
        "metrics_display: []", "metrics_display: [accuracy]"), encoding="utf-8")
    rows = [r for r in _doctor_checks(proj) if r["name"] == "metrics"]
    assert len(rows) == 1 and rows[0]["status"] == "warn"
    assert "metric_primary, metrics_display have no effect" in rows[0]["detail"]


# ---- init ------------------------------------------------------------------

def test_init_writes_a_spec_with_the_chosen_algorithm(tmp_path):
    proj = tmp_path / ".capevolve" / "project"
    rc, out, err = _run("init", "--project", str(proj), "--algorithm", "gepa",
                        "--optimizer", "mock", "--yes")
    assert rc == 0 and out == ""
    text = (proj / "capevolve.yaml").read_text(encoding="utf-8")
    assert "algorithm_skill: gepa" in text
    assert "optimizer_skill: mock" in text
    assert "orchestration_mode: deterministic" in text
    assert "cap-evolve doctor" in err          # tells you the next step
    # and the spec it wrote is the one a run would pick up
    from cap_evolve import cli
    path, e = cli._resolve_spec(None, str(proj))
    assert e is None and path == (proj / "capevolve.yaml").resolve()


def test_init_selects_agent_mode_for_an_agent_driven_algorithm(tmp_path):
    proj = tmp_path / ".capevolve" / "project"
    assert _run("init", "--project", str(proj), "--algorithm", "evograph", "--yes")[0] == 0
    text = (proj / "capevolve.yaml").read_text(encoding="utf-8")
    assert "algorithm_skill: evograph" in text
    assert "orchestration_mode: agent" in text


def test_init_writes_every_spec_line_algorithms_shows(tmp_path):
    """`cap-evolve algorithms` promises init writes the shown lines -- all of them."""
    from cap_evolve.cli import _doctor_checks
    from cap_evolve.specfile import read_yaml  # core has no yaml dependency; CI has no PyYAML
    want = {
        "gepa": {"max_metric_calls": 200,
                 "algorithm_args": "--minibatch-size 4 --component-selector round_robin"},
        "skillopt": {"algorithm_args": "--epochs 6 --lr-schedule cosine"},
        "agent-optimize": {"orchestration_mode": "agent", "stop_condition":
                           "stop when val gains stall for 3 rounds or $20 is spent"},
        "hill-climb": {"algorithm_focus": "all"},
    }
    base = tmp_path / "base"
    assert _run("init", "--project", str(base / "p"), "--yes")[0] == 0
    base_fails = {r["name"] for r in _doctor_checks(base / "p") if r["status"] == "fail"}
    for name, keys in want.items():
        proj = tmp_path / name / "p"
        rc, _out, err = _run("init", "--project", str(proj), "--algorithm", name, "--yes")
        assert rc == 0, err
        spec = read_yaml((proj / "capevolve.yaml").read_text(encoding="utf-8"))
        assert spec["algorithm_skill"] == name
        for k, v in keys.items():
            assert spec[k] == v, (name, k)
        fails = {r["name"] for r in _doctor_checks(proj) if r["status"] == "fail"}
        assert fails <= base_fails, (name, fails - base_fails)


def test_init_refuses_to_clobber_an_existing_spec(tmp_path):
    proj = tmp_path / ".capevolve" / "project"
    assert _run("init", "--project", str(proj), "--yes")[0] == 0
    rc, _out, err = _run("init", "--project", str(proj), "--yes")
    assert rc == 1
    assert "already exists" in err and "--force" in err


def test_init_force_resets_only_the_spec(tmp_path):
    proj = tmp_path / ".capevolve" / "project"
    assert _run("init", "--project", str(proj), "--yes")[0] == 0
    spec, adapter, pmd = (proj / "capevolve.yaml", proj / "adapters" / "adapter.py",
                          proj / "PROJECT.md")
    fresh_spec = spec.read_text(encoding="utf-8")
    spec.write_text(fresh_spec + "\nmy_edit: 1\n", encoding="utf-8")
    adapter.write_text("# my adapter\n", encoding="utf-8")
    pmd.write_text("# my project\n", encoding="utf-8")
    assert _run("init", "--project", str(proj), "--yes", "--force")[0] == 0
    assert spec.read_text(encoding="utf-8") == fresh_spec      # reset to template
    assert adapter.read_text(encoding="utf-8") == "# my adapter\n"   # kept
    assert pmd.read_text(encoding="utf-8") == "# my project\n"       # kept


def test_set_spec_key_preserves_comments_and_appends_missing_keys():
    from cap_evolve.cli import _set_spec_key
    src = "algorithm_skill: hill-climb   # pick one\nother: 1\n"
    out = _set_spec_key(src, "algorithm_skill", "gepa")
    assert "algorithm_skill: gepa  # pick one" in out
    assert "other: 1" in out
    assert "new_key: v" in _set_spec_key(src, "new_key", "v")
    # a commented-out line is not the key
    commented = _set_spec_key("# algorithm_skill: x\n", "algorithm_skill", "gepa")
    assert "# algorithm_skill: x" in commented          # left alone
    assert "\nalgorithm_skill: gepa" in commented       # real key appended


# ---- diff ------------------------------------------------------------------

def _run_dir(tmp_path) -> Path:
    root = tmp_path / ".capevolve" / "run_t"
    (root / "candidates" / "seed").mkdir(parents=True)
    (root / "candidates" / "c1").mkdir(parents=True)
    (root / "candidates" / "seed" / "p.txt").write_text("one\n", encoding="utf-8")
    (root / "candidates" / "c1" / "p.txt").write_text("one\ntwo\n", encoding="utf-8")
    (root / "events.jsonl").write_text(json.dumps(
        {"kind": "step", "candidate": "c1", "parent": "seed", "accept": True}) + "\n",
        encoding="utf-8")
    (root / "final.json").write_text(json.dumps({"best_id": "c1"}), encoding="utf-8")
    return root


def test_diff_puts_the_diff_on_stdout_and_the_header_on_stderr(tmp_path):
    root = _run_dir(tmp_path)
    rc, out, err = _run("diff", "c1", "--run-dir", str(root), "--no-color")
    assert rc == 0
    assert "+ two" in out.replace("+  two", "+ two")
    assert "p.txt" in out
    assert "parent seed → c1" in err        # which two snapshots: chrome
    assert not _ANSI.search(out)


def test_diff_best_compares_seed_to_the_winner(tmp_path):
    root = _run_dir(tmp_path)
    rc, out, err = _run("diff", "--best", "--run-dir", str(root), "--no-color")
    assert rc == 0 and "two" in out
    assert "seed → best" in err


def test_diff_without_a_candidate_is_exit_2_and_lists_the_candidates(tmp_path):
    root = _run_dir(tmp_path)
    rc, out, err = _run("diff", "--run-dir", str(root))
    assert rc == 2 and out == ""
    assert "name a candidate" in err
    assert "c1" in err and "seed" in err
    assert "cap-evolve diff --best" in err


def test_diff_on_a_run_without_snapshots_explains_itself(tmp_path):
    root = tmp_path / ".capevolve" / "run_t"
    root.mkdir(parents=True)
    (root / "events.jsonl").write_text("", encoding="utf-8")
    rc, _out, err = _run("diff", "ghost", "--run-dir", str(root))
    assert rc == 2
    assert "no snapshot for" in err
    assert "cap-evolve watch" in err        # what to do instead


def test_diff_best_on_a_missing_run_dir_says_no_such_run_dir(tmp_path):
    missing = tmp_path / "nope"
    rc, out, err = _run("diff", "--best", "--run-dir", str(missing))
    assert rc != 0 and out == ""
    assert f"no such run dir: {missing}" in err
    assert "no best candidate" not in err


def test_diff_candidate_on_a_missing_run_dir_says_no_such_run_dir(tmp_path):
    missing = tmp_path / "typo_run"
    rc, out, err = _run("diff", "cand_0003", "--run-dir", str(missing))
    assert rc != 0 and out == ""
    assert f"no such run dir: {missing}" in err
    assert "no snapshot for" not in err
    assert "cap-evolve watch" not in err    # no hint to wait on a run that isn't there


def test_replay_on_a_missing_run_dir_says_no_such_run_dir(tmp_path):
    missing = tmp_path / "typo_run"
    rc, out, err = _run("replay", str(missing), "--no-color")
    assert rc != 0 and out == ""
    assert f"no such run dir: {missing}" in err


def test_tail_and_watch_still_wait_for_a_not_yet_created_run_dir(tmp_path):
    # tail/watch may attach before `cap-evolve run` creates the dir: they wait
    # (here until a short idle timeout) instead of failing with "no such run dir".
    pending = tmp_path / "run_later"
    for cmd in ("tail", "watch"):
        rc, _out, err = _run(cmd, str(pending), "--idle-timeout", "0.2", "--no-color")
        assert rc == 3, (cmd, err)
        assert "no such run dir" not in err
        assert "waiting for" in err


def test_diff_stat_and_files_views(tmp_path):
    root = _run_dir(tmp_path)
    assert "1 file changed" in _run("diff", "c1", "--run-dir", str(root),
                                    "--stat", "--no-color")[1]
    assert "changed" in _run("diff", "c1", "--run-dir", str(root),
                             "--files", "--no-color")[1]


# ---- the stdout contract, end to end ---------------------------------------

def _toy_project(tmp_path: Path):
    """The zero-API toy_calc project (mock optimizer) + its env."""
    import os
    import shutil
    example = REPO / "benchmarks" / "toy" / "examples" / "calc"
    proj = tmp_path / ".capevolve" / "project"
    (proj / "adapters").mkdir(parents=True)
    shutil.copy(example / "adapter.py", proj / "adapters" / "adapter.py")
    shutil.copytree(example / "capability", tmp_path / "seed_capability")
    shutil.copy(REPO / "benchmarks" / "_scaffold" / "project" / "capevolve.yaml", proj / "capevolve.yaml")
    env = dict(os.environ)
    env.update(PYTHONPATH=str(CORE), CAPEVOLVE_CORE=str(CORE),
               CAPEVOLVE_SKILLS_DIR=str(REPO / "skills"),
               CAPEVOLVE_TOY_DATA=str(example),
               CAPEVOLVE_MOCK_SCRIPT=str(example / "mock_script.json"))
    return proj, env


def _real_run(tmp_path, ts, *extra):
    import subprocess
    proj, env = _toy_project(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "cap_evolve.cli", "run", "--project", str(proj),
         "--run-ts", ts, "--dashboard", "off", *extra],
        capture_output=True, text=True, env=env, timeout=600)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return proc


def test_run_tui_stdout_is_byte_identical_to_plain_run(tmp_path):
    """``--tui`` is a stderr-only feature: CI parses stdout as JSON either way."""
    plain = _real_run(tmp_path / "a", "t")
    tui = _real_run(tmp_path / "b", "t", "--tui", "--diff")
    # run_dir / dashboard are absolute, so the two projects' folders differ; mask them
    def norm(r, root):
        return r.stdout.replace(str(root.resolve()), "<ROOT>")
    assert json.loads(norm(plain, tmp_path / "a")) == json.loads(norm(tui, tmp_path / "b"))
    assert norm(plain, tmp_path / "a") == norm(tui, tmp_path / "b")
    assert not _ANSI.search(tui.stdout)


def test_run_echoes_and_records_the_resolved_spec(tmp_path):
    """A finished run must be able to say which spec produced it."""
    proc = _real_run(tmp_path, "t")
    proj = tmp_path / ".capevolve" / "project"
    assert f"spec: {proj / 'capevolve.yaml'}" in proc.stderr
    events = (tmp_path / ".capevolve" / "run_t" / "events.jsonl").read_text(
        encoding="utf-8")
    cfg = [json.loads(ln) for ln in events.splitlines()
           if ln.strip().startswith("{") and '"run_config"' in ln]
    assert cfg, "no run_config event — the run is not self-describing"
    assert cfg[0]["spec"] == str((proj / "capevolve.yaml").resolve())
    assert cfg[0]["algorithm"] and cfg[0]["orchestration_mode"] == "deterministic"


def test_diff_works_on_a_real_run(tmp_path):
    """The headline feature, against snapshots a real run actually wrote."""
    _real_run(tmp_path, "t")
    base = tmp_path / ".capevolve"
    rc, out, err = _run("diff", "--best", "--base", str(base), "--no-color")
    assert rc == 0, err
    assert "prompt.txt" in out
    assert "+" in out
    assert not _ANSI.search(out)


# ---- check accepts the same --project flag as every other subcommand --------

def test_check_accepts_project_as_a_flag_not_just_positionally(tmp_path):
    """``Path(argv[0])`` turned ``--project X`` into the literal path ``--project``, so
    the hard gate reported "no adapter" for a project whose adapter was right there —
    a false failure on the one command that is supposed to be trustworthy."""
    proj = tmp_path / ".capevolve" / "project"
    (proj / "adapters").mkdir(parents=True)
    rc_flag, out_flag, _ = _run("check", "--project", str(proj))
    rc_pos, out_pos, _ = _run("check", str(proj))
    rc_eq, out_eq, _ = _run("check", f"--project={proj}")
    assert rc_flag == rc_pos == rc_eq
    assert out_flag == out_pos == out_eq
    # and the reported problem is about the real project, never the literal flag
    assert "--project" not in out_flag


def test_check_rejects_an_unknown_option_instead_of_pathifying_it(tmp_path):
    rc, out, err = _run("check", "--bogus")
    assert rc == 2
    assert "--bogus" in err and out == ""


def test_check_flags_a_real_project_as_passing(tmp_path):
    """The gate must actually pass on a valid adapter (the regression above made every
    invocation look broken, which would have masked a real contract failure)."""
    proj = _project(tmp_path, ".capevolve", "deterministic")
    src = REPO / "benchmarks" / "toy" / "examples" / "calc" / "adapter.py"
    (proj / "adapters").mkdir(parents=True, exist_ok=True)
    (proj / "adapters" / "adapter.py").write_text(src.read_text(encoding="utf-8"),
                                                  encoding="utf-8")
    import os
    os.environ["CAPEVOLVE_TOY_DATA"] = str(REPO / "benchmarks" / "toy" / "examples" / "calc")
    rc, out, _ = _run("check", "--project", str(proj))
    assert json.loads(out)["ok"] is True, out
    assert rc == 0


def test_estimate_prices_must_come_together_be_finite_and_non_negative(tmp_path):
    import pytest
    proj = _project(tmp_path, "p", "deterministic")
    for bad, msg in ((["--price-in", "3"], "must be given together"),
                     (["--price-out", "3"], "must be given together"),
                     (["--price-in", "-5", "--price-out", "-5"], "must not be negative"),
                     (["--price-in", "3", "--price-out", "-1"], "must not be negative"),
                     (["--price-in", "nan", "--price-out", "3"], "must be a finite number"),
                     (["--price-in", "3", "--price-out", "inf"], "must be a finite number")):
        from cap_evolve import cli
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc, redirect_stderr(err), \
                redirect_stdout(io.StringIO()):
            cli.main(["estimate", "--project", str(proj), *bad])
        assert exc.value.code != 0
        assert msg in err.getvalue()
    # both valid prices still give a cost
    rc, out, _err = _run("estimate", "--project", str(proj), "--price-in", "3",
                         "--price-out", "15")
    assert rc == 0
    cost = json.loads(out)["cost_usd"]
    assert cost is not None and cost["expected"] >= 0


def test_non_numeric_spec_numbers_fail_cleanly_in_doctor_estimate_and_dry_run(tmp_path):
    """``max_iterations: ten`` used to crash estimate/run --dry-run/doctor with a
    ValueError traceback, and ``max_usd: five`` passed doctor as "ok"."""
    from cap_evolve.cli import _doctor_checks
    for line, key in (("max_iterations: ten", "max_iterations"),
                      ("max_usd: five", "max_usd"),
                      ("split_train: abc", "split_train"),
                      ("num_trials: -2", "num_trials")):
        proj = _project(tmp_path, key, "deterministic")
        spec = proj / "capevolve.yaml"
        text = spec.read_text(encoding="utf-8").replace("max_iterations: 3\n", "")
        spec.write_text(text + line + "\n", encoding="utf-8")

        rows = [r for r in _doctor_checks(proj) if r["status"] == "fail" and key in r["detail"]]
        assert rows, f"doctor did not FAIL on {line!r}"
        assert key in rows[0]["fix"]
        assert not any(r["status"] == "ok" and r["name"] == "budget" and key == "max_usd"
                       for r in _doctor_checks(proj))

        rc, out, err = _run("estimate", "--project", str(proj))
        assert rc == 1, out
        assert key in err and "Traceback" not in err
        assert json.loads(out)["problems"][0]["key"] == key

        rc, out, err = _run("run", "--project", str(proj), "--dry-run")
        assert rc == 1, out
        assert key in err and "Traceback" not in err


def test_a_bad_number_from_a_flag_names_the_flag_not_the_yaml(tmp_path):
    proj = _project(tmp_path, "flagnum", "deterministic")
    rc, out, err = _run("run", "--project", str(proj), "--dry-run", "--max-usd", "-1")
    assert rc == 1, out
    payload = json.loads(out)
    prob = payload["problems"][0]
    assert payload["error"] == "bad numbers in command-line flags"
    assert prob["key"] == "max_usd" and prob["flag"] == "--max-usd"
    assert prob["error"].startswith("--max-usd must be a number, 0 or more")
    assert "pass --max-usd" in prob["fix"] and "set max_usd" not in prob["fix"]
    assert "--max-usd must be a number" in err and "Traceback" not in err
    # the same bad value from the yaml still points at the yaml
    spec = proj / "capevolve.yaml"
    spec.write_text(spec.read_text(encoding="utf-8") + "max_usd: -1\n", encoding="utf-8")
    rc, out, err = _run("run", "--project", str(proj), "--dry-run")
    assert rc == 1
    assert "set max_usd" in json.loads(out)["problems"][0]["fix"]


def test_good_spec_numbers_still_pass(tmp_path):
    from cap_evolve.cli import _doctor_checks
    from cap_evolve.specfile import numeric_spec_errors
    proj = _project(tmp_path, "p", "deterministic")
    spec = proj / "capevolve.yaml"
    spec.write_text(spec.read_text(encoding="utf-8")
                    + "max_usd: 5.0\nnum_trials: 2\nsplit_train: 0.5\nsplit_seed: 0\n",
                    encoding="utf-8")
    assert not [r for r in _doctor_checks(proj) if r["name"] == "spec-numbers"]
    budget = [r for r in _doctor_checks(proj) if r["name"] == "budget"]
    assert budget and budget[0]["status"] == "ok"
    rc, out, _err = _run("estimate", "--project", str(proj))
    assert rc == 0 and "spec_summary" in json.loads(out)
    assert numeric_spec_errors({"max_iterations": None, "workers": 4}) == []
    assert numeric_spec_errors({"max_iterations": True})[0]["key"] == "max_iterations"
    assert numeric_spec_errors({"max_iterations": 2.5})[0]["key"] == "max_iterations"


def test_doctor_budget_matches_the_default_run_actually_uses(tmp_path):
    """#1090: an absent max_iterations must not make doctor warn "no cap set" when
    `run` (and `estimate`) will actually cap the run at the shared default (10)."""
    from cap_evolve.cli import _doctor_checks
    from cap_evolve.specfile import DEFAULT_MAX_ITERATIONS
    proj = _project(tmp_path, "p", "deterministic")
    spec = proj / "capevolve.yaml"
    text = spec.read_text(encoding="utf-8").replace("max_iterations: 3\n", "")
    assert "max_iterations" not in text
    spec.write_text(text, encoding="utf-8")

    budget = [r for r in _doctor_checks(proj) if r["name"] == "budget"]
    assert budget, "no budget row"
    assert budget[0]["status"] == "ok", budget[0]
    assert str(DEFAULT_MAX_ITERATIONS) in budget[0]["detail"]

    rc, out, _err = _run("estimate", "--project", str(proj))
    assert rc == 0
    assert json.loads(out)["spec_summary"]["max_iterations"] == DEFAULT_MAX_ITERATIONS

    rc, out, _err = _run("run", "--project", str(proj), "--plan-only")
    assert rc == 0
    assert json.loads(out)["budget"]["max_iterations"] == DEFAULT_MAX_ITERATIONS


def test_no_stray_max_iterations_default_outside_the_shared_constant():
    """#1090 drift guard: every ``spec.get("max_iterations", N)`` in core/ and skills/
    must read the shared default, not a private literal copy of it (that's exactly how
    doctor and run disagreed before)."""
    pattern = re.compile(r'get\(\s*["\']max_iterations["\']\s*,\s*[0-9]')
    hits = []
    for base in (REPO / "core", REPO / "skills"):
        for path in base.rglob("*.py"):
            if "/tests/" in path.as_posix() or path.name.startswith("test_"):
                continue
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path}:{i}: {line.strip()}")
    assert not hits, "hardcoded max_iterations default, use specfile.DEFAULT_MAX_ITERATIONS:\n" + "\n".join(hits)


def test_init_finds_the_packaged_template_without_a_clone(tmp_path, monkeypatch):
    import shutil
    from cap_evolve import cli as cli_mod
    fake = tmp_path / "site" / "cap_evolve"
    fake.mkdir(parents=True)
    shutil.copy(cli_mod.__file__, fake / "cli.py")
    shutil.copytree(Path(cli_mod.__file__).parent / "_scaffold", fake / "_scaffold")
    monkeypatch.setattr(cli_mod, "__file__", str(fake / "cli.py"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    rc = cli_mod._cmd_init(["--yes", "--optimizer", "mock"])
    assert rc == 0
    proj = work / ".capevolve" / "project"
    for n in ("capevolve.yaml", "PROJECT.md", "adapters", "optimizer"):
        assert (proj / n).exists(), n


def test_packaged_scaffold_matches_the_repo_scaffold():
    import filecmp
    from cap_evolve import cli as cli_mod
    a = Path(cli_mod.__file__).parent / "_scaffold" / "project"
    b = Path(cli_mod.__file__).resolve().parents[2] / "benchmarks" / "_scaffold" / "project"
    def walk(d):
        return sorted(str(p.relative_to(d)) for p in d.rglob("*")
                      if p.is_file() and "__pycache__" not in p.parts)
    fix = f"re-sync: cp -R {b}/. {a}/   (benchmarks/_scaffold/project is the source)"
    assert walk(a) == walk(b), f"file lists differ; {fix}"
    differ = [r for r in walk(a) if not filecmp.cmp(a / r, b / r, shallow=False)]
    assert not differ, f"{differ} differ; {fix}"


def _fake_install(tmp_path, monkeypatch):
    import shutil
    from cap_evolve import cli as cli_mod
    fake = tmp_path / "site" / "cap_evolve"
    fake.mkdir(parents=True)
    shutil.copy(cli_mod.__file__, fake / "cli.py")
    shutil.copytree(Path(cli_mod.__file__).parent / "_scaffold", fake / "_scaffold",
                    ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(cli_mod, "__file__", str(fake / "cli.py"))
    return cli_mod, fake


def test_init_ignores_a_stray_template_in_a_parent_folder(tmp_path, monkeypatch):
    cli_mod, _fake = _fake_install(tmp_path, monkeypatch)
    stray = tmp_path / "old" / "benchmarks" / "_scaffold" / "project"
    stray.mkdir(parents=True)
    (stray / "capevolve.yaml").write_text("STRAY\n", encoding="utf-8")
    work = tmp_path / "old" / "sub" / "work"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)
    assert cli_mod._cmd_init(["--yes", "--optimizer", "mock"]) == 0
    proj = work / ".capevolve" / "project"
    assert (proj / "adapters" / "adapter.py").exists()
    assert "STRAY" not in (proj / "capevolve.yaml").read_text(encoding="utf-8")


def test_init_does_not_copy_pycache(tmp_path, monkeypatch):
    cli_mod, fake = _fake_install(tmp_path, monkeypatch)
    cache = fake / "_scaffold" / "project" / "adapters" / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"\0")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    assert cli_mod._cmd_init(["--yes", "--optimizer", "mock"]) == 0
    proj = work / ".capevolve" / "project"
    assert (proj / "adapters" / "adapter.py").exists()
    assert not list(proj.rglob("__pycache__"))


def test_drift_test_survives_an_imported_template_adapter():
    import importlib.util
    from cap_evolve import cli as cli_mod
    a = Path(cli_mod.__file__).parent / "_scaffold" / "project" / "adapters" / "adapter.py"
    spec = importlib.util.spec_from_file_location("_tpl_adapter", a)
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    test_packaged_scaffold_matches_the_repo_scaffold()


def test_every_scaffold_file_matches_a_package_data_glob():
    tomllib = pytest.importorskip("tomllib")
    from cap_evolve import cli as cli_mod
    pkg = Path(cli_mod.__file__).parent
    pyproject = pkg.parents[0] / "pyproject.toml"
    globs = tomllib.loads(pyproject.read_text(encoding="utf-8")
                          )["tool"]["setuptools"]["package-data"]["cap_evolve"]
    root = pkg / "_scaffold" / "project"
    files = [str(p.relative_to(pkg)) for p in root.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts]
    assert files
    # setuptools expands package-data with glob.glob(recursive=True), so use it as the oracle:
    # `*` never crosses a `/`, and it skips dot-files.
    import glob
    shipped = {str(Path(m).relative_to(pkg)) for g in globs
               for m in glob.glob(str(pkg / g), recursive=True)}
    missing = [f for f in files if f not in shipped]
    assert not missing, f"not in the wheel (add a package-data glob): {missing}"


def test_template_not_found_hint_names_no_pypi_package():
    import inspect
    from cap_evolve import cli as cli_mod
    src = inspect.getsource(cli_mod)
    assert "install --force-reinstall cap-evolve" not in src
    assert "pip install --force-reinstall ./core" in src
