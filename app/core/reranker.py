"""
reranker.py -- cross-encoder reranking for extra search precision.

Why this is different from (and better than) semantic_search.py's
embeddings alone: a bi-encoder (semantic_search.py) embeds the query
and each document SEPARATELY, then compares vectors -- fast, but it
never actually reads the query and document together. A cross-encoder
reads BOTH together in a single pass, which is much more accurate at
judging "does this document actually answer this specific question",
at the cost of being too slow to run over an entire library -- so it's
used as a final precision pass over just the top ~10 candidates that
keyword/semantic search already narrowed things down to, not the whole
library. This is the standard "retrieve broad, then rerank precisely"
pattern used in high-quality RAG systems.

Model: cross-encoder/mmarco-mMiniLMv2-L12-H384-v1 -- multilingual,
small (~470MB), CPU-friendly.
"""

import os
from typing import List, Dict

MODEL_NAME = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
MAX_CANDIDATES = 10          # only rerank the top N from search.py, not the whole library
MAX_CHARS_PER_DOC = 2000     # cross-encoders are slower on long text; a representative window is enough

_model = None
_availability_cache = None


def is_available() -> bool:
    """Cached the same way as semantic_search.is_available() -- see that
    module for why caching matters (avoids a slow re-import every call)."""
    global _availability_cache
    if _availability_cache is not None:
        return _availability_cache
    try:
        import sentence_transformers  # noqa
        _availability_cache = True
    except Exception:
        _availability_cache = False
    return _availability_cache


def _get_model():
    global _model
    if _model is None:
        from sentence_transformers import CrossEncoder
        _model = CrossEncoder(MODEL_NAME)
    return _model


def rerank(query: str, candidates: List[Dict]) -> List[Dict]:
    """
    Re-scores and re-orders search candidates using a cross-encoder.
    Only reranks the top MAX_CANDIDATES (already sorted by search.py's
    own scoring) -- results beyond that are appended unchanged at the
    end, since they weren't strong enough to be worth the extra pass.

    A document that already has a strong phrase match (matched_words
    >= 5, meaning it's very likely the exact quote being asked for) is
    left at the top untouched -- the cross-encoder is for resolving
    genuine ambiguity between close semantic/conceptual candidates, not
    for second-guessing an already-confirmed exact match.
    """
    if not candidates:
        return candidates
    if not is_available():
        return candidates

    to_rerank = candidates[:MAX_CANDIDATES]
    rest = candidates[MAX_CANDIDATES:]

    # Don't disturb an already-confirmed exact phrase match
    if to_rerank[0].get("matched_words", 0) >= 5:
        return candidates

    try:
        model = _get_model()
        pairs = [(query, c.get("full_text", "")[:MAX_CHARS_PER_DOC]) for c in to_rerank]
        cross_scores = model.predict(pairs)
    except Exception:
        return candidates  # reranking is a precision bonus, never a hard dependency

    for c, cross_score in zip(to_rerank, cross_scores):
        c["rerank_score"] = float(cross_score)

    to_rerank.sort(key=lambda c: c["rerank_score"], reverse=True)
    return to_rerank + rest
