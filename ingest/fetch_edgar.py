"""Download 10-K / 10-Q filings and XBRL company facts from SEC EDGAR.

Usage (from the project root):
    uv run python ingest/fetch_edgar.py                      # default tickers, last 5 years
    uv run python ingest/fetch_edgar.py --tickers AAPL MSFT --years 3 --forms 10-K

Output:
    data/raw/<TICKER>/<FORM>_<PERIOD>_<ACCESSION>.htm   one file per filing
    data/xbrl/<TICKER>.json                              all XBRL facts for the company
    data/manifest.jsonl                                  one metadata line per filing

SEC fair-access rules: declare a User-Agent with your name and email, and stay
under 10 requests per second. Set SEC_USER_AGENT in a .env file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RAW = DATA / "raw"
XBRL = DATA / "xbrl"
MANIFEST = DATA / "manifest.jsonl"

TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"

# Companies that appear in the FinanceBench open sample, so the eval can be run later.
DEFAULT_TICKERS = [
    "MMM", "ADBE", "AMD", "AMZN", "AXP", "AWK", "BBY", "BA", "KO", "GLW",
    "COST", "CVS", "GIS", "JNJ", "JPM", "KHC", "LMT", "MGM", "MSFT", "NFLX",
    "NKE", "PYPL", "PEP", "PFE", "ULTA", "VZ", "WMT",
]

MIN_INTERVAL = 0.125  # seconds between requests -> at most 8 req/s, under SEC's 10


class SecClient:
    """Tiny HTTP client that enforces SEC's rate limit and retries politely."""

    def __init__(self, user_agent: str):
        self.http = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=60.0,
            follow_redirects=True,
        )
        self._last = 0.0

    def get(self, url: str) -> httpx.Response:
        for attempt in range(5):
            wait = MIN_INTERVAL - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            resp = self.http.get(url)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504):
                backoff = 2 ** attempt
                print(f"  {resp.status_code} on {url}, retrying in {backoff}s")
                time.sleep(backoff)
                continue
            resp.raise_for_status()
        raise RuntimeError(f"Gave up after retries: {url}")


def load_ticker_map(client: SecClient) -> dict[str, int]:
    data = client.get(TICKER_MAP_URL).json()
    return {row["ticker"].upper(): int(row["cik_str"]) for row in data.values()}


def _matching(block: dict, forms: set[str], since: date) -> list[dict]:
    out = []
    for i, form in enumerate(block["form"]):
        if form not in forms:
            continue
        filed = date.fromisoformat(block["filingDate"][i])
        if filed < since:
            continue
        out.append(
            {
                "form": form,
                "accession": block["accessionNumber"][i],
                "filing_date": block["filingDate"][i],
                "period": block["reportDate"][i] or block["filingDate"][i],
                "primary_doc": block["primaryDocument"][i],
            }
        )
    return out


def company_filings(client: "SecClient", submissions: dict, forms: set[str], since: date) -> list[dict]:
    """Filings of the wanted forms since `since`.

    The submissions JSON lists only the latest ~1,000 filings under "recent". Companies that file
    a lot (banks issue many prospectuses) push older 10-Ks off that list, so we also read the
    older pages listed under "files" when their date range overlaps ours.
    """
    found = _matching(submissions["filings"]["recent"], forms, since)
    for page in submissions["filings"].get("files", []):
        if date.fromisoformat(page["filingTo"]) < since:
            continue
        older = client.get(f"https://data.sec.gov/submissions/{page['name']}").json()
        found += _matching(older, forms, since)
    seen, unique = set(), []
    for f in found:
        if f["accession"] not in seen:
            seen.add(f["accession"])
            unique.append(f)
    return unique


def already_downloaded() -> set[str]:
    if not MANIFEST.exists():
        return set()
    with MANIFEST.open(encoding="utf-8") as f:
        return {json.loads(line)["accession"] for line in f if line.strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tickers", nargs="+", default=DEFAULT_TICKERS)
    parser.add_argument("--forms", nargs="+", default=["10-K", "10-Q"])
    parser.add_argument("--years", type=int, default=5)
    parser.add_argument("--skip-xbrl", action="store_true", help="don't download company facts")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    user_agent = os.getenv("SEC_USER_AGENT")
    if not user_agent or "@" not in user_agent:
        print('Set SEC_USER_AGENT in .env, e.g. SEC_USER_AGENT="Your Name your.email@example.com"')
        return 1

    RAW.mkdir(parents=True, exist_ok=True)
    XBRL.mkdir(parents=True, exist_ok=True)
    client = SecClient(user_agent)
    since = date.today() - timedelta(days=365 * args.years)
    forms = set(args.forms)
    done = already_downloaded()

    print("Loading ticker -> CIK map...")
    cik_for = load_ticker_map(client)

    total_new = 0
    with MANIFEST.open("a", encoding="utf-8") as manifest:
        for ticker in (t.upper() for t in args.tickers):
            cik = cik_for.get(ticker)
            if cik is None:
                print(f"[{ticker}] not found in SEC ticker list, skipping")
                continue

            subs = client.get(SUBMISSIONS_URL.format(cik=cik)).json()
            filings = company_filings(client, subs, forms, since)
            company = subs.get("name", ticker)
            sic = subs.get("sic")
            print(f"[{ticker}] {company}: {len(filings)} filings since {since}")

            for f in filings:
                if f["accession"] in done:
                    continue
                acc_nodash = f["accession"].replace("-", "")
                url = ARCHIVE_URL.format(cik=cik, acc=acc_nodash, doc=f["primary_doc"])
                html = client.get(url).content

                out_dir = RAW / ticker
                out_dir.mkdir(exist_ok=True)
                path = out_dir / f"{f['form']}_{f['period']}_{acc_nodash}.htm"
                path.write_bytes(html)

                record = {
                    "ticker": ticker,
                    "cik": cik,
                    "company": company,
                    "sic": sic,
                    **f,
                    "url": url,
                    "path": str(path.relative_to(ROOT)),
                    "bytes": len(html),
                }
                manifest.write(json.dumps(record) + "\n")
                manifest.flush()
                done.add(f["accession"])
                total_new += 1
                print(f"   saved {path.name} ({len(html) / 1e6:.1f} MB)")

            if not args.skip_xbrl:
                facts_path = XBRL / f"{ticker}.json"
                if not facts_path.exists():
                    facts_path.write_bytes(client.get(FACTS_URL.format(cik=cik)).content)
                    print(f"   saved XBRL facts -> {facts_path.name}")

    print(f"\nDone. {total_new} new filings. Manifest: {MANIFEST.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
