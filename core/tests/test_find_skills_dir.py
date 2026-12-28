"""``_find_skills_dir`` must skip a directory that is not actually a built skills
registry, not just one that exists.

A host's own ``.claude/skills/`` (or ``~/.claude/skills/``) can legitimately hold
skills unrelated to cap-evolve's own registry — editor/agent-UX skills with no
``_registry/manifest.json`` — and an ``is_dir()``-only check picked that candidate
over the real tree, then crashed downstream with "no manifest" (cap-evolve PR
#960's own ``.claude/skills/`` reproduced this against ``core/tests`` run from the
repo root).
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_candidate_without_manifest_is_never_returned(tmp_path, monkeypatch):
    """CAPEVOLVE_SKILLS_DIR unset, cwd has a manifest-less ./.claude/skills/: the
    real _find_skills_dir must fall through to the repo's own skills/, not return
    the manifest-less dir and crash later in _resolve_skills."""
    from cap_evolve import cli

    unrelated = tmp_path / ".claude" / "skills"
    unrelated.mkdir(parents=True)
    (unrelated / "some-dev-skill").mkdir()

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CAPEVOLVE_SKILLS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nonexistent-home"))

    found = cli._find_skills_dir()
    assert found != unrelated, "a directory with no _registry/manifest.json must never be picked"
    # Falls through to the repo's own skills/ (cli.py lives under <repo>/core/cap_evolve/).
    assert found == REPO / "skills"
    assert (found / "_registry" / "manifest.json").is_file()


def test_checkout_skills_dir_preferred_over_stale_home_copy(tmp_path, monkeypatch):
    """Running cli.py from this source checkout must prefer the checkout's own skills/ over
    a stale ~/.claude/skills copy (e.g. left by an old install.sh run) — issue #1089. Without
    the fix, the home-dir copy wins even though it has its own (stale) built manifest.json."""
    from cap_evolve import cli

    stale_home = tmp_path / "home"
    stale_skills = stale_home / ".claude" / "skills"
    (stale_skills / "_registry").mkdir(parents=True)
    (stale_skills / "_registry" / "manifest.json").write_text("{}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CAPEVOLVE_SKILLS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(stale_home))

    found = cli._find_skills_dir()
    assert found == REPO / "skills", (
        f"expected the checkout's own skills/ ({REPO / 'skills'}), got the stale home copy {found}"
    )


def test_project_local_claude_skills_wins_over_checkout(tmp_path, monkeypatch):
    """A built project-local ./.claude/skills (e.g. from `install.sh --link` for a dev/editable
    install) must still outrank the checkout's own skills/ — docs/INSTALL.md's destination
    precedence (`CAPEVOLVE_SKILLS_DIR` > `--host` mapping > `./.claude/skills` >
    `~/.claude/skills` > `~/.capevolve/skills`) must hold on the read side too."""
    from cap_evolve import cli

    project_local = tmp_path / ".claude" / "skills"
    (project_local / "_registry").mkdir(parents=True)
    (project_local / "_registry" / "manifest.json").write_text("{}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CAPEVOLVE_SKILLS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nonexistent-home"))

    found = cli._find_skills_dir()
    assert found is not None and Path(found).resolve() == project_local.resolve(), (
        f"expected the project-local ./.claude/skills ({project_local}), got {found}"
    )
