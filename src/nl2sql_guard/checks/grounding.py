"""Schema grounding: does every name in the statement exist.

The cheapest failure in generated SQL and the easiest to explain. A model that
has seen a thousand retail schemas will write fct_orders.revenue because a
thousand other warehouses have one. The warehouse rejects it, the user sees a
stack trace, and the trust cost is the same as a wrong number.

Grounding is decided against the curated contract, not against the live
information schema, so it is decidable offline and identical in CI and in
production. Every failure carries a suggestion: the nearest real column by edit
distance, weighted towards the table the reference was qualified with, plus any
business glossary term whose wording is close. That is the difference between
"column not found" and "there is no revenue column on fct_orders, did you mean
gross_amount, or the certified net_revenue metric".
"""

from __future__ import annotations

from ..findings import Finding
from .context import CheckContext


def check_grounding(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(_unknown_tables(ctx))
    findings.extend(_hallucinated_columns(ctx))
    return findings


def _unknown_tables(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[str] = set()
    for scope in ctx.analysis.scopes:
        for source in scope.sources.values():
            if source.kind != "unknown" or not source.raw_name or source.raw_name in seen:
                continue
            seen.add(source.raw_name)
            suggestions = ctx.catalog.suggest_table(source.raw_name)
            findings.append(
                Finding(
                    rule="SCH001",
                    defect_class="unknown_table",
                    severity="critical",
                    title=f"Table {source.raw_name} is not in the semantic contract",
                    scope=scope.name,
                    message=(
                        f"{source.raw_name} does not exist in the {ctx.catalog.name} contract. "
                        + (
                            f"Closest declared tables: {', '.join(suggestions)}. "
                            if suggestions
                            else "No declared table has a similar name. "
                        )
                        + "The warehouse would reject this statement, so the cost is a failed request "
                        "rather than a wrong number, but the user still gets nothing."
                    ),
                    evidence={"table": source.raw_name, "did_you_mean": suggestions},
                    repair=None,
                )
            )
    return findings


def _hallucinated_columns(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[str] = set()
    for scope in ctx.analysis.scopes:
        # An unqualified name can only be judged when every source in the scope
        # is a physical table. With a CTE or a derived table in the FROM list the
        # column may legitimately come from there, and this rule stays quiet.
        all_physical = bool(scope.sources) and all(s.table for s in scope.sources.values())
        output_aliases = _output_aliases(scope)
        for ref in scope.columns:
            if ref.resolution == "missing":
                table = ref.table
            elif (
                ref.resolution == "unknown"
                and ref.alias is None
                and all_physical
                and ref.column.lower() not in output_aliases
            ):
                table = None
            else:
                continue
            key = f"{table or ''}.{ref.column}".lower()
            if key in seen:
                continue
            seen.add(key)
            suggestions = ctx.catalog.suggest_column(ref.column, table)
            metric_hint = _metric_hint(ctx, ref.column)
            where = f"on {table}" if table else "on any table in this query"
            findings.append(
                Finding(
                    rule="SCH002",
                    defect_class="hallucinated_column",
                    severity="critical",
                    title=f"Column {ref.column} does not exist {where}",
                    scope=scope.name,
                    message=(
                        f"The statement reads {ref.raw}, and the contract declares no column {ref.column} "
                        f"{where}. "
                        + (f"Did you mean {', '.join(suggestions)}? " if suggestions else "")
                        + metric_hint
                        + "The model invented a name that is plausible for a retail warehouse and wrong "
                        "for this one."
                    ),
                    evidence={
                        "column": ref.column,
                        "reference": ref.raw,
                        "table": table,
                        "did_you_mean": suggestions,
                    },
                    repair=None,
                )
            )
    return findings


def _output_aliases(scope) -> set[str]:
    """Names the SELECT list introduces.

    ORDER BY net_revenue and GROUP BY order_month refer to a projection alias,
    not to a column of any table. Every dialect this tool targets resolves them
    that way, so they are not evidence of an invented name.
    """
    names: set[str] = set()
    for projection in scope.select.expressions:
        alias = projection.alias_or_name if hasattr(projection, "alias_or_name") else None
        if alias:
            names.add(alias.lower())
    return names


def _metric_hint(ctx: CheckContext, column: str) -> str:
    """If a certified metric covers the invented word, name it."""
    entry = ctx.catalog.glossary_term(column.replace("_", " "))
    if entry is None or not entry.metric:
        return ""
    metric = ctx.catalog.metric(entry.metric)
    if metric is None:
        return ""
    return f"{entry.term!r} is a certified metric here: {metric.name} is {metric.expression}. "
