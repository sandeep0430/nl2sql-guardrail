"""The clarification path: when the honest answer is a question back.

A generator will always produce something. Asked for "revenue by region last
quarter" it will pick a revenue definition, pick a region column, and pick a
quarter, and it will not tell anyone which. Two of those three choices are
genuinely undecidable from the text, and the resulting number is defensible only
by accident.

This module decides, before anything is generated, whether the question can be
answered at all. It is deliberately conservative: firing on a clear question
costs a round trip and annoys the user, so every trigger has to point at a
specific fork in the semantic contract, and the clarifying question names the
options rather than saying "please be more specific".

Four triggers, each with a reason code:

  CLR001  a glossary term the contract marks ambiguous, with nothing in the
          question choosing between its targets
  CLR002  two certified metrics match the wording equally well
  CLR003  a relative time expression with no anchor, where "last quarter"
          depends on a today the warehouse does not know
  CLR004  a question that asks for a number with no metric the contract
          recognises

The firing rate is measured, on the benchmark questions which should be clear
and on a committed set of ambiguous ones which should not. Both numbers are in
the README, because a clarification path that fires on everything is a chatbot
that never answers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .catalog import Catalog

# Relative windows that need an anchor date the warehouse cannot supply.
RELATIVE_WINDOWS = (
    "last quarter",
    "this quarter",
    "last month",
    "this month",
    "last year",
    "this year",
    "last week",
    "this week",
    "year to date",
    "ytd",
    "recently",
    "lately",
    "so far",
    "to date",
)
ABSOLUTE_ANCHOR = re.compile(r"\b(19|20)\d{2}\b")

# Words that mean the asker wants a number rather than a list of rows.
QUANTITY_WORDS = (
    "how much",
    "how many",
    "total",
    "sum of",
    "average",
    "count of",
    "what was the",
    "what is the",
)


@dataclass(frozen=True)
class Clarification:
    """Whether the question can be answered, and what to ask if it cannot."""

    needed: bool
    code: str = ""
    ask: str = ""
    reason: str = ""
    options: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "needed": self.needed,
            "code": self.code,
            "ask": self.ask,
            "reason": self.reason,
            "options": list(self.options),
            "evidence": self.evidence,
        }


CLEAR = Clarification(needed=False)


def clarify(question: str, catalog: Catalog, metric_name: str | None = None) -> Clarification:
    """Decide whether this question needs a question back before any SQL exists.

    metric_name is the caller's declaration of which certified metric applies.
    Like Guardrail.resolve_metric, an empty string means the caller has decided
    no certified metric governs this question, which is different from None,
    which means the caller did not say. Either way the metric ambiguity has been
    settled upstream, so CLR002 and CLR004 stand down.
    """
    text = question.strip()
    if not text:
        return Clarification(
            needed=True,
            code="CLR004",
            ask="What would you like to know? Name a metric and a time window.",
            reason="The question is empty.",
            options=tuple(sorted(catalog.metrics)),
        )
    lowered = f" {text.lower().strip('?.!')} "

    ambiguous = _ambiguous_term(lowered, catalog)
    if ambiguous is not None:
        return ambiguous

    if metric_name is None:
        rival = _rival_metrics(lowered, catalog)
        if rival is not None:
            return rival

    relative = _relative_window(lowered)
    if relative is not None:
        return relative

    if metric_name is None and catalog.match_metric(text) is None and _wants_a_number(lowered):
        return Clarification(
            needed=True,
            code="CLR004",
            ask=(
                "Which measure do you mean? This warehouse certifies "
                + ", ".join(sorted(catalog.metrics))
                + "."
            ),
            reason="The question asks for a number and no certified metric matches its wording.",
            options=tuple(sorted(catalog.metrics)),
            evidence={"question": text},
        )

    return CLEAR


def _ambiguous_term(lowered: str, catalog: Catalog) -> Clarification | None:
    for entry in catalog.ambiguous_terms(lowered):
        # A qualifier already in the question settles it: "customer region" or
        # "store region" name the table, so there is nothing to ask.
        tables = entry.tables
        settled = any(_table_named(lowered, table) for table in tables)
        if settled:
            continue
        return Clarification(
            needed=True,
            code="CLR001",
            ask=(
                f"By {entry.term!r}, do you mean "
                + " or ".join(entry.maps_to)
                + "?"
            ),
            reason=entry.note or f"{entry.term!r} maps to more than one column in this warehouse.",
            options=entry.maps_to,
            evidence={"term": entry.term, "targets": list(entry.maps_to)},
        )
    return None


def _table_named(lowered: str, table: str) -> bool:
    """True when the question already names the entity the table describes."""
    stem = table.split("_", 1)[-1].rstrip("s")
    return f" {stem}" in lowered


def _rival_metrics(lowered: str, catalog: Catalog) -> Clarification | None:
    """Two metrics whose best matching synonym is the same length."""
    best: dict[str, int] = {}
    for metric in catalog.metrics.values():
        for syn in (metric.name, *metric.synonyms):
            token = syn.replace("_", " ").lower()
            if f" {token} " in lowered or lowered.strip().endswith(f" {token}"):
                best[metric.name] = max(best.get(metric.name, 0), len(token))
    if len(best) < 2:
        return None
    top = max(best.values())
    tied = sorted(name for name, length in best.items() if length == top)
    if len(tied) < 2:
        return None
    return Clarification(
        needed=True,
        code="CLR002",
        ask="Which metric do you mean: " + " or ".join(tied) + "?",
        reason="The wording matches more than one certified metric equally well.",
        options=tuple(tied),
        evidence={"candidates": tied},
    )


def _relative_window(lowered: str) -> Clarification | None:
    if ABSOLUTE_ANCHOR.search(lowered):
        return None
    for phrase in RELATIVE_WINDOWS:
        if f" {phrase} " in lowered:
            return Clarification(
                needed=True,
                code="CLR003",
                ask=(
                    f"{phrase!r} relative to which date? Give the window as dates, "
                    "for example 2024-07-01 to 2024-10-01."
                ),
                reason=(
                    "A relative window depends on today's date. The warehouse's latest loaded day and "
                    "the asker's today are frequently not the same, and the difference is a whole "
                    "reporting period."
                ),
                options=(),
                evidence={"phrase": phrase},
            )
    return None


def _wants_a_number(lowered: str) -> bool:
    return any(word in lowered for word in QUANTITY_WORDS)
