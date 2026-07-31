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
    undeclared = [e for e in scope.joins if e.cardinality == "undeclared"]
    duplicated = {a for a, src in scope.sources.items() if src.duplicated}
    finest = {a for a in scope.sources if a not in duplicated}
    edge_by_right = {e.right_alias: e for e in fanout_edges}

    # 1. COUNT(*) after a genuine fan-out counts the many side's rows.
    if fanout_edges:
        for agg in scope.aggregates:
            if agg.func != "COUNT" or not agg.star or agg.columns or agg.distinct:
                continue
            multiplied = [a for a, src in scope.sources.items() if src.multiplied]
            if not multiplied:
                continue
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

    # 2. An aggregate whose every column belongs to a duplicated source, while
    # some finer source exists in the same scope, is counting repeats.
    if duplicated and finest:
        for agg in scope.aggregates:
            if agg.func in SAFE_UNDER_DUPLICATION or agg.distinct or agg.star:
                continue
            if agg.func not in SENSITIVE or not agg.columns:
                continue
            aliases = [_alias_for(scope, ref) for ref in agg.columns]
            if any(a is None for a in aliases):
                continue
            if not set(aliases).issubset(duplicated):
                # The aggregate also reads the finest grain, so the expression
                # is evaluated per row of that grain and the repeat is intended.
                continue
            alias = aliases[0]
            source = scope.sources[alias]
            causes = [scope.sources[c] for c in dict.fromkeys(source.duplicated_by) if c in scope.sources]
            fanout_causes = [edge_by_right[c.alias] for c in causes if c.alias in edge_by_right]
            cause_edges = fanout_causes or [
                e for e in scope.joins if e.right_alias == alias and e.cardinality == "many_to_one"
            ]
            cause_text = ", ".join(
                f"{e.right_table or e.right_alias} on {_key_text(e)}" for e in cause_edges
            ) or ", ".join(c.table or c.alias for c in causes)
            severity = "critical" if len(fanout_causes) > 1 else "high"
            many_side_cols = _columns_from(scope, [e.right_alias for e in fanout_causes])
            findings.append(
                Finding(
                    rule="GRN001",
                    defect_class="fanout_double_count",
                    severity=severity,
                    title="Aggregate over rows duplicated by a join",
                    scope=scope.name,
                    message=(
                        f"{agg.sql} aggregates only columns of {source.table or alias}, and the join to "
                        f"{cause_text} repeats every {source.table or alias} row. Each value is counted once "
                        "per row on the finer side. "
                        + (
                            "Two independent one-to-many joins multiply together, so the inflation is the "
                            "product of both. "
                            if len(fanout_causes) > 1
                            else ""
                        )
                        + (
                            "Pre-aggregate the many side to one row per join key before joining."
                            if fanout_causes
                            else "Aggregate at the grain the column is defined at, in a separate scope."
                        )
                    ),
                    evidence={
                        "aggregate": agg.sql,
                        "aggregated_table": source.table or alias,
                        "duplicating_joins": [e.sql for e in cause_edges],
                        "many_side_aliases": [e.right_alias for e in fanout_causes],
                        "many_side_tables": [e.right_table for e in fanout_causes],
                        "many_side_columns_used": many_side_cols,
                        "fanout_edge": bool(fanout_causes),
                    },
                    repair=("preaggregate" if many_side_cols else "drop_fanout_join") if fanout_causes else None,
                )
            )

    # 3. A many-side table joined but never used: pure fan-out, no benefit.
    # A bridge does count as used: fct_order_items contributes no column of its
    # own when it is only there to reach dim_product, but removing it would
    # break the path, so reporting it as a pointless join was wrong.
    for edge in fanout_edges:
        used = _columns_from(scope, [edge.right_alias])
        if _is_bridge(scope, edge):
            continue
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

    # 4. Joins the contract does not declare.
    for edge in undeclared:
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


def _is_bridge(scope: Scope, edge) -> bool:
    """True when a later join reaches another table through this one's alias."""
    for other in scope.joins:
        if other is edge:
            continue
        for left, right in other.keys:
            for key in (left, right):
                if key.lower().startswith(f"{edge.right_alias}."):
                    return True
    return False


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
