"""Approximation of Strava's published GAP curve, stored in gap_model.json.

Source: https://medium.com/strava-engineering/an-improved-gap-model-8b07ae8886c3
"""

import itertools
import json
from collections.abc import Iterable, Sequence
from pathlib import Path

POINTS: list[list[float]] = json.loads((Path(__file__).with_name('gap_model.json')).read_text())['points']


def _lerp(a: Sequence[float], b: Sequence[float], grade: float) -> float:
    (g0, f0), (g1, f1) = a, b
    return f0 + (grade - g0) / (g1 - g0) * (f1 - f0)


def gap_factor(grade_pct: float) -> float:
    if grade_pct <= POINTS[0][0]:
        return _lerp(POINTS[0], POINTS[1], grade_pct)
    for a, b in itertools.pairwise(POINTS):
        if grade_pct <= b[0]:
            return _lerp(a, b, grade_pct)
    return _lerp(POINTS[-2], POINTS[-1], grade_pct)


def gap_dist(grad_dists: Iterable[tuple[float, float]]) -> float:
    grad_dists = list(grad_dists)
    sign = 1 if sum(g * d for g, d in grad_dists) >= 0 else -1
    return sum(d * gap_factor(sign * g) for g, d in grad_dists)
