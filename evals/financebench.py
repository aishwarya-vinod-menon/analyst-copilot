"""Score the system on FinanceBench: retrieval quality, answer correctness, cost and latency.

Usage (from the project root, database loaded, ANTHROPIC_API_KEY in .env):
    uv run python evals/financebench.py --limit 5          # quick smoke test
    uv run python evals/financebench.py                     # full run (baseline: vector, k=8, Haiku)
    uv run python evals/financebench.py --mode hybrid       # compare a change
    uv run python evals/financebench.py --model claude-sonnet-5-5

What it does:
    1. Downloads the FinanceBench open sample (150 questions) once to evals/data/.
    2. Keeps only questions whose source filing is in our database: our 27 companies, 10-K/10-Q,
       filed from Dec 2021 on. The rest are reported as skipped, with the reason.
    3. For each question: retrieve + answer (app/answer.py), then measure
         doc_hit       - did any retrieved chunk come from the correct filing?
         evidence_hit  - did any retrieved chunk contain the gold evidence passage?
         verdict       - correct / incorrect / refused, graded by an LLM judge against the gold answer
    4. Writes every question's details to evals/results/<run>.jsonl and appends a summary row to
       evals/results/summary.md, so runs can be compared over time.

FinanceBench: Islam et al. 2023, https://huggingface.co/datasets/PatronusAI/financebench
(CC BY-NC 4.0: fine for a non-commercial portfolio project).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "ingest"))

from answer import answer  # noqa: E402
from llm import DEFAULT_MODEL, complete  # noqa: E402
from load_db import connect, load_model  # noqa: E402
from router import Router, annotate_fiscal  # noqa: E402
from rerank import DEFAULT_RERANKER  # noqa: E402
from agent import Agent  # noqa: E402

DATA_URL = "https://huggingface.co/datasets/PatronusAI/financebench/resolve/main/financebench_merged.jsonl"
DATA_PATH = ROOT / "evals" / "data" / "financebench.jsonl"
RESULTS = ROOT / "evals" / "results"
JUDGE_MODEL = "claude-haiku-5-5"

# FinanceBench company names -> our tickers (matched on letters/digits only, lower case).
COMPANY_TICKERS = {
    "3m": "MMM", "adobe": "ADBE", "amd": "AMD", "advancedmicro": "AMD", "amazon": "AMZN",
    "americanexpress": "AXP", "americanwater": "AWK", "bestbuy": "BBY", "boeing": "BA",
    "cocacola": "KO", "corning": "GLW", "costco": "COST", "cvs": "CVS", "generalmills": "GIS",
    "johnsonjohnson": "JNJ", "jpmorgan": "JPM", "kraftheinz": "KHC", "lockheed": "LMT",
    "mgm": "MGM", "microsoft": "MSFT", "netflix": "NFLX", "nike": "NKE", "paypal": "PYPL",
    "pepsico": "PEP", "pfizer": "PFE", "ulta": "ULTA", "verizon": "VZ", "walmart": "WMT",
}

JUDGE_SYSTEM = """You grade answers to financial questions against a reference answer.
Return ONLY a JSON object: {"verdict": "correct" | "incorrect" | "refused", "reason": "<one sentence>"}

- "correct": the answer reaches the same conclusion as the reference. Numbers may differ only by
  rounding or unit formatting (e.g. 1,577 million vs $1.58 billion; 24.3% vs 24.26%).
  Extra correct detail is fine.
- "incorrect": wrong number, wrong period or company, wrong direction, or missing the key point.
  A partially correct answer is incorrect.
- "refused": the answer declines (e.g. says INSUFFICIENT EVIDENCE) instead of answering."""


# --------------------------------------------------------------------------- data

def load_financebench() -> list[dict]:
    if not DATA_PATH.exists():
        print("Downloading FinanceBench (once)...")
        DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
        r = httpx.get(DATA_URL, follow_redirects=True, timeout=120)
        r.raise_for_status()
        DATA_PATH.write_bytes(r.content)
    return [json.loads(l) for l in DATA_PATH.open(encoding="utf-8") if l.strip()]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def ticker_for(row: dict) -> str | None:
    name = norm(row.get("company", "")) or norm(row.get("doc_name", "").split("_")[0])
    for key, t in COMPANY_TICKERS.items():
        if name.startswith(key) or key in name:
            return t
    return None


def load_documents(conn) -> dict[str, list[dict]]:
    """Our filings per ticker, each with its fiscal year and (for 10-Qs) fiscal quarter.
    Uses the router's fiscal-calendar logic so the eval and the system can never disagree on it."""
    rows = conn.execute("SELECT accession, ticker, form, period FROM documents ORDER BY ticker, period").fetchall()
    by_ticker: dict[str, list[dict]] = {}
    for acc, ticker, form, period in rows:
        by_ticker.setdefault(ticker, []).append({"accession": acc, "form": form, "period": period})
    return {t: annotate_fiscal(d) for t, d in by_ticker.items()}


def gold_document(row: dict, docs_by_ticker: dict) -> tuple[str | None, str]:
    """Find the filing a FinanceBench question is about. Returns (accession, skip_reason)."""
    ticker = ticker_for(row)
    if not ticker:
        return None, "company not in our 27"
    doc_type = norm(row.get("doc_type", ""))
    if doc_type not in {"10k", "10q"}:
        return None, f"doc type {row.get('doc_type')} not ingested"
    m = re.search(r"_(\d{4})(Q(\d))?_", row.get("doc_name", "") + "_")
    year = int(m.group(1)) if m else int(row.get("doc_period") or 0)
    quarter = int(m.group(3)) if m and m.group(3) else None
    form = "10-K" if doc_type == "10k" else "10-Q"
    for d in docs_by_ticker.get(ticker, []):
        if d["form"] == form and d["fy"] == year and (form == "10-K" or d["fq"] == quarter):
            return d["accession"], ""
    return None, "filing older than our corpus (pre-Dec 2021) or not found"


# --------------------------------------------------------------------------- metrics

def tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9][a-z0-9.,]*", (s or "").lower()) if len(t) > 2}


def evidence_hit(evidence: list[dict], sources: list[dict], threshold: float = 0.6) -> bool:
    """True if some retrieved chunk contains most of the words of some gold evidence passage."""
    for ev in evidence or []:
        ev_toks = tokens(ev.get("evidence_text", ""))
        if not ev_toks:
            continue
        for s in sources:
            if len(ev_toks & tokens(s["text"])) / len(ev_toks) >= threshold:
                return True
    return False


def judge(question: str, gold: str, justification: str, predicted: str) -> tuple[dict, float]:
    prompt = (f"Question: {question}\n\nReference answer: {gold}\n\n"
              f"Reference reasoning: {justification or '(none)'}\n\nAnswer to grade: {predicted}")
    res = complete(prompt, system=JUDGE_SYSTEM, model=JUDGE_MODEL, max_tokens=2000)
    m = re.search(r"\{.*\}", res.text, re.S)
    try:
        out = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        out = {}
    if out.get("verdict") not in {"correct", "incorrect", "refused"}:
        # Fall back to the verdict field alone if the JSON was cut off.
        v = re.search(r'"verdict"\s*:\s*"(correct|incorrect|refused)"', res.text)
        if v:
            out = {"verdict": v.group(1), "reason": "(judge output truncated) " + res.text[:200]}
    if out.get("verdict") not in {"correct", "incorrect", "refused"}:
        out = {"verdict": "incorrect", "reason": f"unparseable judge output: {res.text[:120]}"}
    return out, res.cost_usd


# --------------------------------------------------------------------------- run

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["vector", "keyword", "hybrid"], default="vector")
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--agent", action="store_true", help="use the tool-using agent (search + facts + calculator)")
    ap.add_argument("--route", action="store_true", help="filter search by company/period first")
    ap.add_argument("--rerank", nargs="?", const=DEFAULT_RERANKER, default=None, metavar="MODEL",
                    help=f"rerank a wider pool with a cross-encoder (default {DEFAULT_RERANKER})")
    ap.add_argument("--pool", type=int, default=50, help="candidates retrieved before reranking")
    ap.add_argument("--limit", type=int, help="only run the first N in-corpus questions")
    ap.add_argument("--note", default="", help="short label for this run in summary.md")
    ap.add_argument("--no-verify", action="store_true", help="agent: skip the answer verification check")
    ap.add_argument("--ids", type=Path, help="only run the FinanceBench ids listed in this file (one per line)")
    ap.add_argument("--fail-under", type=float, metavar="FRACTION",
                    help="exit with an error if the share of correct answers is below this (CI gate)")
    ap.add_argument("--max-unverified", type=int, metavar="N",
                    help="exit with an error if more than N answers contain unsupported numbers (CI gate)")
    args = ap.parse_args()

    rows = load_financebench()
    conn = connect()
    docs = load_documents(conn)

    runnable, skipped = [], Counter()
    for r in rows:
        acc, reason = gold_document(r, docs)
        if acc:
            runnable.append((r, acc))
        else:
            skipped[reason] += 1
    print(f"FinanceBench: {len(rows)} questions, {len(runnable)} answerable from our corpus.")
    for reason, n in skipped.most_common():
        print(f"   skipped {n:3d}: {reason}")
    if args.ids:
        wanted = [x.strip() for x in args.ids.read_text().splitlines() if x.strip() and not x.startswith("#")]
        found = {r.get("financebench_id") for r, _ in runnable}
        missing = [w for w in wanted if w not in found]
        if missing:
            print(f"ERROR: {len(missing)} listed questions are not answerable from this database: {missing}")
            return 2
        runnable = [(r, acc) for r, acc in runnable if r.get("financebench_id") in set(wanted)]
        print(f"   running the {len(runnable)} questions listed in {args.ids}")
    if args.limit:
        runnable = runnable[: args.limit]
    if not runnable:
        return 1

    embed_model = load_model()
    router = Router(conn) if args.route else None
    agent = Agent(conn, embed_model, args.model, args.k, verify=not args.no_verify) if args.agent else None
    tag = ("_agent" if args.agent else "") + ("_route" if args.route else "") + (f"_rerank{args.pool}" if args.rerank else "")
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}_{args.mode}{tag}_k{args.k}_{args.model}"
    RESULTS.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS / f"{run_id}.jsonl"

    totals = Counter()
    cost = judge_cost = 0.0
    latencies = []
    with out_path.open("w", encoding="utf-8") as out:
        for i, (r, gold_acc) in enumerate(runnable, 1):
            q = r["question"]
            if agent:
                res = agent.run(q)
            else:
                res = answer(q, conn, embed_model, args.k, args.mode, args.model, router=router,
                             reranker=args.rerank, pool=args.pool)
            gold_nodash = gold_acc.replace("-", "")
            d_hit = any(s["chunk_id"].split("-")[0] == gold_nodash for s in res["sources"])
            e_hit = evidence_hit(r.get("evidence"), res["sources"])
            verdict, jc = judge(q, r.get("answer", ""), r.get("justification", ""), res["answer"])

            totals["n"] += 1
            totals["doc_hit"] += d_hit
            totals["evidence_hit"] += e_hit
            totals[verdict["verdict"]] += 1
            totals["truncated"] += res.get("truncated", False)
            ver = res.get("verification")
            if ver:
                totals["v_checked"] += 1
                totals[f"v_{ver['status']}"] += 1
                totals[f"v_{ver['status']}_{verdict['verdict']}"] += 1
                totals["v_retried"] += ver["first_status"] == "unverified"
            cost += res["cost_usd"]
            judge_cost += jc
            latencies.append(res["total_ms"])

            out.write(json.dumps({
                "financebench_id": r.get("financebench_id"), "company": r.get("company"),
                "doc_name": r.get("doc_name"), "question_type": r.get("question_type"),
                "question": q, "gold_answer": r.get("answer"), "gold_accession": gold_acc,
                "predicted": res["answer"], "verdict": verdict["verdict"], "judge_reason": verdict.get("reason"),
                "doc_hit": d_hit, "evidence_hit": e_hit, "cited": res["cited"],
                "retrieved": [{k: s[k] for k in ("chunk_id", "ticker", "form", "period", "section", "score")}
                              for s in res["sources"]],
                "input_tokens": res["input_tokens"], "output_tokens": res["output_tokens"],
                "truncated": res.get("truncated", False), "route": res.get("route"),
                "n_tool_calls": res.get("n_tool_calls"), "tool_calls": res.get("tool_calls"),
                "facts": res.get("facts"), "verification": res.get("verification"),
                "cost_usd": res["cost_usd"], "total_ms": res["total_ms"],
            }, default=str) + "\n")
            out.flush()

            mark = {"correct": "OK ", "incorrect": "NO ", "refused": "-- "}[verdict["verdict"]]
            tools = f" tools={res['n_tool_calls']}" if agent else ""
            if ver:
                tools += " " + {"verified": "V+", "derived": "V~", "unverified": "V!", "no_numbers": "V-"}[ver["status"]]
            print(f"[{i:3d}/{len(runnable)}] {mark} doc={'Y' if d_hit else 'n'} ev={'Y' if e_hit else 'n'}{tools}  "
                  f"{r.get('doc_name', '')[:28]:28s} {q[:70]}")

    n = totals["n"]
    lat = sorted(latencies)
    p50, p95 = lat[len(lat) // 2], lat[min(len(lat) - 1, int(len(lat) * 0.95))]
    pct = lambda x: f"{100 * x / n:.1f}%"  # noqa: E731
    print(f"\n=== {run_id} ===")
    print(f"questions        {n}")
    print(f"correct          {pct(totals['correct'])}   incorrect {pct(totals['incorrect'])}   "
          f"refused {pct(totals['refused'])}")
    print(f"doc hit@{args.k}       {pct(totals['doc_hit'])}")
    if totals["truncated"]:
        print(f"WARNING          {totals['truncated']} answers hit max_tokens and were cut off")
    print(f"evidence hit@{args.k}  {pct(totals['evidence_hit'])}")
    vline = ""
    if totals["v_checked"]:
        vc = totals["v_checked"]
        vp = lambda k: f"{100 * totals[k] / vc:.0f}%"  # noqa: E731
        vline = (f"verified {vp('v_verified')}, derived {vp('v_derived')}, unverified {vp('v_unverified')}, "
                 f"no numbers {vp('v_no_numbers')}")
        print(f"verification     {vline}  (of {vc} answered; {totals['v_retried']} got a fix round)")
        for st in ("verified", "derived", "unverified"):
            if totals[f"v_{st}"]:
                print(f"   {st:11s} {totals[f'v_{st}']:3d} answers, {totals[f'v_{st}_correct']} judged correct")
    print(f"latency p50/p95  {p50 / 1000:.1f}s / {p95 / 1000:.1f}s")
    print(f"cost             ${cost:.4f} answers (+${judge_cost:.4f} judging), ${cost / n:.5f} per question")
    print(f"details          {out_path.relative_to(ROOT)}")

    summary = RESULTS / "summary.md"
    if not summary.exists():
        summary.write_text(
            "# Eval results (FinanceBench, in-corpus subset)\n\n"
            "| Date | Run | n | Correct | Refused | Doc hit@k | Evidence hit@k | p50 / p95 s | $/question | Note |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n", encoding="utf-8")
    with summary.open("a", encoding="utf-8") as f:
        cfg = ("agent (search + facts + calc" + (")" if args.no_verify else " + verify)") if args.agent else args.mode) + (" + route" if args.route else "") + (f" + rerank({args.rerank.split('/')[-1]}, pool {args.pool})" if args.rerank else "")
        f.write(f"| {datetime.now():%Y-%m-%d} | {cfg}, k={args.k}, {args.model} | {n} | "
                f"{pct(totals['correct'])} | {pct(totals['refused'])} | {pct(totals['doc_hit'])} | "
                f"{pct(totals['evidence_hit'])} | {p50 / 1000:.1f} / {p95 / 1000:.1f} | "
                f"{cost / n:.5f} | {args.note}{' (' + vline + ')' if vline else ''} |\n")
    print(f"summary row      evals/results/summary.md")

    # CI gate: fail the build when quality drops below the thresholds.
    failures = []
    if args.fail_under is not None and totals["correct"] / n < args.fail_under:
        failures.append(f"correct {totals['correct']}/{n} is below {args.fail_under:.0%}")
    if args.max_unverified is not None and totals["v_unverified"] > args.max_unverified:
        failures.append(f"{totals['v_unverified']} answers have unsupported numbers (max {args.max_unverified})")
    if args.fail_under is not None or args.max_unverified is not None:
        print("GATE FAILED: " + "; ".join(failures) if failures else "GATE PASSED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
