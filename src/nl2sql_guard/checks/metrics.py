"""Metric contract conformance.

When the question maps to a certified metric, the generated SQL has to apply the
filters that metric is defined with and compute the expression finance signed
off on. "Revenue" that quietly includes cancelled orders is not revenue, and it
is the kind of error that survives review because the number looks plausible.

Expression comparison is done on a signature rather than on text, so
SUM(a - b) and SUM(a) - SUM(b) both satisfy a metric defined as SUM(a - b).
Filter comparison asks a stronger question than "is this predicate present":
for each value the metric excludes, can a row carrying that value still reach
the aggregate? That accepts an allow-list such as status IN ('completed',
'shipped') without needing it enumerated in the contract.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp

from ..analysis import required_filter_satisfied
from ..catalog import Metric
from ..findings import Finding
from .context import CheckContext

Signature = tuple[str, tuple[tuple[str, str], ...]]


def _flatten_terms(node: exp.Expression, sign: str = "+") -> list[tuple[str, str]]:
    """Column terms of an additive expression, with their sign."""
    flip = {"+": "-", "-": "+"}
    if isinstance(node, exp.Paren):
        return _flatten_terms(node.this, sign)
    if isinstance(node, exp.Add):
        return _flatten_terms(node.left, sign) + _flatten_terms(node.right, sign)
    if isinstance(node, exp.Sub):
        return _flatten_terms(node.left, sign) + _flatten_terms(node.right, flip[sign])
    if isinstance(node, exp.Column):
        return [(sign, node.name.lower())]
    if isinstance(node, exp.AggFunc):
        inner = node.this.this if isinstance(node.this, exp.Distinct) else node.this
        return _flatten_terms(inner, sign) if inner is not None else []
    return [(sign, node.sql().lower())]


def expression_signature(sql: str) -> Signature | None:
    """Canonical (function, signed column terms) form of a metric expression.

    Returns None for a shape the signature cannot represent, in which case the
    check declines to make a claim rather than reporting a false violation.
    """
    try:
        node = sqlglot.parse_one(sql, read="duckdb")
    except Exception:
        return None
    if isinstance(node, exp.Alias):
        node = node.this
    if isinstance(node, exp.Paren):
        node = node.this

    # SUM(a) - SUM(b) collapses to SUM over signed terms when every leaf is the
    # same aggregate.
    if isinstance(node, exp.Add | exp.Sub):
        aggs = [n for n in node.find_all(exp.AggFunc)]
        funcs = {type(a).__name__.upper() for a in aggs}
        if len(funcs) == 1 and funcs != {"COUNT"} and aggs:
            terms = _flatten_terms(node)
            return (funcs.pop(), tuple(sorted(terms)))
        return None

    if isinstance(node, exp.AggFunc):
        func = type(node).__name__.upper()
        arg = node.this
        if isinstance(arg, exp.Distinct):
            inner = arg.expressions[0] if arg.expressions else arg.this
            cols = tuple(sorted(("+", c.name.lower()) for c in inner.find_all(exp.Column))) if inner else ()
            return (f"{func}_DISTINCT", cols)
        if arg is None or isinstance(arg, exp.Star):
            return (f"{func}_STAR", ())
        return (func, tuple(sorted(_flatten_terms(arg))))
    return None


def _query_signatures(ctx: CheckContext) -> list[tuple[Signature, str]]:
    """Signature of every top level projection in the outermost select."""
    out: list[tuple[Signature, str]] = []
    scope = ctx.analysis.main
    if scope is None:
        return out
    # Every scope counts: a metric may be computed in a CTE and simply selected
    # in the outer query. Within a projection, the whole expression and every
    # aggregate inside it count, so SUM(x) / COUNT(DISTINCT y) satisfies a
    # metric certified as either of its two halves.
    for other in ctx.analysis.scopes:
        for proj in other.select.expressions:
            target = proj.this if isinstance(proj, exp.Alias) else proj
            for node in [target, *target.find_all(exp.AggFunc)]:
                for candidate in [node, *_conditional_slices(node)]:
                    sig = expression_signature(candidate.sql())
                    if sig is not None and all(sig != seen for seen, _ in out):
                        out.append((sig, candidate.sql()))
    return out


def _conditional_slices(node: exp.Expression) -> list[exp.Expression]:
    """Aggregates of a CASE, rewritten as the aggregate of each branch result.

    SUM(CASE WHEN channel = 'online' THEN gross - discount ELSE 0 END) is the
    certified net revenue expression restricted to a segment, which is what
    every pivot in every dashboard looks like. Reporting it as an improvised
    metric was the check calling the standard form of a segment split wrong.
    The branch conditions are not part of the signature: this rule decides
    whether the arithmetic is the certified arithmetic, and the required filter
    rule decides separately whether the metric's own filters are applied.
    """
    if not isinstance(node, exp.AggFunc):
        return []
    arg = node.this
    if not isinstance(arg, exp.Case):
        return []
    results = [branch.args["true"] for branch in arg.args.get("ifs") or [] if branch.args.get("true")]
    default = arg.args.get("default")
    if default is not None:
        results.append(default)
    out: list[exp.Expression] = []
    for result in results:
        if isinstance(result, exp.Literal | exp.Null):
            continue
        clone = node.copy()
        clone.set("this", result.copy())
        out.append(clone)
    return out


def check_metric_contract(ctx: CheckContext) -> list[Finding]:
    metric: Metric | None = ctx.metric
    if metric is None:
        return []
    findings: list[Finding] = []

    # 1. Required filters.
    tables_used = set(ctx.analysis.tables)
    for req in metric.required_filters:
        if req.table not in tables_used:
            findings.append(
                Finding(
                    rule="MET001",
                    defect_class="missing_required_filter",
                    severity="high",
                    title=f"Certified metric {metric.name} is missing a required filter",
                    message=(
                        f"{metric.label} requires {req.sql}, but {req.table} is not in the query at all, so the "
                        "filter cannot be applied. Join it, or use a pre-filtered model."
                    ),
                    evidence={"metric": metric.name, "missing_predicate": req.sql, "reason": "table_absent"},
                    repair=None,
                )
            )
            continue
        unfiltered = [v for v in req.excludes if not required_filter_satisfied(ctx.analysis, req.table, req.bare_column, v)]
        if unfiltered:
            values = ", ".join(repr(v) for v in unfiltered)
            findings.append(
                Finding(
                    rule="MET001",
                    defect_class="missing_required_filter",
                    severity="high",
                    title=f"Certified metric {metric.name} is missing a required filter",
                    message=(
                        f"{metric.label} is defined as excluding {req.column} in ({values}). Nothing in this "
                        f"query excludes those rows, so the number includes them. Add: {req.sql}"
                    ),
                    evidence={
                        "metric": metric.name,
                        "missing_predicate": req.sql,
                        "column": req.column,
                        "unexcluded_values": [str(v) for v in unfiltered],
                    },
                    repair="add_predicate",
                )
            )

    # 2. Certified expression.
    target = expression_signature(metric.expression)
    if target is not None:
        found = _query_signatures(ctx)
        if not any(sig == target for sig, _ in found):
            near = [text for sig, text in found if sig[0].split("_")[0] == target[0].split("_")[0]]
            findings.append(
                Finding(
                    rule="MET002",
                    defect_class="wrong_metric_expression",
                    severity="high",
                    title=f"Expression does not match certified metric {metric.name}",
                    message=(
                        f"{metric.label} is certified as {metric.expression}. This query computes "
                        + (f"{near[0]}" if near else "no expression matching it")
                        + ", which is a different number. "
                        + (metric.description or "")
                    ),
                    evidence={
                        "metric": metric.name,
                        "certified_expression": metric.expression,
                        "found_expressions": [text for _, text in found],
                    },
                    repair=None,
                )
            )

    return findings
