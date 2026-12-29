"""Which candidate files a run may edit, from the spec's ``capabilities:``.

``capabilities:`` names what a run optimizes: ``[system-prompt]`` means the prompt and only the
prompt. A result is reported per capability, so an edit to another capability's files makes it
something other than what the spec declared.

Each capability declares the files it owns (``owns:`` in its ``meta.yaml``, fnmatch globs
relative to the capability root, the same matching ``protected_paths`` uses: ``*`` also
crosses ``/``). A candidate file is

* **in scope** when a SELECTED capability owns it — editable;
* **out of scope** when only a capability the spec did NOT select owns it — the optimizer is
  told, BEFORE its turn, that the file is read-only;
* **unclaimed** when no capability owns it. ``protected_paths`` covers those (reference
  sources, data models).

Nothing here changes a candidate. A candidate is the output of an optimizer turn the run has
already paid for, so it is measured as produced; an out-of-scope change is logged
(``capability_scope_violation``). A hard lock is ``protected_paths``.

A catch-all glob (``*`` or ``**``), as skill-package declares because its package is the whole
candidate, puts every file in scope when that capability is selected and claims no file when it
is not.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .types import NON_CAPABILITY_DIRS, NON_CAPABILITY_FILES

#: Patterns that mean "the whole candidate".
_CATCH_ALL = frozenset({"*", "**", "**/*"})

#: Root-level scratch the harness writes into every optimizer workdir. Never a capability's
#: file, whatever a glob says: the optimizer writes PROCESS.md and the others every iteration.
_SCRATCH_FILES = NON_CAPABILITY_FILES | {"hypothesis.json"}


def _is_capability(meta: Path) -> bool:
    return meta.is_file() and "component: capability" in meta.read_text(encoding="utf-8")


def capabilities_root() -> Path:
    """The folder holding ``<capability>/meta.yaml``: ``CAPEVOLVE_SKILLS_DIR`` if set, else the
    repo's own ``skills/``. Both layouts: ``<skills>/capabilities/<cap>`` (source checkout) and
    the flat ``<skills>/<cap>`` install.sh makes, like ``harness._skill_dir``. An installed tree
    does not sit next to this module, so a lookup relative to ``__file__`` alone finds none."""
    env = os.environ.get("CAPEVOLVE_SKILLS_DIR")
    roots = ([Path(env)] if env else []) + [Path(__file__).resolve().parents[2] / "skills"]
    for r in roots:
        if (r / "capabilities").is_dir():
            return r / "capabilities"
        if any(_is_capability(m) for m in r.glob("*/meta.yaml")):
            return r
    return roots[-1] / "capabilities"


def _parse_owns(meta_text: str) -> list[str] | None:
    """The ``owns:`` list from a meta.yaml, inline (``owns: [a, b]``) or block form.

    Parsed by hand like the ``summary:`` line next to it: core has no YAML dependency.
    ``None`` when the key is absent."""
    lines = meta_text.splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith("owns:"):
            continue
        rest = ln.split(":", 1)[1].split("#", 1)[0].strip()
        if rest.startswith("["):
            inner = rest.strip("[]")
            return [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
        out = []
        for nxt in lines[i + 1:]:
            s = nxt.strip()
            if not s.startswith("- "):
                break
            out.append(s[2:].split("#", 1)[0].strip().strip("'\""))
        return out
    return None


def default_owns(capability: str, root: Path | None = None) -> tuple[str, ...] | None:
    """A capability's own ``owns:`` globs; ``None`` when it declares none (unknown files)."""
    meta = (root or capabilities_root()) / capability / "meta.yaml"
    if not meta.is_file():
        return None
    got = _parse_owns(meta.read_text(encoding="utf-8"))
    return None if got is None else tuple(got)


def known_capabilities(root: Path | None = None) -> list[str]:
    r = root or capabilities_root()
    # a flat install keeps every skill side by side: list only the capabilities
    return sorted(p.name for p in r.iterdir() if _is_capability(p / "meta.yaml")) if r.is_dir() else []


@dataclass(frozen=True)
class Scope:
    """Which globs a run may edit (``allowed``) and which belong to unselected capabilities."""

    selected: tuple[str, ...]
    allowed: tuple[str, ...] = ()
    foreign: dict = field(default_factory=dict)   # unselected capability -> its globs
    everything: bool = False                       # a selected capability owns the whole candidate

    @property
    def active(self) -> bool:
        """False when there is nothing to enforce (no selection, a catch-all, or no foreign globs)."""
        return bool(self.selected) and not self.everything and any(self.foreign.values())

    def classify(self, rel: str) -> str:
        """``"in"``, ``"out"`` or ``"unclaimed"`` for a candidate-relative POSIX path."""
        if _is_scratch(rel):
            return "unclaimed"
        if self.everything or _match(rel, self.allowed):
            return "in"
        if any(_match(rel, g) for g in self.foreign.values()):
            return "out"
        return "unclaimed"

    def owners_of(self, rel: str) -> list[str]:
        """Every unselected capability that owns ``rel`` (tools and mcp-tool share ``tools/*``)."""
        return [cap for cap, globs in sorted(self.foreign.items()) if _match(rel, globs)]


def resolve(selected: Sequence[str], *, root: Path | None = None) -> Scope:
    """The scope for a spec's ``capabilities:`` (a list, or one comma-separated string)."""
    if isinstance(selected, str):
        selected = selected.split(",")
    sel = tuple(c.strip() for c in (selected or ()) if c and c.strip())
    allowed: list[str] = []
    everything = False
    for c in sel:
        globs = default_owns(c, root)
        if globs is None:
            # A selected capability that declares no files: we cannot tell its files from
            # anyone else's, so restricting would be a guess. Enforce nothing.
            everything = True
            continue
        if any(g in _CATCH_ALL for g in globs):
            everything = True
        allowed += [g for g in globs if g not in _CATCH_ALL]
    foreign: dict[str, tuple[str, ...]] = {}
    for c in known_capabilities(root):
        if c in sel:
            continue
        globs = default_owns(c, root) or ()
        globs = tuple(g for g in globs if g not in _CATCH_ALL)
        if globs:
            foreign[c] = globs
    return Scope(selected=sel, allowed=tuple(allowed), foreign=foreign, everything=everything)


def _match(rel: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(rel, p) for p in patterns)


def _is_scratch(rel: str) -> bool:
    top = rel.split("/", 1)[0]
    return rel in _SCRATCH_FILES or top in NON_CAPABILITY_DIRS or rel.endswith((".pyc", ".pyo"))


def _files(root: Path) -> dict[str, Path]:
    if not root.is_dir():
        return {}
    out = {}
    for p in root.rglob("*"):
        if p.is_file() or p.is_symlink():
            rel = p.relative_to(root).as_posix()
            if not _is_scratch(rel):
                out[rel] = p
    return out


def _same(a: Path, b: Path) -> bool:
    try:
        if a.is_symlink() or b.is_symlink():
            return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def changed_files(parent_dir: Path, cand_dir: Path) -> dict[str, str]:
    """``{rel: "added"|"modified"|"deleted"}`` between two candidate trees, scratch excluded."""
    pf, cf = _files(Path(parent_dir)), _files(Path(cand_dir))
    out = {}
    for rel in sorted(set(pf) | set(cf)):
        if rel not in pf:
            out[rel] = "added"
        elif rel not in cf:
            out[rel] = "deleted"
        elif not _same(pf[rel], cf[rel]):
            out[rel] = "modified"
    return out


def changed_protected(parent_dir: Path, cand_dir: Path, patterns: Sequence[str] | None) -> list[str]:
    """Candidate-relative paths changed between ``parent_dir`` and ``cand_dir`` that hit one of
    ``protected_paths``' ``patterns``.

    The one place to check a hard lock OUTSIDE :mod:`integrity`'s content-hash seal (a single
    Python call with no gap between the optimizer's turn and the check, so a live diff is the
    same guarantee, with no manifest to write) — callers should use this instead of
    reimplementing :func:`_match` against their own diff of :func:`changed_files`.
    """
    if not patterns:
        return []
    return sorted(rel for rel in changed_files(parent_dir, cand_dir) if _match(rel, patterns))


def out_of_scope(scope: Scope, parent_dir: Path, cand_dir: Path) -> list[dict]:
    """The candidate's changes to files only an unselected capability owns."""
    if not scope.active:
        return []
    return [{"path": rel, "change": how, "owners": scope.owners_of(rel)}
            for rel, how in changed_files(parent_dir, cand_dir).items()
            if scope.classify(rel) == "out"]


def log_violations(run_dir, candidate: str, capabilities, parent_dir: Path, cand_dir: Path) -> list[dict]:
    """Log a ``capability_scope_violation`` event for ``cand_dir``'s out-of-scope changes.

    Returns them (empty when the candidate stayed in scope). Changes nothing on disk."""
    scope = resolve(capabilities)
    hits = out_of_scope(scope, parent_dir, cand_dir)
    if hits:
        run_dir.log_event("capability_scope_violation", candidate=candidate,
                          capabilities=list(scope.selected),
                          files=hits[:50], n_files=len(hits))
    return hits


def candidate_files(root: Path) -> list[str]:
    """Candidate-relative POSIX paths of ``root``'s files, scratch excluded."""
    return sorted(_files(Path(root)))


def brief(scope: Scope, files: Sequence[str] | None = None) -> str:
    """The "what you may not change" block for an optimizer prompt; "" when nothing applies.

    With ``files`` (the candidate's paths) it names the concrete read-only files and says
    nothing when the candidate has none; without, it names the globs."""
    if not scope.active:
        return ""
    if files is not None:
        ro = [f for f in files if scope.classify(f) == "out"]
        if not ro:
            return ""
        listing = ", ".join(f"`{f}`" for f in ro[:20]) + (f" (+{len(ro) - 20} more)" if len(ro) > 20 else "")
        # name the owners' globs too: "do not create" must cover a file the parent lacks
        globs = sorted({g for f in ro for c in scope.owners_of(f) for g in scope.foreign[c]} - set(scope.allowed))
        listing += ", or any new file matching " + ", ".join(f"`{g}`" for g in globs)
    else:
        globs = sorted({g for gs in scope.foreign.values() for g in gs} - set(scope.allowed))
        if not globs:
            return ""
        listing = ", ".join(f"`{g}`" for g in globs)
    return ("## Read-only: files of capabilities this run does not optimize\n"
            f"This run optimizes only: {', '.join(scope.selected)}. These belong to another "
            f"capability and are read-only — do NOT create, edit or delete them: {listing}.\n"
            "Put every change in the files of the capabilities above; if a fix seems to need a "
            "read-only file, solve it in an editable one or say so in PROCESS.md instead. This "
            "overrides any guidance file (e.g. ./guidance/optimizer/) that suggests editing them.")


def protected_brief(patterns: Sequence[str] | None, files: Sequence[str] | None = None) -> str:
    """The "hard-locked, do not touch" block for ``protected_paths`` — a seal with no owning
    capability, content-hashed before the optimizer's turn and re-verified before anything is
    scored (unlike :func:`brief`'s read-only note: an edit here discards the WHOLE candidate as
    indecisive, not just a logged violation). ``""`` when ``patterns`` is empty/None.

    With ``files`` (the candidate's real paths) it names the concrete locked files when the
    candidate actually has any, ALWAYS also naming the raw globs: the seal voids a candidate for
    adding a NEW file that matches one of them, which no current file can show. Without ``files``
    it names the raw globs only.
    """
    if not patterns:
        return ""
    globs = ", ".join(f"`{p}`" for p in patterns)
    if files is not None:
        hit = sorted(f for f in files if _match(f, patterns))
        listing = (", ".join(f"`{f}`" for f in hit[:20])
                   + (f" (+{len(hit) - 20} more)" if len(hit) > 20 else "")
                   + ", or any new file matching ") if hit else ""
        listing += globs
    else:
        listing = globs
    return ("## Hard-locked: do not touch these at all\n"
            f"These paths are sealed for this run: {listing}. They are content-hashed before "
            "your turn and re-verified before anything is scored — ANY change (edit, delete, "
            "or a new file matching one of these globs) discards your WHOLE candidate: it is "
            "not scored, not a 0, simply void. Put every fix in the editable files above "
            "instead.")


def lineage_violations(run_dir, best_id: str | None = None) -> list[dict]:
    """``best_id``'s own out-of-scope changes against the seed — NOT a replay of every
    ``capability_scope_violation`` event any ancestor ever logged.

    An ancestor's violation can be reverted by a later child before ``best_id`` is reached: the
    event log would still show it, falsely warning about bytes the winner no longer carries (and
    double-counting a file two ancestors both touched). So this reads the event log only to learn
    which capabilities were ever flagged, then diffs the winner's real bytes against the seed with
    :func:`out_of_scope` — the same check :func:`log_violations` itself uses. Returns ``[]`` when
    there is no best_id, nothing was ever flagged, or the winner's bytes ended up in scope.
    """
    from . import eventstream

    best_id = best_id or getattr(run_dir, "best_id", None)
    if not best_id or best_id == "seed":
        return []
    events, _ = eventstream.read_new_events(run_dir.events_path, 0)
    capabilities = None
    for ev in events:
        if ev.get("kind") == "capability_scope_violation":
            capabilities = ev.get("capabilities") or capabilities
    if not capabilities:
        return []
    hits = out_of_scope(resolve(capabilities), run_dir.candidate_dir("seed"), run_dir.candidate_dir(best_id))
    if not hits:
        return []
    return [{"candidate": best_id, "files": hits[:50], "n_files": len(hits)}]
