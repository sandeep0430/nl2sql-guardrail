# nl2sql-guardrail

**A validation layer between a text-to-SQL model and the warehouse that caught 30 of 30 wrong generations before execution, at 4.56 ms per query.**

[![ci](https://github.com/sandeepponugoti/nl2sql-guardrail/actions/workflows/ci.yml/badge.svg)](.github/workflows/ci.yml)
[![coverage](https://img.shields.io/badge/coverage-89%25-3f7d58)](#tests-and-coverage)
[![license](https://img.shields.io/badge/license-MIT-2b5d7d)](LICENSE)
[![wrong generations caught](https://img.shields.io/badge/wrong%20generations%20caught-30%20of%2030-b3261e)](benchmark/results/evaluation.json)

> No model API is called anywhere in this repository. There is no API key, nothing opens a
> socket, and the CI workflow declares no secrets. That is deliberate: a validator that is
> itself stochastic cannot be a gate, and a benchmark number that cannot be reproduced is a
> claim rather than a measurement. See [ADR 0001](docs/adr/0001-deterministic-ast-validation-over-an-llm-reviewer.md)
> and [ADR 0002](docs/adr/0002-templated-retrieval-over-shipping-a-model.md).

## What this solves

- **A generated query joins at the wrong grain and silently multiplies revenue.** The semantic
  contract declares the grain of every table and the cardinality of every join path, so fan-out
  is proved from the AST before execution and then confirmed against the data. Measured on the
  benchmark: all 84 defective generations that were executed ran without an error, 71 of them
  returned a different number than the certified reference, and the median absolute error was
  **23.9%**.
- **A generated query quietly drops the filter every analyst knows about.** Certified metrics
  carry their expression and their required exclusions, and conformance is compared on structure
  rather than text, so an allow-list filter is accepted and a missing one is named. **14 of 53
  repairs** were the exact missing predicate, and every one of those returned the reference
  answer exactly.
- **A guardrail that refuses correct work gets switched off.** Sixteen deliberately awkward but
  correct queries (pre-aggregated CTEs, anti-joins, CASE pivots, UNION ALL, date spines) are
  committed as a false refusal suite. Five were refused on the first run; all five were bugs in
  the rules and are fixed in [`e3ee335`](#hardest-problem-solved). Current measured false refusal
  rate: **0 of 90 correct candidates blocked**.

## Executive summary

A self-serve analytics assistant is easy to demo and expensive to ship. The demo asks "what was
revenue by region last quarter", gets SQL back, and shows a number. What the demo does not show
is the query joining the order header to the line items and inflating revenue by the average
number of lines per order, which on the warehouse seeded in this repository is a factor of 3.02.
The query runs. No engine, linter or type system objects. The number reaches a slide. Take a
mid-size retailer with a twelve person analytics team: one wrong quarterly revenue figure that
survives a review cycle costs a week of three people re-deriving and reconciling it, and the
credibility of the assistant does not come back. That figure is a representative scenario, not
a measurement from a customer.

This repository is the layer that sits between the model and the warehouse. Every generation is
parsed with sqlglot into a scope-aware model, and each of six check families is a pure function
of that model and a curated semantic contract: schema grounding with a did-you-mean suggestion,
grain and fan-out safety proved from declared cardinalities, certified metric conformance,
cost and blast radius against production statistics, access policy including small-group
disclosure, and the determinism smells that change a value without changing a shape. Where the
contract determines the fix, it is applied to the AST and handed back with a unified diff and
the finding it resolved. Where it does not, the repairer declines with a reason rather than
guessing. Ahead of all of it, a clarification path returns a question instead of SQL when the
question has a fork in it that no generator can resolve. Everything runs on DuckDB locally with
sqlglot, pyyaml, jinja2 and rich. Snowflake, Azure SQL and Postgres appear only as
transpilation targets, asserted in the tests.

Measured on 88 benchmark questions and 189 labelled candidate generations, all executed against
the seeded warehouse on a shared 2 vCPU container. Against recorded generations carrying
realistic defects: 59.5% of them returned the gold answer, **30 of the 30 that did not were
caught before execution**, 7 were repaired into correctness, and the delivered accuracy rose to
63.5%. Against the labelled corpus: recall 1.00, precision 1.00, **false positive rate 0.00** on
90 correct candidates. The cost side, stated because it is the number that decides adoption:
**15.9% of benchmark questions are returned as a clarifying question rather than an answer**,
and validation adds 4.56 ms p50 against a query that takes 7.22 ms on the local sample. Both the
detection numbers and the zero false refusal rate are measured on a corpus written by the same
person who wrote the rules; the honest reading of that is in
[Intentionally out of scope](#intentionally-out-of-scope).

## Architecture

```mermaid
flowchart TB
  Q["Business question in English"] --> CL

  subgraph GUARD["nl2sql-guard"]
    CL{"clarify<br/>ambiguous term, rival metrics,<br/>unanchored window"}
    GEN["generator interface<br/>stub, fixture or http"]
    AN["analysis.py<br/>sqlglot AST to scopes, sources,<br/>join edges, aggregates"]
    CH["six check families"]
    RP{"repair<br/>does the contract<br/>determine the fix?"}
  end

  CL -->|"needs a decision<br/>15.9% of questions"| ASK["Clarifying question<br/>exit code 4"]
  CL -->|answerable| GEN
  GEN --> AN
  AN -->|"parse failure<br/>SYN001"| REF
  AN --> CH

  subgraph CHECKS["each check is a pure function of the AST and the contract"]
    C1["grounding<br/>SCH001 SCH002"]
    C2["policy<br/>POL001..POL005"]
    C3["fanout and grain<br/>GRN001..GRN003"]
    C4["metric contract<br/>MET001 MET002"]
    C5["cost and blast radius<br/>CST001..CST004"]
    C6["determinism smells<br/>COR001..COR005"]
  end

  CH --> C1 & C2 & C3 & C4 & C5 & C6
  C1 & C2 & C3 & C4 & C5 & C6 --> V{"verdict<br/>allow, review or block"}

  V -->|allow| RUN
  V -->|"block or review"| RP
  RP -->|yes| DIFF["Repaired SQL + unified diff<br/>never silent"]
  RP -->|"no, and it says why"| REF["Refusal with a reason code<br/>exit code 1"]
  DIFF --> RUN["DuckDB, read only"]

  CON[("contracts/semantic_layer.yml<br/>grain, join cardinality,<br/>certified metrics, glossary,<br/>sensitivity labels")] -.-> AN & CH & CL
  POL[("contracts/policy.yml<br/>roles, denials, forbidden<br/>statements, injection markers")] -.-> C2
  RUN --> EMP["empirical.py<br/>confirms a proved fan-out<br/>against the data"]
```

Failures are handled at three boundaries. A statement that does not parse never reaches a check
and is blocked as `SYN001`. A finding at or above the configured block severity stops the query
before the warehouse sees it. A repair that the contract does not determine is declined with a
stated reason rather than applied, so an unrepairable query is refused rather than mangled.

## Tech stack

| Technology | Role here | Why chosen for this problem |
|---|---|---|
| sqlglot | Parses every generation into an AST and transpiles to the dialect targets | The validation has to see structure, not text. Read-only enforcement on a regex is defeated by a comment; on the parse tree, a second statement and a comment carrying an instruction are different node types. sqlglot also parses the dialects a warehouse team actually writes and round-trips them, which is what makes the Snowflake and Azure SQL assertions possible without either account. |
| DuckDB | The local warehouse: a 40k order star schema seeded from a committed generator | The claim "this join multiplies your revenue by 3.02" needs a number, and the number needs an engine. DuckDB runs the whole star schema in-process from one file with no server, so the proof ships inside the test suite instead of needing infrastructure. |
| Python 3.11 | Everything | The AST work, the contract loader and the evaluation harness are all data structure manipulation, and the dataclass and pattern matching support in 3.11 keeps the scope model readable. |
| PyYAML | Loads the semantic contract and the access policy | The contract is reviewed like code by people who are not Python programmers. YAML is what dbt and Looker put semantic models in, so an analytics engineer can read this file on day one. |
| numpy | The Platt scaling fit and the calibration metrics | Twelve lines of gradient descent on log loss with a fixed starting point and step count, so the fitted calibrator is reproducible. No extra dependency beyond what the warehouse work already needs. |
| jinja2 | Renders the self-contained HTML validation report | The report has to be one file a reviewer can open with no server, and the per-check panel and the repair diff are structure the template expresses directly. |
| rich | The CLI tables and the verdict output | The verdict is a table of six checks with a status each, and a refusal has to be readable in a terminal by the person it refused. |
| matplotlib | The evaluation and benchmark charts | The charts are generated from the committed result JSON by a script in the repository, so every bar traces to a measurement rather than to a drawing. |
| playwright | Renders the HTML report headless for the screenshot | The screenshot in this README is the actual report, rendered by chromium at 1440 wide, not a mock. |
| pytest, ruff | 164 tests at 89% coverage, and the lint gate | Every rule needs both a test that it fires and a test that it stays quiet, which is most of the suite. |
| Snowflake, Azure SQL, Postgres | Dialect targets only | Transpiled with sqlglot and re-parsed in the target dialect in the test suite. Never a runtime dependency: nothing in this repository needs a cloud account. |

## Quickstart

Prerequisites: Python 3.11 or newer, git, and about 200 MB of disk. No database server, no cloud
account, no model API key.

```bash
git clone https://github.com/sandeepponugoti/nl2sql-guardrail.git
cd nl2sql-guardrail

python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Build the local DuckDB star schema (40k orders, deterministic seed).
nl2sql-guard seed

# Ask a question. Shows the generated SQL, the verdict per check, any repair
# with its diff, and the result.
nl2sql-guard ask "What was net revenue by customer segment in 2024?" --metric net_revenue

# Ask an ambiguous one. Comes back with a question, not a guess. Exit code 4.
nl2sql-guard ask "What was revenue last quarter?"

# Replay a recorded generation that joins at the wrong grain. Exit code 1 or a
# repair with a diff.
nl2sql-guard ask "Compare net revenue in 2023 against 2024." \
  --metric net_revenue --generator fixture

# Look up any reason code.
nl2sql-guard explain GRN001

# Reproduce every number in this README.
nl2sql-guard evaluate            # writes benchmark/results/evaluation.json
python benchmark/run_benchmark.py  # writes benchmark/results/results.json
pytest --cov=src/nl2sql_guard --cov-report=term
```

`make help` lists everything. `make all` runs setup, seed, corpus, test, lint, eval, bench,
report and screenshots in order. Docker is also supported:
`docker compose run --rm guard ask "What was net revenue by customer segment in 2024?" --metric net_revenue`.

## Screenshots

![The HTML validation report](docs/screenshots/guardrail_report.png)

*The jinja2 report rendered headless by playwright chromium at 1440x900. Two recorded
generations. The first is the question "Compare net revenue in 2023 against 2024", the SQL that
was generated for it, the per-check verdict panel showing fanout failing and the other five
passing, the fan-out finding naming which join multiplied which table, the empirical
confirmation measured against the seeded warehouse (40,000 order rows became 120,719 once
fct_order_items was joined, a factor of 3.02), the diff of the repair that replaced the join
with an EXISTS semi-join, and the executed values: the generated query returns 12,460,554 where
the certified reference returns 4,125,325, an error of +202.1%, and the repaired query matches
the reference exactly. Regenerate with `make screenshots`.*

![Evaluation results](docs/screenshots/evaluation_results.png)

*Every number from `nl2sql-guard evaluate`, all executed against the seeded warehouse. Left:
where each of the 88 questions stopped, for both offline providers. Middle: of the 30 recorded
generations that returned a wrong answer, 30 were caught before execution and 7 were repaired
into correctness. Right: the cost, in counts so a zero reads as a zero. Source:
`benchmark/results/evaluation.json`.*

![Terminal session and test run](docs/screenshots/terminal_session.png)

*A real session captured to `docs/terminal_session.txt` and rendered to PNG. A clarifying
question instead of a guess, a fan-out caught and repaired with its diff and its empirical
confirmation, `explain GRN001`, and the test suite: 164 passed.*

## Performance under load

`benchmark/run_benchmark.py` times every check separately against three contracts: the shipped
ten table retail model and two synthetic ones grown to 40 and 160 tables by cloning the fact and
dimension shapes under new names. The workload is four statements repeated 60 times per scale
and never touches the synthetic tables, so any change is the cost of the larger contract rather
than a different query. Container: 2 vCPU, Linux 6.18, Python 3.11.15. The container was shared
with other builds and variance was not controlled for, so read the ratios between scales as the
result and the absolute milliseconds as an order of magnitude.

| Scale | Tables | Columns | Whole statement p50 | p95 | p99 | Grounding p50 on a clean statement | Grounding p50 on the statement that invents a column |
|---|---|---|---|---|---|---|---|
| Shipped contract | 10 | 74 | 4.56 ms | 11.79 ms | 18.86 ms | 0.0103 ms | 1.03 ms |
| Grown | 40 | 314 | 5.48 ms | 11.13 ms | 13.28 ms | 0.0098 ms | 2.62 ms |
| Grown | 160 | 1,274 | 10.20 ms | 13.87 ms | 16.84 ms | 0.0114 ms | 8.97 ms |

Overhead: validation p50 4.56 ms against an execution p50 of 7.22 ms on the local 40k order
sample, or **63.1% of query time**. Two reasons not to carry that percentage anywhere. It is an
upper bound by construction, because the contract describes a 48.2 million row production table
and the denominator in production is orders of magnitude larger while the numerator does not
move. It is also the noisiest number here: the denominator is DuckDB on a container shared with other
builds, and two re-runs during the self-audit measured 42.5% and 42.1% for the same code, both
because the execution p50 moved rather than the validation p50. The number worth carrying is the numerator: 4.56 ms
per query.

![Benchmark](docs/screenshots/benchmark_latency.png)

Where it degrades: schema grounding is free when every name resolves and costs 8.97 ms p50 at
160 tables when one does not, because the did-you-mean suggestion ranks every column in the
warehouse by edit distance. Reusing one `SequenceMatcher` and rejecting candidates on difflib's
cheap upper bounds already took the p95 of that path from 26.02 ms to 9.57 ms; past a few
hundred tables the next step is an inverted token index rather than a linear scan.

Raw output: [`benchmark/results/README.md`](benchmark/results/README.md) and
[`benchmark/results/results.json`](benchmark/results/results.json).

### What the guardrail measured

From `benchmark/results/evaluation.json`, regenerated by `nl2sql-guard evaluate`.

| Measure | Recorded generations (`fixture`) | Template writer (`stub`) |
|---|---|---|
| Questions | 88 | 88 |
| Returned as a clarifying question | 14 (15.9%) | 14 (15.9%) |
| Attempted | 74 | 74 |
| Generator execution accuracy | 59.5% | 14.9% |
| Wrong generations | 30 | 63 |
| Caught before execution | 30 (100%) | 5 (7.9%) |
| Repaired into correctness | 7 | 0 |
| Missed | 0 | 58 |
| False refusals (right answer, refused anyway) | 0 | 0 |
| Delivered execution accuracy | 63.5% | 14.9% |
| End to end p50 / p95 | 8.2 / 35.2 ms | 4.6 / 10.5 ms |

The template writer's 7.9% catch rate is the honest finding, not an embarrassment. Its wrong
answers are mostly misunderstandings: it answers a different question, correctly, and against
the contract. That is not a contract violation and the guardrail does not claim it. The
guardrail catches queries that break the semantic model, which is what the recorded generations
mostly do.

On the labelled corpus of 189 candidates, decided per candidate rather than per question:

| | Guardrail flagged | Guardrail allowed |
|---|---|---|
| Defective (99) | 99 | 0 |
| Correct (90) | 0 | 90 |

Precision 1.00, recall 1.00, false positive rate 0.00. Detection is 100% on all 19 defect
classes, which is what you would expect from defects introduced by named edits against the rules
that were written for them, and is stated here as an upper bound rather than a result. The
number that took work is the second row.

Clarification path: fires on 15 of 15 committed ambiguous questions, all 15 with the expected
reason code, and on 14 of 88 benchmark questions (13 for a glossary term the contract marks
ambiguous, 1 for an unanchored relative window).

## Architecture Decision Records

- [ADR 0001: Validate deterministically against a semantic contract, not with a second model](docs/adr/0001-deterministic-ast-validation-over-an-llm-reviewer.md).
  A stochastic reviewer cannot be a gate: its refusals cannot be reproduced, regression-tested or
  appealed, and it adds a second thing that can hallucinate.
- [ADR 0002: Ship a templated retrieval generator behind a provider interface, not a model](docs/adr/0002-templated-retrieval-over-shipping-a-model.md).
  The boring choice. It keeps the quickstart working from a fresh clone with no keys, keeps every
  published number reproducible, and makes swapping in a real model a class with one method.

## Intentionally out of scope

- **A text-to-SQL model.** The template writer answers 14.9% of the benchmark and that number is
  in the README on purpose. Trigger to change: never. The generator is somebody else's problem
  and the interface already accepts theirs.
- **Detecting a query that answers a different question.** Every check is against the semantic
  contract, so a generation that misunderstands the question and produces contract-valid SQL
  passes. Trigger: a measured intent-mismatch rate above roughly 10% on live traffic, at which
  point the answer is result-shape assertions from the question, not more rules.
- **Learning rules from production traffic.** Every rule is written by hand and reviewed.
  Trigger: more than a handful of new failure classes per quarter that no existing rule covers.
- **A contract inferred from `information_schema`.** The contract carries grain, join cardinality
  and certified metric definitions, none of which live in the catalog. Trigger: a CI job that
  diffs the file against the live catalog is the right first step and is not built here.
- **Row-level entitlement evaluation.** Policy is enforced at table and column granularity. Row
  access policies need the warehouse to evaluate them. Trigger: the first request for a role
  whose restriction is a predicate rather than a column list.

## Security and compliance

- No secrets are read, stored or needed. There is no model API key, no cloud credential and no
  connection string anywhere in the repository, and the CI workflow declares no secrets at all.
  The only environment variable that would ever hold one, `NL2SQL_GUARD_LLM_ENDPOINT`, is read
  exclusively by the `http` placeholder, which raises rather than proceeding.
- **What is never logged.** Generated SQL is never written to a log line. The structured logger
  emits a 12 character sha256 prefix of the statement instead, because generated SQL carries
  values a user typed into a question box. Findings are logged by rule code and count, not by
  message. See `src/nl2sql_guard/logging_setup.py` and the test that asserts it.
- **Least privilege at three levels.** The DuckDB connection is opened read-only. Any statement
  that is not a read is blocked as `POL001` before it reaches that connection. Column and table
  denials come from `contracts/policy.yml` per role, and the loader cross-validates every denial
  against the contract so a typo in a denied column name fails at load rather than silently
  granting access.
- **Personal data is labelled, not guessed.** Every column carries a sensitivity label of public,
  pii or restricted. A restricted column is refused rather than dropped, because silently
  dropping a column returns a number the user cannot reconcile. `POL005` additionally refuses an
  aggregate whose grouping keys or equality filters contain the declared grain of a table
  carrying personal data, because an average over a group of one is that person's value.
- **Prompt injection is treated as a property of the whole generation.** A comment or literal
  carrying instruction wording is refused rather than stripped, because the rest of the query was
  written under the influence of the same text.
- The container runs as a non-root user and the image contains no data: the warehouse is built at
  run time from the committed seed.

## Failure modes

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| Generated text is not valid SQL | sqlglot raises during parse | Blocked as `SYN001`, nothing downstream is claimed, the parser error is returned verbatim | Regenerate. If it repeats, check the dialect the generator was told to write |
| The contract and the warehouse have drifted, so a real column reads as invented | `SCH002` fires on a column the contract does not declare | Refused with the nearest real names offered | Update `contracts/semantic_layer.yml`. The loader cross-validates it against the policy at load, so a typo fails loudly |
| A defect class has no deterministic repair | `repair()` finds no strategy for the finding's class | Declines with a stated reason and returns the original statement unchanged, never a partial rewrite | The finding and its reason code are still returned; `nl2sql-guard explain <code>` says what to do |
| The local warehouse is missing or unreadable | `Warehouse` raises `FileNotFoundError` on construction | Static validation still runs and returns a full verdict; the empirical fan-out confirmation degrades to "not measured" rather than erroring | `nl2sql-guard seed` |
| The calibration file is missing or corrupt | `load_calibrator` falls back to the documented default coefficients | Confidence is still produced and labelled `source: default` in the JSON verdict | `nl2sql-guard calibrate` refits from the corpus |
| A role in the policy names a column the contract does not have | Cross-validated in `load_catalog` | The whole contract fails to load with the offending name, exit code 3, rather than silently granting access to a column nobody denied | Fix the policy file. CI runs `nl2sql-guard catalog` on every push for this reason |
| The corpus and its authoring script disagree | CI regenerates `corpus/corpus.jsonl` and runs `git diff --exit-code` | The build fails, so a hand-edited corpus cannot quietly change a published number | Re-run `python corpus/build_corpus.py` and commit |

## Hardest problem solved

The rules passed everything. Ninety-nine labelled defective generations detected, zero false
positives on the correct ones, every defect class at 100%. That is the shape of a corpus written
by the same person who wrote the rules, and it says almost nothing about whether the thing is
safe to switch on. The number that decides adoption is the opposite one: how often does the
guardrail refuse work an analyst did correctly. So I wrote sixteen queries that are all correct
and all walk into a rule on purpose, and committed them as `corpus/corpus_hard_negatives.py`: a
CTE pre-aggregated to one row per order and joined back, an anti-join written as LEFT JOIN plus
IS NULL, MIN and MAX across a genuine fan-out, a date spine with the metric's filters in the ON
clause, a CASE pivot, a correlated scalar subquery, a UNION ALL.

Five of the sixteen were refused, and all five were the guardrail's fault. The worst was the
pre-aggregated CTE, because that shape is the fix the repairer itself emits: the join model
decided cardinality by asking only whether the right side was unique on the join key, called
`lines JOIN fct_orders ON order_id` a many-to-one, and concluded that summing a column of the
one side across it double counts. Both sides were unique on `order_id`, so one row met one row
and nothing was repeated. Cardinality is now `one_to_one` when both sides are unique on the key.
The UNION ALL was blunter: a set operation was reported as a write on a read-only path, because
the statement kind came straight off the node class name and `Union` is not `Select`. The date
spine was the subtle one. An outer join's ON clause does not filter the result, which is why it
had been excluded from metric conformance, but a conjunct that reads only the nullable side does
remove those rows from the match, so they contribute nothing to an aggregate over that side.
That exception is narrow by construction, needs every column in the conjunct to belong to the
outer-joined alias, and deliberately does not extend to `COUNT(*)`, which still counts the
preserved row.

All five are fixed in [`e3ee335`](https://github.com/sandeepponugoti/nl2sql-guardrail/commit/e3ee335)
with a regression test each, and the false refusal rate is now 0 of 90. The number is a
regression guard, not an estimate of the production rate, and it is worth stating why: the suite
that produced it was written by the same person as the rules, and the fixes were made against
it. What it does guarantee is that these five shapes cannot come back. A second one worth
recording is smaller and the same species: a test asserting that expected calibration error
ranks a confident correct scorer above a useless one failed, because a constant predictor at the
base rate has an ECE of exactly zero. The evaluation report was publishing an ECE improvement as
a headline. It now reports sharpness beside it, and the limit is written into the metric's own
docstring so the next reader hits it before publishing a number
([`53e7e92`](https://github.com/sandeepponugoti/nl2sql-guardrail/commit/53e7e92)).

## Future work

- **Measure the false refusal rate against a generator nobody tuned the rules for.** The current
  0 of 90 is a regression guard. The real number needs generations from a system that was not
  in the room when the rules were written. This is the first metric to watch after deploying:
  refusals per hundred queries that the asker then re-ran unchanged and got a usable answer from.
- **An inverted token index for the did-you-mean search.** Grounding costs 8.97 ms p50 at 160
  tables on a failed lookup and the growth is linear in columns. A token index makes it
  proportional to the number of candidates that share a token instead.
- **Row-level policy evaluation.** Column and table denials are decidable statically. Predicate
  based row access is not, and the honest version needs the warehouse to evaluate the policy for
  the requesting role before the guardrail can say anything about what the query returns.
- **A contract drift job.** A scheduled comparison of `contracts/semantic_layer.yml` against the
  live `information_schema`, failing on a column that exists in one and not the other. Contract
  drift currently surfaces as a false refusal, which is the most expensive way to find out.
- **Per-team block thresholds.** `block_severity` and `review_below` are global. A finance team
  reconciling a number and an ops team eyeballing a trend want different thresholds, and the
  configuration already supports it per process but not per role.

## Tests and coverage

```
164 passed
TOTAL  3529 statements  380 missed  89% coverage
```

Reproduce with `pytest --cov=src/nl2sql_guard --cov-report=term`. The suite includes a happy
path per rule family, a quiet path per rule family (the false refusal shapes), the contract
loader's failure paths, an unrepairable query that must be refused rather than mangled, and a
test that every statement in the corpus transpiles to Snowflake, Azure SQL and Postgres and
re-parses in the target dialect.

## License

MIT. Copyright (c) 2025 Sandeep Ponugoti.
