# Guardrail latency by check and schema size

Raw output of `python benchmark/run_benchmark.py`. Every number here was measured on
the machine and date recorded below, not estimated.

- generated: 2026-07-31T00:49:33Z
- python 3.11.15 on Linux-6.18.5-x86_64-with-glibc2.39
- 2 vCPU, 60 repeats per scale, 4 statements per repeat
- The benchmark container is shared with other builds and variance was not controlled for. Treat the absolute milliseconds as an order of magnitude and the ratios between scales as the result.

## Validation latency per check, p50 milliseconds

| check | 10 tables (shipped contract) | 40 tables | 160 tables |
|---|---|---|---|
| grounding | 0.019 | 0.019 | 0.021 |
| policy | 0.164 | 0.156 | 0.180 |
| fanout | 0.017 | 0.016 | 0.019 |
| metric | 1.034 | 0.991 | 1.064 |
| cost | 0.491 | 0.474 | 0.466 |
| correctness | 0.191 | 0.182 | 0.188 |
| parse_and_model | 2.519 | 2.411 | 2.424 |
| total_validation | 4.560 | 5.479 | 10.197 |

## Where the schema size actually lands

Total validation per statement, p50 milliseconds. Only the statement that fails schema
grounding pays for the did-you-mean search, and that search is the part that scales.

| statement | 10 tables (shipped contract) | 40 tables | 160 tables |
|---|---|---|---|
| clean_two_table | 3.975 | 3.808 | 3.896 |
| cte_five_table | 10.900 | 10.590 | 11.077 |
| fanout_three_table | 4.571 | 4.428 | 4.489 |
| hallucinated_column | 4.232 | 5.805 | 12.369 |

Grounding check only, p50 milliseconds:

| statement | 10 tables (shipped contract) | 40 tables | 160 tables |
|---|---|---|---|
| clean_two_table | 0.010 | 0.010 | 0.011 |
| cte_five_table | 0.022 | 0.021 | 0.024 |
| fanout_three_table | 0.010 | 0.009 | 0.011 |
| hallucinated_column | 1.027 | 2.624 | 8.972 |

## Whole statement validation, all percentiles

| scale | tables | joins | columns | p50 ms | p95 ms | p99 ms | max ms |
|---|---|---|---|---|---|---|---|
| 10 tables (shipped contract) | 10 | 10 | 74 | 4.560 | 11.789 | 18.855 | 23.774 |
| 40 tables | 40 | 40 | 314 | 5.479 | 11.134 | 13.278 | 31.190 |
| 160 tables | 160 | 160 | 1274 | 10.197 | 13.873 | 16.839 | 32.783 |

## Overhead against query execution

- validation p50: 4.560 ms
- execution p50 on the local sample: 7.224 ms
- overhead: 63.12% of query time
- Execution is against the local 40k order sample. The contract describes a 48.2 million row production table, so the denominator in production is far larger and this percentage is an upper bound.

| statement | execution p50 ms | execution p95 ms |
|---|---|---|
| clean_two_table | 3.847 | 4.016 |
| cte_five_table | 12.621 | 15.637 |
| fanout_three_table | 7.224 | 7.465 |

## History

The first run of this script, before the suggestion search was optimised, measured
schema grounding at p95 26.0233 ms on the 160 table contract against 9.5711 ms after.
Both numbers came from this script; the change and the reason are in commit 6061e32.

