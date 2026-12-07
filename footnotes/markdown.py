"""The entry file format: render, parse and edit one Markdown memory. Text in, text out; no disk."""
from __future__ import annotations

import hashlib
import re
from typing import Optional

import yaml

# Bodies we wrote ourselves because extraction found nothing. Enriching them
# would produce a confident summary of our own error message.
PLACEHOLDER_PREFIXES = (
    "[Failed to extract content from",
    "[No transcript available",
)

# Related, when present, is always the last section, so rewriting it is
# "cut from this marker onward, re-append".
RELATED_MARKER = "\n\n## Related\n\n"

# Body sits between the content header and the Context footer.
_CONTENT_BLOCK = re.compile(r"^## (?:Content|Transcript)\n\n(.*?)\n\n## Context\n", re.S | re.M)


def _dump(data: dict) -> str:
    # width: don't hard-wrap long titles into invalid continuations.
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True,
                          default_flow_style=False, width=10_000)


def single_line(value: Optional[str]) -> str:
    """Collapse whitespace; a title spanning lines breaks the frontmatter."""
    return " ".join(value.split()) if value else ""


def captured_content_hash(content: str) -> str:
    """Stable fingerprint of the original text snapshot."""
    return hashlib.sha256((content or "").strip().encode("utf-8")).hexdigest()


def is_placeholder_content(content: str) -> bool:
    return content.strip().startswith(PLACEHOLDER_PREFIXES)


def slugify(text: str, max_len: int = 60) -> str:
    """Filesystem- and Obsidian-safe slug."""
    text = re.sub(r"[^\w\s-]", "", text.lower())
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text[:max_len].rstrip("-") or "untitled"


def render_related_section(related: list[tuple]) -> str:
    if not related:
        return ""
    lines = "\n".join(f"- [[{stem}|{title}]]" for stem, title in related)
    return f"{RELATED_MARKER}{lines}"


def strip_related_section(text: str) -> str:
    """Remove a trailing Related block, if present. Idempotent."""
    idx = text.find(RELATED_MARKER)
    return text[:idx] if idx != -1 else text


def replace_related_section(text: str, related: list[tuple]) -> str:
    """The file ends with one newline whether or not Related follows."""
    return strip_related_section(text).rstrip("\n") + render_related_section(related) + "\n"


def format_entry(payload, entry_id: str, tags: list = None, summary: str = None,
                 key_insights: list = None, status: str = "ingested",
                 content_header: str = "Content", related: list = None) -> str:
    """One entry as the full text of its own file. Frontmatter goes through
    PyYAML because hand-rolled quoting silently broke on backslashes and quotes."""
    frontmatter = {
        "id": entry_id,
        "type": payload.type,
        "source_url": payload.source_url,
        "source_platform": payload.source_platform,
        "author": payload.author or "",
        "author_handle": payload.author_handle or "",
        "title": single_line(payload.title),
        "captured_at": payload.captured_at,
        "published_at": payload.published_at,
        "content_hash": captured_content_hash(payload.content),
        "user_note": payload.user_note.strip() if payload.user_note else None,
        "tags": tags or [],
        "summary": summary or None,
        "key_insights": key_insights or [],
        "status": status,
    }
    return (
        f"---\n{_dump(frontmatter)}---\n\n"
        f"## {content_header}\n\n"
        f"{payload.content}\n\n"
        "## Context\n\n"
        f"- **Original URL:** {payload.source_url}\n"
        f"- **Captured:** {payload.captured_at}\n"
        f"- **Platform:** {payload.source_platform}"
        f"{render_related_section(related or [])}\n"
    )


def _as_str(value) -> str:
    """YAML parses some scalars (dates, None) as non-strings."""
    return "" if value is None else str(value)


def _as_list(value) -> list:
    return [str(v) for v in value if v] if isinstance(value, list) else []


def parse_entry(text: str) -> Optional[dict]:
    """Fields of one entry, or None if the text isn't a FootNotes entry."""
    if not text.startswith("---\n"):
        return None
    fence = text.find("\n---\n", 4)
    if fence == -1:
        return None
    try:
        meta = yaml.safe_load(text[4:fence]) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict) or not meta.get("id"):
        return None

    match = _CONTENT_BLOCK.search(text[fence + 5:])
    content = match.group(1).strip() if match else ""
    return {
        "id": _as_str(meta.get("id")),
        "type": _as_str(meta.get("type")),
        "source_url": _as_str(meta.get("source_url")),
        "source_platform": _as_str(meta.get("source_platform")),
        "author": _as_str(meta.get("author")),
        "author_handle": _as_str(meta.get("author_handle")),
        "title": _as_str(meta.get("title")),
        "captured_at": _as_str(meta.get("captured_at")),
        "published_at": _as_str(meta.get("published_at")) or None,
        # Legacy files lack content_hash; derive it rather than rewrite them.
        "content_hash": _as_str(meta.get("content_hash")) or captured_content_hash(content),
        "user_note": _as_str(meta.get("user_note")),
        "tags": _as_list(meta.get("tags")),
        "summary": meta.get("summary") or None,
        "key_insights": _as_list(meta.get("key_insights")),
        "status": _as_str(meta.get("status")) or "ingested",
        "content": content,
    }


def set_user_note(text: str, note: str) -> Optional[str]:
    """The same text with only user_note changed; every other byte kept. None if unparseable."""
    fence = text.find("\n---\n", 4)
    if fence == -1:
        return None
    try:
        metadata = yaml.safe_load(text[4:fence]) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(metadata, dict):
        return None

    frontmatter = text[4:fence + 1]
    note_line = _dump({"user_note": note or None}).rstrip("\n")
    existing = re.search(r"(?m)^user_note\s*:", frontmatter)
    if existing:
        next_key = re.search(r"(?m)^[A-Za-z_][A-Za-z0-9_-]*\s*:", frontmatter[existing.end():])
        end = existing.end() + next_key.start() if next_key else len(frontmatter)
        frontmatter = frontmatter[:existing.start()] + note_line + "\n" + frontmatter[end:]
    else:
        tags = re.search(r"(?m)^tags\s*:", frontmatter)
        position = tags.start() if tags else len(frontmatter)
        frontmatter = frontmatter[:position] + note_line + "\n" + frontmatter[position:]
    return f"---\n{frontmatter}---\n{text[fence + 5:]}"
