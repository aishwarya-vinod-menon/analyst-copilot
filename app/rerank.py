"""Rerank retrieved chunks with a cross-encoder.

Search (vector, keyword or hybrid) compares the question and each chunk as separate fingerprints,
which is fast but coarse. A cross-encoder reads the question and one chunk TOGETHER and scores how
well that chunk answers it: slower, but much better at ranking. So we retrieve a wide pool
(e.g. 50 chunks) cheaply, then let the cross-encoder pick the best k (e.g. 8) to send to the LLM.

Models (free, run locally on CPU, downloaded once):
    cross-encoder/ms-marco-MiniLM-L-6-v2   ~90 MB, fast on CPU          (default)
    BAAI/bge-reranker-base                 ~1.1 GB, slower, often more accurate
Both read at most 512 tokens per (question, chunk) pair; longer chunks are truncated.
"""

from __future__ import annotations

DEFAULT_RERANKER = "cross-encoder/ms-marco-MiniLM-L-6-v2"

_models: dict = {}


def load_reranker(name: str = DEFAULT_RERANKER):
    if name not in _models:
        from sentence_transformers import CrossEncoder  # imported late: slow import

        print(f"Loading reranker {name} (downloads once)...")
        _models[name] = CrossEncoder(name, max_length=512)
    return _models[name]


def passage(row: dict) -> str:
    """What the cross-encoder sees: where the chunk comes from, then its text."""
    where = row["section"] + (f" > {row['subsection']}" if row.get("subsection") else "")
    return f"{row['ticker']} {row['form']}, period ending {row['period']}. {where}\n{row['text']}"


def rerank(question: str, rows: list[dict], k: int, name: str = DEFAULT_RERANKER) -> list[dict]:
    """Return the k rows the cross-encoder scores highest, best first. Adds 'rerank_score'."""
    if not rows:
        return rows
    model = load_reranker(name)
    scores = model.predict([(question, passage(r)) for r in rows], batch_size=16, show_progress_bar=False)
    for r, s in zip(rows, scores):
        r["first_stage_score"] = r.get("score")
        r["rerank_score"] = float(s)
        r["score"] = float(s)
    return sorted(rows, key=lambda r: r["rerank_score"], reverse=True)[:k]
