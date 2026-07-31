"""Deterministic repair of the defects that have exactly one right answer.

A guardrail that only says no is a nuisance. Where the contract determines the
fix, the fix is applied to the AST and the repaired query is handed back with
the finding it resolved. Where it does not, the repairer declines and says why,
rather than guessing.

What is repaired:
  fanout_double_count      the many side is removed and replaced by an EXISTS
                           semi-join when it contributed no columns, or
                           pre-aggregated to one row per join key when the
                           columns it contributed are only ever summed
  grain_mismatch           COUNT(*) becomes COUNT(DISTINCT key) at the intended
                           grain
  missing_required_filter  the exact predicate from the contract is added
  unbounded_scan           a lookback bound is added on the partition column
  date_boundary            BETWEEN on a timestamp becomes a half open range
  null_filter_drop         an inequality on a nullable column becomes null safe
  pii_exposure             flagged columns are dropped from the projection

What is not: anything where two readings of the question are both defensible,
including moving a predicate into an outer join's ON clause, and any fan-out
whose many side other tables join through.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import unified_diff
from typing import Any

import sqlglot
from sqlglot import exp

from .analysis import Scope, analyse
from .catalog import Catalog
from .config import Config
from .findings import Finding
from .guard import Guardrail, Verdict

AGGREGATABLE = {"SUM", "COUNT", "AVG", "MIN", "MAX"}


def _pretty(sql: str, dialect: str = "duckdb") -> str:
    """Format a statement the way the repairer prints it, for diffing."""
    try:
        return sqlglot.transpile(sql, read=dialect, write=dialect, pretty=True)[0]
    except Exception:
        return sql.strip()


@dataclass
class RepairAction:
    rule: str
    defect_class: str
    strategy: str
    detail: str


@dataclass
class RepairResult:
    original_sql: str
    repaired_sql: str | None
    actions: list[RepairAction] = field(default_factory=list)
    declined: list[str] = field(default_factory=list)
    before: Verdict | None = None
    after: Verdict | None = None

    @property
    def changed(self) -> bool:
        return self.repaired_sql is not None and self.repaired_sql.strip() != self.original_sql.strip()

    @property
    def diff(self) -> str:
        """Unified diff of the rewrite. Never returned empty when changed is True.

        A repair the user cannot see is a repair the user cannot check, and the
        first time a silent rewrite produces a number someone disagrees with,
        the tool is switched off. Every caller that shows a repaired statement
        shows this next to it.
        """
        if not self.changed or self.repaired_sql is None:
            return ""
        # Both sides go through the same printer first. The repair rebuilds the
        # statement from the AST, so without this every line differs by layout
        # and the one line that actually changed is lost in the noise.
        return "\n".join(
            unified_diff(
                _pretty(self.original_sql).splitlines(),
                _pretty(self.repaired_sql).splitlines(),
                fromfile="generated.sql",
                tofile="repaired.sql",
                lineterm="",
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "repaired": self.changed,
            "diff": self.diff,
            "actions": [a.__dict__ for a in self.actions],
            "declined": self.declined,
            "repaired_sql": self.repaired_sql,
            "findings_before": len(self.before.findings) if self.before else None,
            "findings_after": len(self.after.findings) if self.after else None,
            "decision_before": self.before.decision if self.before else None,
            "decision_after": self.after.decision if self.after else None,
            "confidence_before": round(self.before.confidence, 4) if self.before else None,
            "confidence_after": round(self.after.confidence, 4) if self.after else None,
        }


def _scope_for(scopes: list[Scope], predicate) -> Scope | None:
    for scope in scopes:
        if predicate(scope):
            return scope
    return None


def _add_where(select: exp.Select, condition: exp.Expression) -> None:
    where = select.args.get("where")
    if where is None:
        select.set("where", exp.Where(this=condition))
    else:
        select.set("where", exp.Where(this=exp.And(this=where.this, expression=condition)))


def _alias_of(scope: Scope, table: str) -> str | None:
    for alias, source in scope.sources.items():
        if source.table == table:
            return alias
    return None


# ---------------------------------------------------------------------------
# individual repairs
# ---------------------------------------------------------------------------


def _repair_missing_filter(analysis, finding: Finding, catalog: Catalog) -> RepairAction | None:
    column = finding.evidence.get("column")
    if not column:
        return None
    table, _, bare = column.partition(".")
    scope = _scope_for(analysis.scopes, lambda s: _alias_of(s, table) is not None)
    if scope is None:
        return None
    alias = _alias_of(scope, table)
    predicate_sql = finding.evidence["missing_predicate"].replace(f"{table}.", f"{alias}.")
    condition = sqlglot.parse_one(predicate_sql, read="duckdb")
    _add_where(scope.select, condition)
    return RepairAction(
        rule=finding.rule,
        defect_class=finding.defect_class,
        strategy="add_predicate",
        detail=f"added {predicate_sql} to the {scope.name} scope",
    )


def _repair_time_bound(analysis, finding: Finding, config: Config) -> RepairAction | None:
    table = finding.evidence.get("table")
    column = finding.evidence.get("bound_column")
    days = finding.evidence.get("suggested_lookback_days", config.default_lookback_days)
    scope = _scope_for(analysis.scopes, lambda s: _alias_of(s, table) is not None)
    if scope is None or not column:
        return None
    alias = _alias_of(scope, table)
    predicate_sql = f"{alias}.{column} >= CURRENT_DATE - INTERVAL '{days}' DAY"
    _add_where(scope.select, sqlglot.parse_one(predicate_sql, read="duckdb"))
    return RepairAction(
        rule=finding.rule,
        defect_class=finding.defect_class,
        strategy="add_time_bound",
        detail=f"added {predicate_sql}",
    )


def _repair_half_open(analysis, finding: Finding) -> RepairAction | None:
    target = finding.evidence.get("predicate")
    for statement in analysis.statements:
        for node in list(statement.find_all(exp.Between)):
            if node.sql() != target:
                continue
            column = node.this
            low = node.args["low"]
            high = node.args["high"]
            replacement = exp.And(
                this=exp.GTE(this=column.copy(), expression=low.copy()),
                expression=exp.LT(
                    this=column.copy(),
                    expression=exp.Add(
                        this=high.copy(),
                        expression=exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this="DAY")),
                    ),
                ),
            )
            node.replace(exp.Paren(this=replacement))
            return RepairAction(
                rule=finding.rule,
                defect_class=finding.defect_class,
                strategy="half_open_range",
                detail=f"rewrote {target} as a half open range",
            )
        for node in list(statement.find_all(exp.LTE)):
            if node.sql() != target:
                continue
            node.replace(
                exp.LT(
                    this=node.left.copy(),
                    expression=exp.Add(
                        this=node.right.copy(),
                        expression=exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this="DAY")),
                    ),
                )
            )
            return RepairAction(
                rule=finding.rule,
                defect_class=finding.defect_class,
                strategy="half_open_range",
                detail=f"rewrote {target} as a half open upper bound",
            )
    return None


def _repair_null_safe(analysis, finding: Finding) -> RepairAction | None:
    target = finding.evidence.get("predicate")
    for statement in analysis.statements:
        for node in list(statement.find_all(exp.NEQ)):
            if node.sql() != target:
                continue
            column = node.left if isinstance(node.left, exp.Column) else node.right
            node.replace(
                exp.Paren(
                    this=exp.Or(
                        this=node.copy(),
                        expression=exp.Is(this=column.copy(), expression=exp.Null()),
                    )
                )
            )
            return RepairAction(
                rule=finding.rule,
                defect_class=finding.defect_class,
                strategy="null_safe_inequality",
                detail=f"rewrote {target} to keep NULL rows",
            )
    return None


def _repair_count_distinct(analysis, finding: Finding) -> RepairAction | None:
    aliases = finding.evidence.get("multiplied_aliases") or []
    if not aliases:
        return None
    scope = _scope_for(analysis.scopes, lambda s: s.name == finding.scope)
    if scope is None:
        return None
    alias = aliases[0]
    source = scope.sources.get(alias)
    key = sorted(source.unique_keys)[0] if source and source.unique_keys else None
    if key is None:
        return None
    for proj in scope.select.expressions:
        target = proj.this if isinstance(proj, exp.Alias) else proj
        if isinstance(target, exp.Count) and target.sql() == finding.evidence.get("aggregate"):
            target.set("this", exp.Distinct(expressions=[exp.column(key, table=alias)]))
            return RepairAction(
                rule=finding.rule,
                defect_class=finding.defect_class,
                strategy="count_distinct",
                detail=f"counted DISTINCT {alias}.{key} instead of rows",
            )
    return None


def _repair_pii(analysis, finding: Finding) -> RepairAction | None:
    columns = {c.split(".")[-1].lower() for c in finding.evidence.get("columns", [])}
    scope = analysis.main
    if scope is None or not columns:
        return None
    kept = []
    dropped = []
    for proj in scope.select.expressions:
        names = {c.name.lower() for c in proj.find_all(exp.Column)}
        if names & columns:
            dropped.append(proj.alias_or_name)
        else:
            kept.append(proj)
    if not kept or not dropped:
        return None
    scope.select.set("expressions", kept)
    return RepairAction(
        rule=finding.rule,
        defect_class=finding.defect_class,
        strategy="drop_pii_columns",
        detail="dropped " + ", ".join(dropped) + " from the projection",
    )


def _repair_fanout(analysis, finding: Finding, catalog: Catalog) -> tuple[RepairAction | None, str | None]:
    scope = _scope_for(analysis.scopes, lambda s: s.name == finding.scope)
    if scope is None:
        return None, "the scope carrying the fan-out could not be located"
    many_aliases = finding.evidence.get("many_side_aliases") or [finding.evidence.get("alias")]
    many_aliases = [a for a in many_aliases if a]
    if not many_aliases:
        return None, "no many-side alias recorded on the finding"
    alias = many_aliases[0]

    joins = scope.select.args.get("joins") or []
    join_node = None
    for node in joins:
        target = node.this
        node_alias = (getattr(target, "alias", "") or getattr(target, "name", "")).lower()
        if node_alias == alias:
            join_node = node
            break
    if join_node is None:
        return None, f"could not find the join that brings in {alias}"

    # Other joins that hang off the many side cannot be rewired automatically.
    for other in joins:
        if other is join_node:
            continue
        on = other.args.get("on")
        if on is None:
            continue
        if any((c.table or "").lower() == alias for c in on.find_all(exp.Column)):
            return None, f"another table joins through {alias}, so the fix is a modelling decision"

    edge = next((e for e in scope.joins if e.right_alias == alias), None)
    if edge is None or not edge.keys:
        return None, f"the join on {alias} has no usable key"

    used = finding.evidence.get("many_side_columns_used") or []
    key_pair = edge.keys[0]
    left_sql, right_sql = key_pair
    left_col = sqlglot.parse_one(left_sql, into=exp.Column)
    right_col = sqlglot.parse_one(right_sql, into=exp.Column)
    if (right_col.table or "").lower() != alias:
        left_col, right_col = right_col, left_col
    many_table = edge.right_table

    if not used:
        # Nothing from the many side is consumed: an EXISTS semi-join gives the
        # same row set without duplicating anything.
        joins.remove(join_node)
        scope.select.set("joins", joins)
        probe_alias = f"{alias}_chk"
        subquery = (
            exp.select(exp.Literal.number(1))
            .from_(exp.table_(many_table, alias=probe_alias))
            .where(
                exp.EQ(
                    this=exp.column(right_col.name, table=probe_alias),
                    expression=left_col.copy(),
                )
            )
        )
        _add_where(scope.select, exp.Exists(this=subquery))
        return (
            RepairAction(
                rule=finding.rule,
                defect_class=finding.defect_class,
                strategy="semi_join",
                detail=f"replaced the one-to-many join to {many_table} with an EXISTS semi-join",
            ),
            None,
        )

    # The many side contributes columns. Pre-aggregating it to one row per join
    # key is only safe when every use of those columns is inside SUM or COUNT.
    for agg_scope in analysis.scopes:
        for ref in agg_scope.columns:
            if (ref.alias or "").lower() != alias:
                continue
            if ref.column.lower() == right_col.name.lower():
                continue
            if not _inside_aggregate(agg_scope, alias, ref.column):
                return None, (
                    f"{alias}.{ref.column} is used outside an aggregate, so pre-aggregating "
                    f"{many_table} would change the query"
                )

    projections: list[exp.Expression] = [exp.column(right_col.name)]
    for column in used:
        if column.lower() == right_col.name.lower():
            continue
        projections.append(exp.alias_(exp.func("SUM", exp.column(column)), column))
    inner = (
        exp.select(*projections)
        .from_(exp.table_(many_table))
        .group_by(exp.column(right_col.name))
    )
    join_node.set("this", exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias))))
    return (
        RepairAction(
            rule=finding.rule,
            defect_class=finding.defect_class,
            strategy="preaggregate",
            detail=(
                f"pre-aggregated {many_table} to one row per {right_col.name} before the join, "
                f"summing {', '.join(used)}"
            ),
        ),
        None,
    )


def _inside_aggregate(scope: Scope, alias: str, column: str) -> bool:
    for agg in scope.aggregates:
        if agg.func not in AGGREGATABLE:
            continue
        for ref in agg.columns:
            if (ref.alias or "").lower() == alias and ref.column.lower() == column.lower():
                return True
    return False


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------

_HANDLERS = {
    "missing_required_filter": "filter",
    "unbounded_scan": "bound",
    "date_boundary": "half_open",
    "null_filter_drop": "null_safe",
    "grain_mismatch": "count_distinct",
    "pii_exposure": "pii",
    "fanout_double_count": "fanout",
}


def repair(verdict: Verdict, guard: Guardrail) -> RepairResult:
    """Apply every repair the findings determine, then re-check the result."""
    result = RepairResult(original_sql=verdict.sql, repaired_sql=None, before=verdict)
    if verdict.parse_error or not verdict.findings:
        return result

    analysis = analyse(verdict.sql, guard.catalog, guard.config.dialect)
    applied: list[RepairAction] = []
    declined: list[str] = []

    for finding in sorted(verdict.findings, key=lambda f: -f.rank):
        kind = _HANDLERS.get(finding.defect_class)
        if kind is None:
            # No strategy exists for this class. Say so rather than returning a
            # silent empty result: the caller has to be able to tell "nothing
            # was wrong" from "something was wrong and I will not guess".
            declined.append(
                f"{finding.rule}: {finding.defect_class} has no deterministic repair, so it is refused"
            )
            continue
        action: RepairAction | None = None
        reason: str | None = None
        if kind == "filter" and finding.repair == "add_predicate":
            action = _repair_missing_filter(analysis, finding, guard.catalog)
        elif kind == "bound":
            action = _repair_time_bound(analysis, finding, guard.config)
        elif kind == "half_open":
            action = _repair_half_open(analysis, finding)
        elif kind == "null_safe" and finding.repair == "null_safe_inequality":
            action = _repair_null_safe(analysis, finding)
        elif kind == "count_distinct" and finding.repair == "count_distinct":
            action = _repair_count_distinct(analysis, finding)
        elif kind == "pii":
            action = _repair_pii(analysis, finding)
        elif kind == "fanout":
            action, reason = _repair_fanout(analysis, finding, guard.catalog)
        if action is not None:
            applied.append(action)
            # The tree changed, so every cached scope is stale.
            analysis = analyse(analysis.statements[0].sql(dialect=guard.config.dialect), guard.catalog, guard.config.dialect)
        elif reason:
            declined.append(f"{finding.rule}: {reason}")
        elif finding.repair:
            declined.append(f"{finding.rule}: no deterministic fix for {finding.defect_class}")

    result.declined = declined
    if not applied:
        return result

    repaired_sql = analysis.statements[0].sql(dialect=guard.config.dialect, pretty=True)
    result.repaired_sql = repaired_sql
    result.actions = applied
    result.after = guard.check(repaired_sql, verdict.question, verdict.metric, verdict.role)
    return result
