"""Query router: work out which companies and fiscal periods a question is about, and turn that
into a filter on filings before search runs.

Why: in the Phase 1 baseline, 51% of failures searched the wrong company (22%) or the right company
but the wrong year or filing (29%). Filtering first means vector and keyword search only compete
among chunks that could possibly answer the question.

Rules (deterministic, no LLM call: fast, free and testable):
    companies  names and nicknames per ticker ("AMEX", "JnJ", "Pepsico", "JPM")
    periods    "FY2022", "FY22", "fiscal 2025", "2022", "Q2 of FY2024", "Q22023", "Q2'2023",
               "2022 Q2", "second fiscal quarter of 2023", "H1 FY2023"
    filings    a fiscal year -> that year's 10-K; a quarter -> that quarter's 10-Q
               (both when a question compares a year with a quarter)
    fallback   if the named periods are not in the corpus, widen to the nearest 10-K(s);
               if still nothing, filter by company only; no company -> no filter

Try it:
    uv run python app/router.py "Does AMEX have an improving operating margin profile as of 2022?"
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import date

from facts import fiscal_year_of

# ---------------------------------------------------------------------------------- companies

ALIASES: dict[str, list[str]] = {
    "MMM": ["3m"],
    "ADBE": ["adobe"],
    "AMD": ["amd", "advanced micro devices"],
    "AMZN": ["amazon"],
    "AXP": ["american express", "amex"],
    "AWK": ["american water works", "american water"],
    "BBY": ["best buy"],
    "BA": ["boeing"],
    "KO": ["coca cola", "coca-cola", "cocacola", "coke"],
    "GLW": ["corning"],
    "COST": ["costco"],
    "CVS": ["cvs"],
    "GIS": ["general mills"],
    "JNJ": ["johnson & johnson", "johnson and johnson", "jnj", "j&j"],
    "JPM": ["jpmorgan", "jp morgan", "j.p. morgan", "jpm"],
    "KHC": ["kraft heinz", "kraft"],
    "LMT": ["lockheed martin", "lockheed"],
    "MGM": ["mgm"],
    "MSFT": ["microsoft", "msft"],
    "NFLX": ["netflix"],
    "NKE": ["nike"],
    "PYPL": ["paypal"],
    "PEP": ["pepsico", "pepsi"],
    "PFE": ["pfizer"],
    "ULTA": ["ulta"],
    "VZ": ["verizon"],
    "WMT": ["walmart", "wal-mart"],
}
# Tickers that are safe to match as a bare upper-case word ("KO", "BA", "COST" are not).
SAFE_TICKER_WORDS = {"MMM", "ADBE", "AMD", "AMZN", "AXP", "AWK", "BBY", "GLW", "CVS", "JNJ",
                     "JPM", "KHC", "LMT", "MGM", "MSFT", "NFLX", "NKE", "PYPL", "PFE", "ULTA", "WMT"}

_ALIAS_RES = {
    t: [re.compile(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])") for a in names]
    for t, names in ALIASES.items()
}


def find_companies(question: str) -> list[str]:
    low = question.lower().replace("’", "'")
    found = [t for t, pats in _ALIAS_RES.items() if any(p.search(low) for p in pats)]
    for word in re.findall(r"\b[A-Z]{2,5}\b", question):
        if word in SAFE_TICKER_WORDS and word not in found:
            found.append(word)
    return found


# ---------------------------------------------------------------------------------- periods

ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}


def _year(s: str) -> int:
    y = int(s)
    return 2000 + y if y < 100 else y


def find_periods(question: str) -> list[tuple[int, int | None]]:
    """Return (fiscal_year, quarter or None) pairs mentioned in the question."""
    q = question.replace("’", "'")
    periods: list[tuple[int, int | None]] = []
    spans: list[tuple[int, int]] = []

    def add(fy: int, fq: int | None, m: re.Match):
        if 1990 <= fy <= 2100 and (fy, fq) not in periods:
            periods.append((fy, fq))
        spans.append(m.span())

    quarter_patterns = [
        r"\bQ([1-4])\s*(?:of\s+)?(?:FY\s*)?'?(\d{4}|\d{2})\b",       # Q2 of FY2024, Q2 2023, Q2'23
        r"\bQ([1-4])(\d{4})\b",                                       # Q22023
        r"\b(?:FY\s*)?(\d{4})\s*Q([1-4])\b",                          # 2022 Q2, FY2023 Q2
        r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+(?:fiscal\s+)?quarter\s+(?:of\s+)?(?:fiscal\s+)?(?:FY\s*)?(\d{4})\b",
        r"\bH1\s*(?:of\s+)?(?:FY\s*)?'?(\d{4}|\d{2})\b",              # H1 FY2023 -> Q2 10-Q
    ]
    for i, pat in enumerate(quarter_patterns):
        for m in re.finditer(pat, q, re.IGNORECASE):
            if i == 2:
                add(_year(m.group(1)), int(m.group(2)), m)
            elif i == 3:
                add(_year(m.group(2)), ORDINALS[m.group(1).lower()], m)
            elif i == 4:
                add(_year(m.group(1)), 2, m)
            else:
                add(_year(m.group(2)), int(m.group(1)), m)

    def free(m: re.Match) -> bool:
        return not any(a <= m.start() < b or a < m.end() <= b for a, b in spans)

    year_patterns = [
        r"\bFY\s*'?(\d{4}|\d{2})\b",                     # FY2022, FY 2022, FY22
        r"\bfiscal(?:\s+year)?\s+(\d{4})\b",             # fiscal 2025, fiscal year 2022
        r"\b(20[0-4]\d|19\d\d)\b",                       # bare years
    ]
    for pat in year_patterns:
        for m in re.finditer(pat, q, re.IGNORECASE):
            if free(m):
                add(_year(m.group(1)), None, m)
    return periods


# ---------------------------------------------------------------------------------- filings

def annotate_fiscal(docs: list[dict]) -> list[dict]:
    """Give each filing a fiscal year ("fy") and, for 10-Qs, a fiscal quarter ("fq").

    A 10-K's fiscal year is the calendar year its period ends in (Microsoft FY2025 ends 2025-06-30),
    except 52/53-week years ending in the first days of January, which belong to the previous year
    (Johnson & Johnson FY2022 ends 2023-01-01). A 10-Q belongs to the fiscal year of the next 10-K,
    and its quarter is its position since the previous 10-K.
    """
    docs = sorted(docs, key=lambda d: d["period"])
    tenks = [d for d in docs if d["form"] == "10-K"]
    for d in docs:
        if d["form"] == "10-K":
            d["fy"], d["fq"] = fiscal_year_of(d["period"]), None
            continue
        nxt = next((k for k in tenks if k["period"] > d["period"]), None)
        prev = [k for k in tenks if k["period"] < d["period"]]
        d["fy"] = (fiscal_year_of(nxt["period"]) if nxt
                   else (fiscal_year_of(prev[-1]["period"]) + 1 if prev else d["period"].year))
        since = prev[-1]["period"] if prev else None
        d["fq"] = sum(1 for x in docs if x["form"] == "10-Q" and x["period"] <= d["period"]
                      and (since is None or x["period"] > since))
    return docs


FORWARD_LOOKING = re.compile(r"\b(forecast\w*|expect\w*|guidance|outlook|plan\w*|project\w*|anticipat\w*)\b", re.I)


def select_filings(docs: list[dict], periods: list[tuple[int, int | None]],
                   forward_looking: bool = False) -> tuple[list[dict], str]:
    """Pick one company's filings for the periods named. Returns (filings, how they were chosen).

    forward_looking: the question asks what the company expects for a period ("forecasting for
    FY2023"), which is stated in the PREVIOUS year's 10-K, so that 10-K is included too.
    """
    years = {fy for fy, fq in periods if fq is None}
    if forward_looking:
        years |= {y - 1 for y in years}
    quarters = {(fy, fq) for fy, fq in periods if fq is not None}
    chosen = [d for d in docs
              if (d["form"] == "10-K" and d["fy"] in years)
              or (d["form"] == "10-Q" and (d["fy"], d["fq"]) in quarters)]
    if chosen:
        return chosen, "exact"
    # Named period not in the corpus (e.g. a forecast year, or older than our data):
    # take the 10-K(s) nearest to the years mentioned; later 10-Ks repeat earlier years' figures.
    wanted = years | {fy for fy, _ in quarters}
    tenks = [d for d in docs if d["form"] == "10-K"]
    if wanted and tenks:
        best = min(abs(d["fy"] - y) for d in tenks for y in wanted)
        if best <= 1:
            return [d for d in tenks if min(abs(d["fy"] - y) for y in wanted) == best], "nearest 10-K"
    return [], "none"


@dataclass
class Route:
    tickers: list[str] = field(default_factory=list)
    periods: list[tuple[int, int | None]] = field(default_factory=list)
    accessions: list[str] | None = None     # None = no filing filter
    how: str = "no filter"

    def describe(self) -> str:
        per = ", ".join(f"FY{fy}" + (f" Q{fq}" if fq else "") for fy, fq in self.periods) or "any period"
        n = "all" if self.accessions is None else str(len(self.accessions))
        return f"companies={self.tickers or 'any'}  periods={per}  filings={n}  ({self.how})"


class Router:
    def __init__(self, conn):
        rows = conn.execute("SELECT accession, ticker, form, period FROM documents").fetchall()
        by_ticker: dict[str, list[dict]] = {}
        for acc, ticker, form, period in rows:
            by_ticker.setdefault(ticker, []).append({"accession": acc, "form": form, "period": period})
        self.docs = {t: annotate_fiscal(d) for t, d in by_ticker.items()}

    def route(self, question: str) -> Route:
        tickers = [t for t in find_companies(question) if t in self.docs]
        periods = find_periods(question)
        if not tickers:
            return Route([], periods, None, "no company found")
        if not periods:
            return Route(tickers, [], None, "company only")
        accs, hows = [], set()
        for t in tickers:
            chosen, how = select_filings(self.docs[t], periods, bool(FORWARD_LOOKING.search(question)))
            accs += [d["accession"] for d in chosen]
            hows.add(how)
        if not accs:
            return Route(tickers, periods, None, "company only (periods not in corpus)")
        return Route(tickers, periods, accs, " + ".join(sorted(hows)))


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "ingest"))
    from load_db import connect

    question = " ".join(sys.argv[1:])
    print(Router(connect()).route(question).describe())
    return 0


if __name__ == "__main__":
    sys.exit(main())
