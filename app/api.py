"""HTTP API for the Analyst Copilot agent.

Run (from the project folder):
    uv run uvicorn app.api:app --reload
Then open http://127.0.0.1:8000/docs to try it in the browser.

Endpoints:
    POST /ask      question in, answer + citations + agent steps + verification + cost out
    GET  /health   is the database reachable, how much data is loaded, is the Claude key set

Design notes:
- The embedding model (~130 MB) loads ONCE at startup and is shared by all requests; loading it per
  request would add seconds to every question.
- Each request gets its own database connection and its own Agent. The agent keeps per-question
  state (citation labels, tool outputs), so sharing one across requests would mix answers up.
- Endpoints are plain `def`, not `async def`: the agent's work is blocking (database, model, Claude
  API), and FastAPI runs plain functions in a thread pool so one slow question doesn't block others.
- If API_TOKEN is set in .env, /ask requires the header "Authorization: Bearer <API_TOKEN>". Leave it
  unset locally; set it before deploying, so strangers can't spend your Claude credit.
"""
from __future__ import annotations

import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ingest"))

from agent import Agent  # noqa: E402
from llm import DEFAULT_MODEL, PRICES  # noqa: E402
from load_db import connect, load_model  # noqa: E402

STATE: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    STATE["embed_model"] = load_model()
    STATE["started"] = time.time()
    yield
    STATE.clear()


app = FastAPI(
    title="Analyst Copilot API",
    description="Answers questions about US public companies from SEC 10-K/10-Q filings and XBRL "
                "facts. Every figure is cited and checked against the tool outputs it came from.",
    version="0.4.0",
    lifespan=lifespan,
)


# ---------- request / response shapes (these also generate the /docs page) ----------

class AskRequest(BaseModel):
    question: str = Field(..., min_length=5, max_length=1000,
                          examples=["Does Boeing have an improving gross margin profile as of FY2022?"])
    model: str = Field(DEFAULT_MODEL, description="Claude model id")
    verify: bool = Field(True, description="check every number in the answer against tool outputs")


class FactCitation(BaseModel):
    label: str
    ticker: str
    metric: str
    fiscal_year: int | None = None
    quarter: int | None = None
    value: float
    unit: str | None = None
    concept: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    form: str | None = None
    accession: str | None = None
    filed: str | None = None
    filing_url: str | None = None


class PassageCitation(BaseModel):
    label: str
    ticker: str
    form: str
    period: str | None = None
    section: str | None = None
    snippet: str
    filing_url: str | None = None


class Step(BaseModel):
    tool: str
    input: dict
    output: str


class Verification(BaseModel):
    status: str = Field(..., description="verified | derived | unverified | no_numbers")
    checked: int
    derived: list[str]
    unsupported: list[str]
    fixed_after_feedback: bool


class Usage(BaseModel):
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int


class AskResponse(BaseModel):
    question: str
    answer: str
    refused: bool
    facts: list[FactCitation]
    passages: list[PassageCitation]
    steps: list[Step]
    verification: Verification | None
    usage: Usage
    model: str


# ---------- helpers ----------

def require_token(authorization: str | None = Header(default=None)) -> None:
    token = os.getenv("API_TOKEN")
    if token and authorization != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="Missing or wrong API token")


def _filing_urls(conn, accessions: set[str]) -> dict[str, str]:
    """Filing links for the cited accessions, from the documents table."""
    if not accessions:
        return {}
    rows = conn.execute("SELECT accession, url FROM documents WHERE accession = ANY(%s)",
                        [list(accessions)]).fetchall()
    return {acc: url for acc, url in rows if url}


def _accession_of(chunk_id: str) -> str:
    """Chunk ids start with the accession without dashes: 000001292723000007-0042."""
    a = chunk_id.split("-")[0]
    return f"{a[:10]}-{a[10:12]}-{a[12:]}" if len(a) == 18 and a.isdigit() else a


# ---------- endpoints ----------

@app.get("/health")
def health() -> dict:
    try:
        conn = connect()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database unreachable: {type(e).__name__}. "
                                                    "Is Docker running and the pgvector container started?")
    try:
        counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("documents", "chunks", "facts")}
    finally:
        conn.close()
    return {"status": "ok", "database": counts,
            "embedding_model_loaded": "embed_model" in STATE,
            "claude_key_set": bool(os.getenv("ANTHROPIC_API_KEY")),
            "auth_required": bool(os.getenv("API_TOKEN")),
            "uptime_s": int(time.time() - STATE.get("started", time.time()))}


@app.post("/ask", response_model=AskResponse, dependencies=[Depends(require_token)])
def ask(req: AskRequest) -> AskResponse:
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY is not set on the server")
    if req.model not in PRICES:
        raise HTTPException(status_code=400, detail=f"Unknown model. Choose one of: {sorted(PRICES)}")
    try:
        conn = connect()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database unreachable: {type(e).__name__}")

    try:
        agent = Agent(conn, STATE["embed_model"], req.model, verify=req.verify)
        try:
            out = agent.run(req.question)
        except Exception as e:
            # Claude API failures (rate limit, overloaded, bad key) surface as a 502: the problem is
            # upstream, not in the request.
            name = type(e).__name__
            if "anthropic" in type(e).__module__:
                raise HTTPException(status_code=502, detail=f"Claude API error: {name}: {str(e)[:200]}")
            raise

        accessions = {f["accession"] for f in agent.facts if f.get("accession")}
        accessions |= {_accession_of(p["chunk_id"]) for p in agent.passages}
        urls = _filing_urls(conn, accessions)
    finally:
        conn.close()

    facts = [FactCitation(
        label=f["label"], ticker=f["ticker"], metric=f.get("metric", ""), fiscal_year=f.get("fiscal_year"),
        quarter=f.get("quarter"), value=float(f["value"]), unit=f.get("unit"), concept=f.get("concept"),
        period_start=f.get("period_start"), period_end=f.get("period_end"), form=f.get("form"),
        accession=f.get("accession"), filed=f.get("filed"), filing_url=urls.get(f.get("accession")),
    ) for f in agent.facts]
    passages = [PassageCitation(
        label=p["label"], ticker=p["ticker"], form=p["form"], period=str(p["period"]) if p.get("period") else None,
        section=" > ".join(x for x in (p.get("section"), p.get("subsection")) if x) or None,
        snippet=p["text"][:600], filing_url=urls.get(_accession_of(p["chunk_id"])),
    ) for p in agent.passages]
    v = out.get("verification")
    return AskResponse(
        question=req.question,
        answer=out["answer"],
        refused=out["refused"],
        facts=facts,
        passages=passages,
        steps=[Step(tool=c["tool"], input=c["input"], output=c["output"]) for c in out["tool_calls"]],
        verification=Verification(
            status=v["status"], checked=v["checked"], derived=v["derived"], unsupported=v["unsupported"],
            fixed_after_feedback=v["first_status"] == "unverified" and v["status"] != "unverified",
        ) if v else None,
        usage=Usage(tool_calls=out["n_tool_calls"], input_tokens=out["input_tokens"],
                    output_tokens=out["output_tokens"], cost_usd=round(out["cost_usd"], 6),
                    latency_ms=out["total_ms"]),
        model=out["model"],
    )
