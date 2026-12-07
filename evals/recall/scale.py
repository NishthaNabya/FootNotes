"""Median GET /search time vs vault size, basic search vs the LanceDB index (no AI).

    python evals/recall/scale.py --notes 10000
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

QUERIES = ["byte pair encoding", "community gardens volunteers",
           "idempotency key retries", "local-first software ownership", "calm technology"]


async def main(n: int) -> dict:
    corpus = [json.loads(line) for line in
              (Path(__file__).parent / "corpus.jsonl").read_text().splitlines() if line.strip()]
    words = " ".join(doc["content"] for doc in corpus).split()
    rng = random.Random(7)
    report = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        server.VAULT_DIR = root
        server.INGEST_LOG_DB = root / "ingest.log"
        server.embedding_provider = server.NoAIProvider()
        server.init_ingest_log()
        server.configure_search_index(root / ".search", enabled=False)
        for i in range(n):
            doc = corpus[i % len(corpus)]
            body = doc["content"] + " " + " ".join(rng.choice(words) for _ in range(rng.randint(80, 400)))
            payload = server.IngestPayload(
                type=doc["type"], source_url=f"{doc['url']}?n={i}",
                source_platform=server.detect_platform(doc["url"]), author=doc["author"],
                title=f"{doc['title']} {i}", captured_at="2026-11-01T12:00:00+00:00",
                content=body, user_note=doc.get("note"))
            await server.write_entry_file(payload, f"scale-{i:05d}", status="ingested")

        for backend in ("current", "lance"):
            server.configure_search_index(root / ".search", enabled=(backend == "lance"))
            if backend == "lance":
                started = time.perf_counter()
                await server.reconcile_search_index()
                report["lance_first_build_s"] = round(time.perf_counter() - started, 1)
            await server.search_entries(q="warm up")
            times = []
            for query in QUERIES:
                started = time.perf_counter()
                await server.search_entries(q=query)
                times.append((time.perf_counter() - started) * 1000)
            report[f"{backend}_median_ms"] = round(statistics.median(times))
    report["notes"] = n
    return report


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--notes", type=int, default=2000)
    print(json.dumps(asyncio.run(main(parser.parse_args().notes))))
