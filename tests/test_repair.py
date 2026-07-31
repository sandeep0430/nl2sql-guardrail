"""Repairs are applied only where the contract decides, and are proved by execution."""

from __future__ import annotations

import pytest

from nl2sql_guard.execution import Warehouse, compare
from nl2sql_guard.repair import repair

FANOUT = """
SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN fct_order_items i ON i.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2024-04-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.region
"""

REFERENCE = """
SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2024-04-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.region
"""


@pytest.fixture(scope="module")
def warehouse(request):
    path = request.getfixturevalue("warehouse_path")
    with Warehouse(path) as wh:
        yield wh


def test_fanout_is_repaired_to_a_semi_join(guard):
    verdict = guard.check(FANOUT, "net revenue by region", "net_revenue")
    fix = repair(verdict, guard)
    assert fix.changed
    assert [a.strategy for a in fix.actions] == ["semi_join"]
    assert "EXISTS" in fix.repaired_sql
    assert fix.after.decision == "allow"


def test_repaired_fanout_returns_the_reference_answer(guard, warehouse):
    verdict = guard.check(FANOUT, "net revenue by region", "net_revenue")
    fix = repair(verdict, guard)
    reference = warehouse.run(REFERENCE)
    broken = warehouse.run(FANOUT)
    repaired = warehouse.run(fix.repaired_sql)
    assert not compare(broken, reference, "net_revenue").identical
    assert compare(repaired, reference, "net_revenue").identical
    inflation = (
        compare(broken, reference, "net_revenue").candidate_total
        / compare(broken, reference, "net_revenue").reference_total
    )
    assert inflation > 2.0


def test_missing_filters_are_added_verbatim_from_the_contract(guard, warehouse):
    sql = REFERENCE.replace("  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE\n", "\n")
    verdict = guard.check(sql, "net revenue by region", "net_revenue")
    fix = repair(verdict, guard)
    assert {a.strategy for a in fix.actions} == {"add_predicate"}
    assert compare(warehouse.run(fix.repaired_sql), warehouse.run(REFERENCE), "net_revenue").identical


def test_timestamp_between_becomes_a_half_open_range(guard, warehouse):
    sql = (
        "SELECT COUNT(DISTINCT o.order_id) AS n FROM fct_orders o "
        "WHERE o.order_ts BETWEEN DATE '2024-03-01' AND DATE '2024-03-31'"
    )
    reference = (
        "SELECT COUNT(DISTINCT o.order_id) AS n FROM fct_orders o "
        "WHERE o.order_date >= DATE '2024-03-01' AND o.order_date < DATE '2024-04-01'"
    )
    fix = repair(guard.check(sql, "orders in march", ""), guard)
    assert fix.changed
    assert compare(warehouse.run(fix.repaired_sql), warehouse.run(reference), "n").identical
    assert not compare(warehouse.run(sql), warehouse.run(reference), "n").identical


def test_preaggregation_when_the_many_side_contributes_a_summed_column(guard):
    sql = (
        "SELECT SUM(o.gross_amount - o.discount_amount) AS net_revenue, SUM(p.amount) AS captured "
        "FROM fct_orders o JOIN fct_payments p ON p.order_id = o.order_id "
        "WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'"
    )
    fix = repair(guard.check(sql, "revenue versus payments", ""), guard)
    assert "preaggregate" in {a.strategy for a in fix.actions}
    assert "GROUP BY" in fix.repaired_sql


def test_preaggregation_declines_when_the_many_side_is_filtered(guard):
    """Folding fct_payments to one row per order would drop the payment_date filter."""
    sql = (
        "SELECT SUM(o.gross_amount - o.discount_amount) AS net_revenue, SUM(p.amount) AS captured "
        "FROM fct_orders o JOIN fct_payments p ON p.order_id = o.order_id "
        "WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01' "
        "AND p.payment_date >= DATE '2024-01-01' AND p.payment_date < DATE '2025-01-01'"
    )
    fix = repair(guard.check(sql, "revenue versus payments", ""), guard)
    assert any("used outside an aggregate" in reason for reason in fix.declined)


def test_repair_declines_when_another_table_joins_through_the_many_side(guard):
    sql = (
        "SELECT p.category, SUM(o.gross_amount) AS r FROM fct_orders o "
        "JOIN fct_order_items i ON i.order_id = o.order_id "
        "JOIN dim_product p ON p.product_id = i.product_id "
        "WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01' GROUP BY p.category"
    )
    fix = repair(guard.check(sql, "revenue by category", ""), guard)
    assert not fix.changed
    assert any("modelling decision" in reason for reason in fix.declined)


def test_pii_columns_are_dropped_from_the_projection(guard):
    sql = "SELECT c.region, MIN(c.email) AS contact FROM dim_customer c GROUP BY c.region"
    fix = repair(guard.check(sql, "regions", "", "support"), guard)
    assert "drop_pii_columns" in {a.strategy for a in fix.actions}
    assert "email" not in fix.repaired_sql.lower()


def test_nothing_to_repair_on_a_clean_query(guard):
    fix = repair(guard.check(REFERENCE, "net revenue by region", "net_revenue"), guard)
    assert not fix.changed
    assert fix.actions == []


def test_unparseable_input_is_not_repaired(guard):
    fix = repair(guard.check("not sql ((", "", ""), guard)
    assert not fix.changed


def test_repair_result_serialises(guard):
    fix = repair(guard.check(FANOUT, "net revenue by region", "net_revenue"), guard)
    data = fix.to_dict()
    assert data["repaired"] is True
    assert data["decision_before"] == "block"
    assert data["findings_after"] == 0
