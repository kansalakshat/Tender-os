"""Performance: time, size and token budgets for the parts that run on every question,
with fake models (so it measures our code, not Gemini). Budgets are generous enough for
a slow CI machine; the measured numbers are written to RAG_PERF_OUT when it is set."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.ai import gemini as gm, pipeline as pl, prompt as pr, routes, store as st
from app.ai.cache import AnswerCache
from app.ai.chunk import Doc, chunk_documents
from app.ai.documents import Gathered
from app.models import Tender

pytestmark = pytest.mark.performance

RESULTS = {}


@pytest.fixture(scope="module", autouse=True)
def write_results():
    yield
    out = os.getenv("RAG_PERF_OUT")
    if out:
        with open(out, "w") as f:
            json.dump(RESULTS, f, indent=1)


def _timed(fn, repeat=5):
    best = float("inf")
    for _ in range(repeat):
        t = time.perf_counter()
        result = fn()
        best = min(best, time.perf_counter() - t)
    return best, result


def _big_doc(pages=400, words=450):
    vocab = ("guard security supervisor emd epbg penalty turnover experience contract months "
             "bid end date opening validity scope work school premises duty hours uniform").split()
    return Doc("Bid document", [
        f"Section: Clause {p}. " + " ".join(vocab[(p * 7 + i) % len(vocab)] + str(i % 13) for i in range(words))
        for p in range(1, pages + 1)])


@pytest.fixture(scope="module")
def big_index():
    t = Tender(id=9, title="Large tender", external_ref="GEM/2026/B/9", source_url="", raw_payload={})
    from dataclasses import replace
    from app.ai.config import settings
    cfg = replace(settings(), api_key="test-key-not-real")        # no environment change
    return pl.index_tender(t, embedder=gm.FakeEmbedder(), store=st.MemoryStore(), cfg=cfg, docs=[_big_doc()])


def test_chunking_a_400_page_document_is_fast():
    doc = _big_doc()
    secs, chunks = _timed(lambda: chunk_documents("Title: X", [doc], words=350, overlap=60), repeat=2)
    RESULTS["chunk_400_pages_s"] = round(secs, 3)
    RESULTS["chunks_for_400_pages"] = len(chunks)
    assert len(chunks) >= 400 and secs < 5.0


def test_ranking_a_large_index_per_question(big_index):
    q = "What is the penalty for absence of a guard?"
    qvec = gm.FakeEmbedder().embed([q], "RETRIEVAL_QUERY")[0]
    secs, ranked = _timed(lambda: pl.rank(big_index, q, qvec))
    RESULTS["rank_ms"] = round(secs * 1000, 1)
    RESULTS["rank_chunks"] = len(big_index.chunks)
    assert len(ranked) == len(big_index.chunks)
    assert secs < 1.5, f"rank took {secs:.2f}s on {len(big_index.chunks)} chunks"


def test_the_index_of_a_large_tender_stays_small_enough_for_r2(big_index):
    size = len(big_index.to_json())
    RESULTS["index_bytes_400_pages"] = size
    secs, _ = _timed(lambda: st.Index.from_json(big_index.to_json()), repeat=2)
    RESULTS["index_load_s"] = round(secs, 3)
    assert size < 20 * 1024 * 1024 and secs < 3.0


def test_prompt_tokens_are_bounded_by_top_k(big_index, cfg):
    q = "Explain the scope of work and penalty clauses in detail"
    qvec = gm.FakeEmbedder().embed([q], "RETRIEVAL_QUERY")[0]
    srcs = pl.retrieve(big_index, q, qvec, cfg.top_k)
    approx_tokens = (len(pr.SYSTEM_PROMPT) + len(pr.build(q, srcs, ""))) // 4
    RESULTS["prompt_tokens_est"] = approx_tokens
    RESULTS["prompt_cost_usd_est_flash_lite"] = round(approx_tokens / 1e6 * 0.25 + 600 / 1e6 * 1.50, 6)
    # top_k chunks of at most chunk_words words, plus the details and the rules.
    assert len(srcs) <= cfg.top_k + 1
    assert approx_tokens < (cfg.top_k + 1) * cfg.chunk_words * 2 + 2000


def test_a_cache_hit_costs_no_model_call_and_is_quick(monkeypatch, golden_tender, golden_docs, cfg, recording):
    monkeypatch.setattr(pl, "gather", lambda t: Gathered(list(golden_docs), []))
    gen, store, cache = recording(delay=0.05), st.MemoryStore(), AnswerCache(st.MemoryBlobs())
    t = time.perf_counter()
    pl.ask(golden_tender, "What is the EMD?", store=store, cfg=cfg, embedder=gm.FakeEmbedder(), generator=gen, cache=cache)
    miss = time.perf_counter() - t
    hit, ans = _timed(lambda: pl.ask(golden_tender, "What is the EMD?", store=store, cfg=cfg,
                                     embedder=gm.FakeEmbedder(), generator=gen, cache=cache))
    RESULTS["cache_miss_ms"], RESULTS["cache_hit_ms"] = round(miss * 1000, 1), round(hit * 1000, 2)
    assert ans.cached and len(gen.calls) == 1 and hit < miss


def test_concurrent_users_are_not_serialised(monkeypatch, golden_tender, golden_docs, cfg, recording):
    """50 questions with a 100 ms model in 25 threads: well under the 5 s it would take one at a time."""
    monkeypatch.setattr(pl, "gather", lambda t: Gathered(list(golden_docs), []))
    gen, store = recording(delay=0.1), st.MemoryStore()
    pl.index_tender(golden_tender, embedder=gm.FakeEmbedder(), store=store, cfg=cfg, docs=golden_docs)
    t = time.perf_counter()
    with ThreadPoolExecutor(25) as pool:
        got = list(pool.map(lambda i: pl.ask(golden_tender, f"What is the EMD {i}?", store=store, cfg=cfg,
                                            embedder=gm.FakeEmbedder(), generator=gen), range(50)))
    secs = time.perf_counter() - t
    RESULTS["50_questions_25_threads_s"] = round(secs, 2)
    assert len(got) == 50 and secs < 2.5


@pytest.fixture
def no_cached_clients(monkeypatch):
    monkeypatch.setattr(routes, "_CLIENTS", {})
    yield
    for pair in routes._CLIENTS.values():
        for c in pair:
            c.client.close()


def test_http_clients_are_reused_between_requests(cfg, no_cached_clients):
    a, b = routes.clients(cfg), routes.clients(cfg)
    assert a[0] is b[0] and a[1] is b[1]
    assert a[1].client is b[1].client and a[0].client is b[0].client


def test_new_settings_close_the_old_clients(cfg, no_cached_clients):
    from dataclasses import replace
    old = routes.clients(cfg)
    new = routes.clients(replace(cfg, api_key="another-test-key"))
    assert new[1] is not old[1]
    assert old[0].client.is_closed and old[1].client.is_closed
    assert not new[1].client.is_closed and len(routes._CLIENTS) == 1


def test_clients_from_many_threads_are_one_pair(cfg, no_cached_clients):
    with ThreadPoolExecutor(16) as pool:
        pairs = list(pool.map(lambda _: routes.clients(cfg), range(64)))
    assert len({id(p[1]) for p in pairs}) == 1
