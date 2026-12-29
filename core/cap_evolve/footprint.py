"""Footprint detection — which val tasks an edit could causally have affected.

A candidate's edit touches a handful of named surfaces (a tool, a prompt section, a
function). The gate, though, measures its delta across EVERY val task, so every task the
edit cannot reach contributes pure measurement noise to the SE and buries the effect.
Measured on run_finalrun6 (7 candidates, 30 val tasks): SE(paired Δ) ran 0.022-0.035
while the real per-edit effects were 0.011-0.05, and the 7-way null-control replicate
spread (0.567-0.603) was statistically indistinguishable from the 7-way across-candidate
spread (0.570-0.607) — the measurement could not tell an edit from a re-measurement.

Restricting the delta vector to the tasks inside the edit's footprint is what fixes that:
a task the edit cannot reach has Δ=0 BY CONSTRUCTION, not by measurement, so it belongs
in the vector as a zero rather than as noise (see ``harness._paired_deltas``, which does
the zero-padding). The vector keeps its full LENGTH, so Δ̄ stays on the same SCALE as the
val reward — but be clear that this changes BOTH halves of the test: the SE stops being
dominated by tasks the edit never touched, and Δ̄ itself moves, because the out-of-footprint
deltas that used to be averaged in are now zeros. Δ̄ moving is not a side effect, it IS the
mechanism (the whole claim is that those deltas were noise and do not belong in the
average) — and it is also why under-inclusion is dangerous rather than merely weak: zeroing
a task that really regressed raises Δ̄ and lowers the SE at the same time, both pushing
toward accept. Hence the two rules in ``_close`` and ``in_footprint_tasks`` that make a
broadly-reaching edit unlocalizable instead of narrowly footprinted.

Both steps here are deliberately dumb and generic — no benchmark, capability, agent or
optimizer shape is assumed:

  * ``touched_symbols`` reads the NAMED SURFACES out of a unified diff (whatever
    ``harness._diff_capabilities`` produced for this candidate): definitions, calls, and
    ``"name": "…"`` declarations on the changed lines, ALWAYS together with the enclosing
    definition (an edit inside a body reaches everything that calls the body). Not "every
    identifier" — most changed lines in a real capability edit are docstring prose, and its
    words match every rollout in the split.
  * ``in_footprint_tasks`` asks, per task, whether any of those names appears anywhere in
    the persisted rollout record. One flat substring search over the serialized rollout,
    rather than a walk of some particular trace schema: ``Rollout.tool_calls`` is the
    framework's only cross-adapter contract for "what the agent called", and adapters
    legitimately leave it empty while putting the same names in their own trace shape
    (harbor's tau2 rollouts do exactly this). The flat search reads both and cares about
    neither. If ANY of the edit's surfaces reaches almost every task, the whole footprint is
    ABANDONED rather than that name dropped — the edit reaches almost everything, so there is
    no narrow footprint to be had. See ``_UBIQUITOUS_FRACTION``.

The search still OVER-includes, and that is the safe direction on purpose: over-including
gives back some of the noise the restriction removes, while under-including would zero out
a task the edit really did move and manufacture a gain out of a task that regressed. Every
failure mode degrades toward "no footprint", which callers read as "measure everything, as
before".

``footprint`` returns ``None`` — never a partial guess — whenever it cannot establish a
restriction worth applying: no diff, no surfaces, a diff so broad that its surface set is
meaningless, no rollouts on disk, a footprint that covers every task anyway, or — see
``touched_symbols``'s ``unlocalizable`` — a changed line that names no surface and sits
outside any enclosing definition. A caller that gets ``None`` falls back to the full delta
vector, so nothing breaks when footprint detection cannot determine a surface.

**A tool/function DESCRIPTION or DOCSTRING edit now falls back to the full vector (issue
#755).** A JSON tool schema's ``"description": "…"`` line, a module-level docstring, or any
other description/docstring prose edit names no code surface and, read on its own changed
line with no enclosing definition in the diff's context, has no enclosing definition to
vouch for its reach either — and unlike an ordinary docstring buried inside a function body
(which DOES carry its enclosing definition as its surface, see ``_ENCLOSING``), many tool
frameworks hand a function's or a tool's docstring/description straight to the model as
the text that drives TOOL SELECTION, so it can change which tasks route through which tool
regardless of which function it sits in. Treating it as localized to one function's callers
would be exactly the under-inclusion this module exists to prevent, so it is UNLOCALIZABLE:
the whole diff falls back to the full vector rather than mask anything.

A pure COMMENT-only changed line (``#``, ``//``, ``--``, ``/* … */``) is the one exception:
a comment cannot change behaviour by definition, so it is NEUTRAL — it neither contributes a
surface nor marks the diff unlocalizable, the same as a blank changed line. This is
FILE-AWARE, not "any line starting with that punctuation": ``#`` is a Markdown HEADING, and
``*``/``--`` can be a bullet or a rule line — in a ``.md``/``.txt``/prompt (extensionless)
capability file that punctuation is PROSE, not a comment, and prose is exactly what issue
#755 needed to stay unlocalizable. A review of the first fix (#755) found a bullet-point
policy line in a ``.md`` file ("``* Never confirm before refunding``") being read as a
neutral comment and masked again — the same defect, reopened by too broad a comment rule.
So comment-neutrality looks up the hunk's own file (from the diff's ``--- a/PATH`` /
``+++ b/PATH`` header) and applies only the comment syntax THAT file's extension actually
has (see ``_comment_style``); a hunk whose file cannot be determined, or whose extension is
not in the comment allow-list (markdown/prose/text/extensionless included), gets no
comment-neutral treatment — every line in it is judged exactly as before.

Measured on run_finalrun6's own rollouts (no new rollouts spent), with the safety rules in
``_close`` and ``in_footprint_tasks`` applied::

    cand_1  None    guard across all 6 write tools -> reaches everything -> full split
    cand_2  None    new batch tool wrapping cancel_reservation (26/30 tasks)
    cand_3  None    bundle of cand_1 + cand_2
    cand_4  None    re-measurement of cand_2, byte-identical
    cand_5  17/30   SE 0.0318 -> 0.0268
    cand_6  None    bundle of cand_2 + cand_5
    cand_7   4/30   SE 0.0346 -> 0.0113 (floored; see ``harness.paired_se_floor``)

Be honest about what that shows: on THIS run, five of seven edits reach the split broadly
enough that no restriction is available, and neither restricted verdict changes. The
mechanism earns its keep on genuinely narrow edits, and its real value here is that it
ABSTAINS instead of manufacturing confidence — an earlier revision of this module, which
took the enclosing definition only when a hunk named nothing else and dropped ubiquitous
symbols instead of abandoning, narrowed cand_7 to those 4 tasks at SE 0.0046 and ACCEPTED a
docstring-only edit on two flipped rollouts.

Note what stays unrestricted: the candidate's recorded ``val`` reward is still the mean over
the WHOLE split, and so is every number the report and the val curve publish. The footprint
narrows only the vector the significance test is computed from.
"""

from __future__ import annotations

import re
from pathlib import Path

#: NAMED SURFACES on a changed line, in three shapes — a definition (``def x`` / ``class X``
#: / ``function x``), a call (``x(``), and a declared name in a data file (``"name": "x"``,
#: which is how ``tools.json`` and most manifest formats spell a tool). Deliberately NOT
#: "every identifier": most changed lines in a real capability edit are docstring prose, and
#: the words in it ("cancelled", "flights", "upcoming", "user") match every rollout in the
#: split. Measured on run_finalrun6's cand_2 — a 1.7KB diff adding one tool — an
#: every-identifier extractor produced 67 symbols of which 60 were English; the surface
#: extractor produces the two that matter (``cancel_reservations``, ``cancel_reservation``).
#: NOTE the call arm has NO ``\s*`` before ``\(``. Prose puts a space before a parenthesis
#: ("more than one reservation cancelled (e.g. …)"); a call never does, in any language's
#: style. That one character is what stops docstring English from being read as a surface.
_SURFACE = re.compile(
    r"(?:\b(?:def|class|function|func|fn|sub|method)\s+([A-Za-z_][A-Za-z0-9_]{2,}))"
    r"|(?:\b([A-Za-z_][A-Za-z0-9_]{2,})\()"
    r"|(?:[\"']name[\"']\s*:\s*[\"']([^\"']{3,})[\"'])"
)

#: Definitions only, for the lines a hunk shows as CONTEXT rather than as changed — plus the
#: trailing section label on a ``@@`` header, which most diff tools fill with the enclosing
#: definition. An edit inside a function body (a docstring-only change, say) names no surface
#: on its own changed lines, and the enclosing definition IS its surface: run_finalrun6's
#: cand_7 rewrote one tool's docstring and would otherwise have had no footprint at all.
_ENCLOSING = re.compile(
    r"\b(?:def|class|function|func|fn|sub|method)\s+([A-Za-z_][A-Za-z0-9_]{2,})")

#: Unified-diff file header, exactly the shape ``harness._diff_capabilities`` writes
#: (``difflib.unified_diff(..., fromfile=f"a/{path}", tofile=f"b/{path}")``): ``--- a/PATH``
#: / ``+++ b/PATH``. Lets ``touched_symbols`` know which file each hunk belongs to, so
#: comment-neutrality (below) can be made FILE-AWARE instead of applying one syntax to every
#: language.
_FILE_HEADER = re.compile(r"^(?:\+\+\+|---)\s+(?:[ab]/)?(\S.*)$")

#: Comment syntax by file extension, deliberately a SHORT allow-list rather than "any line
#: starting with #/-- is a comment": the same punctuation is meaningful PROSE in a markup or
#: plain-text capability file. ``#`` in Markdown is a heading, ``*``/``-`` at the start of a
#: line is a bullet, and ``--`` can be a rule or just prose — none of those can be assumed
#: comment-and-therefore-inert the way ``#`` in a ``.py`` file can. So markdown/prose/text
#: extensions (``.md``, ``.txt``, ``.rst``) and extensionless files (a bare ``prompt`` file)
#: are deliberately ABSENT here and get no comment-neutral treatment at all — see
#: ``_comment_style``, which returns ``None`` for anything not listed (and for an unknown
#: file), and ``None`` means "do not treat ANY line in this hunk as a comment."
_HASH_COMMENT_EXTS = frozenset(
    ".py .sh .bash .zsh .yaml .yml .toml .rb .pl .pm .r .ini .cfg .conf .env .dockerfile"
    .split())
_C_COMMENT_EXTS = frozenset(
    ".js .jsx .mjs .cjs .ts .tsx .go .java .c .h .cpp .cc .hpp .cs .rs .swift .kt .kts "
    ".scala .php .css .scss .less .proto".split())
_SQL_COMMENT_EXTS = frozenset(".sql .lua".split())

#: Comment-only line shapes, one regex per syntax family above. A line comment (``#``,
#: ``//``, ``--``) or, for the C family, a single-line/boundary block comment (``/* … */``,
#: its opening ``/*``, its closing ``*/``, or a ``*``-prefixed continuation line — the common
#: style for multi-line ``/* ... */`` and Javadoc-style blocks).
_COMMENT_HASH = re.compile(r"^#")
_COMMENT_C = re.compile(r"^(?://|/\*.*\*/$|/\*|\*/|\*(?!/))")
_COMMENT_SQL = re.compile(r"^--")


def _comment_style(filename: str | None):
    """The comment-only-line regex for ``filename``'s extension, or ``None`` when that
    extension names no comment syntax at all (prose/markup, unrecognized, or no filename) —
    see the extension sets above for why prose files are deliberately excluded."""
    if not filename:
        return None
    ext = Path(filename).suffix.lower()
    if ext in _HASH_COMMENT_EXTS:
        return _COMMENT_HASH
    if ext in _C_COMMENT_EXTS:
        return _COMMENT_C
    if ext in _SQL_COMMENT_EXTS:
        return _COMMENT_SQL
    return None

#: A surface reaching this fraction of the split's tasks or more makes the edit UNLOCALIZABLE:
#: ``in_footprint_tasks`` abandons and the caller measures the full split. It is not dropped so
#: the rarer surfaces beside it can define a footprint — that is precisely how a 28-of-30-task
#: edit got narrowed to its 3-task helper. Adaptive rather than another stop-list: the run's own
#: rollouts say which names discriminate, so no hand-maintained word list has to guess it per
#: capability, language or benchmark.
_UBIQUITOUS_FRACTION = 0.8

#: Keywords and ubiquitous library names that take a call-shape and would otherwise be
#: extracted as surfaces. They appear in nearly every edit and name nothing specific to it.
_STOP = frozenset("""
append assert bool break case catch class const continue def defaultdict del dict elif
else enum except exception export extends filter finally float for foreach format from
func function get getattr goto hasattr if implements import in include index insert
instanceof int interface isinstance items join keys lambda len let list map max min new
next nil none not null object open or pass pop print property put raise range replace
return round self set setattr sorted split staticmethod str strip string struct sum super
switch throw throws try tuple type typeof union update use values var void while with
yield
""".split())


def touched_symbols(diff_text: str, *, max_symbols: int = 40) -> tuple[set[str], bool]:
    """Named surfaces defined, called or declared on the changed (+/-) lines of a diff, and
    whether the diff is UNLOCALIZABLE.

    ``max_symbols`` is a give-up threshold, not a truncation: a diff that names more distinct
    surfaces than this is a rewrite rather than a targeted edit, and its footprint would cover
    the split anyway. Returning the empty set makes the caller fall back to measuring
    everything, which is the honest answer for a rewrite.

    Masking a task out of the delta vector is a claim that the edit provably cannot reach it.
    A changed line that names no surface AND sits outside any enclosing definition (a prose
    sentence in a policy/prompt file, a bare data value) gives no such proof — the line could
    change anything a task does, and nothing here can say which tasks. ``unlocalizable=True``
    for exactly that case tells the caller to abandon the WHOLE footprint (fall back to the
    full vector) rather than quietly footprint on only the hunks that happen to name a symbol,
    which would zero-pad the tasks the unlocalizable hunk actually broke (issue #755).

    A pure COMMENT-only changed line is the one exception, and it is FILE-AWARE (``#``/``//``/
    ``--``/block-comment punctuation is prose or markup in a ``.md``/``.txt``/prompt file — a
    bullet, a heading, a rule line — not a comment there, see ``_comment_style``): it is read
    only from the diff's own ``--- a/PATH`` / ``+++ b/PATH`` header, never guessed, and a hunk
    whose file cannot be determined gets NO comment-neutral treatment at all.
    """
    out: set[str] = set()
    hunk: set[str] = set()          # surfaces named by THIS hunk's own changed lines
    enclosing: str | None = None    # nearest definition seen in context before them
    unlocalizable = False
    comment_re = None               # this hunk's file's comment syntax, or None if unknown
    lines = list((diff_text or "").splitlines())

    def _close():
        # ALWAYS both — never "the enclosing definition only when the hunk named nothing".
        # An edit INSIDE a broadly-reached function that adds a call to a rare helper is
        # reached by everything that calls the function, not only by the helper's own callers:
        # taking the helper alone footprints a 28-of-30-task edit to 3 tasks and zero-pads 25
        # tasks that really moved. That is UNDER-inclusion, the one direction this module must
        # never fail in — zero-padding an out-of-footprint regression raises Δ̄ *and* lowers
        # the SE, so a net-harmful candidate can come out of the gate accepted. Including a
        # neighbouring definition that merely sits inside the diff's context window costs some
        # of the power gain instead, which is the safe direction.
        out.update(hunk)
        if enclosing:
            out.add(enclosing)

    for line in lines:
        if line[:3] in ("+++", "---"):
            m = _FILE_HEADER.match(line)
            if m:
                comment_re = _comment_style(m.group(1))
            continue
        if line.startswith("@@"):
            _close()
            hunk, enclosing = set(), None
            for m in _ENCLOSING.finditer(line):   # git-style section label, when present
                enclosing = m.group(1)
            continue
        if line[:1] in ("+", "-"):
            matched = False
            for m in _SURFACE.finditer(line[1:]):
                matched = True
                w = m.group(1) or m.group(2) or m.group(3)
                if w and w.lower() not in _STOP:
                    hunk.add(w)
            content = line[1:].strip()
            is_comment = bool(comment_re and content and comment_re.match(content))
            if not matched and not enclosing and content and not is_comment:
                # No recognizable surface on this line, no enclosing definition vouches for
                # it, and — for THIS file's syntax, known from the diff's own header — it is
                # not a comment either (a comment cannot change behaviour, so it is NEUTRAL;
                # see ``_comment_style``) — prose, a description/docstring line, a markdown
                # bullet/heading, or data content outside any named scope. The edit's reach
                # cannot be proven, so the whole diff is not safe to footprint.
                unlocalizable = True
        else:
            for m in _ENCLOSING.finditer(line):
                if m.group(1).lower() not in _STOP:
                    enclosing = m.group(1)        # nearest one wins
    _close()
    symbols = set() if len(out) > max_symbols else out
    return symbols, unlocalizable


def in_footprint_tasks(run_dir, tags, symbols, split: str = "val") -> set[str]:
    """Task ids whose persisted rollouts (under any of ``tags``) mention any symbol.

    Both sides' tags belong in ``tags``: an edit that ADDS a surface is exercised only in
    the candidate's rollouts, one that REMOVES a surface only in the parent's, and a task
    that either side routed through the edited surface is inside the footprint. The union
    is the conservative (over-including) choice, which is the direction that cannot
    manufacture a gain.
    """
    if not symbols:
        return set()
    d = (run_dir.rollout_dir(split) if hasattr(run_dir, "rollout_dir")
         else Path(getattr(run_dir, "rollouts", run_dir)) / split)
    if not d.is_dir():
        return set()
    symbols = set(symbols)
    # Which tasks each symbol reaches, counted PER SYMBOL rather than unioned as we go: one
    # ubiquitous surface has to be recognizable as such, and it cannot be once the reaches are
    # merged — see _UBIQUITOUS_FRACTION and the abandon below.
    reach: dict[str, set[str]] = {s: set() for s in symbols}
    tasks: set[str] = set()
    for tag in tags:
        if not tag:
            continue
        for f in sorted(d.glob(f"*__{tag}__t*.json")):
            tid = f.name.split("__", 1)[0]
            tasks.add(tid)
            pending = [s for s in symbols if tid not in reach[s]]
            if not pending:
                continue          # every symbol already reaches this task
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            for s in pending:
                if s in text:
                    reach[s].add(tid)
    if not tasks:
        return set()
    cap = _UBIQUITOUS_FRACTION * len(tasks)
    hit: set[str] = set()
    for s, ts in reach.items():
        if len(ts) >= cap:
            # ABANDON, do not drop-and-keep-the-rest. One of the edit's own surfaces reaches
            # nearly the whole split, so the EDIT reaches nearly the whole split — there is no
            # narrow footprint to be had, and the rarer surfaces beside it would otherwise
            # define a confident, narrow, WRONG one (the 28-of-30 function beside its 3-task
            # helper). An empty return reads as "unlocalizable" upstream and falls back to the
            # full vector, which is the honest answer for a broadly-reaching edit.
            return set()
        hit |= ts
    return hit


def footprint(run_dir, *, parent_dir, cand_dir, tags, split: str = "val",
              all_task_ids=None) -> set[str] | None:
    """The task ids a candidate's edit can causally reach — or ``None`` if unknowable.

    ``None`` means "no usable footprint data": the caller must measure the full split, the
    behaviour every run had before this existed. It is returned for a candidate whose diff
    is empty or too broad to localize, whose rollouts are not on disk, whose diff touches
    UNLOCALIZABLE content (a changed line naming no code surface and sitting outside any
    enclosing definition — prose, a policy sentence, a prompt line: see ``touched_symbols``),
    and — importantly — whose footprint turns out to cover every task that was measured,
    since restricting to everything is not a restriction and claiming one would be misleading.
    """
    from .harness import _diff_capabilities

    try:
        # A much higher cap than the optimizer-prompt default: this diff is read by a
        # regex, not by a human with a context window, and a truncated tail silently
        # drops the symbols that localize the edit.
        diff = _diff_capabilities(Path(parent_dir), Path(cand_dir), max_chars=400_000,
                                  context=12)
    except Exception:  # noqa: BLE001 — an unreadable snapshot means no footprint, not a crash
        return None
    symbols, unlocalizable = touched_symbols(diff)
    if unlocalizable or not symbols:
        return None
    tasks = in_footprint_tasks(run_dir, tags, symbols, split)
    if not tasks:
        return None
    if all_task_ids is not None and set(map(str, all_task_ids)) <= tasks:
        return None
    return tasks
