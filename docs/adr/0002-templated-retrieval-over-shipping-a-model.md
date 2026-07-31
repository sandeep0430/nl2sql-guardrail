# ADR 0002: Ship a templated retrieval generator behind a provider interface, not a model

Status: Accepted, 2026-07. This is the boring choice, argued as one.

## Context

The repository needs something to produce candidate SQL, because a validation layer with no
input is a library with no demo. There are three ways to get that input, and the choice
determines whether anyone can run this repository, whether the numbers in the README mean
anything, and how much of the build is spent on the part that is not the contribution.

The contribution here is the safety layer. The generator is the thing it sits in front of.

## Options considered

**Call a hosted model at run time.** Rejected. It puts an API key in the run path, which means
the quickstart does not work from a fresh clone, CI cannot run the evaluation, and the headline
numbers change every time the vendor ships a new model version. It also makes every measurement
unreproducible: a reviewer running `make eval` six months from now would get different numbers
from the ones in the README and would have no way to tell whether the guardrail changed or the
model did. The honesty cost is the real one. A README number that cannot be reproduced is a
claim, not a measurement.

**Fine-tune or vendor a small local text-to-SQL model.** Rejected. It is a large amount of work
and several hundred megabytes of weights for a component this repository is explicitly not
claiming to be good at, and it would still be a stochastic input, which makes the guardrail's
measured false refusal rate move for reasons that have nothing to do with the guardrail. It
would also invite exactly the overclaim this repository is trying to avoid: a text-to-SQL
accuracy number that the project has no business publishing.

**A canned list of hand-written queries.** Rejected as the only input. It measures nothing about
whether the rules generalise past the examples chosen to demonstrate them, and it makes the
demo a puppet show. It survives as one of the two providers, honestly labelled, because a
recorded generation carrying a labelled defect is the only way to measure detection by defect
class without a model.

**A templated retrieval generator plus a provider interface.** Chosen.

## Decision

`Generator` is a protocol with one method: `generate(question, catalog) -> str`. Three
implementations ship and none of them opens a socket.

`stub` is a deterministic template and retrieval writer. It resolves the metric through the
contract's synonym index and business glossary, picks a grouping dimension from the wording,
resolves the join path from the declared paths, applies the certified metric's required filters
and joins whatever table they live on, puts the time bound on whichever joined table carries a
date, and turns an enumerated column value named in the question into a filter. It genuinely
answers questions against the seeded schema and it genuinely fails on window functions, ratios,
self joins and anything needing two metrics at once. Its measured execution accuracy on the
benchmark is 14.9%, which is stated in the README next to the sentence saying this is not a
text-to-SQL model.

`fixture` replays one committed corpus generation per question, deterministically selected, so
the mix of correct and defective generations does not move between runs. This is how the
guardrail is measured against realistic mistakes: the corpus carries the defect classes from
published text-to-SQL error analyses, introduced by named edits that are recorded in
`corpus/build_corpus.py` and reviewable line by line.

`http` is the shape a real integration takes. It reads an endpoint from the environment and
raises a clear error when there is none, which is always, here and in CI.

## Consequences

Positive:

- `git clone && make setup && make seed && make eval` works with no accounts, no keys and no
  network. The CI workflow declares no secrets at all.
- Every number in the README is reproducible by running the command that produced it. Two runs
  of `nl2sql-guard evaluate` on the same commit produce the same numbers.
- The measurement separates the two things that get conflated. The recorded generations measure
  the guardrail against realistic defects. The template writer measures it against a generator
  nobody tuned the rules for, and its low catch rate is the honest finding: a query that answers
  a different question correctly is not a contract violation and the guardrail does not claim it.
- Swapping in a real model is a class with one method. Nothing in the guardrail knows or cares
  where the SQL came from.

Negative, and worth stating plainly:

- The template writer is not a text-to-SQL model and nothing here should be read as saying it
  is. Its accuracy number is low and belongs in the README precisely because it is low.
- Because the corpus defects were authored deliberately, the detection rate measured on them is
  an upper bound on what the same rules would achieve against live model output. It measures
  whether the rules fire on the failure modes they were built for and, just as importantly,
  whether they stay quiet on correct rewrites. It does not measure coverage of failure modes
  nobody has written down.
- What would change with a real model plugged in: the defect mix would shift, probably towards
  more misunderstandings and fewer clean contract violations, so the catch rate would fall
  towards the template writer's number and the clarification path would carry more of the load.
  The first thing to measure after plugging one in is the false refusal rate on queries the
  model got right, because that is the number that decides whether anyone leaves the guardrail
  switched on.
