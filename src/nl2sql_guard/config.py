"""Runtime configuration, loaded from environment variables only.

Nothing in this package hardcodes a path, a threshold or a role. Every value a
caller might reasonably want to change is declared here with a safe default, so
the tool runs from a fresh clone with no .env file and no cloud credentials.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ENV_PREFIX = "NL2SQL_GUARD_"


def _repo_root() -> Path:
    """Directory the package was installed from, or the current directory.

    src/nl2sql_guard/config.py -> src/nl2sql_guard -> src -> repo root.
    When installed as a wheel the repo layout is gone, so fall back to cwd.
    """
    here = Path(__file__).resolve()
    candidate = here.parent.parent.parent
    if (candidate / "contracts").is_dir():
        return candidate
    return Path.cwd()


def _env(name: str, default: str) -> str:
    return os.environ.get(ENV_PREFIX + name, default)


def _env_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}{name} must be a number, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{ENV_PREFIX}{name} must be a boolean, got {raw!r}")


@dataclass(frozen=True)
class Config:
    """Everything the guardrail reads at runtime."""

    root: Path = field(default_factory=_repo_root)

    # Inputs.
    contract_path: Path = field(default_factory=lambda: Path(_env("CONTRACT_PATH", "contracts/semantic_layer.yml")))
    policy_path: Path = field(default_factory=lambda: Path(_env("POLICY_PATH", "contracts/policy.yml")))
    corpus_path: Path = field(default_factory=lambda: Path(_env("CORPUS_PATH", "corpus/corpus.jsonl")))
    clarification_path: Path = field(
        default_factory=lambda: Path(_env("CLARIFICATION_PATH", "corpus/clarification_set.jsonl"))
    )
    db_path: Path = field(default_factory=lambda: Path(_env("DB_PATH", "warehouse/warehouse.duckdb")))

    # Warehouse seeding. The local warehouse is a small execution sample; the
    # production-scale statistics used for cost estimates live in the contract.
    seed_orders: int = field(default_factory=lambda: _env_int("SEED_ORDERS", 40000))
    seed_random_seed: int = field(default_factory=lambda: _env_int("SEED_RANDOM_SEED", 20240915))

    # Identity of the caller whose query is being validated.
    role: str = field(default_factory=lambda: _env("ROLE", "analyst"))
    read_only: bool = field(default_factory=lambda: _env_bool("READ_ONLY", True))

    # Dialect the generated SQL is written in, and the warehouse dialect it is
    # transpiled to for the dialect conformance test.
    dialect: str = field(default_factory=lambda: _env("DIALECT", "duckdb"))
    target_dialect: str = field(default_factory=lambda: _env("TARGET_DIALECT", "snowflake"))

    # Cost bounds.
    max_scan_gb: float = field(default_factory=lambda: _env_float("MAX_SCAN_GB", 50.0))
    large_table_rows: int = field(default_factory=lambda: _env_int("LARGE_TABLE_ROWS", 5_000_000))
    default_lookback_days: int = field(default_factory=lambda: _env_int("DEFAULT_LOOKBACK_DAYS", 90))
    wide_table_columns: int = field(default_factory=lambda: _env_int("WIDE_TABLE_COLUMNS", 6))

    # Decision thresholds. A query is blocked when it carries a finding at or
    # above block_severity, or when confidence falls below review_below.
    block_severity: str = field(default_factory=lambda: _env("BLOCK_SEVERITY", "high"))
    review_below: float = field(default_factory=lambda: _env_float("REVIEW_BELOW", 0.60))

    # Confidence calibration. The raw score is mapped through a logistic fitted
    # on the labelled corpus; the coefficients live in this file.
    calibration_path: Path = field(default_factory=lambda: Path(_env("CALIBRATION_PATH", "contracts/calibration.json")))
    calibration_split: float = field(default_factory=lambda: _env_float("CALIBRATION_SPLIT", 0.5))
    calibration_bins: int = field(default_factory=lambda: _env_int("CALIBRATION_BINS", 10))

    # Generator used by `nl2sql-guard generate`. "stub" is a deterministic
    # offline template generator. No network call is made by any built-in
    # generator; see src/nl2sql_guard/generator.py.
    generator: str = field(default_factory=lambda: _env("GENERATOR", "stub"))

    # Outputs.
    report_path: Path = field(default_factory=lambda: Path(_env("REPORT_PATH", "docs/report.html")))
    eval_path: Path = field(default_factory=lambda: Path(_env("EVAL_PATH", "benchmark/results/evaluation.json")))

    # Logging.
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    log_format: str = field(default_factory=lambda: _env("LOG_FORMAT", "json"))

    def resolve(self, path: Path) -> Path:
        """Make a configured relative path absolute against the repo root."""
        return path if path.is_absolute() else (self.root / path)

    @property
    def contract_file(self) -> Path:
        return self.resolve(self.contract_path)

    @property
    def policy_file(self) -> Path:
        return self.resolve(self.policy_path)

    @property
    def corpus_file(self) -> Path:
        return self.resolve(self.corpus_path)

    @property
    def clarification_file(self) -> Path:
        return self.resolve(self.clarification_path)

    @property
    def db_file(self) -> Path:
        return self.resolve(self.db_path)

    @property
    def calibration_file(self) -> Path:
        return self.resolve(self.calibration_path)

    @property
    def report_file(self) -> Path:
        return self.resolve(self.report_path)

    @property
    def eval_file(self) -> Path:
        return self.resolve(self.eval_path)


def load_config() -> Config:
    """Build a Config from the current environment."""
    return Config()
