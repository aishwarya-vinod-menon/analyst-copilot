# Eval results (FinanceBench, in-corpus subset)

| Date | Run | n | Correct | Refused | Doc hit@k | Evidence hit@k | p50 / p95 s | $/question | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-11 | vector, k=8, claude-haiku-5-5 | 78 | 6.4% | 79.5% | 48.7% | 15.4% | 2.2 / 4.2 | 0.00070 | baseline |
| 2026-12-11 | vector, k=8, claude-haiku-5-5 | 78 | 11.5% | 82.1% | 48.7% | 15.4% | 2.1 / 5.1 | 0.00072 | baseline v2 (eval fixed) |
| 2026-12-12 | vector + route, k=8, claude-haiku-5-5 | 78 | 46.2% | 38.5% | 89.7% | 38.5% | 2.4 / 6.3 | 0.00079 | step 1: company + period filters |
| 2026-12-13 | hybrid + route, k=8, claude-haiku-5-5 | 78 | 43.6% | 44.9% | 91.0% | 39.7% | 2.8 / 5.3 | 0.00095 | step 2: hybrid (vector + OR keyword) |
| 2026-12-13 | vector + route, k=8, claude-haiku-5-5 | 78 | 47.4% | 37.2% | 89.7% | 38.5% | 2.7 / 6.6 | 0.00079 | step 1 repeat (noise check) |
| 2026-12-19 | vector + route, k=8, claude-haiku-5-5 | 78 | 47.4% | 38.5% | 89.7% | 38.5% | 2.6 / 5.9 | 0.00079 | step 1 repeat (noise check) |
| 2026-12-19 | vector + route + rerank(ms-marco-MiniLM-L-6-v2, pool 50), k=8, claude-haiku-5-5 | 78 | 41.0% | 44.9% | 93.6% | 38.5% | 4.3 / 8.5 | 0.00082 | step 3: rerank top 50 (MiniLM) |
| 2026-12-20 | vector + route + rerank(bge-reranker-base, pool 50), k=8, claude-haiku-5-5 | 78 | 42.3% | 43.6% | 93.6% | 42.3% | 15.9 / 42.2 | 0.00083 | step 3b: rerank top 50 (bge-reranker-base) |
| 2026-12-20 | vector + route, k=8, claude-haiku-5-5 | 78 | 44.9% | 37.2% | 89.7% | 38.5% | 2.7 / 6.8 | 0.00080 | step 1 + JnJ fiscal-year fix |
| 2026-12-20 | agent (search + facts + calc), k=8, claude-haiku-5-5 | 78 | 80.8% | 1.3% | 65.4% | 39.7% | 5.7 / 14.3 | 0.00236 | phase 3: agent (search + facts + calc) |
| 2026-12-20 | agent (search + facts + calc), k=8, claude-haiku-5-5 | 78 | 80.8% | 1.3% | 60.3% | 43.6% | 5.8 / 13.6 | 0.00252 | phase 3: agent + restatement, zero-check, verdict, persistence fixes |
| 2026-12-20 | agent (search + facts + calc), k=8, claude-haiku-5-5 | 78 | 83.3% | 2.6% | 62.8% | 38.5% | 5.1 / 12.0 | 0.00253 | phase 3 final: repeat 2 |
| 2026-12-20 | agent (search + facts + calc), k=8, claude-haiku-5-5 | 78 | 82.1% | 1.3% | 59.0% | 38.5% | 6.0 / 11.8 | 0.00255 | phase 3 final: repeat 3 |
| 2026-12-20 | agent (search + facts + calc + verify), k=8, claude-haiku-5-5 | 78 | 84.6% | 1.3% | 62.8% | 42.3% | 5.4 / 15.8 | 0.00305 | phase 3: + verification (verified 67%, derived 19%, unverified 9%, no numbers 5%) |
| 2026-12-25 | agent (search + facts + calc + verify), k=8, claude-haiku-5-5 | 78 | 79.5% | 2.6% | 61.5% | 41.0% | 5.5 / 13.7 | 0.00271 | phase 3: + verification (checker fixes) (verified 74%, derived 24%, unverified 0%, no numbers 3%) |
