"""Integration: the pieces together. Ingestion into a real file store, the store into the
retriever, the retriever into the (fake) model, the cache, document updates and the
API with its sign-in and access checks. Gemini is faked; storage is a temp folder."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.ai import pipeline as pl, store as st
from app.ai.cache import AnswerCache
from app.ai.documents import Gathered

pytestmark = pytest.mark.integration


@pytest.fixture
def docs_from(monkeypatch):
    """Point gather() at a list of Docs that a test can change, and count the fetches."""
    state = {"docs": [], "calls": 0}

    def fake(tender):
        state["calls"] += 1
        return Gathered(list(state["docs"]), [{"name": d.name, "status": "ok"} for d in state["docs"]])
    monkeypatch.setattr(pl, "gather", fake)
    return state


# ---- ingestion -> vector store -> retriever -----------------------------------------------------

def test_an_index_survives_a_round_trip_through_files(tmp_path, golden_tender, golden_docs, embedder, cfg):
    store = st.FileStore(tmp_path)
    built = pl.index_tender(golden_tender, embedder=embedder, store=store, cfg=cfg, docs=golden_docs)
    loaded = store.load(golden_tender.id)
    assert loaded is not None
    assert [c for c in loaded.chunks] == [c for c in built.chunks]          # labels included
    # Vectors are kept as float32 on purpose (half the size): equal to 1e-6.
    for a, b in zip(loaded.vectors, built.vectors):
        assert a == pytest.approx(b, abs=1e-6)
    assert loaded.source_hash == built.source_hash and loaded.files == built.files
    raw = (tmp_path / st.key(golden_tender.id)).read_text()
    assert json.loads(raw)["v"] == st.VERSION


def test_the_retriever_reads_what_ingestion_stored(tmp_path, golden_tender, golden_docs, embedder, cfg):
    store = st.FileStore(tmp_path)
    pl.index_tender(golden_tender, embedder=embedder, store=store, cfg=cfg, docs=golden_docs)
    index = pl.get_index(golden_tender, embedder=embedder, store=store, cfg=cfg,
                         before_build=lambda: pytest.fail("rebuilt an index that was fine"))
    q = "What is the penalty per guard per day?"
    top = pl.retrieve(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0], 3)
    assert any("penalty of Rs 500" in c.text for c in top)


def test_multi_document_retrieval_finds_the_right_file(index, embedder):
    for q, source in [("How many unarmed security guards in the BoQ?", "BoQ"),
                      ("What is the penalty per guard per day?", "Attachment: ATC"),
                      ("ePBG percentage", "Bid document")]:
        best = pl.rank(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0])[0][1]
        assert best.source == source, (q, best.cite)


def test_a_conflict_brings_both_the_old_and_the_new_value(index, embedder):
    q = "What is the bid end date?"
    got = pl.retrieve(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0], 5)
    text = " ".join(c.text for c in got)
    assert "30-11-2026" in text and "07-12-2026" in text


# ---- retriever -> LLM ------------------------------------------------------------------------------

def test_the_model_gets_exactly_the_retrieved_sources(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen = recording(reply="EMD is Rs 50,000 [2].")
    ans = pl.ask(golden_tender, "What is the EMD amount?", store=st.MemoryStore(), cfg=cfg,
                 embedder=pl.FakeEmbedder(), generator=gen)
    prompt = gen.calls[0]["prompt"]
    for n, c in enumerate(ans.sources, 1):
        assert f"[{n}] ({c.cite})\n{c.text}" in prompt
    assert gen.calls[0]["system"] == pl.SYSTEM_PROMPT
    assert ans.cited == [2] and ans.references == [f"[2] {ans.sources[1].cite}"]


# ---- cache ---------------------------------------------------------------------------------------------

def _ask(t, q, cache, gen, cfg, store):
    return pl.ask(t, q, store=store, cfg=cfg, embedder=pl.FakeEmbedder(), generator=gen, cache=cache)


def test_cache_miss_then_hit_then_normalised_hit(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen, cache, store = recording(), AnswerCache(st.MemoryBlobs()), st.MemoryStore()
    a = _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store)
    b = _ask(golden_tender, "what   is the  emd?", cache, gen, cfg, store)
    assert not a.cached and b.cached and len(gen.calls) == 1
    assert b.text == a.text and b.cited == a.cited


def test_cached_answer_keeps_the_source_labels(docs_from, golden_tender, golden_docs, cfg, recording):
    """A spreadsheet source cited from the cache must still say "Sheet BoQ1"."""
    docs_from["docs"] = golden_docs
    store, cache = st.MemoryStore(), AnswerCache(st.MemoryBlobs())
    gen = recording(reply=lambda p: "3 guards [%d]." % next(
        int(line[1:line.index("]")]) for line in p.splitlines() if "Sheet BoQ1" in line))
    first = _ask(golden_tender, "How many unarmed security guards in the BoQ?", cache, gen, cfg, store)
    again = _ask(golden_tender, "How many unarmed security guards in the BoQ?", cache, gen, cfg, store)
    assert again.cached
    assert again.references == first.references
    assert "Sheet BoQ1" in again.references[0]


def test_a_corrigendum_invalidates_index_and_cache(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs[:1]
    gen, cache, store = recording(), AnswerCache(st.MemoryBlobs()), st.MemoryStore()
    golden_tender.last_updated_at = datetime(2026, 11, 20)
    _ask(golden_tender, "What is the bid end date?", cache, gen, cfg, store)
    old_hash = store.load(golden_tender.id).source_hash
    # The tender row changes (enrich saw a corrigendum) and the new file appears.
    docs_from["docs"] = golden_docs
    golden_tender.last_updated_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=1)
    again = _ask(golden_tender, "What is the bid end date?", cache, gen, cfg, store)
    assert not again.cached and len(gen.calls) == 2
    assert store.load(golden_tender.id).source_hash != old_hash
    assert any("07-12-2026" in c.text for c in again.sources)


def test_a_prompt_or_model_change_misses_the_cache(docs_from, golden_tender, golden_docs, cfg, recording, monkeypatch):
    docs_from["docs"] = golden_docs
    gen, cache, store = recording(), AnswerCache(st.MemoryBlobs()), st.MemoryStore()
    _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store)
    monkeypatch.setattr(pl, "PROMPT_VERSION", "test-next")
    assert not _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store).cached
    monkeypatch.setenv("GEMINI_FAST_MODEL", "another-model")
    from app.ai.config import settings
    assert not _ask(golden_tender, "What is the EMD?", cache, gen, settings(), store).cached
    assert len(gen.calls) == 3


def test_a_profile_question_is_never_cached(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen, blobs, store = recording(), st.MemoryBlobs(), st.MemoryStore()
    for _ in range(2):
        pl.ask(golden_tender, "Are we eligible?", profile="Turnover 2 crore", store=store, cfg=cfg,
               embedder=pl.FakeEmbedder(), generator=gen, cache=AnswerCache(blobs))
    assert len(gen.calls) == 2 and blobs.data == {}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_cache_entries_expire(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen, store, clock, blobs = recording(), st.MemoryStore(), Clock(), st.MemoryBlobs()
    cache = AnswerCache(blobs, max_age_days=30, clock=clock)
    _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store)
    clock.t += 30 * 86400 - 60                                    # a minute before: still served
    assert _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store).cached
    clock.t += 120                                                # a minute after: asked again
    assert not _ask(golden_tender, "What is the EMD?", cache, gen, cfg, store).cached
    assert len(gen.calls) == 2


def test_cache_expiry_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("AI_CACHE_DAYS", "7")
    assert AnswerCache(st.MemoryBlobs()).max_age_days == 7
    monkeypatch.setenv("AI_CACHE_DAYS", "junk")
    assert AnswerCache(st.MemoryBlobs()).max_age_days == 30


def test_an_entry_with_no_date_is_a_miss_and_zero_days_never_expires(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen, store, blobs, clock = recording(), st.MemoryStore(), st.MemoryBlobs(), Clock()
    _ask(golden_tender, "What is the EMD?", AnswerCache(blobs, 0, clock), gen, cfg, store)
    clock.t += 10 * 365 * 86400
    assert _ask(golden_tender, "What is the EMD?", AnswerCache(blobs, 0, clock), gen, cfg, store).cached
    for k, v in list(blobs.data.items()):                         # an entry from before saved_at
        d = json.loads(v)
        d.pop("saved_at")
        blobs.data[k] = json.dumps(d).encode()
    assert not _ask(golden_tender, "What is the EMD?", AnswerCache(blobs, 30, clock), gen, cfg, store).cached


@pytest.mark.parametrize("kind", ["memory", "files"])
def test_deleting_a_tender_removes_its_index_synopsis_and_answers(kind, tmp_path, docs_from, golden_tender,
                                                                golden_docs, cfg, recording):
    from app.ai.forget import forget_tenders
    from app.models import Tender
    docs_from["docs"] = golden_docs
    blobs = st.MemoryBlobs() if kind == "memory" else st.FileBlobs(tmp_path)
    store, cache, gen = st.IndexStore(blobs), AnswerCache(blobs), recording()
    other = Tender(id=777, title="Other", external_ref="X/7", source_url="", raw_payload={})
    for t in (golden_tender, other):
        _ask(t, "What is the EMD?", cache, gen, cfg, store)
        _ask(t, "What is the ePBG?", cache, gen, cfg, store)
    blobs.put("ai/synopsis/v1/501.json", b"{}")
    blobs.put("ai/record/v1/501.json", b"{}")
    blobs.put("ai/record/v1/777.json", b"{}")
    done = forget_tenders([golden_tender.id], blobs=blobs)
    assert done == {"index": 1, "synopsis": 1, "record": 1, "answers": 2}
    assert store.load(golden_tender.id) is None and blobs.get("ai/synopsis/v1/501.json") is None
    assert cache.get(golden_tender.id, "x", "What is the EMD?") is None
    assert blobs.get("ai/record/v1/501.json") is None and blobs.get("ai/record/v1/777.json") == b"{}"
    assert store.load(777) is not None                            # the other tender is untouched
    assert _ask(other, "What is the EMD?", cache, gen, cfg, store).cached
    assert forget_tenders([golden_tender.id], blobs=blobs)["answers"] == 0      # twice is fine


def test_forgetting_on_r2_deletes_the_keys_and_leaves_answers_to_expiry(monkeypatch):
    from app import r2
    from app.ai.forget import forget_tenders
    deleted = []
    monkeypatch.setattr(r2, "delete", deleted.append)
    assert forget_tenders([501, 502], blobs=st.R2Blobs()) == {"index": 2, "synopsis": 2, "record": 2, "answers": None}
    assert deleted == [st.key(501), "ai/synopsis/v1/501.json", "ai/record/v1/501.json",
                       st.key(502), "ai/synopsis/v1/502.json", "ai/record/v1/502.json"]


def test_a_store_that_is_down_does_not_stop_the_purge(monkeypatch, logs):
    from app import r2
    from app.ai.forget import forget_tenders

    def down(key):
        raise OSError("R2 down")
    monkeypatch.setattr(r2, "delete", down)
    assert forget_tenders([501], blobs=st.R2Blobs()) == {"index": 0, "synopsis": 0, "record": 0, "answers": None}
    assert "ai forget index 501: OSError" in logs.text


# ---- document fetch once per index ---------------------------------------------------------------------

def test_documents_are_fetched_once_not_per_question(docs_from, golden_tender, golden_docs, cfg, recording):
    docs_from["docs"] = golden_docs
    gen, store = recording(), st.MemoryStore()
    for q in ("What is the EMD?", "What is the ePBG?", "How many guards?"):
        pl.ask(golden_tender, q, store=store, cfg=cfg, embedder=pl.FakeEmbedder(), generator=gen)
    assert docs_from["calls"] == 1


# ---- the API: auth, authz, the whole path -----------------------------------------------------------------

def test_api_answers_with_sources_from_all_documents(api):
    api.gen.reply = lambda p: "Penalty Rs 500 [%d]." % next(
        int(l[1:l.index("]")]) for l in p.splitlines() if l.startswith("[") and "ATC" in l)
    r = api.ask(question="What is the penalty for absence?")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sources"][0]["label"].startswith("Attachment: ATC")
    assert body["documents"] == "ok" and body["cached"] is False


@pytest.mark.parametrize("who,tid,status", [
    (None, 501, 401),
    ("unverified", 501, 403),
    ("alice", 501, 200),
    ("alice", 502, 200),          # a live private tender is listed publicly
    ("alice", 503, 404),          # taken down
    ("bob", 503, 404),            # even for its owner
    ("alice", 999, 404),          # does not exist: same answer as taken down
])
def test_api_access_matrix(api, who, tid, status):
    r = api.ask(tid=tid, who=who)
    assert r.status_code == status, r.text
    if status != 200:
        assert api.gen.calls == []


def test_api_not_found_and_taken_down_look_the_same(api):
    gone, missing = api.ask(tid=503), api.ask(tid=999)
    assert gone.status_code == missing.status_code == 404
    assert gone.json() == missing.json()
