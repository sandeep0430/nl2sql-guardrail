"""Authoring script for the labelled benchmark corpus.

HOW THIS CORPUS WAS BUILT, stated plainly because the headline numbers depend
on it.

There is no model API in this build. Nothing here was produced by calling a
language model, and no claim in this repository says otherwise. What is here
instead is a corpus written by hand against a published failure taxonomy for
natural-language-to-SQL systems: the Spider and BIRD error analyses, the failure
categories dbt and Looker document for semantic layers, and the review notes an
analytics engineer accumulates from actually shipping generated SQL.

Each question carries one reference query, written the way a certified model
would be written. Each candidate is either that reference (label "none"),
a stylistic rewrite of it that is still correct (label "none", these are the
false positive test), or the reference with a named defect introduced by an
explicit edit recorded below. The edits are the taxonomy: a dropped status
filter, an unnecessary one-to-many join, an inclusive BETWEEN on a timestamp,
a SELECT star that drags personal data into the answer.

The honest limitation: because the defects were authored deliberately, the
detection rate measured on this corpus is an upper bound on what the same rules
would achieve against live model output. It measures whether the rules fire on
the failure modes they were built for and, just as importantly, whether they
stay quiet on the correct rewrites. It does not measure coverage of failure
modes nobody has written down yet. See the README section on what would change
with a live model.

Run `python corpus/build_corpus.py` to regenerate corpus/corpus.jsonl. The
generated file is committed; this script exists so the edits are reviewable.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "corpus" / "corpus.jsonl"


@dataclass
class C:
    """One candidate generation for a question."""

    defect: str
    note: str
    sub: list[tuple[str, str]] = field(default_factory=list)
    sql: str | None = None
    role: str | None = None
    # False means the evaluation harness does not run this candidate: either the
    # engine rejects it, or running it would be the thing the guardrail exists
    # to prevent.
    executable: bool = True
    # True when the reference query is itself the defective candidate: the
    # question asks for something the policy objects to, so a faithful
    # generation is still a finding.
    verbatim: bool = False

    def render(self, reference: str, qid: str, index: int) -> dict:
        if self.sql is not None:
            text = self.sql.strip()
        else:
            text = reference
            for old, new in self.sub:
                if old not in text:
                    raise SystemExit(f"{qid} candidate {index}: substitution target not found: {old!r}")
                text = text.replace(old, new, 1)
            text = _tidy(text)
            if not self.sub and self.defect != "none" and self.role is None and not self.verbatim:
                raise SystemExit(
                    f"{qid} candidate {index}: defective candidate with neither an edit nor a role change"
                )
        return {
            "candidate_id": f"{qid}-{chr(ord('a') + index)}",
            "sql": text,
            "defect": self.defect,
            "note": self.note,
            "role": self.role,
            "executable": self.executable,
        }


@dataclass
class Q:
    """One natural language question with its reference SQL and candidates."""

    id: str
    question: str
    sql: str
    candidates: list[C]
    metric: str | None = None
    complexity: str = "simple"
    value_column: str | None = None
    role: str = "analyst"
    # "core" is the defect detection corpus. "false_refusal" is the set of
    # correct queries written in ways that walk into a rule; it is reported
    # separately because it measures the cost of the guardrail, not its benefit.
    suite: str = "core"

    def render(self) -> dict:
        reference = _tidy(self.sql)
        return {
            "id": self.id,
            "question": self.question,
            "metric": self.metric,
            "complexity": self.complexity,
            "suite": self.suite,
            "role": self.role,
            "value_column": self.value_column,
            "reference_sql": reference,
            "candidates": [c.render(reference, self.id, i) for i, c in enumerate(self.candidates)],
        }


def _tidy(sql: str) -> str:
    lines = [line.rstrip() for line in sql.strip().splitlines()]
    return "\n".join(line for line in lines if line.strip())


def build() -> list[Q]:
    from corpus_hard_negatives import HARD_NEGATIVES  # noqa: PLC0415
    from corpus_questions import QUESTIONS  # noqa: PLC0415

    return [*QUESTIONS, *HARD_NEGATIVES]


def main() -> int:
    sys.path.insert(0, str(ROOT / "corpus"))
    questions = build()
    ids = [q.id for q in questions]
    if len(set(ids)) != len(ids):
        raise SystemExit("duplicate question ids")
    records = [q.render() for q in questions]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=True) + "\n")

    total = sum(len(r["candidates"]) for r in records)
    clean = sum(1 for r in records for c in r["candidates"] if c["defect"] == "none")
    by_defect: dict[str, int] = {}
    for record in records:
        for cand in record["candidates"]:
            by_defect[cand["defect"]] = by_defect.get(cand["defect"], 0) + 1
    hard = sum(1 for r in records if r["suite"] == "false_refusal")
    print(f"wrote {OUT.relative_to(ROOT)}: {len(records)} questions, {total} candidates, {clean} labelled correct")
    print(f"  of which {hard} questions are the false refusal set (all candidates correct by construction)")
    for defect, count in sorted(by_defect.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {defect:28s} {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
