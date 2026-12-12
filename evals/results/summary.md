# Eval results (FinanceBench, in-corpus subset)

| Date | Run | n | Correct | Refused | Doc hit@k | Evidence hit@k | p50 / p95 s | $/question | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-11 | vector, k=8, claude-haiku-5-5 | 78 | 6.4% | 79.5% | 48.7% | 15.4% | 2.2 / 4.2 | 0.00070 | baseline |
| 2026-12-11 | vector, k=8, claude-haiku-5-5 | 78 | 11.5% | 82.1% | 48.7% | 15.4% | 2.1 / 5.1 | 0.00072 | baseline v2 (eval fixed) |
| 2026-12-12 | vector + route, k=8, claude-haiku-5-5 | 78 | 46.2% | 38.5% | 89.7% | 38.5% | 2.4 / 6.3 | 0.00079 | step 1: company + period filters |
