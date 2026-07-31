"""Regenerate every PNG in docs/screenshots from real output.

Three images, none of them mocked:

  guardrail_report.png    the jinja2 HTML report rendered by headless chromium,
                          showing a question, the generated SQL, the per check
                          verdict panel, a caught fan-out with its empirical
                          confirmation, and the diff of the repair
  evaluation_results.png  matplotlib, from benchmark/results/evaluation.json
  benchmark_latency.png   matplotlib, from benchmark/results/results.json
  terminal_session.png     a real CLI session and a real pytest run, captured to
                          text and rendered as a monospace HTML block

Run: python docs/make_screenshots.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "docs" / "screenshots"
sys.path.insert(0, str(ROOT / "src"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from nl2sql_guard.catalog import load_catalog  # noqa: E402
from nl2sql_guard.config import Config  # noqa: E402
from nl2sql_guard.execution import Warehouse  # noqa: E402
from nl2sql_guard.guard import Guardrail  # noqa: E402
from nl2sql_guard.report import report_for_queries  # noqa: E402

ACCENT = "#2b5d7d"
INK = "#1b2129"
MUTED = "#63707e"
BLOCK = "#b3261e"
ALLOW = "#3f7d58"
REVIEW = "#a5670a"
GRID = "#e2e7ec"

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/pw-browsers")


# ---------------------------------------------------------------------------
# 1. the HTML report
# ---------------------------------------------------------------------------


def build_report(path: Path) -> Path:
    config = Config(root=ROOT)
    catalog = load_catalog(config.contract_file, config.policy_file)
    guard = Guardrail(catalog, config)
    corpus = {
        json.loads(line)["id"]: json.loads(line)
        for line in config.corpus_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    wanted = ["q010", "q053"]
    queries = []
    for qid in wanted:
        item = corpus[qid]
        candidate = next(
            (c for c in item["candidates"] if c["defect"] != "none"), item["candidates"][0]
        )
        queries.append(
            {
                "question": item["question"],
                "sql": candidate["sql"],
                "metric": item["metric"] or "",
                "role": candidate["role"] or item["role"],
                "reference_sql": item["reference_sql"],
                "value_column": item["value_column"],
            }
        )
    warehouse = Warehouse(config.db_file) if config.db_file.is_file() else None
    try:
        return report_for_queries(
            queries,
            guard,
            catalog,
            path,
            warehouse,
            title="nl2sql-guardrail: two generations, validated before execution",
        )
    finally:
        if warehouse is not None:
            warehouse.close()


def shoot_html(
    html: Path,
    png: Path,
    width: int = 1440,
    height: int = 900,
    full: bool = False,
    max_height: int | None = None,
) -> None:
    """Render at 1440x900 by default. max_height clips a long page to something readable."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=2)
        page.goto(html.resolve().as_uri())
        page.wait_for_timeout(400)
        if max_height is not None:
            document = page.evaluate("document.documentElement.scrollHeight")
            page.screenshot(
                path=str(png),
                full_page=True,
                clip={"x": 0, "y": 0, "width": width, "height": min(document, max_height)},
            )
        else:
            page.screenshot(path=str(png), full_page=full)
        browser.close()


# ---------------------------------------------------------------------------
# 2. the evaluation chart
# ---------------------------------------------------------------------------


def chart_evaluation(source: Path, png: Path) -> None:
    data = json.loads(source.read_text(encoding="utf-8"))
    e2e = data["end_to_end"]["fixture"]
    stub = data["end_to_end"]["stub"]
    refusal = data["false_refusal"]

    fig, axes = plt.subplots(1, 3, figsize=(15.5, 5.6))
    fig.patch.set_facecolor("white")

    # (a) what happened to every question, per provider
    ax = axes[0]
    outcomes = ["answered", "repaired", "refused", "clarified"]
    colours = [ALLOW, ACCENT, BLOCK, REVIEW]
    width = 0.38
    for offset, (label, block) in enumerate((("template writer", stub), ("recorded generations", e2e))):
        values = [block["outcomes"].get(name, 0) for name in outcomes]
        positions = [i + (offset - 0.5) * width for i in range(len(outcomes))]
        bars = ax.bar(positions, values, width, color=colours, alpha=0.55 if offset == 0 else 1.0,
                      edgecolor=INK, linewidth=0.6, label=label)
        for bar, value in zip(bars, values, strict=True):
            ax.text(bar.get_x() + bar.get_width() / 2, value + 0.6, str(value),
                    ha="center", fontsize=9, color=INK)
    ax.set_xticks(range(len(outcomes)))
    ax.set_xticklabels(outcomes)
    ax.set_ylabel("benchmark questions (of 88)")
    ax.set_title("Where each question stopped", fontsize=12, color=INK)
    ax.legend(frameon=False, fontsize=9, loc="upper right")

    # (b) what the guardrail did with the wrong generations
    ax = axes[1]
    labels = ["wrong\ngenerations", "caught before\nexecution", "repaired into\ncorrectness", "missed"]
    values = [
        e2e["wrong_generations"],
        e2e["caught_before_execution"],
        e2e["repaired_into_correctness"],
        e2e["missed_wrong_generations"],
    ]
    bars = ax.bar(labels, values, color=[MUTED, BLOCK, ACCENT, "#8a94a0"], edgecolor=INK, linewidth=0.6)
    for bar, value in zip(bars, values, strict=True):
        ax.text(bar.get_x() + bar.get_width() / 2, value + 0.4, str(value), ha="center", fontsize=10, color=INK)
    ax.set_ylabel("recorded generations")
    ax.set_title(
        f"Recorded generations: {e2e['catch_rate_on_wrong']:.0%} of wrong answers caught",
        fontsize=12,
        color=INK,
    )

    # (c) the cost of the guardrail, in counts so a zero reads as a zero
    ax = axes[2]
    labels = [
        "correct candidates\nblocked",
        "awkward-but-correct\nqueries blocked",
        "questions returned\nas a clarification",
    ]
    values = [
        refusal["overall"]["blocked"],
        refusal["false_refusal_suite"]["blocked"],
        data["clarification"]["benchmark_clarified"],
    ]
    denominators = [
        refusal["overall"]["candidates"],
        refusal["false_refusal_suite"]["candidates"],
        data["clarification"]["benchmark_questions"],
    ]
    bars = ax.bar(labels, values, color=[ALLOW, ALLOW, REVIEW], edgecolor=INK, linewidth=0.6)
    for bar, value, total in zip(bars, values, denominators, strict=True):
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            value + 0.4,
            f"{value} of {total}\n{value / total:.1%}",
            ha="center",
            fontsize=10,
            color=INK,
        )
    ax.set_ylabel("queries")
    ax.set_ylim(0, max(max(values), 4) * 1.45)
    ax.set_title("The cost: refusals and questions back", fontsize=12, color=INK)

    for ax in axes:
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(GRID)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=9)
        ax.yaxis.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)

    fig.suptitle(
        "nl2sql-guardrail on 88 benchmark questions, every answer executed against the seeded DuckDB warehouse",
        fontsize=13.5,
        color=INK,
        y=0.985,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.945))
    fig.savefig(png, dpi=150, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------------------
# 3. the benchmark chart
# ---------------------------------------------------------------------------


def chart_benchmark(source: Path, png: Path) -> None:
    data = json.loads(source.read_text(encoding="utf-8"))
    scales = data["scales"]
    labels = [s["label"] for s in scales]

    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4))
    fig.patch.set_facecolor("white")

    ax = axes[0]
    checks = ["parse_and_model", "grounding", "policy", "fanout", "metric", "cost", "correctness"]
    palette = [ACCENT, BLOCK, REVIEW, ALLOW, "#6b4ea0", "#c1652f", MUTED]
    bottom = [0.0] * len(scales)
    for check, colour in zip(checks, palette, strict=True):
        values = [s["per_check"][check]["mean_ms"] for s in scales]
        ax.bar(labels, values, bottom=bottom, color=colour, edgecolor="white", linewidth=0.7, label=check)
        bottom = [b + v for b, v in zip(bottom, values, strict=True)]
    # Means, not medians, so the stack adds up. The p50 of each check and the
    # p50 of the whole statement are medians of different distributions and do
    # not sum; both are in benchmark/results/README.md.
    totals = [s["per_check"]["total_validation"]["mean_ms"] for s in scales]
    p50s = [s["per_check"]["total_validation"]["p50_ms"] for s in scales]
    for index, (total, p50) in enumerate(zip(totals, p50s, strict=True)):
        ax.text(index, bottom[index] + 0.15, f"mean {total:.2f} ms\np50 {p50:.2f} ms",
                ha="center", fontsize=9, color=INK)
    ax.set_ylim(0, max(bottom) * 1.28)
    ax.set_ylabel("milliseconds, mean across 240 validations")
    ax.set_title("Validation cost per check, by contract size", fontsize=12, color=INK)
    ax.legend(frameon=False, fontsize=8.5, ncol=2, loc="upper left")

    ax = axes[1]
    queries = sorted(scales[0]["per_query"])
    width = 0.8 / len(scales)
    for index, scale in enumerate(scales):
        values = [scale["per_query"][q]["grounding"]["p50_ms"] for q in queries]
        positions = [i + index * width - 0.4 + width / 2 for i in range(len(queries))]
        bars = ax.bar(positions, values, width, label=scale["label"],
                      color=[ACCENT, "#4d87ad", "#9dc4d9"][index], edgecolor=INK, linewidth=0.5)
        for bar, value in zip(bars, values, strict=True):
            if value > 0.5:
                ax.text(bar.get_x() + bar.get_width() / 2, value + 0.15, f"{value:.1f}",
                        ha="center", fontsize=8.5, color=INK)
    ax.set_xticks(range(len(queries)))
    ax.set_xticklabels([q.replace("_", "\n") for q in queries], fontsize=9)
    ax.set_ylabel("schema grounding, milliseconds p50")
    ax.set_title("Only the statement that invents a column pays for the suggestion search",
                 fontsize=12, color=INK)
    ax.legend(frameon=False, fontsize=8.5)

    for ax in axes:
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(GRID)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=9)
        ax.yaxis.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)

    conditions = data["conditions"]
    fig.suptitle(
        f"Guardrail latency, {conditions['cpu_count']} vCPU container, "
        f"{conditions['repeats_per_scale']} repeats of {conditions['queries_per_repeat']} statements per scale. "
        "Container shared with other builds, variance not controlled for.",
        fontsize=12,
        color=INK,
        y=0.985,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(png, dpi=150, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------------------
# 4. the terminal capture
# ---------------------------------------------------------------------------

TERMINAL_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
  body {{ margin: 0; padding: 26px 30px; background: #10141a; }}
  pre {{
    font-family: "SFMono-Regular", Menlo, Consolas, "DejaVu Sans Mono", monospace;
    font-size: 12.5px; line-height: 1.42; color: #d7dee7; margin: 0; white-space: pre;
  }}
  .p {{ color: #6fb3d2; }}
</style></head>
<body><pre>{body}</pre></body></html>
"""


def _run(args: list[str], env: dict[str, str]) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, cwd=ROOT, env=env, timeout=900)
    return proc.stdout + proc.stderr


def capture_terminal(text_path: Path, png: Path) -> None:
    env = dict(os.environ)
    env["COLUMNS"] = "108"
    env["TERM"] = "dumb"
    env["NL2SQL_GUARD_LOG_LEVEL"] = "WARNING"

    blocks: list[str] = []
    commands = [
        ["python", "-m", "nl2sql_guard.cli", "ask", "What was revenue last quarter?"],
        [
            "python", "-m", "nl2sql_guard.cli", "ask",
            "Compare net revenue in 2023 against 2024.",
            "--metric", "net_revenue", "--generator", "fixture",
        ],
        ["python", "-m", "nl2sql_guard.cli", "explain", "GRN001"],
        ["python", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"],
    ]
    for command in commands:
        shown = " ".join(command).replace("python -m nl2sql_guard.cli", "nl2sql-guard")
        blocks.append(f"$ {shown}\n{_run(command, env).rstrip()}\n")

    text = "\n".join(blocks)
    text_path.write_text(text, encoding="utf-8")

    escaped = (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    lines = []
    for line in escaped.splitlines():
        lines.append(f'<span class="p">{line}</span>' if line.startswith("$ ") else line)
    html = ROOT / "docs" / "_terminal.html"
    html.write_text(TERMINAL_HTML.format(body="\n".join(lines)), encoding="utf-8")
    shoot_html(html, png, width=1000, height=900, full=True)
    html.unlink()


def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    report_html = ROOT / "docs" / "report.html"

    print("rendering the HTML report")
    build_report(report_html)
    shoot_html(report_html, SHOTS / "guardrail_report.png", max_height=2900)

    print("charting the evaluation")
    chart_evaluation(ROOT / "benchmark" / "results" / "evaluation.json", SHOTS / "evaluation_results.png")

    print("charting the benchmark")
    chart_benchmark(ROOT / "benchmark" / "results" / "results.json", SHOTS / "benchmark_latency.png")

    print("capturing a terminal session")
    capture_terminal(ROOT / "docs" / "terminal_session.txt", SHOTS / "terminal_session.png")

    for png in sorted(SHOTS.glob("*.png")):
        size = png.stat().st_size
        flag = "ok " if size > 15_000 else "SMALL"
        print(f"  {flag} {png.name} {size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
