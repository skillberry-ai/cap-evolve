"""Monte Carlo calibration of the paired gate's false-accept rate at the shipped default.

Issue #756: gate.py and skills/algorithms/hill-climb/SKILL.md described the bar
(``mean(delta) > k_se * SE``) as what makes an accept "mean something", with no number
attached. For a no-op candidate (true per-task delta mean 0), the gate still accepts
whenever sampling noise alone pushes the paired mean above k_se * SE — at rate
``1 - Phi(k_se)`` per iteration (one-sided z/t test). This test measures that rate
against the REAL ``gate.decide`` function, seeded and deterministic, and pins it to the
analytic value within Monte Carlo tolerance, so it fails if the gate's accept rule
changes without anyone noticing.

DEFAULT_K_SE = 0.2 is the shipped default everywhere a real run gets it without
setting it: core/cap_evolve/_scaffold/project/capevolve.yaml's `gate_k_se`, cli.py's
`spec.get("gate_k_se", 0.2)` fallback, and every algorithm's own `--k-se` default
(skills/algorithms/{hill-climb,gepa,skillopt}/scripts/run.py, agent-optimize's
run.py/grow.py/gate_check.py/round.py). ``gate.decide``'s own keyword default
(k_se=1.0) is never reached by a real run — every real caller passes k_se explicitly
from config (see #914) — so it is not what this test calibrates.
"""

import math
import random

from cap_evolve.gate import decide

#: The default every real run gets (see module docstring) — not gate.decide's own
#: keyword default, which no real caller reaches.
DEFAULT_K_SE = 0.2

#: Typical val split size (matches issue #756's repro script).
_N_TASKS = 30

#: Monte Carlo trials per measurement. 20_000 trials x up to 10 iterations each
#: keeps this under a couple of seconds while holding MC error well under the
#: tolerance below (SE of a proportion ~0.42 at 20_000 trials is ~0.0035).
_TRIALS = 20_000

_TOLERANCE = 0.02


def _analytic_false_accept_rate(k_se: float) -> float:
    """``1 - Phi(k_se)``: the one-sided z-test false-positive rate at bar k_se*SE."""
    return 1.0 - 0.5 * (1.0 + math.erf(k_se / math.sqrt(2.0)))


def _draw_noop_paired_deltas(rng: random.Random, n: int) -> list:
    """Per-task deltas for a no-op candidate: true mean 0, independent noise."""
    return [rng.gauss(0.0, 1.0) for _ in range(n)]


def test_per_iteration_false_accept_rate_at_default_k_se():
    """A single no-op candidate is wrongly accepted ~1 - Phi(k_se) of the time."""
    rng = random.Random(0)
    accepted = 0
    for _ in range(_TRIALS):
        deltas = _draw_noop_paired_deltas(rng, _N_TASKS)
        verdict = decide(0.5, 0.5, mode="paired", paired_deltas=deltas, k_se=DEFAULT_K_SE)
        if verdict.accept:
            accepted += 1
    measured = accepted / _TRIALS
    analytic = _analytic_false_accept_rate(DEFAULT_K_SE)
    assert abs(measured - analytic) < _TOLERANCE, (measured, analytic)


def test_cumulative_false_accept_rate_over_10_iterations_at_default_k_se():
    """Accept-replaces-parent over 10 iterations of no-op candidates: P(>=1 false accept).

    Each iteration draws a fresh no-op delta vector (true mean 0 regardless of
    history, since nothing real ever changed), so the 10 per-iteration decisions are
    independent and the cumulative rate is ``1 - (1 - p)**10``.
    """
    rng = random.Random(1)
    any_accept = 0
    for _ in range(_TRIALS):
        accepted_once = False
        for _ in range(10):
            deltas = _draw_noop_paired_deltas(rng, _N_TASKS)
            verdict = decide(0.5, 0.5, mode="paired", paired_deltas=deltas, k_se=DEFAULT_K_SE)
            if verdict.accept:
                accepted_once = True
        if accepted_once:
            any_accept += 1
    measured = any_accept / _TRIALS
    p = _analytic_false_accept_rate(DEFAULT_K_SE)
    analytic_cumulative = 1.0 - (1.0 - p) ** 10
    assert abs(measured - analytic_cumulative) < _TOLERANCE, (measured, analytic_cumulative)
