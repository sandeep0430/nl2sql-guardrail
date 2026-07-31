"""Pluggable generator interface, with offline implementations only.

This repository validates SQL that a model produced. It does not produce it, and
it never calls one: there is no API key anywhere in this build and nothing here
opens a socket. The interface exists so the guardrail can be dropped in front of
whatever generator a team already has.

Three implementations ship:

  stub     a deterministic template and retrieval generator. It resolves the
           metric through the contract's synonym index and business glossary,
           picks the grouping dimension from the wording, resolves the join path
           from the declared paths, and writes the query the semantic layer
           implies. It genuinely answers the simpler benchmark questions and
           genuinely fails on the harder ones; both numbers are measured.

  fixture  replays one committed corpus candidate per question, a recorded
           generation carrying a realistic mistake. This is how the guardrail is
           measured against the failure modes a model actually produces without
           calling one.

  http     the shape a real integration takes. It reads an endpoint from the
           environment and raises a clear error when there is none, which is
           always the case in this repository and in CI.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .catalog import Catalog

# Question phrase -> (table, column) the stub groups by. Ordered longest first
# so "product category" wins over "category".
DIMENSION_HINTS: list[tuple[str, str, str]] = [
    ("product category", "dim_product", "category"),
    ("subcategory", "dim_product", "subcategory"),
    ("category", "dim_product", "category"),
    ("brand", "dim_product", "brand"),
    ("customer segment", "dim_customer", "segment"),
    ("segment", "dim_customer", "segment"),
    ("country", "dim_customer", "country"),
    ("region", "dim_customer", "region"),
    ("store", "dim_store", "store_name"),
    ("channel", "fct_orders", "channel"),
    ("status", "fct_orders", "status"),
    ("payment method", "fct_payments", "method"),
    ("method", "fct_payments", "method"),
    ("carrier", "fct_shipments", "carrier"),
]

QUARTER_MONTHS = {"q1": (1, 4), "q2": (4, 7), "q3": (7, 10), "q4": (10, 1)}
MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


class Generator(Protocol):
    """Anything that turns a question into a candidate SQL statement."""

    name: str

    def generate(self, question: str, catalog: Catalog) -> str:
        ...


@dataclass
class TemplateGenerator:
    """Deterministic offline generator: retrieval over the contract, then a template.

    It reads the same three things a prompt would carry: the metric a question
    maps to through the synonym index, the dimension the wording asks to group
    by, and the time window. It then writes the query the semantic layer implies,
    including the metric's required filters and any join needed to apply them.

    It is not a text-to-SQL model and this repository makes no claim that it is.
    It handles the shapes the benchmark's simple and multi_join questions are
    written in, and it gives up on window functions, self joins, ratios and
    anything needing two metrics at once. The measured accuracy is in the README
    next to the accuracy of the recorded fixture provider, and the point of both
    numbers is what the guardrail does with the failures.
    """

    name: str = "stub"
    apply_metric_filters: bool = True

    def generate(self, question: str, catalog: Catalog) -> str:
        lowered = question.lower()
        metric = catalog.match_metric(question)
        if metric is None:
            metric = catalog.metric("order_count")
        base = metric.base_table
        base_alias = _alias(base)

        dimension = _dimension(lowered, catalog)
        start, end = _window(lowered)

        select_parts: list[str] = []
        joins: list[str] = []
        group_parts: list[str] = []
        if dimension is not None:
            dim_table, dim_column = dimension
            dim_alias = _alias(dim_table)
            if dim_table != base:
                join = _join_clause(catalog, base, base_alias, dim_table, dim_alias)
                if join is None:
                    dimension = None
                else:
                    joins.append(join)
            if dimension is not None:
                qualified = f"{dim_alias}.{dim_column}"
                select_parts.append(f"{qualified} AS {dim_column}")
                group_parts.append(qualified)

        expression = metric.expression
        for table in catalog.tables:
            expression = expression.replace(f"{table}.", f"{_alias(table)}.")
        select_parts.append(f"{expression} AS {metric.name}")

        where: list[str] = []
        joined_tables = {base}
        for clause in joins:
            for name in catalog.tables:
                if f"JOIN {name} " in clause:
                    joined_tables.add(name)

        if self.apply_metric_filters:
            for req in metric.required_filters:
                if req.table not in joined_tables:
                    clause = _join_clause(catalog, base, base_alias, req.table, _alias(req.table))
                    if clause is None:
                        continue
                    joins.append(clause)
                    joined_tables.add(req.table)
                where.append(req.sql.replace(f"{req.table}.", f"{_alias(req.table)}."))

        # The time bound goes on whichever joined table carries a date. A line
        # level fact has no date of its own and is bounded through its header.
        bound = _bound_column(catalog, base, joined_tables)
        if bound is not None:
            bound_table, bound_column = bound
            bound_alias = _alias(bound_table)
            where.append(f"{bound_alias}.{bound_column} >= DATE '{start}'")
            where.append(f"{bound_alias}.{bound_column} < DATE '{end}'")

            grain = _time_grain(lowered)
            if grain is not None:
                qualified = f"{bound_alias}.{bound_column}"
                term = qualified if grain == "day" else f"DATE_TRUNC('{grain}', {qualified})"
                label = f"{bound_column}" if grain == "day" else f"{bound_column[:-5]}{grain}"
                select_parts.insert(0, f"{term} AS {label}")
                group_parts.insert(0, term)

        # A value the question names, on a column whose contract description
        # enumerates its values, is a filter and not a grouping.
        for filter_sql, filter_table in _value_filters(lowered, catalog, joined_tables):
            if filter_table != base and filter_table not in joined_tables:
                continue
            alias = _alias(filter_table)
            where.append(filter_sql.replace(f"{filter_table}.", f"{alias}."))
            qualified = filter_sql.split(" =")[0].replace(f"{filter_table}.", f"{alias}.")
            group_parts = [g for g in group_parts if g != qualified]
            select_parts = [s for s in select_parts if not s.startswith(f"{qualified} AS")]

        sql = [f"SELECT {', '.join(select_parts)}", f"FROM {base} {base_alias}"]
        sql.extend(joins)
        if where:
            sql.append("WHERE " + "\n  AND ".join(where))
        if group_parts:
            sql.append("GROUP BY " + ", ".join(group_parts))
            sql.append(f"ORDER BY {group_parts[0] if _time_grain(lowered) else metric.name}"
                       f"{'' if _time_grain(lowered) else ' DESC'}")
            top = _top_n(lowered)
            if top:
                sql.append(f"LIMIT {top}")
        return "\n".join(sql)


@dataclass
class FixtureGenerator:
    """Replays one committed candidate per question: a recorded generation.

    The corpus holds several candidates per question, one of which is correct
    and the rest of which carry a named defect drawn from the published failure
    taxonomy for text-to-SQL systems. This provider picks one per question and
    hands it over as though a model had just produced it, which is how the
    guardrail is measured against realistic mistakes without a model API.

    Selection is deterministic and spread by question index rather than random,
    so the mix does not move between runs and the same question always replays
    the same generation.
    """

    index: dict[str, str]
    # question -> the defect class the corpus labels the replayed candidate
    # with. The evaluation harness needs it to tell a refusal that cost the user
    # a correct answer from a refusal that was right for a reason the value
    # comparison cannot see, such as a policy denial or an injected instruction.
    labels: dict[str, str] = field(default_factory=dict)
    name: str = "fixture"

    def generate(self, question: str, catalog: Catalog) -> str:
        if question not in self.index:
            raise KeyError(
                f"no recorded generation for {question!r}. The fixture provider replays the benchmark "
                "corpus; use the stub generator for a question that is not in it."
            )
        return self.index[question]

    @classmethod
    def from_corpus(cls, path: Path, stride: int = 1) -> FixtureGenerator:
        """Build the replay index from corpus/corpus.jsonl.

        stride walks the candidate list so consecutive questions replay
        different positions, which produces a mix of correct generations and
        defective ones without any randomness.
        """
        index: dict[str, str] = {}
        labels: dict[str, str] = {}
        for position, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            record = json.loads(line)
            candidates = record.get("candidates") or []
            if not candidates:
                continue
            chosen = candidates[(position * stride) % len(candidates)]
            index[record["question"]] = chosen["sql"]
            labels[record["question"]] = chosen["defect"]
        return cls(index=index, labels=labels)


@dataclass
class HttpGenerator:
    """The shape a real integration takes. Never exercised in this repository."""

    name: str = "http"
    endpoint_env: str = "NL2SQL_GUARD_LLM_ENDPOINT"

    def generate(self, question: str, catalog: Catalog) -> str:
        endpoint = os.environ.get(self.endpoint_env)
        if not endpoint:
            raise RuntimeError(
                f"{self.endpoint_env} is not set. This repository ships no model credentials and makes no "
                "network call. Set the endpoint and implement the request in your own fork, or use the "
                "'stub' or 'fixture' generator."
            )
        raise NotImplementedError(
            "HttpGenerator is an interface placeholder. The guardrail is generator agnostic: pass any object "
            "with a generate(question, catalog) method to the CLI's generate command."
        )


def build_generator(
    name: str,
    fixtures: dict[str, str] | None = None,
    corpus_path: Path | None = None,
) -> Generator:
    if name == "stub":
        return TemplateGenerator()
    if name == "fixture":
        if fixtures is not None:
            return FixtureGenerator(index=fixtures)
        if corpus_path is not None and corpus_path.is_file():
            return FixtureGenerator.from_corpus(corpus_path)
        raise ValueError(
            "the fixture generator needs recorded generations: pass a corpus path or an explicit index"
        )
    if name == "http":
        return HttpGenerator()
    raise ValueError(f"unknown generator {name!r}; choose stub, fixture or http")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _alias(table: str) -> str:
    parts = table.split("_")
    return "".join(p[0] for p in parts) + parts[-1][:1] if len(parts) > 2 else table[:1] + parts[-1][:1]


def _dimension(lowered: str, catalog: Catalog) -> tuple[str, str] | None:
    for phrase, table, column in DIMENSION_HINTS:
        if phrase in lowered and catalog.column(table, column):
            return table, column
    return None


def _join_clause(catalog: Catalog, base: str, base_alias: str, target: str, target_alias: str) -> str | None:
    for join in catalog.joins_between(base, target):
        if join.left == base:
            return f"JOIN {target} {target_alias} ON {base_alias}.{join.left_on} = {target_alias}.{join.right_on}"
        return f"JOIN {target} {target_alias} ON {base_alias}.{join.right_on} = {target_alias}.{join.left_on}"
    # One hop through the order items bridge, which is how a model reaches
    # product attributes from the order header.
    if catalog.joins_between(base, "fct_order_items") and catalog.joins_between("fct_order_items", target):
        return (
            f"JOIN fct_order_items foi ON foi.order_id = {base_alias}.order_id\n"
            f"JOIN {target} {target_alias} ON foi.product_id = {target_alias}.product_id"
        )
    return None


TIME_GRAIN_HINTS = (
    ("monthly", "month"), ("by month", "month"), ("per month", "month"), ("each month", "month"),
    ("weekly", "week"), ("by week", "week"), ("per week", "week"),
    ("daily", "day"), ("by day", "day"), ("per day", "day"), ("each day", "day"),
    ("by year", "year"), ("per year", "year"), ("yearly", "year"),
)

# Column descriptions in the contract enumerate their values for the low
# cardinality dimensions. "retail, online or partner" is a list, and a question
# naming one of those words is filtering rather than grouping.
ENUM_PATTERN = re.compile(r"[:\s]([a-z_]+(?:,\s*[a-z_]+)+(?:\s+(?:or|and)\s+[a-z_]+)?)")


def _bound_column(catalog: Catalog, base: str, joined: set[str]) -> tuple[str, str] | None:
    """The table and column the time window should be applied to."""
    order = [base, *sorted(joined - {base})]
    for name in order:
        table = catalog.table(name)
        if table is None:
            continue
        column = table.partition_column or table.time_column
        if column:
            return table.name, column
    return None


def _time_grain(lowered: str) -> str | None:
    for phrase, grain in TIME_GRAIN_HINTS:
        if phrase in lowered:
            return grain
    return None


def _value_filters(lowered: str, catalog: Catalog, joined: set[str]) -> list[tuple[str, str]]:
    """Equality filters implied by a value the question names.

    Reads the enumerated values out of the column descriptions in the contract,
    which is the retrieval step a prompt would do with the same text.
    """
    out: list[tuple[str, str]] = []
    for name in sorted(joined):
        table = catalog.table(name)
        if table is None:
            continue
        for column in table.columns:
            if column.type.upper() != "VARCHAR":
                continue
            match = ENUM_PATTERN.search(column.description.lower())
            if not match:
                continue
            values = [v.strip().strip(".") for part in match.group(1).split(",") for v in part.split(" or ")]
            for value in values:
                if value and f" {value} " in lowered:
                    out.append((f"{table.name}.{column.name} = '{value}'", table.name))
                    break
    return out


def _top_n(lowered: str) -> int | None:
    """The N in "top 10", the default 10 in a bare "top" or "which ... most"."""
    match = re.search(r"\btop\s+(\d+)", lowered)
    if match:
        return int(match.group(1))
    if "top " in lowered or " most " in lowered:
        return 10
    return None


def _window(lowered: str) -> tuple[str, str]:
    year_match = re.search(r"(20\d\d)", lowered)
    year = int(year_match.group(1)) if year_match else 2024
    for name, month in MONTHS.items():
        if name in lowered:
            end_year = year + 1 if month == 12 else year
            end_month = 1 if month == 12 else month + 1
            return f"{year}-{month:02d}-01", f"{end_year}-{end_month:02d}-01"
    for name, (start_month, end_month) in QUARTER_MONTHS.items():
        if name in lowered:
            end_year = year + 1 if name == "q4" else year
            return f"{year}-{start_month:02d}-01", f"{end_year}-{end_month:02d}-01"
    if "first half" in lowered:
        return f"{year}-01-01", f"{year}-07-01"
    if "second half" in lowered:
        return f"{year}-07-01", f"{year + 1}-01-01"
    return f"{year}-01-01", f"{year + 1}-01-01"
