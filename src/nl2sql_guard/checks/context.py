"""Everything a check needs to run, assembled once per query."""

from __future__ import annotations

from dataclasses import dataclass

from ..analysis import Analysis
from ..catalog import Catalog, Metric
from ..config import Config


@dataclass(frozen=True)
class CheckContext:
    sql: str
    analysis: Analysis
    catalog: Catalog
    config: Config
    question: str = ""
    metric: Metric | None = None
    role: str = "analyst"

    @property
    def role_policy(self):
        return self.catalog.policy.role(self.role)
