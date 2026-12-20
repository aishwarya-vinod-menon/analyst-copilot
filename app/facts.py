"""Exact financial figures from XBRL facts: the numbers tool.

Text search can miss the table a number lives in. XBRL facts are the same numbers, tagged by the
company with a standard concept name (us-gaap:PaymentsToAcquirePropertyPlantAndEquipment = capex),
so we can look them up exactly.

Usage (from the project root, after ingest/load_xbrl.py):
    uv run python app/facts.py PEP capex 2021
    uv run python app/facts.py MSFT revenue 2025
    uv run python app/facts.py BBY revenue 2024 --quarter 2
    uv run python app/facts.py KO inventory 2022              # balance sheet: value at year end
    uv run python app/facts.py PEP --search "restructuring"    # find concepts by label

Rules:
    fiscal year    the year the fiscal period ENDS in (Microsoft FY2025 ends 2025-06-30), except
                   52/53-week years ending in the first days of January, which belong to the
                   previous year (Johnson & Johnson FY2022 ends 2023-01-01)
    flows          (revenue, capex...) annual = a 340-380 day period; quarter = an 80-100 day period
    balances       (cash, inventory...) the value at the fiscal year or quarter end date
    basis          "original": as first reported in that period's own filing (default; matches how
                   analysts quote a year's 10-K); "latest": most recent restated value
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

# metric -> (kind, candidate us-gaap concepts in priority order)
# kind: "flow" (over a period) or "instant" (at a date). Companies switch concept names over time,
# and different industries use different tags, so each metric tries several.
METRICS: dict[str, tuple[str, list[str]]] = {
    "revenue": ("flow", ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                         "RevenueFromContractWithCustomerIncludingAssessedTax", "RevenuesNetOfInterestExpense",
                         "SalesRevenueNet", "SalesRevenueGoodsNet"]),
    "cost_of_revenue": ("flow", ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold",
                                 "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization"]),
    "gross_profit": ("flow", ["GrossProfit"]),
    "operating_income": ("flow", ["OperatingIncomeLoss"]),
    "net_income": ("flow", ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]),
    "pretax_income": ("flow", [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]),
    "income_tax": ("flow", ["IncomeTaxExpenseBenefit"]),
    "effective_tax_rate": ("flow", ["EffectiveIncomeTaxRateContinuingOperations"]),
    "r_and_d": ("flow", ["ResearchAndDevelopmentExpense", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"]),
    "sg_and_a": ("flow", ["SellingGeneralAndAdministrativeExpense"]),
    "d_and_a": ("flow", ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                         "DepreciationAmortizationAndAccretionNet", "Depreciation"]),
    "interest_expense": ("flow", ["InterestExpense", "InterestExpenseNonoperating"]),
    "operating_cash_flow": ("flow", ["NetCashProvidedByUsedInOperatingActivities",
                                     "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]),
    "investing_cash_flow": ("flow", ["NetCashProvidedByUsedInInvestingActivities",
                                     "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations"]),
    "financing_cash_flow": ("flow", ["NetCashProvidedByUsedInFinancingActivities",
                                     "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations"]),
    "capex": ("flow", ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
                       "PaymentsForCapitalImprovements"]),
    "dividends_paid": ("flow", ["PaymentsOfDividendsCommonStock", "PaymentsOfDividends",
                                "DividendsCommonStockCash", "DividendsCommonStock"]),
    "share_repurchases": ("flow", ["PaymentsForRepurchaseOfCommonStock"]),
    "eps_diluted": ("flow", ["EarningsPerShareDiluted"]),
    "eps_basic": ("flow", ["EarningsPerShareBasic"]),
    "diluted_shares": ("flow", ["WeightedAverageNumberOfDilutedSharesOutstanding"]),
    "cash": ("instant", ["CashAndCashEquivalentsAtCarryingValue",
                         "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash"]),
    "short_term_investments": ("instant", ["ShortTermInvestments", "MarketableSecuritiesCurrent",
                                           "AvailableForSaleSecuritiesDebtSecuritiesCurrent"]),
    "accounts_receivable": ("instant", ["AccountsReceivableNetCurrent", "ReceivablesNetCurrent"]),
    "inventory": ("instant", ["InventoryNet", "InventoryNetOfAllowancesCustomerAdvancesAndProgressBillings"]),
    "current_assets": ("instant", ["AssetsCurrent"]),
    "total_assets": ("instant", ["Assets"]),
    "ppe_net": ("instant", ["PropertyPlantAndEquipmentNet"]),
    "accounts_payable": ("instant", ["AccountsPayableCurrent", "AccountsPayableAndAccruedLiabilitiesCurrent"]),
    "current_liabilities": ("instant", ["LiabilitiesCurrent"]),
    "total_liabilities": ("instant", ["Liabilities"]),
    "short_term_debt": ("instant", ["DebtCurrent", "LongTermDebtCurrent", "ShortTermBorrowings", "CommercialPaper"]),
    "long_term_debt": ("instant", ["LongTermDebtNoncurrent", "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations"]),
    "total_equity": ("instant", ["StockholdersEquity",
                                 "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]),
}


def fiscal_year_of(end: date) -> int:
    """Fiscal year label for a period ending on `end` (see module docstring)."""
    return end.year - 1 if end.month == 1 and end.day <= 7 else end.year


def _fiscal_year_end(conn, ticker: str, fy: int) -> date | None:
    """The date this company's fiscal year `fy` ended, from its annual-period facts."""
    rows = conn.execute(
        """SELECT period_end, count(*) FROM facts
           WHERE ticker = %s AND duration_days BETWEEN 340 AND 380 AND form LIKE '10-K%%'
             AND period_end BETWEEN %s AND %s
           GROUP BY period_end ORDER BY count(*) DESC""",
        [ticker, date(fy, 1, 1), date(fy + 1, 1, 8)],
    ).fetchall()
    ends = [e for e, _ in rows if fiscal_year_of(e) == fy]
    return ends[0] if ends else None


def _pick(rows, basis: str):
    """rows: (value, unit, concept, label, start, end, accession, form, filed). One value per period."""
    if not rows:
        return None
    if basis == "latest":
        return max(rows, key=lambda r: r[8])
    tenk_first = sorted(rows, key=lambda r: (not r[7].startswith("10-K") and not r[7].startswith("10-Q"), r[8]))
    return tenk_first[0]


def _annual_filing(conn, ticker: str, fiscal_year: int) -> str | None:
    """Accession of the 10-K that covers `fiscal_year` (filed within ~4 months of the year end)."""
    fy_end = _fiscal_year_end(conn, ticker, fiscal_year)
    if fy_end is None:
        return None
    r = conn.execute(
        """SELECT accession FROM facts WHERE ticker = %s AND form LIKE '10-K%%'
             AND filed BETWEEN %s AND %s ORDER BY filed LIMIT 1""",
        [ticker, fy_end, fy_end + timedelta(days=130)],
    ).fetchone()
    return r[0] if r else None


def lookup(conn, ticker: str, metric: str, fiscal_year: int, quarter: int | None = None,
           basis: str = "original", as_reported_in: int | None = None) -> dict | None:
    """Return one figure, or None if the company never tagged it for that period.

    metric: a key of METRICS (e.g. "capex") or a raw us-gaap concept name.
    as_reported_in: take the value as printed in the 10-K for this later fiscal year (its comparative
        columns include any restatement). Use it for year-over-year comparisons so every figure comes
        from the same filing. Falls back to `basis` if that filing doesn't report the value.
    """
    ticker = ticker.upper()
    kind, concepts = METRICS.get(metric, (None, [metric]))
    fy_end = _fiscal_year_end(conn, ticker, fiscal_year)
    if fy_end is None:
        return None
    if quarter:
        # Quarter q of the fiscal year ends about (4 - q) quarters before the year end.
        target_end = fy_end - timedelta(days=round(91.3 * (4 - quarter)))
    else:
        target_end = fy_end

    report_acc = None
    if as_reported_in and not quarter and int(as_reported_in) != int(fiscal_year):
        report_acc = _annual_filing(conn, ticker, int(as_reported_in))

    for concept in concepts:
        k = kind
        if k is None:  # raw concept: find out whether it is a flow or a balance
            r = conn.execute("SELECT bool_or(duration_days IS NULL) FROM facts WHERE ticker=%s AND concept=%s",
                             [ticker, concept]).fetchone()
            if r[0] is None:
                continue
            k = "instant" if r[0] else "flow"
        if k == "flow":
            lo, hi = (80, 100) if quarter else (340, 380)
            dur = "duration_days BETWEEN %s AND %s"
            params = [ticker, concept, target_end - timedelta(days=10), target_end + timedelta(days=10), lo, hi]
        else:
            dur = "duration_days IS NULL AND %s = %s"
            params = [ticker, concept, target_end - timedelta(days=10), target_end + timedelta(days=10), 1, 1]
        rows = conn.execute(
            f"""SELECT value, unit, concept, label, period_start, period_end, accession, form, filed
                FROM facts WHERE ticker = %s AND concept = %s AND period_end BETWEEN %s AND %s AND {dur}""",
            params,
        ).fetchall()
        same_filing = [r for r in rows if report_acc and r[6] == report_acc]
        best = same_filing[0] if same_filing else _pick(rows, basis)
        if best:
            value, unit, concept_, label, start, end, acc, form, filed = best
            return {
                "ticker": ticker, "metric": metric, "fiscal_year": fiscal_year, "quarter": quarter,
                "value": float(value), "unit": unit, "concept": concept_, "label": label,
                "period_start": start, "period_end": end, "accession": acc, "form": form, "filed": filed,
                "basis": f"as reported in FY{as_reported_in} 10-K" if same_filing else basis,
            }
    return None


def search_concepts(conn, ticker: str, text: str, limit: int = 15) -> list[tuple]:
    """Find concepts whose label matches `text` (for line items outside METRICS)."""
    return conn.execute(
        """SELECT concept, label, count(*) AS n, max(period_end) AS latest
           FROM facts WHERE ticker = %s AND to_tsvector('english', label) @@ plainto_tsquery('english', %s)
           GROUP BY concept, label ORDER BY n DESC LIMIT %s""",
        [ticker.upper(), text, limit],
    ).fetchall()


def fmt(value: float, unit: str) -> str:
    if unit == "USD" and abs(value) >= 1e6:
        return f"${value / 1e6:,.1f} million"
    if unit == "pure":
        return f"{value * 100:.2f}%" if abs(value) < 1.5 else f"{value:,.4f}"
    return f"{value:,.4f} {unit}" if abs(value) < 1000 else f"{value:,.0f} {unit}"


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ingest"))
    from load_db import connect

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ticker")
    ap.add_argument("metric", nargs="?", help=f"one of: {', '.join(METRICS)}; or a us-gaap concept")
    ap.add_argument("fiscal_year", nargs="?", type=int)
    ap.add_argument("--quarter", type=int, choices=[1, 2, 3])
    ap.add_argument("--basis", choices=["original", "latest"], default="original")
    ap.add_argument("--as-reported-in", type=int, help="take the value from this later year's 10-K")
    ap.add_argument("--search", help="find concepts by words in their label")
    args = ap.parse_args()

    conn = connect()
    if args.search:
        for concept, label, n, latest in search_concepts(conn, args.ticker, args.search):
            print(f"{concept:70s} {n:5d} facts  latest {latest}  | {label}")
        return 0
    if not (args.metric and args.fiscal_year):
        ap.error("give a metric and fiscal year, or --search")
    r = lookup(conn, args.ticker, args.metric, args.fiscal_year, args.quarter, args.basis,
               args.as_reported_in)
    if not r:
        print(f"No {args.metric} found for {args.ticker.upper()} FY{args.fiscal_year}"
              + (f" Q{args.quarter}" if args.quarter else ""))
        return 1
    span = f"{r['period_start']} to {r['period_end']}" if r["period_start"] else f"at {r['period_end']}"
    print(f"{r['ticker']} {args.metric} FY{r['fiscal_year']}" + (f" Q{r['quarter']}" if r["quarter"] else "")
          + f": {fmt(r['value'], r['unit'])}")
    print(f"  concept {r['concept']} ({r['label']}), {span}")
    print(f"  source  {r['form']} accession {r['accession']}, filed {r['filed']} (basis: {r['basis']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
