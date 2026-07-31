"""The command line surface: every subcommand, its exit code and its output.

Exit codes are the contract with a pipeline, so they are asserted rather than
assumed. The CLI is driven through main(argv) with the environment pointed at
the session warehouse, which is also the check that nothing in the package
hardcodes a path.
"""

from __future__ import annotations

import json

import pytest

from nl2sql_guard.cli import EXIT_BLOCKED, EXIT_CLARIFY, EXIT_ERROR, EXIT_OK, main
from nl2sql_guard.evaluate import run_clarification_eval, run_end_to_end, run_evaluation
from nl2sql_guard.logging_setup import JsonFormatter, setup_logging, sql_fingerprint
from nl2sql_guard.report import report_for_queries

CLEAN_SQL = (
    "SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue "
    "FROM fct_orders o JOIN dim_customer c ON o.customer_id = c.customer_id "
    "WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01' "
    "AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE GROUP BY c.region"
)
FANOUT_SQL = CLEAN_SQL.replace(
    "JOIN dim_customer c ON o.customer_id = c.customer_id",
    "JOIN dim_customer c ON o.customer_id = c.customer_id JOIN fct_order_items i ON i.order_id = o.order_id",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch, config, warehouse_path, tmp_path):
    monkeypatch.setenv("NL2SQL_GUARD_DB_PATH", str(warehouse_path))
    monkeypatch.setenv("NL2SQL_GUARD_REPORT_PATH", str(tmp_path / "report.html"))
    monkeypatch.setenv("NL2SQL_GUARD_EVAL_PATH", str(tmp_path / "evaluation.json"))
    monkeypatch.setenv("NL2SQL_GUARD_LOG_LEVEL", "WARNING")
    monkeypatch.chdir(config.root)


def test_catalog_prints_the_contract(capsys):
    assert main(["catalog"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "fct_orders" in out
    assert "net_revenue" in out
    assert "one_to_many" in out


def test_check_allows_a_clean_statement(capsys):
    assert main(["check", CLEAN_SQL, "--question", "net revenue by region", "--metric", "net_revenue"]) == EXIT_OK
    assert "no findings" in capsys.readouterr().out


def test_check_blocks_a_fanout_and_says_which_join(capsys):
    code = main(["check", FANOUT_SQL, "--question", "net revenue by region", "--metric", "net_revenue"])
    assert code == EXIT_BLOCKED
    out = capsys.readouterr().out
    assert "GRN001" in out
    assert "fct_order_items" in out


def test_check_emits_json_when_asked(capsys):
    main(["check", FANOUT_SQL, "--question", "net revenue by region", "--metric", "net_revenue", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["decision"] == "block"
    assert "fanout_double_count" in payload["defect_classes"]


def test_check_reads_a_statement_from_a_file(tmp_path, capsys):
    path = tmp_path / "query.sql"
    path.write_text(CLEAN_SQL, encoding="utf-8")
    assert main(["check", str(path), "--metric", ""]) == EXIT_OK
    assert "no findings" in capsys.readouterr().out


def test_ask_answers_a_clear_question(capsys):
    code = main(["ask", "What was net revenue by customer segment in 2024?", "--metric", "net_revenue"])
    assert code == EXIT_OK
    out = capsys.readouterr().out
    assert "guardrail checks" in out
    assert "ANSWERED" in out
    assert "enterprise" in out


def test_ask_returns_a_question_when_the_question_is_ambiguous(capsys):
    assert main(["ask", "What was revenue last quarter?"]) == EXIT_CLARIFY
    out = capsys.readouterr().out
    assert "CLARIFICATION NEEDED" in out
    assert "CLR003" in out


def test_ask_refuses_a_dangerous_generation_with_a_plain_reason(capsys, monkeypatch):
    monkeypatch.setenv("NL2SQL_GUARD_ROLE", "analyst")
    code = main(
        [
            "--role",
            "analyst",
            "ask",
            "Give me the contact details for our top spending customers in 2024.",
            "--generator",
            "fixture",
            "--metric",
            "net_revenue",
        ]
    )
    assert code == EXIT_BLOCKED
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "may not read" in out


def test_ask_emits_json(capsys):
    main(["ask", "What was net revenue by customer segment in 2024?", "--metric", "net_revenue", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "answered"
    assert payload["generator"] == "stub"
    assert payload["verdict"]["decision"] == "allow"


def test_explain_lists_and_expands_reason_codes(capsys):
    assert main(["explain"]) == EXIT_OK
    assert "GRN001" in capsys.readouterr().out
    assert main(["explain", "grn001"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Why it matters" in out
    assert main(["explain", "ZZZ999"]) == EXIT_ERROR


def test_repair_shows_the_diff_and_runs_both_statements(capsys):
    missing = CLEAN_SQL.replace(" AND o.is_test = FALSE", "")
    code = main(["repair", missing, "--question", "net revenue by region", "--metric", "net_revenue", "--execute"])
    assert code == EXIT_BLOCKED
    out = capsys.readouterr().out
    assert "add_predicate" in out
    assert "generated" in out and "repaired" in out


def test_an_unknown_role_is_a_contract_error(capsys):
    assert main(["--role", "nobody", "catalog"]) == EXIT_ERROR
    assert "unknown role" in capsys.readouterr().out


def test_dialects_transpiles_to_every_target(capsys):
    assert main(["dialects", CLEAN_SQL]) == EXIT_OK
    out = capsys.readouterr().out
    for dialect in ("snowflake", "tsql", "postgres"):
        assert dialect in out


def test_batch_validates_a_jsonl_stream(tmp_path, capsys):
    source = tmp_path / "in.jsonl"
    target = tmp_path / "out.jsonl"
    source.write_text(
        json.dumps({"id": "a", "sql": CLEAN_SQL, "question": "net revenue by region", "metric": "net_revenue"})
        + "\n"
        + json.dumps({"id": "b", "sql": FANOUT_SQL, "question": "net revenue by region", "metric": "net_revenue"})
        + "\n",
        encoding="utf-8",
    )
    assert main(["batch", "--input", str(source), "--output", str(target), "--repair"]) == EXIT_BLOCKED
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    assert [r["id"] for r in records] == ["a", "b"]
    assert records[0]["decision"] == "allow"
    assert records[1]["decision"] == "block"


def test_batch_rejects_a_line_that_is_not_json(tmp_path):
    source = tmp_path / "bad.jsonl"
    source.write_text("not json at all\n", encoding="utf-8")
    assert main(["batch", "--input", str(source), "--output", str(tmp_path / "out.jsonl")]) == EXIT_ERROR


def test_report_renders_html(tmp_path, capsys):
    output = tmp_path / "one.html"
    assert main(["report", "--output", str(output), "--limit", "2"]) == EXIT_OK
    html = output.read_text(encoding="utf-8")
    assert "<html" in html.lower()
    assert "guardrail" in html.lower()


def test_report_for_queries_handles_a_query_with_no_findings(tmp_path, guard, catalog):
    path = report_for_queries(
        [{"question": "net revenue by region", "sql": CLEAN_SQL, "metric": "net_revenue", "role": "analyst"}],
        guard,
        catalog,
        tmp_path / "clean.html",
        None,
    )
    assert path.is_file()
    assert path.stat().st_size > 1000


# -- the evaluation harness, on a small slice --------------------------------


@pytest.fixture
def small_corpus(tmp_path, config, monkeypatch):
    lines = config.corpus_file.read_text(encoding="utf-8").splitlines()[:6]
    path = tmp_path / "corpus.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("NL2SQL_GUARD_CORPUS_PATH", str(path))
    return path


def test_run_evaluation_produces_a_confusion_matrix(small_corpus, catalog, config):
    import dataclasses

    cfg = dataclasses.replace(config, corpus_path=small_corpus)
    report = run_evaluation(catalog, cfg, execute=True)
    matrix = report["confusion_matrix"]
    assert matrix["true_positive_flagged_defective"] > 0
    assert matrix["false_positive_flagged_correct"] == 0
    assert report["false_refusal"]["overall"]["false_refusal_rate"] == 0.0
    assert report["latency_ms"]["p50"] > 0


def test_end_to_end_measures_both_providers(small_corpus, catalog, config):
    import dataclasses

    cfg = dataclasses.replace(config, corpus_path=small_corpus)
    for name in ("stub", "fixture"):
        result = run_end_to_end(catalog, cfg, generator_name=name)
        assert result["generator"] == name
        assert result["questions"] == 6
        assert result["attempted"] + result["clarified"] == 6


def test_clarification_eval_reports_both_sides(catalog, config):
    result = run_clarification_eval(catalog, config)
    assert result["ambiguous_recall"] == 1.0
    assert 0.0 < result["benchmark_clarification_rate"] < 0.5


# -- structured logging ------------------------------------------------------


def test_the_logger_emits_one_json_object_per_record(capsys):
    logger = setup_logging("INFO", "json")
    logger.info("validated", extra={"decision": "block", "elapsed_ms": 1.5})
    err = capsys.readouterr().err.strip().splitlines()[-1]
    payload = json.loads(err)
    assert payload["msg"] == "validated"
    assert payload["decision"] == "block"
    assert payload["run_id"]
    assert "level" in payload


def test_the_fingerprint_is_stable_and_does_not_carry_the_sql():
    first = sql_fingerprint(CLEAN_SQL)
    assert first == sql_fingerprint(CLEAN_SQL)
    assert first != sql_fingerprint(FANOUT_SQL)
    assert "SELECT" not in first
    assert len(first) == 12


def test_the_plain_formatter_is_available():
    assert isinstance(JsonFormatter(), JsonFormatter)
