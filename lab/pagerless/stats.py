"""How much of a score is noise: confidence intervals, paired tests, repeat runs.

Everything here works on results files already on disk; no model calls.

- ci(): a bootstrap 95% interval for a share (resample the incidents with
  replacement 10,000 times, read off the 2.5th and 97.5th percentiles). With
  101 incidents, 83% right is really "somewhere from about 75% to 90%".
- paired(): two runs on the same incidents. The difference with a paired
  bootstrap interval, and an exact McNemar test on the incidents where they
  disagree (the only ones that say which is better).
- repeats(): the same investigator run k times on the same incidents.
  pass^k is the share it gets right every time; "flaky" are the incidents it
  gets right only sometimes.

The random seed is fixed, so the report is the same every time it's built.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

RESAMPLES = 10_000
SEED = 20261215


def ci(outcomes: Sequence[bool | int | float], level: float = 0.95, resamples: int = RESAMPLES, seed: int = SEED) -> tuple[float, float]:
    """Percentile bootstrap interval for the mean of 0/1 outcomes."""
    xs = [float(x) for x in outcomes]
    n = len(xs)
    if n == 0:
        return (math.nan, math.nan)
    rng = random.Random(seed)
    means = sorted(sum(xs[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    lo = means[int((1 - level) / 2 * resamples)]
    hi = means[min(resamples - 1, int((1 + level) / 2 * resamples))]
    return (lo, hi)


def mcnemar_p(only_a: int, only_b: int) -> float:
    """Exact two-sided McNemar p-value: of the incidents where exactly one run
    was right, how surprising is a split this lopsided if both were equally good?"""
    n = only_a + only_b
    if n == 0:
        return 1.0
    k = min(only_a, only_b)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def paired(a: dict[str, bool], b: dict[str, bool], resamples: int = RESAMPLES, seed: int = SEED) -> dict:
    """Compares run b against run a on the incidents both have. a and b map incident -> right."""
    common = sorted(set(a) & set(b))
    n = len(common)
    if not n:
        return {"incidents": 0}
    diffs = [float(b[i]) - float(a[i]) for i in common]
    only_a = sum(1 for i in common if a[i] and not b[i])
    only_b = sum(1 for i in common if b[i] and not a[i])
    lo, hi = ci(diffs, resamples=resamples, seed=seed)
    return {"incidents": n, "a_right": sum(a[i] for i in common), "b_right": sum(b[i] for i in common),
            "only_a": only_a, "only_b": only_b, "diff": sum(diffs) / n, "diff_ci": (lo, hi), "p": mcnemar_p(only_a, only_b)}


def repeats(runs: list[dict[str, bool]]) -> dict:
    """runs: k runs, each mapping incident -> right. Only incidents present in all k count."""
    k = len(runs)
    common = sorted(set.intersection(*(set(r) for r in runs))) if runs else []
    n = len(common)
    if not n:
        return {"k": k, "incidents": 0}
    per_run = [sum(r[i] for i in common) / n for r in runs]
    always = [i for i in common if all(r[i] for r in runs)]
    never = [i for i in common if not any(r[i] for r in runs)]
    flaky = [i for i in common if i not in always and i not in never]
    return {"k": k, "incidents": n, "per_run": per_run, "mean": sum(per_run) / k,
            "pass_k": len(always) / n, "pass_k_ci": ci([i in always for i in common]),
            "pass_at_k": (n - len(never)) / n, "flaky": flaky, "never": never}


def fmt_ci(p: float, lo_hi: tuple[float, float]) -> str:
    """'83% (75–90)'."""
    lo, hi = lo_hi
    return f"{p * 100:.0f}% ({lo * 100:.0f}–{hi * 100:.0f})"
