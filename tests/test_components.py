"""The footnotes/ components on their own, without server.py."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from footnotes import markdown, recall, related, resurface
from footnotes.embeddings import Embedder, EmbeddingStore
from footnotes.ingest_log import IngestLog
from footnotes.models import IngestPayload, PageContext
from footnotes.urls import detect_type, normalize_url
from footnotes.vault import MarkdownVault


def payload(**overrides) -> IngestPayload:
    fields = dict(type="article", source_url="https://example.com/a", source_platform="other",
                  title="A title", captured_at="2026-12-01T00:00:00+00:00", content="Body text.")
    return IngestPayload(**{**fields, **overrides})


class FakeEmbedder:
    name, model, dimensions, available = "fake", "fake-1", 2, True

    def __init__(self, vector=(1.0, 0.0)):
        self.vector, self.calls = list(vector), 0

    async def embed_document(self, text, title=""):
        self.calls += 1
        return self.vector


class UrlTests(unittest.TestCase):
    def test_same_content_same_identity(self):
        self.assertEqual(normalize_url("https://www.youtube.com/watch?v=abcdefghijk&t=42"),
                         normalize_url("https://youtu.be/abcdefghijk"))
        self.assertEqual(normalize_url("https://twitter.com/a/status/123?s=20"),
                         normalize_url("https://x.com/b/status/123"))

    def test_url_wins_over_declared_type(self):
        self.assertEqual(detect_type("https://youtu.be/abcdefghijk", "article"), "youtube")


class MarkdownTests(unittest.TestCase):
    def test_round_trip(self):
        text = markdown.format_entry(payload(user_note="why"), "id-1", tags=["x"])
        entry = markdown.parse_entry(text)
        self.assertEqual((entry["id"], entry["content"], entry["user_note"], entry["tags"]),
                         ("id-1", "Body text.", "why", ["x"]))

    def test_set_user_note_changes_only_the_note(self):
        text = markdown.format_entry(payload(user_note="old"), "id-1")
        updated = markdown.set_user_note(text, "new")
        self.assertEqual(markdown.parse_entry(updated)["user_note"], "new")
        self.assertEqual(updated.replace("user_note: new", "user_note: old"), text)

    def test_related_section_is_replaced_not_appended(self):
        text = markdown.format_entry(payload(), "id-1", related=[("a", "A")])
        twice = markdown.replace_related_section(text, [("b", "B")])
        self.assertEqual(twice.count("## Related"), 1)
        self.assertIn("[[b|B]]", twice)


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = MarkdownVault(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_and_note(self):
        p = payload()
        self.vault.write(self.vault.path_for(p, "abcdef12-x"), markdown.format_entry(p, "abcdef12-x"))
        self.assertEqual(self.vault.entries()[0]["vault_path"], "articles/a-title-abcdef12.md")
        self.assertEqual(self.vault.set_user_note("abcdef12-x", "kept")["user_note"], "kept")
        self.assertEqual(self.vault.get("abcdef12-x")["user_note"], "kept")
        self.assertIsNone(self.vault.set_user_note("missing", "x"))

    def test_entries_are_copies(self):
        p = payload()
        self.vault.write(self.vault.path_for(p, "id-1"), markdown.format_entry(p, "id-1", tags=["t"]))
        self.vault.entries()[0]["tags"].append("changed")
        self.assertEqual(self.vault.entries()[0]["tags"], ["t"])


class IngestLogTests(unittest.TestCase):
    def test_payload_kept_only_while_in_flight(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = IngestLog(Path(tmp) / "ingest.log")
            log.init()
            log.record("id-1", "https://example.com/a?utm_source=x", "article", "queued", payload=payload())
            self.assertEqual(len(log.unfinished()), 1)
            self.assertEqual(log.find_by_url("https://www.example.com/a/"), ("id-1", "queued"))
            log.record("id-1", "https://example.com/a", "article", "ingested")
            self.assertEqual(log.unfinished(), [])


class EmbedderTests(unittest.TestCase):
    def test_reuses_a_current_vector(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeEmbedder()
            store = EmbeddingStore(Path(tmp) / "db", provider)
            entry = {"id": "m1", "title": "t", "content": "c"}
            embedder = Embedder(store, lambda _id: entry)
            run = asyncio.run
            self.assertEqual(run(embedder.ensure(entry)), "embedded")
            self.assertEqual(run(embedder.ensure(entry)), "unchanged")
            self.assertEqual((provider.calls, store.state(entry)), (1, "ready"))
            self.assertEqual(store.state({**entry, "user_note": "new"}), "stale")


class RankingTests(unittest.TestCase):
    entries = [
        {"id": "a", "title": "Sourdough starter", "content": "flour and water", "tags": ["bread"],
         "source_url": "https://a.example/1", "captured_at": "1"},
        {"id": "b", "title": "Tokenizers", "content": "byte pair encoding", "tags": ["bread"],
         "source_url": "https://b.example/2", "captured_at": "2"},
    ]

    def test_words_rank_the_matching_entry_first(self):
        ranked = recall.rank_entries(self.entries, "sourdough", None, {})
        self.assertEqual([r["id"] for r in ranked], ["a"])

    def test_related_falls_back_to_shared_tags_without_vectors(self):
        found = related.related_memories(self.entries, "a", lambda _entries: {})
        self.assertEqual([(r["id"], r["relationship"]["method"]) for r in found], [("b", "tag_fallback")])

    def test_resurface_skips_the_page_itself_and_weak_matches(self):
        page = PageContext(url="https://a.example/1", title="Bread")
        vectors = {"a": [1.0, 0.0], "b": [0.0, 1.0]}
        candidates = resurface.other_pages(page, self.entries)
        self.assertEqual([e["id"] for e in candidates], ["b"])
        self.assertEqual(resurface.semantic_matches(page, candidates, [1.0, 0.0], vectors, 3), [])


if __name__ == "__main__":
    unittest.main()
