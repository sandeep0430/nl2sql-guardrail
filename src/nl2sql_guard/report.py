"""Self contained HTML report: what was blocked, why, and what the fix returns."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .catalog import Catalog
from .checks import CHECK_NAMES
from .empirical import verify_fanout
from .execution import Warehouse, compare
from .findings import max_severity
from .guard import Guardrail, Verdict
from .logging_setup import RUN_ID
from .repair import RepairResult, repair

TEMPLATE_DIR = Path(__file__).parent / "templates"

EVIDENCE_KEYS = (
    "aggregate",
    "duplicating_joins",
    "missing_predicate",
    "certified_expression",
    "bound_column",
    "column",
    "columns",
    "marker",
    "join",
)


def _evidence_line(evidence: dict[str, Any]) -> str:
    parts = []
    for key in EVIDENCE_KEYS:
        if key in evidence and evidence[key]:
            value = evidence[key]
            if isinstance(value, list):
                value = "; ".join(str(v) for v in value)
            parts.append(f"{key}: {value}")
    return "  |  ".join(parts)


def _format(value: float | None) -> str:
    if value is None:
        return "n/a"
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:,.2f}"


def build_case(
    verdict: Verdict,
    fix: RepairResult | None = None,
    warehouse: Warehouse | None = None,
    reference_sql: str | None = None,
    value_column: str | None = None,
) -> dict[str, Any]:
    """One card in the report, with the executed values when a warehouse is given."""
    case: dict[str, Any] = {
        "question": verdict.question or "(no question supplied)",
        "decision": verdict.decision,
        "confidence": verdict.confidence,
        "elapsed_ms": round(verdict.elapsed_ms, 2),
        "estimated_gb": verdict.scan_estimate.get("estimated_gb", 0),
        "sql": verdict.sql.strip(),
        "findings": [
            {
                "rule": f.rule,
                "severity": f.severity,
                "defect_class": f.defect_class,
                "scope": f.scope,
                "title": f.title,
                "message": f.message,
                "evidence_line": _evidence_line(f.evidence),
            }
            for f in sorted(verdict.findings, key=lambda f: -f.rank)
        ],
        "checks": _check_panel(verdict),
        "repaired_sql": fix.repaired_sql if fix and fix.changed else None,
        "repair_actions": [a.strategy for a in fix.actions] if fix else [],
        "repair_declined": fix.declined if fix else [],
        "diff": fix.diff if fix and fix.changed else "",
        "fanout_evidence": [],
        # Named value_rows, not values: in Jinja `case.values` resolves to the
        # dict method before the key, so the table silently iterated a builtin.
        "value_rows": [],
        "value_label": value_column or "metric total",
    }

    if verdict.analysis is not None:
        for finding in verdict.findings:
            evidence = verify_fanout(finding, verdict.analysis, warehouse)
            if evidence is not None and evidence.measured:
                case["fanout_evidence"].append(evidence.sentence)

    if warehouse is None or reference_sql is None:
        return case

    reference = warehouse.run(reference_sql)
    rows = []
    candidate = warehouse.run(verdict.sql)
    cand_cmp = compare(candidate, reference, value_column)
    rows.append(
        {
            "label": "generated",
            "rows": cand_cmp.candidate_rows,
            "total": _format(cand_cmp.candidate_total),
            "delta": _delta_text(cand_cmp.candidate_total, cand_cmp.reference_total),
            "wrong": not cand_cmp.identical,
        }
    )
    if fix and fix.changed:
        repaired = warehouse.run(fix.repaired_sql)
        rep_cmp = compare(repaired, reference, value_column)
        rows.append(
            {
                "label": "repaired",
                "rows": rep_cmp.candidate_rows,
                "total": _format(rep_cmp.candidate_total),
                "delta": _delta_text(rep_cmp.candidate_total, rep_cmp.reference_total),
                "wrong": not rep_cmp.identical,
            }
        )
    rows.append(
        {
            "label": "reference (certified)",
            "rows": reference.row_count,
            "total": _format(cand_cmp.reference_total),
            "delta": "baseline",
            "wrong": False,
        }
    )
    case["value_rows"] = rows
    return case


def _check_panel(verdict: Verdict) -> list[dict[str, Any]]:
    """One row per check family: what ran, what it found, how bad."""
    grouped: dict[str, list] = {name: [] for name in CHECK_NAMES}
    for finding in verdict.findings:
        grouped.setdefault(finding.category, []).append(finding)
    return [
        {
            "name": name,
            "status": "pass" if not items else "fail",
            "count": len(items),
            "severity": max_severity(items) if items else "-",
        }
        for name, items in grouped.items()
    ]


def _delta_text(value: float | None, reference: float | None) -> str:
    if value is None or reference in (None, 0):
        return "n/a"
    diff = value - reference
    pct = diff / abs(reference) * 100.0
    if abs(pct) < 0.005:
        return "exact match"
    return f"{diff:+,.2f}  ({pct:+.1f}%)"


def render(
    cases: list[dict[str, Any]],
    catalog: Catalog,
    path: Path,
    title: str = "nl2sql-guardrail validation report",
    tiles: list[dict[str, str]] | None = None,
    role: str = "analyst",
    footer: str = "",
) -> Path:
    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=select_autoescape(["html"]))
    template = env.get_template("report.html.j2")
    html = template.render(
        title=title,
        cases=cases,
        tiles=tiles or [],
        catalog_name=catalog.name,
        catalog_version=catalog.version,
        role=role,
        run_id=RUN_ID,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        footer=footer
        or (
            "Estimated bytes scanned use the production statistics declared in contracts/semantic_layer.yml. "
            "Executed values come from the local DuckDB sample built by `nl2sql-guard seed`."
        ),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def report_for_queries(
    queries: list[dict[str, Any]],
    guard: Guardrail,
    catalog: Catalog,
    path: Path,
    warehouse: Warehouse | None = None,
    title: str = "nl2sql-guardrail validation report",
) -> Path:
    """queries: dicts with question, sql, and optionally metric, role, reference_sql, value_column."""
    cases = []
    blocked = 0
    repaired = 0
    for item in queries:
        verdict = guard.check(
            item["sql"], item.get("question", ""), item.get("metric"), item.get("role")
        )
        fix = repair(verdict, guard) if verdict.decision != "allow" else None
        blocked += int(verdict.decision == "block")
        repaired += int(bool(fix and fix.changed))
        cases.append(
            build_case(
                verdict,
                fix,
                warehouse,
                item.get("reference_sql"),
                item.get("value_column"),
            )
        )
    tiles = [
        {"value": str(len(queries)), "label": "generations validated"},
        {"value": str(blocked), "label": "blocked"},
        {"value": str(repaired), "label": "auto repaired"},
    ]
    return render(cases, catalog, path, title=title, tiles=tiles, role=guard.config.role)
