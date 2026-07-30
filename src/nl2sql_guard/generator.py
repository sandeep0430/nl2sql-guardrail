"""Pluggable generator interface, with offline implementations only.

This repository validates SQL that a model produced. It does not produce it, and
it never calls one: there is no API key anywhere in this build and nothing here
opens a socket. The interface exists so the guardrail can be dropped in front of
whatever generator a team already has.

Three implementations ship:

  stub     a deterministic template generator that reads the contract's tables,
           columns and synonyms and writes a query for a question. It is given
           the schema, exactly as a model would be, and is not given the metric
           contract. That is the point: it reproduces the most common real
           failure, a query that is structurally fine and quietly ignores the
           filters the certified metric is defined with.

  fixture  replays a committed corpus candidate for a question id. Used by the
           evaluation harness so the measured numbers come from the labelled
           corpus rather than from anything generated at run time.

  http     the shape a real integration takes. It reads an endpoint from the
           environment and raises a clear error when there is none, which is
           always the case in this repository and in CI.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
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
    """Deterministic offline generator. Knows the schema, not the contract."""

    name: str = "stub"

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

        table = catalog.table(base)
        bound_column = table.partition_column or table.time_column if table else None
        where: list[str] = []
        if bound_column:
            where.append(f"{base_alias}.{bound_column} >= DATE '{start}'")
            where.append(f"{base_alias}.{bound_column} < DATE '{end}'")

        sql = [f"SELECT {', '.join(select_parts)}", f"FROM {base} {base_alias}"]
        sql.extend(joins)
        if where:
            sql.append("WHERE " + "\n  AND ".join(where))
        if group_parts:
            sql.append("GROUP BY " + ", ".join(group_parts))
            sql.append(f"ORDER BY {metric.name} DESC")
        return "\n".join(sql)


@dataclass
class FixtureGenerator:
    """Replays a committed candidate. index maps question id to SQL."""

    index: dict[str, str]
    name: str = "fixture"

    def generate(self, question: str, catalog: Catalog) -> str:
        if question not in self.index:
            raise KeyError(f"no fixture generation for {question!r}")
        return self.index[question]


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


def build_generator(name: str, fixtures: dict[str, str] | None = None) -> Generator:
    if name == "stub":
        return TemplateGenerator()
    if name == "fixture":
        return FixtureGenerator(index=fixtures or {})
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
