"""Related memories: a small, high-confidence neighborhood for one memory."""
from __future__ import annotations

from typing import Callable

from .recall import cosine_similarity, useful_excerpt
from .urls import normalize_url
from .vault import MIN_SHARED_TAGS

DEFAULT_LIMIT = 3
MAX_LIMIT = 5
MIN_SIMILARITY = 0.72
TAG_BOOST = 0.03
MAX_TAG_BOOST = 0.06

VectorLookup = Callable[[list[dict]], dict[str, list[float]]]


def shared_tags(left: dict, right: dict) -> list[str]:
    left_tags = {tag.lower(): tag for tag in left.get("tags") or []}
    right_tags = {tag.lower() for tag in right.get("tags") or []}
    return sorted(left_tags[tag] for tag in left_tags.keys() & right_tags)


def is_obvious_duplicate(source: dict, candidate: dict) -> bool:
    """Same normalized URL, or same title and same body."""
    source_url = normalize_url(source.get("source_url", ""))
    if source_url and source_url == normalize_url(candidate.get("source_url", "")):
        return True

    def flat(entry, key):
        return " ".join((entry.get(key) or "").lower().split())

    return bool(flat(source, "title") and flat(source, "content")
                and flat(source, "title") == flat(candidate, "title")
                and flat(source, "content") == flat(candidate, "content"))


def _result(candidate: dict, relationship: dict) -> dict:
    result = dict(candidate)
    result["excerpt"] = useful_excerpt(candidate, [], width=180)
    result["relationship"] = {**relationship, "minimum_semantic": MIN_SIMILARITY}
    result.pop("content", None)
    return result


def related_memories(entries: list[dict], entry_id: str, current_vectors: VectorLookup,
                     limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Neighbors above MIN_SIMILARITY (with a small shared-tag boost). Where a
    vector is missing, shared tags fill the gap; a weak vector is not rescued."""
    source = next((entry for entry in entries if entry["id"] == entry_id), None)
    if source is None:
        return []
    limit = max(1, min(limit, MAX_LIMIT))
    candidates = [e for e in entries if e["id"] != entry_id and not is_obvious_duplicate(source, e)]
    vectors = current_vectors([source, *candidates])
    source_vector = vectors.get(entry_id)

    ranked, without_vectors = [], []
    for candidate in candidates:
        candidate_vector = vectors.get(candidate["id"])
        if not source_vector or not candidate_vector:
            without_vectors.append(candidate)
            continue
        semantic = max(0.0, cosine_similarity(source_vector, candidate_vector))
        if semantic < MIN_SIMILARITY:
            continue
        tags = shared_tags(source, candidate)
        boost = min(len(tags) * TAG_BOOST, MAX_TAG_BOOST)
        ranked.append((semantic + boost, semantic, candidate, tags, boost))
    ranked.sort(key=lambda item: (item[0], item[1], item[2].get("captured_at", "")), reverse=True)

    results = [
        _result(candidate, {"method": "semantic", "score": round(min(score, 1.0), 4),
                            "semantic": round(semantic, 4), "tag_boost": round(boost, 4),
                            "shared_tags": tags})
        for score, semantic, candidate, tags, boost in ranked[:limit]
    ]
    if len(results) < limit:
        used = {r["id"] for r in results}
        pool = candidates if not source_vector else without_vectors
        fallback = [(len(tags), c, tags) for c in pool if c["id"] not in used
                    and len(tags := shared_tags(source, c)) >= MIN_SHARED_TAGS]
        fallback.sort(key=lambda item: (item[0], item[1].get("captured_at", "")), reverse=True)
        results += [
            _result(candidate, {"method": "tag_fallback", "score": None, "semantic": None,
                                "tag_boost": None, "shared_tags": tags})
            for _, candidate, tags in fallback[: limit - len(results)]
        ]
    return results
