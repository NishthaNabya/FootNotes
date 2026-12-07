# Recall benchmark

Does search find the right memory from a half memory, and does it stay quiet
when there is nothing to find?

```bash
python evals/recall/run.py --backend current --embedder none
python evals/recall/run.py --backend lance --embedder none
python evals/recall/run.py --backend lance --embedder ollama   # needs Ollama running
python evals/recall/scale.py --notes 10000                     # search time vs vault size
```

- `corpus.jsonl`: 30 hand-written saves (tweets, articles, videos), some with a "why I saved this" note.
- `cases.jsonl`: 43 queries in four styles: `keyword` (words you remember), `vague` (a paraphrase),
  `note` (matches why you saved it) and `no_answer` (nothing saved should match).
- Reports recall@1/3/5 and MRR per style, plus a quiet rate on `no_answer` queries.

The corpus is small and written by hand, so use it to compare backends against
each other, not as a real-world accuracy number. Cases from your own vault
are the next step.

## Results (Dec 2026, no AI and a word-vector stand-in for an embedder)

| Backend | Embedder | recall@1 | MRR | quiet |
|---|---|---|---|---|
| current (in-memory) | none | 0.923 | 0.947 | 0.75 |
| current (in-memory) | spaCy vectors | 0.949 | 0.974 | 0.75 |
| LanceDB, score fusion | none | 0.923 | 0.944 | 0.25 |
| LanceDB, score fusion | spaCy vectors | 0.923 | 0.952 | 0.50 |
| LanceDB, rank fusion (RRF) | none | 0.821 | 0.893 | 0.25 |
| LanceDB, rank fusion (RRF) | spaCy vectors | 0.744 | 0.858 | 0.00 |

With Ollama `embeddinggemma` on an M-series Mac:

| Backend | Meaning weight / min similarity | recall@1 | MRR | quiet |
|---|---|---|---|---|
| current (in-memory) | — | 0.974 | 0.987 | 1.00 |
| LanceDB | 0.5 / none (old default) | 0.974 | 0.987 | 0.25 |
| LanceDB | 1.0 / 0.25 (default) | 1.000 | 1.000 | 1.00 |

The defaults were tuned on these same queries (only 4 are `no_answer`), so
expect lower numbers on a real vault. The floor depends on the embedding model.

Search time through `GET /search` (`scale.py`, no AI):

| Notes | Before (parse every file per search) | Basic search + parse cache | LanceDB index |
|---|---|---|---|
| 2,000 | ~1,620 ms | 218 ms | 32 ms |
| 10,000 | — | 1,233 ms | 121 ms |

Takeaways: rank-only fusion lost to score-based fusion (a one-word hit in a
short note was ranked "first" and beat a strong body match), so the index uses
score fusion. Quality is roughly even with the old search on this corpus; the
win is speed at scale. Without AI the quiet rate is worse and is the next thing
to fix (a minimum score).
