"""MarkdownVault: the folder of entry files, the only original copy of the user's memories."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urlsplit

from . import markdown

# One file per entry, grouped by type. Obsidian draws graph edges between files,
# so one file per entry is what makes [[wikilinks]] useful.
TYPE_FOLDERS = {
    "tweet": "tweets",
    "thread": "tweets",
    "youtube": "youtube",
    "article": "articles",
    "podcast": "articles",  # no extraction path produces this yet
}

MAX_RELATED = 5
MIN_SHARED_TAGS = 1


def _copy(entry: dict) -> dict:
    copy = dict(entry)
    copy["tags"] = list(entry.get("tags") or [])
    copy["key_insights"] = list(entry.get("key_insights") or [])
    return copy


class MarkdownVault:
    """Reads and writes entry files under one root. Parsed files are cached by
    (mtime_ns, size, inode); writes through this object drop their cache entry."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._parsed: dict[str, tuple[tuple[int, int, int], Optional[dict]]] = {}

    # ── reading ──
    def files(self) -> Iterator[Path]:
        for folder_name in sorted(set(TYPE_FOLDERS.values())):
            folder = self.root / folder_name
            if folder.exists():
                yield from sorted(folder.glob("*.md"))

    def parse(self, path: Path) -> Optional[dict]:
        """One file as an entry dict, or None if it isn't a valid entry."""
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        entry = markdown.parse_entry(text)
        if entry is not None:
            entry["vault_file"] = path.name
            entry["vault_path"] = str(path.relative_to(self.root))
        return entry

    def entries(self) -> list[dict]:
        """Every valid entry, as copies the caller may change."""
        entries, seen = [], set()
        for path in self.files():
            key = str(path)
            seen.add(key)
            signature = _signature(path)
            cached = self._parsed.get(key)
            if cached is not None and signature is not None and cached[0] == signature:
                parsed = cached[1]
            else:
                parsed = self.parse(path)
                if signature is not None:
                    self._parsed[key] = (signature, parsed)
            if parsed:
                entries.append(_copy(parsed))
        for stale in set(self._parsed) - seen:
            del self._parsed[stale]
        return entries

    def get(self, entry_id: str) -> Optional[dict]:
        return next((e for e in self.entries() if e["id"] == entry_id), None)

    def counts(self) -> dict[str, int]:
        return {name: len(list((self.root / name).glob("*.md")))
                for name in sorted(set(TYPE_FOLDERS.values())) if (self.root / name).exists()}

    # ── writing ──
    def path_for(self, payload, entry_id: str) -> Path:
        """<root>/<type folder>/<slug>-<first 8 of id>.md; the suffix keeps equal slugs apart."""
        title = payload.title.strip()
        base = markdown.slugify(payload.title if title else
                                urlsplit(payload.source_url).netloc or payload.source_url)
        folder = self.root / TYPE_FOLDERS.get(payload.type, "articles")
        folder.mkdir(exist_ok=True)
        return folder / f"{base}-{entry_id[:8]}.md"

    def write(self, path: Path, text: str) -> None:
        self.forget(path)
        path.write_text(text, encoding="utf-8")
        self.forget(path)

    def forget(self, path: Path) -> None:
        self._parsed.pop(str(path), None)

    def set_user_note(self, entry_id: str, note: str) -> Optional[dict]:
        """Change only user_note, atomically. None if the entry isn't written yet."""
        target = next((p for p in self.files()
                       if (parsed := self.parse(p)) and parsed["id"] == entry_id), None)
        if target is None:
            return None
        updated = markdown.set_user_note(target.read_text(encoding="utf-8"), note)
        if updated is None:
            return None
        temporary = target.with_name(f".{target.name}.footnotes-note.tmp")
        temporary.write_text(updated, encoding="utf-8")
        os.replace(temporary, target)
        self.forget(target)
        return self.parse(target)

    # ── tag links (an Obsidian convenience; Related in the app uses vectors) ──
    def find_related(self, tags: list[str], exclude_id: str,
                     entries: Optional[list[dict]] = None) -> list[tuple]:
        """Up to MAX_RELATED (wikilink stem, title) pairs, by shared-tag count."""
        if not tags:
            return []
        wanted = {t.lower() for t in tags}
        scored = []
        for entry in self.entries() if entries is None else entries:
            if entry["id"] == exclude_id:
                continue
            overlap = len(wanted & {t.lower() for t in entry["tags"]})
            if overlap >= MIN_SHARED_TAGS:
                stem = Path(entry["vault_path"]).stem
                scored.append((overlap, stem, entry["title"] or stem))
        scored.sort(key=lambda t: -t[0])
        return [(stem, title) for _, stem, title in scored[:MAX_RELATED]]

    def rebuild_related_links(self) -> int:
        """Rewrite every Related section from current tags. Returns files changed."""
        entries = self.entries()
        changed = 0
        for entry in entries:
            path = self.root / entry["vault_path"]
            text = path.read_text(encoding="utf-8")
            new_text = markdown.replace_related_section(
                text, self.find_related(entry["tags"], entry["id"], entries=entries))
            if new_text != text:
                self.write(path, new_text)
                changed += 1
        return changed


def _signature(path: Path) -> Optional[tuple[int, int, int]]:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)
