"""Recall benchmark: recall@1/3/5 and MRR by query style, plus a quiet rate
on queries with no right answer. See README.md.

    python evals/recall/run.py --backend lance --embedder ollama
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

HERE = Path(__file__).resolve().parent


class SpacyEmbedder:
    """Averaged word vectors; a rough stand-in when Ollama isn't available."""
    name, model = "spacy", "en_core_web_md"

    def __init__(self):
        import spacy
        self._nlp = spacy.load("en_core_web_md", disable=["parser", "ner", "tagger"])
        self.dimensions = self._nlp.vocab.vectors_length

    @property
    def available(self):
        return True

    def _vec(self, text):
        return [float(x) for x in self._nlp(text[:4000]).vector]

    async def embed_document(self, text, title=""):
        return self._vec(f"{title}\n{text}")

    async def embed_query(self, text):
        return self._vec(text)


async def make_embedder(kind: str):
    if kind == "none":
        return server.NoAIProvider()
    if kind == "spacy":
        return SpacyEmbedder()
    if kind == "ollama":
        provider = server.build_intelligence_provider("ollama")
        health = await provider.check_health()
        if not provider.available:
            raise SystemExit(f"Ollama is not ready: {health}")
        return provider
    raise SystemExit(f"unknown embedder {kind}")


async def search_current(query: str) -> list[tuple[str, float]]:
    ranked = await server.hybrid_recall(server.load_vault_entries(), query)
    return [(r["id"], r["relevance"]["score"]) for r in ranked]


# Both run hybrid_recall(); "lance" only switches the index on.
BACKENDS = {"current": search_current, "lance": search_current}


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


async def build_vault(corpus: list[dict]) -> None:
    for doc in corpus:
        payload = server.IngestPayload(
            type=doc["type"],
            source_url=doc["url"],
            source_platform=server.detect_platform(doc["url"]),
            author=doc["author"],
            author_handle="",
            title=doc["title"],
            captured_at="2026-11-01T12:00:00+00:00",
            content=doc["content"],
            user_note=doc.get("note"),
        )
        path = await server.write_entry_file(payload, f"bench-{doc['id']}", status="ingested")
        entry = server.parse_entry_file(path)
        await server.ensure_entry_embedding(entry)


async def run(backend: str, embedder: str, corpus_path: Path, cases_path: Path) -> dict:
    corpus, cases = load_jsonl(corpus_path), load_jsonl(cases_path)
    search = BACKENDS[backend]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        server.VAULT_DIR = root
        server.INGEST_LOG_DB = root / "ingest.log"
        server.embedding_provider = await make_embedder(embedder)
        server.configure_search_index(root / "search", enabled=(backend == "lance"))
        server.init_ingest_log()
        await build_vault(corpus)
        await server.reconcile_search_index()

        rows, latencies = [], []
        for case in cases:
            started = time.perf_counter()
            ranked = await search(case["query"])
            latencies.append((time.perf_counter() - started) * 1000)
            ids = [i.removeprefix("bench-") for i, _ in ranked]
            gold = case["gold"]
            rank = ids.index(gold) + 1 if gold in ids else None
            rows.append({**case, "rank": rank, "top": ids[:3],
                         "top_score": ranked[0][1] if ranked else 0.0})

    answered = [r for r in rows if r["gold"]]
    unanswered = [r for r in rows if not r["gold"]]

    def summarize(subset):
        n = len(subset) or 1
        return {
            "n": len(subset),
            "recall@1": round(sum(1 for r in subset if r["rank"] == 1) / n, 3),
            "recall@3": round(sum(1 for r in subset if r["rank"] and r["rank"] <= 3) / n, 3),
            "recall@5": round(sum(1 for r in subset if r["rank"] and r["rank"] <= 5) / n, 3),
            "mrr": round(sum(1 / r["rank"] for r in subset if r["rank"]) / n, 3),
        }

    correct_scores = sorted(r["top_score"] for r in answered if r["rank"] == 1)
    cutoff = correct_scores[len(correct_scores) // 10] if correct_scores else 0.0
    quiet = sum(1 for r in unanswered if r["top_score"] < cutoff)
    styles = sorted({r["style"] for r in answered})
    return {
        "backend": backend,
        "embedder": embedder,
        "overall": summarize(answered),
        "by_style": {s: summarize([r for r in answered if r["style"] == s]) for s in styles},
        "quiet_rate": round(quiet / (len(unanswered) or 1), 3),
        "quiet_cutoff": round(cutoff, 4),
        "median_ms": round(statistics.median(latencies), 1),
        "misses": [{"query": r["query"], "gold": r["gold"], "top": r["top"]}
                   for r in answered if r["rank"] != 1],
    }


def main():
    import logging
    logging.disable(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--backend", choices=sorted(BACKENDS), default="current")
    parser.add_argument("--embedder", choices=["none", "spacy", "ollama"], default="none")
    parser.add_argument("--corpus", type=Path, default=HERE / "corpus.jsonl")
    parser.add_argument("--cases", type=Path, default=HERE / "cases.jsonl")
    parser.add_argument("--fusion", choices=["scores", "rrf"], default="scores",
                        help="how the lance backend merges its lists")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args()

    import search_index
    search_index.FUSION = args.fusion
    report = asyncio.run(run(args.backend, args.embedder, args.corpus, args.cases))
    label = args.backend + (f"-{args.fusion}" if args.backend == "lance" else "")
    report["backend"] = label
    out = HERE / "results" / f"{label}-{args.embedder}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    if args.json:
        print(json.dumps(report, indent=2))
        return
    o = report["overall"]
    print(f"{label} + {args.embedder}: recall@1 {o['recall@1']}  recall@3 {o['recall@3']}  "
          f"recall@5 {o['recall@5']}  MRR {o['mrr']}  quiet {report['quiet_rate']}  "
          f"{report['median_ms']} ms")
    for style, s in report["by_style"].items():
        print(f"  {style:8} n={s['n']:2}  recall@1 {s['recall@1']}  MRR {s['mrr']}")


if __name__ == "__main__":
    main()
