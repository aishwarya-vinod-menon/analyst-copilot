"""Answer verification: every number in an answer must be traceable to the tools' outputs.

The agent's prompt says "every number must come from a tool result" and "do all arithmetic with the
calculator", but a prompt is guidance, not enforcement. This module checks it in code after the
answer is written:

    1. Extract every number from the answer (with $, %, x, million/billion, negatives in parentheses).
    2. Skip numbers that are labels, not claims: citations [S3]/[F2], years, dates, fiscal periods
       (FY2022, Q2), list markers and small counts.
    3. Match each remaining number against the numbers in the tool outputs (XBRL facts, calculator
       results, filing passages, the question), allowing for rounding and for unit changes
       ($66,608 million = $66.6 billion = 66,608,000,000).
    4. A number that matches nothing directly may still be a one-step calculation the model did in its
       head from facts or calculator results (a sum, difference, ratio, percentage or growth rate).
       That is accepted but labelled "derived", because the calculator wasn't used.
    5. Anything else is "unsupported": a number with no traceable source.

    status = "verified"   every number matched a tool output
             "derived"    no unsupported numbers, but some were computed in the model's head
             "unverified" at least one unsupported number
             "no_numbers" nothing to check (qualitative answer or refusal)

Run on a saved eval file to see how past answers would have fared:
    uv run python app/verify.py evals/results/<run>.jsonl
"""
from __future__ import annotations

import itertools
import json
import math
import re
import sys
from dataclasses import dataclass, field

SCALES = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mn": 1e6, "m": 1e6,
          "billion": 1e9, "bn": 1e9, "b": 1e9, "trillion": 1e12, "tn": 1e12, "t": 1e12}

# A number, optionally with a currency sign before it and a scale / unit word after it.
NUM_RE = re.compile(
    r"(?P<neg>\()?(?P<sign>[-−–])?(?P<cur>\$|USD\s?)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<pct>\s?%|\s?percent\b|\s?percentage points?\b|\s?bps\b|\s?basis points\b)?"
    r"(?P<x>(?-i:x)\b|×)?"
    r"(?:\s?(?P<scale>thousand|million|billion|trillion|mn|bn|tn|[kKmMbBtT])\b)?",
    re.IGNORECASE)

# Things that look like numbers but are labels: citations, fiscal periods, dates, item numbers.
LABEL_RE = re.compile(
    r"\[(?:[SF]\d+(?:\s*[,–-]\s*[SF]?\d+)*)\]"   # [S1], [F2], [S1, S3]
    r"|\b(?:FY|Q|H|CY)\s?'?\d{1,4}\b"             # FY2022, Q2, H1, FY'23
    r"|\b\d{4}-\d{2}-\d{2}\b"                     # 2022-12-31
    r"|\b(?:Item|Note|Part|Section|Level|Tier|Form)\s+\d+[A-Z]?\b"
    r"|\b10-[KQ]\b|\b8-K\b"
    r"|\b(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.?\s+\d{1,2}(?!\d)(?:,\s*\d{4})?",
    re.IGNORECASE)


@dataclass
class Num:
    text: str          # as written in the answer
    value: float       # as written, sign applied, before scale (e.g. 66.6 for "$66.6 billion")
    scale: float       # 1, 1e3, 1e6, 1e9 ...
    decimals: int      # decimals shown, for rounding tolerance
    kind: str          # "pct", "ratio", "money", "plain"


@dataclass
class Check:
    status: str
    checked: int = 0
    matched: list[str] = field(default_factory=list)
    derived: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"status": self.status, "checked": self.checked, "matched": self.matched,
                "derived": self.derived, "unsupported": self.unsupported}


def extract_numbers(text: str, skip_labels: bool = True) -> list[Num]:
    """Numbers stated in `text`. With skip_labels, drops years, periods, citations and small counts."""
    if skip_labels:
        text = LABEL_RE.sub(" ", text)
        text = re.sub(r"^\s*\d+[.)]\s", " ", text, flags=re.MULTILINE)   # "1. " list markers
    out = []
    for m in NUM_RE.finditer(text):
        raw = m.group("num")
        # Skip parts of identifiers like "0000012927-23-000007" or "bge-small-en-v1.5".
        before = text[max(0, m.start() - 1):m.start()]
        after = text[m.end("num"):m.end("num") + 1]
        if not m.group("cur") and (before.isalnum() or before in {"-", ".", "/", "_"}
                                   or after in {"-", "/", "_"} or after.isalpha() and not m.group(0)[len(raw):].strip()):
            continue
        value = float(raw.replace(",", ""))
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        if m.group("neg") or m.group("sign"):
            value = -value
        scale_word = (m.group("scale") or "").lower()
        # Single letters only count as scales right after a money amount ("$66.6B"), never alone.
        if len(scale_word) == 1 and not m.group("cur"):
            scale_word = ""
        scale = SCALES.get(scale_word, 1.0)
        unit = (m.group("pct") or "").strip().lower()
        if unit.startswith(("bps", "basis")):
            kind, value, decimals = "pct", value / 100, decimals + 2    # basis points -> percent
        elif unit:
            kind = "pct"
        elif m.group("x"):
            kind = "ratio"
        elif m.group("cur"):
            kind = "money"
        else:
            kind = "plain"
        if skip_labels and kind == "plain" and scale == 1.0:
            if decimals == 0 and "," not in raw and (abs(value) <= 10 or 1900 <= abs(value) <= 2100):
                continue   # small counts ("3 segments") and bare years
        out.append(Num(m.group(0).strip(), value, scale, decimals, kind))
    return out


def source_values(texts: list[str]) -> list[float]:
    """All numbers in tool outputs, at face value (no label skipping: a passage's '2022' is data too)."""
    vals = set()
    for t in texts:
        for n in extract_numbers(t, skip_labels=False):
            vals.add(n.value * n.scale)
    return [v for v in vals if v != 0]


def _close(a: float, s: float, tol: float) -> bool:
    return abs(a - s) <= tol


def _candidates(n: Num) -> list[tuple[float, float]]:
    """(value, tolerance) pairs the number could stand for, across the unit conventions filings use."""
    tol_unit = 0.5 * 10 ** (-n.decimals) if n.decimals else 0.5
    base = n.value * n.scale
    tol = tol_unit * n.scale + 1e-9 * abs(base)
    cands = [(base, tol)]
    # Amounts written without a scale may be in thousands/millions/billions of the source's units,
    # and amounts written with one may be compared to a source given in millions ("$66,608").
    for k in (1e3, 1e6, 1e9):
        cands += [(base * k, tol * k), (base / k, tol / k)]
    if n.kind in ("pct", "plain", "ratio"):
        cands += [(base / 100, tol / 100), (base * 100, tol * 100)]   # 5.26% vs a ratio 0.0526
    return cands


def _matches(n: Num, values: list[float]) -> bool:
    for c, tol in _candidates(n):
        for s in values:
            if _close(c, s, tol) or _close(abs(c), abs(s), tol):
                return True
    return False


def _derived(values: list[float], limit: int = 120) -> list[float]:
    """One-step results from key values: a+b, a-b, a/b, a/b*100, (a/b-1)*100."""
    vals = [v for v in values if v != 0][:limit]
    out = []
    for a, b in itertools.permutations(vals, 2):
        out += [a + b, a - b, a / b, a / b * 100, (a / b - 1) * 100]
    return [v for v in out if math.isfinite(v)]


def verify(answer: str, source_texts: list[str], key_values: list[float]) -> Check:
    """Check every number in `answer`.

    source_texts: all tool outputs (+ the question). key_values: exact figures from XBRL facts and
    calculator results, used for the one-step "derived" check (passage numbers are too many and too
    noisy for that; combining them would match almost anything).
    """
    nums = extract_numbers(answer)
    if not nums:
        return Check("no_numbers")
    values = source_values(source_texts) + list(key_values)
    derived_vals = None
    check = Check("verified", checked=len(nums))
    for n in nums:
        if _matches(n, values):
            check.matched.append(n.text)
            continue
        if derived_vals is None:
            derived_vals = _derived(key_values)
        if _matches(n, derived_vals):
            check.derived.append(n.text)
        else:
            check.unsupported.append(n.text)
    if check.unsupported:
        check.status = "unverified"
    elif check.derived:
        check.status = "derived"
    return check


def feedback(check: Check) -> str:
    """The message sent back to the agent when its answer has unsupported numbers."""
    items = ", ".join(f'"{u}"' for u in check.unsupported[:12])
    return (f"Verification check: these numbers in your answer do not match any tool result or "
            f"calculator output: {items}. For each one, either support it with a tool call (use "
            f"calculate for any arithmetic) or remove it. If one of them is part of a date or a name rather "
            f"than a figure, leave it as is. Then reply with ONLY the complete corrected answer, written "
            f"for the original question: do not mention this check or what you changed.")


def _main(path: str) -> int:
    """Re-check a saved eval file (offline: uses the stored tool outputs, which are truncated to
    300 characters, so passage-sourced numbers may show as unsupported more often than live)."""
    from collections import Counter
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    stats = Counter()
    for i, r in enumerate(rows, 1):
        texts = [r["question"]] + [c.get("output", "") for c in r.get("tool_calls") or []]
        keys = [float(f["value"]) for f in r.get("facts") or []]
        keys += [float(c["output"].split("=")[-1].replace(",", ""))
                 for c in r.get("tool_calls") or [] if c["tool"] == "calculate" and "=" in c["output"]
                 and re.fullmatch(r"\s*-?[\d,.]+(e[+-]?\d+)?\s*", c["output"].split("=")[-1])]
        ch = verify(r["predicted"], texts, keys)
        stats[ch.status] += 1
        stats[f"{ch.status}|{r['verdict']}"] += 1
        if ch.unsupported:
            print(f"Q{i:<3} {r['verdict']:9s} unsupported: {', '.join(ch.unsupported[:6])}")
    n = len(rows)
    print()
    for s in ("verified", "derived", "unverified", "no_numbers"):
        print(f"{s:11s} {stats[s]:3d} ({100 * stats[s] / n:.0f}%)   correct among them: {stats[s + '|correct']}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1]))
