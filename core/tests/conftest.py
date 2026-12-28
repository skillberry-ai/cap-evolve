"""Legacy spreadsheetbench unit tests build tiny fake datasets whose answer files sit inside DATA_DIR and
score them directly. Since #782 the adapter refuses that layout unless it is explicitly allowed, so default
the opt-out for the whole test session. test_spreadsheetbench_gold_isolation.py scrubs these variables and
tests the real defaults."""
import os

os.environ.setdefault("SPREADSHEETBENCH_AGENT_VIEW", "0")
os.environ.setdefault("SPREADSHEETBENCH_ALLOW_GOLD_IN_MOUNT", "1")


# Two cap_evolve trees can coexist in one pytest process: an editable install pointing at a
# different checkout (another worktree, a second clone, a stale build/) can win over this
# tree's own cap_evolve for imports. Tests that rely on module identity or monkeypatching then
# silently run against the wrong copy instead of failing (#349). Fail fast and name both paths.
_CORE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _cap_evolve_tree_mismatch(core_dir, cap_evolve_module):
    """None if `cap_evolve_module` was imported from `core_dir`'s cap_evolve package,
    else an actionable message naming both paths.

    Compares file identity (os.path.samefile), not path strings: on a case-insensitive
    filesystem (macOS APFS, Windows) the same file can be reached through differently-cased
    paths, and os.path.normcase is a no-op on POSIX, so a string/realpath compare would call
    that a mismatch. samefile needs both paths to exist; fall back to a plain comparison
    when either doesn't (this checkout's cap_evolve always exists under a real pytest run).
    """
    installed = os.path.dirname(os.path.abspath(cap_evolve_module.__file__))
    expected = os.path.join(core_dir, "cap_evolve")
    try:
        same = os.path.samefile(installed, expected)
    except OSError:
        same = os.path.realpath(installed) == os.path.realpath(expected)
    if same:
        return None
    installed = os.path.realpath(installed)
    expected = os.path.realpath(expected)
    return (
        f"cap_evolve resolves to {installed}, not this checkout's {expected}. Two cap_evolve "
        "trees are importable (e.g. an editable install from another worktree/checkout) and "
        "tests relying on module identity or monkeypatching will silently run against the "
        f"wrong copy. Fix: reinstall for this checkout (pip install -e {core_dir}) or run with "
        f"PYTHONPATH={core_dir} so this tree wins."
    )


try:
    import cap_evolve as _cap_evolve
except ImportError:
    pass
else:
    _mismatch = _cap_evolve_tree_mismatch(_CORE_DIR, _cap_evolve)
    if _mismatch:
        raise RuntimeError(_mismatch)


# Several test sessions can run at the same time on one machine (for example parallel checkouts of this
# repo). By default each pytest session deletes all but the newest 3 "pytest-N" folders under the shared
# pytest-of-<user> temp folder, so a newer session can delete the temp folders of one that is still
# running (seen as a random FileNotFoundError on a tmp_path file). Give each session its own temp folder
# instead, unless --basetemp was given. xdist workers get a subfolder of it from the main process.
import shutil
import tempfile

_OWN_BASETEMP = None


def pytest_configure(config):
    global _OWN_BASETEMP
    if hasattr(config, "workerinput") or config.option.basetemp:
        return
    _OWN_BASETEMP = tempfile.mkdtemp(prefix="cap-evolve-pytest-")
    config.option.basetemp = _OWN_BASETEMP


def pytest_unconfigure(config):
    if _OWN_BASETEMP:
        shutil.rmtree(_OWN_BASETEMP, ignore_errors=True)
