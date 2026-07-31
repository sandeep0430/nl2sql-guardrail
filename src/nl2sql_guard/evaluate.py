"""The corpus run: the numbers the README leads with.

For every labelled candidate this measures four things.

  1. Would the warehouse have caught it? The candidate is executed. A defect
     that executes without error is a wrong number delivered to a person, which
     is the entire premise of this repository.
  2. Did the guardrail detect the labelled defect class?
  3. What did the guardrail decide, and how does that decision compare to the
     truth? That is the confusion matrix, and it counts a correct query that
     gets blocked as the expensive mistake it is.
  4. If a repair was emitted, does the repaired query return the reference
     answer? Executed, not asserted.

Calibration is measured on a held out half of the corpus. The split is by
defect class and deterministic, so the reported ECE and Brier score do not move
between runs.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .catalog import Catalog
from .clarify import clarify
from .confidence import (
    DEFAULT_CALIBRATOR,
    Calibrator,
    brier_score,
    expected_calibration_error,
    fit_calibrator,
    log_loss,
    reliability_curve,
    sharpness,
)
from .config import Config
from .corpus import CorpusItem, load_corpus
from .execution import Warehouse, compare
from .findings import CLEAN, TAXONOMY
from .generator import build_generator
from .guard import ALLOW, BLOCK, Guardrail
from .pipeline import ask
from .repair import repair


@dataclass
class CandidateOutcome:
    candidate_id: str
    question_id: str
    question: str
    complexity: str
    suite: str
    metric: str | None
    role: str
    label: str
    note: str
    decision: str
    detected: bool
    flagged: bool
    raw_score: float
    confidence: float
    severity: str
    defect_classes: list[str]
    elapsed_ms: float
    estimated_gb: float | None
    executed_ok: bool | None = None
    value_comparison: dict[str, Any] | None = None
    repaired: bool = False
    repair_strategies: list[str] = field(default_factory=list)
    repair_matches_reference: bool | None = None
    repair_declined: list[str] = field(default_factory=list)
    split: str = "fit"


def _split_assignment(items: list[CorpusItem], fraction: float) -> dict[str, str]:
    """Deterministic per defect class split into fit and holdout."""
    by_class: dict[str, list[str]] = {}
    for item in items:
        for candidate in item.candidates:
            by_class.setdefault(candidate.defect, []).append(candidate.candidate_id)
    assignment: dict[str, str] = {}
    for defect, ids in by_class.items():
        for index, cid in enumerate(sorted(ids)):
            assignment[cid] = "fit" if (index % 2 == 0) == (fraction >= 0.5) else "holdout"
        del defect
    return assignment


def run_evaluation(
    catalog: Catalog,
    config: Config,
    guard: Guardrail | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    items = load_corpus(config.corpus_file)
    guard = guard or Guardrail(catalog, config)
    split = _split_assignment(items, config.calibration_split)

    warehouse: Warehouse | None = None
    if execute:
        warehouse = Warehouse(config.db_file)

    outcomes: list[CandidateOutcome] = []
    started = time.perf_counter()
    try:
        for item in items:
            reference_result = warehouse.run(item.reference_sql) if warehouse else None
            for candidate in item.candidates:
                role = candidate.role or item.role
                verdict = guard.check(candidate.sql, item.question, item.metric or "", role)
                detected = candidate.defect in verdict.defect_classes or (
                    candidate.defect == CLEAN and not verdict.findings
                )
                outcome = CandidateOutcome(
                    candidate_id=candidate.candidate_id,
                    question_id=item.id,
                    question=item.question,
                    complexity=item.complexity,
                    suite=item.suite,
                    metric=item.metric,
                    role=role,
                    label=candidate.defect,
                    note=candidate.note,
                    decision=verdict.decision,
                    detected=detected if candidate.defect != CLEAN else not verdict.findings,
                    flagged=verdict.decision != ALLOW,
                    raw_score=round(verdict.raw_score, 4),
                    confidence=round(verdict.confidence, 4),
                    severity=verdict.severity,
                    defect_classes=verdict.defect_classes,
                    elapsed_ms=round(verdict.elapsed_ms, 3),
                    estimated_gb=verdict.scan_estimate.get("estimated_gb"),
                    split=split.get(candidate.candidate_id, "fit"),
                )

                if warehouse is not None and candidate.executable:
                    candidate_result = warehouse.run(candidate.sql)
                    outcome.executed_ok = candidate_result.ok
                    if reference_result is not None:
                        comparison = compare(candidate_result, reference_result, item.value_column)
                        outcome.value_comparison = comparison.to_dict()

                if verdict.decision != ALLOW:
                    fix = repair(verdict, guard)
                    outcome.repair_declined = fix.declined
                    if fix.changed:
                        outcome.repaired = True
                        outcome.repair_strategies = [a.strategy for a in fix.actions]
                        if warehouse is not None and reference_result is not None:
                            repaired_result = warehouse.run(fix.repaired_sql)
                            outcome.repair_matches_reference = compare(
                                repaired_result, reference_result, item.value_column
                            ).identical
                outcomes.append(outcome)
    finally:
        if warehouse is not None:
            warehouse.close()
    wall_seconds = time.perf_counter() - started

    return _summarise(items, outcomes, guard, config, wall_seconds)


def _summarise(
    items: list[CorpusItem],
    outcomes: list[CandidateOutcome],
    guard: Guardrail,
    config: Config,
    wall_seconds: float,
) -> dict[str, Any]:
    defective = [o for o in outcomes if o.label != CLEAN]
    correct = [o for o in outcomes if o.label == CLEAN]

    # Primary confusion matrix: positive means the guardrail did not let the
    # query through, whether it blocked outright or routed it to review. Truth is
    # the corpus label. The block-only matrix is reported alongside it, because
    # the two carry different costs: a block stops a request, a review does not.
    tp = sum(1 for o in defective if o.flagged)
    fn = len(defective) - tp
    fp = sum(1 for o in correct if o.flagged)
    tn = len(correct) - fp

    blocked_defective = sum(1 for o in defective if o.decision == BLOCK)
    blocked_correct = sum(1 for o in correct if o.decision == BLOCK)

    by_class: dict[str, dict[str, Any]] = {}
    for outcome in defective:
        entry = by_class.setdefault(
            outcome.label,
            {
                "category": TAXONOMY.get(outcome.label, ("unknown", ""))[0],
                "total": 0,
                "detected": 0,
                "blocked": 0,
                "flagged": 0,
                "executed_without_error": 0,
                "executed": 0,
                "repaired": 0,
                "repair_matches_reference": 0,
            },
        )
        entry["total"] += 1
        entry["detected"] += int(outcome.detected)
        entry["blocked"] += int(outcome.decision == BLOCK)
        entry["flagged"] = entry.get("flagged", 0) + int(outcome.flagged)
        if outcome.executed_ok is not None:
            entry["executed"] += 1
            entry["executed_without_error"] += int(outcome.executed_ok)
        entry["repaired"] += int(outcome.repaired)
        entry["repair_matches_reference"] += int(bool(outcome.repair_matches_reference))
    for entry in by_class.values():
        entry["detection_rate"] = round(entry["detected"] / entry["total"], 4)
        entry["block_rate"] = round(entry["blocked"] / entry["total"], 4)
        entry["flag_rate"] = round(entry["flagged"] / entry["total"], 4)
        entry["silent_failure_rate"] = (
            round(entry["executed_without_error"] / entry["executed"], 4) if entry["executed"] else None
        )

    executed = [o for o in defective if o.executed_ok is not None]
    silently_ran = [o for o in executed if o.executed_ok]
    wrong_values = [
        o
        for o in executed
        if o.value_comparison and o.value_comparison["both_ran"] and not o.value_comparison["identical"]
    ]
    errors = [
        abs(o.value_comparison["relative_error"])
        for o in wrong_values
        if o.value_comparison.get("relative_error") is not None
    ]
    errors.sort()

    repaired = [o for o in outcomes if o.repaired]
    repaired_defective = [o for o in defective if o.repaired]
    repaired_correct_answer = [o for o in repaired_defective if o.repair_matches_reference]

    # Calibration: y = 1 when the candidate is correct.
    fit_scores = [o.raw_score for o in outcomes if o.split == "fit"]
    fit_labels = [int(o.label == CLEAN) for o in outcomes if o.split == "fit"]
    calibrator = fit_calibrator(fit_scores, fit_labels)

    holdout = [o for o in outcomes if o.split == "holdout"]
    holdout_labels = [int(o.label == CLEAN) for o in holdout]
    uncalibrated_probs = [DEFAULT_CALIBRATOR(o.raw_score) for o in holdout]
    fitted_probs = [calibrator(o.raw_score) for o in holdout]

    latency = sorted(o.elapsed_ms for o in outcomes)

    return {
        "corpus": {
            "questions": len(items),
            "candidates": len(outcomes),
            "correct": len(correct),
            "defective": len(defective),
            "path": str(config.corpus_path),
        },
        "confusion_matrix": {
            "true_positive_flagged_defective": tp,
            "false_negative_allowed_defective": fn,
            "false_positive_flagged_correct": fp,
            "true_negative_allowed_correct": tn,
            "precision": round(tp / (tp + fp), 4) if (tp + fp) else None,
            "recall": round(tp / (tp + fn), 4) if (tp + fn) else None,
            "false_positive_rate": round(fp / len(correct), 4) if correct else None,
        },
        # The cost of the guardrail, reported on its own because it is the
        # number that decides whether anyone leaves it switched on. The
        # false_refusal suite is the harder half: correct SQL written in the
        # shapes that walk into a rule.
        "false_refusal": _false_refusal(correct),
        "block_decision": {
            "defective_blocked": blocked_defective,
            "defective_blocked_rate": round(blocked_defective / len(defective), 4) if defective else None,
            "correct_blocked": blocked_correct,
            "correct_blocked_rate": round(blocked_correct / len(correct), 4) if correct else None,
        },
        "detection": {
            "overall_detection_rate": round(sum(1 for o in defective if o.detected) / len(defective), 4)
            if defective
            else None,
            "by_defect_class": dict(sorted(by_class.items())),
        },
        "without_guardrails": {
            "defective_executed": len(executed),
            "executed_without_error": len(silently_ran),
            "silent_failure_rate": round(len(silently_ran) / len(executed), 4) if executed else None,
            "wrong_value_returned": len(wrong_values),
            "median_absolute_relative_error": round(errors[len(errors) // 2], 4) if errors else None,
            "max_absolute_relative_error": round(errors[-1], 4) if errors else None,
        },
        "repair": {
            "candidates_repaired": len(repaired_defective),
            "repaired_matching_reference": len(repaired_correct_answer),
            "repair_success_rate": round(len(repaired_correct_answer) / len(defective), 4) if defective else None,
            "repair_precision": round(len(repaired_correct_answer) / len(repaired_defective), 4)
            if repaired_defective
            else None,
            "strategies": _count([s for o in repaired for s in o.repair_strategies]),
            "strategy_matches_reference": _count(
                [s for o in repaired_defective if o.repair_matches_reference for s in o.repair_strategies]
            ),
            "declined_reasons": _count([d.split(":")[0] for o in outcomes for d in o.repair_declined]),
        },
        "calibration": {
            "fit_candidates": len(fit_scores),
            "holdout_candidates": len(holdout),
            "fitted": calibrator.to_dict(),
            "uncalibrated": DEFAULT_CALIBRATOR.to_dict(),
            "active": guard.calibrator.to_dict(),
            "holdout_brier_uncalibrated": round(brier_score(uncalibrated_probs, holdout_labels), 4),
            "holdout_brier_fitted": round(brier_score(fitted_probs, holdout_labels), 4),
            "holdout_logloss_uncalibrated": round(log_loss(uncalibrated_probs, holdout_labels), 4),
            "holdout_logloss_fitted": round(log_loss(fitted_probs, holdout_labels), 4),
            "holdout_ece_uncalibrated": round(
                expected_calibration_error(uncalibrated_probs, holdout_labels, config.calibration_bins), 4
            ),
            "holdout_ece_fitted": round(
                expected_calibration_error(fitted_probs, holdout_labels, config.calibration_bins), 4
            ),
            # Reported next to ECE on purpose: a scorer that returns the base
            # rate every time has an ECE of zero and a sharpness of zero. ECE
            # alone would rank it top. See confidence.expected_calibration_error.
            "holdout_sharpness_uncalibrated": round(sharpness(uncalibrated_probs), 4),
            "holdout_sharpness_fitted": round(sharpness(fitted_probs), 4),
            "reliability_uncalibrated": reliability_curve(uncalibrated_probs, holdout_labels, config.calibration_bins),
            "reliability_fitted": reliability_curve(fitted_probs, holdout_labels, config.calibration_bins),
        },
        "latency_ms": {
            "p50": round(latency[len(latency) // 2], 3),
            "p95": round(latency[int(len(latency) * 0.95)], 3),
            "p99": round(latency[min(len(latency) - 1, int(len(latency) * 0.99))], 3),
            "max": round(latency[-1], 3),
        },
        "wall_seconds": round(wall_seconds, 3),
        "outcomes": [asdict(o) for o in outcomes],
    }


def run_end_to_end(
    catalog: Catalog,
    config: Config,
    guard: Guardrail | None = None,
    generator_name: str | None = None,
) -> dict[str, Any]:
    """Every benchmark question through the whole pipeline, executed.

    This is the measurement nobody tuned for. The corpus candidates were written
    by hand against a taxonomy; these generations come out of the offline
    template writer, which is given the schema and deliberately not the metric
    contract. Each generation is executed and compared to the question's gold
    answer, so "the guardrail caught it" and "the guardrail refused a query that
    was already right" are both decided by the warehouse and not by a label.
    """
    items = load_corpus(config.corpus_file)
    guard = guard or Guardrail(catalog, config)
    generator = build_generator(generator_name or config.generator, corpus_path=config.corpus_file)
    warehouse = Warehouse(config.db_file)
    rows: list[dict[str, Any]] = []
    started = time.perf_counter()
    try:
        for item in items:
            reference = warehouse.run(item.reference_sql)
            answer = ask(
                item.question,
                guard,
                catalog,
                config,
                generator=generator,
                metric=item.metric or "",
                role=item.role,
                warehouse=warehouse,
            )
            raw_correct: bool | None = None
            if answer.sql:
                raw = warehouse.run(answer.sql)
                raw_correct = compare(raw, reference, item.value_column).identical
            final_correct: bool | None = None
            if answer.result is not None:
                final_correct = compare(answer.result, reference, item.value_column).identical
            rows.append(
                {
                    "question_id": item.id,
                    "suite": item.suite,
                    "question": item.question,
                    "outcome": answer.outcome,
                    "clarification_code": (
                        answer.clarification.code if answer.clarification and answer.clarification.needed else None
                    ),
                    "generated_sql": answer.sql,
                    "decision": answer.verdict.decision if answer.verdict else None,
                    "defect_classes": answer.verdict.defect_classes if answer.verdict else [],
                    "recorded_label": getattr(generator, "labels", {}).get(item.question),
                    "generated_matches_gold": raw_correct,
                    "delivered_matches_gold": final_correct,
                    "repaired": bool(answer.repair and answer.repair.changed),
                    "elapsed_ms": round(answer.elapsed_ms, 3),
                }
            )
    finally:
        warehouse.close()
    wall = time.perf_counter() - started
    return _summarise_end_to_end(rows, generator.name, wall)


def _summarise_end_to_end(rows: list[dict[str, Any]], generator: str, wall: float) -> dict[str, Any]:
    total = len(rows)
    clarified = [r for r in rows if r["outcome"] == "clarified"]
    attempted = [r for r in rows if r["outcome"] != "clarified"]
    generated_right = [r for r in attempted if r["generated_matches_gold"]]
    generated_wrong = [r for r in attempted if r["generated_matches_gold"] is False]

    # Caught: the raw generation did not return the gold answer and the
    # guardrail did not let it through unchanged.
    caught = [r for r in generated_wrong if r["decision"] != ALLOW]
    missed = [r for r in generated_wrong if r["decision"] == ALLOW]
    repaired_right = [r for r in generated_wrong if r["repaired"] and r["delivered_matches_gold"]]
    # False refusal: the generation already returned the gold answer and the
    # guardrail refused it anyway. A recorded generation the corpus labels
    # defective is excluded even when its value happens to match, because a
    # policy denial and an injected instruction are right to refuse a query
    # whose number is fine. Those are counted separately.
    refused_right = [r for r in generated_right if r["outcome"] == "refused"]
    false_refusal = [r for r in refused_right if (r["recorded_label"] or "none") == "none"]
    refused_for_a_non_value_reason = [r for r in refused_right if r not in false_refusal]
    delivered_right = [r for r in attempted if r["delivered_matches_gold"]]

    latency = sorted(r["elapsed_ms"] for r in rows)
    return {
        "generator": generator,
        "questions": total,
        "clarified": len(clarified),
        "clarification_rate": round(len(clarified) / total, 4) if total else None,
        "clarification_codes": _count([r["clarification_code"] for r in clarified if r["clarification_code"]]),
        "attempted": len(attempted),
        "generator_execution_accuracy": round(len(generated_right) / len(attempted), 4) if attempted else None,
        "delivered_execution_accuracy": round(len(delivered_right) / len(attempted), 4) if attempted else None,
        "wrong_generations": len(generated_wrong),
        "caught_before_execution": len(caught),
        "catch_rate_on_wrong": round(len(caught) / len(generated_wrong), 4) if generated_wrong else None,
        "repaired_into_correctness": len(repaired_right),
        "missed_wrong_generations": len(missed),
        "false_refusals": len(false_refusal),
        "refused_despite_matching_value": len(refused_right),
        "refused_for_a_non_value_reason": len(refused_for_a_non_value_reason),
        "refused_for_a_non_value_reason_ids": [r["question_id"] for r in refused_for_a_non_value_reason],
        "false_refusal_rate": round(len(false_refusal) / len(generated_right), 4) if generated_right else None,
        "false_refusal_ids": [r["question_id"] for r in false_refusal],
        "missed_ids": [r["question_id"] for r in missed],
        "outcomes": _count([r["outcome"] for r in rows]),
        "latency_ms": {
            "p50": round(latency[len(latency) // 2], 3),
            "p95": round(latency[int(len(latency) * 0.95)], 3),
            "max": round(latency[-1], 3),
        },
        "wall_seconds": round(wall, 3),
        "rows": rows,
    }


def run_clarification_eval(catalog: Catalog, config: Config) -> dict[str, Any]:
    """How often the clarification path fires, on questions that need it and on questions that do not."""
    import json as _json

    path = config.clarification_file
    if not path.is_file():
        raise FileNotFoundError(f"clarification set not found at {path}")
    ambiguous = [_json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    fired = 0
    exact = 0
    misses: list[dict[str, str]] = []
    for row in ambiguous:
        decision = clarify(row["question"], catalog)
        fired += int(decision.needed)
        exact += int(decision.code == row["expect"])
        if not decision.needed or decision.code != row["expect"]:
            misses.append({"id": row["id"], "expected": row["expect"], "got": decision.code or "none"})

    items = load_corpus(config.corpus_file)
    clear_fired = [
        {"id": item.id, "code": clarify(item.question, catalog, item.metric or "").code}
        for item in items
        if clarify(item.question, catalog, item.metric or "").needed
    ]
    return {
        "ambiguous_questions": len(ambiguous),
        "ambiguous_detected": fired,
        "ambiguous_recall": round(fired / len(ambiguous), 4) if ambiguous else None,
        "ambiguous_exact_code": exact,
        "ambiguous_misses": misses,
        "benchmark_questions": len(items),
        "benchmark_clarified": len(clear_fired),
        "benchmark_clarification_rate": round(len(clear_fired) / len(items), 4) if items else None,
        "benchmark_clarified_codes": _count([row["code"] for row in clear_fired]),
        "benchmark_clarified_ids": [row["id"] for row in clear_fired],
    }


def _false_refusal(correct: list[CandidateOutcome]) -> dict[str, Any]:
    """Refusal statistics over the candidates the corpus labels correct."""

    def slice_for(name: str | None) -> dict[str, Any]:
        rows = correct if name is None else [o for o in correct if o.suite == name]
        blocked = [o for o in rows if o.decision == BLOCK]
        flagged = [o for o in rows if o.flagged]
        return {
            "candidates": len(rows),
            "blocked": len(blocked),
            "flagged_including_review": len(flagged),
            "false_refusal_rate": round(len(blocked) / len(rows), 4) if rows else None,
            "flag_rate": round(len(flagged) / len(rows), 4) if rows else None,
            "refused_ids": sorted(o.candidate_id for o in blocked),
            "flagged_ids": sorted(o.candidate_id for o in flagged),
            "rules_fired": _count([c for o in flagged for c in o.defect_classes]),
        }

    return {
        "overall": slice_for(None),
        "core_suite": slice_for("core"),
        "false_refusal_suite": slice_for("false_refusal"),
    }


def _count(values: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def refit_calibrator(catalog: Catalog, config: Config) -> Calibrator:
    """Re-fit the committed calibrator from the corpus, without executing SQL."""
    report = run_evaluation(catalog, config, execute=False)
    data = report["calibration"]["fitted"]
    return Calibrator(
        slope=data["slope"],
        intercept=data["intercept"],
        fitted_on=data["fitted_on"],
        source="fitted",
    )


def write_report(report: dict[str, Any], path: Path) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
