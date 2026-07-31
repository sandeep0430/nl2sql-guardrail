"""Scoring, calibration metrics, and the dialect targets."""

from __future__ import annotations

import json

import pytest
import sqlglot

from nl2sql_guard.confidence import (
    DEFAULT_CALIBRATOR,
    Calibrator,
    brier_score,
    expected_calibration_error,
    fit_calibrator,
    load_calibrator,
    log_loss,
    raw_score,
    reliability_curve,
    save_calibrator,
    sharpness,
)
from nl2sql_guard.dialects import TARGETS, transpile, transpile_all
from nl2sql_guard.findings import Finding, blocks, max_severity

CERTIFIED = """
SELECT c.region AS region,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue,
       COUNT(DISTINCT o.order_id) AS order_count
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_ts >= TIMESTAMP '2024-01-01 00:00:00'
  AND o.order_ts < TIMESTAMP '2024-04-01 00:00:00'
  AND o.status NOT IN ('cancelled', 'returned')
GROUP BY c.region
ORDER BY net_revenue DESC
"""


def finding(severity: str, defect: str = "fanout_double_count") -> Finding:
    return Finding(rule="X", defect_class=defect, severity=severity, title="t", message="m")


def test_raw_score_is_one_when_nothing_is_found():
    assert raw_score([]) == 1.0


def test_severity_lowers_the_score_monotonically():
    scores = [raw_score([finding(s)]) for s in ("low", "medium", "high", "critical")]
    assert scores == sorted(scores, reverse=True)


def test_repeat_findings_of_one_class_are_damped():
    one = raw_score([finding("high")])
    three = raw_score([finding("high"), finding("high"), finding("high")])
    assert three > 1.0 - 3 * (1.0 - one)
    assert three < one


def test_max_severity_and_block_threshold():
    findings = [finding("low"), finding("high")]
    assert max_severity(findings) == "high"
    assert blocks(findings, "high")
    assert not blocks([finding("medium")], "high")


def test_calibrator_is_monotonic_and_bounded():
    values = [DEFAULT_CALIBRATOR(x / 10) for x in range(11)]
    assert values == sorted(values)
    assert 0.0 <= values[0] < values[-1] <= 1.0


def test_fitting_recovers_a_separable_labelling():
    scores = [0.1, 0.2, 0.3, 0.7, 0.8, 0.9] * 6
    labels = [0, 0, 0, 1, 1, 1] * 6
    fitted = fit_calibrator(scores, labels)
    assert fitted(0.1) < 0.25
    assert fitted(0.9) > 0.75
    assert fitted.fitted_on == len(scores)


def test_fitting_degenerate_labels_falls_back_to_the_default():
    assert fit_calibrator([0.5, 0.6], [1, 1]) is DEFAULT_CALIBRATOR


def test_brier_and_logloss_reward_a_better_calibrator():
    labels = [0, 0, 1, 1] * 5
    good = [0.05, 0.1, 0.9, 0.95] * 5
    bad = [0.5, 0.5, 0.5, 0.5] * 5
    assert brier_score(good, labels) < brier_score(bad, labels)
    assert log_loss(good, labels) < log_loss(bad, labels)


def test_ece_alone_cannot_rank_a_constant_predictor():
    """The reason evaluate reports ECE, Brier and sharpness together.

    A predictor that answers 0.5 for everything on a balanced set is perfectly
    calibrated: every bin's predicted mean equals its observed rate. Its ECE is
    zero, better than the confident and correct predictor's. Sharpness is what
    separates them.
    """
    labels = [0, 0, 1, 1] * 5
    good = [0.05, 0.1, 0.9, 0.95] * 5
    constant = [0.5] * 20
    assert expected_calibration_error(constant, labels, 5) == 0.0
    assert expected_calibration_error(good, labels, 5) > 0.0
    assert sharpness(constant) == 0.0
    assert sharpness(good) > 0.15
    assert brier_score(good, labels) < brier_score(constant, labels)


def test_reliability_curve_bins_cover_everything():
    labels = [0, 1] * 10
    probs = [i / 20 for i in range(20)]
    curve = reliability_curve(probs, labels, bins=5)
    assert sum(bucket["count"] for bucket in curve) == 20


def test_calibrator_round_trips_through_a_file(tmp_path):
    path = tmp_path / "calibration.json"
    save_calibrator(path, Calibrator(slope=3.5, intercept=-1.25, fitted_on=42, source="fitted"))
    loaded = load_calibrator(path)
    assert loaded.slope == pytest.approx(3.5)
    assert loaded.fitted_on == 42
    assert json.loads(path.read_text())["source"] == "fitted"


def test_missing_calibration_file_uses_the_default(tmp_path):
    assert load_calibrator(tmp_path / "absent.json") is DEFAULT_CALIBRATOR


def test_committed_calibration_file_is_fitted(config):
    calibrator = load_calibrator(config.calibration_file)
    assert calibrator.source == "fitted"
    assert calibrator.fitted_on > 50


# -- dialects ----------------------------------------------------------------


def test_snowflake_transpilation_produces_valid_snowflake_sql():
    result = transpile(CERTIFIED, "snowflake")
    assert result.ok, result.error
    # Re-parsed in the target dialect and printed again. If the output were not
    # valid Snowflake this raises, and if the printer disagreed with the parser
    # the round trip would not be stable.
    reparsed = sqlglot.parse_one(result.sql, read="snowflake")
    assert reparsed.sql(dialect="snowflake") == result.sql
    assert "fct_orders" in result.sql


@pytest.mark.parametrize("target", TARGETS)
def test_every_dialect_target_round_trips(target):
    result = transpile(CERTIFIED, target)
    assert result.ok, f"{target}: {result.error}"
    assert result.sql


def test_transpile_all_returns_one_result_per_target():
    results = transpile_all(CERTIFIED)
    assert [r.dialect for r in results] == list(TARGETS)
    assert all(r.ok for r in results)


def test_transpiling_broken_sql_reports_the_error():
    result = transpile("SELECT FROM ((", "snowflake")
    assert not result.ok
    assert result.error


def test_every_corpus_reference_transpiles_to_every_target(config):
    """The whole benchmark, not one statement, against every dialect target."""
    from nl2sql_guard.corpus import load_corpus

    checked = 0
    for item in load_corpus(config.corpus_file):
        for target in TARGETS:
            result = transpile(item.reference_sql, target)
            assert result.ok, f"{item.id} -> {target}: {result.error}"
            sqlglot.parse_one(result.sql, read=target)
            checked += 1
    assert checked >= len(TARGETS) * 80
