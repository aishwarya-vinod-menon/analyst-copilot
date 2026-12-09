"""Turn downloaded EDGAR filings (HTML) into clean, section-aware chunks.

Usage (from the project root):
    uv run python ingest/parse_filings.py                 # every filing in data/manifest.jsonl
    uv run python ingest/parse_filings.py --tickers MSFT  # just one company
    uv run python ingest/parse_filings.py --force         # re-parse even if chunks exist

What it does for each filing:
    1. Strips scripts, styles and hidden XBRL header data.
    2. Walks the document in reading order, keeping paragraphs and tables apart.
    3. Detects section headings ("ITEM 7. MANAGEMENT'S DISCUSSION ...") and tracks PART I/II
       so 10-Q items (which reuse numbers across parts) stay distinct.
    4. Converts tables to markdown, merging the "$" and ")" cells that filings split apart.
    5. Groups paragraphs into ~600-token chunks with a small overlap; tables become their own
       chunks and are never cut in half (very large tables are split by rows, header repeated).
    6. Writes data/chunks/<TICKER>/<ACCESSION>.jsonl, one JSON object per chunk.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import warnings
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
MANIFEST = DATA / "manifest.jsonl"
CHUNKS = DATA / "chunks"

TARGET_CHARS = 2400      # ~600 tokens of English prose
OVERLAP_CHARS = 300      # carry the end of one chunk into the next
MAX_TABLE_CHARS = 6000   # split tables larger than this by rows

ITEM_RE = re.compile(r"^item\s+(\d{1,2}[a-c]?)\s*[.:\-—–]?\s*(.*)$", re.IGNORECASE)
PART_RE = re.compile(r"^part\s+(iv|iii|ii|i)\b\.?\s*(.*)$", re.IGNORECASE)
PAGE_NUM_RE = re.compile(r"^(page\s+)?\d{1,3}$", re.IGNORECASE)

BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "center", "blockquote"}


# --------------------------------------------------------------------------- HTML -> blocks

def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def table_to_rows(table: Tag) -> list[list[str]]:
    rows = []
    for tr in table.find_all("tr"):
        cells = [
            re.sub(r"([$(])\s+", r"\1", clean_text(td.get_text(" ")))
            for td in tr.find_all(["td", "th"])
        ]
        merged: list[str] = []
        for c in cells:
            if not c:
                continue
            if merged and c in {")", "%", ")%", "%)"}:
                merged[-1] += c
            elif merged and merged[-1] in {"$", "(", "$(", "($"}:
                merged[-1] += c
            else:
                merged.append(c)
        if merged:
            rows.append(merged)
    return rows


def rows_to_markdown(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(padded[0]) + " |", "|" + " --- |" * width]
    lines += ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join(lines)


def is_layout_table(rows: list[list[str]]) -> bool:
    """Tables used only for page headers or formatting, not data."""
    if not rows:
        return True
    text = " ".join(" ".join(r) for r in rows)
    if len(rows) <= 2 and not re.search(r"\d{2,}", text):
        return True
    return False


def iter_blocks(soup: BeautifulSoup):
    """Yield ("text", str) and ("table", rows) in reading order."""
    body = soup.body or soup

    def walk(node: Tag):
        for child in node.children:
            if isinstance(child, NavigableString):
                continue
            if not isinstance(child, Tag):
                continue
            if child.name == "table":
                rows = table_to_rows(child)
                if not is_layout_table(rows):
                    yield ("table", rows)
                else:
                    t = clean_text(child.get_text(" "))
                    if t:
                        yield ("text", t)
                continue
            if child.name in BLOCK_TAGS and not child.find(list(BLOCK_TAGS) + ["table"]):
                t = clean_text(child.get_text(""))
                if t:
                    yield ("text", t)
                continue
            yield from walk(child)

    yield from walk(body)


# --------------------------------------------------------------------------- positioned layouts
# Some filers (e.g. General Mills 2022-2025) publish "print layout" HTML: every text fragment is a
# <div style="position:absolute; top:..px; left:..px">, with no <p> or <table> at all. We rebuild
# lines from coordinates, then paragraphs from vertical spacing and tables from column gaps.

POS_RE = re.compile(r"position:\s*absolute", re.I)
TOP_RE = re.compile(r"top:\s*(-?[\d.]+)px", re.I)
LEFT_RE = re.compile(r"left:\s*(-?[\d.]+)px", re.I)
NUMBERISH = re.compile(r"^[($]*-?[\d,.]+%?\)?$|^\(?\s*[\d,.]+\s*\)$|^-$|^\u2014$")
CHAR_W = 6.0   # rough width of one character at 10pt, in px
CELL_GAP = 18  # horizontal gap that separates two table cells


def is_positioned_layout(soup: BeautifulSoup) -> bool:
    """True for print-layout HTML: no <table>s, text placed with absolute coordinates."""
    if soup.find("table"):
        return False
    positioned = 0
    for d in soup.find_all("div"):
        st = d.get("style") or ""
        if POS_RE.search(st) and TOP_RE.search(st) and "font" in st.lower():
            positioned += 1
            if positioned >= 100:
                return True
    return False


def _page_lines(page: Tag) -> list[dict]:
    frags = []
    for d in page.find_all("div", recursive=False):
        st = d.get("style") or ""
        t, l = TOP_RE.search(st), LEFT_RE.search(st)
        text = clean_text(d.get_text(" "))
        if not (t and l and text):
            continue
        text = re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", text))
        frags.append((float(t.group(1)), float(l.group(1)), text, "bold" in st.lower()))
    frags.sort()
    lines: list[dict] = []
    for top, left, text, bold in frags:
        if lines and abs(top - lines[-1]["top"]) <= 3:
            lines[-1]["frags"].append((left, text))
            lines[-1]["bold"] &= bold
        else:
            lines.append({"top": top, "frags": [(left, text)], "bold": bold})
    for ln in lines:
        ln["frags"].sort()
        cells: list[list] = []
        for left, text in ln["frags"]:
            prev_cell = cells[-1][0] if cells else ""
            if cells and prev_cell in {"$", "(", "$("}:
                cells[-1][0] += text                       # "$" + "952.9" -> "$952.9"
                cells[-1][1] = left + CHAR_W * len(text)
            elif (cells and left - cells[-1][1] < CELL_GAP and not NUMBERISH.match(text)
                  and text not in {"$", "("} and not NUMBERISH.match(prev_cell)):
                cells[-1][0] += " " + text                 # words of the same phrase
                cells[-1][1] = left + CHAR_W * len(text)
            else:
                cells.append([text, left + CHAR_W * len(text), left])
        ln["cells"] = [c[0] for c in cells]
        ln["left"] = cells[0][2] if cells else 0
        ln["text"] = " ".join(ln["cells"])
        ln["is_row"] = len(cells) >= 2 and any(NUMBERISH.match(c[0].replace(" ", "")) for c in cells[1:])
    return lines


def iter_positioned_blocks(soup: BeautifulSoup):
    """Yield ("text", str) / ("table", rows) from an absolutely positioned document."""
    pages = [d for d in soup.find_all("div") if re.search(r"position:\s*relative", d.get("style") or "", re.I)]
    for page in pages:
        lines = _page_lines(page)
        if not lines:
            continue
        gaps = sorted(b["top"] - a["top"] for a, b in zip(lines, lines[1:]) if b["top"] > a["top"])
        line_h = gaps[len(gaps) // 4] if gaps else 17  # typical single-line spacing
        para: list[str] = []
        table: list[list[str]] = []
        prev = None

        def flush_para():
            if para:
                yield ("text", " ".join(para))
                para.clear()

        def flush_table():
            if table:
                rows = [list(r) for r in table]
                if is_layout_table(rows):
                    for r in rows:
                        yield ("text", " ".join(r))
                else:
                    yield ("table", rows)
                table.clear()

        for ln in lines:
            if ln["is_row"]:
                yield from flush_para()
                table.append(ln["cells"])
                prev = ln
                continue
            # A label-only line inside a table ("Current assets:") stays with the table.
            near = prev is not None and ln["top"] - prev["top"] <= line_h * 1.6
            if table and near and len(ln["text"]) < 80 and not ln["text"].endswith("."):
                table.append([ln["text"]])
                prev = ln
                continue
            yield from flush_table()
            new_para = (
                prev is None
                or ln["top"] - prev["top"] > line_h * 1.45
                or ln["bold"] != prev.get("bold")
                or ln["text"].isupper()
                or (prev["text"].isupper())
                or ITEM_RE.match(ln["text"]) is not None
            )
            if new_para:
                yield from flush_para()
            para.append(ln["text"])
            prev = ln
        yield from flush_table()
        yield from flush_para()


def load_soup(path: Path) -> BeautifulSoup:
    soup = BeautifulSoup(path.read_bytes(), "lxml")
    for t in soup(["script", "style", "head"]):
        t.decompose()
    for t in soup.find_all(["ix:header", "ix:hidden"]):
        t.decompose()
    for t in soup.find_all(style=re.compile(r"display:\s*none", re.I)):
        t.decompose()
    return soup


# --------------------------------------------------------------------------- blocks -> sections

def is_subheading(text: str) -> bool:
    """Short upper-case lines such as 'NOTE 11 — INCOME TAXES' or 'SEGMENT RESULTS OF OPERATIONS'."""
    return (
        5 <= len(text) <= 120
        and text.isupper()
        and not text.endswith(".")
        and not re.search(r"\d{3,}", text.replace(",", ""))  # not a row of numbers
    )


def to_sections(blocks: list[tuple[str, object]]) -> list[dict]:
    """Group blocks under their ITEM heading. Upper-case subheadings become ("heading", text)
    markers inside the section, so chunks can carry an accurate subsection label."""
    sections: list[dict] = [{"part": None, "item": "cover", "title": "Cover and table of contents", "blocks": []}]
    part = None
    pending_item = None  # "Item 7." alone on a line; the upper-case title may follow

    for kind, value in blocks:
        if kind == "text":
            text: str = value  # type: ignore[assignment]
            if PAGE_NUM_RE.match(text) or text.lower() in {"table of contents", "index"}:
                continue

            m_part = PART_RE.match(text)
            if m_part and len(text) < 120:
                part = m_part.group(1).upper()
                continue

            if (pending_item and len(text) < 200 and text.isupper()
                    and not ITEM_RE.match(text) and not PART_RE.match(text)):
                last = sections[-1]
                if last["item"] == pending_item and last["part"] == part:
                    last["blocks"].append(("heading", text))      # running header + subheading
                else:
                    sections.append({"part": part, "item": pending_item, "title": text, "blocks": []})
                pending_item = None
                continue
            pending_item = None

            m_item = ITEM_RE.match(text)
            if m_item and len(text) < 200:
                code, title = m_item.group(1).upper(), m_item.group(2).strip()
                if not title:
                    pending_item = code
                    continue
                if title[:1].isalpha():
                    sections.append({"part": part, "item": code, "title": title, "blocks": []})
                    continue

            if is_subheading(text):
                sections[-1]["blocks"].append(("heading", text))
                continue

        sections[-1]["blocks"].append((kind, value))

    # Table-of-contents entries create sections with no body; drop them.
    return [s for s in sections if any(k != "heading" for k, _ in s["blocks"])]


def tidy_title(title: str) -> str:
    title = title.rstrip(".").strip()
    if title.isupper():
        title = title.title().replace("’S", "’s").replace("'S", "'s")
    return title


def section_label(sec: dict, form: str) -> str:
    if sec["item"] == "cover":
        return sec["title"]
    prefix = f"Part {sec['part']}, " if form.startswith("10-Q") and sec["part"] else ""
    return f"{prefix}Item {sec['item']}. {tidy_title(sec['title'])}"


# --------------------------------------------------------------------------- sections -> chunks

def chunk_section(sec_blocks):
    """Yield (kind, text, subsection) chunks for one section."""
    buf: list[str] = []
    size = 0
    last_text = ""
    sub = None        # subheading in force for the text being collected
    buf_sub = None    # subheading of the first block in the buffer

    def flush(keep_overlap: bool = True):
        nonlocal buf, size, buf_sub
        if buf and size > 40:
            yield ("text", "\n\n".join(buf), buf_sub)
        tail = buf[-1][-OVERLAP_CHARS:] if (buf and keep_overlap) else ""
        buf, size, buf_sub = ([tail] if tail else []), len(tail), sub

    for kind, value in sec_blocks:
        if kind == "heading":
            yield from flush(keep_overlap=False)   # never carry text across a subheading
            sub = tidy_title(value)                # type: ignore[arg-type]
            buf_sub = sub
            last_text = value                      # type: ignore[assignment]
            continue

        if kind == "table":
            yield from flush(keep_overlap=False)
            rows: list[list[str]] = value  # type: ignore[assignment]
            caption = last_text if 0 < len(last_text) < 200 else ""
            md = rows_to_markdown(rows)
            if len(md) <= MAX_TABLE_CHARS:
                yield ("table", (caption + "\n\n" if caption else "") + md, sub)
            else:
                header, body = rows[0], rows[1:]
                step = max(1, int(len(body) * MAX_TABLE_CHARS / len(md)))
                for i in range(0, len(body), step):
                    part_md = rows_to_markdown([header] + body[i : i + step])
                    yield ("table", (caption + " (continued)\n\n" if caption else "") + part_md, sub)
            continue

        text: str = value  # type: ignore[assignment]
        last_text = text
        if not buf:
            buf_sub = sub
        if size + len(text) > TARGET_CHARS and buf:
            yield from flush()
        if len(text) > TARGET_CHARS * 1.5:  # one giant paragraph: split on sentences
            yield from flush(keep_overlap=False)
            piece = ""
            for s in re.split(r"(?<=[.;])\s+", text):
                if len(piece) + len(s) > TARGET_CHARS and piece:
                    yield ("text", piece.strip(), sub)
                    piece = piece[-OVERLAP_CHARS:]
                piece += " " + s
            buf, size, buf_sub = [piece.strip()], len(piece), sub
            continue
        buf.append(text)
        size += len(text)

    yield from flush(keep_overlap=False)


def parse_filing(rec: dict) -> list[dict]:
    path = ROOT / rec["path"]
    soup = load_soup(path)
    blocks = list(iter_positioned_blocks(soup) if is_positioned_layout(soup) else iter_blocks(soup))
    sections = to_sections(blocks)

    company = rec.get("company", rec["ticker"])
    form = rec["form"]
    period = rec["period"]
    acc = rec["accession"].replace("-", "")

    chunks = []
    for sec in sections:
        label = section_label(sec, form)
        for kind, text, sub in chunk_section(sec["blocks"]):
            if len(text) < 40:
                continue
            where = f"{label} > {sub}" if sub and sub.lower() not in label.lower() else label
            chunks.append(
                {
                    "chunk_id": f"{acc}-{len(chunks):04d}",
                    "accession": rec["accession"],
                    "ticker": rec["ticker"],
                    "cik": rec["cik"],
                    "company": company,
                    "form": form,
                    "period": period,
                    "filing_date": rec["filing_date"],
                    "item": sec["item"],
                    "part": sec["part"],
                    "section": label,
                    "subsection": sub,
                    "is_table": kind == "table",
                    "context_header": f"{company} ({rec['ticker']}) {form}, period ending {period}. {where}.",
                    "text": text,
                    "url": rec["url"],
                }
            )
    return chunks


# --------------------------------------------------------------------------- CLI

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tickers", nargs="+")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if not MANIFEST.exists():
        print("No data/manifest.jsonl yet. Run ingest/fetch_edgar.py first.")
        return 1

    records = [json.loads(l) for l in MANIFEST.open(encoding="utf-8") if l.strip()]
    if args.tickers:
        wanted = {t.upper() for t in args.tickers}
        records = [r for r in records if r["ticker"] in wanted]

    totals = Counter()
    for rec in records:
        out = CHUNKS / rec["ticker"] / f"{rec['accession'].replace('-', '')}.jsonl"
        if out.exists() and not args.force:
            totals["skipped"] += 1
            continue
        try:
            chunks = parse_filing(rec)
        except Exception as e:  # keep going; report the bad file
            print(f"[{rec['ticker']}] FAILED {rec['path']}: {e}")
            totals["failed"] += 1
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            for c in chunks:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
        sections = Counter(c["section"] for c in chunks)
        n_tables = sum(c["is_table"] for c in chunks)
        flag = "  <- check: few sections found" if len(sections) < 4 else ""
        print(f"[{rec['ticker']}] {rec['form']} {rec['period']}: {len(chunks)} chunks "
              f"({n_tables} tables) in {len(sections)} sections{flag}")
        totals["parsed"] += 1
        totals["chunks"] += len(chunks)

    print(f"\nDone. parsed={totals['parsed']} skipped={totals['skipped']} "
          f"failed={totals['failed']} chunks={totals['chunks']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
