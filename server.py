"""
server.py — FootNotes local service: runtime settings, the capture pipeline and the HTTP API.

The work itself lives in the footnotes/ package (one job per module). This
module holds the current settings (vault folder, provider, search index),
builds components from them, and keeps the names that tests and maintenance
scripts use.
"""

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

import search_index as search_backend
from footnotes import enrichment, extractors, recall, related, resurface
from footnotes.embeddings import Embedder, EmbeddingStore
from footnotes.enrichment import empty_enrichment as _empty_enrichment
from footnotes.extractors import is_placeholder_title, normalize_upload_date
from footnotes.ingest_log import ACTIVE_STATUSES, IngestLog
from footnotes.markdown import is_placeholder_content
from footnotes.markdown import format_entry as format_bookmark_entry
from footnotes.models import IngestPayload, PageContext, SetupUpdate, UserNoteUpdate
from footnotes.recall import useful_excerpt
from footnotes.urls import detect_platform, detect_type, extract_video_id
from footnotes.vault import MarkdownVault
from footnotes_config import FootNotesConfig, load_config, save_config
from providers import OLLAMA_EMBEDDING_DIMENSIONS, NoAIProvider, OllamaProvider

# Not used here; kept as server.<name> for tests and maintenance scripts.
from footnotes.markdown import captured_content_hash  # noqa: F401
from footnotes.models import EnrichmentResult  # noqa: F401
from footnotes.urls import normalize_url  # noqa: F401
from footnotes.vault import TYPE_FOLDERS  # noqa: F401

load_dotenv()
PRODUCT_MODE = os.getenv("FOOTNOTES_PRODUCT_MODE", "").lower() in ("1", "true", "yes")
PRODUCT_CONFIG = load_config() if PRODUCT_MODE else None

# ──────────────────────────────────────────────
# Settings
# ──────────────────────────────────────────────

VAULT_DIR = (
    Path(os.getenv("FOOTNOTES_VAULT_DIR", "")).expanduser()
    if os.getenv("FOOTNOTES_VAULT_DIR", "").strip()
    else PRODUCT_CONFIG.resolved_vault_path
    if PRODUCT_CONFIG is not None
    else Path(__file__).parent / "vault"
)
INGEST_LOG_DB = VAULT_DIR / "ingest.log"
# Pre-migration files; only migrate_to_obsidian.py reads them.
LEGACY_BOOKMARKS_FILE = VAULT_DIR / "bookmarks.md"
LEGACY_TRANSCRIPTS_FILE = VAULT_DIR / "transcripts.md"
VIDEOS_DIR = VAULT_DIR / "videos"

MAX_WORKER_CONCURRENCY = 3
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5
# Full MP4s cost hundreds of MB and only help the multimodal path. Opt in.
DOWNLOAD_VIDEOS = os.getenv("FOOTNOTES_DOWNLOAD_VIDEOS", "").lower() in ("1", "true", "yes")

VAULT_DIR.mkdir(parents=True, exist_ok=True)
VIDEOS_DIR.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("footnotes")

ingest_queue: asyncio.Queue = asyncio.Queue()
# Cheap insurance around find_related()'s vault-wide scan during writes.
vault_write_lock = asyncio.Lock()
llm_semaphore = asyncio.Semaphore(MAX_WORKER_CONCURRENCY)


def build_intelligence_provider(provider_name: str):
    if provider_name == "ollama":
        config = load_config()
        return OllamaProvider(
            base_url=os.getenv("FOOTNOTES_OLLAMA_URL", "http://127.0.0.1:11434"),
            embedding_model=os.getenv("FOOTNOTES_OLLAMA_EMBEDDING_MODEL", config.ollama_embedding_model),
            enrichment_model=os.getenv("FOOTNOTES_OLLAMA_ENRICHMENT_MODEL", config.ollama_enrichment_model),
            dimensions=OLLAMA_EMBEDDING_DIMENSIONS,
        )
    return NoAIProvider()


def selected_provider_name(config: Optional[FootNotesConfig]) -> str:
    override = os.getenv("FOOTNOTES_INTELLIGENCE_PROVIDER", "").strip().lower()
    if override:
        return override if override in {"ollama", "none"} else "none"
    if config is not None and config.provider in {"ollama", "none"}:
        return config.provider
    return "none"


def _unchecked_health(provider: str) -> dict:
    return {"provider": provider, "runtime_available": False, "embedding_ready": False,
            "enrichment_ready": False, "missing_models": [], "message": "Not checked yet."}


ACTIVE_PROVIDER_NAME = selected_provider_name(PRODUCT_CONFIG)
intelligence_provider = build_intelligence_provider(ACTIVE_PROVIDER_NAME)
embedding_provider = intelligence_provider
provider_health = _unchecked_health(ACTIVE_PROVIDER_NAME)

# LanceDB index, opened at startup. Basic search is the fallback until it's ready.
SEARCH_MODE = os.getenv("FOOTNOTES_SEARCH", "index").lower()  # "index" | "basic"
# 0.25 is tuned for embeddinggemma; set the variable to "" for no floor.
_min_similarity = os.getenv("FOOTNOTES_SEARCH_MIN_SIMILARITY", "0.25").strip()
SEARCH_MIN_SIMILARITY = float(_min_similarity) if _min_similarity else None
_search: "search_backend.SearchIndex" = search_backend.DisabledSearchIndex()
_search_ready = False
_search_task: Optional[asyncio.Task] = None

# Page matches, in memory only: never written to SQLite or Markdown.
resurface_cache: dict[str, tuple[float, dict]] = {}
embedding_reconciliation = {"running": False, "processed_this_session": 0, "last_result": "idle"}


def configure_runtime(vault_path: Path, provider: str) -> None:
    """Switch to the folder and provider chosen in setup. Existing memories are not rewritten."""
    global VAULT_DIR, INGEST_LOG_DB, LEGACY_BOOKMARKS_FILE, LEGACY_TRANSCRIPTS_FILE, VIDEOS_DIR
    global embedding_provider, intelligence_provider, provider_health, ACTIVE_PROVIDER_NAME

    VAULT_DIR = Path(vault_path).expanduser().resolve()
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    INGEST_LOG_DB = VAULT_DIR / "ingest.log"
    LEGACY_BOOKMARKS_FILE = VAULT_DIR / "bookmarks.md"
    LEGACY_TRANSCRIPTS_FILE = VAULT_DIR / "transcripts.md"
    VIDEOS_DIR = VAULT_DIR / "videos"
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

    ACTIVE_PROVIDER_NAME = provider if provider in {"ollama", "none"} else "none"
    intelligence_provider = build_intelligence_provider(ACTIVE_PROVIDER_NAME)
    embedding_provider = intelligence_provider
    provider_health = _unchecked_health(ACTIVE_PROVIDER_NAME)
    resurface_cache.clear()
    init_ingest_log()
    configure_search_index()


def configure_search_index(path: Optional[Path] = None, enabled: bool = True) -> None:
    """Open the derived search index for the current vault (or switch it off)."""
    global _search, _search_ready
    _search_ready = False
    if not enabled or SEARCH_MODE == "basic":
        _search = search_backend.DisabledSearchIndex()
        return
    _search = search_backend.open_index(path or VAULT_DIR / ".search",
                                        min_similarity=SEARCH_MIN_SIMILARITY)


def search_index() -> "search_backend.SearchIndex":
    return _search


# ──────────────────────────────────────────────
# Components for the current settings
# ──────────────────────────────────────────────
# Built on demand from the settings above, so changing a setting (setup, or a
# test pointing VAULT_DIR elsewhere) takes effect on the next call.

_vault: Optional[MarkdownVault] = None


def vault() -> MarkdownVault:
    """The vault for VAULT_DIR; kept while the folder is the same so its parse cache lasts."""
    global _vault
    if _vault is None or _vault.root != Path(VAULT_DIR):
        _vault = MarkdownVault(VAULT_DIR)
    return _vault


def ingest_log() -> IngestLog:
    return IngestLog(INGEST_LOG_DB)


def embedding_store() -> EmbeddingStore:
    return EmbeddingStore(INGEST_LOG_DB, embedding_provider)


def _find_entry(entry_id: str) -> Optional[dict]:
    return vault().get(entry_id)


# ── names kept for tests and maintenance scripts ──

def init_ingest_log() -> None:
    ingest_log().init()
    embedding_store().init()


def log_ingest_entry(entry_id, source_url, entry_type, status, retries=0, payload=None):
    ingest_log().record(entry_id, source_url, entry_type, status, retries, payload)


def find_existing_entry(url: str) -> Optional[tuple]:
    return ingest_log().find_by_url(url)


def set_ingest_user_note(entry_id: str, user_note: str) -> bool:
    return ingest_log().set_note(entry_id, user_note)


def get_ingest_user_note(entry_id: str) -> Optional[str]:
    return ingest_log().get_note(entry_id)


def iter_entry_files():
    return vault().files()


def parse_entry_file(path: Path) -> Optional[dict]:
    return vault().parse(path)


def load_vault_entries() -> list[dict]:
    return vault().entries()


def entry_path(payload: IngestPayload, entry_id: str) -> Path:
    return vault().path_for(payload, entry_id)


def find_related(tags: list[str], exclude_id: str, entries: list[dict] = None) -> list[tuple]:
    return vault().find_related(tags, exclude_id, entries)


def rebuild_related_links() -> int:
    return vault().rebuild_related_links()


def embedding_content_hash(entry: dict) -> str:
    return embedding_store().hash(entry)


def _embedding_row(entry_id: str) -> Optional[tuple]:
    return embedding_store().row(entry_id)


def _save_embedding_state(entry_id, content_hash, status, vector=None, error=None) -> None:
    embedding_store().save(entry_id, content_hash, status, vector, error)
    resurface_cache.clear()


def embedding_state(entry: dict) -> str:
    return embedding_store().state(entry)


def load_embedding_vectors(entry_ids: set[str]) -> dict[str, list[float]]:
    return embedding_store().vectors(entry_ids)


def load_current_embedding_vectors(entries: list[dict]) -> dict[str, list[float]]:
    return embedding_store().current_vectors(entries)


def embedding_stats() -> dict[str, int]:
    return embedding_store().stats()


# Blocking extractors run in a thread. These names are patched in tests.

async def extract_article_content(url: str) -> Optional[str]:
    return await asyncio.to_thread(extractors.article_text, url)


async def extract_youtube_metadata(url: str) -> dict:
    return await asyncio.to_thread(extractors.youtube_metadata, url)


async def get_youtube_transcript(video_id: str) -> Optional[str]:
    return await asyncio.to_thread(extractors.youtube_transcript, video_id)


async def download_video_locally(url: str, video_id: str) -> Optional[str]:
    return await asyncio.to_thread(extractors.download_video, url, video_id, VIDEOS_DIR)


# ──────────────────────────────────────────────
# Provider
# ──────────────────────────────────────────────


async def verify_provider() -> bool:
    global provider_health
    try:
        provider_health = await intelligence_provider.check_health()
    except Exception as exc:
        provider_health = {**_unchecked_health(intelligence_provider.name),
                           "message": f"Provider unavailable: {type(exc).__name__}"}
    level = logger.info if provider_health.get("enrichment_ready") else logger.warning
    level(f"[Provider:{intelligence_provider.name}] {provider_health.get('message', 'Unavailable')}")
    return bool(provider_health.get("embedding_ready") and provider_health.get("enrichment_ready"))


async def enrich_with_llm(payload: IngestPayload, video_path: Optional[str] = None) -> dict:
    return await enrichment.enrich(intelligence_provider, payload, llm_semaphore, video_path)


# ──────────────────────────────────────────────
# Embeddings and the search index
# ──────────────────────────────────────────────


async def ensure_entry_embedding(entry: dict, force: bool = False) -> str:
    """Make one memory's vector current, then refresh its search entry."""
    embedder = Embedder(embedding_store(), _find_entry, on_change=resurface_cache.clear)
    outcome = await embedder.ensure(entry, force=force)
    await index_memory(entry)
    return outcome


def embedding_progress() -> dict:
    """Counts by state over the Markdown memories, including ones with no row yet."""
    store = embedding_store()
    counts = {"ready": 0, "missing": 0, "stale": 0, "failed": 0}
    for entry in load_vault_entries():
        state = store.state(entry)
        counts[state] = counts.get(state, 0) + 1
    return {**counts, "total": sum(counts.values()),
            "pending": counts["missing"] + counts["stale"] + counts["failed"],
            **embedding_reconciliation}


async def reconcile_embedding_batch(limit: int = 1) -> dict[str, int]:
    """Repair a tiny, resumable batch of missing or stale vectors."""
    outcomes = {"embedded": 0, "unchanged": 0, "failed": 0, "stale": 0}
    if limit <= 0 or not embedding_provider.available:
        return outcomes
    store = embedding_store()
    for entry in [e for e in load_vault_entries() if store.state(e) != "ready"][:limit]:
        outcome = await ensure_entry_embedding(entry)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return outcomes


async def embedding_reconciliation_worker() -> None:
    """Slow background repair; never delays startup."""
    session_limit = max(0, int(os.getenv("FOOTNOTES_BACKGROUND_BACKFILL_LIMIT", "5")))
    interval = max(5.0, float(os.getenv("FOOTNOTES_BACKGROUND_BACKFILL_INTERVAL", "30")))
    if not PRODUCT_MODE or session_limit == 0:
        return
    await asyncio.sleep(min(interval, 10.0))
    embedding_reconciliation["running"] = True
    try:
        while embedding_reconciliation["processed_this_session"] < session_limit:
            if not embedding_provider.available:
                await verify_provider()
                embedding_reconciliation["last_result"] = "provider unavailable"
                await asyncio.sleep(interval)
                continue
            outcomes = await reconcile_embedding_batch(limit=1)
            processed = sum(outcomes.values())
            if not processed:
                embedding_reconciliation["last_result"] = "current"
                return
            embedding_reconciliation["processed_this_session"] += processed
            embedding_reconciliation["last_result"] = next(
                (name for name, count in outcomes.items() if count), "idle")
            await asyncio.sleep(interval)
    finally:
        embedding_reconciliation["running"] = False


def memory_doc(entry: dict, has_vector: bool) -> "search_backend.MemoryDoc":
    """The index row for an entry; its hash changes with the text or vector presence."""
    return search_backend.MemoryDoc(
        id=entry["id"],
        title=entry.get("title", ""),
        author=" ".join(p for p in (entry.get("author", ""), entry.get("author_handle", "")) if p),
        note=entry.get("user_note", "") or "",
        body=entry.get("content", "") or "",
        tags=tuple(entry.get("tags") or ()),
        summary=entry.get("summary") or "",
        content_hash=f"{embedding_content_hash(entry)}:{'v' if has_vector else '-'}",
    )


async def index_memory(entry: dict) -> None:
    """Upsert one memory. Never raises."""
    if not _search.enabled:
        return
    try:
        vector = load_current_embedding_vectors([entry]).get(entry["id"])
        await asyncio.to_thread(_search.upsert, memory_doc(entry, bool(vector)), vector)
    except Exception as exc:
        logger.warning(f"[Search] Could not index {entry['id']}: {type(exc).__name__}: {exc}")


def start_search_reconcile() -> asyncio.Task:
    global _search_task
    _search_task = asyncio.create_task(reconcile_search_index())
    return _search_task


async def reconcile_search_index() -> dict:
    """Sync the index with the vault."""
    global _search_ready
    if not _search.enabled:
        return {}
    try:
        entries = load_vault_entries()
        vectors = load_current_embedding_vectors(entries)
        docs = [memory_doc(entry, entry["id"] in vectors) for entry in entries]
        result = await asyncio.to_thread(search_backend.reconcile, _search, docs, vectors.get)
        _search_ready = True
        logger.info("[Search] Index ready: %(added)d added, %(updated)d updated, "
                    "%(removed)d removed" % result)
        return result
    except Exception as exc:
        logger.warning(f"[Search] Index rebuild failed; using basic search: {exc}")
        return {}


# ──────────────────────────────────────────────
# Recall, Related, Resurface
# ──────────────────────────────────────────────


async def _query_vector(text: str) -> Optional[list[float]]:
    if not embedding_provider.available:
        return None
    try:
        return await embedding_provider.embed_query(text)
    except Exception as exc:
        logger.warning(f"[Recall] Semantic query unavailable; using lexical search: "
                       f"{type(exc).__name__}: {str(exc)[:160]}")
        return None


async def hybrid_recall(entries: list[dict], query: str) -> list[dict]:
    """Search: the index when ready, else basic ranking (words plus optional meaning)."""
    query_vector = await _query_vector(query)
    if _search.enabled and _search_ready:
        try:
            by_id = {entry["id"]: entry for entry in entries}
            hits = await asyncio.to_thread(_search.search, query, query_vector, max(len(by_id), 1))
            return [
                recall.indexed_result(by_id[hit.memory_id], hit, query,
                                      search_backend.best_passage(by_id[hit.memory_id].get("content", ""), query))
                for hit in hits if hit.memory_id in by_id
            ]
        except Exception as exc:
            logger.warning(f"[Search] Index search failed; using basic search: {exc}")
    vectors = load_embedding_vectors({entry["id"] for entry in entries}) if query_vector else {}
    return recall.rank_entries(entries, query, query_vector, vectors)


def related_memories(entries: list[dict], entry_id: str,
                     limit: int = related.DEFAULT_LIMIT) -> list[dict]:
    return related.related_memories(entries, entry_id, load_current_embedding_vectors, limit)


async def contextual_resurface(page: PageContext, entries: list[dict],
                               limit: int = resurface.DEFAULT_LIMIT) -> dict:
    """Match one temporary page against saved memories; the page is never stored."""
    limit = max(1, min(limit, resurface.MAX_LIMIT))
    context = resurface.page_text(page)
    cache = resurface.ResurfaceCache(resurface_cache)
    key = cache.key(embedding_provider, context)
    now = time.monotonic()
    cached = cache.get(key)
    if cached:
        return cached

    candidates = resurface.other_pages(page, entries)
    results = []
    embedding_available = embedding_provider.available
    if embedding_available and context:
        try:
            query_vector = await embedding_provider.embed_query(context)
            results = resurface.semantic_matches(page, candidates, query_vector,
                                                 load_current_embedding_vectors(candidates), limit)
        except Exception:
            embedding_available = False
    if not results and not embedding_available:
        results = resurface.exact_matches(page, candidates, limit)

    response = {"count": len(results), "entries": results,
                "embedding_available": embedding_available,
                "cached": False, "context_persisted": False}
    cache.put(key, response, now)
    return response


# ──────────────────────────────────────────────
# Writing memories
# ──────────────────────────────────────────────


async def write_entry_file(payload: IngestPayload, entry_id: str, tags: list = None,
                           summary: Optional[str] = None, key_insights: list = None,
                           status: str = "ingested", content_header: str = "Content") -> Path:
    """Write one new entry file, linked by tags to entries that exist now.
    Older files keep their links until rebuild_related_links() runs."""
    async with vault_write_lock:
        text = format_bookmark_entry(
            payload=payload, entry_id=entry_id, tags=tags, summary=summary,
            key_insights=key_insights, status=status, content_header=content_header,
            related=find_related(tags or [], entry_id),
        )
        path = entry_path(payload, entry_id)
        await asyncio.to_thread(vault().write, path, text)
    return path


async def persist_user_note_to_markdown(entry_id: str, user_note: str) -> Optional[dict]:
    """Update only user_note; every other byte is kept. None if not written yet."""
    async with vault_write_lock:
        return vault().set_user_note(entry_id, user_note)


# ──────────────────────────────────────────────
# Capture pipeline
# ──────────────────────────────────────────────


async def _fill_youtube(payload: IngestPayload) -> Optional[str]:
    """Real title, channel, date and transcript for a video. Returns the video path if downloaded."""
    video_id = extract_video_id(payload.source_url)
    if not video_id:
        return None
    logger.info(f"[Worker] YouTube video detected: {video_id}")
    metadata = await extract_youtube_metadata(payload.source_url)
    if metadata:
        if metadata.get("title") and is_placeholder_title(payload.title):
            payload.title = metadata["title"]
        if metadata.get("channel") and not payload.author:
            payload.author = metadata["channel"]
            payload.author_handle = metadata.get("channel_id") or metadata["channel"].lower().replace(" ", "_")
        if metadata.get("upload_date"):
            payload.published_at = normalize_upload_date(metadata["upload_date"])
        logger.info(f"[Worker] YouTube metadata: {payload.title} by {payload.author}")

    if not payload.content.strip():
        transcript = await get_youtube_transcript(video_id)
        description = (metadata or {}).get("description", "").strip()
        if transcript:
            payload.content = transcript
        elif description:
            # Usually enough for tags when captions are off.
            payload.content = f"[No transcript — video description]\n\n{description}"
            logger.info("[Worker] Using video description as fallback content")
        else:
            payload.content = f"[No transcript available for this video]\n\nURL: {payload.source_url}"
            logger.warning(f"[Worker] No transcript or description for {video_id}")

    if DOWNLOAD_VIDEOS:
        # Awaited: enrichment can't read a file that is still downloading.
        logger.info("[Worker] Downloading video (FOOTNOTES_DOWNLOAD_VIDEOS=1)")
        return await download_video_locally(payload.source_url, video_id)
    return None


async def _fill_article(payload: IngestPayload) -> None:
    logger.info(f"[Worker] Article has no content. Extracting from {payload.source_url}")
    extracted = await extract_article_content(payload.source_url)
    if extracted:
        payload.content = extracted
        logger.info(f"[Worker] Article extraction succeeded: {len(extracted)} chars")
    elif payload.selection:
        payload.content = f"[User selection]\n\n{payload.selection}"
        logger.info(f"[Worker] Falling back to user selection: {len(payload.selection)} chars")
    else:
        payload.content = (f"[Failed to extract content from {payload.source_url}]\n\n"
                           "The page could not be parsed. The URL has been saved for reference.")
        logger.warning(f"[Worker] Article extraction failed: {payload.source_url}")


async def process_payload(payload: IngestPayload, entry_id: str) -> str:
    """Extract, enrich and write one capture. Returns its status; raises so the worker can retry."""
    # A note can arrive while queued; SQLite holds it until the Markdown exists.
    pending_note = get_ingest_user_note(entry_id)
    if pending_note is not None:
        payload.user_note = pending_note

    payload.type = detect_type(payload.source_url, payload.type)
    payload.source_platform = detect_platform(payload.source_url) or payload.source_platform
    is_youtube = payload.type == "youtube"

    video_path = None
    if is_youtube:
        video_path = await _fill_youtube(payload)
    elif payload.type == "article" and not payload.content.strip():
        await _fill_article(payload)

    if is_placeholder_content(payload.content):
        logger.warning(f"[Worker] Nothing extractable, skipping enrichment: {payload.source_url}")
        enriched = _empty_enrichment(ok=False, reason="no_extractable_content")
    else:
        enriched = await enrich_with_llm(payload, video_path=video_path)

    # "enriched" claims tags/summary/insights exist; otherwise saved but not understood.
    status = "enriched" if enriched.get("ok") else "ingested"
    if not enriched.get("ok"):
        logger.warning(f"[Worker] Saving without enrichment "
                       f"(reason: {enriched.get('reason') or 'unknown'}): {payload.source_url}")

    has_transcript = is_youtube and payload.content and not payload.content.startswith("[No transcript")
    target = await write_entry_file(
        payload=payload, entry_id=entry_id, tags=enriched.get("tags", []),
        summary=enriched.get("summary"), key_insights=enriched.get("key_insights", []),
        status=status, content_header="Transcript" if has_transcript else "Content",
    )
    logger.info(f"[Worker] Saved to {target.relative_to(VAULT_DIR)} ({status}): "
                f"{payload.title or payload.source_url}")

    # A note that arrived during the write.
    latest_note = get_ingest_user_note(entry_id)
    if latest_note is not None and latest_note != (payload.user_note or ""):
        if await persist_user_note_to_markdown(entry_id, latest_note):
            payload.user_note = latest_note

    # Markdown is the durable capture; embedding only after it, and it can't reject the save.
    written = parse_entry_file(target)
    if written:
        await ensure_entry_embedding(written)
    return status


async def background_worker():
    """Process the queue: skip duplicates, retry up to MAX_ATTEMPTS, then save a stub so the URL is kept."""
    logger.info("[Worker] Background worker started.")
    while True:
        queued_item = await ingest_queue.get()
        try:
            if isinstance(queued_item, tuple):
                payload, entry_id = queued_item
            else:  # maintenance and tests may enqueue a bare payload
                payload, entry_id = queued_item, str(uuid.uuid4())
            existing = find_existing_entry(payload.source_url)
            if existing and existing[0] != entry_id and existing[1] in ("enriched", "ingested"):
                logger.info(f"[Worker] Skipping duplicate ({existing[1]}): {payload.source_url}")
                continue

            # Record the real type, not the caller's guess.
            payload.type = detect_type(payload.source_url, payload.type)
            logger.info(f"[Worker] Processing: {payload.source_url} (id={entry_id})")
            log_ingest_entry(entry_id, payload.source_url, payload.type, "processing", payload=payload)

            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    status = await process_payload(payload, entry_id)
                    log_ingest_entry(entry_id, payload.source_url, payload.type, status, attempt - 1)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"[Worker] Attempt {attempt}/{MAX_ATTEMPTS} failed for "
                                 f"{payload.source_url}: {type(e).__name__}: {e}")
                    if attempt < MAX_ATTEMPTS:
                        log_ingest_entry(entry_id, payload.source_url, payload.type,
                                         "retrying", attempt, payload)
                        await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)
                        continue
                    try:
                        pending_note = get_ingest_user_note(entry_id)
                        if pending_note is not None:
                            payload.user_note = pending_note
                        await write_entry_file(payload=payload, entry_id=entry_id, status="failed")
                    except Exception as write_err:
                        logger.error(f"[Worker] Could not even write stub: {write_err}")
                    log_ingest_entry(entry_id, payload.source_url, payload.type, "failed", attempt)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[Worker] Unexpected error in worker loop: {e}")
        finally:
            ingest_queue.task_done()


def recover_unfinished_captures(queue: asyncio.Queue) -> dict:
    """Resume captures a restart interrupted. Already written: take the file's
    status. Has a payload: requeue. No payload (pre-migration): mark abandoned
    so the URL can be saved again."""
    log = ingest_log()
    rows = log.unfinished()
    result = {"requeued": 0, "already_written": 0, "abandoned": 0}
    if not rows:
        return result
    written = {entry["id"]: entry for entry in load_vault_entries()}
    for entry_id, source_url, entry_type, retries, payload_json in rows:
        if entry_id in written:
            log.record(entry_id, source_url, entry_type, written[entry_id].get("status") or "ingested", retries or 0)
            result["already_written"] += 1
        elif payload_json:
            payload = IngestPayload.model_validate_json(payload_json)
            log.record(entry_id, source_url, entry_type, "queued", retries or 0, payload)
            queue.put_nowait((payload, entry_id))
            result["requeued"] += 1
        else:
            log.record(entry_id, source_url, entry_type, "abandoned", retries or 0)
            result["abandoned"] += 1
    logger.info("[Recovery] Unfinished captures: %(requeued)d requeued, "
                "%(already_written)d already written, %(abandoned)d abandoned" % result)
    return result


# ──────────────────────────────────────────────
# App
# ──────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_ingest_log()
    recover_unfinished_captures(ingest_queue)
    configure_search_index()
    tasks = (
        start_search_reconcile(),
        asyncio.create_task(verify_provider()),
        asyncio.create_task(background_worker()),
        asyncio.create_task(embedding_reconciliation_worker()),
    )
    logger.info("[Server] FootNotes V2 ingestion server started.")
    yield
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    logger.info("[Server] FootNotes V2 ingestion server stopped.")


app = FastAPI(title="FootNotes Ingestion Server", version="0.1.0", lifespan=lifespan)


def onboarding_assets_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "onboarding"


def font_assets_dir() -> Path:
    if getattr(sys, "_MEIPASS", None):
        return Path(sys._MEIPASS) / "fonts"
    return Path(__file__).parent / "extension" / "fonts"


def log_file() -> Path:
    return Path.home() / "Library" / "Logs" / "FootNotes" / "footnotes.log"


def require_local_setup_origin(request: Request) -> None:
    origin = request.headers.get("origin", "")
    if origin and origin not in {"http://localhost:8000", "http://127.0.0.1:8000"}:
        raise HTTPException(status_code=403, detail="Local FootNotes setup only")


# ── setup surface ──

@app.get("/footnotes", include_in_schema=False)
async def footnotes_home():
    return FileResponse(onboarding_assets_dir() / "index.html")


@app.get("/footnotes/{asset_name}", include_in_schema=False)
async def footnotes_asset(asset_name: str):
    if asset_name not in {"app.js", "style.css"}:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(onboarding_assets_dir() / asset_name)


@app.get("/footnotes/fonts/{font_name}", include_in_schema=False)
async def footnotes_font(font_name: str):
    if font_name not in {"InstrumentSans-Variable.ttf", "InstrumentSerif-Regular.ttf"}:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(font_assets_dir() / font_name)


@app.get("/footnotes-api/setup")
async def setup_status():
    await verify_provider()
    config = load_config()
    return {
        "version": app.version,
        "setup_complete": config.setup_complete,
        "vault_path": str(VAULT_DIR if PRODUCT_MODE else config.resolved_vault_path),
        "provider": intelligence_provider.name,
        "provider_available": bool(provider_health.get("runtime_available")),
        "provider_health": provider_health,
        "service": "running",
        "semantic_memory": embedding_progress(),
        "resurfacing": "off by default; managed in the Chrome extension",
        "log_path": str(log_file()),
    }


@app.post("/footnotes-api/choose-folder")
async def choose_storage_folder(request: Request):
    require_local_setup_origin(request)
    if sys.platform != "darwin":
        raise HTTPException(status_code=501, detail="Folder picker is currently available on macOS")
    script = 'POSIX path of (choose folder with prompt "Choose where your FootNotes memories live")'
    result = await asyncio.to_thread(subprocess.run, ["/usr/bin/osascript", "-e", script],
                                     capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        return {"cancelled": True}
    return {"cancelled": False, "vault_path": result.stdout.strip().rstrip("/")}


@app.get("/footnotes-api/ollama-status")
async def ollama_setup_status():
    """Check the local runtime without changing active settings."""
    candidate = OllamaProvider(
        base_url=os.getenv("FOOTNOTES_OLLAMA_URL", "http://127.0.0.1:11434"),
        embedding_model=os.getenv("FOOTNOTES_OLLAMA_EMBEDDING_MODEL", "embeddinggemma"),
        enrichment_model=os.getenv("FOOTNOTES_OLLAMA_ENRICHMENT_MODEL", "qwen3:1.7b"),
        dimensions=OLLAMA_EMBEDDING_DIMENSIONS,
    )
    try:
        return await candidate.check_health()
    finally:
        await candidate.aclose()


@app.post("/footnotes-api/setup")
async def save_setup(update: SetupUpdate, request: Request):
    require_local_setup_origin(request)
    vault_path = Path(update.vault_path).expanduser()
    if not vault_path.is_absolute():
        raise HTTPException(status_code=400, detail="Choose an absolute storage location")
    try:
        vault_path.mkdir(parents=True, exist_ok=True)
        if not vault_path.is_dir():
            raise OSError("not a folder")
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"FootNotes cannot use that folder: {exc}") from exc

    config = FootNotesConfig(setup_complete=True, vault_path=str(vault_path.resolve()),
                             provider=update.provider)
    save_config(config)
    configure_runtime(config.resolved_vault_path, config.provider)
    await verify_provider()
    start_search_reconcile()
    ready = provider_health.get("embedding_ready") and provider_health.get("enrichment_ready")
    return {
        "status": "saved",
        "provider_available": bool(provider_health.get("runtime_available")),
        "provider_health": provider_health,
        "vault_path": str(VAULT_DIR),
        "message": ("FootNotes is ready. Your intelligence provider is connected." if ready
                    else "FootNotes is ready. Capture and exact Recall work without semantic memory."),
    }


@app.post("/footnotes-api/stop")
async def stop_footnotes(request: Request, background_tasks: BackgroundTasks):
    require_local_setup_origin(request)
    background_tasks.add_task(os.kill, os.getpid(), signal.SIGTERM)
    return {"status": "stopping"}


@app.post("/footnotes-api/open-log")
async def open_footnotes_log(request: Request):
    require_local_setup_origin(request)
    if sys.platform != "darwin":
        raise HTTPException(status_code=501, detail="Opening the log is currently available on macOS")
    if not log_file().exists():
        raise HTTPException(status_code=404, detail="FootNotes has not created a log file yet")
    await asyncio.to_thread(subprocess.run, ["/usr/bin/open", str(log_file())],
                            check=True, capture_output=True, timeout=10)
    return {"status": "opened"}


# ── capture ──

@app.post("/ingest", status_code=202)
async def ingest(payload: IngestPayload):
    """Accept a capture and queue it. Replies at once; processing happens in the background."""
    existing = find_existing_entry(payload.source_url)
    if existing and existing[1] in ACTIVE_STATUSES:
        logger.info(f"[API] Duplicate, not queued: {payload.source_url}")
        memory = _find_entry(existing[0]) or {}
        return {
            "status": "duplicate",
            "existing_id": existing[0],
            "user_note": memory.get("user_note", "") or get_ingest_user_note(existing[0]) or "",
            "queue_size": ingest_queue.qsize(),
        }
    entry_id = str(uuid.uuid4())
    payload.type = detect_type(payload.source_url, payload.type)
    log_ingest_entry(entry_id, payload.source_url, payload.type, "queued", payload=payload)
    await ingest_queue.put((payload, entry_id))
    logger.info(f"[API] Queued: {payload.source_url} (queue size: {ingest_queue.qsize()})")
    return {"status": "accepted", "entry_id": entry_id, "queue_size": ingest_queue.qsize()}


@app.get("/health")
async def health():
    counts = vault().counts()
    return {
        "status": "healthy",
        "service": "footnotes",
        "version": app.version,
        "queue_size": ingest_queue.qsize(),
        "provider_configured": intelligence_provider.name != "none",
        "intelligence_provider": intelligence_provider.name,
        "provider_health": provider_health,
        "embedding_provider": embedding_provider.name,
        "embedding_model": embedding_provider.model,
        "embedding_available": embedding_provider.available,
        "embeddings": embedding_progress(),
        "video_download_enabled": DOWNLOAD_VIDEOS,
        "vault_dir": str(VAULT_DIR),
        "entry_counts": counts,
        "total_entries": sum(counts.values()),
    }


@app.get("/status/{entry_id}")
async def get_status(entry_id: str):
    row = ingest_log().get(entry_id)
    if not row:
        raise HTTPException(status_code=404, detail="Entry not found")
    return row


@app.get("/stats")
async def stats():
    """Counts by status; the quickest check that enrichment works."""
    return {**ingest_log().stats(), "embeddings": embedding_stats()}


# ── memories ──

@app.get("/entries")
async def list_entries(type: Optional[str] = None, status: Optional[str] = None,
                       tag: Optional[str] = None, q: Optional[str] = None,
                       limit: int = 100, offset: int = 0):
    """Entries newest first (or by relevance with q), with excerpts instead of full bodies."""
    entries = load_vault_entries()
    if type:
        entries = [e for e in entries if e["type"] == type]
    if status:
        entries = [e for e in entries if e["status"] == status]
    if tag:
        entries = [e for e in entries if tag.lower() in (t.lower() for t in e["tags"])]
    if q:
        entries = await hybrid_recall(entries, q)
    else:
        entries.sort(key=lambda e: e["captured_at"], reverse=True)
    page = entries[offset: offset + limit]
    for e in page:
        if "excerpt" not in e:
            e["excerpt"] = useful_excerpt(e, [])
        del e["content"]
    return {"total": len(entries), "count": len(page), "entries": page}


@app.get("/search")
async def search_entries(q: str, type: Optional[str] = None, status: Optional[str] = None,
                         tag: Optional[str] = None, limit: int = 20, offset: int = 0):
    """Recall; `/entries?q=...` ranks the same way."""
    result = await list_entries(type=type, status=status, tag=tag, q=q, limit=limit, offset=offset)
    result["query"] = q
    return result


@app.post("/resurface")
async def resurface_page(page: PageContext, limit: int = resurface.DEFAULT_LIMIT):
    """Match a temporary page context without saving it as browsing history."""
    return await contextual_resurface(page, load_vault_entries(), limit=limit)


@app.get("/entries/{entry_id}")
async def get_entry(entry_id: str):
    entry = _find_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Entry not found")
    return entry


@app.get("/entries/{entry_id}/related")
async def get_related_entries(entry_id: str, limit: int = related.DEFAULT_LIMIT):
    """Semantic neighbors, with shared tags where a vector is missing."""
    entries = load_vault_entries()
    if not any(entry["id"] == entry_id for entry in entries):
        raise HTTPException(status_code=404, detail="Entry not found")
    found = related_memories(entries, entry_id, limit=limit)
    return {"entry_id": entry_id, "count": len(found), "entries": found}


@app.patch("/entries/{entry_id}/note")
async def update_entry_note(entry_id: str, update: UserNoteUpdate, background_tasks: BackgroundTasks):
    """Set or clear the user's note durably, without changing the memory's content."""
    note = " ".join(update.user_note.split()).strip()
    if not set_ingest_user_note(entry_id, note):
        existing = _find_entry(entry_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Entry not found")
        # A hand-copied or legacy memory may have no ingest row yet.
        log_ingest_entry(entry_id, existing["source_url"], existing["type"], existing["status"])
        set_ingest_user_note(entry_id, note)

    entry = await persist_user_note_to_markdown(entry_id, note)
    if entry is None:
        # Still queued: the worker applies the note after writing the Markdown.
        return {"status": "pending", "entry_id": entry_id, "user_note": note}
    # The note is durable and searchable now; its vector refreshes after the reply.
    background_tasks.add_task(ensure_entry_embedding, entry)
    return {"status": "saved", "entry_id": entry_id, "user_note": note, "embedding": "scheduled"}
