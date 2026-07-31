"""Scope and cost bounds.

Estimates are made against the production statistics declared in the contract,
not against the local DuckDB sample. A query that reads 1.2 billion clickstream
rows with no time predicate is a real incident whether or not the local sample
has 240 thousand rows in that table.

Selectivity model, stated plainly because a cost number without its assumptions
is not worth much:
  * both bounds present as date literals: window days / declared days of history
  * one bound only: 0.5 of the declared history, a stated assumption
  * no time predicate: 1.0, the whole table
Column pruning is exact: only the columns the query references are counted, or
every column when the query uses SELECT star.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlglot import exp

from ..analysis import Analysis, own_nodes
from ..catalog import Catalog, Table
from ..findings import Finding
from .context import CheckContext

ONE_BOUND_SELECTIVITY = 0.5
GB = 1024**3


def _literal_date(node: exp.Expression) -> date | None:
    if isinstance(node, exp.Cast):
        return _literal_date(node.this)
    if isinstance(node, exp.Literal) and node.is_string:
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
            try:
                return datetime.strptime(node.this, fmt).date()
            except ValueError:
                continue
    return None


def referenced_columns(analysis: Analysis, table: str) -> set[str]:
    """Columns of a physical table that the statement touches anywhere."""
    cols: set[str] = set()
    for scope in analysis.scopes:
        aliases = {a for a, s in scope.sources.items() if s.table == table}
        if not aliases:
            continue
        if any(a in aliases or a == table for a in scope.star_sources):
            tbl = analysis.catalog.table(table)
            if tbl:
                return set(tbl.column_names)
        for ref in scope.columns:
            if ref.table == table:
                cols.add(ref.column)
    return cols


def time_window(analysis: Analysis, table: Table) -> tuple[bool, int | None]:
    """(has any time predicate, window in days when both bounds are literals)."""
    candidates = [c for c in (table.time_column, table.partition_column) if c]
    if not candidates:
        return True, None
    has_predicate = False
    lo: date | None = None
    hi: date | None = None
    for column in candidates:
        for scope in analysis.scopes:
            for pred in [*scope.predicates, *scope.join_conditions]:
                for node in own_nodes(pred):
                    if isinstance(node, exp.Between) and _is_col(node.this, scope, analysis.catalog, table.name, column):
                        has_predicate = True
                        lo = lo or _literal_date(node.args.get("low"))
                        hi = hi or _literal_date(node.args.get("high"))
                    elif isinstance(node, exp.GTE | exp.GT | exp.LTE | exp.LT | exp.EQ):
                        left, right = node.left, node.right
                        if _is_col(left, scope, analysis.catalog, table.name, column):
                            has_predicate = True
                            value = _literal_date(right)
                            if isinstance(node, exp.GTE | exp.GT):
                                lo = lo or value
                            elif isinstance(node, exp.LTE | exp.LT):
                                hi = hi or value
                            elif isinstance(node, exp.EQ) and value:
                                lo = hi = value
                        elif _is_col(right, scope, analysis.catalog, table.name, column):
                            has_predicate = True
                    elif isinstance(node, exp.Func) and any(
                        _is_col(a, scope, analysis.catalog, table.name, column)
                        for a in node.args.values()
                        if isinstance(a, exp.Expression)
                    ):
                        has_predicate = True
    if lo and hi:
        return True, max(1, (hi - lo).days + 1)
    return has_predicate, None


def _is_col(node: exp.Expression, scope, catalog: Catalog, table: str, column: str) -> bool:
    if not isinstance(node, exp.Column):
        return False
    if node.name.lower() != column.lower():
        return False
    qualifier = (node.table or "").lower()
    if qualifier:
        source = scope.sources.get(qualifier)
        return bool(source and source.table == table)
    return any(s.table == table for s in scope.sources.values())


def estimate_scan(ctx: CheckContext) -> dict:
    """Per table and total estimated bytes scanned, with the assumptions used."""
    per_table = []
    total = 0.0
    for name in ctx.analysis.tables:
        table = ctx.catalog.table(name)
        if table is None:
            continue
        cols = referenced_columns(ctx.analysis, name) or set(table.column_names)
        col_bytes = sum(table.column(c).bytes for c in cols if table.column(c))
        bounded, window = time_window(ctx.analysis, table)
        if table.days_of_history and window:
            selectivity = min(1.0, window / table.days_of_history)
            basis = f"{window}d window over {table.days_of_history}d history"
        elif table.days_of_history and bounded:
            selectivity = ONE_BOUND_SELECTIVITY
            basis = "one sided time bound, 0.50 assumed"
        else:
            selectivity = 1.0
            basis = "no time predicate, whole table"
        est = table.row_count * col_bytes * selectivity
        total += est
        per_table.append(
            {
                "table": name,
                "rows": table.row_count,
                "columns_read": sorted(cols),
                "bytes_per_row": col_bytes,
                "selectivity": round(selectivity, 4),
                "selectivity_basis": basis,
                "estimated_bytes": int(est),
            }
        )
    return {"tables": per_table, "estimated_bytes": int(total), "estimated_gb": round(total / GB, 3)}


def check_cost(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    cfg = ctx.config

    # Cartesian products.
    for scope in ctx.analysis.scopes:
        for edge in scope.joins:
            if edge.cardinality != "cartesian":
                continue
            findings.append(
                Finding(
                    rule="CST002",
                    defect_class="cartesian_product",
                    severity="critical",
                    title="Join with no join condition",
                    scope=scope.name,
                    message=(
                        f"{edge.left_alias} is joined to {edge.right_table or edge.right_alias} with no ON "
                        "clause, so every row on one side is paired with every row on the other. At the "
                        "declared production row counts this produces a result set nothing downstream can use."
                    ),
                    evidence={"join": edge.sql},
                    repair=None,
                )
            )

    # Unbounded scans of large facts. A fact with its own time predicate is
    # bounded outright. A fact with none, but joined on a declared path to one
    # that is bounded, is reported at low severity: the engine may prune it
    # dynamically from the join, or it may not, and that is worth saying without
    # blocking an otherwise correct query.
    explicitly_bounded = {
        name
        for name in ctx.analysis.tables
        if (tbl := ctx.catalog.table(name)) is not None
        and (tbl.time_column or tbl.partition_column)
        and time_window(ctx.analysis, tbl)[0]
    }
    for name in ctx.analysis.tables:
        table = ctx.catalog.table(name)
        if table is None or table.row_count < cfg.large_table_rows or not table.days_of_history:
            continue
        bound_col = table.partition_column or table.time_column
        if bound_col is None:
            # The contract declares no time or partition column on this table,
            # so there is no predicate the query could have added. Reporting it
            # would be an instruction the caller cannot follow.
            continue
        if name in explicitly_bounded:
            continue
        anchor = next(
            (
                other
                for other in explicitly_bounded
                if ctx.catalog.joins_between(name, other)
            ),
            None,
        )
        if anchor:
            findings.append(
                Finding(
                    rule="CST001",
                    defect_class="unbounded_scan",
                    severity="low",
                    title=f"{name} is bounded only through its join to {anchor}",
                    message=(
                        f"{name} holds {table.row_count:,} rows and carries no predicate on {bound_col}. It is "
                        f"joined to {anchor}, which is bounded, so an engine that pushes the join filter down "
                        "will prune it. One that does not will read the whole table. Add the equivalent bound "
                        f"on {name}.{bound_col} to make the pruning explicit."
                    ),
                    evidence={
                        "table": name,
                        "rows": table.row_count,
                        "bound_column": bound_col,
                        "bounded_through": anchor,
                    },
                    repair=None,
                )
            )
            continue
        severity = "critical" if table.row_count >= 1_000_000_000 else "high"
        findings.append(
            Finding(
                rule="CST001",
                defect_class="unbounded_scan",
                severity=severity,
                title=f"No time predicate on {name}",
                message=(
                    f"{name} holds {table.row_count:,} rows over {table.days_of_history} days and the query "
                    f"places no predicate on {bound_col}. The whole table is read. Add a bound such as "
                    f"{bound_col} >= CURRENT_DATE - INTERVAL '{cfg.default_lookback_days}' DAY."
                ),
                evidence={
                    "table": name,
                    "rows": table.row_count,
                    "bound_column": bound_col,
                    "suggested_lookback_days": cfg.default_lookback_days,
                },
                repair="add_time_bound",
            )
        )

    # SELECT star on a wide table.
    for scope in ctx.analysis.scopes:
        for alias in scope.star_sources:
            source = scope.sources.get(alias)
            table = ctx.catalog.table(source.table) if source and source.table else None
            if table is None or len(table.columns) <= cfg.wide_table_columns:
                continue
            findings.append(
                Finding(
                    rule="CST003",
                    defect_class="select_star_wide",
                    severity="medium",
                    title=f"SELECT star on {table.name}",
                    scope=scope.name,
                    message=(
                        f"{table.name} has {len(table.columns)} columns and the query selects all of them. "
                        f"That reads {table.row_bytes} bytes per row instead of only the columns the question "
                        "needs, and it puts every column, including any flagged as personal data, into the "
                        "result set."
                    ),
                    evidence={"table": table.name, "columns": list(table.column_names)},
                    repair=None,
                )
            )

    # Scan budget.
    estimate = estimate_scan(ctx)
    if estimate["estimated_gb"] > cfg.max_scan_gb:
        findings.append(
            Finding(
                rule="CST004",
                defect_class="scan_budget_exceeded",
                severity="high",
                title="Estimated scan is over budget",
                message=(
                    f"Estimated {estimate['estimated_gb']:.2f} GB scanned against a budget of "
                    f"{cfg.max_scan_gb:.2f} GB, using the production row counts in the contract and the "
                    "columns this query actually reads."
                ),
                evidence=estimate,
                repair="add_time_bound",
            )
        )
    return findings
