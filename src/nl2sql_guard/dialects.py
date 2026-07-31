"""Dialect targets.

Snowflake and Azure SQL appear here as transpilation targets only. Nothing in
this repository connects to either one, and no credential for either is read
anywhere. The point is that a guardrail sitting in front of a Snowflake
warehouse has to be able to hand the repaired query to Snowflake, so the repair
output is transpiled and re-parsed to prove it survives the trip.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot

TARGETS = ("snowflake", "tsql", "postgres")


@dataclass(frozen=True)
class TranspileResult:
    dialect: str
    ok: bool
    sql: str | None
    error: str | None = None


def transpile(sql: str, target: str, source: str = "duckdb") -> TranspileResult:
    """Convert a statement and prove the output re-parses in the target."""
    try:
        rendered = sqlglot.transpile(sql, read=source, write=target)[0]
    except Exception as exc:
        return TranspileResult(dialect=target, ok=False, sql=None, error=str(exc).splitlines()[0][:200])
    try:
        sqlglot.parse_one(rendered, read=target)
    except Exception as exc:
        return TranspileResult(
            dialect=target, ok=False, sql=rendered, error=f"output did not re-parse: {str(exc).splitlines()[0][:160]}"
        )
    return TranspileResult(dialect=target, ok=True, sql=rendered)


def transpile_all(sql: str, source: str = "duckdb", targets: tuple[str, ...] = TARGETS) -> list[TranspileResult]:
    return [transpile(sql, target, source) for target in targets]
