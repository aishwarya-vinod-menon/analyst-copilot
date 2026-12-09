"""Search the loaded filings from the command line (the 'R' in RAG, no LLM yet).

Usage (from the project root):
    uv run python app/search.py "How much did Microsoft spend on research and development?"
    uv run python app/search.py "cybersecurity risks" --ticker MSFT --k 5
    uv run python app/search.py "total revenue" --mode keyword

Modes:
    vector   semantic similarity on embeddings (the naive-RAG baseline)
    keyword  Postgres full-text search (good for exact terms and numbers)
    hybrid   both, merged with reciprocal rank fusion (RRF)
"""

from __future__ import annotations

import argparse
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ingest"))
from load_db import connect, load_model  # noqa: E402

QUERY_PREFIX = "Represent this sentence for searching relevant passages: "  # recommended for bge models


def vector_search(conn, model, query: str, k: int, ticker: str | None):
    qv = model.encode([QUERY_PREFIX + query], normalize_embeddings=True)[0]
    sql = """SELECT chunk_id, ticker, form, period, section, subsection, is_table, text,
                    1 - (embedding <=> %s) AS score
             FROM chunks {where}
             ORDER BY embedding <=> %s LIMIT %s"""
    if ticker:
        where, params = "WHERE ticker = %s", [qv, ticker.upper(), qv, k]
    else:
        where, params = "", [qv, qv, k]
    return conn.execute(sql.format(where=where), params).fetchall()


def keyword_search(conn, query: str, k: int, ticker: str | None):
    sql = """SELECT chunk_id, ticker, form, period, section, subsection, is_table, text,
                    ts_rank_cd(tsv, q) AS score
             FROM chunks, websearch_to_tsquery('english', %s) q
             WHERE tsv @@ q {extra}
             ORDER BY score DESC LIMIT %s"""
    extra, params = ("AND ticker = %s", [query, ticker.upper(), k]) if ticker else ("", [query, k])
    return conn.execute(sql.format(extra=extra), params).fetchall()


def hybrid_search(conn, model, query: str, k: int, ticker: str | None, pool: int = 50, rrf_k: int = 60):
    vec = vector_search(conn, model, query, pool, ticker)
    kw = keyword_search(conn, query, pool, ticker)
    scores: dict[str, float] = {}
    rows: dict[str, tuple] = {}
    for results in (vec, kw):
        for rank, row in enumerate(results):
            scores[row[0]] = scores.get(row[0], 0.0) + 1.0 / (rrf_k + rank + 1)
            rows[row[0]] = row
    best = sorted(scores, key=scores.get, reverse=True)[:k]
    return [rows[c][:-1] + (scores[c],) for c in best]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--ticker")
    ap.add_argument("--mode", choices=["vector", "keyword", "hybrid"], default="vector")
    args = ap.parse_args()

    conn = connect()
    model = None if args.mode == "keyword" else load_model()

    if args.mode == "vector":
        results = vector_search(conn, model, args.query, args.k, args.ticker)
    elif args.mode == "keyword":
        results = keyword_search(conn, args.query, args.k, args.ticker)
    else:
        results = hybrid_search(conn, model, args.query, args.k, args.ticker)

    if not results:
        print("No results.")
        return 0
    for i, (cid, ticker, form, period, section, sub, is_table, text, score) in enumerate(results, 1):
        where = f"{section} > {sub}" if sub else section
        kind = "TABLE" if is_table else "text"
        print(f"\n#{i}  score={score:.3f}  {ticker} {form} {period}  [{kind}]  {cid}")
        print(f"    {where}")
        snippet = text if len(text) < 600 else text[:600] + " ..."
        print(textwrap.indent(snippet, "    | "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
