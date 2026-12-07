"""Resurfacing: saved memories that strongly match the page being read.

The page text is used for one query and never stored. Results are cached in
memory only (see ResurfaceCache).
"""
from __future__ import annotations

import hashlib
import time
from typing import Optional
from urllib.parse import urlsplit

from .recall import cosine_similarity, search_tokens, useful_excerpt
from .urls import normalize_url

DEFAULT_LIMIT = 3
MAX_LIMIT = 3
MIN_SIMILARITY = 0.84
MAX_LEXICAL_BOOST = 0.04
CACHE_TTL_SECONDS = 30 * 60
FAILURE_CACHE_TTL_SECONDS = 5 * 60
CACHE_MAX_ENTRIES = 128


def page_text(page) -> str:
    """The bounded, temporary text sent to the query-embedding provider."""
    try:
        domain = urlsplit(page.url).hostname or ""
    except ValueError:
        domain = ""
    return "\n".join((
        f"Title: {' '.join(page.title.split())}",
        f"Domain: {domain}",
        f"Description: {' '.join(page.description.split())}",
        f"Visible page text: {' '.join(page.text.split())}",
    )).strip()


def other_pages(page, entries: list[dict]) -> list[dict]:
    """Entries that aren't the page itself."""
    page_url = normalize_url(page.url)
    return [e for e in entries if not page_url or normalize_url(e.get("source_url", "")) != page_url]


def _result(entry: dict, method: str, semantic: Optional[float], boost: float,
            matched_terms: list[str], reasons: list[str]) -> dict:
    result = dict(entry)
    result["excerpt"] = useful_excerpt(entry, [], width=180)
    result["context_match"] = {
        "method": method,
        "semantic": round(semantic, 4) if semantic is not None else None,
        "lexical_boost": round(boost, 4),
        "score": round(min((semantic or 0.0) + boost, 1.0), 4),
        "minimum_semantic": MIN_SIMILARITY,
        "matched_terms": matched_terms,
        "reasons": reasons,
    }
    result.pop("content", None)
    return result


def _heading_overlap(page, entry: dict) -> tuple[float, list[str]]:
    """A small boost when 2+ heading words appear in the note, title or tags."""
    page_words = set(search_tokens(f"{page.title} {page.description}"))
    matched = set()
    for value in (entry.get("user_note", ""), entry.get("title", ""), " ".join(entry.get("tags") or [])):
        matched.update(page_words & set(search_tokens(value)))
    if len(matched) < 2:
        return 0.0, []
    return min(len(matched) * 0.01, MAX_LEXICAL_BOOST), sorted(matched)


def semantic_matches(page, candidates: list[dict], query_vector: list[float],
                     vectors: dict[str, list[float]], limit: int) -> list[dict]:
    """Above MIN_SIMILARITY only, one per source URL, best first."""
    ranked = []
    for entry in candidates:
        vector = vectors.get(entry["id"])
        if not vector:
            continue
        semantic = max(0.0, cosine_similarity(query_vector, vector))
        if semantic < MIN_SIMILARITY:
            continue
        boost, matched = _heading_overlap(page, entry)
        ranked.append((semantic + boost, semantic, entry, boost, matched))
    ranked.sort(key=lambda item: (item[0], item[1], item[2].get("captured_at", "")), reverse=True)

    results, seen = [], set()
    for _, semantic, entry, boost, matched in ranked:
        identity = normalize_url(entry.get("source_url", "")) or entry["id"]
        if identity in seen:
            continue
        seen.add(identity)
        results.append(_result(entry, "semantic", semantic, boost, matched, ["strong semantic match"]))
        if len(results) >= limit:
            break
    return results


def exact_matches(page, candidates: list[dict], limit: int) -> list[dict]:
    """Without AI: only a long title or note quoted exactly on the page."""
    haystack = " ".join(f"{page.title} {page.description} {page.text}".lower().split())
    matches = []
    for entry in candidates:
        if normalize_url(page.url) == normalize_url(entry.get("source_url", "")):
            continue
        evidence = []
        title = " ".join((entry.get("title") or "").lower().split())
        note = " ".join((entry.get("user_note") or "").lower().split())
        if len(title) >= 20 and title in haystack:
            evidence.append("exact memory title on page")
        if len(note) >= 20 and note in haystack:
            evidence.append("exact personal thought on page")
        if evidence:
            matches.append((len(evidence), entry, evidence))
    matches.sort(key=lambda item: (item[0], item[1].get("captured_at", "")), reverse=True)
    return [_result(entry, "exact_lexical", None, 0.0, [], evidence)
            for _, entry, evidence in matches[:limit]]


class ResurfaceCache:
    """Responses by provider and page text, kept in memory for a short time.
    Failures expire sooner so a recovered provider is tried again."""

    def __init__(self, store: dict):
        self.store = store  # key -> (monotonic time, response)

    @staticmethod
    def key(provider, context: str) -> str:
        raw = f"{provider.name}\n{provider.model}\n{provider.dimensions}\n{context}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Optional[dict]:
        cached = self.store.get(key)
        if not cached:
            return None
        ttl = CACHE_TTL_SECONDS if cached[1].get("embedding_available") else FAILURE_CACHE_TTL_SECONDS
        if time.monotonic() - cached[0] < ttl:
            return dict(cached[1], cached=True)
        self.store.pop(key, None)
        return None

    def put(self, key: str, response: dict, now: float) -> None:
        self.store[key] = (now, response)
        if len(self.store) > CACHE_MAX_ENTRIES:
            self.store.pop(min(self.store, key=lambda k: self.store[k][0]), None)
