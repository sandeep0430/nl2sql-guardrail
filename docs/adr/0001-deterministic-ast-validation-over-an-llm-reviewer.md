# ADR 0001: Validate generated SQL deterministically against a semantic contract, not with a second model

Status: Accepted, 2026-07. Supersedes nothing.

## Context

A natural-language-to-SQL feature has to decide, for every generation, whether the query is safe
to run. The decision is a gate: something either reaches the warehouse or it does not, and a
person is told why. Three properties follow from being a gate rather than a suggestion.

1. It has to be repeatable. The same input has to produce the same verdict today and in six
   months, or nobody can write a regression test for it and nobody can appeal a refusal.
2. It has to be explainable in terms the asker can act on. "This looks risky" is not actionable.
   "fct_order_items repeats every fct_orders row, so your revenue is multiplied by 3.02" is.
3. It has to be cheap enough to run on every query, including the ones that are fine.

The specific failures worth gating on are known and documented: a join at the wrong grain that
inflates an aggregate, a certified metric computed without the filters it is defined with, a
column that does not exist, a scan with no time bound, a restricted column in the projection, a
BETWEEN on a timestamp that loses the last day. Every one of them is decidable from the query
text plus a description of the warehouse.

## Options considered

**A second model reviewing the first model's SQL.** Rejected. A stochastic reviewer cannot be a
gate. Its verdict on the same query changes between calls, so a refusal cannot be reproduced, a
false refusal cannot be regression-tested, and the confusion matrix in this repository could not
be computed at all. It also doubles the per-query cost and the per-query latency, and it adds a
second thing that can hallucinate: a reviewer that invents a column is now inventing a reason to
refuse. The failure mode is worse than the one it is guarding against, because a wrong number a
model produced is at least visible to the analyst, while a wrong refusal a model produced looks
authoritative. If a reviewer model is added later, its place is as a suggester of candidate
rewrites that the deterministic layer then verifies, not as the decision.

**Few-shot prompting and a very good system prompt.** Rejected as a substitute, kept as a
complement. Better prompting reduces how often the model gets it wrong. It does not tell you
whether this particular generation is wrong, which is the question. It also degrades silently:
a schema change, a new metric, or a model version bump changes the failure distribution and
nothing in the system notices. The measurement in this repository is the argument. The recorded
generations return the gold answer 59.5% of the time. Prompting improvements move that number.
They do not tell you which 40.5% to stop.

**Executing the query in a sandbox and comparing it to something.** Rejected as the primary
gate. It cannot answer the question before the query runs, which is the whole point for a scan
that would cost real money, and there is nothing to compare against for a question nobody has
asked before. It is kept as a secondary confirmation: `empirical.py` measures the actual row
multiplication factor of a fan-out the static rules already proved, because a number is easier
to argue with than an assertion about a YAML file.

**Deterministic analysis of the sqlglot AST against a curated semantic contract.** Chosen.

## Decision

Every check is a pure function of the parsed statement and the contract. Nothing in the
validation path is stochastic, nothing in it makes a network call, and every finding carries a
stable reason code that `nl2sql-guard explain` expands.

Concretely this means:

- The contract declares the grain of every table and the cardinality of every legitimate join
  path, so fan-out is a proof rather than a heuristic. A join key pair the contract does not
  declare is reported as undeclared rather than assumed safe.
- Certified metrics carry their expression and their required filters, so metric conformance is
  a comparison against a signed-off definition rather than an opinion.
- Rules are compared on structure, not on text. `SUM(a - b)` and `SUM(a) - SUM(b)` satisfy the
  same certified metric, and a required exclusion is satisfied by any predicate that provably
  excludes the value, including an allow-list.
- Read-only enforcement is decided on the parsed statement type, never on a regular expression.
  A comment carrying an instruction, a second statement, and a UNION that is genuinely a read
  are three different things, and only the AST can tell them apart.

## Consequences

Positive:

- The confusion matrix in this repository exists. 99 labelled defective generations, 90 labelled
  correct ones, and a verdict for each that does not move between runs.
- A false refusal is a bug with a reproduction. Sixteen deliberately awkward but correct queries
  were written to find them; five were refused on the first run, and each one turned into a
  named defect in the rules with a regression test.
- Validation costs 4.56 ms p50 on the shipped ten table contract, which is a rounding error next
  to the query it protects.
- The whole thing runs in CI with no secrets, which is also the cheapest proof that it makes no
  model call.

Negative, and worth stating plainly:

- The rules only catch the failure modes they were written for. A generation that answers a
  different question than the one asked, correctly and against the contract, passes every check.
  That is visible in the measurement: the offline template writer's wrong answers are mostly
  misunderstandings rather than contract violations, and the guardrail catches 7.9% of them.
- The contract is a file somebody has to maintain. A column added to the warehouse and not to
  the contract is reported as a hallucinated column, which is a false refusal caused by the
  contract drifting. ADR 0002 covers why the file is still the right call, and the mitigation is
  a CI job that diffs the contract against `information_schema`.
- Adding a rule means writing a rule. There is no path where the system learns a new failure
  mode on its own, which is a cost every time a genuinely new one appears.
