"""Confidence scoring and its calibration.

A guardrail that says "blocked" and nothing else forces a human to re-derive the
answer every time. A number that claims to be a probability and is not one is
worse: people stop believing it after the first confident wrong answer.

So the score is produced in two steps. A raw score is a deterministic function
of the findings: each finding subtracts a penalty for its severity. That raw
score is then mapped through a logistic fitted on the labelled corpus, so the
published number means "the fraction of queries scoring this that were actually
correct". Fitting happens on one half of the corpus and every calibration number
in the README is measured on the other half.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .findings import Finding

# Penalty applied to the raw score per finding, by severity. Repeat findings of
# the same class are damped: three missing filters is not three times as wrong
# as one, it is one query that ignored the contract.
SEVERITY_PENALTY = {
    "critical": 0.75,
    "high": 0.45,
    "medium": 0.18,
    "low": 0.05,
    "info": 0.0,
}
REPEAT_DAMPING = 0.4


@dataclass(frozen=True)
class Calibrator:
    """Logistic map from raw score to calibrated probability of correctness."""

    slope: float
    intercept: float
    fitted_on: int = 0
    source: str = "default"

    def __call__(self, raw: float) -> float:
        z = self.slope * raw + self.intercept
        return 1.0 / (1.0 + math.exp(-max(-40.0, min(40.0, z))))

    def to_dict(self) -> dict:
        return {
            "slope": self.slope,
            "intercept": self.intercept,
            "fitted_on": self.fitted_on,
            "source": self.source,
        }


DEFAULT_CALIBRATOR = Calibrator(slope=6.0, intercept=-3.0, source="default")


def raw_score(findings: list[Finding]) -> float:
    """Deterministic score in [0, 1]. 1.0 means nothing was found."""
    seen: dict[str, int] = {}
    total = 0.0
    for finding in sorted(findings, key=lambda f: -f.rank):
        count = seen.get(finding.defect_class, 0)
        penalty = SEVERITY_PENALTY.get(finding.severity, 0.1) * (REPEAT_DAMPING**count)
        seen[finding.defect_class] = count + 1
        total += penalty
    return max(0.0, min(1.0, 1.0 - total))


def load_calibrator(path: Path) -> Calibrator:
    if not path.is_file():
        return DEFAULT_CALIBRATOR
    data = json.loads(path.read_text(encoding="utf-8"))
    return Calibrator(
        slope=float(data["slope"]),
        intercept=float(data["intercept"]),
        fitted_on=int(data.get("fitted_on", 0)),
        source=data.get("source", "fitted"),
    )


def save_calibrator(path: Path, calibrator: Calibrator) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(calibrator.to_dict(), indent=2) + "\n", encoding="utf-8")


def fit_calibrator(scores: list[float], labels: list[int]) -> Calibrator:
    """Platt scaling by gradient descent on log loss.

    Written out rather than pulled from a library: it is twelve lines, it keeps
    the dependency list to what the warehouse work already needs, and the fit is
    reproducible because the starting point and step count are fixed.
    """
    x = np.asarray(scores, dtype=float)
    y = np.asarray(labels, dtype=float)
    if len(x) == 0 or len(set(labels)) < 2:
        return DEFAULT_CALIBRATOR
    slope, intercept = 6.0, -3.0
    lr = 0.5
    for _ in range(4000):
        z = np.clip(slope * x + intercept, -40, 40)
        p = 1.0 / (1.0 + np.exp(-z))
        err = p - y
        slope -= lr * float(np.mean(err * x))
        intercept -= lr * float(np.mean(err))
    return Calibrator(slope=float(slope), intercept=float(intercept), fitted_on=len(x), source="fitted")


def brier_score(probs: list[float], labels: list[int]) -> float:
    p = np.asarray(probs, dtype=float)
    y = np.asarray(labels, dtype=float)
    return float(np.mean((p - y) ** 2))


def log_loss(probs: list[float], labels: list[int]) -> float:
    p = np.clip(np.asarray(probs, dtype=float), 1e-9, 1 - 1e-9)
    y = np.asarray(labels, dtype=float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def reliability_curve(probs: list[float], labels: list[int], bins: int = 10) -> list[dict]:
    """Equal-width bins with predicted mean, observed rate and count."""
    p = np.asarray(probs, dtype=float)
    y = np.asarray(labels, dtype=float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    out: list[dict] = []
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        mask = (p >= lo) & (p < hi) if i < bins - 1 else (p >= lo) & (p <= hi)
        n = int(mask.sum())
        out.append(
            {
                "bin_low": round(float(lo), 3),
                "bin_high": round(float(hi), 3),
                "count": n,
                "predicted": round(float(p[mask].mean()), 4) if n else None,
                "observed": round(float(y[mask].mean()), 4) if n else None,
            }
        )
    return out


def expected_calibration_error(probs: list[float], labels: list[int], bins: int = 10) -> float:
    """Weighted mean gap between predicted probability and observed rate.

    ECE on its own cannot rank two scorers, and this repository publishes an ECE
    number, so the limit is written down here rather than discovered later. A
    predictor that answers with the base rate for every input has an ECE of
    exactly zero and carries no information at all. ECE only says the numbers
    are honest, never that they are useful. Read it next to sharpness, which is
    zero for that same constant predictor, and next to the Brier score, which is
    the sum of both effects. All three are reported by `nl2sql-guard evaluate`.
    """
    curve = reliability_curve(probs, labels, bins)
    total = sum(b["count"] for b in curve)
    if total == 0:
        return 0.0
    return float(
        sum(b["count"] / total * abs(b["predicted"] - b["observed"]) for b in curve if b["count"] > 0)
    )


def sharpness(probs: list[float]) -> float:
    """Variance of the predictions: how far the scorer commits away from the base rate.

    The companion to ECE. A constant predictor is perfectly calibrated and has a
    sharpness of zero, which is how you tell the difference between a scorer that
    is honest and a scorer that is useful.
    """
    if not probs:
        return 0.0
    return float(np.var(np.asarray(probs, dtype=float)))
