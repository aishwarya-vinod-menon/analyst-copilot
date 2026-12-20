"""Load XBRL company facts (exact, tagged financial numbers) into Postgres.

Usage (from the project root, pgvector container running):
    uv run python ingest/load_xbrl.py            # all files in data/xbrl/
    uv run python ingest/load_xbrl.py --reset    # drop and reload the facts table

Each data/xbrl/<TICKER>.json (downloaded by fetch_edgar.py) holds every number the company has
tagged in its filings. We keep facts from 10-K/10-Q filings (and amendments) for periods ending
2015 or later, one row per reported value:

    facts(ticker, taxonomy, concept, label, unit, period_start, period_end, duration_days,
          value, accession, form, filed)

Traps handled at query time (see app/facts.py), not here:
    - the JSON's "fy"/"fp" fields describe the FILING, not the period a number belongs to
      (a FY2026 10-K also reports FY2025 values), so periods come from start/end dates;
    - the same value is repeated in several filings and sometimes restated: take the latest filed;
    - 10-Qs report both 3-month and year-to-date values for flows: filter on duration.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from load_db import connect  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
XBRL = ROOT / "data" / "xbrl"
FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
MIN_END = date(2015, 1, 1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    ticker         TEXT NOT NULL,
    taxonomy       TEXT NOT NULL,
    concept        TEXT NOT NULL,
    label          TEXT,
    unit           TEXT NOT NULL,
    period_start   DATE,            -- NULL for point-in-time values (balance sheet)
    period_end     DATE NOT NULL,
    duration_days  INT,             -- NULL for point-in-time values
    value          NUMERIC NOT NULL,
    accession      TEXT NOT NULL,
    form           TEXT NOT NULL,
    filed          DATE NOT NULL
);
CREATE INDEX IF NOT EXISTS facts_lookup ON facts (ticker, concept, period_end);
CREATE INDEX IF NOT EXISTS facts_label ON facts USING gin (to_tsvector('english', label));
"""


def rows_for(ticker: str, data: dict):
    for taxonomy, concepts in data.get("facts", {}).items():
        if taxonomy not in {"us-gaap", "dei", "ifrs-full"}:
            continue
        for concept, body in concepts.items():
            label = body.get("label") or concept
            for unit, items in body.get("units", {}).items():
                for f in items:
                    if f.get("form") not in FORMS or "end" not in f:
                        continue
                    end = date.fromisoformat(f["end"])
                    if end < MIN_END:
                        continue
                    start = date.fromisoformat(f["start"]) if f.get("start") else None
                    yield (ticker, taxonomy, concept, label, unit, start, end,
                           (end - start).days if start else None, f["val"], f["accn"], f["form"], f["filed"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()

    files = sorted(XBRL.glob("*.json"))
    if not files:
        print("No files in data/xbrl/. Run ingest/fetch_edgar.py first.")
        return 1

    conn = connect()
    with conn.cursor() as cur:
        if args.reset:
            cur.execute("DROP TABLE IF EXISTS facts")
        cur.execute(SCHEMA)
        cur.execute("SELECT DISTINCT ticker FROM facts")
        loaded = {r[0] for r in cur.fetchall()}
    conn.commit()

    total = 0
    for f in files:
        ticker = f.stem.upper()
        if ticker in loaded:
            print(f"[{ticker}] already loaded, skipping")
            continue
        data = json.loads(f.read_text(encoding="utf-8"))
        n = 0
        with conn.cursor() as cur, cur.copy(
            "COPY facts (ticker, taxonomy, concept, label, unit, period_start, period_end, "
            "duration_days, value, accession, form, filed) FROM STDIN"
        ) as copy:
            for row in rows_for(ticker, data):
                copy.write_row(row)
                n += 1
        conn.commit()
        total += n
        print(f"[{ticker}] {n:,} facts")

    n_all = conn.execute("SELECT count(*), count(DISTINCT ticker), count(DISTINCT concept) FROM facts").fetchone()
    print(f"\nDone. Loaded {total:,} new facts. Table holds {n_all[0]:,} facts, "
          f"{n_all[1]} companies, {n_all[2]:,} distinct concepts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
