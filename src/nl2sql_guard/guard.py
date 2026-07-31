"""The guardrail entry point: run every check over one candidate query."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .analysis import Analysis, ParseFailure, analyse
from .catalog import Catalog, Metric
from .checks import ALL_CHECKS, CheckContext, estimate_scan
from .config import Config
from .confidence import Calibrator, load_calibrator, raw_score
from .findings import Finding, blocks, max_severity

ALLOW = "allow"
REVIEW = "review"
BLOCK = "block"


@dataclass
class Verdict:
    """What the guardrail decided about one generated statement."""

    sql: str
    question: str
    decision: str
    confidence: float
    raw_score: float
    findings: list[Finding] = field(default_factory=list)
    metric: str | None = None
    role: str = "analyst"
    scan_estimate: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    parse_error: str | None = None
    analysis: Analysis | None = field(default=None, repr=False)

    @property
    def blocked(self) -> bool:
        return self.decision == BLOCK

    @property
    def severity(self) -> str:
        return max_severity(self.findings)

    @property
    def defect_classes(self) -> list[str]:
        seen: list[str] = []
        for finding in self.findings:
            if finding.defect_class not in seen:
                seen.append(finding.defect_class)
        return seen

    def to_dict(self, include_findings: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "question": self.question,
            "decision": self.decision,
            "confidence": round(self.confidence, 4),
            "raw_score": round(self.raw_score, 4),
            "severity": self.severity,
            "metric": self.metric,
            "role": self.role,
            "defect_classes": self.defect_classes,
            "estimated_gb": self.scan_estimate.get("estimated_gb"),
            "elapsed_ms": round(self.elapsed_ms, 3),
            "parse_error": self.parse_error,
        }
        if include_findings:
            data["findings"] = [f.to_dict() for f in self.findings]
        return data


class Guardrail:
    """Holds the contract and the calibrator so a batch does not reload them."""

    def __init__(self, catalog: Catalog, config: Config, calibrator: Calibrator | None = None) -> None:
        self.catalog = catalog
        self.config = config
        self.calibrator = calibrator or load_calibrator(config.calibration_file)

    def resolve_metric(self, question: str, metric_name: str | None) -> Metric | None:
        """Which certified metric, if any, this question is asking for.

        The mapping is an input, not a guess: in a deployment it comes from the
        same retrieval step that gives the model its schema context. An empty
        string means the caller has decided no certified metric applies, which
        is different from None, which means the caller did not say and the
        synonym matcher should try.
        """
        if metric_name:
            return self.catalog.metric(metric_name)
        if metric_name == "":
            return None
        if question:
            return self.catalog.match_metric(question)
        return None

    def check(
        self,
        sql: str,
        question: str = "",
        metric_name: str | None = None,
        role: str | None = None,
    ) -> Verdict:
        started = time.perf_counter()
        role = role or self.config.role
        metric = self.resolve_metric(question, metric_name)

        try:
            analysis = analyse(sql, self.catalog, self.config.dialect)
        except ParseFailure as exc:
            finding = Finding(
                rule="SYN001",
                defect_class="parse_error",
                severity="critical",
                title="Statement does not parse",
                message=f"The generated text is not valid {self.config.dialect} SQL: {exc}",
                evidence={"error": str(exc)},
            )
            score = raw_score([finding])
            return Verdict(
                sql=sql,
                question=question,
                decision=BLOCK,
                confidence=self.calibrator(score),
                raw_score=score,
                findings=[finding],
                metric=metric.name if metric else None,
                role=role,
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                parse_error=str(exc),
            )

        ctx = CheckContext(
            sql=sql,
            analysis=analysis,
            catalog=self.catalog,
            config=self.config,
            question=question,
            metric=metric,
            role=role,
        )
        findings: list[Finding] = []
        for _, check in ALL_CHECKS:
            findings.extend(check(ctx))

        score = raw_score(findings)
        confidence = self.calibrator(score)
        if blocks(findings, self.config.block_severity):
            decision = BLOCK
        elif confidence < self.config.review_below:
            decision = REVIEW
        else:
            decision = ALLOW

        return Verdict(
            sql=sql,
            question=question,
            decision=decision,
            confidence=confidence,
            raw_score=score,
            findings=findings,
            metric=metric.name if metric else None,
            role=role,
            scan_estimate=estimate_scan(ctx),
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            analysis=analysis,
        )
