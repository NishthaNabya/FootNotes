"""Basic search ranking: transparent field-weighted words plus optional meaning.

Pure functions over entries and vectors. The LanceDB index (search_index.py)
replaces rank_entries when it is ready; this is always the fallback.
"""
from __future__ import annotations

import math
import re
from typing import Optional

_TOKEN = re.compile(r"[\w][\w'-]*", re.UNICODE)
_STOPWORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "but", "by", "do",
    "does", "for", "from", "had", "has", "have", "he", "her", "his", "how",
    "i", "in", "is", "it", "its", "me", "my", "not", "of", "on", "or",
    "our", "she", "so", "than", "that", "the", "their", "them", "they",
    "this", "to", "was", "we", "were", "what", "when", "who", "why",
    "will", "with", "would", "you", "your", "something", "thing", "tweet",
    "article",
}
FIELD_WEIGHTS = {
    "user note": 0.78, "title": 0.62, "tags": 0.40, "author": 0.32, "summary": 0.34,
    "insights": 0.28, "source": 0.20, "content": 0.30,
}
LEXICAL_WEIGHT, SEMANTIC_WEIGHT = 0.72, 0.42
SEMANTIC_REASON_FLOOR = 0.55


def search_tokens(text: str) -> list[str]:
    tokens = [token.lower() for token in _TOKEN.findall(text or "")]
    return [t for t in tokens if t not in _STOPWORDS] or tokens


def _coverage(query_tokens: list[str], text: str) -> tuple[float, list[str]]:
    haystack = set(search_tokens(text))
    hits = sorted({token for token in query_tokens if token in haystack})
    return len(hits) / max(len(set(query_tokens)), 1), hits


def lexical_relevance(entry: dict, query: str) -> tuple[float, list[str], list[str]]:
    """(score in 0..1, reasons, matched tokens)."""
    needle = " ".join(query.lower().split())
    tokens = search_tokens(query)
    fields = {
        "user note": entry.get("user_note", ""),
        "title": entry.get("title", ""),
        "tags": " ".join(entry.get("tags") or []),
        "author": f"{entry.get('author', '')} {entry.get('author_handle', '')}",
        "summary": entry.get("summary") or "",
        "insights": " ".join(entry.get("key_insights") or []),
        "source": f"{entry.get('source_platform', '')} {entry.get('source_url', '')}",
        "content": entry.get("content", ""),
    }
    score, reasons, matched = 0.0, [], set()
    for name, value in fields.items():
        coverage, hits = _coverage(tokens, value)
        matched.update(hits)
        contribution = FIELD_WEIGHTS[name] * coverage
        if needle and needle in " ".join(value.lower().split()):
            contribution += 0.62 if name == "user note" else (0.55 if name == "title" else 0.24)
            reasons.append(f"exact phrase in {name}")
        elif coverage:
            reasons.append(f"keywords in {name}: {', '.join(hits[:4])}")
        score += contribution
    return min(score, 1.0), reasons, sorted(matched)


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norms = math.sqrt(sum(v * v for v in left)) * math.sqrt(sum(v * v for v in right))
    return max(-1.0, min(1.0, dot / norms)) if norms else 0.0


def useful_excerpt(entry: dict, query_tokens: list[str], width: int = 280) -> str:
    """Text around the first query word, else the summary or body start."""
    content = " ".join((entry.get("content") or "").split())
    lowered = content.lower()
    positions = [p for p in (lowered.find(token) for token in query_tokens) if p >= 0]
    if positions:
        start = max(0, min(positions) - width // 3)
        if start:
            start = content.find(" ", start) + 1
        excerpt = content[start:start + width]
        return ("…" if start else "") + excerpt + ("…" if start + width < len(content) else "")
    fallback = " ".join((entry.get("summary") or content).split())
    return fallback[:width] + ("…" if len(fallback) > width else "")


def rank_entries(entries: list[dict], query: str, query_vector: Optional[list[float]],
                 vectors: dict[str, list[float]]) -> list[dict]:
    """Entries with a positive score, best first, each with excerpt and relevance."""
    query_tokens = search_tokens(query)
    ranked = []
    for entry in entries:
        lexical, reasons, matched = lexical_relevance(entry, query)
        semantic = max(0.0, cosine_similarity(query_vector, vectors.get(entry["id"], []))) \
            if query_vector else 0.0
        score = min(1.0, LEXICAL_WEIGHT * lexical + SEMANTIC_WEIGHT * semantic)
        if score <= 0:
            continue
        if semantic >= SEMANTIC_REASON_FLOOR:
            reasons.append("semantic similarity reinforces the text match" if reasons
                           else "meaning is similar to the query")
        result = dict(entry)
        result["excerpt"] = useful_excerpt(entry, query_tokens)
        result["relevance"] = {
            "score": round(score, 4),
            "lexical": round(lexical, 4),
            "semantic": round(semantic, 4) if query_vector else None,
            "matched_terms": matched,
            "reasons": reasons[:4],
        }
        ranked.append(result)
    ranked.sort(key=lambda item: (item["relevance"]["score"], item.get("captured_at", "")),
                reverse=True)
    return ranked


_INDEX_REASONS = {"note": "matches your note", "words": "matches the words",
                  "meaning": "similar in meaning"}


def indexed_result(entry: dict, hit, query: str, passage: str) -> dict:
    """A search-index hit in the same shape as rank_entries results."""
    query_tokens = search_tokens(query)
    searchable = " ".join([entry.get("user_note", "") or "", entry.get("title", ""),
                           " ".join(entry.get("tags") or []), entry.get("content", "")])
    result = dict(entry)
    result["excerpt"] = passage or useful_excerpt(entry, query_tokens)
    result["relevance"] = {
        "score": hit.score,
        "lexical": 1.0 if {"note", "words"} & set(hit.matched) else 0.0,
        "semantic": hit.similarity,
        "matched_terms": sorted(set(query_tokens) & set(search_tokens(searchable))),
        "reasons": [_INDEX_REASONS[name] for name in hit.matched],
        "engine": "index",
    }
    return result
