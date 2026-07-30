"""Correctness heuristics.

These are the defects that do not change the shape of the answer, only its
value, which is why they survive review. Each one is a pattern that has a
specific, explainable consequence rather than a style opinion.
"""

from __future__ import annotations

from sqlglot import exp

from ..analysis import own_nodes
from ..findings import Finding
from .context import CheckContext

NUMERIC_TYPES = {"BIGINT", "INTEGER", "INT", "SMALLINT", "DECIMAL", "DOUBLE", "FLOAT", "NUMERIC"}
TEMPORAL_TYPES = {"DATE", "TIMESTAMP", "DATETIME"}
COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def check_correctness(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(_ambiguous_and_unknown(ctx))
    findings.extend(_implicit_casts(ctx))
    findings.extend(_null_traps(ctx))
    findings.extend(_date_boundaries(ctx))
    return findings


def _ambiguous_and_unknown(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    seen_ambiguous: set[str] = set()
    seen_unknown: set[str] = set()
    for scope in ctx.analysis.scopes:
        for ref in scope.columns:
            if ref.resolution == "ambiguous" and ref.column not in seen_ambiguous:
                seen_ambiguous.add(ref.column)
                findings.append(
                    Finding(
                        rule="COR001",
                        defect_class="ambiguous_column",
                        severity="medium",
                        title=f"Unqualified column {ref.column} exists on more than one table",
                        scope=scope.name,
                        message=(
                            f"{ref.column} is unqualified and appears on {', '.join(ref.candidates)}. "
                            "Which one is used is engine dependent, and the two are different attributes: "
                            "the answer changes depending on which the optimiser picks. Qualify it."
                        ),
                        evidence={"column": ref.column, "candidates": list(ref.candidates)},
                        repair=None,
                    )
                )
            elif ref.resolution == "unknown" and ref.table is None and ref.alias:
                key = ref.raw
                if key in seen_unknown:
                    continue
                seen_unknown.add(key)
                findings.append(
                    Finding(
                        rule="COR005",
                        defect_class="unknown_reference",
                        severity="high",
                        title=f"Reference {ref.raw} does not resolve",
                        scope=scope.name,
                        message=(
                            f"{ref.raw} refers to {ref.alias}, which is not a table, CTE or alias in this "
                            "scope. The model invented a name. The warehouse would reject this, so the cost "
                            "is a failed request rather than a wrong number."
                        ),
                        evidence={"reference": ref.raw, "alias": ref.alias},
                        repair=None,
                    )
                )
    return findings


def _column_type(ctx: CheckContext, scope, node: exp.Expression) -> str | None:
    if not isinstance(node, exp.Column):
        return None
    qualifier = (node.table or "").lower()
    if qualifier:
        source = scope.sources.get(qualifier)
        if not source or not source.table:
            return None
        col = ctx.catalog.column(source.table, node.name)
        return col.type.upper() if col else None
    owners = [s.table for s in scope.sources.values() if s.table and ctx.catalog.column(s.table, node.name)]
    if len(owners) == 1:
        col = ctx.catalog.column(owners[0], node.name)
        return col.type.upper() if col else None
    return None


def _literal_kind(node: exp.Expression) -> str | None:
    if isinstance(node, exp.Cast):
        return None
    if isinstance(node, exp.Boolean):
        return "BOOLEAN"
    if isinstance(node, exp.Literal):
        return "STRING" if node.is_string else "NUMBER"
    return None


def _implicit_casts(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    reported: set[str] = set()
    for scope in ctx.analysis.scopes:
        for pred in scope.predicates:
            for node in own_nodes(pred):
                if not isinstance(node, COMPARISONS):
                    continue
                for col_side, lit_side in ((node.left, node.right), (node.right, node.left)):
                    ctype = _column_type(ctx, scope, col_side)
                    lkind = _literal_kind(lit_side)
                    if ctype is None or lkind is None:
                        continue
                    bad = (
                        (ctype in NUMERIC_TYPES and lkind == "STRING")
                        or (ctype == "VARCHAR" and lkind == "NUMBER")
                        or (ctype in TEMPORAL_TYPES and lkind == "NUMBER")
                        or (ctype == "BOOLEAN" and lkind in {"STRING", "NUMBER"})
                    )
                    if not bad:
                        continue
                    key = node.sql()
                    if key in reported:
                        continue
                    reported.add(key)
                    findings.append(
                        Finding(
                            rule="COR002",
                            defect_class="implicit_cast",
                            severity="medium",
                            title="Comparison forces an implicit cast",
                            scope=scope.name,
                            message=(
                                f"{key} compares a {ctype} column to a {lkind.lower()} literal. The engine "
                                "casts one side to make the comparison work. On most warehouses that also "
                                "disables partition pruning and index use on that column, and on some it "
                                "changes which rows match."
                            ),
                            evidence={"predicate": key, "column_type": ctype, "literal_kind": lkind},
                            repair=None,
                        )
                    )
    return findings


def _null_traps(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    for scope in ctx.analysis.scopes:
        # (a) A WHERE predicate on an outer joined alias turns the outer join
        # back into an inner join.
        for pred in scope.where_predicates:
            if isinstance(pred, exp.Is) and isinstance(pred.expression, exp.Null):
                continue
            touched = set()
            for col in pred.find_all(exp.Column):
                qualifier = (col.table or "").lower()
                if qualifier in scope.outer_join_aliases:
                    touched.add(qualifier)
            if not touched:
                continue
            aliases = ", ".join(sorted(touched))
            findings.append(
                Finding(
                    rule="COR003",
                    defect_class="null_filter_drop",
                    severity="medium",
                    title="WHERE clause cancels an outer join",
                    scope=scope.name,
                    message=(
                        f"{pred.sql()} filters on {aliases}, which is brought in by an outer join. Rows with "
                        f"no match in {aliases} have NULL there, the predicate is not true for NULL, so those "
                        "rows are dropped. The outer join is now an inner join and the unmatched rows the "
                        "question asked about are gone. Move the predicate into the ON clause."
                    ),
                    evidence={"predicate": pred.sql(), "outer_aliases": sorted(touched)},
                    repair="move_to_on",
                )
            )

        # (b) NOT IN against a subquery: one NULL empties the result.
        for pred in scope.predicates:
            for node in own_nodes(pred):
                if isinstance(node, exp.Not) and isinstance(node.this, exp.In):
                    inner = node.this
                elif isinstance(node, exp.In) and isinstance(node.parent, exp.Not):
                    continue
                else:
                    continue
                if inner.args.get("query") is None and not any(
                    isinstance(e, exp.Select | exp.Subquery) for e in inner.expressions
                ):
                    continue
                findings.append(
                    Finding(
                        rule="COR003",
                        defect_class="null_filter_drop",
                        severity="high",
                        title="NOT IN over a subquery that can return NULL",
                        scope=scope.name,
                        message=(
                            "NOT IN evaluates to UNKNOWN as soon as the subquery returns a single NULL, so "
                            "the whole predicate filters everything out and the query returns zero rows "
                            "without an error. Use NOT EXISTS, or add IS NOT NULL inside the subquery."
                        ),
                        evidence={"predicate": node.sql()[:200]},
                        repair=None,
                    )
                )

        # (c) An inequality on a column the contract declares nullable.
        for pred in scope.where_predicates:
            for node in own_nodes(pred):
                if not isinstance(node, exp.NEQ):
                    continue
                for side in (node.left, node.right):
                    if not isinstance(side, exp.Column):
                        continue
                    qualifier = (side.table or "").lower()
                    source = scope.sources.get(qualifier) if qualifier else None
                    table = source.table if source else None
                    if table is None:
                        owners = [
                            s.table for s in scope.sources.values() if s.table and ctx.catalog.column(s.table, side.name)
                        ]
                        table = owners[0] if len(owners) == 1 else None
                    col = ctx.catalog.column(table, side.name) if table else None
                    if col and col.nullable:
                        findings.append(
                            Finding(
                                rule="COR003",
                                defect_class="null_filter_drop",
                                severity="medium",
                                title=f"Inequality on nullable column {table}.{col.name}",
                                scope=scope.name,
                                message=(
                                    f"{node.sql()} silently drops every row where {table}.{col.name} is NULL, "
                                    "because NULL <> anything is UNKNOWN rather than true. The contract "
                                    f"declares {table}.{col.name} nullable. Write "
                                    f"({node.sql()} OR {side.sql()} IS NULL) if those rows belong in the answer."
                                ),
                                evidence={"predicate": node.sql(), "column": f"{table}.{col.name}"},
                                repair="null_safe_inequality",
                            )
                        )
    return findings


def _date_boundaries(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    for scope in ctx.analysis.scopes:
        for pred in scope.predicates:
            for node in own_nodes(pred):
                if isinstance(node, exp.Between):
                    ctype = _column_type(ctx, scope, node.this)
                    if ctype not in {"TIMESTAMP", "DATETIME"}:
                        continue
                    high = node.args.get("high")
                    findings.append(
                        Finding(
                            rule="COR004",
                            defect_class="date_boundary",
                            severity="medium",
                            title="BETWEEN on a timestamp column misses the last day",
                            scope=scope.name,
                            message=(
                                f"{node.sql()} compares a {ctype} column against dates. The upper bound "
                                "becomes midnight at the start of that day, so everything that happened "
                                "during the final day is excluded. Rewrite as a half open range: "
                                f"{node.this.sql()} >= {node.args.get('low').sql()} AND {node.this.sql()} < "
                                f"{high.sql()} + INTERVAL '1' DAY."
                            ),
                            evidence={"predicate": node.sql(), "column_type": ctype},
                            repair="half_open_range",
                        )
                    )
                elif isinstance(node, exp.LTE):
                    ctype = _column_type(ctx, scope, node.left)
                    if ctype not in {"TIMESTAMP", "DATETIME"}:
                        continue
                    if isinstance(node.right, exp.Cast | exp.Literal):
                        findings.append(
                            Finding(
                                rule="COR004",
                                defect_class="date_boundary",
                                severity="medium",
                                title="Inclusive upper bound on a timestamp column",
                                scope=scope.name,
                                message=(
                                    f"{node.sql()} bounds a {ctype} column with <= against a date. Midnight is "
                                    "the start of that day, so the final day's rows are dropped. Use "
                                    f"{node.left.sql()} < {node.right.sql()} + INTERVAL '1' DAY."
                                ),
                                evidence={"predicate": node.sql(), "column_type": ctype},
                                repair="half_open_range",
                            )
                        )
    return findings
