"""Command line entry point.

Exit codes are the contract with a pipeline:
  0  every statement was allowed
  1  at least one statement was blocked
  2  at least one statement was routed to human review and --strict was set
  3  the command could not run (missing contract, missing warehouse, bad input)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from .catalog import Catalog, ContractError, load_catalog
from .config import Config, load_config
from .confidence import save_calibrator
from .corpus import load_corpus
from .dialects import TARGETS, transpile_all
from .evaluate import refit_calibrator, run_evaluation, write_report
from .execution import Warehouse
from .findings import Finding
from .generator import build_generator
from .guard import ALLOW, BLOCK, REVIEW, Guardrail, Verdict
from .logging_setup import RUN_ID, setup_logging, sql_fingerprint
from .repair import repair
from .report import report_for_queries
from .seed import seed_warehouse

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_REVIEW = 2
EXIT_ERROR = 3

SEVERITY_COLOUR = {
    "critical": "bold red",
    "high": "red",
    "medium": "yellow",
    "low": "cyan",
    "info": "dim",
}
DECISION_COLOUR = {ALLOW: "green", REVIEW: "yellow", BLOCK: "bold red"}


def _read_sql(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    path = Path(source)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return source


def _print_verdict(console: Console, verdict: Verdict, show_sql: bool = False) -> None:
    colour = DECISION_COLOUR.get(verdict.decision, "white")
    console.print(
        f"[{colour}]{verdict.decision.upper()}[/{colour}]  "
        f"confidence [bold]{verdict.confidence:.2f}[/bold]  "
        f"severity {verdict.severity}  "
        f"{verdict.elapsed_ms:.1f} ms  "
        f"est. {verdict.scan_estimate.get('estimated_gb', 0):.3f} GB scanned"
    )
    if verdict.metric:
        console.print(f"certified metric: [bold]{verdict.metric}[/bold]")
    if not verdict.findings:
        console.print("[green]no findings[/green]")
    for finding in sorted(verdict.findings, key=lambda f: -f.rank):
        style = SEVERITY_COLOUR.get(finding.severity, "white")
        console.print(f"\n[{style}]{finding.rule} {finding.severity.upper()}[/{style}] {finding.title}")
        console.print(f"  {finding.message}")
        line = _evidence_line(finding)
        if line:
            console.print(f"  [dim]{line}[/dim]")
    if show_sql:
        console.print("\n[dim]--- statement ---[/dim]")
        console.print(verdict.sql.strip())


def _evidence_line(finding: Finding) -> str:
    keys = ("aggregate", "duplicating_joins", "missing_predicate", "certified_expression", "join", "column")
    parts = []
    for key in keys:
        value = finding.evidence.get(key)
        if not value:
            continue
        if isinstance(value, list):
            value = "; ".join(str(v) for v in value)
        parts.append(f"{key}={value}")
    return "  ".join(parts)


def _exit_code(verdicts: Sequence[Verdict], strict: bool) -> int:
    if any(v.decision == BLOCK for v in verdicts):
        return EXIT_BLOCKED
    if strict and any(v.decision == REVIEW for v in verdicts):
        return EXIT_REVIEW
    return EXIT_OK


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_seed(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    counts = seed_warehouse(config.db_file, args.orders or config.seed_orders, config.seed_random_seed)
    table = Table(title=f"seeded {config.db_file}", header_style="bold")
    table.add_column("table")
    table.add_column("rows", justify="right")
    for name, count in counts.items():
        table.add_row(name, f"{count:,}")
    console.print(table)
    return EXIT_OK


def cmd_catalog(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    tables = Table(title=f"{catalog.name} contract v{catalog.version}", header_style="bold")
    tables.add_column("table")
    tables.add_column("grain")
    tables.add_column("rows", justify="right")
    tables.add_column("time column")
    tables.add_column("pii", justify="right")
    for name in sorted(catalog.tables):
        tbl = catalog.tables[name]
        pii = sum(1 for c in tbl.columns if c.pii)
        tables.add_row(
            tbl.name,
            ", ".join(tbl.grain),
            f"{tbl.row_count:,}",
            tbl.partition_column or tbl.time_column or "-",
            str(pii) if pii else "-",
        )
    console.print(tables)

    joins = Table(title="declared join paths", header_style="bold")
    joins.add_column("left")
    joins.add_column("right")
    joins.add_column("on")
    joins.add_column("cardinality")
    for join in catalog.joins:
        style = "red" if join.cardinality == "one_to_many" else ""
        joins.add_row(
            join.left, join.right, f"{join.left_on} = {join.right_on}", join.cardinality, style=style
        )
    console.print(joins)

    metrics = Table(title="certified metrics", header_style="bold")
    metrics.add_column("metric")
    metrics.add_column("grain")
    metrics.add_column("expression")
    metrics.add_column("required filters")
    for name in sorted(catalog.metrics):
        metric = catalog.metrics[name]
        metrics.add_row(
            name,
            ", ".join(metric.grain),
            metric.expression,
            "\n".join(f.sql for f in metric.required_filters) or "-",
        )
    console.print(metrics)

    if args.role:
        role = catalog.policy.role(args.role)
        console.print(f"\nrole [bold]{role.name}[/bold]: {role.description}")
        console.print("denied columns: " + (", ".join(sorted(role.denied_columns)) or "none"))
        console.print("denied tables: " + (", ".join(sorted(role.denied_tables)) or "none"))
    return EXIT_OK


def cmd_check(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    guard = Guardrail(catalog, config)
    sql = _read_sql(args.sql)
    verdict = guard.check(sql, args.question or "", args.metric, args.role or config.role)
    if args.json:
        console.print_json(json.dumps(verdict.to_dict()))
    else:
        _print_verdict(console, verdict, show_sql=args.show_sql)
    if args.report:
        warehouse = Warehouse(config.db_file) if config.db_file.is_file() else None
        try:
            report_for_queries(
                [{"question": args.question or "", "sql": sql, "metric": args.metric, "role": args.role}],
                guard,
                catalog,
                Path(args.report),
                warehouse,
            )
        finally:
            if warehouse:
                warehouse.close()
        console.print(f"\nreport written to {args.report}")
    return _exit_code([verdict], args.strict)


def cmd_repair(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    guard = Guardrail(catalog, config)
    sql = _read_sql(args.sql)
    verdict = guard.check(sql, args.question or "", args.metric, args.role or config.role)
    fix = repair(verdict, guard)

    if args.json:
        payload = {"verdict": verdict.to_dict(include_findings=False), "repair": fix.to_dict()}
        console.print_json(json.dumps(payload))
        return _exit_code([verdict], args.strict)

    _print_verdict(console, verdict)
    console.print("")
    if not fix.changed:
        console.print("[yellow]no deterministic repair available[/yellow]")
        for reason in fix.declined:
            console.print(f"  declined: {reason}")
        return _exit_code([verdict], args.strict)

    for action in fix.actions:
        console.print(f"[green]repair[/green] {action.strategy}: {action.detail}")
    for reason in fix.declined:
        console.print(f"[yellow]declined[/yellow] {reason}")
    console.print("\n[dim]--- repaired statement ---[/dim]")
    console.print(fix.repaired_sql)
    after = fix.after
    if after is not None:
        console.print(
            f"\nafter repair: [{DECISION_COLOUR.get(after.decision, 'white')}]{after.decision.upper()}"
            f"[/{DECISION_COLOUR.get(after.decision, 'white')}] "
            f"confidence {after.confidence:.2f}, {len(after.findings)} findings remaining"
        )

    if args.execute:
        if not config.db_file.is_file():
            console.print("[yellow]no warehouse to execute against; run `nl2sql-guard seed`[/yellow]")
        else:
            with Warehouse(config.db_file) as warehouse:
                before = warehouse.run(sql)
                after_result = warehouse.run(fix.repaired_sql)
                table = Table(title="executed against the local warehouse", header_style="bold")
                table.add_column("query")
                table.add_column("rows", justify="right")
                table.add_column("first row")
                for label, result in (("generated", before), ("repaired", after_result)):
                    table.add_row(
                        label,
                        str(result.row_count) if result.ok else "error",
                        str(result.rows[0]) if result.ok and result.rows else (result.error or "-"),
                    )
                console.print(table)
    return _exit_code([verdict], args.strict)


def cmd_generate(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    generator = build_generator(args.generator or config.generator)
    guard = Guardrail(catalog, config)
    sql = generator.generate(args.question, catalog)
    console.print(f"[dim]generator: {generator.name} (offline, no model call)[/dim]")
    console.print(sql)
    console.print("")
    verdict = guard.check(sql, args.question, args.metric, args.role or config.role)
    _print_verdict(console, verdict)
    return _exit_code([verdict], args.strict)


def cmd_batch(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    guard = Guardrail(catalog, config)
    logger = setup_logging(config.log_level, config.log_format)
    handle = sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")  # noqa: SIM115
    out = sys.stdout if args.output == "-" else open(args.output, "w", encoding="utf-8")  # noqa: SIM115
    verdicts: list[Verdict] = []
    try:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.error("batch line is not valid json", extra={"line": line_no, "error": str(exc)})
                return EXIT_ERROR
            sql = payload.get("sql")
            if not sql:
                logger.error("batch line has no sql field", extra={"line": line_no})
                return EXIT_ERROR
            verdict = guard.check(
                sql, payload.get("question", ""), payload.get("metric"), payload.get("role")
            )
            verdicts.append(verdict)
            record: dict[str, Any] = {"id": payload.get("id", f"line-{line_no}"), **verdict.to_dict()}
            if args.repair and verdict.decision != ALLOW:
                fix = repair(verdict, guard)
                record["repair"] = fix.to_dict()
            out.write(json.dumps(record) + "\n")
            logger.info(
                "validated",
                extra={
                    "id": record["id"],
                    "decision": verdict.decision,
                    "confidence": round(verdict.confidence, 4),
                    "findings": len(verdict.findings),
                    "sql_sha256": sql_fingerprint(sql),
                    "elapsed_ms": round(verdict.elapsed_ms, 3),
                },
            )
    finally:
        if handle is not sys.stdin:
            handle.close()
        if out is not sys.stdout:
            out.close()
    return _exit_code(verdicts, args.strict)


def cmd_evaluate(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    report = run_evaluation(catalog, config, execute=not args.no_execute)
    output = Path(args.output) if args.output else config.eval_file
    write_report(report, output)

    matrix = report["confusion_matrix"]
    detection = report["detection"]
    table = Table(title="detection by defect class", header_style="bold")
    table.add_column("defect class")
    table.add_column("category")
    table.add_column("n", justify="right")
    table.add_column("detected", justify="right")
    table.add_column("flagged", justify="right")
    table.add_column("blocked", justify="right")
    table.add_column("ran without error", justify="right")
    for name, entry in detection["by_defect_class"].items():
        silent = entry["silent_failure_rate"]
        table.add_row(
            name,
            entry["category"],
            str(entry["total"]),
            f"{entry['detection_rate']:.0%}",
            f"{entry['flag_rate']:.0%}",
            f"{entry['block_rate']:.0%}",
            "n/a" if silent is None else f"{silent:.0%}",
        )
    console.print(table)

    summary = Table(title="confusion matrix, positive = not allowed through", header_style="bold")
    summary.add_column("")
    summary.add_column("guardrail flagged", justify="right")
    summary.add_column("guardrail allowed", justify="right")
    summary.add_row(
        "defective (labelled)",
        str(matrix["true_positive_flagged_defective"]),
        str(matrix["false_negative_allowed_defective"]),
    )
    summary.add_row(
        "correct (labelled)",
        str(matrix["false_positive_flagged_correct"]),
        str(matrix["true_negative_allowed_correct"]),
    )
    console.print(summary)

    cal = report["calibration"]
    console.print(
        f"\ncalibration on {cal['holdout_candidates']} held out candidates: "
        f"ECE {cal['holdout_ece_uncalibrated']:.4f} -> {cal['holdout_ece_fitted']:.4f}, "
        f"Brier {cal['holdout_brier_uncalibrated']:.4f} -> {cal['holdout_brier_fitted']:.4f}, "
        f"sharpness {cal['holdout_sharpness_uncalibrated']:.4f} -> {cal['holdout_sharpness_fitted']:.4f}"
    )
    without = report["without_guardrails"]
    if without["defective_executed"]:
        median = without["median_absolute_relative_error"]
        console.print(
            f"without the guardrail: {without['executed_without_error']} of {without['defective_executed']} "
            f"defective generations executed with no error, {without['wrong_value_returned']} returned a "
            "different number than the reference, median absolute relative error "
            + (f"{median:.1%}" if median is not None else "not measurable")
        )
    else:
        console.print("without the guardrail: not measured, this run skipped warehouse execution")
    rep = report["repair"]
    console.print(
        f"repair: {rep['candidates_repaired']} defective generations rewritten, "
        f"{rep['repaired_matching_reference']} of them returned exactly the reference answer"
    )
    console.print(f"\nwritten to {output}")
    return EXIT_OK


def cmd_calibrate(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    calibrator = refit_calibrator(catalog, config)
    save_calibrator(config.calibration_file, calibrator)
    console.print(
        f"fitted on {calibrator.fitted_on} candidates: slope {calibrator.slope:.4f}, "
        f"intercept {calibrator.intercept:.4f} -> {config.calibration_file}"
    )
    return EXIT_OK


def cmd_report(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    guard = Guardrail(catalog, config)
    items = load_corpus(config.corpus_file)
    wanted = args.candidates or []
    queries: list[dict[str, Any]] = []
    for item in items:
        for candidate in item.candidates:
            if wanted and candidate.candidate_id not in wanted:
                continue
            if not wanted and candidate.defect == "none":
                continue
            queries.append(
                {
                    "question": item.question,
                    "sql": candidate.sql,
                    "metric": item.metric or "",
                    "role": candidate.role or item.role,
                    "reference_sql": item.reference_sql,
                    "value_column": item.value_column,
                }
            )
            if not wanted and len(queries) >= args.limit:
                break
        if not wanted and len(queries) >= args.limit:
            break
    if not queries:
        console.print("[yellow]no candidates matched[/yellow]")
        return EXIT_ERROR
    warehouse = Warehouse(config.db_file) if config.db_file.is_file() else None
    try:
        path = report_for_queries(queries, guard, catalog, Path(args.output or config.report_file), warehouse)
    finally:
        if warehouse:
            warehouse.close()
    console.print(f"report written to {path}")
    return EXIT_OK


def cmd_dialects(args: argparse.Namespace, config: Config, catalog: Catalog, console: Console) -> int:
    sql = _read_sql(args.sql)
    table = Table(title="dialect transpilation, output re-parsed in the target", header_style="bold")
    table.add_column("dialect")
    table.add_column("ok")
    table.add_column("output")
    failed = False
    for result in transpile_all(sql, config.dialect, TARGETS):
        failed = failed or not result.ok
        table.add_row(
            result.dialect,
            "[green]yes[/green]" if result.ok else "[red]no[/red]",
            (result.sql or result.error or "")[:120],
        )
    console.print(table)
    return EXIT_OK if not failed else EXIT_ERROR


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nl2sql-guard",
        description="Static validation layer between a natural-language-to-SQL model and the warehouse.",
    )
    parser.add_argument("--role", help="role the query is validated against (see contracts/policy.yml)")
    parser.add_argument("--strict", action="store_true", help="exit non-zero on review as well as block")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("seed", help="build the local DuckDB execution sample")
    p.add_argument("--orders", type=int, help="number of order rows to generate")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("catalog", help="print the semantic contract")
    p.set_defaults(func=cmd_catalog)

    p = sub.add_parser("check", help="validate one statement from a file, a literal or stdin")
    p.add_argument("sql", help="path to a .sql file, a literal statement, or - for stdin")
    p.add_argument("--question", help="the natural language question the SQL was generated for")
    p.add_argument("--metric", help="certified metric the question maps to")
    p.add_argument("--json", action="store_true", help="emit the verdict as JSON")
    p.add_argument("--show-sql", action="store_true", help="echo the statement under the verdict")
    p.add_argument("--report", help="also write an HTML report to this path")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("repair", help="validate and emit a repaired statement")
    p.add_argument("sql", help="path to a .sql file, a literal statement, or - for stdin")
    p.add_argument("--question")
    p.add_argument("--metric")
    p.add_argument("--json", action="store_true")
    p.add_argument("--execute", action="store_true", help="run both statements against the local warehouse")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("generate", help="generate SQL offline for a question and validate it")
    p.add_argument("question")
    p.add_argument("--metric")
    p.add_argument("--generator", choices=["stub", "fixture", "http"])
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("batch", help="validate a JSONL stream, one generation per line")
    p.add_argument("--input", default="-", help="JSONL file or - for stdin")
    p.add_argument("--output", default="-", help="JSONL file or - for stdout")
    p.add_argument("--repair", action="store_true", help="attach a repair to every non-allowed statement")
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("evaluate", help="run the labelled corpus and write the measured results")
    p.add_argument("--output", help="where to write the evaluation JSON")
    p.add_argument("--no-execute", action="store_true", help="skip warehouse execution")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("calibrate", help="refit the confidence calibrator from the corpus")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("report", help="render the HTML validation report")
    p.add_argument("--output", help="where to write the HTML")
    p.add_argument("--limit", type=int, default=6, help="how many defective candidates to include")
    p.add_argument("--candidates", nargs="*", help="explicit candidate ids from the corpus")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("dialects", help="transpile a statement to the warehouse dialect targets")
    p.add_argument("sql")
    p.set_defaults(func=cmd_dialects)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config()
    console = Console(highlight=False, soft_wrap=False)
    logger = setup_logging(config.log_level, config.log_format)
    logger.debug("start", extra={"command": args.command, "run_id": RUN_ID})
    try:
        catalog = load_catalog(config.contract_file, config.policy_file)
        if args.role:
            catalog.policy.role(args.role)
    except ContractError as exc:
        console.print(f"[red]contract error:[/red] {exc}")
        return EXIT_ERROR
    try:
        return int(args.func(args, config, catalog, console))
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        return EXIT_ERROR
    except (ValueError, KeyError) as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
