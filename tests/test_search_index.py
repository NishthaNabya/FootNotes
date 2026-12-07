"""The LanceDB search index: ranking rules, keeping in sync, and fallbacks."""
import asyncio
import tempfile
import unittest
from pathlib import Path

import search_index
import server
from search_index import MemoryDoc


def doc(memory_id, body, note="", title="", content_hash=None):
    return MemoryDoc(id=memory_id, title=title, body=body, note=note,
                     content_hash=content_hash or f"{memory_id}:{len(body)}:{note}")


class FusionTests(unittest.TestCase):
    def test_strong_body_match_beats_a_one_word_note_match(self):
        # The case rank-only fusion got wrong: c30's note shares one word.
        results = search_index.fuse_scores({
            "note": [("c30", 2.0)],
            "words": [("c10", 13.7), ("c13", 5.3)],
        })
        self.assertEqual(results[0].memory_id, "c10")

    def test_a_real_note_match_wins_over_a_body_match(self):
        results = search_index.fuse_scores({
            "note": [("mine", 9.0)],
            "words": [("other", 9.0), ("mine", 3.0)],
        })
        self.assertEqual(results[0].memory_id, "mine")
        self.assertEqual(results[0].matched, ("note", "words"))

    def test_meaning_below_this_querys_median_adds_nothing(self):
        results = search_index.fuse_scores({
            "words": [],
            "meaning": [("a", 0.9), ("b", 0.5), ("c", 0.4)],
        })
        self.assertEqual([r.memory_id for r in results], ["a"])
        self.assertEqual(results[0].similarity, 0.9)

    def test_scores_stay_between_zero_and_one(self):
        results = search_index.fuse_scores({
            "note": [("a", 1000.0)], "words": [("a", 1000.0)],
            "meaning": [("a", 1.0), ("b", 0.0)],
        })
        self.assertLessEqual(results[0].score, 1.0)
        self.assertGreater(results[0].score, 0.9)

    def test_acronyms_also_search_their_plural(self):
        self.assertEqual(search_index._fts_query("CRDT"), "CRDT CRDTs")
        self.assertEqual(search_index._fts_query("bread"), "bread")
        self.assertEqual(search_index._fts_query('"quoted": text!'), "quoted text")

    def test_best_passage_finds_the_matching_part_of_a_long_body(self):
        body = " ".join(["filler"] * 200 + ["the", "sourdough", "starter", "needs", "feeding"]
                        + ["filler"] * 200)
        passage = search_index.best_passage(body, "feeding a starter")
        self.assertIn("sourdough starter needs feeding", passage)
        self.assertTrue(passage.startswith("…") and passage.endswith("…"))


class LanceIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.index = search_index.LanceSearchIndex(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self, query, vector=None):
        return [r.memory_id for r in self.index.search(query, vector)]

    def test_stemming_finds_other_word_forms(self):
        self.index.upsert(doc("a", "Training plans for marathons"), None)
        self.assertEqual(self.ids("marathon training"), ["a"])

    def test_no_match_returns_nothing(self):
        self.index.upsert(doc("a", "Bread baking with a starter"), None)
        self.assertEqual(self.ids("kubernetes autoscaling"), [])

    def test_update_and_delete_take_effect(self):
        self.index.upsert(doc("a", "old words about tea"), None)
        self.index.upsert(doc("a", "new words about coffee"), None)
        self.assertEqual(self.ids("coffee"), ["a"])
        self.assertEqual(self.ids("tea"), [])
        self.index.delete("a")
        self.assertEqual(self.ids("coffee"), [])

    def test_meaning_search_uses_vectors_and_min_similarity(self):
        self.index.min_similarity = 0.5
        self.index.upsert_many([
            (doc("near", "alpha"), [1.0, 0.0, 0.0]),
            (doc("far", "beta"), [0.0, 1.0, 0.0]),
            (doc("other", "gamma"), [0.0, 0.0, 1.0]),
        ])
        results = self.index.search("unrelated words", [0.9, 0.1, 0.0])
        self.assertEqual([r.memory_id for r in results], ["near"])
        self.assertEqual(results[0].matched, ("meaning",))

    def test_embedding_size_change_rebuilds_vectors(self):
        self.index.upsert(doc("a", "alpha"), [1.0, 0.0])
        self.index.upsert(doc("b", "beta"), [1.0, 0.0, 0.0, 0.0])
        self.assertEqual(self.index._dimensions, 4)

    def test_reconcile_adds_refreshes_and_removes(self):
        first = [doc("a", "apples"), doc("b", "bananas")]
        self.assertEqual(search_index.reconcile(self.index, first, lambda _: None),
                         {"added": 2, "updated": 0, "removed": 0})
        self.assertEqual(search_index.reconcile(self.index, first, lambda _: None),
                         {"added": 0, "updated": 0, "removed": 0})
        second = [doc("a", "apricots")]
        self.assertEqual(search_index.reconcile(self.index, second, lambda _: None),
                         {"added": 0, "updated": 1, "removed": 1})
        self.assertEqual(self.ids("apricots"), ["a"])
        self.assertEqual(self.ids("bananas"), [])

    def test_index_survives_reopening(self):
        self.index.upsert(doc("a", "persistent words"), [1.0, 0.0])
        reopened = search_index.LanceSearchIndex(Path(self.tmp.name))
        self.assertEqual([r.memory_id for r in reopened.search("persistent")], ["a"])
        self.assertEqual(reopened._dimensions, 2)


class ServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """hybrid_recall() through the index, the way the Recall page calls it."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.originals = {name: getattr(server, name) for name in (
            "VAULT_DIR", "INGEST_LOG_DB", "embedding_provider", "_search", "_search_ready")}
        server.VAULT_DIR = root
        server.INGEST_LOG_DB = root / "ingest.log"
        server.embedding_provider = server.NoAIProvider()
        server.init_ingest_log()
        server.configure_search_index(root / ".search")

    async def asyncTearDown(self):
        for name, value in self.originals.items():
            setattr(server, name, value)
        self.tmp.cleanup()

    async def save(self, entry_id, title, content, note=None):
        payload = server.IngestPayload(
            type="article", source_url=f"https://example.com/{entry_id}",
            source_platform="other", title=title, content=content,
            captured_at="2026-11-01T12:00:00+00:00", user_note=note)
        path = await server.write_entry_file(payload, entry_id, status="ingested")
        entry = server.parse_entry_file(path)
        await server.ensure_entry_embedding(entry)
        return path

    async def test_falls_back_to_basic_search_until_the_index_is_built(self):
        await self.save("m1", "Sourdough", "Feed the starter the night before.")
        ranked = await server.hybrid_recall(server.load_vault_entries(), "starter")
        self.assertNotIn("engine", ranked[0]["relevance"])
        await server.reconcile_search_index()
        ranked = await server.hybrid_recall(server.load_vault_entries(), "starter")
        self.assertEqual(ranked[0]["relevance"]["engine"], "index")

    async def test_results_keep_the_shape_the_recall_page_expects(self):
        await self.save("m1", "Project nights", "Volunteers build tools with nonprofits.",
                        note="look back for volunteering")
        await server.reconcile_search_index()
        ranked = await server.hybrid_recall(server.load_vault_entries(), "volunteering")
        top = ranked[0]
        self.assertEqual(top["id"], "m1")
        self.assertIn("matches your note", top["relevance"]["reasons"])
        for key in ("score", "lexical", "semantic", "matched_terms", "reasons"):
            self.assertIn(key, top["relevance"])
        self.assertTrue(top["excerpt"])

    async def test_new_saves_are_searchable_without_a_rebuild(self):
        await server.reconcile_search_index()
        await self.save("m2", "Dutch oven", "Bake bread in a very hot dutch oven.")
        ranked = await server.hybrid_recall(server.load_vault_entries(), "dutch oven")
        self.assertEqual([r["id"] for r in ranked], ["m2"])

    async def test_a_deleted_note_disappears_after_reconcile(self):
        path = await self.save("m3", "Tea", "Green tea notes.")
        await server.reconcile_search_index()
        path.unlink()
        await server.reconcile_search_index()
        self.assertEqual(server.search_index().search("tea"), [])

    async def test_basic_mode_switches_the_index_off(self):
        original = server.SEARCH_MODE
        try:
            server.SEARCH_MODE = "basic"
            server.configure_search_index()
            self.assertFalse(server.search_index().enabled)
        finally:
            server.SEARCH_MODE = original


class ParsedCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = (server.VAULT_DIR, server.INGEST_LOG_DB)
        server.VAULT_DIR = Path(self.tmp.name)
        server.INGEST_LOG_DB = server.VAULT_DIR / "ingest.log"
        server.init_ingest_log()

    async def asyncTearDown(self):
        server.VAULT_DIR, server.INGEST_LOG_DB = self.original
        self.tmp.cleanup()

    async def test_edits_on_disk_are_seen_and_copies_are_independent(self):
        payload = server.IngestPayload(
            type="article", source_url="https://example.com/a", source_platform="other",
            title="Original", content="body", captured_at="2026-11-01T12:00:00+00:00")
        path = await server.write_entry_file(payload, "cache-1", status="ingested")
        first = server.load_vault_entries()[0]
        first["tags"].append("mutated")
        self.assertEqual(server.load_vault_entries()[0]["tags"], [])

        text = path.read_text(encoding="utf-8").replace("Original", "Edited by hand")
        path.write_text(text, encoding="utf-8")
        self.assertEqual(server.load_vault_entries()[0]["title"], "Edited by hand")


if __name__ == "__main__":
    unittest.main()
