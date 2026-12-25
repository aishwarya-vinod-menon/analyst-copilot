# Build notes

A running log of decisions, problems and observations while building Analyst Copilot.
Newest entries go at the top of each section. Each entry: what happened, why, what I did.

## Eval results

### 2026-12-25 — Answer verification: no unsupported numbers left, accuracy unchanged
New `app/verify.py` runs after every agent answer: it extracts each number (skipping citations,
years, dates, fiscal periods, small counts) and matches it against tool outputs, allowing rounding
and unit changes ($66.6 billion = 66,608 million). A number that is a correct one-step calculation
from facts or calculator results is accepted as "derived". Anything else is "unsupported": the agent
is told which numbers and gets up to 4 rounds to back them with tools or remove them.
- First run (2026-12-20): correct 84.6%; verified 67%, derived 19%, unverified 9%; 15 fix rounds;
  $0.00305/question. Two checker bugs: "November 2021" parsed as a date "November 20" plus a number
  "21" (most false alarms); fix-round answers sometimes described the check ("I found no '25'...").
- After fixes (2026-12-25): correct 79.5%; verified 74%, derived 24%, **unverified 0%**; 7 fix
  rounds (6 of them judged correct); $0.00271/question (+8% vs no verification); p50 5.5s.
- Accuracy: the two verification runs average 82.1% (84.6%, 79.5%), the same as the three runs
  without it. The 4 questions lost in the second run, all right in every earlier run, had no fix
  round: ordinary run-to-run variance (e.g. Boeing gross margin computed right, but the agent
  judged one year of improvement "not a profile").
- Finding: verification status barely predicts correctness (first run: 9 of 12 wrong answers had
  every number verified). Remaining errors are interpretation and definitions, not invented numbers.
- Limit: it checks numbers, not reasoning; a wrong claim with no number in it passes.

### 2026-12-20 — Phase 3 final: three repeat runs, average 82.1%
Final agent (with the fixes batch), three runs: 80.8%, 83.3%, 82.1% → average 82.1% (64/78),
range 80.8–83.3%. Incorrect 14.1–17.9%, refused 1.3–2.6%; latency p50 5.1–6.0s, p95 11.8–13.6s;
~$0.0025/question, ~$0.21 per full run including judging.
- This is the number for the README and resume: "11.5% → 82% on FinanceBench (avg of 3 runs)".
- Run-to-run spread is 2 questions, so differences under ~3 points between single runs are noise.

### 2026-12-20 — Phase 3 fixes batch: still 80.8%, different questions; tuning stopped
Eval (`--agent`, with as_reported_in, zero-value warning, verdict-first and persistence rules):
correct 80.8%, incorrect 17.9%, refused 1.3%; latency p50/p95 5.8s / 13.6s; $0.00252/question.
- Fixed (+3): Pfizer PP&E (restatement: $13,900M original vs $13,745M as reported in the FY2021
  10-K, matching gold), Boeing customers (found "US government 40%"), Verizon quick ratio (clear "no").
- 3M quick ratio: verdict now matches ("No"), still marked wrong for using a stricter formula
  (0.85 with cash + securities + receivables vs gold 0.96 with current assets minus inventory).
- Broke (-3):
  - AMD customer concentration: run-to-run variance; searches returned a version of the major
    customers table with the percentages missing. Possible parser issue to check later.
  - PepsiCo FY2021 capex: judge error. Agent said $4.625B (XBRL and the cash flow line agree);
    gold says $4.60; the judge cited a "$4,598M" figure that appears nowhere in the gold.
  - 3M dividends: side effect of the verdict-first rule. The undated question was written as of
    mid-2023; the agent saw the 2024 post-Solventum dividend cut and led with "Not consistently".
- PepsiCo restructuring still "0": the fact tool wasn't called, so the warning never fired. On a
  closer look the agent may be right (no restructuring line on the income statement; the $411M is
  from the cash flow statement). Moved to "gold disputed".
- Lessons: a prompt rule that fixes one question can tip another. The agent varies more between
  runs than the fixed pipeline (~±3 questions vs ±1) because it can take a different tool path
  each time, so single-run differences of a few points are not evidence.
- Decision: keep the fixes (principled, and each fixed what it targeted). Stop tuning against
  FinanceBench; next are answer verification and Phase 4. Repeat runs for a mean go in the README.

### 2026-12-20 — Phase 3 step 2: tool-using agent — 80.8% correct (from 44.9%)
Claude now works in a loop (up to 8 rounds) with four tools: `search_filings` (vector search with
router filters), `get_financial_fact` (XBRL facts), `find_xbrl_concepts`, and `calculate`
(AST-based, arithmetic only; blocks code like `__import__`). Answers cite passages [S#] and facts [F#].

Eval (`--agent`, Haiku): correct 80.8%, incorrect 17.9%, refused 1.3%; doc hit 65.4%, evidence hit
39.7%; latency p50/p95 5.7s / 14.3s; $0.00236/question (~3x step 1). Baseline: step 1 + JnJ fix, 44.9%.
- All of the gain came from refusals becoming correct answers (37.2% → 1.3%); incorrect stayed at
  14 questions. The old pipeline was right when it answered but often couldn't find the numbers.
- Doc/evidence hit fell because the agent answers many numeric questions from XBRL facts without
  retrieving the gold passage. Once there are several tools, judge on correctness, cost, latency.
- Judge leniency check: 8 random "correct" answers all genuinely correct. The judge leans strict.
- Smoke test (Boeing gross margin): 6 facts, cross-checked, 4.84% → 5.26%, matches gold. But it
  computed two growth rates in its head despite the prompt: instructions are not enforcement.

Review of the 15 misses:
- Agent errors (6): PepsiCo restructuring (found $411M in text, answered 0 because an XBRL tag was 0);
  Pfizer PP&E (used FY2020 as originally reported, $13,900M; gold uses the restated $13,745M);
  Boeing customers (missed "US government = 40% of revenue" after one search); 3M and Verizon quick
  ratio (Verizon's 0.54 exactly right, but caveats blurred the verdict); Best Buy "performed best"
  read as largest revenue instead of growth.
- Definition or gold disputes (7): Best Buy stores, Boeing tax rate signs, Corning and PayPal
  working capital (gold uses operating items only), CVS capital intensity, Pfizer Upjohn (x2; the
  spin-off completed in 2020, but the gold says it is ongoing in 2023).
- Question lacks context (2): Best Buy cash (no company named; the tools=0 refusal is correct
  behaviour), Pfizer acquisitions ("this 10-K", no year). FinanceBench assumes the document is
  given; we search all 540 filings.
- Takeaway: realistic ceiling ~88%; past ~80% the benchmark's labels become the limit.

Fixes queued (one batch, one eval run):
1. `as_reported_in` on fact lookups: for comparisons, take all years from the latest filing
   (includes restatements). (Pfizer PP&E)
2. Zero-value warning in the fact tool; prompt says filing text beats XBRL when they disagree. (PepsiCo)
3. Prompt: clear verdict first against the conventional benchmark; caveats can't reverse it. (3M, Verizon)
4. Prompt: if a key figure is missing after one search, search again with 10-K-style wording;
   answer the likely reading of ambiguous questions first. (Boeing customers, Best Buy)
Next after that: a verification step (every number in the answer must match a tool result).

### 2026-12-20 — Phase 2 step 3b: bge-reranker-base — not adopted; Phase 2 closed
Eval (vector + router + rerank bge-reranker-base, pool 50): correct 42.3% (vs 46.2–47.4% for step 1),
evidence hit 42.3% (vs 38.5%: +3 questions, a real gain since retrieval is deterministic),
doc hit 93.6%, latency p50/p95 15.9s / 42.2s (vs ~2.6s / 6s), cost unchanged.
- Better passage-finding than MiniLM, but answers still got worse, and latency rose ~6x on CPU.
- Evidence hit up while correctness fell: the evidence metric checks one gold passage, but many
  questions need several numbers from different chunks. The reranker concentrates the top 8 on
  passages similar to the question and can push out the other chunks an answer needs.
- Decision: no reranker. Phase 2 result = the rule-based router (11.5% → ~47% correct).
  Numeric/table questions move to Phase 3 (XBRL facts + calculator) instead of more retrieval tuning.
- Lesson: a better intermediate metric (evidence hit) does not guarantee a better outcome
  (correct answers); always check the end metric, and weigh latency.

### 2026-12-19 — Phase 2 step 3: cross-encoder reranker (MiniLM) — regression, not adopted
Retrieve a wide pool (50 chunks), then a cross-encoder reads the question together with each
candidate and keeps the best 8 for the LLM. Default model `cross-encoder/ms-marco-MiniLM-L-6-v2`
(~90 MB, fast on CPU); `BAAI/bge-reranker-base` available for comparison. Flags: `--rerank`,
`--pool`. Targets the "right filing, wrong passage" gap (doc hit ~90% vs evidence hit ~39%).

Eval (vector + router + rerank MiniLM, pool 50): correct 41.0% vs 46.2% / 47.4% / 47.4% across three
step 1 runs; evidence hit unchanged at 38.5%; doc hit 93.6%; latency p50/p95 4.3s / 8.5s (was ~2.6s / 6s).

Per-question comparison against the three step 1 runs (33 questions always correct, 6 flaky):
- The reranker broke 11 reliably correct questions and fixed 6 never-correct ones: a net loss of
  5 questions, well beyond run-to-run noise. A real regression.
- Evidence hit stayed at 38.5% only because 8 questions gained evidence and 8 lost it.
  - Gained (explanation questions): AMD revenue and operating-margin drivers, Boeing cyclicality,
    Boeing tax-rate comparison, Corning income-statement reasoning.
  - Lost (number/table questions): Adobe free cash flow conversion, Coca-Cola payout ratio,
    Lockheed revenue CAGR, Nike cash flow sources, PepsiCo restructuring costs and legal matters.
- Why: ms-marco-MiniLM was trained on web search passages, so it rewards prose that reads like an
  answer and penalises tables of numbers; it also reads at most 512 tokens per pair, so long tables
  (~600-token chunks plus header) are truncated before the relevant rows.
- Decision: keep step 1 (vector + router) as the best configuration. One more experiment with
  `BAAI/bge-reranker-base`; if it does not clearly beat step 1, stop on reranking and handle numeric
  questions with the Phase 3 XBRL tool instead.
- Lesson: a reranker's training data must match your documents; measure per question, not just totals.

### 2026-12-19 — Noise check: step 1 setup run twice
Run 1: correct 46.2%, incorrect 15.4%. Run 2 (identical setup): correct 47.4%, incorrect 14.1%.
Retrieval metrics identical (retrieval is deterministic); answers vary by about ±1 question between
identical runs because of the model's hidden thinking. So hybrid's −2 to −3 questions is slightly
beyond this rough noise floor, but not enough to call it a regression; the fair statement is that it
did not help. Lesson: know the noise floor before claiming a win.

### 2026-12-13 — Phase 2 step 2: OR-style keyword search + hybrid (no measurable gain)
`websearch_to_tsquery` requires every term; now terms are OR-ed and ranked by `ts_rank_cd`.
Local test: "Microsoft's total revenue in fiscal 2025" found 2 chunks with AND, 5 with OR. The income
statement now matches but ranks 41 of 50: keyword ranking rewards prose that repeats the terms close
together over a table where "Total revenue" appears once. OR improves recall into the candidate
pool; ranking needs the reranker (step 3).
Eval (hybrid + router vs vector + router): correct 46.2% → 43.6% (−2 questions), refused 38.5% →
44.9%, doc hit 89.7% → 91.0%, evidence hit 38.5% → 39.7% (+1 question), cost/question +20%.
Within noise: on 78 questions one question = 1.3 points. Conclusion: hybrid does not help the top 8
on its own; its possible value is as a wider candidate pool for the reranker. Kept as an option,
not the default.

### 2026-12-12 — Phase 2 step 1: rule-based router
Router (rule-based company + period filter): correct 11.5% → 46.2%, doc hit 48.7% → 89.7%. Incorrect rose 6.4% → 15.4%: more attempts with partial evidence.

### 2026-12-12 — Review of the 12 incorrect answers after the router
- **Right filing, wrong passage (5):** 3M operating-margin drivers, AMD revenue drivers, Boeing gross
  margin, PepsiCo capex, CVS legal matters. Main financial statements (income statement, cash flow
  statement) keep losing to MD&A prose and segment tables. Fix: hybrid/keyword search + reranker;
  XBRL tool in Phase 3.
- **Model too cautious (2):** AmEx gross margin (should say gross margin doesn't apply to a card
  issuer), Pfizer Upjohn spin-off (had the evidence, hedged). Cause: the prompt's "no outside
  knowledge" rule also blocks basic financial judgment. Test separately: allow general financial
  knowledge for interpretation, numbers still from sources only.
- **Questionable benchmark labels (4):** Best Buy store count (all stores vs domestic), Boeing tax
  rate (opposite sign convention), Corning working capital (unstated narrow definition), Pfizer
  Upjohn remaining cost ("77.78" doesn't follow from the filing). ~5% of the eval set; track them
  separately rather than tuning to match.
- **Partially right, judged wrong (1):** Boeing customers, missed the "US government = 40% of
  revenue" figure. Strict but consistent rubric; leave it.

## Observed retrieval failures (to measure in evals and fix)

### 2026-12-11 — Hybrid search: "Walmart e-commerce sales growth" (no ticker filter)

Results #1, #3, #5 were correct: Walmart 10-Q MD&A passages on eCommerce contribution to comparable
sales (~5.2%, ~2.6%, ~4.0% in different quarters). Three problems:

1. **Wrong company in results.** PepsiCo 10-K "Item 1. Business" chunks ranked #2 and #4. The keyword
   half of hybrid search matched words like retailers / Walmart / e-commerce in PepsiCo's text. The
   question names Walmart, but the system treats "Walmart" as an ordinary keyword, not as a filter.
   - Fix (Phase 3): a router step that extracts the company from the question (Walmart -> WMT) and
     applies it as a metadata filter. Manual workaround today: `--ticker WMT`.
2. **Duplicate boilerplate.** The same PepsiCo paragraph appeared twice (FY2022 and FY2025 10-K).
   Companies repeat boilerplate across years, and identical chunks crowd out other results.
   - Fix (Phase 2): de-duplicate near-identical results; prefer the most recent filing when the
     question gives no year.
3. **All scores were 0.016.** Not a bug: RRF (reciprocal rank fusion) scores by rank position,
   not similarity, so hybrid scores are small and nearly equal. Only the order matters. Vector-mode
   scores (e.g. 0.81) are cosine similarities and mean something different.

### 2026-12-08 — Vector search: "How much did Microsoft spend on research and development?"

All top 5 results were about R&D (good), but:
- **The actual total never appeared.** The R&D figure lives in the income statement table, yet five
  prose paragraphs outranked it. Semantic search favours text that sounds like the question over
  tables of numbers.
- **Periods were mixed.** No year in the question, so quarterly increases ($545M, $717M, $587M) and
  the annual one ($3.1B) came back together; the most useful result (annual 10-K) was #4.
- Fixes: hybrid search + reranking (Phase 2); an XBRL tool for exact figures (Phase 3).

## Problems hit and fixed

### 2026-12-11 — Embedding speed
Loading 127k chunks ran at ~1 chunk/s on a laptop CPU (most of a day). Fine for a one-off load
because chunks are embedded once and new quarterly filings are small. At scale, re-embedding should
run on a GPU or a batch embedding API.

### 2026-12-08 — JPMorgan (and NFLX, VZ, WMT) missing filings
JPM showed only 4 filings instead of 20. SEC's submissions JSON lists only the ~1,000 most recent
filings under "recent"; JPM files hundreds of prospectuses a year, pushing older 10-K/10-Qs off that
list. Fix: also read the older pages listed under `filings.files` when their date range overlaps.

### 2026-12-08 — General Mills 2022-2025 parsed to 0 tables
Those filings are "print layout" HTML: every text fragment is an absolutely positioned `<div>` with
pixel coordinates, no `<p>` or `<table>`. Fix: detect the layout, rebuild lines from `top`
coordinates, paragraphs from vertical spacing, and table rows from horizontal gaps. The FY2025 10-K
went from 56 chunks / 0 tables to 621 chunks / 218 tables.

### 2026-12-08 — Fake sections from page running headers
"Item 1A" printed at the top of every page created bogus subsections (e.g. "Note 11" spanning 30
chunks). Fix: only upper-case titles start a section; subheadings are tracked separately as
`subsection`.

### 2026-12-08 — Split financial cells
Filings put `$`, the number and `)` in separate table cells, giving `( 4,901)`. Fix: merge them
back (`$281,724`, `(4,901)`) and drop empty spacer cells.



## Decisions

### Data source: SEC EDGAR only
Real filings that analysts use, free with no API key. One source keeps scope tight while still
being messy (inconsistent HTML, restatements, fiscal calendars).

### Ingestion: three idempotent scripts (fetch -> parse -> load)
Each step skips work already done (manifest / chunk files / `documents` table), so re-running only
processes new filings. Orchestration and scheduling deferred to Phase 4.

### Chunking: structure-aware
Split on SEC Items and subheadings first; ~600-token chunks with ~300-char overlap inside a section;
tables kept whole with their caption; a context header on every chunk. Chosen because SEC filings
have a mandated structure and financial tables lose meaning when split. Baseline to be measured;
chunk-size sweep and parent-child retrieval to test later.

### Embeddings: BAAI/bge-small-en-v1.5 (local, 384 dims)
Free, offline, small enough for a laptop CPU. Trade-off: slower to embed and lower quality than
large API models. Revisit after baseline.

### Store: Postgres + pgvector (HNSW) + full-text (GIN)
One database for vectors, keyword search and metadata. ~132k rows is small; a dedicated vector DB
or table partitioning isn't needed at this scale.
