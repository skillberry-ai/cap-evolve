---
name: review-cycles
description: Run independent review rounds on a cap-evolve PR or issue - two agent-tool reviewers on this machine (GLM via Claude Code, IBM Bob Shell, or the user's own Claude Code) each judge the idea, run their own experiments (tests, zero-API and small real runs, property-based and formal checks, screenshots and videos), and post a short visual review; you verify both, post one synthesis, fix the findings between rounds, and report both verdicts. Use for every PR review in this repo opened via the open-pr skill, whenever asked to review a cap-evolve PR or issue (yours or someone else's), and to dry-run the review prompts. Use instead of the generic code-review skill, which makes one review and doesn't know this repo's rules.
---

# Review cycles

You are the **review manager**. Two reviewers review one PR (or one issue) in
parallel, on this machine, with the user's own login to the reviewer tool. Each
one judges the idea, runs its own experiments, and posts a short review with
tables, a diagram, and screenshots or videos where they help. You check both
reviews, post one synthesis, fix the findings, push, and run this skill again for
the next round — **3 rounds total by default**. Reviewer N in round 2+ resumes its
own earlier-round session.

```mermaid
flowchart LR
  T[PR or issue number] --> S[offload-review.sh]
  S --> R1[Reviewer 1 worktree]
  S --> R2[Reviewer 2 worktree]
  R1 --> E1[experiments and formal checks]
  R2 --> E2[experiments and formal checks]
  E1 --> P1[review 1 posted]
  E2 --> P2[review 2 posted]
  P1 --> M[manager verifies both]
  P2 --> M
  M --> Y[synthesis comment]
  Y --> F[fix and push]
  F --> S
```

What each reviewer does is in `review-prompt.md` (the idea, experiments, format),
`formal-verification.md` (property-based and formal checks), and
`review-prompt-later-rounds.md` (round 2+).

## How to trigger it

| What you want | Say to Claude Code in this repo | Or run |
|---|---|---|
| Review a PR | "review PR 1030" | `scripts/offload-review.sh 1030` |
| Review an issue | "review issue 1065" | `scripts/offload-review.sh 1065` (the script asks GitHub which it is) |
| Try the prompts, post nothing | "dry-run the review of PR 1030" | `scripts/offload-review.sh 1030 --dry-run` |
| Pick the reviewer tool | "review PR 1030 with claude" | `scripts/offload-review.sh 1030 --backend claude` |
| No real-model spend | | `OFFLOAD_REAL_RUNS=0 scripts/offload-review.sh 1030` |
| Let reviewers run another person's PR code | | `OFFLOAD_TRUST_PR=1 scripts/offload-review.sh 1030` |
| Require formal checks (Hypothesis + a Lean 4 proof) | "review PR 1030 with formal verification" | `OFFLOAD_FORMAL=required scripts/offload-review.sh 1030` |
| Bigger experiment budget | | `OFFLOAD_EXPERIMENT_BUDGET_USD=10 scripts/offload-review.sh 1030` |
| Clean up after merge | "clean up the review of PR 1030" | `scripts/offload-review.sh 1030 --cleanup` |

Run it from a checkout of this repo, with `gh` logged in to github.com.

The reviewer tool is a backend in `scripts/offload-review/backends/<name>.sh`:

- `glm` (the default): GLM through Claude Code, pointed at an internal gateway.
- `bob`: IBM Bob Shell.
- `claude`: the user's own Claude Code, with its own login and model.

Use `--backend <name>` or `OFFLOAD_BACKEND` to pick the first one.

**Fallback.** When a reviewer's backend is not set up, or it fails before that
reviewer posts, the next backend in `OFFLOAD_FALLBACK` (default `bob claude`) runs
that reviewer. So the default order is glm, then bob, then claude.

- Each reviewer falls back on its own. One reviewer can post with glm and the other
  with bob.
- A reviewer never posts twice. The next backend runs only while no review of that
  reviewer, round and head is on the PR.
- The marker of each review names the backend that wrote it. The script's last line
  lists the backend of each reviewer. Report both to the user.
- **When a reviewer did not use the first backend, the script prints a `Note:`
  line.** The `Tried first:` lines say why, for example `glm (not set up:
  GLM_KEY_FILE is set in your shell profile but not in this session ...)`. Tell the
  user the reason before you accept the round. Do not report "not set up" as a fact
  about the machine: it is often a fact about this session.
- In round 2+, each reviewer starts with the backend that wrote its previous
  review, so it resumes that session.
- `--no-fallback` (or `OFFLOAD_FALLBACK=""`) turns it off. Use it to compare one
  backend with another, so the results do not mix.

Run this skill in the **main session**, not in a subagent. A subagent is not woken
by its own background task, so it cannot wait for the reviewers.

## When to use

- **Every PR review in this repo uses this skill**, including "review PR #<N>" for
  a PR someone else wrote.
- **Do not use the generic `code-review` skill for a PR review.** It makes one
  review, not two independent ones. It does not know this repo's rules (honesty
  invariants, host-agnostic skills, the test-alongside-code house rule). It also
  compares against the current `main`, not against the PR's base, so a branch that
  is behind `main` gets findings in files the PR does not change.
- `code-review` is still fine for a quick check of your own diff before you commit.
- **A PR by another person:** run the rounds, then report both verdicts to the
  user. Do not fix the findings (step 6) unless the user asks you to. Ask the
  user before the first round whether to post or to `--dry-run` (a review on
  someone else's PR is public), and whether to trust its code
  (`OFFLOAD_TRUST_PR=1` lets the reviewers run it).

## Before you start

1. The PR is pushed and is not a draft. Everything is committed.
2. The backend tool works and the user is logged in.
   - For `glm`: `claude --version`, and `GLM_KEY_FILE` names the user's JSON key
     file (key, gateway URL, model id — not in this repo; never print, copy or log
     it). The backend reads the key at call time through `apiKeyHelper`, so it
     never enters the reviewer's environment. Check it is visible in this session:
     `echo "GLM_KEY_FILE ${GLM_KEY_FILE:+set}"`. A session started before the
     variable was added to the shell profile does not see it — fix it for this run
     with `GLM_KEY_FILE=<path> scripts/offload-review.sh <pr>`, or start a new
     session.
   - For `bob`: `bob --version`, and one interactive `bob` login.
   - For `claude`: `claude --version`, and the user is logged in.
     `OFFLOAD_CLAUDE_MODEL` picks the model; default is the user's own default.
   - A backend that is not set up is skipped, and the next one runs.
3. `gh auth status` works. The reviewers post with the user's `gh` login.
4. Decide the track with the `open-pr` skill first: a **code** PR gets a real
   `testing` run before review; a **dashboard** PR gets screenshots attached
   instead of a real run; a **docs-only** PR skips both and goes straight here.

**Time limit.** Each reviewer run has a wall-clock limit, `OFFLOAD_REVIEW_TIMEOUT`
seconds (default 3600, 60 minutes, because reviewers run experiments; `0` turns it off). A run past the limit is
stopped with all its processes, and that reviewer goes to the next backend, unless
its review is already on the PR. It is not a token limit — the reviewer keeps its
full output and thinking budget. A stopped run shows `timed out` in its
`Tried first:` line, and its `review.log` ends with `offload-review: stopped after
<N>s`.

**A failed run is never resumed.** When a run ends without posting, its saved
session is dropped. The next round starts that reviewer fresh.

**Experiments.** Each reviewer runs tests, zero-API runs, property-based and
formal checks, and screenshots in `.review-evidence/` in its worktree. Real-model
runs are on by default, capped at `OFFLOAD_EXPERIMENT_BUDGET_USD` (default 3) per
reviewer, through the gateway the reviewer's environment already has (for the
`claude` backend, the `env` of the user's `~/.claude/settings.json`). Set
`OFFLOAD_REAL_RUNS=0` to turn them off. Reviewers never dispatch CI workflows.
Each reviewer logs its real-run spend in `.review-evidence/spend.txt`, and the
script prints the total; the budget is a rule in the prompt, not a hard cap.
Reviewers publish images and videos with `scripts/offload-review/publish-evidence.sh`,
which pushes them to the branch `review-assets/<pr|issue><N>-r<1|2>` and prints
the Markdown. The branches stay after merge, so the review images keep working.

**Trust.** Reviewers run code with the user's model key in their environment.
So they are told to run a PR's code (and real-model runs) only when the `gh`
user wrote the PR, or when `OFFLOAD_TRUST_PR=1`. For anyone else's PR they are
told to read the head and run only the base. An issue review runs the default
branch. This is a rule in the prompt, not a sandbox: the reviewer still has the
key and full tool permissions, so do not review an untrusted fork PR on a
machine whose key or files must not leak.

**Issues.** For an issue, the reviewers review the default branch: they
reproduce the report, find the root cause, and propose a fix design and the test
that proves it. They post as an issue comment. Rounds work the same way.

**Dry run.** `--dry-run` writes each review to `.review.md` in the reviewer's
worktree and posts nothing, not even evidence. It is always round 1 and does not
count toward the budget. Use it to try a prompt change, or to preview a review of
someone else's PR before anything goes public.

## Steps

1. **Check the author's evidence.** For a **code** PR, the `testing` skill should
   already have produced real run results; for a **dashboard** PR,
   `dashboard-change` should have attached screenshots. Link them in the PR. The
   reviewers still run their own experiments — the author's evidence is what they
   compare against, not a replacement. Use `--live-tests <rules-file>` only when
   the user approved tests on the eval box.
2. **Start the round** with Bash, `run_in_background: true`. Make no other tool
   calls until it ends:
   ```
   scripts/offload-review.sh <pr>
   ```
3. **Read the result.** Each reviewer has 3 files in its worktree,
   `.claude/worktrees/review-pr<N>-<backend>-r<1|2|3>/`:
   - `.review.md`: the review. The reviewer writes it and posts it on the PR.
   - `.review-evidence/`: the reviewer's experiments, logs, and images.
   - `review.log`: the tool's full output. The script writes it, not the reviewer.
     Read it only when something failed.
   - `.review-prompt.md`: the prompt the script gave the reviewer.

   | Exit | Meaning | What you do |
   |---|---|---|
   | 0 | Both reviews are posted. | Read both `.review.md` files. |
   | 1 | No backend posted a review for a reviewer, or the input is wrong. | Read the message. It names each backend tried and its `review.log`. Report it to the user. Stop. |
   | 2 | The round budget (3) is used. | Go to "More rounds". |
   | 3 | This head already has both reviews of its round. | You did not push since that round. Push the fixes first. If the user asks for a round on the same head, see "Same head". |

   A warning "files changed in <checkout> during the review" means a reviewer may
   have written outside its worktree. Check that checkout with `git status` before
   you go on.
4. **Verify, then post one synthesis.** You have fresh context; the reviewers do
   not see each other in round 1. For each finding of both reviews:
   - Check it yourself against the code: open the lines, and re-run the proof
     command when it is cheap. Mark it **confirmed**, **disputed** (with the
     reason), or **unverified**.
   - Merge the findings both reviewers raised; note "found by both" — those are
     the most likely real.
   Post one comment (a PR comment on a PR, an issue comment on an issue; nothing
   in a dry run) that a person can read in one minute, in this shape:

   ```
   <!-- offload-review synthesis round=<R> sha=<sha> -->
   ## Review round <R>: <approve | changes needed>
   <one sentence: the decision and the main reason>

   | # | Finding | Found by | Status | Next step |
   |---|---|---|---|---|
   | 1 | issue (blocking): ... `file:line` | both | confirmed | fix in this PR |
   | 2 | suggestion: ... | reviewer 2 | disputed: <reason> | none |

   **Experiments:** <the 1–3 numbers that matter, base → head>
   **Formal checks:** <what was proved or found>
   Full reviews: <links to both reviews>
   ```
5. **If both verdicts are `approve`** and no finding is confirmed blocking, check
   the diff for a behavior change (a default, a time limit, what gets cached,
   offloaded or shown). Tell the user the PR is ready to merge, naming any
   behavior change found. Stop.
6. **Fix the findings** in your own worktree. Check each finding first: fix the
   real ones; for one you reject, reply on the PR and say why. Commit, then push.
7. **Run step 2 again** for the next round. Each reviewer checks its own earlier
   findings. After 3 rounds, go to step 8.
8. Report both verdicts to the user. Do not start another round on your own.

For an **issue**, step 6 is: if the user asked you to implement the fix, open a
PR with the `open-pr` skill from the agreed design, and review that PR with this
skill. Otherwise stop after the synthesis.

## Same head

Run a round on a head that already has both reviews only when the user asks for
it — for example, the author answered a finding with a reply and proof, with no
code change.

```
scripts/offload-review.sh <pr> --same-head
```

Each reviewer resumes its own session and is told the head did not move. The round
counts toward the 3-round budget.

## More rounds

The default budget is **3 rounds**. Only the user can grant more.

1. When a reviewer still blocks after round 3, ask the user with AskUserQuestion.
   Give the facts: each open finding, your reply to it, and why one more round can
   close it.
2. Offer: one more round, or stop and let a person decide.
3. If the user grants N more rounds:
   ```
   OFFLOAD_MAX_ROUNDS=<old total + N> scripts/offload-review.sh <pr>
   ```
4. If the user says stop, the PR waits for a person. Do not ask again for that PR
   unless the user brings it up.

Do not ask for more rounds just because there are findings — fix them in the
rounds you have.

## Clean up after the PR merges

Run this when the PR is merged or closed, not before.

```
scripts/offload-review.sh <pr> --cleanup
```

It removes every reviewer worktree and the backend's sessions for them. It refuses
while the PR is still open; to clean up one you gave up on, ask the user first,
then run it with `OFFLOAD_FORCE=1`.

## Rules

- Do not edit the reviewer worktrees. They belong to the reviewers.
- Keep reviewers independent and separate from the author: the session that
  wrote the code is the manager, never one of the two reviewers.
- Round 1 is independent: the reviewers do not read the PR conversation. From
  round 2 on, each reviewer reads all of it, so it sees your replies and the other
  reviewer's findings.
- Reply on the PR to every finding before the next round: fixed (with the commit),
  or rejected (with the reason and proof). The reviewers read these replies.
- Write PR replies in ASD-STE100 style, with `--body-file` from a quoted heredoc.

## Add a backend

Create `scripts/offload-review/backends/<name>.sh` with three functions, and the
optional ones below. Each one runs inside the reviewer's worktree:

- `backend_label`: one line for the identity table, with the tool and version.
- `backend_has_session`: exit 0 when this worktree has an earlier session to
  resume.
- `backend_run <prompt-file> <resume:0|1>`: run one review with every tool
  approved. The tool must post the review itself, as `review-prompt.md` says.
- `backend_cleanup` (optional): delete this worktree's sessions. `--cleanup` calls
  it.
- `backend_forget_session` (optional): drop the session to resume, after a run
  that posted nothing. Without it, the script calls `backend_cleanup` instead.

The tool must keep sessions per folder, or `backend_has_session` and
`backend_run` must store their own session id in the worktree, e.g.
`.review-session`.

---

Ported from [rossoctl/context-guru](https://github.com/rossoctl/context-guru)'s
`offload-review` skill (Apache-2.0), adapted for cap-evolve: 3 rounds by default
instead of 2, this repo's house rules in the review prompts, and the
context-guru-specific comment-exemption policy dropped.
