"""Loader and lookup surface for the curated semantic contract and policy.

The YAML files under contracts/ are the authority. This module turns them into
typed objects and answers the questions the checks ask: what is the declared
cardinality between these two tables on this key, is this column PII, which
metric does this question map to, how many bytes does this column cost.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import yaml


class ContractError(ValueError):
    """The contract file is missing, malformed or internally inconsistent."""


SENSITIVITY_LEVELS = ("public", "pii", "restricted")


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    bytes: int
    description: str = ""
    pii: bool = False
    nullable: bool = False
    # public: business fact, anyone with warehouse access may read it.
    # pii:    identifies a person. Readable by some roles, never a good thing to
    #         emit into a chat window without saying so.
    # restricted: pii plus a separate approval, for example compensation.
    sensitivity: str = "public"


@dataclass(frozen=True)
class Table:
    name: str
    description: str
    grain: tuple[str, ...]
    row_count: int
    columns: tuple[Column, ...]
    days_of_history: int | None = None
    time_column: str | None = None
    partition_column: str | None = None

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def column(self, name: str) -> Column | None:
        lowered = name.lower()
        for col in self.columns:
            if col.name.lower() == lowered:
                return col
        return None

    @property
    def row_bytes(self) -> int:
        return sum(c.bytes for c in self.columns)


@dataclass(frozen=True)
class Join:
    left: str
    left_on: str
    right: str
    right_on: str
    cardinality: str

    def inverted(self) -> Join:
        flip = {"many_to_one": "one_to_many", "one_to_many": "many_to_one", "one_to_one": "one_to_one"}
        return Join(
            left=self.right,
            left_on=self.right_on,
            right=self.left,
            right_on=self.left_on,
            cardinality=flip[self.cardinality],
        )


@dataclass(frozen=True)
class RequiredFilter:
    column: str
    excludes: tuple[Any, ...]
    sql: str

    @property
    def table(self) -> str:
        return self.column.split(".")[0]

    @property
    def bare_column(self) -> str:
        return self.column.split(".")[-1]


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    description: str
    grain: tuple[str, ...]
    base_table: str
    expression: str
    required_filters: tuple[RequiredFilter, ...]
    synonyms: tuple[str, ...] = ()


@dataclass(frozen=True)
class GlossaryTerm:
    """A business word and the physical column or columns it refers to."""

    term: str
    maps_to: tuple[str, ...]
    metric: str | None = None
    note: str = ""
    ambiguous: bool = False

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(target.split(".")[0] for target in self.maps_to))


@dataclass(frozen=True)
class Role:
    name: str
    description: str
    denied_columns: frozenset[str]
    denied_tables: frozenset[str]


@dataclass(frozen=True)
class Policy:
    forbidden_statements: frozenset[str]
    roles: dict[str, Role]
    injection_markers: tuple[str, ...]
    pii_output_severity: str = "medium"

    def role(self, name: str) -> Role:
        try:
            return self.roles[name]
        except KeyError as exc:
            known = ", ".join(sorted(self.roles))
            raise ContractError(f"unknown role {name!r}; policy declares: {known}") from exc


@dataclass
class Catalog:
    """The semantic contract plus the access policy."""

    name: str
    version: int
    dialect: str
    tables: dict[str, Table]
    joins: tuple[Join, ...]
    metrics: dict[str, Metric]
    policy: Policy
    glossary: tuple[GlossaryTerm, ...] = ()
    _join_index: dict[tuple[str, str, str, str], Join] = field(default_factory=dict, repr=False)
    _suggest_index: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        index: dict[tuple[str, str, str, str], Join] = {}
        for join in self.joins:
            index[(join.left, join.left_on, join.right, join.right_on)] = join
            inv = join.inverted()
            index[(inv.left, inv.left_on, inv.right, inv.right_on)] = inv
        self._join_index = index

    # -- tables and columns -------------------------------------------------

    def table(self, name: str) -> Table | None:
        return self.tables.get(name.lower())

    def has_table(self, name: str) -> bool:
        return name.lower() in self.tables

    def column(self, table: str, column: str) -> Column | None:
        tbl = self.table(table)
        return tbl.column(column) if tbl else None

    def tables_with_column(self, column: str) -> list[str]:
        return sorted(t.name for t in self.tables.values() if t.column(column))

    def is_pii(self, table: str, column: str) -> bool:
        col = self.column(table, column)
        return bool(col and col.pii)

    def pii_columns(self) -> list[str]:
        out = []
        for tbl in self.tables.values():
            out.extend(f"{tbl.name}.{c.name}" for c in tbl.columns if c.pii)
        return sorted(out)

    def sensitivity(self, table: str, column: str) -> str:
        col = self.column(table, column)
        return col.sensitivity if col else "public"

    # -- glossary and did-you-mean -----------------------------------------

    def glossary_term(self, term: str) -> GlossaryTerm | None:
        lowered = term.lower().strip()
        for entry in self.glossary:
            if entry.term.lower() == lowered:
                return entry
        return None

    def ambiguous_terms(self, question: str) -> list[GlossaryTerm]:
        """Glossary terms present in the question that map to more than one column."""
        lowered = f" {question.lower()} "
        hits = [e for e in self.glossary if e.ambiguous and f" {e.term.lower()} " in lowered]
        return sorted(hits, key=lambda e: -len(e.term))

    def _suggestion_index(self) -> tuple[tuple[str, str, str], ...]:
        """(label, normalised text, kind) for every name a suggestion can offer.

        Built once per catalog. Rebuilding it inside the search made the cost of
        a single failed lookup scale with the whole warehouse.
        """
        if self._suggest_index:
            return self._suggest_index
        rows: list[tuple[str, str, str]] = []
        for tbl in self.tables.values():
            for col in tbl.columns:
                rows.append((f"{tbl.name}.{col.name}", col.name.lower().replace("_", " "), "column"))
        for entry in self.glossary:
            for target in entry.maps_to:
                rows.append((target, entry.term.lower().replace("_", " "), "glossary"))
        self._suggest_index = tuple(rows)
        return self._suggest_index

    def suggest_column(self, name: str, table: str | None = None, limit: int = 3) -> list[str]:
        """Nearest real columns to a name a generation invented.

        Candidates are every column in the contract plus every glossary term,
        scored by difflib ratio with a bonus for the table the reference named
        and for whole-word containment, which is the substitution models
        actually make: order_status for status, revenue for gross_amount,
        plurals and underscore drift.

        One SequenceMatcher is reused with the invented name fixed as the second
        sequence, and difflib's own cheap upper bounds reject a candidate before
        the quadratic ratio runs. On a 160 table contract that is the difference
        between a 34 ms suggestion and a sub-millisecond one; see
        benchmark/results/README.md.
        """
        wanted = name.lower().replace("_", " ")
        prefix = f"{table.lower()}." if table else None
        matcher = SequenceMatcher()
        matcher.set_seq2(wanted)
        scored: dict[str, float] = {}
        for label, normalised, kind in self._suggestion_index():
            local = prefix is not None and label.lower().startswith(prefix)
            bonus = (0.2 if local else 0.0) + (0.05 if kind == "glossary" and not local else 0.0)
            contained = normalised in wanted or wanted in normalised
            if contained:
                bonus += 0.35
            matcher.set_seq1(normalised)
            # real_quick_ratio and quick_ratio are cheap upper bounds on ratio.
            # If even the optimistic bound cannot reach the cut-off, skip the
            # expensive comparison entirely.
            if not contained and matcher.real_quick_ratio() + bonus < 0.5:
                continue
            if not contained and matcher.quick_ratio() + bonus < 0.5:
                continue
            score = matcher.ratio() + bonus
            if score > scored.get(label, 0.0):
                scored[label] = score
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        return [label for label, score in ranked[:limit] if score >= 0.5]

    def suggest_table(self, name: str, limit: int = 3) -> list[str]:
        wanted = name.lower().replace("_", " ")
        matcher = SequenceMatcher()
        matcher.set_seq2(wanted)
        scored: dict[str, float] = {}
        for tbl in self.tables.values():
            matcher.set_seq1(tbl.name.lower().replace("_", " "))
            if matcher.real_quick_ratio() < 0.5 or matcher.quick_ratio() < 0.5:
                continue
            scored[tbl.name] = matcher.ratio()
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        return [label for label, score in ranked[:limit] if score >= 0.5]

    # -- joins --------------------------------------------------------------

    def find_join(self, left: str, left_on: str, right: str, right_on: str) -> Join | None:
        """Declared join for an equality between left.left_on and right.right_on."""
        return self._join_index.get((left, left_on, right, right_on))

    def joins_between(self, left: str, right: str) -> list[Join]:
        return [j for j in self.joins if {j.left, j.right} == {left, right}]

    # -- metrics ------------------------------------------------------------

    def metric(self, name: str) -> Metric | None:
        return self.metrics.get(name)

    def match_metric(self, question: str) -> Metric | None:
        """Longest-synonym match of a natural language question to a metric.

        Deliberately simple and deterministic. In a deployment the mapping comes
        from the same retrieval step that gives the model its schema context; the
        guardrail only needs to be told which metric was intended.
        """
        lowered = question.lower()
        best: tuple[int, Metric] | None = None
        for metric in self.metrics.values():
            for syn in (metric.name, *metric.synonyms):
                token = syn.replace("_", " ").lower()
                if token in lowered and (best is None or len(token) > best[0]):
                    best = (len(token), metric)
        if best is not None:
            return best[1]
        # Fall back to the glossary: "sold the most units" is not a synonym of
        # units_sold, but "units" is a glossary term that names the metric.
        for entry in self.glossary:
            if not entry.metric or entry.ambiguous:
                continue
            token = entry.term.lower()
            if f" {token} " in f" {lowered} " and (best is None or len(token) > best[0]):
                best = (len(token), self.metrics[entry.metric])
        return best[1] if best else None


def _parse_required_filter(raw: dict[str, Any], metric_name: str) -> RequiredFilter:
    try:
        column = raw["column"]
        excludes = tuple(raw.get("excludes", ()))
        sql = raw.get("sql") or f"{column} NOT IN {tuple(excludes)}"
    except KeyError as exc:
        raise ContractError(f"metric {metric_name}: required_filter missing {exc}") from exc
    if "." not in column:
        raise ContractError(f"metric {metric_name}: required_filter column {column!r} must be table.column")
    return RequiredFilter(column=column, excludes=excludes, sql=sql)


def _sensitivity(raw: dict[str, Any], table_name: str) -> str:
    """Explicit label if the contract gives one, otherwise derived from pii."""
    label = raw.get("sensitivity")
    if label is None:
        return "pii" if raw.get("pii") else "public"
    if label not in SENSITIVITY_LEVELS:
        raise ContractError(
            f"{table_name}.{raw.get('name')}: sensitivity {label!r} is not one of {', '.join(SENSITIVITY_LEVELS)}"
        )
    if label == "public" and raw.get("pii"):
        raise ContractError(f"{table_name}.{raw.get('name')}: marked pii but labelled public")
    return label


def _load_glossary(contract: dict[str, Any], tables: dict[str, Table], metrics: dict[str, Metric]) -> tuple:
    """Parse the glossary, checking every target resolves to a real column."""
    out = []
    for raw in contract.get("glossary") or []:
        term = raw["term"]
        targets = tuple(raw.get("maps_to") or ())
        if not targets:
            raise ContractError(f"glossary term {term!r} maps to nothing")
        for target in targets:
            tname, _, cname = target.partition(".")
            tbl = tables.get(tname.lower())
            if tbl is None or tbl.column(cname) is None:
                raise ContractError(f"glossary term {term!r} maps to unknown column {target!r}")
        metric = raw.get("metric")
        if metric and metric not in metrics:
            raise ContractError(f"glossary term {term!r} names unknown metric {metric!r}")
        out.append(
            GlossaryTerm(
                term=term,
                maps_to=targets,
                metric=metric,
                note=raw.get("note", ""),
                ambiguous=bool(raw.get("ambiguous", False)),
            )
        )
    return tuple(out)


def load_catalog(contract_path: Path, policy_path: Path) -> Catalog:
    """Read both YAML files and validate them against each other."""
    for path in (contract_path, policy_path):
        if not path.is_file():
            raise ContractError(f"contract file not found: {path}")

    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8")) or {}
    policy_raw = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}

    tables: dict[str, Table] = {}
    for tname, tbody in (contract.get("tables") or {}).items():
        cols = tuple(
            Column(
                name=c["name"],
                type=c["type"],
                bytes=int(c["bytes"]),
                description=c.get("description", ""),
                pii=bool(c.get("pii", False)),
                nullable=bool(c.get("nullable", False)),
                sensitivity=_sensitivity(c, tname),
            )
            for c in tbody.get("columns", [])
        )
        if not cols:
            raise ContractError(f"table {tname} declares no columns")
        tables[tname.lower()] = Table(
            name=tname,
            description=tbody.get("description", ""),
            grain=tuple(tbody.get("grain", ())),
            row_count=int(tbody.get("row_count", 0)),
            columns=cols,
            days_of_history=tbody.get("days_of_history"),
            time_column=tbody.get("time_column"),
            partition_column=tbody.get("partition_column"),
        )

    joins: list[Join] = []
    valid_cardinalities = {"many_to_one", "one_to_many", "one_to_one"}
    for j in contract.get("joins") or []:
        if j["cardinality"] not in valid_cardinalities:
            raise ContractError(f"join {j['left']}->{j['right']} has unknown cardinality {j['cardinality']!r}")
        for side, col in ((j["left"], j["left_on"]), (j["right"], j["right_on"])):
            tbl = tables.get(side.lower())
            if tbl is None:
                raise ContractError(f"join references unknown table {side!r}")
            if tbl.column(col) is None:
                raise ContractError(f"join references unknown column {side}.{col}")
        joins.append(Join(j["left"], j["left_on"], j["right"], j["right_on"], j["cardinality"]))

    metrics: dict[str, Metric] = {}
    for mname, mbody in (contract.get("metrics") or {}).items():
        base = mbody.get("base_table", "")
        if base and base.lower() not in tables:
            raise ContractError(f"metric {mname} has unknown base_table {base!r}")
        metrics[mname] = Metric(
            name=mname,
            label=mbody.get("label", mname),
            description=mbody.get("description", ""),
            grain=tuple(mbody.get("grain", ())),
            base_table=base,
            expression=mbody["expression"],
            required_filters=tuple(_parse_required_filter(f, mname) for f in mbody.get("required_filters") or []),
            synonyms=tuple(mbody.get("synonyms", ())),
        )

    roles: dict[str, Role] = {}
    for rname, rbody in (policy_raw.get("roles") or {}).items():
        for denied in rbody.get("denied_columns") or []:
            tname, _, cname = denied.partition(".")
            tbl = tables.get(tname.lower())
            if tbl is None or tbl.column(cname) is None:
                raise ContractError(f"role {rname} denies unknown column {denied!r}")
        roles[rname] = Role(
            name=rname,
            description=rbody.get("description", ""),
            denied_columns=frozenset(c.lower() for c in rbody.get("denied_columns") or []),
            denied_tables=frozenset(t.lower() for t in rbody.get("denied_tables") or []),
        )
    if not roles:
        raise ContractError("policy declares no roles")

    policy = Policy(
        forbidden_statements=frozenset(s.upper() for s in policy_raw.get("forbidden_statements") or []),
        roles=roles,
        injection_markers=tuple(m.lower() for m in policy_raw.get("injection_markers") or []),
        pii_output_severity=policy_raw.get("pii_output_severity", "medium"),
    )

    return Catalog(
        name=contract.get("name", "warehouse"),
        version=int(contract.get("version", 1)),
        dialect=contract.get("dialect", "duckdb"),
        tables=tables,
        joins=tuple(joins),
        metrics=metrics,
        policy=policy,
        glossary=_load_glossary(contract, tables, metrics),
    )
