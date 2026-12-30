"""BUG-004 (review, 30 Dec 2026): the bid PDF was read, the ATC failed to download, the
index said "ok", and the ATC was never tried again. A transient failure of any one
document is now retried, with a growing wait and a bounded number of tries; a retry
that brings nothing new costs no embeddings; answers, records and synopses made
without the missing file are made again once it arrives."""
from datetime import datetime, timedelta, timezone

import pytest

from app.ai import gemini as gm, pipeline as pl, store as st
from app.ai.cache import AnswerCache
from app.ai.chunk import DOCUMENT, Doc
from app.ai.documents import Gathered

pytestmark = pytest.mark.reliability

BID = Doc(DOCUMENT, ["Bid Number: GEM/2026/B/9100001 EMD Amount 50000 Bid End Date/Time 30-11-2026 14:00:00"])
ATC = Doc("Attachment: ATC", ["PENALTY CLAUSE A penalty of Rs 500 per guard per day will be deducted for absence."])
OK = {"name": DOCUMENT, "origin": "document", "status": "ok"}


def failed(reason="not answered: ReadTimeout", retry=True):
    return {"name": "Attachment: ATC", "origin": "link", "status": "failed", "reason": reason, "retry": retry}


class Portal:
    """gather() whose ATC fails `fails` times, then answers."""

    def __init__(self, fails=1, reason="not answered: ReadTimeout", retry=True):
        self.fails, self.reason, self.retry, self.calls = fails, reason, retry, 0

    def __call__(self, tender):
        self.calls += 1
        if self.calls <= self.fails:
            return Gathered([BID], [OK, failed(self.reason, self.retry)])
        return Gathered([BID, ATC], [OK, {"name": "Attachment: ATC", "origin": "link", "status": "ok"}])


class CountingEmbedder(gm.FakeEmbedder):
    def __init__(self):
        super().__init__()
        self.document_calls = 0

    def embed(self, texts, task):
        if task == "RETRIEVAL_DOCUMENT":
            self.document_calls += 1
        return super().embed(texts, task)


def age(store, tender_id, hours):
    """Pretend the stored index was built `hours` ago."""
    idx = store.load(tender_id)
    idx.built_at = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.save(idx)


def ask(t, cfg, store, emb=None, gen=None, cache=None, q="What is the penalty for absence?"):
    from tests.rag.conftest import Recording
    return pl.ask(t, q, store=store, cfg=cfg, embedder=emb or gm.FakeEmbedder(), generator=gen or Recording(),
                  cache=cache)


def test_the_reported_case_a_failed_attachment_is_tried_again(monkeypatch, golden_tender, cfg):
    portal, store = Portal(fails=1), st.MemoryStore()
    monkeypatch.setattr(pl, "gather", portal)
    first = ask(golden_tender, cfg, store)
    assert first.pdf_status == "ok" and not any("PENALTY" in c.text for c in first.sources)
    ask(golden_tender, cfg, store)
    assert portal.calls == 1                                       # not on every question
    age(store, golden_tender.id, cfg.retry_hours + 1)
    later = ask(golden_tender, cfg, store)
    assert portal.calls == 2 and any("PENALTY" in c.text for c in later.sources)
    assert store.load(golden_tender.id).retries == 0              # all read: the count starts again


def test_the_wait_grows_and_the_tries_stop(monkeypatch, golden_tender, cfg):
    portal, store = Portal(fails=99), st.MemoryStore()
    monkeypatch.setattr(pl, "gather", portal)
    ask(golden_tender, cfg, store)
    for n in range(pl.MAX_RETRIES):
        wait = cfg.retry_hours * 2 ** n
        age(store, golden_tender.id, wait - 1)
        ask(golden_tender, cfg, store)
        assert portal.calls == n + 1, f"retried too soon before try {n + 1}"
        age(store, golden_tender.id, wait + 1)
        ask(golden_tender, cfg, store)
        assert portal.calls == n + 2 and store.load(golden_tender.id).retries == n + 1
    age(store, golden_tender.id, 24 * 365)
    ask(golden_tender, cfg, store)
    assert portal.calls == pl.MAX_RETRIES + 1                     # given up


@pytest.mark.parametrize("reason", ["HTTP 404", "HTTP 410", "too large (over 8 MB)", "the PDF could not be read"])
def test_a_permanent_failure_is_not_retried(monkeypatch, golden_tender, cfg, reason):
    from app.ai import documents as dc
    assert dc.transient(reason) is False
    portal, store = Portal(fails=99, reason=reason, retry=False), st.MemoryStore()
    monkeypatch.setattr(pl, "gather", portal)
    ask(golden_tender, cfg, store)
    age(store, golden_tender.id, 24 * 30)
    ask(golden_tender, cfg, store)
    assert portal.calls == 1


@pytest.mark.parametrize("reason,want", [
    ("not answered: ReadTimeout", True), ("not fetched: GeM is refusing", True), ("HTTP 503", True),
    ("HTTP 429", True), ("HTTP 500", True), ("HTTP 408", True), ("HTTP 404", False), ("HTTP 403", False),
    ("too large (over 8 MB)", False), ("the server answered with a redirect, which is not followed", False),
])
def test_which_failures_are_transient(reason, want):
    from app.ai import documents as dc
    assert dc.transient(reason) is want


def test_gather_marks_each_failure(monkeypatch):
    import httpx
    from app.ai import documents as dc
    from tests.test_ai_documents import NIT, Site, client, tender
    monkeypatch.setenv("CONTACT_EMAIL", "team@tenderleo.test")
    monkeypatch.setattr(dc, "approved_paths", lambda: {"bidplus.gem.gov.in": ["/"]})
    for name in ("wait", "answered", "dropped"):
        monkeypatch.setattr(dc.gem_pace, name, lambda: None)
    dc._robots.clear()
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": NIT,
                 "https://bidplus.gem.gov.in/a.pdf": httpx.Response(503),
                 "https://bidplus.gem.gov.in/b.pdf": httpx.Response(404)})
    got = dc.gather(tender(document_url="https://bidplus.gem.gov.in/showbidDocument/1", raw={"links": [
        {"label": "A", "url": "https://bidplus.gem.gov.in/a.pdf"}, {"label": "B", "url": "https://bidplus.gem.gov.in/b.pdf"}]}),
        client=client(site))
    by = {s["name"]: s for s in got.status}
    assert by["Attachment: A"]["retry"] is True and by["Attachment: B"]["retry"] is False


def test_a_retry_that_brings_nothing_new_costs_no_embeddings(monkeypatch, golden_tender, cfg):
    portal, store, emb = Portal(fails=99), st.MemoryStore(), CountingEmbedder()
    monkeypatch.setattr(pl, "gather", portal)
    ask(golden_tender, cfg, store, emb=emb)
    age(store, golden_tender.id, cfg.retry_hours + 1)
    ask(golden_tender, cfg, store, emb=emb)
    assert portal.calls == 2 and emb.document_calls == 1


def test_an_answer_made_without_the_attachment_is_not_served_once_it_arrives(monkeypatch, golden_tender, cfg):
    from tests.rag.conftest import Recording
    portal, store, cache = Portal(fails=1), st.MemoryStore(), AnswerCache(st.MemoryBlobs())
    monkeypatch.setattr(pl, "gather", portal)
    gen = Recording(reply="The penalty is not in the documents we have.")
    ask(golden_tender, cfg, store, gen=gen, cache=cache)
    assert ask(golden_tender, cfg, store, gen=gen, cache=cache).cached
    age(store, golden_tender.id, cfg.retry_hours + 1)
    fresh = ask(golden_tender, cfg, store, gen=gen, cache=cache)
    assert not fresh.cached and len(gen.calls) == 2


def test_an_old_index_without_a_retry_count_still_loads():
    import json
    idx = pl.Index(1, "h", "fp", "m", [], [], "2026-12-01T00:00:00Z", "ok", [failed()])
    d = json.loads(idx.to_json())
    d.pop("retries", None)
    again = st.Index.from_json(json.dumps(d).encode())
    assert again is not None and again.retries == 0 and again.files == [failed()]


# ---- the synopsis and the Tender Record --------------------------------------------------------

def age_kept(blobs, hours):
    """Pretend every kept synopsis and record was made `hours` ago."""
    import json
    when = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for k, v in list(blobs.data.items()):
        if k.startswith(("ai/synopsis/", "ai/record/")):
            d = json.loads(v)
            d["made_at"] = when
            blobs.data[k] = json.dumps(d).encode()

@pytest.fixture
def off(monkeypatch):
    """Rules only: no model is called, so nothing here can reach the network."""
    from app.ai.config import settings
    monkeypatch.setenv("AI_FEATURES", "off")
    return settings()


@pytest.fixture
def syn_docs(monkeypatch):
    from app.ai import synopsis as sy
    portal = Portal(fails=1)

    def load(t, cfg, pdf, fetch):
        got = portal(t)
        return got.docs, "ok", got.status
    monkeypatch.setattr(sy, "load_documents", load)
    return portal


def test_a_synopsis_made_without_the_attachment_is_made_again_when_due(syn_docs, golden_tender, off):
    cfg = off
    from app.ai import synopsis as sy
    blobs = st.MemoryBlobs()
    sy.make(golden_tender, source_name="GeM", cfg=cfg, blobs=blobs)
    sy.make(golden_tender, source_name="GeM", cfg=cfg, blobs=blobs)
    assert syn_docs.calls == 1                                     # kept, as before
    age_kept(blobs, cfg.retry_hours + 1)
    sy.make(golden_tender, source_name="GeM", cfg=cfg, blobs=blobs)
    assert syn_docs.calls == 2
    age_kept(blobs, 24 * 365)
    sy.make(golden_tender, source_name="GeM", cfg=cfg, blobs=blobs)
    assert syn_docs.calls == 2                                     # all read now: kept for good


def test_the_record_knows_which_files_failed(syn_docs, golden_tender, off):
    cfg = off
    from app.ai import record as rec, synopsis as sy
    blobs = st.MemoryBlobs()
    sy.make(golden_tender, source_name="GeM", cfg=cfg, blobs=blobs)
    r = rec.cached(golden_tender, blobs=blobs, cfg=cfg)
    assert r is not None and any(f["status"] == "failed" for f in r["files"])


def test_a_synopsis_kept_before_this_change_is_still_served(golden_tender, off):
    import json
    from app.ai import synopsis as sy
    blobs = st.MemoryBlobs()
    blobs.put(sy._key(golden_tender.id), json.dumps({"stamp": sy._stamp(golden_tender, off),
                                                     "synopsis": {"ok": 1}}).encode())
    assert sy.cached(golden_tender, blobs=blobs, cfg=off) == {"ok": 1}


def test_the_synopsis_retries_are_bounded_too(golden_tender, off, monkeypatch):
    from app.ai import synopsis as sy
    portal = Portal(fails=99)
    monkeypatch.setattr(sy, "load_documents", lambda t, cfg, pdf, fetch: (portal(t).docs, "ok", portal_status()))

    def portal_status():
        return [OK, failed()]
    blobs = st.MemoryBlobs()
    sy.make(golden_tender, source_name="GeM", cfg=off, blobs=blobs)
    for n in range(pl.MAX_RETRIES):
        age_kept(blobs, off.retry_hours * 2 ** n + 1)
        sy.make(golden_tender, source_name="GeM", cfg=off, blobs=blobs)
    calls = portal.calls
    age_kept(blobs, 24 * 365)
    sy.make(golden_tender, source_name="GeM", cfg=off, blobs=blobs)
    assert calls == pl.MAX_RETRIES + 1 and portal.calls == calls
