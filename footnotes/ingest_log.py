"""IngestLog: capture status in SQLite (dedupe by URL, retries, pending notes, resume)."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from .sqlite import connect, utc_now
from .urls import normalize_url

logger = logging.getLogger("footnotes")

# Accepted, Markdown not written yet. The payload is kept only in these states.
IN_FLIGHT_STATUSES = ("queued", "processing", "retrying")
# A URL in one of these states is not captured again.
ACTIVE_STATUSES = ("queued", "processing", "retrying", "enriched", "ingested")


class IngestLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def init(self) -> None:
        """Create or migrate the table. Safe to call repeatedly."""
        with connect(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ingest_log (
                    id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    normalized_url TEXT,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    retries INTEGER DEFAULT 0,
                    user_note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ingest_log)")}
            if "normalized_url" not in columns:
                logger.info("[DB] Migrating ingest_log: adding normalized_url")
                conn.execute("ALTER TABLE ingest_log ADD COLUMN normalized_url TEXT")
                for row_id, url in conn.execute("SELECT id, source_url FROM ingest_log").fetchall():
                    conn.execute("UPDATE ingest_log SET normalized_url = ? WHERE id = ?",
                                 (normalize_url(url), row_id))
            if "user_note" not in columns:
                logger.info("[DB] Migrating ingest_log: adding user_note")
                conn.execute("ALTER TABLE ingest_log ADD COLUMN user_note TEXT")
            if "payload_json" not in columns:
                logger.info("[DB] Migrating ingest_log: adding payload_json")
                conn.execute("ALTER TABLE ingest_log ADD COLUMN payload_json TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_normalized_url ON ingest_log(normalized_url)")

    def record(self, entry_id: str, source_url: str, entry_type: str, status: str,
               retries: int = 0, payload=None) -> None:
        """Insert or update one capture. The payload is dropped once it leaves flight."""
        now = utc_now()
        in_flight = status in IN_FLIGHT_STATUSES
        payload_json = payload.model_dump_json() if payload is not None and in_flight else None
        with connect(self.path) as conn:
            conn.execute(
                """
                INSERT INTO ingest_log
                    (id, source_url, normalized_url, type, status, retries, payload_json,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    type = excluded.type,
                    status = excluded.status,
                    retries = excluded.retries,
                    payload_json = CASE
                        WHEN ? THEN COALESCE(excluded.payload_json, ingest_log.payload_json)
                        ELSE NULL
                    END,
                    updated_at = excluded.updated_at
                """,
                (entry_id, source_url, normalize_url(source_url), entry_type, status,
                 retries, payload_json, now, now, in_flight),
            )

    def unfinished(self) -> list[tuple]:
        """(id, source_url, type, retries, payload_json) for captures still in flight."""
        marks = ",".join("?" * len(IN_FLIGHT_STATUSES))
        with connect(self.path) as conn:
            return conn.execute(
                f"SELECT id, source_url, type, retries, payload_json FROM ingest_log "
                f"WHERE status IN ({marks}) ORDER BY created_at",
                IN_FLIGHT_STATUSES,
            ).fetchall()

    def find_by_url(self, url: str) -> Optional[tuple]:
        """(id, status) of a previous capture of this URL, best status first.
        The normalized URL, not the random entry id, is what dedupes."""
        normalized = normalize_url(url)
        if not normalized:
            return None
        with connect(self.path) as conn:
            return conn.execute(
                """
                SELECT id, status FROM ingest_log
                WHERE normalized_url = ?
                ORDER BY CASE status WHEN 'enriched' THEN 0 WHEN 'ingested' THEN 1 ELSE 2 END
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()

    def set_note(self, entry_id: str, note: str) -> bool:
        """Keep a note for a capture, including one still queued. False if unknown."""
        self.init()
        with connect(self.path) as conn:
            cursor = conn.execute("UPDATE ingest_log SET user_note = ?, updated_at = ? WHERE id = ?",
                                  (note, utc_now(), entry_id))
            return cursor.rowcount > 0

    def get_note(self, entry_id: str) -> Optional[str]:
        self.init()
        with connect(self.path) as conn:
            row = conn.execute("SELECT user_note FROM ingest_log WHERE id = ?", (entry_id,)).fetchone()
        return row[0] if row else None

    def get(self, entry_id: str) -> Optional[dict]:
        with connect(self.path) as conn:
            row = conn.execute(
                "SELECT id, source_url, type, status, retries, created_at, updated_at "
                "FROM ingest_log WHERE id = ?", (entry_id,),
            ).fetchone()
        if not row:
            return None
        keys = ("id", "source_url", "type", "status", "retries", "created_at", "updated_at")
        return dict(zip(keys, row))

    def stats(self) -> dict:
        with connect(self.path) as conn:
            return {
                "total": conn.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0],
                "by_status": dict(conn.execute(
                    "SELECT status, COUNT(*) FROM ingest_log GROUP BY status").fetchall()),
                "by_type": dict(conn.execute(
                    "SELECT type, COUNT(*) FROM ingest_log GROUP BY type").fetchall()),
            }
