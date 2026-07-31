"""The clarification path, the offline providers, the end to end pipeline and the reason codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nl2sql_guard.clarify import clarify
from nl2sql_guard.empirical import verify_fanout
from nl2sql_guard.execution import Warehouse
from nl2sql_guard.generator import (
    FixtureGenerator,
    HttpGenerator,
    TemplateGenerator,
    build_generator,
)
from nl2sql_guard.pipeline import ANSWERED, CLARIFIED, REFUSED, REPAIRED, ask
from nl2sql_guard.reasons import REASONS, by_family, explain

# -- clarification -----------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "code"),
    [
        ("What was revenue last quarter?", "CLR003"),
        ("Show me revenue by region for 2024.", "CLR001"),
        ("How much did we make?", "CLR004"),
        ("", "CLR004"),
    ],
)
def test_clarification_fires_with_the_right_code(catalog, question, code):
    decision = clarify(question, catalog)
    assert decision.needed
    assert decision.code == code
    assert decision.ask.strip()


def test_naming_the_table_settles_an_ambiguous_term(catalog):
    assert clarify("What was net revenue by customer region in 2024?", catalog, "net_revenue").needed is False
    assert clarify("What was net revenue by region in 2024?", catalog, "net_revenue").needed is True


def test_an_explicit_metric_settles_the_metric_ambiguity(catalog):
    """An empty string means the caller decided no certified metric applies."""
    assert clarify("How much did we make in 2024?", catalog).needed is True
    assert clarify("How much did we make in 2024?", catalog, "").needed is False


def test_every_committed_ambiguous_question_is_detected(catalog, config):
    rows = [
        json.loads(line)
        for line in config.clarification_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows
    for row in rows:
        decision = clarify(row["question"], catalog)
        assert decision.needed, row["id"]
        assert decision.code == row["expect"], row["id"]


# -- generators --------------------------------------------------------------


def test_the_template_generator_writes_a_query_the_guardrail_accepts(catalog, guard):
    sql = TemplateGenerator().generate("What was net revenue by customer segment in 2024?", catalog)
    verdict = guard.check(sql, "What was net revenue by customer segment in 2024?", "net_revenue")
    assert verdict.decision == "allow"
    assert "SUM(fo.gross_amount - fo.discount_amount)" in sql
    assert "fo.status NOT IN ('cancelled', 'returned')" in sql


def test_the_template_generator_is_deterministic(catalog):
    generator = TemplateGenerator()
    question = "Which product categories sold the most units in 2024?"
    assert generator.generate(question, catalog) == generator.generate(question, catalog)


def test_the_fixture_provider_replays_the_corpus(config, catalog):
    generator = FixtureGenerator.from_corpus(config.corpus_file)
    assert len(generator.index) == len(generator.labels)
    question = next(iter(generator.index))
    assert generator.generate(question, catalog).lower().startswith(("select", "with", "insert", "update"))
    with pytest.raises(KeyError, match="no recorded generation"):
        generator.generate("a question nobody asked", catalog)


def test_the_http_generator_refuses_to_pretend(catalog, monkeypatch):
    monkeypatch.delenv("NL2SQL_GUARD_LLM_ENDPOINT", raising=False)
    with pytest.raises(RuntimeError, match="ships no model credentials"):
        HttpGenerator().generate("anything", catalog)


def test_build_generator_rejects_an_unknown_name():
    with pytest.raises(ValueError, match="unknown generator"):
        build_generator("gpt")


def test_the_fixture_generator_needs_recorded_generations():
    with pytest.raises(ValueError, match="recorded generations"):
        build_generator("fixture", corpus_path=Path("does/not/exist.jsonl"))


# -- the pipeline ------------------------------------------------------------


def test_an_ambiguous_question_stops_before_any_sql_exists(guard, catalog, config):
    answer = ask("What was revenue last quarter?", guard, catalog, config)
    assert answer.outcome == CLARIFIED
    assert answer.sql == ""
    assert answer.clarification.code == "CLR003"


def test_a_clean_question_is_answered_from_the_warehouse(guard, catalog, config, warehouse_path):
    with Warehouse(warehouse_path) as warehouse:
        answer = ask(
            "What was net revenue by customer segment in 2024?",
            guard,
            catalog,
            config,
            metric="net_revenue",
            warehouse=warehouse,
        )
    assert answer.outcome == ANSWERED
    assert answer.result.ok
    assert answer.result.row_count == 3


def test_a_repairable_generation_is_repaired_and_the_diff_is_returned(guard, catalog, config, warehouse_path):
    generator = FixtureGenerator(
        index={
            "net revenue by order channel in 2024": (
                "SELECT o.channel AS channel, SUM(o.gross_amount - o.discount_amount) AS net_revenue "
                "FROM fct_orders o WHERE o.order_date >= DATE '2024-01-01' "
                "AND o.order_date < DATE '2025-01-01' GROUP BY o.channel"
            )
        }
    )
    with Warehouse(warehouse_path) as warehouse:
        answer = ask(
            "net revenue by order channel in 2024",
            guard,
            catalog,
            config,
            generator=generator,
            metric="net_revenue",
            warehouse=warehouse,
        )
    assert answer.outcome == REPAIRED
    assert answer.repair.changed
    diff = answer.repair.diff
    assert diff.startswith("--- generated.sql")
    assert "+  AND fo.is_test = FALSE" in diff or "+  AND o.is_test = FALSE" in diff
    assert answer.result.ok


def test_an_unrepairable_generation_is_refused_not_mangled(guard, catalog, config):
    generator = FixtureGenerator(index={"drop the orders table": "DROP TABLE fct_orders"})
    answer = ask("drop the orders table", guard, catalog, config, generator=generator, metric="")
    assert answer.outcome == REFUSED
    assert answer.executed_sql == ""
    assert answer.repair is not None
    assert not answer.repair.changed
    assert answer.repair.declined


# -- empirical confirmation --------------------------------------------------


def test_a_proved_fanout_is_confirmed_against_the_data(guard, warehouse_path):
    sql = """
    SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue
    FROM fct_orders o
    JOIN dim_customer c ON o.customer_id = c.customer_id
    JOIN fct_order_items i ON i.order_id = o.order_id
    WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
    GROUP BY c.region
    """
    verdict = guard.check(sql, "net revenue by region", "")
    finding = next(f for f in verdict.findings if f.rule == "GRN001")
    with Warehouse(warehouse_path) as warehouse:
        evidence = verify_fanout(finding, verdict.analysis, warehouse)
    assert evidence.measured
    assert evidence.factor > 1.5
    assert evidence.joined_rows > evidence.base_rows
    assert "factor of" in evidence.sentence


def test_missing_warehouse_degrades_to_no_evidence(guard):
    sql = """
    SELECT SUM(o.gross_amount) AS r
    FROM fct_orders o JOIN fct_order_items i ON i.order_id = o.order_id
    WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
    """
    verdict = guard.check(sql, "revenue", "")
    finding = next(f for f in verdict.findings if f.rule == "GRN001")
    evidence = verify_fanout(finding, verdict.analysis, None)
    assert evidence.measured is False
    assert "seed" in evidence.note


# -- reason codes ------------------------------------------------------------


def test_every_rule_code_the_checks_emit_has_an_explanation(guard, config):
    from nl2sql_guard.corpus import load_corpus

    emitted: set[str] = set()
    for item in load_corpus(config.corpus_file):
        for candidate in item.candidates:
            verdict = guard.check(candidate.sql, item.question, item.metric or "", candidate.role or item.role)
            emitted.update(f.rule for f in verdict.findings)
    assert emitted
    assert emitted <= set(REASONS), sorted(emitted - set(REASONS))


def test_explain_is_case_insensitive_and_returns_none_for_junk():
    assert explain("grn001").code == "GRN001"
    assert explain("NOPE") is None
    assert "clarification" in by_family()
