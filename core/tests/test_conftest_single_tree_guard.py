"""Regression test for #349: a second importable cap_evolve tree (e.g. an editable
install pointing at a different worktree/checkout) must be caught loudly by conftest,
not left to surface as a confusing downstream test failure (module-identity asserts,
monkeypatches that patch the wrong copy)."""
import os
import types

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
