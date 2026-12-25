# Analyst Copilot

An AI analyst that answers questions about US public companies from their SEC filings (10-K and
10-Q), with every number traced back to a filing passage or an XBRL fact.

```
Q: Does Boeing have an improving gross margin profile as of FY2022?

  -> get_financial_fact(BA, revenue, 2022)        [F1] $66,608M
  -> get_financial_fact(BA, gross_profit, 2022)   [F3] $3,502M
  -> get_financial_fact(BA, revenue, 2021)        [F4] $62,286M
  -> get_financial_fact(BA, gross_profit, 2021)   [F6] $3,017M
  -> calculate((3502 / 66608) * 100)              5.26
  -> calculate((3017 / 62286) * 100)              4.84

A: Yes, modestly: gross margin rose from 4.84% in FY2021 to 5.26% in FY2022 [F3][F1][F6][F4].
   8 tool calls, $0.0016, 7.2s
```

## Results

Evaluated on the 78 [FinanceBench](https://huggingface.co/datasets/PatronusAI/financebench) questions
answerable from this corpus (questions about companies, years or document types outside it are
skipped). An LLM judge compares each answer with the reference answer. Model: Claude Haiku 5.5.

| Version | Correct | Refused | Latency p50 | Cost / question |
| --- | --- | --- | --- | --- |
| Baseline: vector search over all filings | 11.5% | 82.1% | — | — |
| + Query router (company, fiscal period, filing filters) | 44.9% – 47.4% | 37.2% | 2.7s | $0.0008 |
| + Hybrid search (vector + keyword, RRF) | 43.6% | — | — | — |
| + Cross-encoder reranker (MiniLM / bge) | 41.0% / 42.3% | — | 4.3s / 15.9s | — |
| **Tool-using agent** (filing search + XBRL facts + calculator) | **82.1%** (80.8–83.3%) | **1.7%** | **5.6s** | **$0.0025** |

Rows in plain text were tried and rejected: hybrid search was within run-to-run noise, and both
rerankers made answers worse (they favour prose over the financial tables most questions need).
**Every number is checked.** After each answer, a verifier extracts every figure and traces it to
a tool output (an XBRL fact, a calculator result or a filing passage), allowing for rounding and
units. Unsupported numbers go back to the agent to fix or remove. In the latest run, 74% of answers
matched sources exactly, 24% also contained correct arithmetic done without the calculator, and 0%
had an unsupported number. It costs about 8% more per question and doesn't change accuracy (two
runs with it average 82.1%).

The agent figure is the average of three runs (80.8%, 83.3%, 82.1%): the agent can take a different tool path each run, so single runs vary by about ±2 questions.

What the numbers taught me:
- **Most early failures were retrieval, not the model.** Before the router, 22% of failures came
  from the wrong company and 29% from the wrong filing. Filtering by company and fiscal period
  took correct answers from 11.5% to ~47%.
- **A better intermediate metric doesn't guarantee a better outcome.** The bge reranker found the
  gold passage more often (evidence hit 38.5% → 42.3%) while correct answers fell.
- **Structured data beats text search for numbers.** The agent's gain came almost entirely from
  questions the old pipeline refused: it now looks figures up in XBRL and calculates instead of
  hoping the right table is in the top 8 passages.
- **The remaining errors aren't invented numbers.** Most wrong answers had every figure verified;
  they differ from the reference on definitions or interpretation.
- **Past ~80%, the benchmark's labels are the limit.** Of the remaining misses, roughly half are
  disputed reference answers or definitions (e.g. a "working capital" that counts only operating
  items), and two questions don't name the company or year.

Full experiment log, including failure reviews and fixes: [NOTES.md](NOTES.md).

## How it works

```mermaid
flowchart LR
    subgraph Ingest
        A[SEC EDGAR API] --> B[fetch_edgar.py<br/>10-K / 10-Q HTML + XBRL]
        B --> C[parse_filings.py<br/>sections, tables, chunks]
        C --> D[load_db.py<br/>bge-small embeddings]
        B --> E[load_xbrl.py<br/>515k facts]
    end
    D --> P[(Postgres + pgvector<br/>chunks, HNSW + full-text)]
    E --> P
    subgraph Agent
        Q[Question] --> L[Claude<br/>tool loop, max 8 steps]
        L --> T1[search_filings<br/>router + vector search]
        L --> T2[get_financial_fact<br/>XBRL lookup]
        L --> T3[find_xbrl_concepts]
        L --> T4[calculate<br/>safe arithmetic]
        T1 --> P
        T2 --> P
        T3 --> P
        L --> R[Answer with S1 / F1 citations]
    end
```

**Data:** 27 companies across tech, finance, retail, healthcare, consumer and industrials; 540
filings (10-K and 10-Q since December 2021); 132,286 chunks; 514,952 XBRL facts.

**Key design decisions** (details in NOTES.md):
- **Structure-aware chunking:** split by SEC Item and subheading, ~2,400 characters with overlap;
  tables kept whole as markdown with a caption; a context header (company, form, period, section)
  on every chunk. Print-layout filings with no HTML tables are reconstructed from absolute positions.
- **Rule-based router** instead of an LLM router: deterministic, free, and 77/78 correct on company.
  Handles fiscal calendars (e.g. Microsoft's July–June year, J&J years ending in early January).
- **XBRL facts with fallback concepts:** companies rename concepts over time, 10-Qs mix 3-month and
  year-to-date values, and figures get restated. Lookups handle all three; comparisons take every
  year from the same filing so restatements line up (Pfizer FY2020 PP&E: $13,900M originally,
  $13,745M restated).
- **Verification in code, not in the prompt:** the prompt says "numbers only from tools", but the
  model still did arithmetic in its head, so a checker enforces it after generation.
- **Calculator tool:** all arithmetic goes through an AST-based evaluator that accepts numbers and
  operators only, so the model never does math in its head and can't run code.

## Stack

Python 3.12 (uv) · Postgres 16 + pgvector (Docker) · sentence-transformers (BAAI/bge-small-en-v1.5)
· Claude API with tool use · BeautifulSoup · SEC EDGAR APIs

## Run it

Requires Docker Desktop, Python 3.12, [uv](https://docs.astral.sh/uv/) and a Claude API key.

```bash
# 1. Database
docker run -d --name pgvector -e POSTGRES_PASSWORD=dev -p 5432:5432 \
  -v pgdata:/var/lib/postgresql/data pgvector/pgvector:pg16

# 2. Config: copy .env.example to .env and set SEC_USER_AGENT ("Name email"),
#    DATABASE_URL and ANTHROPIC_API_KEY
uv sync

# 3. Ingest (idempotent; re-running only fetches new filings)
uv run python ingest/fetch_edgar.py
uv run python ingest/parse_filings.py
uv run python ingest/load_db.py
uv run python ingest/load_xbrl.py

# 4. Ask
uv run python app/agent.py "Does Boeing have an improving gross margin profile as of FY2022?" --verbose
uv run python app/facts.py MSFT revenue 2025

# 5. Evaluate (downloads FinanceBench locally; it is CC BY-NC and not included in this repo)
uv run python evals/financebench.py --agent
```

## Status

- [x] Phase 1: ingestion pipeline and baseline RAG with evals
- [x] Phase 2: retrieval improvements (router adopted; hybrid search and rerankers measured and rejected)
- [x] Phase 3: tool-using agent with XBRL facts and calculator
- [x] Answer verification (every number traced to a tool output)
- [ ] Phase 4: API, Docker image, CI eval gate, deployment
