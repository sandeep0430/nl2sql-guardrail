"""Schema grounding: invented tables and invented columns, and what it must not flag."""

from __future__ import annotations

from nl2sql_guard.catalog import ContractError

BASE = """
SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2024-04-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.region
ORDER BY net_revenue DESC
"""


def rules(verdict):
    return {f.rule for f in verdict.findings}


def test_invented_column_on_a_real_table_is_critical(check):
    sql = BASE.replace("o.gross_amount - o.discount_amount", "o.revenue_amount")
    verdict = check(sql, "net revenue by region", "")
    finding = next(f for f in verdict.findings if f.rule == "SCH002")
    assert finding.severity == "critical"
    assert finding.defect_class == "hallucinated_column"
    assert finding.evidence["table"] == "fct_orders"
    assert "fct_orders.gross_amount" in finding.evidence["did_you_mean"]


def test_invented_table_suggests_the_nearest_declared_one(check):
    sql = BASE.replace("FROM fct_orders o", "FROM fct_order o")
    verdict = check(sql, "net revenue by region", "")
    finding = next(f for f in verdict.findings if f.rule == "SCH001")
    assert finding.evidence["did_you_mean"][0] == "fct_orders"


def test_an_unqualified_invented_column_is_caught(check):
    sql = BASE.replace("c.region AS region", "sales_region AS region").replace(
        "GROUP BY c.region", "GROUP BY sales_region"
    )
    verdict = check(sql, "net revenue by region", "")
    assert "SCH002" in rules(verdict)


def test_a_projection_alias_in_order_by_is_not_an_invented_column(check):
    """ORDER BY net_revenue refers to the SELECT alias, not to any table."""
    verdict = check(BASE, "net revenue by region", "net_revenue")
    assert "SCH002" not in rules(verdict)
    assert verdict.findings == []


def test_a_column_coming_from_a_cte_is_not_flagged(check):
    sql = """
    WITH per_order AS (
        SELECT o.order_id AS order_id, o.gross_amount - o.discount_amount AS net_amount
        FROM fct_orders o
        WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2024-04-01'
          AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
    )
    SELECT SUM(net_amount) AS net_revenue FROM per_order
    """
    verdict = check(sql, "net revenue", "")
    assert "SCH002" not in rules(verdict)


def test_the_metric_hint_names_the_certified_definition(check):
    sql = BASE.replace("SUM(o.gross_amount - o.discount_amount)", "SUM(o.revenue)")
    verdict = check(sql, "net revenue by region", "")
    finding = next(f for f in verdict.findings if f.rule == "SCH002")
    assert "net_revenue" in finding.message


def test_glossary_terms_resolve_and_flag_the_ambiguous_ones(catalog):
    assert catalog.glossary_term("region").ambiguous is True
    assert catalog.glossary_term("units").metric == "units_sold"
    assert catalog.glossary_term("not a term") is None
    terms = [t.term for t in catalog.ambiguous_terms("revenue by region and channel")]
    assert terms == ["channel", "region"]


def test_sensitivity_labels_come_from_the_contract(catalog):
    assert catalog.sensitivity("dim_employee", "salary_usd") == "restricted"
    assert catalog.sensitivity("dim_customer", "email") == "pii"
    assert catalog.sensitivity("fct_orders", "gross_amount") == "public"


def test_a_glossary_term_pointing_at_a_missing_column_fails_to_load(tmp_path, repo_root, config):
    contract = (repo_root / "contracts" / "semantic_layer.yml").read_text(encoding="utf-8")
    broken = contract.replace(
        "- {term: sales, maps_to: [fct_orders.gross_amount]",
        "- {term: sales, maps_to: [fct_orders.no_such_column]",
    )
    path = tmp_path / "broken.yml"
    path.write_text(broken, encoding="utf-8")
    from nl2sql_guard.catalog import load_catalog

    try:
        load_catalog(path, config.policy_file)
    except ContractError as exc:
        assert "no_such_column" in str(exc)
    else:  # pragma: no cover - the loader must reject this
        raise AssertionError("a glossary term pointing at a missing column must not load")
