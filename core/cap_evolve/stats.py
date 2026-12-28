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


def combined_stderr(per_task_means: Sequence[float], per_task_stderrs: Sequence[float]) -> float:
    """SE of the overall mean when the tasks are a sample of the task population.

    The spread of the per-task means already holds each task's trial noise:
    Var(task mean) = between-task variance + trial variance / k. So the SE of the
    task means, ``stderr(means)``, is the whole SE (the clustered SE of Miller 2024,
    "Adding Error Bars to Evals", arXiv:2411.00640). Adding the per-task SEs on top
    counted the trial noise twice (issue #765).

    Floor: ``sqrt(sum(se_i^2)) / n``, the SE of these same tasks re-measured with
    fresh trials. It is never larger than the true population SE, but the sample
    spread can fall below it by chance (two noisy tasks with equal means give a
    spread of 0). The max of the two never exceeds the old sum-of-squares value,
    and it changes smoothly with the data (no jump when one trial flips).
    With one task the floor is the only measurable error.
    """
    means = list(per_task_means)
    ses = list(per_task_stderrs)
    n = len(means)
    if n == 0:
        return 0.0
    trial_se = math.sqrt(sum(s * s for s in ses)) / n
    return max(stderr(means), trial_se)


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
