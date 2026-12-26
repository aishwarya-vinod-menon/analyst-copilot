"""Small test database for CI: export it from your full database, load it on a fresh one.

GitHub's CI machines start empty, and the full database (540 filings, 132k chunks, 515k facts) is
over 1 GB and kept out of git. The CI eval only needs the data behind its 10 questions
(evals/ci_questions.txt), so this script copies just that into a few compressed files:

    documents  every filing of those companies (metadata only, needed to label fiscal quarters)
    chunks     every chunk of the filings the questions use (gold filing + filings retrieved before)
    facts      all XBRL facts for those companies (the agent looks up other years too)

Binary COPY keeps the 384-number embeddings exact and the files small.

    uv run python evals/fixture.py export     # on your machine, with the full database running
    uv run python evals/fixture.py load       # in CI, on an empty pgvector database
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ingest"))

from load_db import SCHEMA as CHUNK_SCHEMA, connect  # noqa: E402
from load_xbrl import SCHEMA as FACT_SCHEMA  # noqa: E402

FIXTURE = ROOT / "evals" / "fixture"

# The accessions each CI question needs: its gold filing plus any filing the agent retrieved for it
# across six eval runs (so the agent finds the same evidence in CI as on the full database).
QUESTIONS = {
    "financebench_id_09724": ("KO", ["0000021344-22-000009"]),                           # Coca-Cola COGS %
    "financebench_id_03718": ("LMT", ["0000936468-23-000009"]),                          # Lockheed 2-yr CAGR
    "financebench_id_03620": ("PEP", ["0000077476-23-000007"]),                          # PepsiCo EBITDA - capex
    "financebench_id_00222": ("AMD", ["0000002488-23-000047"]),                          # AMD quick ratio
    "financebench_id_00995": ("AMD", ["0000002488-23-000047"]),                          # AMD products
    "financebench_id_00563": ("AMD", ["0000002488-23-000047"]),                          # AMD segment growth
    "financebench_id_00476": ("AXP", ["0000004962-23-000006"]),                          # AmEx debt securities
    "financebench_id_00394": ("JPM", ["0000019617-22-000422"]),                          # JPM Q2 segments (10-Q)
    "financebench_id_01254": ("MGM", ["0000789570-23-000008"]),                          # MGM dividends
    "financebench_id_00859": ("VZ", ["0000732712-22-000008"]),                           # Verizon derivatives
}

CHUNK_COLS = ["chunk_id", "accession", "ticker", "form", "period", "item", "part", "section", "subsection",
              "is_table", "context_header", "text", "embedding"]   # everything except the generated tsv
TABLES = {
    "documents": "accession, ticker, cik, company, form, period, filing_date, url, n_chunks",
    "chunks": ", ".join(CHUNK_COLS),
    "facts": "ticker, taxonomy, concept, label, unit, period_start, period_end, duration_days, value, "
             "accession, form, filed",
}


def _accessions(conn) -> list[str]:
    """Gold filings plus every filing the agent retrieved for these questions in past runs."""
    accs = {a for _, golds in QUESTIONS.values() for a in golds}
    results = sorted((ROOT / "evals" / "results").glob("*_agent_*.jsonl"))
    for path in results:
        for line in path.open(encoding="utf-8"):
            r = json.loads(line)
            if r.get("financebench_id") in QUESTIONS:
                for c in r.get("retrieved") or []:
                    raw = c["chunk_id"].split("-")[0]
                    accs.add(f"{raw[:10]}-{raw[10:12]}-{raw[12:]}" if len(raw) == 18 else raw)
    known = {a for (a,) in conn.execute("SELECT accession FROM documents WHERE accession = ANY(%s)",
                                         [sorted(accs)]).fetchall()}
    return sorted(known)


def export() -> int:
    conn = connect()
    accs = _accessions(conn)
    tickers = sorted({t for t, _ in QUESTIONS.values()})
    FIXTURE.mkdir(parents=True, exist_ok=True)
    where = {
        # All filings of these companies (metadata only): fiscal quarters are worked out from a filing's
        # position among the company's other filings, so a lone 10-Q can't be labelled Q2.
        "documents": ("ticker = ANY(%s)", [tickers]),
        "chunks": ("accession = ANY(%s)", [accs]),
        "facts": ("ticker = ANY(%s)", [tickers]),
    }
    manifest = {"questions": sorted(QUESTIONS), "tickers": tickers, "accessions": accs, "rows": {}}
    for table, cols in TABLES.items():
        cond, params = where[table]
        # COPY can't take parameters, so filter into a temporary table first.
        conn.execute(f"CREATE TEMP TABLE fx_{table} AS SELECT {cols} FROM {table} WHERE {cond}", params)
        n = conn.execute(f"SELECT count(*) FROM fx_{table}").fetchone()[0]
        out = FIXTURE / f"{table}.copy.gz"
        with gzip.open(out, "wb", compresslevel=9) as f, \
                conn.cursor().copy(f"COPY fx_{table} TO STDOUT (FORMAT BINARY)") as copy:
            for block in copy:
                f.write(block)
        manifest["rows"][table] = n
        print(f"{table:10s} {n:8,d} rows -> {out.relative_to(ROOT)} ({out.stat().st_size / 1e6:.1f} MB)")
    conn.rollback()
    (FIXTURE / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (ROOT / "evals" / "ci_questions.txt").write_text("\n".join(sorted(QUESTIONS)) + "\n", encoding="utf-8")
    print(f"{len(accs)} filings, {len(tickers)} companies. Wrote evals/fixture/ and evals/ci_questions.txt")
    return 0


def load() -> int:
    conn = connect()
    with conn.cursor() as cur:
        cur.execute(CHUNK_SCHEMA)
        cur.execute(FACT_SCHEMA)
    conn.commit()
    for table, cols in TABLES.items():
        path = FIXTURE / f"{table}.copy.gz"
        with gzip.open(path, "rb") as f, conn.cursor().copy(f"COPY {table} ({cols}) FROM STDIN (FORMAT BINARY)") as copy:
            while block := f.read(1 << 20):
                copy.write(block)
        conn.commit()
        n = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print(f"loaded {table:10s} {n:8,d} rows")
    conn.execute("ANALYZE")
    conn.commit()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["export", "load"])
    return export() if ap.parse_args().action == "export" else load()


if __name__ == "__main__":
    sys.exit(main())
