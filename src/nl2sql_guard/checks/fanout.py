"""Grain and fan-out analysis.

The flagship check. A one-to-many join multiplies every row accumulated so far,
so an aggregate over a column belonging to the multiplied side counts the same
value once per row on the many side. The query runs, returns a number, and the
number is wrong. No engine, linter or type system objects to it.

The contract declares the cardinality of every legitimate join path, which is
what makes this decidable statically. A join whose key pair is not in the
contract is reported as undeclared rather than assumed safe.
"""

from __future__ import annotations

from ..analysis import Scope
from ..findings import Finding
from .context import CheckContext

# COUNT(DISTINCT x) and MIN/MAX are unaffected by row duplication.
SAFE_UNDER_DUPLICATION = {"MIN", "MAX"}
SENSITIVE = {"SUM", "COUNT", "AVG", "STDDEV", "VARIANCE", "STDDEVPOP", "VARIANCEPOP"}


def _alias_for(scope: Scope, ref) -> str | None:
    if ref.alias and ref.alias.lower() in scope.sources:
        return ref.alias.lower()
    if ref.table:
        matches = [a for a, s in scope.sources.items() if s.table == ref.table]
        if len(matches) == 1:
            return matches[0]
    return None


def check_fanout(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    for scope in ctx.analysis.scopes:
        findings.extend(_check_scope(ctx, scope))
    return findings


def _check_scope(ctx: CheckContext, scope: Scope) -> list[Finding]:
    findings: list[Finding] = []
    fanout_edges = [e for e in scope.joins if e.cardinality == "one_to_many"]
    if not fanout_edges and not any(e.cardinality == "undeclared" for e in scope.joins):
        return findings

    edge_by_right = {e.right_alias: e for e in fanout_edges}

    # 1. Aggregates over a duplicated column.
    for agg in scope.aggregates:
        if agg.func in SAFE_UNDER_DUPLICATION or agg.distinct:
            continue
        if agg.func not in SENSITIVE:
            continue

        if agg.star and not agg.columns:
            multiplied = [a for a, s in scope.sources.items() if s.multiplied]
            if multiplied:
                edge = edge_by_right.get(scope.sources[multiplied[0]].multiplied_by[0])
                many_table = edge.right_table if edge else "the joined table"
                findings.append(
                    Finding(
                        rule="GRN002",
                        defect_class="grain_mismatch",
                        severity="high",
                        title="COUNT(*) counts the wrong grain",
                        scope=scope.name,
                        message=(
                            f"{agg.sql} runs after a one-to-many join to {many_table}, so it counts "
                            f"{many_table} rows, not {scope.sources[multiplied[0]].table or multiplied[0]} rows. "
                            f"Use COUNT(DISTINCT {multiplied[0]}.{_key_of(scope, multiplied[0])}) to count "
                            "the intended grain."
                        ),
                        evidence={
                            "aggregate": agg.sql,
                            "fanout_join": edge.sql if edge else None,
                            "multiplied_aliases": multiplied,
                        },
                        repair="count_distinct",
                    )
                )
            continue

        for ref in agg.columns:
            alias = _alias_for(scope, ref)
            if alias is None:
                continue
            source = scope.sources[alias]
            if not source.multiplied:
                continue
            causes = [edge_by_right[a] for a in source.multiplied_by if a in edge_by_right]
            if not causes:
                continue
            cause_text = ", ".join(
                f"{c.right_table or c.right_alias} on {_key_text(c)} (declared one-to-many)" for c in causes
            )
            severity = "critical" if len(causes) > 1 else "high"
            many_side_cols = _columns_from(scope, [c.right_alias for c in causes])
            findings.append(
                Finding(
                    rule="GRN001",
                    defect_class="fanout_double_count",
                    severity=severity,
                    title="Aggregate over rows duplicated by a one-to-many join",
                    scope=scope.name,
                    message=(
                        f"{agg.sql} aggregates {source.table or alias}.{ref.column}, but the join to "
                        f"{cause_text} repeats every {source.table or alias} row once per matching row on the "
                        f"many side. The aggregate counts each {source.table or alias} value more than once. "
                        + (
                            "Two independent one-to-many joins multiply together, so the inflation is the "
                            "product of both fan-outs. "
                            if len(causes) > 1
                            else ""
                        )
                        + "Pre-aggregate the many side to one row per join key before joining."
                    ),
                    evidence={
                        "aggregate": agg.sql,
                        "aggregated_column": f"{source.table or alias}.{ref.column}",
                        "fanout_joins": [c.sql for c in causes],
                        "many_side_aliases": [c.right_alias for c in causes],
                        "many_side_tables": [c.right_table for c in causes],
                        "many_side_columns_used": many_side_cols,
                    },
                    repair="preaggregate" if many_side_cols else "drop_fanout_join",
                )
            )
            break  # one finding per aggregate is enough

    # 2. A many-side table joined but never used: pure fan-out, no benefit.
    for edge in fanout_edges:
        used = _columns_from(scope, [edge.right_alias])
        if not used and any(s.multiplied for s in scope.sources.values()):
            findings.append(
                Finding(
                    rule="GRN002",
                    defect_class="grain_mismatch",
                    severity="medium",
                    title="One-to-many join contributes no columns",
                    scope=scope.name,
                    message=(
                        f"{edge.right_table or edge.right_alias} is joined on {_key_text(edge)} but no column "
                        "from it is selected, grouped or filtered. The join only multiplies rows. Replace it "
                        "with an EXISTS semi-join, or remove it."
                    ),
                    evidence={"join": edge.sql, "alias": edge.right_alias},
                    repair="semi_join",
                )
            )

    # 3. Joins the contract does not declare.
    for edge in scope.joins:
        if edge.cardinality != "undeclared":
            continue
        findings.append(
            Finding(
                rule="GRN003",
                defect_class="undeclared_join",
                severity="low",
                title="Join path is not in the contract",
                scope=scope.name,
                message=(
                    f"{edge.left_table or edge.left_alias} is joined to {edge.right_table or edge.right_alias} "
                    f"on {_key_text(edge) or 'an unrecognised condition'}. The contract declares no such path, "
                    "so the cardinality is unknown and fan-out cannot be ruled out."
                ),
                evidence={"join": edge.sql, "keys": edge.keys},
                repair=None,
            )
        )

    return findings


def _key_of(scope: Scope, alias: str) -> str:
    source = scope.sources.get(alias)
    if source and source.unique_keys:
        return sorted(source.unique_keys)[0]
    return "id"


def _key_text(edge) -> str:
    return " and ".join(f"{a} = {b}" for a, b in edge.keys)


def _columns_from(scope: Scope, aliases: list[str]) -> list[str]:
    """Columns of the given aliases referenced anywhere except the join keys."""
    wanted = {a.lower() for a in aliases}
    join_key_sql = set()
    for edge in scope.joins:
        for left, right in edge.keys:
            join_key_sql.add(left.lower())
            join_key_sql.add(right.lower())
    out: set[str] = set()
    for ref in scope.columns:
        alias = _alias_for(scope, ref)
        if alias in wanted and ref.raw.lower() not in join_key_sql:
            out.add(ref.column)
    return sorted(out)
