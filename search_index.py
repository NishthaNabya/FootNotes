"""LanceDB search index, derived from the Markdown vault (``<vault>/.search``).

Each query runs BM25 on the memory text, BM25 on the user's note, and vector
search, then merges the three lists by match strength (see ``fuse_scores``).
Without AI there are no vectors and only the BM25 lists run.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Protocol, Sequence

try:  # top-level so PyInstaller bundles it
    import lancedb
except ImportError:
    lancedb = None

logger = logging.getLogger("footnotes.search")

# "scores" beat "rrf" on evals/recall (see its README).
FUSION = "scores"
RRF_K = 60
BM25_HALF = 4.0  # BM25 score that counts as a half-strength match
# Tuned for embeddinggemma with `evals/recall/run.py --embedder ollama`.
WEIGHTS = {"note": 1.5, "words": 1.0,
           "meaning": float(os.getenv("FOOTNOTES_SEARCH_MEANING_WEIGHT", "1.0"))}
CANDIDATES = 50
PASSAGE_WORDS = 60


@dataclass(frozen=True)
class MemoryDoc:
    id: str
    title: str = ""
    author: str = ""
    note: str = ""
    body: str = ""
    tags: Sequence[str] = ()
    summary: str = ""
    content_hash: str = ""

    def searchable_text(self) -> str:
        """Body with a title/author/tags context line in front."""
        context = " | ".join(p for p in (self.title, self.author, " ".join(self.tags)) if p)
        return "\n".join(p for p in (context, self.summary, self.body) if p)


@dataclass(frozen=True)
class SearchResult:
    memory_id: str
    score: float
    matched: tuple[str, ...]  # subset of ("note", "words", "meaning")
    similarity: Optional[float] = None


class SearchIndex(Protocol):
    enabled: bool

    def upsert(self, doc: MemoryDoc, vector: Optional[Sequence[float]]) -> None: ...
    def upsert_many(self, items: Sequence[tuple[MemoryDoc, Optional[Sequence[float]]]]) -> None: ...
    def delete(self, memory_id: str) -> None: ...
    def indexed(self) -> dict[str, str]: ...
    def search(self, query: str, query_vector: Optional[Sequence[float]] = None,
               limit: int = 20) -> list[SearchResult]: ...


class DisabledSearchIndex:
    enabled = False

    def upsert(self, doc, vector): pass
    def upsert_many(self, items): pass
    def delete(self, memory_id): pass
    def indexed(self): return {}
    def search(self, query, query_vector=None, limit=20): return []


_FTS_SAFE = re.compile(r"[^\w\s'-]+", re.UNICODE)
_VOWEL = re.compile(r"[aeiouy]", re.IGNORECASE)


def _fts_query(text: str) -> str:
    """Plain words. Vowel-less acronyms also get a plural ("CRDT" -> "CRDTs"),
    which the stemmer can't produce."""
    words = _FTS_SAFE.sub(" ", text or "").split()
    extra = [w + "s" for w in words if len(w) > 1 and not _VOWEL.search(w)]
    return " ".join(words + extra)


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class LanceSearchIndex:
    enabled = True

    def __init__(self, path: Path, min_similarity: Optional[float] = None):
        if lancedb is None:
            raise ImportError("lancedb is not installed")
        import pyarrow as pa

        self._pa = pa
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.min_similarity = min_similarity
        self._db = lancedb.connect(str(self.path))
        self._lock = threading.Lock()
        self._memories = self._open_or_create("memories", pa.schema([
            pa.field("id", pa.string()),
            pa.field("text", pa.string()),
            pa.field("note", pa.string()),
            pa.field("content_hash", pa.string()),
        ]))
        self._fts_ready = False
        self._vectors = None
        self._dimensions = None
        if "vectors" in self._table_names():
            self._vectors = self._db.open_table("vectors")
            vector_type = self._vectors.schema.field("vector").type
            self._dimensions = vector_type.list_size

    # ── tables ──
    def _table_names(self) -> set[str]:
        listing = self._db.list_tables()
        names = getattr(listing, "tables", listing)
        return set(names)

    def _open_or_create(self, name, schema):
        if name in self._table_names():
            return self._db.open_table(name)
        return self._db.create_table(name, schema=schema)

    def _ensure_fts(self) -> None:
        if self._fts_ready:
            return
        existing = {index.name for index in self._memories.list_indices()}
        options = dict(stem=True, remove_stop_words=True, lower_case=True, ascii_folding=True)
        if "text_idx" not in existing:
            self._memories.create_fts_index("text", with_position=True, **options)
        if "note_idx" not in existing:
            self._memories.create_fts_index("note", name="note_idx", **options)
        self._fts_ready = True

    def _vectors_table(self, dimensions: int):
        """The vectors table, recreated if the embedding size changed."""
        if self._vectors is not None and self._dimensions == dimensions:
            return self._vectors
        pa = self._pa
        if self._vectors is not None:
            logger.info("[Search] Embedding size changed (%s -> %s); clearing vectors",
                        self._dimensions, dimensions)
            self._db.drop_table("vectors")
        self._vectors = self._db.create_table("vectors", schema=pa.schema([
            pa.field("id", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), dimensions)),
        ]))
        self._dimensions = dimensions
        return self._vectors

    # ── writes ──
    def upsert(self, doc: MemoryDoc, vector: Optional[Sequence[float]]) -> None:
        self.upsert_many([(doc, vector)])

    def upsert_many(self, items: Sequence[tuple[MemoryDoc, Optional[Sequence[float]]]]) -> None:
        if not items:
            return
        rows = [{"id": d.id, "text": d.searchable_text(), "note": d.note or "",
                 "content_hash": d.content_hash} for d, _ in items]
        with self._lock:
            (self._memories.merge_insert("id").when_matched_update_all()
             .when_not_matched_insert_all().execute(rows))
            self._ensure_fts()
            with_vectors = [(d, v) for d, v in items if v]
            if with_vectors:
                table = self._vectors_table(len(with_vectors[0][1]))
                (table.merge_insert("id").when_matched_update_all()
                 .when_not_matched_insert_all()
                 .execute([{"id": d.id, "vector": [float(x) for x in v]}
                           for d, v in with_vectors if len(v) == self._dimensions]))
            without = [d.id for d, v in items if not v]
            if without and self._vectors is not None:
                self._vectors.delete("id IN (" + ", ".join(_quote(i) for i in without) + ")")

    def delete(self, memory_id: str) -> None:
        with self._lock:
            self._memories.delete(f"id = {_quote(memory_id)}")
            if self._vectors is not None:
                self._vectors.delete(f"id = {_quote(memory_id)}")

    def indexed(self) -> dict[str, str]:
        """memory id -> content hash."""
        table = self._memories.to_arrow().select(["id", "content_hash"]).to_pylist()
        return {row["id"]: row["content_hash"] for row in table}

    def optimize(self) -> None:
        """Compact recent writes into the indexes."""
        with self._lock:
            self._memories.optimize()
            if self._vectors is not None:
                self._vectors.optimize()

    # ── reads ──
    def _fts(self, column: str, query: str) -> list[tuple[str, float]]:
        if not query or self._memories.count_rows() == 0:
            return []
        self._ensure_fts()
        rows = (self._memories.search(query, query_type="fts", fts_columns=column)
                .select(["id"]).limit(CANDIDATES).to_list())
        return [(row["id"], float(row["_score"])) for row in rows]

    def _meaning(self, query_vector: Sequence[float]) -> list[tuple[str, float]]:
        if self._vectors is None or len(query_vector) != self._dimensions:
            return []
        rows = (self._vectors.search([float(v) for v in query_vector])
                .metric("cosine").select(["id"]).limit(CANDIDATES).to_list())
        hits = [(row["id"], 1.0 - float(row["_distance"])) for row in rows]
        if self.min_similarity is not None:
            hits = [(i, s) for i, s in hits if s >= self.min_similarity]
        return hits

    def search(self, query: str, query_vector: Optional[Sequence[float]] = None,
               limit: int = 20) -> list[SearchResult]:
        text = _fts_query(query)
        lists: dict[str, list[tuple[str, float]]] = {
            "note": self._fts("note", text),
            "words": self._fts("text", text),
        }
        if query_vector:
            lists["meaning"] = self._meaning(query_vector)
        merge = fuse_rrf if FUSION == "rrf" else fuse_scores
        return merge(lists)[:limit]


def _result(memory_id, score, lists, similarity) -> SearchResult:
    return SearchResult(
        memory_id=memory_id,
        score=round(score, 4),
        matched=tuple(n for n in ("note", "words", "meaning")
                      if any(i == memory_id for i, _ in lists.get(n, []))),
        similarity=round(similarity[memory_id], 4) if memory_id in similarity else None,
    )


def fuse_scores(lists: dict[str, list[tuple[str, float]]]) -> list[SearchResult]:
    """Weighted sum of per-list strengths in 0..1, normalized by total weight.

    BM25 is squashed as s / (s + BM25_HALF), an absolute scale, so a lone weak
    note hit can't look perfect. Similarity is scaled between this query's
    median candidate and its best, which works across embedding models.
    """
    strength: dict[str, float] = {}
    similarity: dict[str, float] = {}
    total_weight = 0.0
    for name, hits in lists.items():
        if not hits:
            continue
        weight = WEIGHTS.get(name, 1.0)
        total_weight += weight
        if name == "meaning":
            sims = sorted(s for _, s in hits)
            floor, top = sims[(len(sims) - 1) // 2], sims[-1]
            for memory_id, sim in hits:
                similarity[memory_id] = sim
                scaled = 1.0 if top == floor else max(0.0, (sim - floor) / (top - floor))
                strength[memory_id] = strength.get(memory_id, 0.0) + weight * scaled
        else:
            for memory_id, score in hits:
                scaled = score / (score + BM25_HALF)
                strength[memory_id] = strength.get(memory_id, 0.0) + weight * scaled
    total_weight = total_weight or 1.0
    ordered = sorted(strength, key=lambda i: strength[i], reverse=True)
    return [_result(i, strength[i] / total_weight, lists, similarity)
            for i in ordered if strength[i] > 0]


def fuse_rrf(lists: dict[str, list[tuple[str, float]]]) -> list[SearchResult]:
    """Weighted reciprocal rank fusion (positions only)."""
    similarity = dict(lists.get("meaning", []))
    scores: dict[str, float] = {}
    for name, hits in lists.items():
        weight = WEIGHTS.get(name, 1.0)
        for position, (memory_id, _) in enumerate(hits, start=1):
            scores[memory_id] = scores.get(memory_id, 0.0) + weight / (RRF_K + position)
    best = sum(WEIGHTS.get(name, 1.0) / (RRF_K + 1) for name, hits in lists.items() if hits) or 1.0
    ordered = sorted(scores, key=lambda i: scores[i], reverse=True)
    return [_result(i, scores[i] / best, lists, similarity) for i in ordered]


# ── Passages ────────────────────────────────────────────────────────────────

_WORD = re.compile(r"\w+", re.UNICODE)


def _stem(word: str) -> str:
    word = word.lower()
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def best_passage(body: str, query: str, width: int = PASSAGE_WORDS) -> str:
    """The ``width``-word window of ``body`` sharing the most words with ``query``."""
    words = (body or "").split()
    if not words:
        return ""
    wanted = {_stem(w) for w in _WORD.findall(query or "") if len(w) > 2}
    if len(words) <= width or not wanted:
        snippet = " ".join(words[:width])
        return snippet + ("…" if len(words) > width else "")
    stems = [_stem(w.strip(".,;:!?()\"'")) for w in words]
    step = max(1, width // 3)
    best_start, best_hits = 0, -1
    for start in range(0, max(1, len(words) - width + 1), step):
        hits = len(wanted.intersection(stems[start:start + width]))
        if hits > best_hits:
            best_start, best_hits = start, hits
    snippet = " ".join(words[best_start:best_start + width])
    return ("…" if best_start else "") + snippet + ("…" if best_start + width < len(words) else "")


def open_index(path: Path, min_similarity: Optional[float] = None) -> SearchIndex:
    """LanceDB index, or the disabled one if it can't be opened."""
    try:
        return LanceSearchIndex(path, min_similarity=min_similarity)
    except ImportError:
        logger.warning("[Search] LanceDB is not installed; using basic search")
    except Exception as exc:
        logger.warning("[Search] Could not open the search index (%s: %s); using basic search",
                       type(exc).__name__, str(exc)[:200])
    return DisabledSearchIndex()


def reconcile(index: SearchIndex, docs: Iterable[MemoryDoc],
              vector_for) -> dict[str, int]:
    """Add, refresh and remove index rows to match ``docs``."""
    if not index.enabled:
        return {"added": 0, "updated": 0, "removed": 0}
    known = index.indexed()
    seen, changed, added, updated = set(), [], 0, 0
    for doc in docs:
        seen.add(doc.id)
        if known.get(doc.id) == doc.content_hash:
            continue
        changed.append((doc, vector_for(doc.id)))
        if doc.id in known:
            updated += 1
        else:
            added += 1
    for start in range(0, len(changed), 500):
        index.upsert_many(changed[start:start + 500])
    if changed and hasattr(index, "optimize"):
        index.optimize()
    removed = set(known) - seen
    for memory_id in removed:
        index.delete(memory_id)
    return {"added": added, "updated": updated, "removed": len(removed)}
