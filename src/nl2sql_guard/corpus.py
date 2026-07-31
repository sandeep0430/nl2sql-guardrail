"""Loader for the labelled benchmark corpus."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    sql: str
    defect: str
    note: str
    role: str | None
    executable: bool

    @property
    def is_correct(self) -> bool:
        return self.defect == "none"


@dataclass(frozen=True)
class CorpusItem:
    id: str
    question: str
    metric: str | None
    complexity: str
    # "core" measures detection. "false_refusal" is the set of correct queries
    # written in ways that walk into a rule.
    suite: str
    role: str
    value_column: str | None
    reference_sql: str
    candidates: tuple[Candidate, ...]


def load_corpus(path: Path) -> list[CorpusItem]:
    if not path.is_file():
        raise FileNotFoundError(f"corpus not found at {path}. Run `python corpus/build_corpus.py` to build it.")
    items: list[CorpusItem] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no} is not valid JSON: {exc}") from exc
        items.append(
            CorpusItem(
                id=raw["id"],
                question=raw["question"],
                metric=raw.get("metric"),
                complexity=raw.get("complexity", "simple"),
                suite=raw.get("suite", "core"),
                role=raw.get("role", "analyst"),
                value_column=raw.get("value_column"),
                reference_sql=raw["reference_sql"],
                candidates=tuple(
                    Candidate(
                        candidate_id=c["candidate_id"],
                        sql=c["sql"],
                        defect=c["defect"],
                        note=c.get("note", ""),
                        role=c.get("role"),
                        executable=bool(c.get("executable", True)),
                    )
                    for c in raw["candidates"]
                ),
            )
        )
    if not items:
        raise ValueError(f"{path} contains no questions")
    return items


def defect_counts(items: list[CorpusItem]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        for candidate in item.candidates:
            counts[candidate.defect] = counts.get(candidate.defect, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
