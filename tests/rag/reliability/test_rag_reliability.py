"""Reliability: what happens when Gemini, storage or a portal fails, times out, sends
junk, or many people ask at once. The rule: a clear message for the user, nothing half
saved, nothing paid for twice, and no crash."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.ai import gemini as gm, pipeline as pl, store as st
from app.ai.cache import AnswerCache
from app.ai.chunk import Doc
from app.ai.documents import Gathered
from app.ai.errors import RagError

pytestmark = pytest.mark.reliability


@pytest.fixture
def golden_gather(monkeypatch, golden_docs):
    calls = []
    monkeypatch.setattr(pl, "gather", lambda t: calls.append(t.id) or Gathered(list(golden_docs), []))
    return calls


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    monkeypatch.setattr(pl, "_RETRY_PAUSE", 0)


class BrokenEmbedder(gm.FakeEmbedder):
    """Fails on the calls numbered in `fail_on` (1-based) with `error`."""

    def __init__(self, fail_on=(1,), error="Gemini HTTP 503: overloaded"):
        super().__init__()
        self.fail_on, self.error, self.n = set(fail_on), error, 0

    def embed(self, texts, task):
        self.n += 1
        if self.n in self.fail_on:
            raise gm.GeminiError(self.error)
        return super().embed(texts, task)


def _ask(t, cfg, gen, store=None, embedder=None, cache=None, q="What is the EMD amount?"):
    return pl.ask(t, q, store=store if store is not None else st.MemoryStore(), cfg=cfg,
                  embedder=embedder or gm.FakeEmbedder(), generator=gen, cache=cache)


# ---- embedding failures --------------------------------------------------------------------------

def test_embedding_failure_while_indexing_saves_nothing_and_says_busy(golden_gather, golden_tender, cfg, recording):
    gen, store, e = recording(), st.MemoryStore(), BrokenEmbedder(fail_on=(1, 2))
    with pytest.raises(RagError, match="busy"):
        _ask(golden_tender, cfg, gen, store, e)
    assert e.n == 2                                                          # tried twice, no more
    assert store.load(golden_tender.id) is None and gen.calls == []


def test_embedding_failure_on_the_question_keeps_the_index(golden_gather, golden_tender, cfg, recording):
    gen, store = recording(), st.MemoryStore()
    with pytest.raises(RagError, match="busy"):
        _ask(golden_tender, cfg, gen, store, BrokenEmbedder(fail_on=(2, 3)))
    assert store.load(golden_tender.id) is not None and gen.calls == []
    assert _ask(golden_tender, cfg, gen, store).text                        # next try works, no rebuild
    assert golden_gather == [golden_tender.id]


@pytest.mark.parametrize("fail_on", [(1,), (2,)])                         # indexing, the question
def test_a_single_transient_embedding_error_is_retried(golden_gather, golden_tender, cfg, recording, fail_on, logs):
    e = BrokenEmbedder(fail_on=fail_on)
    assert _ask(golden_tender, cfg, recording(), embedder=e).text
    assert e.n == 3 and "trying once more" in logs.text


def test_a_bad_embedding_request_is_not_retried(golden_gather, golden_tender, cfg, recording):
    e = BrokenEmbedder(fail_on=(1,), error="Gemini HTTP 400: invalid argument")
    with pytest.raises(RagError):
        _ask(golden_tender, cfg, recording(), embedder=e)
    assert e.n == 1


# ---- the language model: failures, timeouts, fallback --------------------------------------------------

@pytest.mark.parametrize("error", ["Gemini HTTP 503: high demand", "Gemini HTTP 429: quota",
                                   "Gemini HTTP 500: internal", "Gemini did not answer: ReadTimeout"])
def test_a_busy_smart_model_falls_back_to_the_fast_one(golden_gather, golden_tender, cfg, recording, error):
    gen = recording(fail=[gm.GeminiError(error)])
    ans = _ask(golden_tender, cfg, gen, q="Are we eligible with 3 years experience?")
    assert [c["model"] for c in gen.calls] == [cfg.smart_model, cfg.fast_model]
    assert ans.fallback_from == cfg.smart_model and ans.model == cfg.fast_model


def test_a_bad_request_is_not_hidden_by_the_fallback(golden_gather, golden_tender, cfg, recording):
    gen = recording(fail=[gm.GeminiError("Gemini HTTP 400: invalid argument")])
    with pytest.raises(RagError):
        _ask(golden_tender, cfg, gen, q="Are we eligible with 3 years experience?")
    assert len(gen.calls) == 1


def test_when_both_models_fail_the_user_gets_a_plain_message(golden_gather, golden_tender, cfg, recording):
    gen = recording(fail=[gm.GeminiError("Gemini HTTP 503: x"), gm.GeminiError("Gemini HTTP 503: y")])
    with pytest.raises(RagError, match="busy") as e:
        _ask(golden_tender, cfg, gen, q="Are we eligible?")
    assert "503" not in str(e.value) and "Gemini" not in str(e.value)


def _generator(handler):
    return gm.GeminiGenerator("k", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_a_real_timeout_becomes_a_busy_error_that_triggers_fallback():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)
    with pytest.raises(gm.GeminiError) as e:
        _generator(handler).generate("m", "s", "p", 100)
    assert pl._BUSY.search(str(e.value))


@pytest.mark.parametrize("payload", [
    {"candidates": []},
    {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}]}}]},
    {"candidates": "nonsense"},
    {"promptFeedback": {"blockReason": "SAFETY"}},
])
def test_empty_blocked_or_odd_answers_raise_not_crash(payload):
    with pytest.raises(gm.GeminiError):
        _generator(lambda r: httpx.Response(200, json=payload)).generate("m", "s", "p", 100)


def test_an_answer_cut_short_says_so():
    payload = {"candidates": [{"content": {"parts": [{"text": "The EMD is"}]}, "finishReason": "MAX_TOKENS"}]}
    got = _generator(lambda r: httpx.Response(200, json=payload)).generate("m", "s", "p", 100)
    assert "cut short" in got.text


# ---- storage and cache failures -----------------------------------------------------------------------------

class FailingStore(st.MemoryStore):
    def save(self, index):
        raise OSError("disk full")


class CorruptStore(st.MemoryStore):
    def load(self, tender_id):
        raise ValueError("bad json")


@pytest.mark.parametrize("store_cls", [FailingStore, CorruptStore])
def test_a_broken_store_still_answers(golden_gather, golden_tender, cfg, recording, store_cls):
    assert _ask(golden_tender, cfg, recording(), store_cls()).text


def test_a_corrupt_index_file_is_rebuilt(tmp_path, golden_gather, golden_tender, cfg, recording):
    store = st.FileStore(tmp_path)
    path = tmp_path / st.key(golden_tender.id)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{not json")
    assert _ask(golden_tender, cfg, recording(), store).text
    assert store.load(golden_tender.id) is not None


class BadBlobs(st.MemoryBlobs):
    def put(self, key, data):
        raise OSError("R2 down")


def test_a_cache_that_cannot_save_still_returns_the_answer(golden_gather, golden_tender, cfg, recording):
    assert _ask(golden_tender, cfg, recording(), cache=AnswerCache(BadBlobs())).text


@pytest.mark.parametrize("junk", [b"{", b"[]", b'{"text": 5, "cited": [], "sources": []}',
                                  b'{"text": "x", "cited": ["1"], "sources": []}'])
def test_a_garbled_cache_entry_is_a_miss(golden_gather, golden_tender, cfg, recording, junk):
    blobs, gen, store = st.MemoryBlobs(), recording(), st.MemoryStore()
    cache = AnswerCache(blobs)
    _ask(golden_tender, cfg, gen, store, cache=cache)
    for k in list(blobs.data):
        blobs.data[k] = junk
    again = _ask(golden_tender, cfg, gen, store, cache=cache)
    assert not again.cached and len(gen.calls) == 2


# ---- documents: failed, partial, duplicate ---------------------------------------------------------------------

def test_a_failed_download_answers_from_the_details_and_retries_later(monkeypatch, golden_tender, cfg, recording):
    tries = []
    monkeypatch.setattr(pl, "gather", lambda t: tries.append(1) or Gathered([], [{"name": "Bid document", "status": "failed"}]))
    store = st.MemoryStore()
    ans = _ask(golden_tender, cfg, recording(), store)
    assert ans.pdf_status == "failed" and [c.id for c in ans.sources] == ["d0"]
    _ask(golden_tender, cfg, recording(), store, q="What is the ePBG?")
    assert len(tries) == 1                                                 # not on every question
    idx = store.load(golden_tender.id)
    idx.built_at = (datetime.now(timezone.utc) - timedelta(hours=cfg.retry_hours + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.save(idx)
    _ask(golden_tender, cfg, recording(), store, q="Bid end?")
    assert len(tries) == 2


def test_partial_ingestion_keeps_what_was_read_and_records_the_rest(monkeypatch, golden_tender, golden_docs, cfg, recording):
    status = [{"name": "Bid document", "status": "ok"}, {"name": "Attachment: ATC", "status": "failed"}]
    monkeypatch.setattr(pl, "gather", lambda t: Gathered(golden_docs[:1], status))
    store = st.MemoryStore()
    ans = _ask(golden_tender, cfg, recording(), store)
    assert ans.pdf_status == "ok"
    assert store.load(golden_tender.id).files == status


def test_ingesting_the_same_documents_twice_is_idempotent(golden_tender, golden_docs, cfg):
    store = st.MemoryStore()
    a = pl.index_tender(golden_tender, embedder=gm.FakeEmbedder(), store=store, cfg=cfg, docs=golden_docs)
    b = pl.index_tender(golden_tender, embedder=gm.FakeEmbedder(), store=store, cfg=cfg, docs=golden_docs)
    assert a.source_hash == b.source_hash and a.chunks == b.chunks and a.vectors == b.vectors
    assert store.load(golden_tender.id).chunks == a.chunks             # replaced, not appended


def test_a_tender_with_no_text_at_all_says_so(monkeypatch, cfg, recording):
    from app.models import Tender
    monkeypatch.setattr(pl, "gather", lambda t: Gathered([Doc("Bid document", [""])], []))
    blank = Tender(id=1, title="", external_ref="", source_url="", raw_payload={})
    monkeypatch.setattr(pl, "details_text", lambda t: "")
    with pytest.raises(RagError, match="no text"):
        _ask(blank, cfg, recording())


# ---- concurrency ----------------------------------------------------------------------------------------------

def test_many_people_asking_at_once_all_get_the_same_answer(golden_gather, golden_tender, cfg, recording):
    gen, store, cache = recording(delay=0.01), st.MemoryStore(), AnswerCache(st.MemoryBlobs())
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda _: _ask(golden_tender, cfg, gen, store, cache=cache), range(32)))
    assert len({a.text for a in answers}) == 1
    assert all(a.cited == answers[0].cited for a in answers)
    assert 1 <= len(gen.calls) <= 32


def test_parallel_writes_of_one_file_never_fail_or_tear(tmp_path):
    """Two requests saving the same index or answer at once (FileBlobs, the local and
    Vercel /tmp store) must both succeed and leave one whole file."""
    blobs = st.FileBlobs(tmp_path)
    errors, start = [], threading.Barrier(12)

    def write(i):
        start.wait()
        try:
            for _ in range(30):
                blobs.put("ai/answers/501/x.json", (b'{"n": %d}' % i) * 200)
        except Exception as exc:          # noqa: BLE001
            errors.append(repr(exc))
    threads = [threading.Thread(target=write, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    data = blobs.get("ai/answers/501/x.json")
    assert data and len(set(data.split(b"}")[:-1])) == 1            # one writer's whole file
    assert not list(tmp_path.rglob("*.tmp*"))                        # no temp files left


def test_a_file_busy_for_a_moment_is_written_and_read_on_a_retry(tmp_path, monkeypatch):
    """What Windows does when another thread is replacing the same file."""
    import os
    blobs = st.FileBlobs(tmp_path)
    real_replace, real_read = os.replace, type(tmp_path).read_bytes
    fails = {"replace": 2, "read": 2}

    def busy_replace(a, b):
        if fails["replace"]:
            fails["replace"] -= 1
            raise PermissionError(13, "Access is denied")
        return real_replace(a, b)

    def busy_read(self):
        if fails["read"]:
            fails["read"] -= 1
            raise PermissionError(13, "Access is denied")
        return real_read(self)
    monkeypatch.setattr(st.os, "replace", busy_replace)
    monkeypatch.setattr(type(tmp_path), "read_bytes", busy_read)
    blobs.put("ai/answers/501/y.json", b"{}")
    assert blobs.get("ai/answers/501/y.json") == b"{}"
    assert fails == {"replace": 0, "read": 0}


def test_a_file_that_stays_busy_still_fails_loudly(tmp_path, monkeypatch):
    def never(a, b):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(st.os, "replace", never)
    monkeypatch.setattr(st, "_BUSY_TRIES", 3)
    with pytest.raises(PermissionError):
        st.FileBlobs(tmp_path).put("ai/x.json", b"{}")
    assert not list(tmp_path.rglob("*.tmp"))                        # no temp file left behind


# ---- the API never shows a trace ------------------------------------------------------------------------------

def test_an_unexpected_bug_is_a_503_with_a_plain_message(api, monkeypatch):
    def boom(*a, **k):
        raise ZeroDivisionError("secret internals")
    monkeypatch.setattr("app.ai.routes.ask", boom)
    r = api.ask()
    assert r.status_code == 503
    assert "secret" not in r.text and "Traceback" not in r.text
