# Merging complementary branches

Digest `merge_opps` lists tip pairs whose wins are on different tasks. Merging is the cheap route to a big effect.

    python "$A/act.py" merge A B --tag M --run-dir "$R" --project "$P"
    python "$A/act.py" probe M --auto --run-dir "$R" --project "$P"
    python "$A/act.py" promote M --run-dir "$R" --project "$P"

`merge` folds files n-way (per function for code), reports interaction risk and the probe price, records a
merge node. A clean textual fold proves nothing: composition is empirical, so probe M on the union of the
parents' win-tasks plus their regressions. Only cells the ledger lacks run, so a merge of two probed
branches is cheap. Same function edited by both: keep the higher-posterior branch, say so in JOURNAL.md.
`smart_merge` off: `merge` refuses; use `merge_search.py --run-dir "$R" --project "$P" --base BEST --survivors a,b`.
That pairwise path's own eligibility rule (`round.py`'s `mergeable_pairs`, also `merge.py --a --b --base`)
is GEPA's System-aware Merge (arXiv:2507.19457, #638): a pair is eligible iff each improved a
non-empty, DISJOINT set of val tasks relative to their common ancestor in the candidate DAG — from
already-recorded rollouts (screen subsets count), no new eval. Falls back to the whole-tree module
check (at most one side changed a given file/function) only when neither side has per-task evidence
yet; which rule decided is recorded on the pair (`merge_eligible_pairs`/`merge_eligibility`).


## Verifying a merge (opt-in: spec `merge_verify: true`)

`act.py verify-merge M --parents A B` evaluates the common-ancestor parent, both branches and the merge M on the
SAME block of tasks (each branch's observed wins and known losses plus seeded random sentinels) at one common
fresh trial offset, so interaction = Delta(M) - Delta(A) - Delta(B) is paired and not winner's-curse biased.
`pass` makes `promote M` available (full unmasked val); `inconclusive` buys another round (up to `max_rounds`);
`loses` runs bounded delta-debugging over the merged hunks (`--dd-budget`) and names the interfering hunks.
Parents are always retained. Result: `$R/merge_verify/M.json`. With the switch off nothing changes.
