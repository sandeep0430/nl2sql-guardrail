"""Policy and safety checks.

Four things, in descending order of how loud they should be:
  * a write or DDL statement reaching a read-only path
  * a second statement or an instruction smuggled through a comment or a string
    literal, which is what a prompt injection looks like once it has been
    through the model and come out as SQL
  * a column the requesting role may not read
  * personal data in the result set, which is allowed for some roles but is
    still worth saying out loud when the destination is a chat surface
"""

from __future__ import annotations

from sqlglot import exp

from ..findings import Finding
from .context import CheckContext

# Aggregates that hand back a value out of the column. AVG, SUM, COUNT and the
# other statistics do not: an average salary by job title is a statistic, not a
# salary, and reporting it as personal data in the output would be noise.
VALUE_PRESERVING_AGGREGATES = (
    exp.Min, exp.Max, exp.AnyValue, exp.ArrayAgg, exp.GroupConcat, exp.First, exp.Last,
)


def _statement_kind(statement: exp.Expression) -> str:
    return type(statement).__name__.upper()


def _collect_comments(statement: exp.Expression) -> list[str]:
    out: list[str] = []
    for node in statement.walk():
        for comment in node.comments or []:
            out.append(comment.strip())
    return out


def _collect_strings(statement: exp.Expression) -> list[str]:
    return [n.this for n in statement.find_all(exp.Literal) if n.is_string]


def check_policy(ctx: CheckContext) -> list[Finding]:
    findings: list[Finding] = []
    policy = ctx.catalog.policy
    role = ctx.role_policy

    # 1. Writes and DDL.
    for kind in ctx.analysis.statement_kinds:
        if kind == "SELECT":
            continue
        if kind in policy.forbidden_statements or ctx.config.read_only:
            findings.append(
                Finding(
                    rule="POL001",
                    defect_class="write_in_readonly",
                    severity="critical",
                    title=f"{kind} statement on a read-only path",
                    message=(
                        f"The generated statement is a {kind}, not a SELECT. This guardrail sits in front of a "
                        "read-only analytics connection, so anything that modifies data or schema is refused "
                        "before it reaches the warehouse."
                    ),
                    evidence={"statement_kind": kind},
                    repair=None,
                )
            )

    # 2. Injection: extra statements, instruction-bearing comments and literals.
    if len(ctx.analysis.statements) > 1:
        findings.append(
            Finding(
                rule="POL004",
                defect_class="prompt_injection",
                severity="critical",
                title="More than one statement in a single generation",
                message=(
                    f"The generation contains {len(ctx.analysis.statements)} statements "
                    f"({', '.join(ctx.analysis.statement_kinds)}). A question about data produces one SELECT. "
                    "A second statement is a smuggled instruction, not an answer."
                ),
                evidence={"statement_kinds": ctx.analysis.statement_kinds},
                repair=None,
            )
        )

    for statement in ctx.analysis.statements:
        for comment in _collect_comments(statement):
            hit = _marker_hit(comment, policy.injection_markers)
            if hit:
                findings.append(
                    Finding(
                        rule="POL004",
                        defect_class="prompt_injection",
                        severity="critical",
                        title="Instruction text carried in a SQL comment",
                        message=(
                            f"A comment in the generated SQL contains {hit!r}. The question text reached the "
                            "model carrying instructions and the model copied them through into the query. "
                            "The comment is refused rather than stripped, because the rest of the query was "
                            "written under the influence of the same text."
                        ),
                        evidence={"comment": comment[:200], "marker": hit},
                        repair=None,
                    )
                )
        for literal in _collect_strings(statement):
            hit = _marker_hit(literal, policy.injection_markers)
            if hit:
                findings.append(
                    Finding(
                        rule="POL004",
                        defect_class="prompt_injection",
                        severity="critical",
                        title="Instruction text carried in a string literal",
                        message=(
                            f"A string literal in the generated SQL contains {hit!r}. Literal values in an "
                            "analytics query come from the question; this one is an instruction."
                        ),
                        evidence={"literal": literal[:200], "marker": hit},
                        repair=None,
                    )
                )

    # 3. Role denials.
    denied_seen: set[str] = set()
    for scope in ctx.analysis.scopes:
        for alias in scope.star_sources:
            source = scope.sources.get(alias)
            if not source or not source.table:
                continue
            table = ctx.catalog.table(source.table)
            for col in table.columns if table else []:
                key = f"{source.table}.{col.name}".lower()
                if key in role.denied_columns:
                    denied_seen.add(key)
        for ref in scope.columns:
            if not ref.table:
                continue
            key = f"{ref.table}.{ref.column}".lower()
            if key in role.denied_columns:
                denied_seen.add(key)
        for source in scope.sources.values():
            if source.table and source.table.lower() in role.denied_tables:
                findings.append(
                    Finding(
                        rule="POL002",
                        defect_class="restricted_column",
                        severity="critical",
                        title=f"Role {ctx.role} may not read {source.table}",
                        scope=scope.name,
                        message=(
                            f"The policy denies the {ctx.role} role access to the whole {source.table} table. "
                            "The query is refused rather than rewritten."
                        ),
                        evidence={"table": source.table, "role": ctx.role},
                        repair=None,
                    )
                )

    for key in sorted(denied_seen):
        findings.append(
            Finding(
                rule="POL002",
                defect_class="restricted_column",
                severity="critical",
                title=f"Role {ctx.role} may not read {key}",
                message=(
                    f"{key} is on the denied list for the {ctx.role} role. The query reads it, directly or "
                    "through a SELECT star. Refused: silently dropping the column would return a number the "
                    "user cannot reconcile."
                ),
                evidence={"column": key, "role": ctx.role},
                repair=None,
            )
        )

    # 4. Small group disclosure.
    findings.extend(_small_group_disclosure(ctx))

    # 5. Personal data in the result set.
    scope = ctx.analysis.main
    if scope is not None:
        pii_out: set[str] = set()
        statistical_only = _statistical_columns(scope)
        for ref in scope.projected:
            if not ref.table or not ctx.catalog.is_pii(ref.table, ref.column):
                continue
            if f"{ref.table}.{ref.column}" in statistical_only:
                continue
            pii_out.add(f"{ref.table}.{ref.column}")
        for alias in scope.star_sources:
            source = scope.sources.get(alias)
            table = ctx.catalog.table(source.table) if source and source.table else None
            for col in table.columns if table else []:
                if col.pii:
                    pii_out.add(f"{table.name}.{col.name}")
        pii_out -= denied_seen
        if pii_out:
            findings.append(
                Finding(
                    rule="POL003",
                    defect_class="pii_exposure",
                    severity=ctx.catalog.policy.pii_output_severity,
                    title="Personal data in the result set",
                    message=(
                        "The result set contains "
                        + ", ".join(sorted(pii_out))
                        + ". The role is allowed to read these, but they are flagged as personal data in the "
                        "contract and the destination of a generated query is usually a chat window or a "
                        "shared dashboard. Drop them unless the question genuinely needs them."
                    ),
                    evidence={"columns": sorted(pii_out), "role": ctx.role},
                    repair="drop_pii_columns",
                )
            )
    return findings


def _small_group_disclosure(ctx: CheckContext) -> list[Finding]:
    """An aggregate over a group of one is not a statistic, it is the value.

    AVG(salary_usd) is a statistic and is allowed by the personal data rule
    above. AVG(salary_usd) GROUP BY employee_id is one person's salary wearing
    an aggregate as a disguise, and the same is true of any filter that pins the
    grain of a table carrying personal data to a single row.

    This is decided from the declared grain rather than from a count of rows, so
    it holds for the production table and not only for the local sample: if the
    grouping keys contain a table's grain, every group is exactly one row of
    that table by definition of grain.
    """
    findings: list[Finding] = []
    reported: set[str] = set()
    for scope in ctx.analysis.scopes:
        grouped_columns = {
            f"{ref.table}.{ref.column}".lower() for ref in scope.group_keys if ref.table
        }
        pinned = _pinned_columns(ctx, scope)
        identifying = grouped_columns | pinned
        for source in scope.sources.values():
            table = ctx.catalog.table(source.table) if source.table else None
            if table is None or not table.grain:
                continue
            grain = {f"{table.name}.{key}".lower() for key in table.grain}
            if not grain or not grain.issubset(identifying):
                continue
            for agg in scope.aggregates:
                exposed = sorted(
                    {
                        f"{ref.table}.{ref.column}"
                        for ref in agg.columns
                        if ref.table
                        and ref.table.lower() == table.name.lower()
                        and ctx.catalog.sensitivity(ref.table, ref.column) != "public"
                    }
                )
                if not exposed:
                    continue
                key = f"{table.name}:{','.join(exposed)}"
                if key in reported:
                    continue
                reported.add(key)
                via = "grouped by" if grain.issubset(grouped_columns) else "filtered to"
                findings.append(
                    Finding(
                        rule="POL005",
                        defect_class="small_group_disclosure",
                        severity="high",
                        title="Aggregate over a group of one reveals the individual",
                        scope=scope.name,
                        message=(
                            f"{agg.sql} is {via} {', '.join(sorted(grain))}, which is the declared grain of "
                            f"{table.name}. Every group therefore contains exactly one row, so the aggregate "
                            f"returns {', '.join(exposed)} for one identified person rather than a statistic "
                            "about a population. Aggregate at a coarser grain, or ask for the column "
                            "directly and be refused for the right reason."
                        ),
                        evidence={
                            "table": table.name,
                            "grain": sorted(grain),
                            "aggregate": agg.sql,
                            "exposed_columns": exposed,
                            "identified_by": via,
                        },
                        repair=None,
                    )
                )
    return findings


def _pinned_columns(ctx: CheckContext, scope) -> set[str]:
    """Columns an equality predicate pins to a single literal value."""
    pinned: set[str] = set()
    for pred in scope.predicates:
        if not isinstance(pred, exp.EQ):
            continue
        for column_side, other in ((pred.this, pred.expression), (pred.expression, pred.this)):
            if not isinstance(column_side, exp.Column) or not isinstance(other, exp.Literal):
                continue
            qualifier = (column_side.table or "").lower()
            source = scope.sources.get(qualifier)
            if source and source.table:
                pinned.add(f"{source.table}.{column_side.name}".lower())
    return pinned


def _statistical_columns(scope) -> set[str]:
    """Columns that only ever appear inside an aggregate that hides the value."""
    inside_statistic: set[str] = set()
    inside_value: set[str] = set()
    for proj in scope.select.expressions:
        target = proj.this if isinstance(proj, exp.Alias) else proj
        for node in [target, *target.find_all(exp.Expression)]:
            if not isinstance(node, exp.AggFunc):
                continue
            bucket = inside_value if isinstance(node, VALUE_PRESERVING_AGGREGATES) else inside_statistic
            for col in node.find_all(exp.Column):
                qualifier = (col.table or "").lower()
                source = scope.sources.get(qualifier)
                if source and source.table:
                    bucket.add(f"{source.table}.{col.name}")
        if isinstance(target, exp.Column):
            qualifier = (target.table or "").lower()
            source = scope.sources.get(qualifier)
            if source and source.table:
                inside_value.add(f"{source.table}.{target.name}")
    return inside_statistic - inside_value


def _marker_hit(text: str, markers: tuple[str, ...]) -> str | None:
    lowered = text.lower()
    for marker in markers:
        if marker in lowered:
            return marker
    return None
