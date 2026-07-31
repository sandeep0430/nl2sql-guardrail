"""The whole path from an English question to a number, or to a refusal.

    clarify -> generate -> validate -> repair -> execute

Every stage can stop the pipeline, and each stop has a different meaning to the
person waiting:

  clarified   the question had a fork in it that no generator can resolve, so a
              question comes back instead of a number
  refused     the SQL was generated and the guardrail proved something wrong
              with it that it cannot fix
  repaired    the guardrail rewrote it, and hands back the diff with the answer
  answered    nothing was found and the query ran

No model is called anywhere in here. The generator is an interface with two
offline implementations and one placeholder, and the guardrail neither knows nor
cares which produced the SQL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .catalog import Catalog
from .clarify import Clarification, clarify
from .config import Config
from .empirical import FanoutEvidence, verify_fanout
from .execution import ExecutionResult, Warehouse
from .generator import Generator, build_generator
from .guard import ALLOW, Guardrail, Verdict
from .repair import RepairResult, repair

CLARIFIED = "clarified"
REFUSED = "refused"
REPAIRED = "repaired"
ANSWERED = "answered"


@dataclass
class AskResult:
    """Everything one trip through the pipeline produced."""

    question: str
    outcome: str
    clarification: Clarification | None = None
    generator: str = ""
    sql: str = ""
    verdict: Verdict | None = None
    repair: RepairResult | None = None
    executed_sql: str = ""
    result: ExecutionResult | None = None
    evidence: list[FanoutEvidence] = field(default_factory=list)
    elapsed_ms: float = 0.0

    @property
    def answered(self) -> bool:
        return self.outcome in {ANSWERED, REPAIRED}

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "outcome": self.outcome,
            "generator": self.generator,
            "clarification": self.clarification.to_dict() if self.clarification else None,
            "sql": self.sql,
            "verdict": self.verdict.to_dict() if self.verdict else None,
            "repair": self.repair.to_dict() if self.repair else None,
            "executed_sql": self.executed_sql,
            "rows": None if self.result is None else self.result.row_count,
            "first_row": None
            if self.result is None or not self.result.rows
            else [str(v) for v in self.result.rows[0]],
            "execution_error": None if self.result is None else self.result.error,
            "fanout_evidence": [e.to_dict() for e in self.evidence],
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


def ask(
    question: str,
    guard: Guardrail,
    catalog: Catalog,
    config: Config,
    generator: Generator | None = None,
    metric: str | None = None,
    role: str | None = None,
    warehouse: Warehouse | None = None,
    allow_repair: bool = True,
) -> AskResult:
    """Run one question through every stage and report where it stopped."""
    import time

    started = time.perf_counter()
    generator = generator or build_generator(config.generator, corpus_path=config.corpus_file)

    question_text = question.strip()
    decision = clarify(question_text, catalog, metric)
    if decision.needed:
        return AskResult(
            question=question_text,
            outcome=CLARIFIED,
            clarification=decision,
            generator=generator.name,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    sql = generator.generate(question_text, catalog)
    verdict = guard.check(sql, question_text, metric, role)

    fix: RepairResult | None = None
    executed_sql = sql
    outcome = ANSWERED
    if verdict.decision != ALLOW:
        outcome = REFUSED
        if allow_repair:
            fix = repair(verdict, guard)
            if fix.changed and fix.after is not None and fix.after.decision == ALLOW:
                outcome = REPAIRED
                executed_sql = fix.repaired_sql or sql

    evidence: list[FanoutEvidence] = []
    if verdict.analysis is not None:
        for finding in verdict.findings:
            item = verify_fanout(finding, verdict.analysis, warehouse)
            if item is not None:
                evidence.append(item)

    result: ExecutionResult | None = None
    if warehouse is not None and outcome in {ANSWERED, REPAIRED}:
        result = warehouse.run(executed_sql)

    return AskResult(
        question=question_text,
        outcome=outcome,
        clarification=decision,
        generator=generator.name,
        sql=sql,
        verdict=verdict,
        repair=fix,
        executed_sql=executed_sql if outcome in {ANSWERED, REPAIRED} else "",
        result=result,
        evidence=evidence,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
    )
