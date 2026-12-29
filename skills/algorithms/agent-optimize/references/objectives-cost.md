# Objectives, cost gating, budget

`cost_gating` on (default): `promote` uses the `reward_gated` test vs the champion (reward must not drop;
cost/latency can win ties). Its accept threshold is split (Bonferroni) for `looks` (default 8) at ONE fixed
candidate/champion pair; `gate.decide` counts this candidate's re-evaluations against that limit (#1038). It does NOT cover many candidates, merges, adaptive
proposals, or generalization. Off: the posterior rule (`posterior.py`), validated under repeated looks for ONE
fixed pair. `promotion_rule: P` replaces both with the screen-and-confirm rule (`cap_evolve.promotion`). The
manual command below is the plain paired gate, NOT what `promote` runs, and NOT valid under repeated peeking:

```bash
python "$A/gate_check.py" --run-dir "$R" --candidate TAG --k-se 1.0
```

`objectives:` in capevolve.yaml use `gate_mode: epsilon_constraint` + `constraints`, or pareto (legacy loop
option; archived algorithm.md, "Pareto acceptance").
Budget: digest `budget` shows remaining USD and rollouts. Spending verbs refuse when EXHAUSTED unless
`--over-budget REASON`. `runner_spend_metered: false` means $0 is unmetered, not free: count rollouts.
Optimizer spend is metered from the session log by every verb; never hand-total it.
`stop_condition`: `spend.py` prints parsed predicates; ask the user if `constraints.ambiguous` is non-empty.
