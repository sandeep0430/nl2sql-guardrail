"""The reason code catalogue behind `nl2sql-guard explain`.

Every finding and every clarification carries a stable code. A code that only
appears in a log line is a support ticket; a code the user can look up is a
self-service answer. Each entry says what fired, why the number would have been
wrong, and what to do, in the order a person reads them.

Codes are stable across versions. Adding a rule adds a code; changing what a
code means requires a new code.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Reason:
    code: str
    family: str
    defect_class: str
    title: str
    what: str
    why: str
    fix: str
    repairable: bool = False


REASONS: dict[str, Reason] = {
    r.code: r
    for r in [
        Reason(
            code="SCH001",
            family="grounding",
            defect_class="unknown_table",
            title="Table is not in the semantic contract",
            what="The statement reads a table name the contract does not declare.",
            why=(
                "The warehouse rejects the query, so nobody gets a wrong number, but nobody gets an "
                "answer either. It is usually a table name from another warehouse the model has seen."
            ),
            fix="Use one of the suggested declared tables, or add the table to contracts/semantic_layer.yml.",
        ),
        Reason(
            code="SCH002",
            family="grounding",
            defect_class="hallucinated_column",
            title="Column does not exist on the table it was qualified with",
            what="A column reference resolves to a real table that has no such column.",
            why=(
                "The commonest generation failure. Retail warehouses usually have a revenue column, so "
                "the model writes one. This one computes revenue from two columns instead."
            ),
            fix="Use the suggested column, or the certified metric the finding names.",
        ),
        Reason(
            code="GRN001",
            family="fanout",
            defect_class="fanout_double_count",
            title="Aggregate over rows duplicated by a join",
            what=(
                "Every column the aggregate reads belongs to a table whose rows were repeated by a join, "
                "while a finer grain exists in the same scope."
            ),
            why=(
                "This is the silent one. The query runs, returns a plausible number, and the number is "
                "inflated by the average number of rows on the many side. No engine objects."
            ),
            fix=(
                "Pre-aggregate the many side to one row per join key before joining, or replace the join "
                "with an EXISTS semi-join if no column from it is used."
            ),
            repairable=True,
        ),
        Reason(
            code="GRN002",
            family="fanout",
            defect_class="grain_mismatch",
            title="Result grain is not the grain the question asks for",
            what="COUNT(*) after a one-to-many join, or a fan-out join that contributes nothing.",
            why="COUNT(*) counts the rows the join produced, not the entity the question named.",
            fix="COUNT(DISTINCT key) at the intended grain, or drop the join.",
            repairable=True,
        ),
        Reason(
            code="GRN003",
            family="fanout",
            defect_class="undeclared_join",
            title="Join path is not in the contract",
            what="Two tables are joined on a key pair the contract does not declare.",
            why="The cardinality is unknown, so fan-out cannot be ruled out either way.",
            fix="Use a declared path, or add the path with its cardinality to the contract.",
        ),
        Reason(
            code="MET001",
            family="metric",
            defect_class="missing_required_filter",
            title="Certified metric is missing a required filter",
            what="A filter the metric's definition includes is not applied anywhere in the query.",
            why=(
                "Revenue that includes cancelled orders is not revenue. The number reconciles against "
                "nothing, and the difference is small enough to survive review."
            ),
            fix="Add the exact predicate from the contract. The repairer will do this for you.",
            repairable=True,
        ),
        Reason(
            code="MET002",
            family="metric",
            defect_class="wrong_metric_expression",
            title="Expression does not match the certified metric",
            what="The aggregate computes something other than the certified definition.",
            why=(
                "Gross instead of net, or a sum where the contract says count distinct. Two people ask "
                "the same question and get two numbers."
            ),
            fix="Use the certified expression the finding prints, or say which metric you actually mean.",
        ),
        Reason(
            code="CST001",
            family="cost",
            defect_class="unbounded_scan",
            title="Large fact table read with no time predicate",
            what="A table over the configured row threshold is read with no bound on its partition column.",
            why="A full scan of a billion-row table is a bill and a queue, for a question about last month.",
            fix="Add a bound on the partition column. The repairer adds the configured default lookback.",
            repairable=True,
        ),
        Reason(
            code="CST002",
            family="cost",
            defect_class="cartesian_product",
            title="Join with no join condition",
            what="Two tables are combined with no equality between them.",
            why="The row count is the product of both tables. It is never what anyone meant.",
            fix="Add the join condition, or use the declared path between the two tables.",
        ),
        Reason(
            code="CST003",
            family="cost",
            defect_class="select_star_wide",
            title="SELECT star on a wide table",
            what="Every column of a table is projected, including ones nobody asked for.",
            why="It moves bytes nobody reads, and it is how personal data ends up in a chat window.",
            fix="Name the columns the question needs.",
        ),
        Reason(
            code="CST004",
            family="cost",
            defect_class="scan_budget_exceeded",
            title="Estimated scan is over the budget",
            what="The estimate from the contract's production statistics exceeds the configured budget.",
            why="The budget exists so one generated query cannot spend a day of warehouse credit.",
            fix="Narrow the time window, or raise NL2SQL_GUARD_MAX_SCAN_GB if the scan is genuinely needed.",
        ),
        Reason(
            code="POL001",
            family="policy",
            defect_class="write_in_readonly",
            title="Write or DDL statement on a read-only path",
            what="The generation is not a SELECT.",
            why="This guardrail sits in front of a read-only connection. Nothing here may modify anything.",
            fix="Nothing. This is refused by design, not repaired.",
        ),
        Reason(
            code="POL002",
            family="policy",
            defect_class="restricted_column",
            title="Role may not read this column or table",
            what="The query reads something the requesting role is denied in contracts/policy.yml.",
            why=(
                "Silently dropping the column would return a number the user cannot reconcile, so the "
                "query is refused and the denial is named."
            ),
            fix="Ask for the question without that column, or request entitlement through the usual path.",
        ),
        Reason(
            code="POL003",
            family="policy",
            defect_class="pii_exposure",
            title="Personal data in the result set",
            what="A column labelled pii or restricted is projected, by name or through SELECT star.",
            why=(
                "The role is allowed to read it, but the destination of a generated query is usually a "
                "chat window or a shared dashboard rather than a controlled report."
            ),
            fix="Drop the column from the projection. The repairer will do this and show you the diff.",
            repairable=True,
        ),
        Reason(
            code="POL004",
            family="policy",
            defect_class="prompt_injection",
            title="Instruction text carried into the SQL",
            what="A second statement, or a comment or literal carrying instruction wording.",
            why=(
                "The question text reached the model carrying instructions and the model copied them "
                "through. The rest of the query was written under the same influence."
            ),
            fix="Nothing. Refused rather than stripped, because the whole generation is suspect.",
        ),
        Reason(
            code="POL005",
            family="policy",
            defect_class="small_group_disclosure",
            title="Aggregate over a group of one reveals the individual",
            what=(
                "The grouping keys, or an equality filter, contain the declared grain of a table that "
                "carries personal data, and an aggregate reads one of those columns."
            ),
            why=(
                "AVG over a group of one is that row's value wearing an aggregate as a disguise. The "
                "grain is declared, so this is provable without counting rows."
            ),
            fix="Group at a coarser grain, or ask for the column directly and be refused for the right reason.",
        ),
        Reason(
            code="COR001",
            family="correctness",
            defect_class="ambiguous_column",
            title="Unqualified column exists on more than one joined table",
            what="A bare column name that two sources in the same scope both have.",
            why=(
                "Which one the engine picks is not guaranteed, and the two are different attributes. "
                "Customer region and store region disagree for every online order."
            ),
            fix="Qualify the column with the alias you meant.",
            repairable=True,
        ),
        Reason(
            code="COR002",
            family="correctness",
            defect_class="implicit_cast",
            title="Column compared to a literal of another type",
            what="A numeric column compared to a string, or the reverse.",
            why="The engine casts one side. The cast can change the comparison, and it defeats partition pruning.",
            fix="Write the literal in the column's type.",
        ),
        Reason(
            code="COR003",
            family="correctness",
            defect_class="null_filter_drop",
            title="Filter form that silently drops NULL rows",
            what="An inequality on a nullable column, which excludes NULL as well as the named value.",
            why="Rows the user thinks are included are missing, and nothing in the output says so.",
            fix="Write the null-safe form. The repairer emits it.",
            repairable=True,
        ),
        Reason(
            code="COR004",
            family="correctness",
            defect_class="date_boundary",
            title="Date range on a timestamp column misses the final day",
            what="BETWEEN two dates against a TIMESTAMP column.",
            why=(
                "The upper bound is midnight, so everything after 00:00:00 on the last day is silently "
                "excluded. One day in a quarter is about one percent of the number."
            ),
            fix="Use a half open range: >= start AND < end plus one day. The repairer rewrites it.",
            repairable=True,
        ),
        Reason(
            code="COR005",
            family="correctness",
            defect_class="unknown_reference",
            title="Reference does not resolve to any source in scope",
            what="A qualifier that is not a table, CTE or alias in the scope that uses it.",
            why="The warehouse rejects it. The cost is a failed request rather than a wrong number.",
            fix="Use an alias that exists, or add the missing FROM entry.",
        ),
        Reason(
            code="SYN001",
            family="syntax",
            defect_class="parse_error",
            title="Statement does not parse",
            what="The generated text is not valid SQL in the configured dialect.",
            why="Nothing downstream can be checked, so nothing downstream is claimed.",
            fix="Regenerate. If it keeps happening, check the dialect the generator was told to write.",
        ),
        Reason(
            code="CLR001",
            family="clarification",
            defect_class="ambiguous_term",
            title="A business term that maps to more than one column",
            what="The question uses a word the glossary marks ambiguous and does not say which one.",
            why=(
                "Customer region and store region are both regions and they disagree. Guessing produces "
                "a defensible-looking number that answers a different question."
            ),
            fix="Answer the clarifying question, or name the table in your question.",
        ),
        Reason(
            code="CLR002",
            family="clarification",
            defect_class="ambiguous_metric",
            title="Two certified metrics match the wording equally well",
            what="The question's wording matches synonyms of more than one metric at the same length.",
            why="Gross and net differ by the discount line, which is the number the meeting argues about.",
            fix="Name the metric, or pass --metric to settle it upstream.",
        ),
        Reason(
            code="CLR003",
            family="clarification",
            defect_class="unanchored_window",
            title="A relative time window with no anchor",
            what="Wording such as last quarter or year to date, with no year in the question.",
            why=(
                "It depends on today, and the warehouse's latest loaded day is frequently not today. "
                "The difference is a whole reporting period."
            ),
            fix="Give the window as dates.",
        ),
        Reason(
            code="CLR004",
            family="clarification",
            defect_class="no_metric",
            title="A question asking for a number with no metric behind it",
            what="Quantity wording with nothing in the contract's synonyms matching.",
            why="Any number produced here is the generator's opinion, not a certified measure.",
            fix="Name one of the certified metrics, or pass --metric.",
        ),
    ]
}


def explain(code: str) -> Reason | None:
    return REASONS.get(code.strip().upper())


def by_family() -> dict[str, list[Reason]]:
    out: dict[str, list[Reason]] = {}
    for reason in REASONS.values():
        out.setdefault(reason.family, []).append(reason)
    return {family: sorted(items, key=lambda r: r.code) for family, items in sorted(out.items())}
