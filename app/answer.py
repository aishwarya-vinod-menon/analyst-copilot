"""Answer a question from the filings: retrieve chunks, then have Claude answer with citations.

This is the naive-RAG baseline: one retrieval, one LLM call, no agent and no tools yet.

Usage (from the project root):
    uv run python app/answer.py "What was Microsoft's total revenue in fiscal 2025?"
    uv run python app/answer.py "How much did Walmart spend on capex in FY2024?" --mode hybrid --k 8
    uv run python app/answer.py "..." --model claude-sonnet-5-5
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ingest"))

from llm import DEFAULT_MODEL, complete  # noqa: E402
from router import Route, Router  # noqa: E402
from rerank import DEFAULT_RERANKER, rerank  # noqa: E402
from load_db import connect, load_model  # noqa: E402
from search import hybrid_search, keyword_search, vector_search  # noqa: E402

REFUSAL = "INSUFFICIENT EVIDENCE"

SYSTEM = f"""You are a careful financial analyst answering questions about US public companies
using excerpts from their SEC filings (10-K and 10-Q).

Rules:
- Use ONLY the numbered sources provided. Do not use outside knowledge.
- Cite every fact and number with its source number in square brackets, e.g. [2] or [1][4].
- Copy numbers exactly as written in the sources, including units (millions, billions, %).
- If a calculation is needed (a ratio, growth rate, margin), show the formula and the inputs.
- Make sure the company and the fiscal period in your answer match the question.
- If the sources do not contain enough information to answer, reply with exactly
  "{REFUSAL}" followed by one sentence on what is missing. Do not guess.
- Be concise: the answer first, then at most a few sentences of support."""


def retrieve(conn, model, question: str, k: int, mode: str, ticker: str | None = None,
             route: Route | None = None):
    f = {"ticker": ticker}
    if route is not None:
        f |= {"tickers": route.tickers or None, "accessions": route.accessions}
    if mode == "vector":
        rows = vector_search(conn, model, question, k, **f)
    elif mode == "keyword":
        rows = keyword_search(conn, question, k, **f)
    else:
        rows = hybrid_search(conn, model, question, k, **f)
    keys = ["chunk_id", "ticker", "form", "period", "section", "subsection", "is_table", "text", "score"]
    return [dict(zip(keys, r)) for r in rows]


def build_prompt(question: str, sources: list[dict]) -> str:
    parts = []
    for i, s in enumerate(sources, 1):
        where = s["section"] + (f" > {s['subsection']}" if s.get("subsection") else "")
        parts.append(f"[{i}] {s['ticker']} {s['form']}, period ending {s['period']}. {where}\n{s['text']}")
    joined = "\n\n---\n\n".join(parts)
    return f"Sources:\n\n{joined}\n\n---\n\nQuestion: {question}"


def answer(question: str, conn, embed_model, k: int = 8, mode: str = "vector",
           llm_model: str = DEFAULT_MODEL, ticker: str | None = None,
           router: Router | None = None, reranker: str | None = None, pool: int = 50) -> dict:
    """reranker: None = use search ranking as is; a model name = retrieve `pool` candidates,
    then keep the k the cross-encoder ranks highest."""
    t0 = time.perf_counter()
    route = router.route(question) if router else None
    if reranker:
        candidates = retrieve(conn, embed_model, question, pool, mode, ticker, route)
        t1 = time.perf_counter()
        sources = rerank(question, candidates, k, reranker)
        rerank_ms = int((time.perf_counter() - t1) * 1000)
    else:
        sources = retrieve(conn, embed_model, question, k, mode, ticker, route)
        rerank_ms = 0
    retrieval_ms = int((time.perf_counter() - t0) * 1000)

    result = complete(build_prompt(question, sources), system=SYSTEM, model=llm_model, max_tokens=4000)
    cited = sorted({int(n) for n in re.findall(r"\[(\d+)\]", result.text) if 0 < int(n) <= len(sources)})

    return {
        "question": question,
        "answer": result.text.strip(),
        "refused": result.text.strip().upper().startswith(REFUSAL),
        "cited": cited,
        "sources": [{k_: v for k_, v in s.items() if k_ != "text"} | {"text": s["text"][:2000]} for s in sources],
        "model": llm_model,
        "mode": mode,
        "k": k,
        "route": route.describe() if route else "off",
        "reranker": reranker or "off",
        "rerank_ms": rerank_ms,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "truncated": result.stop_reason == "max_tokens",
        "cost_usd": result.cost_usd,
        "retrieval_ms": retrieval_ms,
        "llm_ms": result.latency_ms,
        "total_ms": retrieval_ms + result.latency_ms,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question")
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--mode", choices=["vector", "keyword", "hybrid"], default="vector")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--ticker")
    ap.add_argument("--no-route", action="store_true", help="skip the company/period router")
    ap.add_argument("--rerank", nargs="?", const=DEFAULT_RERANKER, default=None, metavar="MODEL",
                    help=f"rerank a wider pool with a cross-encoder (default model {DEFAULT_RERANKER})")
    ap.add_argument("--pool", type=int, default=50, help="candidates retrieved before reranking")
    args = ap.parse_args()

    conn = connect()
    embed_model = load_model()
    router = None if args.no_route else Router(conn)
    out = answer(args.question, conn, embed_model, args.k, args.mode, args.model, args.ticker, router,
                 args.rerank, args.pool)
    print(f"\nRoute: {out['route']}   Reranker: {out['reranker']}")

    print("\n" + out["answer"] + "\n")
    print("Sources:")
    for i, s in enumerate(out["sources"], 1):
        mark = "*" if i in out["cited"] else " "
        where = s["section"] + (f" > {s['subsection']}" if s.get("subsection") else "")
        print(f" {mark}[{i}] {s['ticker']} {s['form']} {s['period']}  {where[:90]}")
    print(f"\n(* = cited)  {out['input_tokens']:,} in / {out['output_tokens']:,} out tokens, "
          f"~${out['cost_usd']:.4f}, retrieval {out['retrieval_ms']} ms (rerank {out['rerank_ms']} ms), LLM {out['llm_ms']} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
