"""tau2 feedback reports only what affects the reward as a defect.

tau2 multiplies only the components in a task's ``reward_basis``; every airline task is scored on
DB + COMMUNICATE. The ACTION check compares arguments exactly, so it also fails when the agent adds
harmless keys (``origin`` on a flight, ``type`` on a payment), and outside the basis it cannot
change the score. So a passing trial carries no action defect, a failing one labels action detail
as not counting, extra keys alone are not a wrong value, a refused call is not judged, a pointer
to per-action detail appears only when detail follows, and a MAX_STEPS zero states its cause.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TAU2 = REPO / "benchmarks" / "tau2"
ADAPTERS = {
    "direct": TAU2 / "examples/sierra_airline/direct/adapters/adapter.py",
    "blackbox": TAU2 / "examples/sierra_airline/blackbox/adapters/adapter.py",
    "airline": TAU2 / "examples/airline/adapters/adapter.py",
    "template": TAU2 / "template/adapter.py",
}


@pytest.fixture
def load(monkeypatch):
    """Import one arm's adapter; sys.path and the arm's sibling modules are restored afterwards."""
    def _load(arm):
        path = ADAPTERS[arm]
        for p in (REPO / "benchmarks" / "_shared", path.parent, REPO / "core"):
            monkeypatch.syspath_prepend(str(p))
        # each arm ships its own sibling modules (tau2_tailoring, gateway, model_config)
        for name in ("tau2_tailoring", "gateway", "model_config", "blackbox_env"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        spec = importlib.util.spec_from_file_location(f"_tau2_feedback_{arm}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return _load


GOLD = {
    "name": "book_reservation",
    "arguments": {
        "flights": [{"flight_number": "HAT271", "date": "2024-05-26"}],
        "payment_methods": [{"payment_id": "certificate_8045380", "amount": 348}],
    },
    "compare_args": ["flights", "payment_methods"],
}


def _call(amount, extra=True):
    flight = {"flight_number": "HAT271", "date": "2024-05-26"}
    pay = {"payment_id": "certificate_8045380", "amount": amount}
    if extra:
        flight.update(origin="ORD", destination="PHL")
        pay["type"] = "certificate"
    return {"name": "book_reservation", "arguments": {"flights": [flight], "payment_methods": [pay]}}


def _messages(*calls_and_results):
    msgs = [{"role": "assistant", "tool_calls": [{"name": "get_user_details", "arguments": {}}]},
            {"role": "tool", "content": '{"payment_methods": {"certificate_8045380": {}}}'}]
    for call, result, error in calls_and_results:
        msgs.append({"role": "assistant", "tool_calls": [call]})
        msgs.append({"role": "tool", "content": result, "error": error})
    return msgs


# First call refused (wrong amount), second booked with every required value plus extra keys.
TASK8_MESSAGES = _messages(
    (_call(500.0), "Error: total price is 348, but paid 500", True),
    (_call(348.0), '{"reservation_id": "ABC123"}', False),
)


def _ri(reward, *, db_match=True, basis=("DB", "COMMUNICATE")):
    return {
        "reward": reward,
        "reward_basis": list(basis),
        "reward_breakdown": {b: (1.0 if reward else 0.0) for b in basis},
        "db_check": {"db_match": db_match},
        "action_checks": [{"action": GOLD, "action_match": False, "tool_type": "write"}],
        "communicate_checks": [],
    }


DEFECT = ("is not what the task required", "call did not match", "never made", "is wrong",
          "Action-level defects", "no call matched")


# ---- sierra direct ---------------------------------------------------------------------------

def test_direct_passing_trial_reports_no_action_defect(load):
    fb = load("direct")._feedback({"messages": TASK8_MESSAGES, "termination_reason": "user_stop"},
                                   _ri(1.0), 1.0)
    assert not any(d in fb for d in DEFECT), fb
    assert "all reward checks met" in fb


def test_direct_extra_keys_alone_are_not_a_wrong_value_even_when_actions_count(load):
    fb = load("direct")._feedback({"messages": TASK8_MESSAGES, "termination_reason": "user_stop"},
                                   _ri(0.0, basis=("DB", "ACTION")), 0.0)
    assert "is not what the task required" not in fb, fb
    assert "only added extra fields" in fb
    assert "do NOT count" not in fb  # ACTION is in the basis here


def test_direct_failing_trial_judges_the_accepted_call_and_labels_noncounting_checks(load):
    msgs = _messages((_call(500.0), "Error: total price is 348, but paid 500", True),
                     (_call(300.0), '{"reservation_id": "ABC123"}', False))
    fb = load("direct")._feedback({"messages": msgs, "termination_reason": "user_stop"},
                                   _ri(0.0, db_match=False), 0.0)
    lines = fb.splitlines()
    label = next(i for i, ln in enumerate(lines) if "do NOT count toward this task's reward" in ln)
    wrong = [ln for ln in lines if "is not what the task required" in ln]
    assert len(wrong) == 1 and "300.0" in wrong[0] and "500.0" not in fb, fb
    assert "flights=" not in wrong[0]  # flights only added keys
    assert lines.index(wrong[0]) > label  # the label precedes (and covers) only action lines


# ---- sierra blackbox -------------------------------------------------------------------------

def test_blackbox_failing_trial_labels_noncounting_checks_and_ignores_extra_keys(load):
    mod = load("blackbox")
    msgs = _messages((_call(300.0), '{"reservation_id": "ABC123"}', False))
    fb = mod._feedback(_ri(0.0, db_match=False), msgs)
    assert "do NOT count toward this task's reward" in fb
    assert "argument payment_methods=" in fb and "argument flights=" not in fb, fb
    fb_extra_only = mod._feedback(_ri(0.0, db_match=False), TASK8_MESSAGES)
    assert not any(d in fb_extra_only for d in DEFECT), fb_extra_only


def test_blackbox_judges_the_last_accepted_call(load):
    msgs = _messages((_call(300.0), '{"reservation_id": "ABC123"}', False),
                     (_call(500.0), "Error: total price is 348, but paid 500", True))
    fb = load("blackbox")._feedback(_ri(0.0, db_match=False), msgs)
    assert "300.0" in fb and "500.0" not in fb, fb


# ---- airline and template ----------------------------------------------------------------

@pytest.fixture
def build(load):
    def _build(arm, reward, ri, messages=TASK8_MESSAGES):
        return load(arm).Adapter._build_feedback(reward, ri, {"trace": messages})
    return _build


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_passing_trial_reports_no_action_detail(arm, build):
    fb = build(arm, 1.0, _ri(1.0))
    assert not any(d in fb for d in DEFECT), fb
    assert "DIAGNOSTIC ONLY" not in fb and "Action-trace detail" not in fb


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_action_detail_counts_when_action_is_in_the_basis(arm, build):
    fb = build(arm, 0.0, _ri(0.0, db_match=False, basis=("DB", "ACTION")))
    assert "Action-level defects" in fb and "DIAGNOSTIC ONLY" not in fb, fb


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_failing_trial_labels_noncounting_action_detail(arm, build):
    fb = build(arm, 0.0, _ri(0.0, db_match=False))
    assert "Action-level defects" not in fb
    assert "DIAGNOSTIC ONLY" in fb, fb


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_db_mismatch_points_below_only_when_detail_follows(arm, build):
    ri = _ri(0.0, db_match=False)
    ri["action_checks"] = [{"action": GOLD, "action_match": True}]
    fb = build(arm, 0.0, ri)
    assert "per-action detail below" not in fb, fb
    assert "NO gold action mismatched" in fb


@pytest.mark.parametrize("arm", ["airline", "template"])
@pytest.mark.parametrize("basis", [None, ["DB"]])  # pinned tau2: None; older forks keep the basis
def test_max_steps_zero_states_its_cause(arm, basis, build):
    note = "Simulation terminated prematurely. Termination reason: MAX_STEPS"
    ri = {"reward": 0.0, "reward_basis": basis, "db_check": None, "action_checks": None,
          "communicate_checks": None, "info": {"note": note}}
    fb = build(arm, 0.0, ri)
    assert "MAX_STEPS. Every graded check is therefore null" in fb, fb


# ---- finding 1: a "not graded" note on a reward-1.0 trial is not a zero -----------------------

@pytest.mark.parametrize("arm", ["airline", "template"])
def test_not_graded_note_on_full_reward_is_not_called_a_zero(arm, build):
    ri = {"reward": 1.0, "reward_basis": None, "info": {"note": "No evaluation criteria"}}
    fb = build(arm, 1.0, ri, messages=[])
    assert "zero" not in fb, fb


# ---- finding 2: a DB-matched failing trial (ACTION not scored) has no action-check clue -------

def _ri_db_matched_comm_failed():
    return {
        "reward": 0.0,
        "reward_basis": ["DB", "COMMUNICATE"],
        "reward_breakdown": {"DB": 1.0, "COMMUNICATE": 0.0},
        "db_check": {"db_match": True},
        "action_checks": [{"action": GOLD, "action_match": False, "tool_type": "write"}],
        "communicate_checks": [{"met": False}],
    }


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_db_matched_failing_trial_has_no_action_clue(arm, build):
    fb = build(arm, 0.0, _ri_db_matched_comm_failed())
    assert not any(d in fb for d in DEFECT), fb
    assert "DIAGNOSTIC ONLY" not in fb and "Action-trace detail" not in fb


@pytest.mark.parametrize("arm", ["direct", "blackbox"])
def test_db_matched_failing_trial_has_no_action_clue_sierra(arm, load):
    ri = _ri_db_matched_comm_failed()
    msgs = _messages((_call(500.0), '{"reservation_id": "ABC123"}', False))  # a real, accepted mismatch
    mod = load(arm)
    if arm == "direct":
        fb = mod._feedback({"messages": msgs, "termination_reason": "user_stop"}, ri, 0.0)
    else:
        fb = mod._feedback(ri, msgs)
    assert not any(d in fb for d in DEFECT), fb
    assert "do NOT count" not in fb


# ---- finding 3: when every call was refused, the fallback is "your last call" -----------------

def test_blackbox_wrong_wording_when_every_call_was_refused(load):
    msgs = _messages((_call(348.0), '{"reservation_id": "ABC123"}', True))
    fb = load("blackbox")._feedback(_ri(0.0, basis=("DB", "ACTION")), msgs)
    assert "your last call held every required value" in fb, fb
    assert "last accepted call" not in fb, fb


@pytest.mark.parametrize("arm", ["airline", "template"])
def test_no_basis_db_matched_action_failed_still_reported(arm, load):
    # no reward_basis recorded (older tau2 data): actions count, so a failed action is still named
    ri = {"reward": 0.0, "reward_basis": None, "db_check": {"db_match": True},
          "action_checks": [{"action": GOLD, "action_match": False}], "communicate_checks": []}
    fb = load(arm).Adapter._build_feedback(0.0, ri, {"trace": [], "tool_calls": []})
    assert "book_reservation" in fb, fb


# ---- finding 4: a no-basis trial with reward 1.0 still claims an action defect ----------------
#
# tau2 multiplies every reward_basis component, so reward 1.0 proves ACTION was not in the basis
# (a failed action check would have zeroed the reward). With no reward_basis AND no
# reward_breakdown recorded (older tau2 data), treating actions as counting makes a passing trial
# report a false "Action-level defects" lead.

@pytest.mark.parametrize("arm", ["airline", "template"])
def test_no_basis_full_reward_action_failed_not_reported(arm, build):
    ri = {"reward": 1.0, "reward_basis": None, "reward_breakdown": None,
          "db_check": {"db_match": True},
          "action_checks": [{"action": GOLD, "action_match": False}], "communicate_checks": []}
    fb = build(arm, 1.0, ri)
    assert not any(d in fb for d in DEFECT), fb


@pytest.mark.parametrize("arm", ["direct", "blackbox"])
def test_no_basis_full_reward_action_failed_not_reported_sierra(arm, load):
    ri = {"reward": 1.0, "reward_basis": None, "reward_breakdown": None,
          "db_check": {"db_match": True},
          "action_checks": [{"action": GOLD, "action_match": False, "tool_type": "write"}],
          "communicate_checks": []}
    msgs = _messages((_call(500.0), '{"reservation_id": "ABC123"}', False))  # a real mismatch
    mod = load(arm)
    if arm == "direct":
        fb = mod._feedback({"messages": msgs, "termination_reason": "user_stop"}, ri, 1.0)
    else:
        fb = mod._feedback(ri, msgs)
    assert not any(d in fb for d in DEFECT), fb
