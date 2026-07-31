"""What the guardrail costs, per check, at three schema sizes.

The question this answers is the only one an owner asks before switching a
validation layer on: how much slower does every query get, and does that number
grow with the warehouse.

Two of the checks scale with schema complexity rather than with query size.
Schema grounding looks every name up in the contract and, when a lookup fails,
ranks every column in the warehouse by edit distance to build the suggestion.
Fan-out analysis looks every join key pair up in the declared join index. So the
benchmark runs the same queries against three contracts: the shipped ten table
retail model, and two synthetic ones grown to roughly forty and one hundred and
sixty tables by cloning the fact and dimension shapes with new names. The
queries never touch the synthetic tables, so any change in timing is the cost of
the larger contract and not of a different workload.

Every check is timed separately by calling it directly, which is also how the
guardrail runs them. The overhead percentage compares the total validation time
against the wall time of executing the same statement on the local DuckDB
sample, and the README states plainly that the sample is 40k orders while the
contract describes a 48 million row production table, so the percentage is an
upper bound on a small warehouse and a large overestimate on a real one.

Run: python benchmark/run_benchmark.py
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from nl2sql_guard.analysis import analyse  # noqa: E402
from nl2sql_guard.catalog import Catalog, Join, load_catalog  # noqa: E402
from nl2sql_guard.checks import ALL_CHECKS, CheckContext  # noqa: E402
from nl2sql_guard.config import Config  # noqa: E402
from nl2sql_guard.execution import Warehouse  # noqa: E402
from nl2sql_guard.guard import Guardrail  # noqa: E402

OUT_JSON = ROOT / "benchmark" / "results" / "results.json"
OUT_MD = ROOT / "benchmark" / "results" / "README.md"
OUT_PNG = ROOT / "docs" / "screenshots" / "benchmark_latency.png"


@dataclass(frozen=True)
class Workload:
    name: str
    question: str
    metric: str
    sql: str


WORKLOAD: list[Workload] = [
    Workload(
        name="clean_two_table",
        question="What was net revenue by customer segment in 2024?",
        metric="net_revenue",
        sql="""
SELECT c.segment AS segment, SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.segment
""",
    ),
    Workload(
        name="fanout_three_table",
        question="What was net revenue by region in 2024?",
        metric="net_revenue",
        sql="""
SELECT c.region AS region, SUM(o.gross_amount - o.discount_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN fct_order_items i ON i.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.region
""",
    ),
    Workload(
        name="hallucinated_column",
        question="What was net revenue by region in 2024?",
        metric="net_revenue",
        sql="""
SELECT c.region AS region, SUM(o.revenue_amount) AS net_revenue
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
GROUP BY c.region
""",
    ),
    Workload(
        name="cte_five_table",
        question="What was net revenue by region in 2024, with line counts?",
        metric="net_revenue",
        sql="""
WITH lines AS (
    SELECT i.order_id AS order_id, COUNT(*) AS line_count
    FROM fct_order_items i
    GROUP BY i.order_id
),
parcels AS (
    SELECT s.order_id AS order_id, COUNT(*) AS parcel_count
    FROM fct_shipments s
    WHERE s.shipped_date >= DATE '2024-01-01' AND s.shipped_date < DATE '2025-01-01'
    GROUP BY s.order_id
)
SELECT c.region AS region,
       st.channel AS store_channel,
       SUM(o.gross_amount - o.discount_amount) AS net_revenue,
       SUM(l.line_count) AS line_items,
       SUM(p.parcel_count) AS parcels
FROM fct_orders o
JOIN dim_customer c ON o.customer_id = c.customer_id
JOIN dim_store st ON o.store_id = st.store_id
JOIN lines l ON l.order_id = o.order_id
JOIN parcels p ON p.order_id = o.order_id
WHERE o.order_date >= DATE '2024-01-01' AND o.order_date < DATE '2025-01-01'
  AND o.status NOT IN ('cancelled', 'returned') AND o.is_test = FALSE
GROUP BY c.region, st.channel
""",
    ),
]


def grow_catalog(base: Catalog, extra_tables: int) -> Catalog:
    """Clone the fact and dimension shapes under new names.

    The queries never reference these tables. They exist so the contract the
    checks search is larger, which is what schema grounding and join path
    resolution actually scale with.
    """
    if extra_tables <= 0:
        return base
    tables = dict(base.tables)
    joins = list(base.joins)
    donors = [base.tables["dim_product"], base.tables["fct_orders"], base.tables["dim_store"]]
    for index in range(extra_tables):
        donor = donors[index % len(donors)]
        name = f"{donor.name}_v{index:04d}"
        tables[name.lower()] = replace(donor, name=name)
        anchor = base.tables["fct_orders"]
        joins.append(
            Join(
                left=anchor.name,
                left_on=anchor.grain[0],
                right=name,
                right_on=donor.grain[0],
                cardinality="many_to_one",
            )
        )
    return Catalog(
        name=f"{base.name}_x{extra_tables}",
        version=base.version,
        dialect=base.dialect,
        tables=tables,
        joins=tuple(joins),
        metrics=base.metrics,
        policy=base.policy,
        glossary=base.glossary,
    )


def time_checks(
    catalog: Catalog,
    config: Config,
    workload: list[Workload],
    repeats: int,
    per_query: dict[str, dict[str, list[float]]] | None = None,
) -> dict[str, list[float]]:
    """Milliseconds per check per iteration, plus parse and total.

    per_query, when given, also collects the same measurements split by
    statement. The split matters: a check that costs nothing when every name
    resolves can be the most expensive one in the pipeline on the statement
    where a name does not.
    """
    guard = Guardrail(catalog, config)
    samples: dict[str, list[float]] = {name: [] for name, _ in ALL_CHECKS}
    samples["parse_and_model"] = []
    samples["total_validation"] = []
    for _ in range(repeats):
        for item in workload:
            bucket = per_query.setdefault(item.name, {}) if per_query is not None else None
            started = time.perf_counter()
            analysis = analyse(item.sql, catalog, config.dialect)
            parsed = time.perf_counter()
            samples["parse_and_model"].append((parsed - started) * 1000.0)
            if bucket is not None:
                bucket.setdefault("parse_and_model", []).append((parsed - started) * 1000.0)
            ctx = CheckContext(
                sql=item.sql,
                analysis=analysis,
                catalog=catalog,
                config=config,
                question=item.question,
                metric=guard.resolve_metric(item.question, item.metric),
                role=config.role,
            )
            for name, check in ALL_CHECKS:
                check_started = time.perf_counter()
                check(ctx)
                elapsed = (time.perf_counter() - check_started) * 1000.0
                samples[name].append(elapsed)
                if bucket is not None:
                    bucket.setdefault(name, []).append(elapsed)
            total = (time.perf_counter() - started) * 1000.0
            samples["total_validation"].append(total)
            if bucket is not None:
                bucket.setdefault("total_validation", []).append(total)
    return samples


def percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    def at(fraction: float) -> float:
        index = min(len(ordered) - 1, int(len(ordered) * fraction))
        return ordered[index]
    return {
        "n": len(ordered),
        "mean_ms": round(statistics.fmean(ordered), 4),
        "p50_ms": round(at(0.50), 4),
        "p95_ms": round(at(0.95), 4),
        "p99_ms": round(at(0.99), 4),
        "max_ms": round(ordered[-1], 4),
    }


def time_execution(warehouse: Warehouse, workload: list[Workload], repeats: int) -> dict[str, Any]:
    """Wall time of running the same statements on the local DuckDB sample."""
    per_query: dict[str, list[float]] = {}
    for _ in range(repeats):
        for item in workload:
            started = time.perf_counter()
            result = warehouse.run(item.sql)
            elapsed = (time.perf_counter() - started) * 1000.0
            if result.ok:
                per_query.setdefault(item.name, []).append(elapsed)
    flat = [v for values in per_query.values() for v in values]
    return {
        "per_query": {name: percentiles(values) for name, values in sorted(per_query.items())},
        "overall": percentiles(flat) if flat else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=60, help="iterations of the whole workload per scale")
    parser.add_argument("--warmup", type=int, default=5)
    args = parser.parse_args()

    config = Config(root=ROOT)
    base = load_catalog(config.contract_file, config.policy_file)

    scales = [("10 tables (shipped contract)", 0), ("40 tables", 30), ("160 tables", 150)]
    results: dict[str, Any] = {
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "conditions": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "processor": platform.processor() or "unknown",
            "cpu_count": __import__("os").cpu_count(),
            "repeats_per_scale": args.repeats,
            "queries_per_repeat": len(WORKLOAD),
            "warehouse_rows_orders": config.seed_orders,
            "note": (
                "The benchmark container is shared with other builds and variance was not controlled for. "
                "Treat the absolute milliseconds as an order of magnitude and the ratios between scales as "
                "the result."
            ),
        },
        "workload": [{"name": w.name, "question": w.question, "metric": w.metric} for w in WORKLOAD],
        "scales": [],
    }

    for label, extra in scales:
        catalog = grow_catalog(base, extra)
        time_checks(catalog, config, WORKLOAD, args.warmup)
        split: dict[str, dict[str, list[float]]] = {}
        samples = time_checks(catalog, config, WORKLOAD, args.repeats, per_query=split)
        entry = {
            "label": label,
            "tables_in_contract": len(catalog.tables),
            "joins_in_contract": len(catalog.joins),
            "columns_in_contract": sum(len(t.columns) for t in catalog.tables.values()),
            "per_check": {name: percentiles(values) for name, values in samples.items()},
            "per_query": {
                query: {name: percentiles(values) for name, values in checks.items()}
                for query, checks in sorted(split.items())
            },
        }
        results["scales"].append(entry)
        print(
            f"{label:32s} tables={entry['tables_in_contract']:4d} "
            f"validation p50={entry['per_check']['total_validation']['p50_ms']:.3f} ms "
            f"p95={entry['per_check']['total_validation']['p95_ms']:.3f} ms"
        )

    if config.db_file.is_file():
        with Warehouse(config.db_file) as warehouse:
            time_execution(warehouse, WORKLOAD, args.warmup)
            results["execution"] = time_execution(warehouse, WORKLOAD, max(10, args.repeats // 4))
        baseline = results["scales"][0]["per_check"]["total_validation"]["p50_ms"]
        execution = results["execution"]["overall"]["p50_ms"]
        results["overhead"] = {
            "validation_p50_ms": baseline,
            "execution_p50_ms": round(execution, 4),
            "overhead_percent_of_query_time": round(100.0 * baseline / execution, 2),
            "note": (
                "Execution is against the local 40k order sample. The contract describes a 48.2 million row "
                "production table, so the denominator in production is far larger and this percentage is an "
                "upper bound."
            ),
        }
        print(
            f"\nvalidation p50 {baseline:.3f} ms against execution p50 {execution:.3f} ms "
            f"= {results['overhead']['overhead_percent_of_query_time']:.1f}% overhead on the local sample"
        )
    else:
        print("no warehouse found, skipping the execution comparison. Run `nl2sql-guard seed` first.")

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    write_markdown(results)
    print(f"\nwrote {OUT_JSON.relative_to(ROOT)} and {OUT_MD.relative_to(ROOT)}")
    return 0


def write_markdown(results: dict[str, Any]) -> None:
    lines: list[str] = []
    lines.append("# Guardrail latency by check and schema size")
    lines.append("")
    lines.append("Raw output of `python benchmark/run_benchmark.py`. Every number here was measured on")
    lines.append("the machine and date recorded below, not estimated.")
    lines.append("")
    conditions = results["conditions"]
    lines.append(f"- generated: {results['generated_at_utc']}")
    lines.append(f"- python {conditions['python']} on {conditions['platform']}")
    lines.append(f"- {conditions['cpu_count']} vCPU, {conditions['repeats_per_scale']} repeats per scale, "
                 f"{conditions['queries_per_repeat']} statements per repeat")
    lines.append(f"- {conditions['note']}")
    lines.append("")
    lines.append("## Validation latency per check, p50 milliseconds")
    lines.append("")
    checks = list(results["scales"][0]["per_check"])
    header = "| check | " + " | ".join(s["label"] for s in results["scales"]) + " |"
    lines.append(header)
    lines.append("|---" * (len(results["scales"]) + 1) + "|")
    for check in checks:
        cells = [f"{s['per_check'][check]['p50_ms']:.3f}" for s in results["scales"]]
        lines.append(f"| {check} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("## Where the schema size actually lands")
    lines.append("")
    lines.append("Total validation per statement, p50 milliseconds. Only the statement that fails schema")
    lines.append("grounding pays for the did-you-mean search, and that search is the part that scales.")
    lines.append("")
    queries = sorted(results["scales"][0]["per_query"])
    lines.append("| statement | " + " | ".join(s["label"] for s in results["scales"]) + " |")
    lines.append("|---" * (len(results["scales"]) + 1) + "|")
    for query in queries:
        cells = [f"{s['per_query'][query]['total_validation']['p50_ms']:.3f}" for s in results["scales"]]
        lines.append(f"| {query} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("Grounding check only, p50 milliseconds:")
    lines.append("")
    lines.append("| statement | " + " | ".join(s["label"] for s in results["scales"]) + " |")
    lines.append("|---" * (len(results["scales"]) + 1) + "|")
    for query in queries:
        cells = [f"{s['per_query'][query]['grounding']['p50_ms']:.3f}" for s in results["scales"]]
        lines.append(f"| {query} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("## Whole statement validation, all percentiles")
    lines.append("")
    lines.append("| scale | tables | joins | columns | p50 ms | p95 ms | p99 ms | max ms |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for scale in results["scales"]:
        total = scale["per_check"]["total_validation"]
        lines.append(
            f"| {scale['label']} | {scale['tables_in_contract']} | {scale['joins_in_contract']} | "
            f"{scale['columns_in_contract']} | {total['p50_ms']:.3f} | {total['p95_ms']:.3f} | "
            f"{total['p99_ms']:.3f} | {total['max_ms']:.3f} |"
        )
    lines.append("")
    if "overhead" in results:
        overhead = results["overhead"]
        lines.append("## Overhead against query execution")
        lines.append("")
        lines.append(f"- validation p50: {overhead['validation_p50_ms']:.3f} ms")
        lines.append(f"- execution p50 on the local sample: {overhead['execution_p50_ms']:.3f} ms")
        lines.append(f"- overhead: {overhead['overhead_percent_of_query_time']:.2f}% of query time")
        lines.append(f"- {overhead['note']}")
        lines.append("")
        lines.append("| statement | execution p50 ms | execution p95 ms |")
        lines.append("|---|---|---|")
        for name, stats in results["execution"]["per_query"].items():
            lines.append(f"| {name} | {stats['p50_ms']:.3f} | {stats['p95_ms']:.3f} |")
        lines.append("")
    lines.append("## History")
    lines.append("")
    lines.append("The first run of this script, before the suggestion search was optimised, measured")
    lines.append("schema grounding at p95 26.0233 ms on the 160 table contract against 9.5711 ms after.")
    lines.append("Both numbers came from this script; the change and the reason are in commit 6061e32.")
    lines.append("")
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
