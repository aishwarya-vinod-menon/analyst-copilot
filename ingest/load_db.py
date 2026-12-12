"""Embed parsed chunks and load them into Postgres + pgvector.

Usage (from the project root, with the pgvector container running):
    uv run python ingest/load_db.py                  # everything in data/chunks/
    uv run python ingest/load_db.py --tickers MSFT   # one company
    uv run python ingest/load_db.py --reset          # drop and recreate the tables first

Creates two tables:
    documents  one row per filing (company, form, period, URL)
    chunks     one row per chunk: text, metadata, a 384-dim embedding and a full-text index

Embedding model: BAAI/bge-small-en-v1.5 (free, runs on your CPU, ~130 MB download on first use).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from pgvector.psycopg import register_vector

ROOT = Path(__file__).resolve().parents[1]
CHUNKS = ROOT / "data" / "chunks"

MODEL_NAME = "BAAI/bge-small-en-v1.5"
DIM = 384
BATCH = 64

SCHEMA = f"""
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    accession    TEXT PRIMARY KEY,
    ticker       TEXT NOT NULL,
    cik          BIGINT NOT NULL,
    company      TEXT,
    form         TEXT NOT NULL,
    period       DATE,
    filing_date  DATE,
    url          TEXT,
    n_chunks     INT,
    loaded_at    TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id        TEXT PRIMARY KEY,
    accession       TEXT NOT NULL REFERENCES documents(accession) ON DELETE CASCADE,
    ticker          TEXT NOT NULL,
    form            TEXT NOT NULL,
    period          DATE,
    item            TEXT,
    part            TEXT,
    section         TEXT,
    subsection      TEXT,
    is_table        BOOLEAN NOT NULL DEFAULT FALSE,
    context_header  TEXT,
    text            TEXT NOT NULL,
    embedding       vector({DIM}),
    tsv             tsvector GENERATED ALWAYS AS
                    (to_tsvector('english', coalesce(context_header, '') || ' ' || text)) STORED
);

CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS chunks_tsv_gin ON chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS chunks_ticker_period ON chunks (ticker, period);
"""


def connect() -> psycopg.Connection:
    load_dotenv(ROOT / ".env")
    url = os.getenv("DATABASE_URL", "postgresql://postgres:dev@localhost:5432/postgres")
    conn = psycopg.connect(url, autocommit=False)
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    conn.commit()
    register_vector(conn)
    # HNSW returns its ~40 nearest neighbours and only then applies WHERE filters, so a tight
    # filter (one filing out of 540) can leave few or no rows. Iterative scans keep walking the
    # index until enough rows pass the filter (pgvector >= 0.8); strict_order keeps exact ranking.
    try:
        conn.execute("SET hnsw.iterative_scan = strict_order")
        conn.commit()
    except psycopg.Error:
        conn.rollback()
    return conn


def load_model():
    from sentence_transformers import SentenceTransformer  # imported late: slow import

    print(f"Loading embedding model {MODEL_NAME} (downloads once, ~130 MB)...")
    return SentenceTransformer(MODEL_NAME)


def embed_texts(model, texts: list[str]):
    return model.encode(texts, batch_size=BATCH, normalize_embeddings=True, show_progress_bar=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tickers", nargs="+")
    ap.add_argument("--reset", action="store_true", help="drop tables and reload everything")
    args = ap.parse_args()

    files = sorted(CHUNKS.glob("*/*.jsonl"))
    if args.tickers:
        wanted = {t.upper() for t in args.tickers}
        files = [f for f in files if f.parent.name in wanted]
    if not files:
        print("No chunk files found. Run ingest/parse_filings.py first.")
        return 1

    conn = connect()
    with conn.cursor() as cur:
        if args.reset:
            cur.execute("DROP TABLE IF EXISTS chunks; DROP TABLE IF EXISTS documents;")
        cur.execute(SCHEMA)
        cur.execute("SELECT accession FROM documents")
        loaded = {r[0] for r in cur.fetchall()}
    conn.commit()

    todo = []
    for f in files:
        rows = [json.loads(l) for l in f.open(encoding="utf-8") if l.strip()]
        if rows and rows[0]["accession"] not in loaded:
            todo.append((f, rows))
    total_chunks = sum(len(r) for _, r in todo)
    print(f"{len(files)} filings found, {len(files) - len(todo)} already loaded, "
          f"{len(todo)} to load ({total_chunks:,} chunks)")
    if not todo:
        return 0

    model = load_model()
    start = time.time()
    done_chunks = 0

    for i, (f, rows) in enumerate(todo, 1):
        first = rows[0]
        texts = [f"{r['context_header']}\n\n{r['text']}" for r in rows]
        vectors = embed_texts(model, texts)

        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO documents (accession, ticker, cik, company, form, period, filing_date, url, n_chunks)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (accession) DO NOTHING""",
                (first["accession"], first["ticker"], first["cik"], first["company"], first["form"],
                 first["period"], first["filing_date"], first["url"], len(rows)),
            )
            cur.executemany(
                """INSERT INTO chunks (chunk_id, accession, ticker, form, period, item, part, section,
                                       subsection, is_table, context_header, text, embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (chunk_id) DO NOTHING""",
                [
                    (r["chunk_id"], r["accession"], r["ticker"], r["form"], r["period"], r["item"],
                     r["part"], r["section"], r.get("subsection"), r["is_table"], r["context_header"],
                     r["text"], v)
                    for r, v in zip(rows, vectors)
                ],
            )
        conn.commit()

        done_chunks += len(rows)
        rate = done_chunks / max(time.time() - start, 1e-6)
        eta = (total_chunks - done_chunks) / max(rate, 1e-6)
        print(f"[{i}/{len(todo)}] {first['ticker']} {first['form']} {first['period']}: "
              f"{len(rows)} chunks  ({rate:.0f} chunks/s, ~{eta / 60:.1f} min left)")

    with conn.cursor() as cur:
        cur.execute("SELECT count(*), count(DISTINCT ticker), count(DISTINCT accession) FROM chunks")
        n, n_t, n_d = cur.fetchone()
    print(f"\nDone. Database now holds {n:,} chunks from {n_d} filings across {n_t} companies.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
