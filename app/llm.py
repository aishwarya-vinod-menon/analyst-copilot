"""Thin wrapper around the Claude API: one call, with token usage, cost and latency recorded.

Every LLM call in the project goes through `complete()`, so cost and latency are tracked the
same way everywhere (answers, judges, later the agent).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

import anthropic  # noqa: E402  (imported after .env is loaded so it finds ANTHROPIC_API_KEY)

# USD per million tokens (input, output). From the Claude models overview page, Dec 2026.
# Haiku is listed as "from" these prices; treat costs as estimates and check the Console.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
DEFAULT_MODEL = "claude-haiku-5-5"

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=4)  # retries rate limits / overloads with backoff
    return _client


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    stop_reason: str = ""   # "max_tokens" means the reply was cut off


def cost_of(model: str, input_tokens: int, output_tokens: int) -> float:
    p_in, p_out = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * p_in + output_tokens * p_out) / 1_000_000


def complete(prompt: str, system: str = "", model: str = DEFAULT_MODEL,
             max_tokens: int = 4000) -> LLMResult:
    """Newer Claude models think (reason internally) before answering, and those hidden thinking
    tokens count toward max_tokens. Keep max_tokens generous or the visible answer gets cut off."""
    start = time.perf_counter()
    resp = client().messages.create(
        model=model,
        max_tokens=max_tokens,
        **({"system": system} if system else {}),
        messages=[{"role": "user", "content": prompt}],
    )
    latency_ms = int((time.perf_counter() - start) * 1000)
    text = "".join(block.text for block in resp.content if block.type == "text")
    u = resp.usage
    return LLMResult(
        text=text,
        model=model,
        input_tokens=u.input_tokens,
        output_tokens=u.output_tokens,
        cost_usd=cost_of(model, u.input_tokens, u.output_tokens),
        latency_ms=latency_ms,
        stop_reason=resp.stop_reason or "",
    )


@dataclass
class ChatResult:
    response: object          # the raw API response (content blocks, stop_reason)
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int


def chat(messages: list, system: str = "", tools: list | None = None, model: str = DEFAULT_MODEL,
         max_tokens: int = 4000) -> ChatResult:
    """One turn of a multi-turn conversation, optionally with tools (used by the agent)."""
    start = time.perf_counter()
    kwargs = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system:
        kwargs["system"] = system
    if tools:
        kwargs["tools"] = tools
    resp = client().messages.create(**kwargs)
    u = resp.usage
    return ChatResult(resp, u.input_tokens, u.output_tokens, cost_of(model, u.input_tokens, u.output_tokens),
                      int((time.perf_counter() - start) * 1000))
