# Eval-surface guard: what is sealed and what is not

The baseline step (seed snapshot) records the manifest for the project the run was started with (the `project` of its `spec_resolved`/`run_config` event, else the standard sibling `<work>/.capevolve/project`; if neither is found nothing is recorded); otherwise the first `act.py` call that names `--project` does, with a
late-seal warning if the baseline is already scored. If it is still missing at promote/finalize it is recorded then,
with a loud `late` warning and event (it cannot catch earlier edits). It hashes the project's `adapters/` and `tasks/` folders and its top-level `adapter.py`, `*scorer*.py`
and `tasks*` files into the run's private area; `promote` (and every accept) and `finalize` re-hash
them and refuse with a `tamper` event naming the changed files if any was edited, added, removed or
re-pointed (`best_id` and the test seal untouched). Symlinks (a linked `adapters/` folder or a linked
`adapter.py`, also to outside the project) are followed: the target's content and resolved path are
sealed. A project with none of these files refuses promote/finalize as tamper-unknown (rc 2). Not
covered: files elsewhere in the project (or imported from outside these folders), `__pycache__`/`.pyc`,
and a run whose manifest (`private/eval_surface.json`) was itself edited (a deleted one is
re-recorded from the current files, flagged late). Also not covered: the gate record `commit.py` trusts
(`_newest_gate_record`) is read from `events.jsonl` and any `work/*.json` round table, files the agent can
write, so a forged record bypasses the check; and the re-use ledger identifies runs by folder name, so
a run in another base folder (or a renamed one) is not seen.
