"""Request and result shapes shared by the API and the pipeline."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class IngestPayload(BaseModel):
    type: str = Field(..., description="tweet, thread, youtube, article, podcast")
    source_url: str = Field(..., description="Canonical URL of the source")
    source_platform: str = Field(..., description="x, youtube, medium, substack, other")
    author: str = Field(default="", description="Display name")
    author_handle: str = Field(default="", description="Normalized handle")
    title: str = Field(default="", description="Headline or first line")
    captured_at: str = Field(..., description="ISO 8601 timestamp of capture")
    published_at: Optional[str] = Field(default=None, description="Original publish date")
    content: str = Field(default="", description="Raw text content")
    selection: Optional[str] = Field(default=None, description="User-selected text if any")
    user_note: Optional[str] = Field(default=None, max_length=500, description="Optional user-authored context")


class UserNoteUpdate(BaseModel):
    user_note: str = Field(default="", max_length=500)


class SetupUpdate(BaseModel):
    vault_path: str = Field(..., max_length=4096)
    provider: str = Field(default="ollama", pattern="^(none|ollama)$")


class PageContext(BaseModel):
    url: str = Field(..., max_length=2048)
    title: str = Field(default="", max_length=500)
    description: str = Field(default="", max_length=1000)
    text: str = Field(default="", max_length=6000)


class EnrichmentResult(BaseModel):
    """Provider-neutral structured enrichment result."""
    tags: list[str] = Field(default_factory=list, description="3-7 lowercase topical tags")
    summary: str = Field(default="", description="One-sentence summary of the core idea")
    key_insights: list[str] = Field(default_factory=list, description="2-5 standalone insights")
