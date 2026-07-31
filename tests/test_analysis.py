"""Scope model: aliases, join cardinality, duplication and predicate reasoning."""

from __future__ import annotations

import pytest

from nl2sql_guard.analysis import ParseFailure, analyse, required_filter_satisfied


def test_aliases_resolve_to_physical_tables(catalog):
    analysis = analyse(
        "SELECT o.order_id FROM fct_orders o JOIN dim_customer c ON o.customer_id = c.customer_id",
        catalog,
    )
    scope = analysis.main
    assert scope.sources["o"].table == "fct_orders"
    assert scope.sources["c"].table == "dim_customer"
    assert analysis.tables == ["dim_customer", "fct_orders"]


def test_one_to_many_join_multiplies_the_left_side(catalog):
    analysis = analyse(
        "SELECT SUM(o.gross_amount) FROM fct_orders o JOIN fct_order_items i ON i.order_id = o.order_id",
        catalog,
    )
    scope = analysis.main
    assert scope.joins[0].cardinality == "one_to_many"
    assert scope.sources["o"].multiplied
    assert not scope.sources["i"].multiplied


def test_many_to_one_join_duplicates_the_one_side_without_fanning_out(catalog):
    analysis = analyse(
        "SELECT SUM(o.gross_amount) FROM fct_order_items i JOIN fct_orders o ON i.order_id = o.order_id",
        catalog,
    )
    scope = analysis.main
    assert scope.joins[0].cardinality == "many_to_one"
    assert not scope.sources["o"].multiplied
    assert scope.sources["o"].duplicated


def test_preaggregated_subquery_is_not_a_fanout(catalog):
    analysis = analyse(
        "SELECT SUM(o.gross_amount) FROM fct_orders o "
        "JOIN (SELECT order_id, SUM(quantity) AS q FROM fct_order_items GROUP BY order_id) i "
        "ON i.order_id = o.order_id",
        catalog,
    )
    # Both sides are unique on order_id, so one row meets one row and neither
    # side is repeated. This is the shape the repairer emits for a fan-out, and
    # calling it many_to_one reported the standard fix as the defect.
    assert analysis.main.joins[0].cardinality == "one_to_one"
    assert not analysis.main.sources["o"].multiplied
    assert not analysis.main.sources["i"].duplicated


def test_single_row_subquery_join_is_not_a_cartesian_product(catalog):
    analysis = analyse(
        "WITH a AS (SELECT SUM(gross_amount) AS x FROM fct_orders), "
        "b AS (SELECT SUM(ship_cost) AS y FROM fct_shipments) "
        "SELECT a.x, b.y FROM a, b",
        catalog,
    )
    assert analysis.main.joins[0].cardinality == "many_to_one"


def test_cross_join_of_two_tables_is_a_cartesian_product(catalog):
    analysis = analyse("SELECT COUNT(*) FROM fct_orders o CROSS JOIN dim_store s", catalog)
    assert analysis.main.joins[0].cardinality == "cartesian"


def test_anti_join_does_not_fan_out(catalog):
    analysis = analyse(
        "SELECT COUNT(*) FROM fct_orders o LEFT JOIN fct_shipments sh ON sh.order_id = o.order_id "
        "WHERE sh.shipment_id IS NULL",
        catalog,
    )
    assert analysis.main.joins[0].cardinality == "anti_join"
    assert not analysis.main.sources["o"].multiplied


def test_unqualified_column_on_two_tables_is_ambiguous(catalog):
    analysis = analyse(
        "SELECT region FROM fct_orders o JOIN dim_customer c ON o.customer_id = c.customer_id "
        "JOIN dim_store s ON s.store_id = o.store_id",
        catalog,
    )
    ambiguous = [c for c in analysis.main.columns if c.resolution == "ambiguous"]
    assert ambiguous and ambiguous[0].column == "region"


def test_cte_bodies_are_separate_scopes(catalog):
    analysis = analyse(
        "WITH items AS (SELECT order_id, SUM(quantity) AS units FROM fct_order_items GROUP BY order_id) "
        "SELECT o.channel, SUM(items.units) FROM fct_orders o JOIN items ON items.order_id = o.order_id "
        "GROUP BY o.channel",
        catalog,
    )
    assert [s.name for s in analysis.scopes] == ["cte:items", "main"]
    assert analysis.main.joins[0].cardinality == "one_to_one"


def test_count_star_is_not_a_select_star(catalog):
    assert analyse("SELECT COUNT(*) FROM fct_orders", catalog).main.star_sources == []
    assert analyse("SELECT * FROM fct_orders", catalog).main.star_sources == ["fct_orders"]


@pytest.mark.parametrize(
    ("predicate", "excluded", "satisfied"),
    [
        ("o.status <> 'cancelled'", "cancelled", True),
        ("o.status NOT IN ('cancelled', 'returned')", "returned", True),
        ("o.status IN ('completed', 'shipped')", "cancelled", True),
        ("o.status IN ('completed', 'cancelled')", "cancelled", False),
        ("NOT (o.status = 'cancelled')", "cancelled", True),
        ("o.status = 'completed' OR o.status = 'cancelled'", "cancelled", False),
        ("o.channel = 'online'", "cancelled", False),
    ],
)
def test_required_filter_evaluation(catalog, predicate, excluded, satisfied):
    analysis = analyse(f"SELECT 1 FROM fct_orders o WHERE {predicate}", catalog)
    assert required_filter_satisfied(analysis, "fct_orders", "status", excluded) is satisfied


def test_boolean_required_filter(catalog):
    analysis = analyse("SELECT 1 FROM fct_orders o WHERE o.is_test = FALSE", catalog)
    assert required_filter_satisfied(analysis, "fct_orders", "is_test", True)


def test_outer_join_on_clause_filters_only_its_own_side(catalog):
    """A conjunct reading only the nullable side removes those rows from the match.

    That is how a date spine query applies a metric's filters, so it counts. A
    conjunct that also reads the preserved side is a match condition, not a
    filter, and does not.
    """
    filtering = analyse(
        "SELECT 1 FROM dim_store s LEFT JOIN fct_orders o ON o.store_id = s.store_id "
        "AND o.status <> 'cancelled'",
        catalog,
    )
    assert required_filter_satisfied(filtering, "fct_orders", "status", "cancelled")

    matching = analyse(
        "SELECT 1 FROM dim_store s LEFT JOIN fct_orders o ON o.store_id = s.store_id "
        "AND o.status <> s.channel",
        catalog,
    )
    assert not required_filter_satisfied(matching, "fct_orders", "status", "cancelled")


def test_unparseable_sql_raises(catalog):
    with pytest.raises(ParseFailure):
        analyse("SELECT FROM WHERE GROUP", catalog)


def test_empty_input_raises(catalog):
    with pytest.raises(ParseFailure):
        analyse("   ", catalog)
