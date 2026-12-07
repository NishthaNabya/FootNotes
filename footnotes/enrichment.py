"""Enrichment: tags, summary and insights from the active provider. Never raises."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from .models import EnrichmentResult

logger = logging.getLogger("footnotes")

MAX_ENRICHMENT_CHARS = 100_000  # long transcripts add little to tags

ENRICHMENT_PROMPT = """You are a research librarian organizing someone's personal knowledge graph. Analyze this content and extract:

- 3-7 lowercase topical tags (single words or hyphenated phrases, no spaces)
- A one-sentence summary capturing the core idea in the author's voice
- 2-5 standalone insights — each should be readable on its own, without needing the original

Be concrete. Avoid filler like "discusses" or "talks about". If the content is thin, return fewer tags and insights rather than padding."""


def empty_enrichment(ok: bool = False, reason: str = "") -> dict:
    return {"ok": ok, "tags": [], "summary": None, "key_insights": [], "reason": reason}


async def enrich(provider, payload, limit: asyncio.Semaphore,
                 video_path: Optional[str] = None) -> dict:
    """{"ok", "tags", "summary", "key_insights"}; ok is False with a reason on any failure."""
    if not provider.enrichment_available:
        return empty_enrichment(reason=f"{provider.name}_unavailable")
    async with limit:
        try:
            text = payload.content or payload.title or payload.source_url
            if not text.strip():
                return empty_enrichment(reason="no_content")
            result = await provider.enrich(text[:MAX_ENRICHMENT_CHARS], ENRICHMENT_PROMPT,
                                           EnrichmentResult, video_path=video_path)
            return {"ok": True, "tags": result.tags, "summary": result.summary or None,
                    "key_insights": result.key_insights}
        except Exception as exc:
            logger.error(f"[Provider:{provider.name}] Enrichment failed: "
                         f"{type(exc).__name__}: {str(exc)[:200]}")
            return empty_enrichment(reason=type(exc).__name__)
