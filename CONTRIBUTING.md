# Contributing to cap-evolve

Thanks for helping! cap-evolve is designed so that extending it almost never means
touching core — you add a self-contained skill.

## Dev setup
```bash
git clone <repo> cap-evolve && cd cap-evolve
pip install -e ./core        # or: export CAPEVOLVE_CORE=$PWD/core
python -m pytest core/tests -q          # whole suite, zero API cost
python skills/_registry/build_manifest.py skills   # rebuild the registry
```

## Add a capability / algorithm / optimizer (the 3-step pattern)
1. `cp -R benchmarks/_scaffold/skill skills/<component>/<your-skill>` where `<component>` is
   `capabilities`, `algorithms`, `optimizers`, or `phases`.
2. Fill `SKILL.md` (frontmatter: `name` ≤64 chars `[a-z0-9-]`, a "Use when…"
   `description` ≤1024 chars, `component`, `needs`/`provides`, `sources`), and `scripts/{abstract,check,run}.py`. Add `references/*.md`,
   `prompt/PROMPT.md`, or `inputs/INPUTS.md` ONLY if they carry real content —
   never ship the empty template placeholders. Cite real sources.
3. `python skills/_registry/build_manifest.py skills` then
   `python skills/<component>/<your-skill>/scripts/check.py` — must print
   `"ok": true`.

See [docs/EXTENDING.md](docs/EXTENDING.md) for the token vocabulary and wiring.

## House rules (don't regress)
- **Honesty lives only in `core/cap_evolve`** — never fork splits/gate/seal
  into a skill. Gate on val, seal test, report variance.
- **Skills stay host-agnostic.** `scripts/run.py` must print a single JSON object
  to stdout (the contract), and must not depend on a specific agent host.
- **Subprocess streams: stdout is captured and parsed, stderr is RELAYED** — on the
  zero-exit path too. A step that exits 0 after explaining a problem must not look
  like a step that had nothing to say. (Optimizer stderr is additionally persisted to
  `work/<cand>.optimizer.stderr` and logged as an `optimizer_stderr` event.)
- **Zero runtime deps in core.** Optional features go behind extras.
- Add a test for any core change (`core/tests/`). Run `python -m compileall core skills`.

## Publishing benchmark results
Runs dispatched from **Actions → Benchmarks** publish themselves. When the CI job never got
there — an interrupted run you resumed by hand, or one driven directly on the runner — see
[ci/benchmarks/PUBLISHING.md](ci/benchmarks/PUBLISHING.md) for the manual path to the
[benchmarks page](https://skillberry-ai.github.io/cap-evolve/benchmarks.html). It runs the same
scripts CI does; disclose hand-finished runs in the record's `source` field rather than passing
them off as clean CI runs.

The benchmark-runs page lives in [`skillberry-runs/dashboard`](https://github.com/skillberry-runs/dashboard)
(this repo's `site/benchmarks.html` redirects there); its README covers previewing it locally,
including `?fixture` for the committed sample data.

## Quality bar for skills
- SKILL.md body under ~500 lines (it is the primary doc); references one level deep with a TOC if long, and only when filled.
- Check it yourself with `python skills/_registry/lint_skills.py skills` — the same
  validator the `skill-package` capability applies to user skills, pointed at ours.
  CI runs it as a **blocking** job and the tree is clean, so a violation it reports
  is a regression in your change. Advisory lines (description style, a bundled
  script with no `--self-check`) print but do not fail.
- A real `check.py` smoke test (not just an import) that fails on stubs and on
  non-determinism.
- Ground claims in cited papers/repos/docs.

## AI review of a PR or issue
Every PR (and any issue you want triaged) can get two independent AI reviews that
judge the idea, run their own experiments (tests, zero-API and small real runs,
property-based and formal checks, screenshots), and post a short visual review.
From a checkout, with `gh` logged in to github.com:

```bash
scripts/offload-review.sh <pr-or-issue-number>            # post the reviews
scripts/offload-review.sh <pr-or-issue-number> --dry-run  # write them locally, post nothing
```

Or ask Claude Code in this repo to "review PR <N>" — the
[`review-cycles`](.claude/skills/review-cycles/SKILL.md) skill runs the rounds,
verifies both reviews, and posts one synthesis. Options and costs are in that skill.

## Reporting bugs / ideas
Open an issue with a minimal repro (a tiny adapter + `cap-evolve check` output is ideal).
The roadmap in [docs/ROADMAP.md](docs/ROADMAP.md) lists prioritized work.
