"""Empirical confirmation of a statically proved fan-out.

The fan-out rule proves duplication from the declared cardinalities, which is
what makes it a gate: it needs no warehouse, it is the same answer in CI and in
production, and it works on a query nobody dares run. That proof is the product.

This module is the receipt. Given a fan-out finding it runs two counting queries
against the local sample and reports the measured row multiplication factor, so
the claim "this join repeats every order row" arrives as "40,000 orders became
119,868 rows, a factor of 3.00" rather than as an assertion about a YAML file.
It is optional by construction: nothing in the verdict depends on it, and a
missing or unreadable warehouse degrades to no evidence rather than to an error.

The measured factor is a lower bound on the damage. It says how many times each
row was repeated in the sample, and the production table is larger.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .analysis import Analysis, Scope
from .execution import Warehouse
from .findings import Finding


@dataclass(frozen=True)
class FanoutEvidence:
    """Measured row multiplication for one fan-out finding."""

    rule: str
    base_table: str
    joined_tables: tuple[str, ...]
    base_rows: int
    joined_rows: int
    factor: float
    measured: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "base_table": self.base_table,
            "joined_tables": list(self.joined_tables),
            "base_rows": self.base_rows,
            "joined_rows": self.joined_rows,
            "factor": round(self.factor, 4),
            "measured": self.measured,
            "note": self.note,
        }

    @property
    def sentence(self) -> str:
        if not self.measured:
            return self.note or "not measured"
        joined = ", ".join(self.joined_tables)
        return (
            f"Measured against the local sample: {self.base_rows:,} {self.base_table} rows became "
            f"{self.joined_rows:,} rows once {joined} was joined, a factor of {self.factor:.2f}. "
            "Every aggregate over a column of the first table counts each value that many times."
        )


def verify_fanout(
    finding: Finding,
    analysis: Analysis,
    warehouse: Warehouse | None,
) -> FanoutEvidence | None:
    """Count rows before and after the duplicating join, in the warehouse.

    Returns None when the finding is not a fan-out. Returns a FanoutEvidence
    with measured=False when the warehouse is absent or the probe could not be
    built, so a caller can always show the finding with or without the receipt.
    """
    if finding.defect_class not in {"fanout_double_count", "grain_mismatch"}:
        return None
    base_table = finding.evidence.get("aggregated_table") or ""
    joined = tuple(t for t in finding.evidence.get("many_side_tables") or [] if t)
    if not base_table or not joined:
        return None
    if warehouse is None:
        return FanoutEvidence(
            rule=finding.rule,
            base_table=base_table,
            joined_tables=joined,
            base_rows=0,
            joined_rows=0,
            factor=0.0,
            measured=False,
            note="No local warehouse. Run `nl2sql-guard seed` to measure this.",
        )

    scope = analysis.scope(finding.scope) or analysis.main
    probe = _probe_sql(scope, base_table, joined)
    if probe is None:
        return FanoutEvidence(
            rule=finding.rule,
            base_table=base_table,
            joined_tables=joined,
            base_rows=0,
            joined_rows=0,
            factor=0.0,
            measured=False,
            note="The join keys could not be reduced to a countable probe.",
        )

    before, after = probe
    base = warehouse.run(before)
    grown = warehouse.run(after)
    if not base.ok or not grown.ok or not base.rows or not grown.rows:
        return FanoutEvidence(
            rule=finding.rule,
            base_table=base_table,
            joined_tables=joined,
            base_rows=0,
            joined_rows=0,
            factor=0.0,
            measured=False,
            note=(base.error or grown.error or "the probe returned nothing"),
        )
    base_rows = int(base.rows[0][0])
    joined_rows = int(grown.rows[0][0])
    factor = (joined_rows / base_rows) if base_rows else 0.0
    return FanoutEvidence(
        rule=finding.rule,
        base_table=base_table,
        joined_tables=joined,
        base_rows=base_rows,
        joined_rows=joined_rows,
        factor=factor,
        measured=True,
    )


def _probe_sql(scope: Scope | None, base_table: str, joined: tuple[str, ...]) -> tuple[str, str] | None:
    """Two COUNT(*) statements: the base table alone, and joined to the many side.

    Built from the join keys the scope already resolved, not from the candidate
    text, so a query carrying other defects still produces a usable probe.
    """
    if scope is None:
        return None
    base_alias = next((a for a, s in scope.sources.items() if s.table == base_table), None)
    if base_alias is None:
        return None
    clauses: list[str] = []
    for edge in scope.joins:
        if edge.right_table not in joined or not edge.keys:
            continue
        conditions = " AND ".join(f"{left} = {right}" for left, right in edge.keys)
        clauses.append(f"JOIN {edge.right_table} {edge.right_alias} ON {conditions}")
    if not clauses:
        return None
    before = f"SELECT COUNT(*) FROM {base_table} {base_alias}"
    after = before + " " + " ".join(clauses)
    return before, after
