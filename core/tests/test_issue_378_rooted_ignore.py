"""Regression (#378): ignore-lists must match only at the candidate root, not by basename
anywhere in the tree. A capability that nests a file/dir sharing a name with injected
read-context (AGENTS.md, .claude/) was silently dropped from the content hash, the GEPA
component list, and the candidate snapshot."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cap_evolve import Budget, RunDir, gepa, hash_candidate_dir  # noqa: E402
from cap_evolve.types import is_noncapability_path  # noqa: E402


def _cap_with_nested_collisions(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "policy.md").write_text("be nice")
    # A capability file nested under a subdir, sharing a basename with a root-level
    # non-capability file (AGENTS.md is only injected AT the candidate root).
    sub = d / "policy"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("capability content, not injected context")
    # A capability subtree nested under a dir name that collides with an injected dir
    # (.claude is only injected AT the candidate root).
    nested_claude = d / "skill" / ".claude" / "notes.md"
    nested_claude.parent.mkdir(parents=True)
    nested_claude.write_text("capability content under a nested .claude/")
    return d


def test_is_noncapability_path_is_rooted():
    assert is_noncapability_path(Path("AGENTS.md"))        # root file: injected
    assert not is_noncapability_path(Path("policy/AGENTS.md"))  # nested: capability's own
    assert is_noncapability_path(Path(".claude/skills/x.md"))        # root dir: injected
    assert not is_noncapability_path(Path("skill/.claude/notes.md"))  # nested: capability's own


def test_hash_candidate_dir_keeps_nested_collisions(tmp_path):
    cap = _cap_with_nested_collisions(tmp_path / "cand")
    h_before = hash_candidate_dir(cap)
    (cap / "policy" / "AGENTS.md").write_text("edited")
    assert hash_candidate_dir(cap) != h_before, "edit to a nested AGENTS.md must change the hash"


def test_gepa_components_includes_nested_collisions(tmp_path):
    cap = _cap_with_nested_collisions(tmp_path / "cand")
    comps = set(gepa._components(cap))
    assert "policy/AGENTS.md" in comps
    assert "skill/.claude/notes.md" in comps


def test_snapshot_keeps_nested_collisions(tmp_path):
    rd = RunDir.create(tmp_path / ".capevolve", ts="i378", budget=Budget(max_iterations=1))
    cap = _cap_with_nested_collisions(tmp_path / "work")
    (cap / "AGENTS.md").write_text("root-level, genuinely injected")  # must still be dropped
    dst = rd.snapshot("cand1", cap, ignore=("AGENTS.md", ".claude"))
    assert (dst / "policy" / "AGENTS.md").exists(), "nested AGENTS.md is capability content"
    assert (dst / "skill" / ".claude" / "notes.md").exists(), "nested .claude/ is capability content"
    assert not (dst / "AGENTS.md").exists(), "root-level AGENTS.md is still injected context"
