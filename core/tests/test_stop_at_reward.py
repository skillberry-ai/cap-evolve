"""Tests for the ``stop_at_reward`` budget field: stop the optimizer loop as
soon as the best val reward reaches a ceiling, including before iteration 1
when the seed is already saturated."""

from cap_evolve import RunDir
from cap_evolve.rundir import Budget, Spent
from cap_evolve.splits import Splits
from cap_evolve.loop import SplitResult
from cap_evolve.harness import hill_climb_loop


# ---- Budget / Spent round-trip + legacy tolerance --------------------------

def test_budget_roundtrip_stop_at_reward():
    b = Budget.from_dict({"max_iterations": 5, "stop_at_reward": 0.95})
    assert Budget.from_dict(b.to_dict()).stop_at_reward == 0.95


def test_budget_legacy_dict_tolerated():
    # An old spec/state.json without the new key still loads (defaults to off).
    b = Budget.from_dict({"max_iterations": 5})
    assert b.stop_at_reward == 0.0


def test_spent_roundtrip_best_val():
    s = Spent(best_val=0.8)
    assert Spent.from_dict(s.to_dict()).best_val == 0.8


def test_spent_legacy_dict_tolerated():
    # An old state.json without best_val still loads (defaults to 0).
    s = Spent.from_dict({"usd": 2.0})
    assert s.best_val == 0.0


# ---- update_spent(best_val=...) is monotonic -------------------------------

def test_best_val_is_monotonic(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget())
    rd.update_spent(best_val=0.9)
    rd.update_spent(best_val=0.4)  # a later, worse candidate must not regress it
    assert rd.spent.best_val == 0.9


def test_best_val_unaffected_by_calls_without_it(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget())
    rd.update_spent(best_val=0.7)
    rd.update_spent(iterations=1, accepted=False)  # no best_val kwarg
    assert rd.spent.best_val == 0.7


# ---- budget_exhausted() ceiling check --------------------------------------

def test_stop_at_reward_fires_at_or_above_threshold(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stop_at_reward=0.9))
    rd.update_spent(best_val=0.9)
    exhausted, why = rd.budget_exhausted()
    assert exhausted and "reward ceiling" in why


def test_stop_at_reward_does_not_fire_below_threshold(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stop_at_reward=0.9))
    rd.update_spent(best_val=0.5)
    exhausted, _ = rd.budget_exhausted()
    assert not exhausted


def test_stop_at_reward_off_by_default_even_at_1_0(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget())  # stop_at_reward=0.0 = off
    rd.update_spent(best_val=1.0)
    exhausted, _ = rd.budget_exhausted()
    assert not exhausted


def test_stop_at_reward_reason_wins_over_max_iterations(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(max_iterations=1, stop_at_reward=0.9))
    rd.update_spent(iterations=1, best_val=0.95)  # satisfies both limits at once
    exhausted, why = rd.budget_exhausted()
    assert exhausted and "reward ceiling" in why and "max_iterations" not in why


# ---- update_budget can toggle it on a resumed run --------------------------

def test_update_budget_can_set_stop_at_reward(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget())
    rd.update_budget(stop_at_reward=0.99)
    assert rd.budget.stop_at_reward == 0.99


# ---- integration: seed already at ceiling stops before iteration 1 --------

def test_hill_climb_loop_stops_immediately_on_saturated_seed(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stop_at_reward=1.0, max_iterations=10))
    rd.write_splits(Splits(train=["a"], val=["b"], test=["c"]))
    rd.set_best("seed")
    rd.update_spent(best_val=1.0)  # what harness.baseline() would record for a seed at 1.0
    current_val = SplitResult(split="val", reward=1.0, stderr=0.0)

    # adapter/optimizer are never touched: budget_exhausted() is true at loop entry,
    # so the loop body (which would call run_step -> adapter/optimizer) never runs.
    result = hill_climb_loop(
        adapter=None, run_dir=rd, optimizer=None, current_val=current_val,
        max_iterations=10,
    )
    assert result["iterations"] == 0
    assert result["accepts"] == 0
    assert "reward ceiling" in result["stop_reason"]


# ---- the dashboard mirror must not drift from the canonical check ----------

_MIRROR_CASES = (
    # (label, budget kwargs, spent kwargs)
    ("ceiling reached", {"stop_at_reward": 1.0}, {"best_val": 1.0}),
    ("ceiling reached with float slop", {"stop_at_reward": 0.7},
     {"best_val": 0.6999999999999998}),
    ("ceiling not reached", {"stop_at_reward": 1.0}, {"best_val": 0.99}),
    ("ceiling off, val at 1.0", {}, {"best_val": 1.0}),
    ("ceiling wins over max_iterations", {"stop_at_reward": 1.0, "max_iterations": 10},
     {"best_val": 1.0, "iterations": 1}),
    ("ceiling wins over stall", {"stop_at_reward": 1.0, "stall": 2},
     {"best_val": 1.0, "stall": 0}),
    ("max_iterations only", {"max_iterations": 3}, {"iterations": 3}),
    ("stall only", {"stall": 2}, {"stall": 2}),
    ("nothing spent", {"max_iterations": 5, "stop_at_reward": 1.0}, {}),
)


def test_dashboard_budget_mirror_agrees_with_rundir():
    """`dashboard._budget_exhausted` is a hand-maintained copy of
    `RunDir.budget_exhausted`. It has silently drifted from the canonical check three
    times (most recently by missing `stop_at_reward` entirely, so a run that stopped at
    the ceiling was rendered as still running). Pin the two together so the next drift
    fails here instead of on the dashboard.
    """
    from cap_evolve import dashboard

    for label, bkw, skw in _MIRROR_CASES:
        budget, spent = Budget(**bkw), Spent(**skw)
        canonical, reason = RunDir.budget_exhausted(
            type("_RD", (), {"budget": budget, "spent": spent})())
        mirrored = dashboard._budget_exhausted(budget, spent)
        assert canonical == (mirrored is not None), (
            f"{label}: canonical says {canonical}, dashboard says {mirrored!r}")
        if canonical:
            # Same limit blamed, not just the same verdict.
            limit = reason.split(" reached")[0].split(" (")[0]
            assert limit.split()[0] in mirrored, (
                f"{label}: canonical blames {reason!r}, dashboard blames {mirrored!r}")


def test_dashboard_mirror_tolerates_missing_budget_or_spent():
    from cap_evolve import dashboard
    assert dashboard._budget_exhausted(None, Spent(best_val=1.0)) is None
    assert dashboard._budget_exhausted(Budget(stop_at_reward=1.0), None) is None


# ---- #413: "plan completed/stopped early" vs "ceiling hit" classification -----

def test_budget_exhausted_kind_is_plan_for_max_iterations(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(max_iterations=2))
    rd.update_spent(iterations=2)
    assert rd.budget_exhausted() == (True, "max_iterations reached (2/2)")
    assert rd.budget_exhausted_kind() == "plan"


def test_budget_exhausted_kind_is_plan_for_stall(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stall=2))
    rd.update_spent(accepted=False)
    rd.update_spent(accepted=False)
    assert rd.budget_exhausted_kind() == "plan"


def test_budget_exhausted_kind_is_plan_for_stop_at_reward(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stop_at_reward=0.9))
    rd.update_spent(best_val=0.95)
    assert rd.budget_exhausted_kind() == "plan"


def test_budget_exhausted_kind_is_cap_for_money_and_call_ceilings(tmp_path):
    for kwargs, spent_kwargs in (
        ({"max_usd": 1.0}, {"usd": 1.0}),
        ({"max_optimizer_usd": 1.0}, {"optimizer_usd": 1.0}),
        ({"max_metric_calls": 1}, {"metric_calls": 1}),
    ):
        rd = RunDir.create(tmp_path / str(kwargs), ts="t", budget=Budget(**kwargs))
        rd.update_spent(**spent_kwargs)
        assert rd.budget_exhausted_kind() == "cap", kwargs


def test_budget_exhausted_kind_empty_when_not_exhausted(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(max_iterations=5))
    assert rd.budget_exhausted() == (False, "")
    assert rd.budget_exhausted_kind() == ""


# ---- #413 follow-up: cap-wins when a plan condition AND a ceiling fire together ----
#
# A reviewer caught that `stop_condition`'s FIRST MATCH (used for the reason string, and
# which must stay byte-identical — other code parses it) was also being used to pick the
# kind. That made a simultaneous plan+cap hit render as "plan completed" whenever the plan
# condition happened to be checked first. The reason string is unchanged (still names
# whichever condition `stop_condition` matches first); only the kind must be "cap" the
# moment ANY ceiling is also satisfied.

def test_kind_is_cap_when_max_iterations_and_max_usd_fire_together(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(max_iterations=5, max_usd=10.0))
    rd.update_spent(iterations=5, usd=15.0)
    # the reason is unchanged: max_iterations is still checked (and so named) first.
    exhausted, why = rd.budget_exhausted()
    assert exhausted and "max_iterations" in why
    assert rd.budget_exhausted_kind() == "cap"


def test_kind_is_cap_when_stall_and_max_optimizer_usd_fire_together(tmp_path):
    rd = RunDir.create(tmp_path, ts="t", budget=Budget(stall=2, max_optimizer_usd=1.0))
    rd.update_spent(optimizer_usd=1.0)
    rd.update_spent(accepted=False)
    rd.update_spent(accepted=False)
    exhausted, why = rd.budget_exhausted()
    assert exhausted and "max_optimizer_usd" in why  # checked before stall — reason unchanged
    assert rd.budget_exhausted_kind() == "cap"


def test_kind_is_cap_when_stop_at_reward_and_max_metric_calls_fire_together(tmp_path):
    rd = RunDir.create(
        tmp_path, ts="t", budget=Budget(stop_at_reward=0.9, max_metric_calls=3))
    rd.update_spent(best_val=0.95, metric_calls=3)
    exhausted, why = rd.budget_exhausted()
    assert exhausted and "reward ceiling" in why  # checked before max_metric_calls
    assert rd.budget_exhausted_kind() == "cap"


def test_dashboard_mirror_kind_is_cap_when_plan_and_cap_fire_together():
    """Same cap-wins requirement on the dashboard's standalone mirror."""
    from cap_evolve import dashboard
    budget = Budget(max_iterations=5, max_usd=10.0)
    spent = Spent(iterations=5, usd=15.0)
    assert dashboard._budget_exhausted_kind(budget, spent) == "cap"


def test_no_shipped_template_pairs_stop_at_reward_with_num_trials_1():
    """A ceiling is only meaningful if `best_val` could have been wrong.

    With `num_trials: 1` a lucky all-pass val draw has `stderr` exactly 0.0, so no gate
    or SE bar downstream can catch it and the run can end at iteration 0 while real
    headroom remains (reproduced by review of #415: val drew 1.0, sealed test 0.667).
    Ship the ceiling on only where trials give `best_val` a real standard error.
    """
    import re
    from pathlib import Path
    from cap_evolve.specfile import read_yaml

    repo = Path(__file__).resolve().parents[2]
    templates = sorted((repo / "benchmarks").rglob("capevolve.yaml"))
    assert templates, "no shipped templates found — path drifted?"

    offenders = []
    for path in templates:
        # Some templates hold `@NAME@` placeholders that a setup script fills in
        # (not valid YAML until rendered); render them with a dummy value first.
        text = re.sub(r"@[A-Z_]+@", "placeholder", path.read_text(encoding="utf-8"))
        spec = read_yaml(text, source=str(path))
        ceiling = float(spec.get("stop_at_reward") or 0.0)
        trials = int(spec.get("num_trials") or 1)
        if ceiling > 0.0 and trials < 2:
            offenders.append(f"{path.relative_to(repo)} "
                             f"(stop_at_reward={ceiling}, num_trials={trials})")
    assert not offenders, (
        "these templates ship a reward ceiling that trusts a single val measurement:\n  "
        + "\n  ".join(offenders))
