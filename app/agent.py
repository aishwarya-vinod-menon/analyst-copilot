"""The analyst agent: Claude decides which tools to use, calls them (possibly several times), and
answers with citations to filing passages [S#] and XBRL facts [F#].

Tools:
    search_filings        router + vector search over the 10-K/10-Q chunks (explanations, narrative)
    get_financial_fact    exact figures from XBRL (revenue, capex, inventory...)
    find_xbrl_concepts    find the XBRL concept name for an unusual line item
    calculate             safe arithmetic, so the model never does math in its head

Why an agent: in Phase 2 most remaining failures needed several numbers combined (margins, ratios,
CAGR). One retrieval can't reliably surface every table needed; tools can fetch each number exactly.

Usage (from the project root):
    uv run python app/agent.py "Does Boeing have an improving gross margin profile as of FY2022?"
    uv run python app/agent.py "What is Coca Cola's FY2022 dividend payout ratio?" --verbose
"""

from __future__ import annotations

import argparse
import ast
import json
import operator
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ingest"))

from facts import METRICS, fmt, lookup, search_concepts  # noqa: E402
from llm import DEFAULT_MODEL, chat  # noqa: E402
from router import Route, Router  # noqa: E402
from search import vector_search  # noqa: E402
from verify import feedback, verify  # noqa: E402

REFUSAL = "INSUFFICIENT EVIDENCE"
MAX_STEPS = 8
FIX_STEPS = 4      # extra rounds the agent gets to fix numbers the verification check couldn't trace

SYSTEM = f"""You are a careful financial analyst answering questions about US public companies from
their SEC filings, using tools.

How to work:
- For exact figures (revenue, costs, cash flows, balance sheet items), call get_financial_fact first:
  it returns the number exactly as the company tagged it. Look up each number you need separately,
  including prior years for comparisons.
- When comparing years, set as_reported_in to the LATEST fiscal year in the comparison on every
  lookup, so all figures come from the same filing (prior years then include any restatements).
- For explanations, drivers, risks, segments, legal matters or anything qualitative, call
  search_filings. Write a specific search query, and pass the ticker and fiscal year.
- If a metric is not in get_financial_fact's list, try find_xbrl_concepts, then search_filings.
- Do ALL arithmetic with the calculate tool (margins, ratios, growth rates, differences). Never
  compute in your head.
- If XBRL and the filing text disagree (for example a fact of 0 while the text shows an amount),
  the filing text wins; say so briefly.
- If a figure the question depends on is still missing after one search, search again with
  different wording (for example the exact phrase a 10-K would use, such as "accounted for
  approximately 40% of our revenues") before answering without it.
- Stop calling tools once you have what you need.

Answering rules:
- Every number in your answer must come from a tool result. Cite filing passages as [S1], [S2]...
  and XBRL facts as [F1], [F2]... exactly as labelled in the tool results.
- Show calculations as: formula, inputs, result.
- You may use general financial knowledge to INTERPRET results (for example, that gross margin is
  not a meaningful metric for a bank or card issuer, or what a quick ratio indicates), but never to
  supply numbers.
- Make sure the company and fiscal period match the question.
- If the tools do not provide enough information, reply with exactly "{REFUSAL}" followed by one
  sentence on what is missing.
- For yes/no or judgment questions ("is liquidity healthy?", "is it capital-intensive?"), give a
  clear verdict in the first sentence, judged against the conventional benchmark (for example a
  quick ratio below 1.0x is not healthy). Caveats may add context afterwards but must not reverse
  or blur that verdict.
- If the question can be read two ways, answer the more likely reading first and mention the other
  in one line.
- Be concise: the answer first, then brief support."""

TOOLS = [
    {
        "name": "search_filings",
        "description": "Search the company's 10-K and 10-Q filings for passages. Use for explanations, "
                       "drivers, risks, segment details, legal matters, customers, and any text. "
                       "Returns up to 8 passages labelled S1, S2...",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for, in plain words."},
                "ticker": {"type": "string", "description": "Company ticker, e.g. MSFT. Recommended."},
                "fiscal_year": {"type": "integer", "description": "Fiscal year, e.g. 2022. Optional."},
                "quarter": {"type": "integer", "description": "Fiscal quarter 1-3 for 10-Q filings. Optional."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_financial_fact",
        "description": "Exact figure from the company's XBRL financial data for one fiscal year (or quarter). "
                       f"metric is one of: {', '.join(METRICS)}; or an exact us-gaap concept name from "
                       "find_xbrl_concepts. Flows (revenue, capex...) cover the period; balances (cash, "
                       "inventory...) are the value at period end. Returns one fact labelled F1, F2...",
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "metric": {"type": "string"},
                "fiscal_year": {"type": "integer"},
                "quarter": {"type": "integer", "description": "1-3 for a fiscal quarter; omit for the full year."},
                "as_reported_in": {"type": "integer",
                                   "description": "Annual figures only: take the value as shown in this later "
                                                  "fiscal year's 10-K (includes restatements). For comparisons, "
                                                  "use the latest year being compared."},
            },
            "required": ["ticker", "metric", "fiscal_year"],
        },
    },
    {
        "name": "find_xbrl_concepts",
        "description": "Find XBRL concept names whose label contains the given words (e.g. 'restructuring', "
                       "'short-term investments'), to use as metric in get_financial_fact.",
        "input_schema": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}, "text": {"type": "string"}},
            "required": ["ticker", "text"],
        },
    },
    {
        "name": "calculate",
        "description": "Evaluate an arithmetic expression with + - * / ** and parentheses, "
                       "e.g. '(3502 / 66608) * 100'. Use for every calculation.",
        "input_schema": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
        },
    },
]

# ------------------------------------------------------------------------------- calculator

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}


def safe_eval(expression: str) -> float:
    """Arithmetic only: numbers, + - * / ** %, parentheses. Anything else is rejected."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        raise ValueError(f"unsupported expression element: {type(node).__name__}")
    return ev(ast.parse(expression.replace(",", "").replace("$", ""), mode="eval"))


# ------------------------------------------------------------------------------- agent

class Agent:
    def __init__(self, conn, embed_model, model: str = DEFAULT_MODEL, k: int = 8, verify: bool = True):
        self.conn, self.embed_model, self.model, self.k = conn, embed_model, model, k
        self.verify = verify
        self.router = Router(conn)

    # Each run keeps its own registry of sources so citations can be resolved and evaluated.
    def _reset(self):
        self.passages: list[dict] = []
        self.facts: list[dict] = []
        self.calls: list[dict] = []
        self.tool_texts: list[str] = []     # full tool outputs, for answer verification
        self.key_values: list[float] = []   # exact figures (XBRL facts, calculator results)
        self.usage = {"in": 0, "out": 0, "cost": 0.0, "llm_ms": 0, "tool_ms": 0}

    def _search(self, query: str, ticker: str | None = None, fiscal_year: int | None = None,
                quarter: int | None = None) -> str:
        # Explicit arguments take priority; otherwise the router reads them from the query.
        text = query + (f" {ticker}" if ticker else "") + (
            f" Q{quarter} FY{fiscal_year}" if quarter and fiscal_year else (f" FY{fiscal_year}" if fiscal_year else ""))
        route: Route = self.router.route(text)
        rows = vector_search(self.conn, self.embed_model, query, self.k,
                             tickers=route.tickers or None, accessions=route.accessions)
        if not rows:
            return "No passages found."
        out = []
        for r in rows:
            chunk_id, tk, form, period, section, sub, is_table, body, score = r
            if any(p["chunk_id"] == chunk_id for p in self.passages):
                label = next(p["label"] for p in self.passages if p["chunk_id"] == chunk_id)
            else:
                label = f"S{len(self.passages) + 1}"
                self.passages.append({"label": label, "chunk_id": chunk_id, "ticker": tk, "form": form,
                                      "period": str(period), "section": section, "subsection": sub,
                                      "text": body})
            where = section + (f" > {sub}" if sub else "")
            out.append(f"[{label}] {tk} {form}, period ending {period}. {where}\n{body}")
        return f"Search route: {route.describe()}\n\n" + "\n\n---\n\n".join(out)

    def _fact(self, ticker: str, metric: str, fiscal_year: int, quarter: int | None = None,
              as_reported_in: int | None = None) -> str:
        r = lookup(self.conn, ticker, metric, int(fiscal_year), quarter, as_reported_in=as_reported_in)
        if not r:
            return (f"No XBRL fact found for {ticker} {metric} FY{fiscal_year}" + (f" Q{quarter}" if quarter else "")
                    + ". Try find_xbrl_concepts or search_filings.")
        label = f"F{len(self.facts) + 1}"
        record = {k: (v if isinstance(v, (int, float)) or v is None else str(v)) for k, v in r.items()}
        record["concept_label"] = record.pop("label")   # keep our citation label distinct
        self.facts.append({**record, "label": label})
        self.key_values.append(float(r["value"]))
        span = f"{r['period_start']} to {r['period_end']}" if r["period_start"] else f"at {r['period_end']}"
        return (f"[{label}] {r['ticker']} {metric} FY{fiscal_year}" + (f" Q{quarter}" if quarter else "")
                + f" = {fmt(r['value'], r['unit'])} (raw value {r['value']:,.4f} {r['unit']}; "
                f"concept {r['concept']}; {span}; from {r['form']} filed {r['filed']}; basis: {r['basis']})"
                + ("\nWARNING: this value is exactly 0. Companies sometimes tag 0 under one concept while "
                   "reporting the amount under another or only in the text. Check with search_filings "
                   "(or another concept) before relying on it; if the filing text shows an amount, use that."
                   if r["value"] == 0 else ""))

    def _concepts(self, ticker: str, text: str) -> str:
        rows = search_concepts(self.conn, ticker, text, limit=10)
        if not rows:
            return "No matching concepts."
        return "\n".join(f"{c} ({n} facts, latest {latest}): {label}" for c, label, n, latest in rows)

    def _run_tool(self, name: str, args: dict) -> str:
        try:
            if name == "search_filings":
                return self._search(**args)
            if name == "get_financial_fact":
                return self._fact(**args)
            if name == "find_xbrl_concepts":
                return self._concepts(**args)
            if name == "calculate":
                value = safe_eval(args["expression"])
                self.key_values.append(float(value))
                return f"{args['expression']} = {value:,.6g}"
            return f"Unknown tool {name}"
        except Exception as e:  # tool errors go back to the model, which can correct itself
            return f"Tool error: {e}"

    def _loop(self, messages: list, max_steps: int, verbose: bool) -> tuple[str, str]:
        """Call Claude, run the tools it asks for, repeat. Returns (final text, stop reason)."""
        u = self.usage
        for _ in range(max_steps):
            res = chat(messages, system=SYSTEM, tools=TOOLS, model=self.model)
            u["in"] += res.input_tokens
            u["out"] += res.output_tokens
            u["cost"] += res.cost_usd
            u["llm_ms"] += res.latency_ms
            resp = res.response
            # Keep the assistant turn exactly as returned (including thinking blocks).
            messages.append({"role": "assistant", "content": resp.content})
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not tool_uses:
                return "".join(b.text for b in resp.content if b.type == "text").strip(), resp.stop_reason
            results = []
            for tu in tool_uses:
                t0 = time.perf_counter()
                output = self._run_tool(tu.name, dict(tu.input))
                u["tool_ms"] += int((time.perf_counter() - t0) * 1000)
                self.calls.append({"tool": tu.name, "input": dict(tu.input), "output": output[:300]})
                self.tool_texts.append(output)
                if verbose:
                    print(f"  -> {tu.name}({json.dumps(dict(tu.input))})\n     {output[:200]}")
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": output})
            messages.append({"role": "user", "content": results})
        return "", "max_steps"

    def _check(self, question: str, text: str):
        return verify(text, [question] + self.tool_texts, self.key_values)

    def run(self, question: str, verbose: bool = False) -> dict:
        self._reset()
        messages = [{"role": "user", "content": question}]
        final_text, stopped = self._loop(messages, MAX_STEPS, verbose)
        if not final_text:
            final_text = f"{REFUSAL}: the agent did not reach an answer within {MAX_STEPS} steps."
        refused = final_text.upper().startswith(REFUSAL)

        # Verification: every number in the answer must trace back to a tool output. If some don't,
        # tell the agent which ones and give it a few rounds to support or remove them.
        verification, first_status = None, None
        if self.verify and not refused:
            check = self._check(question, final_text)
            first_status = check.status
            if check.status == "unverified" and stopped != "max_steps":
                if verbose:
                    print(f"  !! verification: unsupported {check.unsupported} -> asking the agent to fix")
                messages.append({"role": "user", "content": feedback(check)})
                fixed, fixed_stop = self._loop(messages, FIX_STEPS, verbose)
                if fixed and not fixed.upper().startswith(REFUSAL):
                    final_text, stopped = fixed, fixed_stop
                    check = self._check(question, final_text)
            verification = {**check.as_dict(), "first_status": first_status}

        u = self.usage
        # Retrieved chunks, in the shape the eval expects (sources with chunk_id and text).
        sources = [{"chunk_id": p["chunk_id"], "ticker": p["ticker"], "form": p["form"], "period": p["period"],
                    "section": p["section"], "subsection": p["subsection"], "is_table": None,
                    "text": p["text"][:2000], "score": None} for p in self.passages]
        return {
            "question": question,
            "answer": final_text,
            "refused": final_text.upper().startswith(REFUSAL),
            "verification": verification,
            "cited": [],
            "sources": sources,
            "facts": self.facts,
            "tool_calls": self.calls,
            "n_tool_calls": len(self.calls),
            "stopped": stopped,
            "model": self.model,
            "mode": "agent",
            "k": self.k,
            "route": "agent",
            "input_tokens": u["in"],
            "output_tokens": u["out"],
            "truncated": stopped == "max_tokens",
            "cost_usd": u["cost"],
            "retrieval_ms": u["tool_ms"],
            "llm_ms": u["llm_ms"],
            "total_ms": u["tool_ms"] + u["llm_ms"],
        }


def main() -> int:
    from load_db import connect, load_model

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--verbose", action="store_true", help="print each tool call")
    ap.add_argument("--no-verify", action="store_true", help="skip the answer verification check")
    args = ap.parse_args()

    agent = Agent(connect(), load_model(), args.model, verify=not args.no_verify)
    out = agent.run(args.question, verbose=args.verbose)
    print("\n" + out["answer"] + "\n")
    for f in out["facts"]:
        print(f" [{f['label']}] {f['ticker']} {f['metric']} FY{f['fiscal_year']}: {fmt(float(f['value']), f['unit'])} "
              f"({f['form']} {f['accession']})")
    for p in out["sources"]:
        label = next(x["label"] for x in agent.passages if x["chunk_id"] == p["chunk_id"])
        print(f" [{label}] {p['ticker']} {p['form']} {p['period']}  {p['section'][:80]}")
    v = out["verification"]
    if v:
        note = {"verified": "every number traced to a tool result",
                "derived": f"some numbers computed without the calculator: {', '.join(v['derived'])}",
                "unverified": f"UNSUPPORTED numbers: {', '.join(v['unsupported'])}",
                "no_numbers": "no numbers to check"}[v["status"]]
        retried = " (after one fix round)" if v["first_status"] == "unverified" else ""
        print(f"\nVerification: {v['status']}{retried}: {note}")
    print(f"\n{out['n_tool_calls']} tool calls, {out['input_tokens']:,} in / {out['output_tokens']:,} out tokens, "
          f"~${out['cost_usd']:.4f}, {out['total_ms'] / 1000:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
