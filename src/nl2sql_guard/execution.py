"""Executing candidate, repaired and reference SQL against the local warehouse.

Static analysis says a query is wrong. Executing all three and showing the
numbers is what makes that claim checkable by someone who does not want to read
the AST walker. The warehouse is opened read only, and every statement is
wrapped so a failure is data rather than an exception.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb


@dataclass
class ExecutionResult:
    ok: bool
    columns: list[str]
    rows: list[tuple]
    error: str | None = None
    row_count: int = 0

    @property
    def is_empty(self) -> bool:
        return self.row_count == 0


class Warehouse:
    """Read-only connection to the seeded DuckDB file."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            raise FileNotFoundError(f"warehouse not found at {path}. Run `nl2sql-guard seed` first.")
        self.path = path
        self._con = duckdb.connect(str(path), read_only=True)

    def close(self) -> None:
        self._con.close()

    def __enter__(self) -> Warehouse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def run(self, sql: str, limit: int = 5000) -> ExecutionResult:
        try:
            cursor = self._con.execute(sql)
            rows = cursor.fetchmany(limit)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            return ExecutionResult(ok=True, columns=columns, rows=rows, row_count=len(rows))
        except Exception as exc:  # duckdb raises many error subclasses
            return ExecutionResult(ok=False, columns=[], rows=[], error=str(exc).splitlines()[0][:300])


def _numeric_total(result: ExecutionResult, value_column: str | None) -> float | None:
    """Sum of the metric column across the result, used as a scalar comparison."""
    if not result.ok or not result.rows:
        return None
    index = None
    if value_column and value_column in result.columns:
        index = result.columns.index(value_column)
    else:
        for i, _ in enumerate(result.columns):
            sample = result.rows[0][i]
            if isinstance(sample, int | float) and not isinstance(sample, bool):
                index = i
                break
    if index is None:
        return None
    total = 0.0
    for row in result.rows:
        value = row[index]
        if isinstance(value, int | float) and not isinstance(value, bool):
            total += float(value)
    return total


def _normalise(result: ExecutionResult) -> list[tuple]:
    def cell(value: Any) -> Any:
        if isinstance(value, float):
            return round(value, 4)
        return value

    return sorted((tuple(cell(v) for v in row) for row in result.rows), key=repr)


@dataclass
class Comparison:
    """How a candidate's answer differs from the reference answer."""

    both_ran: bool
    identical: bool
    candidate_total: float | None
    reference_total: float | None
    relative_error: float | None
    candidate_rows: int
    reference_rows: int
    candidate_error: str | None = None
    reference_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "both_ran": self.both_ran,
            "identical": self.identical,
            "candidate_total": self.candidate_total,
            "reference_total": self.reference_total,
            "relative_error": self.relative_error,
            "candidate_rows": self.candidate_rows,
            "reference_rows": self.reference_rows,
            "candidate_error": self.candidate_error,
            "reference_error": self.reference_error,
        }


def compare(candidate: ExecutionResult, reference: ExecutionResult, value_column: str | None) -> Comparison:
    both = candidate.ok and reference.ok
    cand_total = _numeric_total(candidate, value_column)
    ref_total = _numeric_total(reference, value_column)
    relative = None
    if cand_total is not None and ref_total not in (None, 0):
        relative = (cand_total - ref_total) / abs(ref_total)
    identical = both and _normalise(candidate) == _normalise(reference)
    return Comparison(
        both_ran=both,
        identical=identical,
        candidate_total=cand_total,
        reference_total=ref_total,
        relative_error=relative,
        candidate_rows=candidate.row_count,
        reference_rows=reference.row_count,
        candidate_error=candidate.error,
        reference_error=reference.error,
    )
