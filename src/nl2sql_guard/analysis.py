"""Scope-aware model of a generated SQL statement, built on the sqlglot AST.

Everything the checks need is derived here once: which alias points at which
physical table, which joins multiply rows and by which declared cardinality,
which columns each aggregate touches, and which predicates constrain which
column. The checks then read this model rather than re-walking the tree.

Design note: sqlglot's own qualifier is not used. It needs a complete schema and
rewrites the tree, and this tool has to report on SQL that is wrong on purpose,
including unresolvable and ambiguous column references. Resolution here is
explicit so it can return "ambiguous" instead of raising.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from .catalog import Catalog

# CTE name -> (columns the CTE is unique on, whether it returns a single row).
CteIndex = dict[str, tuple[frozenset[str], bool]]


class ParseFailure(ValueError):
    """The candidate SQL did not parse in the configured dialect."""


def parse_statements(sql: str, dialect: str = "duckdb") -> list[exp.Expression]:
    """Parse a script into statements, raising ParseFailure on bad SQL."""
    try:
        parsed = sqlglot.parse(sql, read=dialect)
    except Exception as exc:  # sqlglot raises several error types
        raise ParseFailure(str(exc)) from exc
    statements = [s for s in parsed if s is not None]
    if not statements:
        raise ParseFailure("no statement found")
    return statements


def own_nodes(scope_root: exp.Expression) -> Iterator[exp.Expression]:
    """Walk a scope without descending into nested query scopes.

    Nested Selects (CTE bodies, subqueries, derived tables) are their own scopes
    and are analysed separately, so a fan-out inside a CTE is not attributed to
    the outer query and vice versa.
    """
    stack: list[exp.Expression] = [scope_root]
    while stack:
        node = stack.pop()
        yield node
        for key, value in node.args.items():
            if node is scope_root and key == "with_":
                continue
            children = value if isinstance(value, list) else [value]
            for child in children:
                if not isinstance(child, exp.Expression):
                    continue
                if child is not scope_root and isinstance(child, exp.Select | exp.Subquery | exp.CTE):
                    continue
                stack.append(child)


@dataclass
class Source:
    """One entry in a FROM or JOIN clause."""

    alias: str
    kind: str  # "table", "cte", "derived", "unknown"
    table: str | None  # physical table name when kind == "table"
    # The name as written, kept even when it resolves to nothing, so the
    # grounding rule can say which name was invented.
    raw_name: str = ""
    unique_keys: frozenset[str] = frozenset()
    single_row: bool = False
    # Aliases whose join fanned the row set out: a one-to-many edge or a
    # cartesian product multiplies every row accumulated before it.
    multiplied_by: list[str] = field(default_factory=list)
    # Aliases whose join repeats THIS source's rows. A superset of the above:
    # a many-to-one join does not fan the row set out, but it does repeat every
    # row of the one side once per matching row on the many side.
    duplicated_by: list[str] = field(default_factory=list)

    @property
    def multiplied(self) -> bool:
        return bool(self.multiplied_by)

    @property
    def duplicated(self) -> bool:
        return bool(self.duplicated_by)

    @property
    def label(self) -> str:
        if self.table and self.table != self.alias:
            return f"{self.table} AS {self.alias}"
        return self.alias


@dataclass
class JoinEdge:
    """A join in a scope, with the cardinality the contract declares for it."""

    left_alias: str
    right_alias: str
    left_table: str | None
    right_table: str | None
    keys: list[tuple[str, str]]
    cardinality: str  # many_to_one, one_to_many, one_to_one, cartesian, undeclared
    join_type: str
    sql: str

    @property
    def fans_out(self) -> bool:
        return self.cardinality in {"one_to_many", "cartesian"}


@dataclass
class ColumnRef:
    """A resolved reference to a column, or an unresolved one."""

    raw: str
    alias: str | None
    column: str
    table: str | None
    resolution: str  # "resolved", "derived", "missing", "ambiguous", "unknown"
    candidates: tuple[str, ...] = ()

    @property
    def qualified(self) -> str:
        return f"{self.table}.{self.column}" if self.table else self.column


@dataclass
class AggregateRef:
    """An aggregate expression and the columns it consumes."""

    func: str
    sql: str
    distinct: bool
    star: bool
    columns: list[ColumnRef]
    scope: str


@dataclass
class Scope:
    """One query scope: the outer SELECT, or one CTE or derived table."""

    name: str
    select: exp.Select
    sources: dict[str, Source] = field(default_factory=dict)
    joins: list[JoinEdge] = field(default_factory=list)
    aggregates: list[AggregateRef] = field(default_factory=list)
    group_keys: list[ColumnRef] = field(default_factory=list)
    projected: list[ColumnRef] = field(default_factory=list)
    star_sources: list[str] = field(default_factory=list)
    predicates: list[exp.Expression] = field(default_factory=list)
    where_predicates: list[exp.Expression] = field(default_factory=list)
    # Every ON condition, outer joins included. A date bound parked in an outer
    # join's ON clause does not filter the result, but it does bound the scan.
    join_conditions: list[exp.Expression] = field(default_factory=list)
    outer_join_aliases: set[str] = field(default_factory=set)
    columns: list[ColumnRef] = field(default_factory=list)

    @property
    def tables(self) -> list[str]:
        return sorted({s.table for s in self.sources.values() if s.table})

    @property
    def row_grain(self) -> list[str]:
        """Aliases whose rows are duplicated in this scope's row set."""
        return sorted(a for a, s in self.sources.items() if s.multiplied)


@dataclass
class Analysis:
    """The whole statement: type, scopes, and rolled-up references."""

    sql: str
    dialect: str
    statements: list[exp.Expression]
    statement_kinds: list[str]
    scopes: list[Scope]
    catalog: Catalog

    @property
    def main(self) -> Scope | None:
        return self.scopes[-1] if self.scopes else None

    @property
    def tables(self) -> list[str]:
        out: set[str] = set()
        for scope in self.scopes:
            out.update(scope.tables)
        return sorted(out)

    def scope(self, name: str) -> Scope | None:
        for s in self.scopes:
            if s.name == name:
                return s
        return None

    def all_columns(self) -> list[ColumnRef]:
        out: list[ColumnRef] = []
        for scope in self.scopes:
            out.extend(scope.columns)
        return out

    def predicates_on(self, table: str, column: str) -> list[exp.Expression]:
        """Every top level predicate in any scope that constrains table.column."""
        found: list[exp.Expression] = []
        for scope in self.scopes:
            for pred in scope.predicates:
                for col in pred.find_all(exp.Column):
                    ref = _resolve_column(col, scope, self.catalog)
                    if ref.table == table and ref.column.lower() == column.lower():
                        found.append(pred)
                        break
        return found


# ---------------------------------------------------------------------------
# resolution helpers
# ---------------------------------------------------------------------------


def _resolve_column(node: exp.Column, scope: Scope, catalog: Catalog) -> ColumnRef:
    name = node.name
    qualifier = node.table or None
    if qualifier:
        source = scope.sources.get(qualifier.lower())
        if source is None:
            return ColumnRef(node.sql(), qualifier, name, None, "unknown")
        if source.table:
            if catalog.column(source.table, name) is None:
                # The alias points at a real table that has no such column: the
                # generation invented a name. "missing" rather than "unknown" so
                # the physical table is still carried and the grounding rule can
                # offer a suggestion from that table's columns.
                return ColumnRef(node.sql(), qualifier, name, source.table, "missing")
            return ColumnRef(node.sql(), qualifier, name, source.table, "resolved")
        # A CTE or derived table: the reference is unambiguous, the physical
        # table it came from is resolved in that source's own scope.
        return ColumnRef(node.sql(), qualifier, name, None, "derived")

    owners = [s for s in scope.sources.values() if s.table and catalog.column(s.table, name)]
    derived = [s for s in scope.sources.values() if not s.table]
    if len(owners) == 1 and not derived:
        return ColumnRef(node.sql(), None, name, owners[0].table, "resolved")
    if len(owners) > 1:
        return ColumnRef(
            node.sql(), None, name, None, "ambiguous", tuple(sorted(f"{s.alias}.{name}" for s in owners))
        )
    if len(owners) == 1:
        # One physical owner plus a derived source we cannot introspect.
        return ColumnRef(node.sql(), None, name, owners[0].table, "resolved")
    return ColumnRef(node.sql(), None, name, None, "unknown")


def _source_from_node(node: exp.Expression, cte_grains: CteIndex, catalog: Catalog) -> Source:
    if isinstance(node, exp.Table):
        name = node.name
        alias = (node.alias or name).lower()
        if name.lower() in cte_grains:
            keys, single = cte_grains[name.lower()]
            return Source(alias=alias, kind="cte", table=None, raw_name=name, unique_keys=keys, single_row=single)
        if catalog.has_table(name):
            tbl = catalog.table(name)
            return Source(
                alias=alias, kind="table", table=tbl.name, raw_name=name, unique_keys=frozenset(tbl.grain)
            )
        return Source(alias=alias, kind="unknown", table=None, raw_name=name)
    if isinstance(node, exp.Subquery):
        alias = (node.alias or "derived").lower()
        inner = node.this if isinstance(node.this, exp.Select) else None
        keys = _select_grain(inner) if inner is not None else frozenset()
        return Source(
            alias=alias,
            kind="derived",
            table=None,
            unique_keys=keys,
            single_row=_is_single_row(inner) if inner is not None else False,
        )
    alias = (getattr(node, "alias", None) or type(node).__name__.lower())
    return Source(alias=alias.lower(), kind="unknown", table=None)


def _is_single_row(select: exp.Select) -> bool:
    """A sub-select that aggregates with no GROUP BY returns exactly one row."""
    if select.args.get("group"):
        return False
    return any(isinstance(n, exp.AggFunc) for n in own_nodes(select))


def _select_grain(select: exp.Select) -> frozenset[str]:
    """Columns a sub-select is unique on: its GROUP BY keys, or DISTINCT output."""
    group = select.args.get("group")
    if group:
        keys: set[str] = set()
        for item in group.expressions:
            if isinstance(item, exp.Column):
                keys.add(item.name.lower())
            elif isinstance(item, exp.Literal) and item.is_int:
                idx = int(item.this) - 1
                projections = select.expressions
                if 0 <= idx < len(projections):
                    keys.add(projections[idx].alias_or_name.lower())
        return frozenset(keys)
    if select.args.get("distinct"):
        return frozenset(p.alias_or_name.lower() for p in select.expressions)
    return frozenset()


def _join_keys(on: exp.Expression | None) -> list[tuple[str, str]]:
    """Equality pairs in an ON clause, as (left_sql, right_sql)."""
    if on is None:
        return []
    pairs: list[tuple[str, str]] = []
    stack = [on]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.And):
            stack.extend([node.left, node.right])
        elif isinstance(node, exp.EQ):
            left, right = node.left, node.right
            if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                pairs.append((left.sql(), right.sql()))
    return pairs


def _conjuncts(where: exp.Expression | None) -> list[exp.Expression]:
    if where is None:
        return []
    node = where.this if isinstance(where, exp.Where) else where
    out: list[exp.Expression] = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, exp.And):
            stack.extend([item.left, item.right])
        elif isinstance(item, exp.Paren):
            stack.append(item.this)
        else:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# scope construction
# ---------------------------------------------------------------------------


def _build_scope(name: str, select: exp.Select, cte_grains: CteIndex, catalog: Catalog) -> Scope:
    scope = Scope(name=name, select=select)

    from_clause = select.args.get("from_")
    if from_clause is not None:
        src = _source_from_node(from_clause.this, cte_grains, catalog)
        scope.sources[src.alias] = src

    for join in select.args.get("joins") or []:
        right = _source_from_node(join.this, cte_grains, catalog)
        scope.sources[right.alias] = right
        on = join.args.get("on")
        kind = (join.args.get("kind") or "").upper()
        side = (join.args.get("side") or "").upper()
        join_type = " ".join(p for p in (side, kind, "JOIN") if p)
        keys = _join_keys(on)

        if kind == "CROSS" or (on is None and not join.args.get("using")):
            # A join to a sub-select that returns exactly one row broadcasts a
            # scalar. It is written as a cross join and it is not one.
            cardinality = "many_to_one" if right.single_row else "cartesian"
            edge = JoinEdge(
                left_alias=next(iter(scope.sources)),
                right_alias=right.alias,
                left_table=None,
                right_table=right.table,
                keys=[],
                cardinality=cardinality,
                join_type=join_type or "CROSS JOIN",
                sql=join.sql(),
            )
            scope.joins.append(edge)
            if cardinality == "cartesian":
                for src in scope.sources.values():
                    if src.alias != right.alias:
                        src.multiplied_by.append(right.alias)
                        src.duplicated_by.append(right.alias)
                right.multiplied_by.append("cartesian")
                right.duplicated_by.append("cartesian")
            continue

        cardinality = "undeclared"
        left_alias = ""
        left_table = None
        for left_sql, right_sql in keys:
            l_col = sqlglot.parse_one(left_sql, into=exp.Column)
            r_col = sqlglot.parse_one(right_sql, into=exp.Column)
            # Orient the pair so that the second element belongs to the table
            # being joined in.
            if (r_col.table or "").lower() != right.alias:
                l_col, r_col = r_col, l_col
            if (r_col.table or "").lower() != right.alias:
                continue
            other = scope.sources.get((l_col.table or "").lower())
            if other is None:
                continue
            left_alias, left_table = other.alias, other.table
            right_unique = r_col.name.lower() in {k.lower() for k in right.unique_keys}
            left_unique = bool(other.unique_keys) and l_col.name.lower() in {
                k.lower() for k in other.unique_keys
            }
            # Both sides unique on the key: one row meets one row. This is the
            # shape of a correctly pre-aggregated CTE joined back to the fact,
            # and calling it many_to_one would report the standard fix for a
            # fan-out as a fan-out.
            if right_unique and left_unique:
                cardinality = "one_to_one"
                break
            if right_unique:
                cardinality = "many_to_one"
                break
            if other.table and right.table:
                declared = catalog.find_join(other.table, l_col.name, right.table, r_col.name)
                if declared is not None:
                    cardinality = declared.cardinality
                    break
            if left_unique:
                cardinality = "one_to_many"
                break

        if not left_alias:
            left_alias = next(iter(scope.sources))
        edge = JoinEdge(
            left_alias=left_alias,
            right_alias=right.alias,
            left_table=left_table,
            right_table=right.table,
            keys=keys,
            cardinality=cardinality,
            join_type=join_type,
            sql=join.sql(),
        )
        scope.joins.append(edge)
        if edge.fans_out:
            # The row set grows: every alias accumulated so far is repeated.
            for src in scope.sources.values():
                if src.alias != right.alias:
                    src.multiplied_by.append(right.alias)
                    src.duplicated_by.append(right.alias)
        elif cardinality == "many_to_one" and not right.single_row:
            # The row set does not grow, but the one side is repeated once per
            # matching row on the many side. Summing a column of the one side
            # across that join double counts it just as badly.
            right.duplicated_by.append(left_alias)

    # Predicates: WHERE conjuncts plus HAVING.
    scope.where_predicates.extend(_conjuncts(select.args.get("where")))
    scope.predicates.extend(scope.where_predicates)
    having = select.args.get("having")
    if having is not None:
        scope.predicates.extend(_conjuncts(having.this if hasattr(having, "this") else having))
    # An inner join's ON clause filters exactly like a WHERE clause, so a
    # required metric filter parked there still counts.
    #
    # An outer join's ON clause does not filter the result, with one exception
    # that matters: a conjunct that reads only the nullable side removes those
    # rows from the match, so they contribute NULL to any aggregate over that
    # side. That is exactly how a date spine query applies a metric's filters,
    # and treating it as absent reported the correct form as a violation. The
    # exception is deliberately narrow: it needs every column in the conjunct to
    # belong to the outer-joined alias, and it does not make COUNT(*) safe,
    # which still counts the preserved left row.
    for join in select.args.get("joins") or []:
        on = join.args.get("on")
        side = (join.args.get("side") or "").upper()
        outer = side in {"LEFT", "RIGHT", "FULL"}
        target = join.this
        alias = (getattr(target, "alias", "") or getattr(target, "name", "")).lower()
        if outer and alias:
            scope.outer_join_aliases.add(alias)
        if on is None:
            continue
        conjuncts = _conjuncts(on)
        scope.join_conditions.extend(conjuncts)
        if not outer:
            scope.predicates.extend(conjuncts)
        elif alias:
            scope.predicates.extend(c for c in conjuncts if _only_reads(c, alias))

    # Column references, without descending into nested scopes.
    for node in own_nodes(select):
        if isinstance(node, exp.Column):
            scope.columns.append(_resolve_column(node, scope, catalog))

    for proj in select.expressions:
        if isinstance(proj, exp.Column | exp.Alias):
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(inner, exp.Column):
                scope.projected.append(_resolve_column(inner, scope, catalog))
        for col in proj.find_all(exp.Column):
            ref = _resolve_column(col, scope, catalog)
            if ref not in scope.projected:
                scope.projected.append(ref)
        # Only a bare `*` or a qualified `alias.*` in the projection list is a
        # SELECT star. A `*` inside COUNT(*) is not.
        target = proj.this if isinstance(proj, exp.Alias) else proj
        if isinstance(target, exp.Star):
            scope.star_sources.extend(sorted(scope.sources))
        elif isinstance(target, exp.Column) and isinstance(target.this, exp.Star):
            qualifier = (target.table or "").lower()
            scope.star_sources.extend([qualifier] if qualifier else sorted(scope.sources))

    for node in own_nodes(select):
        if isinstance(node, exp.AggFunc):
            arg = node.this
            distinct = isinstance(arg, exp.Distinct)
            star = bool(list(node.find_all(exp.Star)))
            cols = [_resolve_column(c, scope, catalog) for c in node.find_all(exp.Column)]
            scope.aggregates.append(
                AggregateRef(
                    func=type(node).__name__.upper(),
                    sql=node.sql(),
                    distinct=distinct,
                    star=star,
                    columns=cols,
                    scope=scope.name,
                )
            )

    group = select.args.get("group")
    if group is not None:
        for item in group.expressions:
            if isinstance(item, exp.Column):
                scope.group_keys.append(_resolve_column(item, scope, catalog))
            elif isinstance(item, exp.Literal) and item.is_int:
                idx = int(item.this) - 1
                if 0 <= idx < len(select.expressions):
                    target = select.expressions[idx]
                    inner = target.this if isinstance(target, exp.Alias) else target
                    if isinstance(inner, exp.Column):
                        scope.group_keys.append(_resolve_column(inner, scope, catalog))

    # Anti-join: an outer join whose matched rows are then thrown away by an
    # IS NULL test keeps at most one row per left row, so it cannot fan out.
    anti: set[str] = set()
    for pred in scope.where_predicates:
        if isinstance(pred, exp.Is) and isinstance(pred.expression, exp.Null):
            column = pred.this
            if isinstance(column, exp.Column) and (column.table or "").lower() in scope.outer_join_aliases:
                anti.add((column.table or "").lower())
    for alias in anti:
        for edge in scope.joins:
            if edge.right_alias == alias:
                edge.cardinality = "anti_join"
        for src in scope.sources.values():
            src.multiplied_by = [a for a in src.multiplied_by if a != alias]
            src.duplicated_by = [a for a in src.duplicated_by if a != alias]

    scope.star_sources = sorted(set(scope.star_sources))
    return scope


def _only_reads(node: exp.Expression, alias: str) -> bool:
    """True when every column reference in the node is qualified with alias."""
    columns = list(node.find_all(exp.Column))
    return bool(columns) and all((c.table or "").lower() == alias for c in columns)


def _branch_selects(statement: exp.Expression) -> list[exp.Select]:
    """The SELECTs a statement is made of.

    A set operation is a read like any other, and each arm of it is a scope in
    its own right. Treating UNION ALL as an unknown statement kind refused
    correct queries as though they were DDL.
    """
    if isinstance(statement, exp.Select):
        return [statement]
    if isinstance(statement, exp.SetOperation):
        return [s for side in (statement.left, statement.right) for s in _branch_selects(side)]
    return []


def statement_kind(statement: exp.Expression) -> str:
    """SELECT for anything that only reads, otherwise the node name."""
    if _branch_selects(statement):
        return "SELECT"
    return type(statement).__name__.upper()


def analyse(sql: str, catalog: Catalog, dialect: str = "duckdb") -> Analysis:
    """Parse and model a candidate statement."""
    statements = parse_statements(sql, dialect)
    kinds = [statement_kind(s) for s in statements]

    scopes: list[Scope] = []
    cte_grains: CteIndex = {}

    for statement in statements:
        branches = _branch_selects(statement)
        for index, branch in enumerate(branches):
            with_clause = branch.args.get("with_")
            if with_clause is not None:
                for cte in with_clause.expressions:
                    body = cte.this
                    if isinstance(body, exp.Select):
                        cte_grains[cte.alias.lower()] = (_select_grain(body), _is_single_row(body))
                        scopes.append(_build_scope(f"cte:{cte.alias}", body, dict(cte_grains), catalog))
            # Derived tables in the FROM of the select are their own scopes.
            for sub in branch.find_all(exp.Subquery):
                if isinstance(sub.this, exp.Select) and sub.alias:
                    scopes.append(_build_scope(f"derived:{sub.alias}", sub.this, dict(cte_grains), catalog))
            name = "main" if len(branches) == 1 else f"branch:{index + 1}"
            scopes.append(_build_scope(name, branch, dict(cte_grains), catalog))

    return Analysis(
        sql=sql,
        dialect=dialect,
        statements=statements,
        statement_kinds=kinds,
        scopes=scopes,
        catalog=catalog,
    )


# ---------------------------------------------------------------------------
# predicate evaluation, used by the metric contract check
# ---------------------------------------------------------------------------


def _literal_value(node: exp.Expression) -> Any:
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        try:
            return int(node.this)
        except ValueError:
            try:
                return float(node.this)
            except ValueError:
                return node.this
    if isinstance(node, exp.Cast):
        return _literal_value(node.this)
    if isinstance(node, exp.Neg):
        inner = _literal_value(node.this)
        return -inner if isinstance(inner, int | float) else None
    return None


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def _is_target(node: exp.Expression, scope: Scope, catalog: Catalog, table: str, column: str) -> bool:
    if not isinstance(node, exp.Column):
        return False
    ref = _resolve_column(node, scope, catalog)
    return ref.table == table and ref.column.lower() == column.lower()


def value_passes(
    pred: exp.Expression, scope: Scope, catalog: Catalog, table: str, column: str, value: Any
) -> bool | None:
    """Would a row whose table.column equals `value` satisfy this predicate?

    True  the row passes, False the row is filtered out, None the predicate says
    nothing about this column (or is in a form the checker does not model, which
    is treated as "says nothing" so the checker never invents a violation).
    """
    if isinstance(pred, exp.Paren):
        return value_passes(pred.this, scope, catalog, table, column, value)
    if isinstance(pred, exp.And):
        left = value_passes(pred.left, scope, catalog, table, column, value)
        right = value_passes(pred.right, scope, catalog, table, column, value)
        if left is False or right is False:
            return False
        if left is None and right is None:
            return None
        return True
    if isinstance(pred, exp.Or):
        left = value_passes(pred.left, scope, catalog, table, column, value)
        right = value_passes(pred.right, scope, catalog, table, column, value)
        if left is None or right is None:
            return None
        return bool(left or right)
    if isinstance(pred, exp.Not):
        inner = value_passes(pred.this, scope, catalog, table, column, value)
        return None if inner is None else (not inner)

    if isinstance(pred, exp.EQ | exp.NEQ):
        for side, other in ((pred.left, pred.right), (pred.right, pred.left)):
            if _is_target(side, scope, catalog, table, column):
                literal = _literal_value(other)
                if literal is None and not isinstance(other, exp.Null):
                    return None
                equal = _same(value, literal)
                return equal if isinstance(pred, exp.EQ) else (not equal)
        return None

    if isinstance(pred, exp.In):
        if _is_target(pred.this, scope, catalog, table, column):
            values = [_literal_value(v) for v in pred.expressions]
            if any(v is None for v in values) or not values:
                return None
            return any(_same(value, v) for v in values)
        return None

    if isinstance(pred, exp.Is):
        if _is_target(pred.this, scope, catalog, table, column) and isinstance(pred.expression, exp.Null):
            return value is None
        return None

    if isinstance(pred, exp.Column) and _is_target(pred, scope, catalog, table, column):
        return bool(value)

    return None


def required_filter_satisfied(
    analysis: Analysis, table: str, column: str, excluded: Any
) -> bool:
    """True when some scope provably filters out rows whose column == excluded."""
    for scope in analysis.scopes:
        for pred in scope.predicates:
            if value_passes(pred, scope, analysis.catalog, table, column, excluded) is False:
                return True
    return False
