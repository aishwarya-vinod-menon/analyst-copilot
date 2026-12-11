# Build notes

A running log of decisions, problems and observations while building Analyst Copilot.
Newest entries go at the top of each section. Each entry: what happened, why, what I did.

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

### 2026-12-08 — `.env` not found
Notepad saved the settings file as `.env.txt` (Windows hides extensions). Fix: `Rename-Item`.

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
