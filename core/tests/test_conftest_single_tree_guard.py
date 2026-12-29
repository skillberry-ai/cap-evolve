"""Regression test for #349: a second importable cap_evolve tree (e.g. an editable
install pointing at a different worktree/checkout) must be caught loudly by conftest,
not left to surface as a confusing downstream test failure (module-identity asserts,
monkeypatches that patch the wrong copy)."""
import os
import types

import pytest

import conftest


def test_matching_tree_is_not_a_mismatch(tmp_path):
    core_dir = str(tmp_path)
    same_tree = types.SimpleNamespace(__file__=os.path.join(core_dir, "cap_evolve", "__init__.py"))
    assert conftest._cap_evolve_tree_mismatch(core_dir, same_tree) is None


def test_second_tree_is_reported_with_both_paths(tmp_path):
    core_dir = str(tmp_path / "this_checkout" / "core")
    other_file = str(tmp_path / "other_checkout" / "core" / "cap_evolve" / "__init__.py")
    other_tree = types.SimpleNamespace(__file__=other_file)

    message = conftest._cap_evolve_tree_mismatch(core_dir, other_tree)

    assert message is not None
    assert os.path.dirname(other_file) in message
    assert os.path.join(core_dir, "cap_evolve") in message


def test_a_same_file_reached_by_a_differently_cased_path_is_not_a_mismatch(tmp_path):
    """On a case-insensitive filesystem (macOS APFS, Windows) the same cap_evolve package can be
    reached through a path that differs only in letter case (a differently-cased worktree name, a
    case-folding tool that wrote the editable-install .pth differently) — this is the SAME file, not
    a second tree, and must not be reported as a mismatch."""
    core_dir = tmp_path / "core"
    pkg_dir = core_dir / "cap_evolve"
    pkg_dir.mkdir(parents=True)
    init_file = pkg_dir / "__init__.py"
    init_file.write_text("")

    upper_variant = str(init_file).upper()
    if not os.path.exists(upper_variant) or not os.path.samefile(upper_variant, init_file):
        pytest.skip("filesystem is case-sensitive")

    same_tree_other_case = types.SimpleNamespace(__file__=upper_variant)
    assert conftest._cap_evolve_tree_mismatch(str(core_dir), same_tree_other_case) is None
