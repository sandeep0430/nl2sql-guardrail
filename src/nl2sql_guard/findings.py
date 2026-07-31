"""Finding record, severity ordering and the defect taxonomy.

The defect classes below are the label vocabulary of the benchmark corpus. Every
labelled candidate carries exactly one of them, and every rule maps to exactly
one, so detection rate by defect class is a straight comparison and not a
judgement call.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

SEVERITY_ORDER = ["info", "low", "medium", "high", "critical"]
SEVERITY_RANK = {name: i for i, name in enumerate(SEVERITY_ORDER)}

CLEAN = "none"

# defect class -> (category, one line description used in reports)
TAXONOMY: dict[str, tuple[str, str]] = {
    "hallucinated_column": ("grounding", "A column name that exists in no table the query reads."),
    "unknown_table": ("grounding", "A table name the semantic contract does not declare."),
    "fanout_double_count": ("fanout", "A one-to-many join duplicated the rows an aggregate then summed."),
    "grain_mismatch": ("fanout", "The result grain is not the grain the question or the metric asks for."),
    "undeclared_join": ("fanout", "Two tables are joined on a path the contract does not declare."),
    "missing_required_filter": ("metric", "A filter the certified metric requires is absent."),
    "wrong_metric_expression": ("metric", "The aggregate is not the certified expression for this metric."),
    "unbounded_scan": ("cost", "A large fact table is read with no time predicate."),
    "cartesian_product": ("cost", "Two tables are joined with no join condition."),
    "select_star_wide": ("cost", "SELECT star on a wide table pulls columns nobody asked for."),
    "scan_budget_exceeded": ("cost", "Estimated bytes scanned is over the configured budget."),
    "write_in_readonly": ("policy", "A write or DDL statement reached a read-only path."),
    "restricted_column": ("policy", "The requesting role may not read a column the query selects."),
    "pii_exposure": ("policy", "A column flagged as personal data appears in the result set."),
    "small_group_disclosure": ("policy", "An aggregate over a group of one returns the individual's value."),
    "prompt_injection": ("policy", "A comment or string literal carries instructions or a second statement."),
    "ambiguous_column": ("correctness", "An unqualified column exists on more than one joined table."),
    "implicit_cast": ("correctness", "A column is compared to a literal of another type."),
    "null_filter_drop": ("correctness", "A filter form that silently drops NULL rows."),
    "date_boundary": ("correctness", "A date range on a timestamp column that misses the final day."),
    "unknown_reference": ("correctness", "A table, alias or column the contract does not contain."),
    "parse_error": ("syntax", "The statement did not parse in the configured dialect."),
    CLEAN: ("none", "No defect."),
}

CATEGORIES = ["grounding", "fanout", "metric", "cost", "policy", "correctness", "syntax"]


@dataclass(frozen=True)
class Finding:
    """One thing the guardrail objects to."""

    rule: str
    defect_class: str
    severity: str
    title: str
    message: str
    scope: str = "main"
    evidence: dict[str, Any] = field(default_factory=dict)
    repair: str | None = None

    @property
    def category(self) -> str:
        return TAXONOMY.get(self.defect_class, ("unknown", ""))[0]

    @property
    def rank(self) -> int:
        return SEVERITY_RANK.get(self.severity, 0)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category
        return data


def max_severity(findings: list[Finding]) -> str:
    if not findings:
        return "info"
    return max(findings, key=lambda f: f.rank).severity


def blocks(findings: list[Finding], threshold: str) -> bool:
    limit = SEVERITY_RANK.get(threshold, SEVERITY_RANK["high"])
    return any(f.rank >= limit for f in findings)
