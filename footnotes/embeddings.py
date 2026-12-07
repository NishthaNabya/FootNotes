"""Memory vectors: what text gets embedded, where vectors are stored, and keeping them current.

Vectors are derived data. A failure is recorded for a later retry and never
touches the Markdown memory.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Callable, Optional

from .sqlite import connect, utc_now

logger = logging.getLogger("footnotes")

MAX_EMBEDDING_CHARS = 50_000


def embedding_document(entry: dict) -> str:
    """The provider-neutral text representation of one memory."""
    parts = [
        f"User note: {entry.get('user_note', '')}",
        f"Title: {entry.get('title', '')}",
        f"Author: {entry.get('author', '')} {entry.get('author_handle', '')}",
        f"Source: {entry.get('source_platform', '')} {entry.get('source_url', '')}",
        f"Tags: {' '.join(entry.get('tags') or [])}",
        f"Summary: {entry.get('summary') or ''}",
        "Insights: " + " ".join(entry.get("key_insights") or []),
        f"Content: {entry.get('content', '')}",
    ]
    return "\n".join(parts).strip()


def canonical_embedding_input(entry: dict) -> str:
    return embedding_document(entry)[:MAX_EMBEDDING_CHARS]


def provider_input(entry: dict, provider) -> str:
    """Exactly what the provider receives, after its own document prefix."""
    document = canonical_embedding_input(entry)
    prepare = getattr(provider, "prepare_document", None)
    return prepare(document, entry.get("title", "")) if callable(prepare) else document


def content_hash(entry: dict, provider) -> str:
    """Changes exactly when the provider input changes."""
    return hashlib.sha256(provider_input(entry, provider).encode("utf-8")).hexdigest()


def _parse_vector(raw) -> Optional[list[float]]:
    try:
        return [float(value) for value in json.loads(raw)]
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


class EmbeddingStore:
    """Vectors for one provider and model, in the memory_embeddings table."""

    def __init__(self, path: Path, provider):
        self.path = Path(path)
        self.provider = provider

    def init(self) -> None:
        with connect(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    entry_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    dimensions INTEGER,
                    content_hash TEXT NOT NULL,
                    vector_json TEXT,
                    status TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (entry_id, provider, model)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_embedding_status ON memory_embeddings(status)")

    @property
    def _key(self) -> tuple:
        return (self.provider.name, self.provider.model, self.provider.dimensions)

    def hash(self, entry: dict) -> str:
        return content_hash(entry, self.provider)

    def row(self, entry_id: str) -> Optional[tuple]:
        """(provider, model, dimensions, content_hash, vector_json, status, error)."""
        self.init()
        with connect(self.path) as conn:
            return conn.execute(
                "SELECT provider, model, dimensions, content_hash, vector_json, status, error "
                "FROM memory_embeddings WHERE entry_id = ? AND provider = ? AND model = ?",
                (entry_id, self.provider.name, self.provider.model),
            ).fetchone()

    def save(self, entry_id: str, content_hash: str, status: str,
             vector: Optional[list[float]] = None, error: Optional[str] = None) -> None:
        self.init()
        now = utc_now()
        with connect(self.path) as conn:
            conn.execute(
                """
                INSERT INTO memory_embeddings
                    (entry_id, provider, model, dimensions, content_hash, vector_json,
                     status, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entry_id, provider, model) DO UPDATE SET
                    dimensions = excluded.dimensions,
                    content_hash = excluded.content_hash,
                    vector_json = excluded.vector_json,
                    status = excluded.status,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (entry_id, self.provider.name, self.provider.model,
                 len(vector) if vector else self.provider.dimensions, content_hash,
                 json.dumps(vector, separators=(",", ":")) if vector else None,
                 status, error, now, now),
            )

    def state(self, entry: dict) -> str:
        """ready, missing, stale or failed."""
        row = self.row(entry["id"])
        if not row:
            return "missing"
        if row[2] != self.provider.dimensions or row[3] != self.hash(entry):
            return "stale"
        if row[5] != "ready" or not row[4]:
            return "failed"
        return "ready"

    def _ready_rows(self, entry_ids, columns: str) -> list[tuple]:
        self.init()
        marks = ",".join("?" for _ in entry_ids)
        with connect(self.path) as conn:
            return conn.execute(
                f"SELECT {columns} FROM memory_embeddings "
                f"WHERE status = 'ready' AND provider = ? AND model = ? AND dimensions = ? "
                f"AND entry_id IN ({marks})",
                (*self._key, *tuple(entry_ids)),
            ).fetchall()

    def vectors(self, entry_ids: set[str]) -> dict[str, list[float]]:
        """Ready vectors for these ids, current or not; malformed rows skipped."""
        if not entry_ids:
            return {}
        found = {}
        for entry_id, raw in self._ready_rows(entry_ids, "entry_id, vector_json"):
            vector = _parse_vector(raw)
            if vector:
                found[entry_id] = vector
        return found

    def current_vectors(self, entries: list[dict]) -> dict[str, list[float]]:
        """Only vectors whose hash matches the entry as it is now."""
        if not entries:
            return {}
        by_id = {entry["id"]: entry for entry in entries}
        found = {}
        for entry_id, stored_hash, raw in self._ready_rows(by_id, "entry_id, content_hash, vector_json"):
            if stored_hash != self.hash(by_id[entry_id]):
                continue
            vector = _parse_vector(raw)
            if (vector is not None and len(vector) == self.provider.dimensions
                    and all(math.isfinite(value) for value in vector)):
                found[entry_id] = vector
        return found

    def stats(self) -> dict[str, int]:
        self.init()
        with connect(self.path) as conn:
            counts = dict(conn.execute(
                "SELECT status, COUNT(*) FROM memory_embeddings "
                "WHERE provider = ? AND model = ? AND dimensions = ? GROUP BY status",
                self._key,
            ).fetchall())
        return {"ready": counts.get("ready", 0), "failed": counts.get("failed", 0)}


class Embedder:
    """Makes one memory's vector current. Idempotent and safe to rerun."""

    def __init__(self, store: EmbeddingStore, current_entry: Callable[[str], Optional[dict]],
                 on_change: Callable[[], None] = lambda: None):
        self.store = store
        self.provider = store.provider
        self._current = current_entry
        self._on_change = on_change

    async def ensure(self, entry: dict, force: bool = False, _attempt: int = 0) -> str:
        """embedded, unchanged, failed or stale. Reuses a vector only when provider,
        model, dimensions and content hash all still match."""
        expected = self.store.hash(entry)
        existing = self.store.row(entry["id"])
        if (not force and existing
                and existing[:4] == (self.provider.name, self.provider.model,
                                     self.provider.dimensions, expected)
                and existing[5] == "ready" and existing[4]):
            return "unchanged"

        try:
            vector = await self.provider.embed_document(
                provider_input(entry, self.provider), title=entry.get("title", ""))
            if not vector or any(not math.isfinite(float(value)) for value in vector):
                raise ValueError("invalid embedding vector")
            error = None
        except Exception as exc:
            vector, error = None, f"{type(exc).__name__}: {str(exc)[:300]}"

        # The note may have changed while the provider was working. Never let an
        # older result overwrite the newer state; retry with the current entry.
        current = self._current(entry["id"])
        if current and self.store.hash(current) != expected:
            logger.info(f"[Embedding] Discarding superseded "
                        f"{'failure' if error else 'vector'} for {entry['id']}")
            if _attempt >= 2:
                return "stale"
            return await self.ensure(current, force=force, _attempt=_attempt + 1)

        if error:
            self.store.save(entry["id"], expected, "failed", error=error)
            self._on_change()
            logger.warning(f"[Embedding] Deferred {entry['id']}: {error}")
            return "failed"
        self.store.save(entry["id"], expected, "ready", vector=vector)
        self._on_change()
        logger.info(f"[Embedding] Indexed {entry['id']} ({len(vector)} dimensions)")
        return "embedded"
