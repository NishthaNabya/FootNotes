"""A save the server accepted must survive a stop or crash before it is written."""
import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

import server


class CaptureRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.originals = {
            "VAULT_DIR": server.VAULT_DIR,
            "INGEST_LOG_DB": server.INGEST_LOG_DB,
            "VIDEOS_DIR": server.VIDEOS_DIR,
            "ingest_queue": server.ingest_queue,
            "intelligence_provider": server.intelligence_provider,
            "embedding_provider": server.embedding_provider,
        }
        server.VAULT_DIR = self.root
        server.INGEST_LOG_DB = self.root / "ingest.log"
        server.VIDEOS_DIR = self.root / "videos"
        server.VIDEOS_DIR.mkdir()
        server.ingest_queue = asyncio.Queue()
        server.intelligence_provider = server.NoAIProvider()
        server.embedding_provider = server.intelligence_provider
        server.init_ingest_log()

    async def asyncTearDown(self):
        for name, value in self.originals.items():
            setattr(server, name, value)
        self.tempdir.cleanup()

    def tweet(self, n=1, text="Calm software stays out of the way."):
        return server.IngestPayload(
            type="tweet",
            source_url=f"https://x.com/ada/status/{n}",
            source_platform="x",
            author="Ada",
            author_handle="@ada",
            title=text,
            captured_at="2026-12-01T12:00:00+00:00",
            content=text,
        )

    def row(self, entry_id):
        conn = sqlite3.connect(str(server.INGEST_LOG_DB))
        try:
            return conn.execute(
                "SELECT status, payload_json FROM ingest_log WHERE id = ?", (entry_id,)
            ).fetchone()
        finally:
            conn.close()

    def restart(self):
        """What a fresh process sees: the same files, an empty in-memory queue."""
        server.ingest_queue = asyncio.Queue()
        server.init_ingest_log()
        return server.recover_unfinished_captures(server.ingest_queue)

    async def drain(self):
        worker = asyncio.create_task(server.background_worker())
        try:
            await asyncio.wait_for(server.ingest_queue.join(), timeout=10)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_accepted_save_is_finished_after_a_restart(self):
        accepted = await server.ingest(self.tweet())
        entry_id = accepted["entry_id"]
        self.assertEqual(self.row(entry_id)[0], "queued")
        self.assertIsNotNone(self.row(entry_id)[1])

        result = self.restart()
        self.assertEqual(result["requeued"], 1)
        await self.drain()

        entries = server.load_vault_entries()
        self.assertEqual([e["id"] for e in entries], [entry_id])
        status, payload_json = self.row(entry_id)
        self.assertEqual(status, "ingested")
        self.assertIsNone(payload_json, "the Markdown file is the durable copy now")

    async def test_stuck_row_from_before_the_fix_no_longer_blocks_the_link(self):
        server.log_ingest_entry("old-id", "https://x.com/ada/status/7", "tweet", "queued")
        result = self.restart()
        self.assertEqual(result["abandoned"], 1)
        self.assertEqual(self.row("old-id")[0], "abandoned")

        again = await server.ingest(self.tweet(7))
        self.assertEqual(again["status"], "accepted")

    async def test_crash_after_the_write_is_not_processed_twice(self):
        payload = self.tweet(3)
        accepted = await server.ingest(payload)
        entry_id = accepted["entry_id"]
        await server.write_entry_file(payload, entry_id, status="ingested")

        result = self.restart()
        self.assertEqual(result, {"requeued": 0, "already_written": 1, "abandoned": 0})
        self.assertEqual(self.row(entry_id), ("ingested", None))
        self.assertTrue(server.ingest_queue.empty())

    async def test_duplicate_of_an_in_flight_save_is_still_a_duplicate(self):
        first = await server.ingest(self.tweet(4))
        self.restart()
        second = await server.ingest(self.tweet(4))
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["existing_id"], first["entry_id"])


if __name__ == "__main__":
    unittest.main()
