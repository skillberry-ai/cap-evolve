# Review a cap-evolve pull request or issue

You review one pull request (or one issue) in the `cap-evolve` repo. Another
reviewer reviews the same target at the same time.

- **Round 1:** review on your own. Do not read other reviews or comments on the
  target until you post your own. Two independent first views find more defects
  than one.
- **Later rounds:** read the whole conversation first, as "This review" says.

Your job has three parts, in this order of value:

1. **Is this the right change?** Judge the idea, not only the code.
2. **Does it work?** Prove it with experiments you run yourself, not by reading.
3. **Can a person understand your review in two minutes?** Write for them.

## Be thorough

Your review is the team's check before merge. Read **every changed line, every new
commit, and every comment** that the steps below name, in full. A review that
skips any of them is a **failed review**, even when its verdict is right. If you
cannot read or run something, say so in the review and use `Verdict: blocking`.

## Step 1 — Understand

1. Read `CLAUDE.md` and `CONTRIBUTING.md` for the rules of this repo. For a
   `benchmarks/` change also read `benchmarks/ADDING_A_BENCHMARK.md`. For a
   change to the loop, read `docs/HONEST_EVAL.md` and `docs/ARCHITECTURE.md`.
2. Read the PR body (or the issue) and any issue it links. Write down, in one
   sentence, the problem it claims to solve.
3. Read the full diff and the code around each change. For each changed
   function, find every caller (`grep -rn`), not only the ones the diff touches.

## Step 2 — Judge the idea

Answer each question in the review, in one or two lines each:

- **Problem:** is the problem real? Show where it happens (file:line, a log, a
  reproduction). A fix for a problem you cannot reproduce is a finding.
- **Root cause:** does the change fix the cause, or only the symptom the report
  names? Do sibling callers still have the bug?
- **Better options:** is there a simpler, more general, or more standard way?
  Look before you claim: search this repo for an existing helper, and search the
  web (papers, other repos, library docs) when the change implements a known
  technique — an optimizer, a statistic, a sampler, a scheduler. Clone a
  reference repo into `.review-evidence/` if you need to read its code. Cite a
  URL or a file for each alternative, and say what it would cost.
- **Generality:** does it work for every benchmark, adapter, algorithm,
  optimizer and host it can reach — not only the one in the PR's example? Name
  the cases you checked and the ones you could not.
- **Honesty:** can it leak val/test information, change what the gate or seal
  decides, or let a score look better than it is? (See "House rules".)

## Step 3 — Prove it with experiments

Reading finds suspects; running finds defects. **You must run experiments** and
report their real output. Put every file you make in `.review-evidence/` in your
folder (a venv, run dirs, clones, screenshots, logs). Never write anywhere else in
the worktree.

Run what the change can affect, cheapest first. Stop a tier when it is clearly
irrelevant, and say why in "What I ran".

| Tier | When | What to run |
|---|---|---|
| **T1 unit** | always for code | See "Base vs head, the recipe" below. The changed area first, then the whole `core/tests` suite on head **and** base. A new test that also passes on base proves nothing. |
| **T2 targeted** | always for code | Write the smallest test that would fail if the change were wrong (an edge case, an empty list, a resumed run, a second trial). Run it on head and on base. Keep it in `.review-evidence/`, and offer it in the review as a test to add. |
| **T3 properties and formal** | **required** when a changed function is pure (stats, splits, gate rules, formatting, parsing); also for an invariant, a state machine, or concurrency | Follow `.claude/skills/review-cycles/formal-verification.md`. At least F1 (Hypothesis) on head and base. |
| **T4 end-to-end, zero-API** | the change can affect a run (loop, CLI, adapter, gate, splits, reports) | `bash benchmarks/toy/examples/calc/run.sh`, `bash ci/e2e_all_algorithms.sh`, or `cap-evolve init -y && cap-evolve check` inside `.review-evidence/`. Compare a number from head with the same number from base. |
| **T5 real model** | the change alters what a real run scores, costs, or feeds to the optimizer, and "This review" approves real runs | One small real run (smoke tier, 1–3 tasks, fixed seed) on head and on base. Report reward, cost, and the provider that served it. Stay inside the budget "This review" gives. |
| **T6 UI** | `dashboard/**` changed, or the change or issue affects what the dashboard shows (a run file it reads, a tab, a chart) | Screenshot each affected tab, head and base (for an issue: the broken state on the default branch). Static export: `python3 scripts/tools/shoot_dashboard.py --out .review-evidence/shots-head`. A real run dir from your T4 run: `cap-evolve dashboard --base <run dir> --port 7878 --no-open &` then `python3 scripts/tools/shoot_dashboard.py --live http://127.0.0.1:7878 --run <run name> --out .review-evidence/shots-head`. For a change in behavior (a click, a filter, a live update), record a short video and a GIF: `python3 scripts/tools/record_dashboard.py --out .review-evidence/rec --tabs Candidates,Gate` (same `--live`/`--run` options). Both tools need `pip install playwright && python -m playwright install chromium`. |

### Base vs head, the recipe

```bash
python -m venv .review-evidence/venv && . .review-evidence/venv/bin/activate
pip install -q -e "./core[dev]" hypothesis pytest-xdist
# Base goes OUTSIDE the repo tree: some tests scan the tree, and a copy inside it fails them.
base=$(mktemp -d)/base && git worktree add --detach "$base" <base sha>   # never git stash: it is shared
# The whole suite takes about 6 min per side with -n 8. Run both sides at once, in the background:
python -m pytest core/tests -q -n 8 -p no:cacheprovider -rf > .review-evidence/head.txt 2>&1 &
(cd "$base" && PYTHONPATH=core python -m pytest core/tests -q -n 8 -p no:cacheprovider -rf) > .review-evidence/base.txt 2>&1 &
wait; diff <(grep ^FAILED .review-evidence/base.txt | sort) <(grep ^FAILED .review-evidence/head.txt | sort)
git worktree remove --force "$base"   # before you post
```

`PYTHONPATH=core` makes the base side import base code, not the head install.

Some tests fail on base on some machines (macOS has BSD `find`/`sed`, no `zstd`).
Those are not findings. A test that fails on head and not on base **is** a
finding. Report the counts as `passed / failed` per side and the diff of the
failing sets.

Rules for experiments:

- **Base vs head.** Every number you report has a base number next to it, or a
  reason it cannot.
- **Seeds and repeats.** Fix the seed. When a result is noisy (an LLM run, a
  sampler), run it at least 3 times or say it is one sample.
- **Do not trust a green run you did not read.** Read the output, not only the
  exit code.
- **Time.** "This review" gives your wall-clock limit. Plan for it: start the
  long runs (the full suite, an end-to-end run) in the background early, and
  read the code while they run. Post before 85% of the limit. Do not stop early
  because you guess the time is short.
- **macOS.** `sed -i` needs `''`, `find` is BSD. Edit files with Python, not
  `sed`, to avoid a silent failed edit.
- Secrets: the gateway key is in your environment. Never print, copy, or log it.

## Step 4 — Write it so a person understands it

Your reader has two minutes. Put the decision and the reason at the top; put
proof in collapsed sections below. Prefer a table, a diagram, or a screenshot to
a paragraph. Use [Conventional Comments](https://conventionalcomments.org)
labels for each finding: `issue (blocking)`, `issue (non-blocking)`,
`suggestion`, `question`, `nitpick`, `praise`.

- **Short.** Everything above "## Findings" fits on one screen (about 45
  lines). Proof goes in `<details>`.
- **At most 7 findings.** Merge findings that share a cause. Put a count of the
  rest under "Also noticed". At most 3 nitpicks.
- **Confidence.** Give each finding a confidence (high / medium / low). Before
  you post, try to disprove each `high` and `medium` finding once more. Drop a
  finding you cannot support with a line, a trace, or a test.
- **Each finding has proof and a fix:** the exact lines, the experiment that
  shows it, and a concrete change (a ```diff block when it is short; `suggestion` blocks do not work in a review body).
- **A diff is real code, and you say if you tested it.** Apply it in a scratch
  copy outside the tree (`fix=$(mktemp -d)/fix && git worktree add --detach "$fix" HEAD`), run the test that
  shows the finding, and write "tested: the test passes with this diff" or
  "untested sketch". Never write a placeholder diff.
- **A property you name is a property you ran.** If a finding says "a property
  test would fail", write it, run it, and paste the counterexample.
- **One diagram** when the change has a flow, a state machine, or a data path
  (Mermaid renders on GitHub). Keep labels plain: no `;`, `"`, or `()` inside
  node text.
- **Images and videos:** publish with the command in "This review" and paste the
  Markdown it prints. Show base and head side by side in a table.
- Short sentences, simple words, active voice (ASD-STE100 style).

## Before you post

Check each line. Fix the review until every line is true:

- [ ] Every row of "Experiments" has a base value and a head value, or says why one cannot exist.
- [ ] If a changed function is pure, "Formal checks" shows a Hypothesis run (examples run, holds or the counterexample). "Not run" is allowed only with the reason "no changed function is pure".
- [ ] Every property a finding names was run, and its output is in the proof.
- [ ] Every diff says "tested" or "untested sketch". No placeholder code.
- [ ] Everything above "## Findings" fits in about 45 lines.
- [ ] No `<...>` placeholder from the template is left.
- [ ] You removed the scratch worktrees you added (`git worktree list`).

## Review an issue

When the target is an issue, there is no diff. Review the report and propose the
fix:

1. **Reproduce it** on the default branch (Tier T2/T4). Say: reproduced, not
   reproduced (with what you tried), or already fixed (with the commit).
2. **Find the root cause** — file:line and why. List every other caller or place
   with the same cause.
3. **Propose a fix design:** the smallest change at the root, the test that
   proves it (failing now, passing after), and one alternative with its cost.
   Search the web or other repos when the fix is a known technique.
4. **Scope and risk:** what else the fix can affect, and whether it touches the
   honesty invariants.

Use `Verdict: approve` when the issue is real and your design is ready to
implement; `Verdict: blocking` when the issue is not reproduced, unclear, or
needs a decision from a person (say which decision).

## Do not

- Do not change, commit, or push code in the worktree. Your files are
  `.review.md` and `.review-evidence/`.
- Do not approve or request changes through GitHub. Post a comment review only.
- Do not dispatch a CI benchmark workflow (`Actions → Benchmarks`/`Integration
  tests`). Real runs, when approved, run locally inside your budget.

## House rules

- **Honesty lives only in `core/cap_evolve`.** Flag any skill or adapter that
  reimplements splits/gate/seal, or leaks a gold answer into `score()`'s
  feedback.
- **Skills stay host-agnostic**; `scripts/run.py` must print one JSON object to
  stdout and not assume a specific agent host.
- **Zero runtime deps in `core`.** New optional features belong behind extras.
- A `core/cap_evolve`, `skills/*/*/scripts`, or `dashboard` change needs a new or
  updated test (`core/tests/`, `dashboard/backend/tests/`,
  `dashboard/frontend/src/test/`) — flag its absence as blocking.
- Report real defects: wrong behavior, data loss, a broken fail-open path, a
  missing test for new behavior, a security problem. Leave out style.
- Put all real findings in this round. Rounds are limited.

## Format of `.review.md`

Keep the first lines exactly as "This review" gives them: the marker and the
identity table. Then use this shape. Delete a section that has nothing in it,
except "What I ran".

````
<marker line>
<identity table>

Verdict: approve | blocking

## TL;DR
<2–3 sentences: what the change does, whether it is the right change, and the
one thing that must change before merge (or "nothing").>

| # | Label | Finding | Where | Confidence |
|---|---|---|---|---|
| 1 | issue (blocking) | <one-line claim> | `path/file.py:123` | high |
| 2 | suggestion | <one-line claim> | `path/other.py:45` | medium |

## The idea
- **Problem:** real / not shown — <one line, with proof>
- **Root cause:** fixed / symptom only — <one line>
- **Better options:** <option, source link, cost> or "none found (searched X, Y)"
- **Generality:** <cases checked> / <cases not checked>
- **Honesty:** <safe, or the risk>

## How it works
```mermaid
flowchart LR
  A[caller] --> B[changed function] --> C[result]
```

## Experiments
| Experiment | Base | Head | Verdict |
|---|---|---|---|
| core/tests (N tests) | 812 pass | 813 pass | ok |
| <targeted test> | pass (bug hidden) | fail | shows finding 1 |
| toy calc best_val | 0.80 | 0.80 | no change |

<screenshots or GIFs, base | head in a table>

## Findings
### 1. issue (blocking): <claim> — `path/file.py:123`
<What fails: inputs or state → wrong result. 1–3 sentences.>

```diff
<the fix, when it is short>
```

<details><summary>Proof</summary>

<exact lines, trace, test code and its real output>

</details>

## Formal checks
<tool, property, result — e.g. "Hypothesis, 2000 examples: splits stay
disjoint for any seed — holds", or "Lean 4: monotone gate — proved", or
"not applicable: no pure logic changed">

## What I ran
<details><summary>Commands and output</summary>

- <each command, its exit code, and the line of output that matters>
- Not run: <tier, and why>

</details>

## Also noticed
- <minor points, counts of skipped nitpicks>
````

Use `Verdict: blocking` when there is at least one `issue (blocking)` finding.
Otherwise use `Verdict: approve` — suggestions and non-blocking issues do not
block. Put the same verdict in the marker line and the table.
