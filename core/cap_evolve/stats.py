"""Variance-aware statistics — the math behind honest evaluation.

Pure stdlib. These functions are the *only* place rewards get aggregated, so
the discipline (mean over trials, combined within/between variance, pass^k)
lives in one auditable spot rather than being re-derived per algorithm.

References:
- tau-bench / tau2-bench pass^k (probability all k i.i.d. trials succeed).
- prior agent-optimization work ``eval/base.py`` combined_stderr (mixes between-sample and within-sample
  trial error).
"""

from __future__ import annotations

import math
from typing import Sequence


def mean(xs: Sequence[float]) -> float:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


def stderr(xs: Sequence[float]) -> float:
    """Standard error of the mean across samples."""
    xs = list(xs)
    n = len(xs)
    if n < 2:
        return 0.0
    m = mean(xs)
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return math.sqrt(var / n)


def combined_stderr(per_task_means: Sequence[float], per_task_stderrs: Sequence[float],
                    n_trials: int | Sequence[int] | None = None) -> float:
    """SE of the overall mean over a FIXED task set (trial noise only).

    Estimand: the mean reward on *these* tasks, re-measured with fresh trials.
    Each task mean has its own trial SE ``se_i``; the tasks are independent, so
    SE = sqrt(sum(se_i^2)) / n. It shrinks like 1/sqrt(trials).

    Why not add the between-task variance too: the spread of per-task means
    already contains each task's trial noise, so adding both counted that noise
    twice (SE inflated 1.5-3x, barely shrinking with more trials; issue #765).
    The between-task term answers a different question (generalising to new
    tasks) and is not what a gate on a fixed val set needs.

    ``n_trials`` (one int, or one count per task) says how many valid trials
    each task had. A task with only 1 trial has ``se_i`` = 0 because its noise
    was never measured, not because it is certain. So its noise is estimated
    from the pooled within-task variance of the tasks with 2+ trials
    (variance / 1). If that pooled variance is 0 (nothing measured the noise),
    or no task has 2+ trials, we fall back to the between-task SE of the means
    (sd/sqrt(n)); with one trial that includes trial noise exactly once. The
    same fallback is used when every task has 2+ trials but every ``se_i`` is
    0: a few matching trials can happen by chance (p near 0 or 1), so they do
    not prove the agent is repeatable and the gate keeps a non-zero bar. When
    the counts are unknown (None) the fallback is used only if every ``se_i``
    is 0.
    """
    means = list(per_task_means)
    ses = list(per_task_stderrs)
    n = len(means)
    if n == 0:
        return 0.0
    counts = None
    if n_trials is not None:
        counts = [n_trials] * n if isinstance(n_trials, int) else list(n_trials)
        if len(counts) != n:
            counts = None
    if counts is None:
        if any(s > 0 for s in ses):
            return math.sqrt(sum(s * s for s in ses)) / n
        return stderr(means)
    multi = [i for i in range(n) if counts[i] >= 2]
    if not multi:
        if any(s > 0 for s in ses):
            return math.sqrt(sum(s * s for s in ses)) / n
        return stderr(means)
    var = sum(ses[i] ** 2 for i in multi)
    if var <= 0:
        # Every task agreed with itself. With few trials that is often chance
        # (p near 0 or 1), so it does not prove repeatability: keep a floor.
        return stderr(means)
    singles = n - len(multi)
    if singles:
        # se_i^2 * k_i is the sample variance of task i's trials
        pooled = (sum(ses[i] ** 2 * counts[i] * (counts[i] - 1) for i in multi)
                  / sum(counts[i] - 1 for i in multi))
        if pooled <= 0:
            return stderr(means)
        var += singles * pooled
    return math.sqrt(var) / n


def pass_k(trial_rewards: Sequence[float], k: int, threshold: float = 1.0) -> float | None:
    """pass^k: estimated probability that k independent trials all 'pass'.

    A trial 'passes' when its reward >= threshold (default exact success). With
    ``c`` passes out of ``n`` trials, the unbiased estimate of all-k-pass is the
    hypergeometric C(c, k) / C(n, k).

    Returns **None** when the statistic is UNDEFINED (``k < 1`` or ``k > n``) —
    never 0.0, which would read as "0% reliable" instead of "not enough trials"
    (issue #112). Callers must not coerce the None to a number.
    """
    rewards = list(trial_rewards)
    n = len(rewards)
    if k < 1 or k > n:
        return None
    c = sum(1 for r in rewards if r >= threshold)
    if c < k:
        return 0.0
    return math.comb(c, k) / math.comb(n, k)


def pass_at_k(trial_rewards: Sequence[float], k: int, threshold: float = 1.0) -> float:
    """pass@k: estimated probability that AT LEAST ONE of k trials passes.

    Capability (vs pass^k's reliability). With c passes of n trials, the chance
    that a random k-subset contains no pass is C(n-c, k)/C(n, k); pass@k is its
    complement. Returns 1 if any trial passes and k>=n.
    """
    rewards = list(trial_rewards)
    n = len(rewards)
    if k <= 0 or n == 0:
        return 0.0
    k = min(k, n)
    c = sum(1 for r in rewards if r >= threshold)
    if c == 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def bootstrap_ci(xs: Sequence[float], confidence: float = 0.95, resamples: int = 2000,
                 seed: int = 0) -> tuple[float, float]:
    """Percentile bootstrap CI for the mean (Koehn'04). Deterministic given seed."""
    import random
    xs = list(xs)
    n = len(xs)
    if n == 0:
        return (0.0, 0.0)
    if n == 1:
        return (xs[0], xs[0])
    rng = random.Random(seed)
    means = []
    for _ in range(resamples):
        means.append(sum(xs[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    lo_i = int((1 - confidence) / 2 * resamples)
    hi_i = int((1 + confidence) / 2 * resamples) - 1
    return (means[max(0, lo_i)], means[min(resamples - 1, hi_i)])


def aggregate(per_task_means: Sequence[float]) -> float:
    """Headline score = mean reward across tasks."""
    return mean(per_task_means)
