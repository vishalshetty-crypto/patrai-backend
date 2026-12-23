"""
Optional AI re-ranking. Off unless USE_OPENAI=true and OPENAI_API_KEY is set.

It only re-orders schemes the rules already allowed. What is sent to OpenAI:
  - a category-level profile line (age, gender, rural/urban, state, occupation,
    income band, main need). No name, phone, caste, Aadhaar or PAN.
  - scheme names and descriptions (public information).
If OpenAI is slow or fails, results fall back to the rules-only order.
"""
from __future__ import annotations

import logging
import math
import os

log = logging.getLogger("patrai.ranking")

_cache: dict[str, list[float]] = {}
_client = None


def enabled() -> bool:
    return os.getenv("USE_OPENAI", "false").lower() == "true" and bool(os.getenv("OPENAI_API_KEY"))


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI  # imported only when the feature is on
        _client = OpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=6.0, max_retries=0)
    return _client


def _embed(texts: list[str]) -> list[list[float]]:
    model = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
    resp = _get_client().embeddings.create(model=model, input=texts)
    return [d.embedding for d in resp.data]


def _cos(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def scheme_text(s: dict) -> str:
    return f"{s['name']}. {s.get('description', '')} For: {s.get('target_beneficiary', '')}. Benefit: {s.get('benefit_type', '')}."


def rerank(decisions: list, profile_line: str, max_bonus: float = 10.0, pool: int = 40) -> tuple[list, bool]:
    """Add up to max_bonus points by semantic similarity, then re-sort. Never raises.
    Returns (decisions, applied)."""
    if not decisions or not enabled():
        return decisions, False
    try:
        top = decisions[:pool]
        missing = [d.scheme for d in top if d.scheme["scheme_id"] not in _cache]
        if missing:
            for s, emb in zip(missing, _embed([scheme_text(s) for s in missing])):
                _cache[s["scheme_id"]] = emb
        prof = _embed([profile_line])[0]
        sims = [_cos(prof, _cache[d.scheme["scheme_id"]]) for d in top]
        lo, hi = min(sims), max(sims)
        for d, sim in zip(top, sims):
            d.score += max_bonus * ((sim - lo) / (hi - lo) if hi > lo else 0.0)
        top.sort(key=lambda d: (-d.score, d.scheme["name"]))
        return top + decisions[pool:], True
    except Exception as exc:  # network, quota, package missing: fall back quietly
        log.warning("AI ranking skipped: %s", type(exc).__name__)
        return decisions, False
