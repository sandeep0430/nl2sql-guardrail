"""Shared fixtures. The warehouse is seeded once per session at a small scale."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from nl2sql_guard.catalog import load_catalog
from nl2sql_guard.config import Config
from nl2sql_guard.guard import Guardrail
from nl2sql_guard.seed import seed_warehouse

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_ORDERS = 4000


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def warehouse_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("nl2sql_guard_wh") / "warehouse.duckdb"
    seed_warehouse(path, orders=TEST_ORDERS, seed=20240915)
    return path


@pytest.fixture(scope="session")
def config(warehouse_path: Path) -> Config:
    return dataclasses.replace(Config(root=REPO_ROOT), db_path=warehouse_path)


@pytest.fixture(scope="session")
def catalog(config: Config):
    return load_catalog(config.contract_file, config.policy_file)


@pytest.fixture(scope="session")
def guard(catalog, config) -> Guardrail:
    return Guardrail(catalog, config)


@pytest.fixture
def check(guard):
    def _check(sql: str, question: str = "", metric: str | None = "", role: str | None = None):
        return guard.check(sql, question, metric, role)

    return _check
