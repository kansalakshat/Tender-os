# RAG test suite

Tests for the tender chatbot (`app/ai`), split by kind. Each folder has its own pytest marker.

| Folder | Marker | What it checks |
|---|---|---|
| unit/ | `unit` | reading files, chunking, metadata, privacy cleaner, embeddings, router, ranking, prompt, guards, citations |
| integration/ | `integration` | ingestion to store to retriever to model, cache hit/miss/invalidation, corrigendum, API access |
| security/ | `security` | direct and document injection, prompt extraction, RBAC, cross-tender and cache leaks, personal data, tokens, path tricks, limits |
| eval/ | `eval` | quality on `evals/golden_rag.json` (offline, deterministic), and that every metric can fail |
| reliability/ | `reliability` | Gemini, store, cache and portal failures, timeouts, fallback, partial and duplicate ingestion, concurrency |
| performance/ | `performance` | chunking, ranking, index size, prompt tokens, cache, concurrent users |
| observability/ | `observability` | the JSON log line, no question text or personal data in logs |
| live/ | `live` | the golden set against real Gemini. Skipped unless `RUN_LIVE_AI=1` |

Nothing reaches the network: `tests/conftest.py` refuses real requests, except in tests marked `live`.
No database other than in-memory SQLite. No production key or data.

```bash
pytest tests/rag                       # everything offline (CI)
pytest tests/rag -m security           # one kind
pytest tests/rag --cov=app/ai --cov=evals
RAG_PERF_OUT=perf.json pytest tests/rag -m performance   # saves the measured numbers
python -m evals.rag_metrics            # the offline quality scores

# Live, by hand only, with a TEST key set for this shell (never commit it):
RUN_LIVE_AI=1 GEMINI_API_KEY=... pytest tests/rag/live -m live
```

`xfail(strict=True)` marks a known gap (no request id, no cache expiry, and so on). When a gap is
fixed, its test turns XPASS and fails the run, so the mark must be removed then. Do not lower a
threshold or add `xfail` to make a real failure go away.
