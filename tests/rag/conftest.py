"""Shared fixtures for the RAG suite: the golden tender, deterministic models, stores,
and an API client on an in-memory database. Nothing here reaches a network or a real
key: GEMINI_API_KEY is a placeholder, and tests/conftest.py refuses real requests."""
from __future__ import annotations

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from app.ai import gemini as gm, pipeline as pl, routes, store as st
from app.ai.cache import AnswerCache
from app.ai.chunk import Doc
from app.ai.config import settings
from evals import rag_metrics as rm

from tests.rag.pii import PII


@pytest.fixture
def cfg(monkeypatch):
    """AI switched on with a placeholder key and the documented defaults."""
    for k in ("RAG_CHUNK_WORDS", "RAG_CHUNK_OVERLAP", "RAG_TOP_K", "GEMINI_FAST_MODEL", "GEMINI_SMART_MODEL",
              "AI_PER_MINUTE", "AI_DAILY_LIMIT", "AI_GLOBAL_DAILY", "AI_SYNOPSIS_DAILY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("AI_FEATURES", "on")
    return settings()


@pytest.fixture
def golden():
    return rm.load()


@pytest.fixture
def golden_tender(golden):
    return rm.tender_of(golden)


@pytest.fixture
def golden_docs(golden):
    return rm.docs_of(golden)


@pytest.fixture
def embedder():
    return gm.FakeEmbedder()


@pytest.fixture
def index(golden_tender, golden_docs, embedder, cfg):
    return pl.index_tender(golden_tender, embedder=embedder, store=st.MemoryStore(), cfg=cfg, docs=golden_docs)


class Recording:
    """A generator that records every call and answers with `reply` (text or a
    callable of the prompt; by default the EMD, citing its source), or raises `fail`
    (one error, or a list consumed in order)."""

    def __init__(self, reply=None, fail=None, delay=0.0):
        self.reply, self.fail, self.delay = reply, fail, delay
        self.calls = []
        self._lock = threading.Lock()

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        import time
        with self._lock:
            self.calls.append({"model": model, "system": system, "prompt": prompt, "max_tokens": max_tokens})
            fail = self.fail.pop(0) if isinstance(self.fail, list) and self.fail else (
                None if isinstance(self.fail, list) else self.fail)
        if self.delay:
            time.sleep(self.delay)
        if fail:
            raise fail
        reply = self.reply if self.reply is not None else _grounded_emd
        text = reply(prompt) if callable(reply) else reply
        return gm.Generated(text, model, len(prompt) // 4, len(text) // 4)


def _grounded_emd(prompt: str) -> str:
    """The default answer: the EMD, citing the source that states it (or none)."""
    n = None
    for line in prompt.splitlines():
        if line.startswith("[") and "] (" in line:
            n = int(line[1:line.index("]")])
        elif "EMD Amount 50000" in line and n is not None:
            return f"The EMD is Rs 50,000 [{n}]."
    return "The EMD is stated in the bid document [1]."


@pytest.fixture
def recording():
    return Recording


@pytest.fixture
def reference():
    return rm.ReferenceModel()


@pytest.fixture
def pii_doc():
    """A bid page carrying every kind of personal data a GeM bid prints."""
    return Doc("Bid document", [
        "Bid Number: GEM/2026/B/9100002\nForms of EMD and PBG\nBeneficiary name KV Vikas Nidhi Account No.\n"
        f"{PII['account']}\nIFSC Code {PII['ifsc']} Bank Name State Bank of India.\n"
        f"Contact {PII['email']} or {PII['phone']} for site visits.\nEMD Amount 50000 payable online."])


@pytest.fixture
def logs(caplog):
    """Every record of the "ai" logger, as text and as parsed JSON lines."""
    caplog.set_level(logging.DEBUG, logger="ai")

    class Logs:
        @property
        def text(self):
            return "\n".join(r.getMessage() for r in caplog.records)

        def events(self, name):
            out = []
            for r in caplog.records:
                try:
                    d = json.loads(r.getMessage())
                except ValueError:
                    continue
                if d.get("event") == name:
                    out.append(d)
            return out
    return Logs()


# ---- the API on an in-memory database ---------------------------------------------------------

@pytest.fixture
def api(session_factory, monkeypatch, cfg, golden_docs):
    """A TestClient with signed-in users, a public tender (501, the golden one), a live
    private tender (502) and a removed one (503). Gemini is a Recording; documents
    come from the golden set, never the network."""
    from app.api import app
    from app.auth import SESSION_COOKIE, make_session
    from app.db import get_db
    from app.models import Company, PrivateTender, Source, Tender, User

    gen = Recording()
    store, blobs, syn_blobs = st.MemoryStore(), st.MemoryBlobs(), st.MemoryBlobs()
    monkeypatch.setattr(routes, "clients", lambda c: (gm.FakeEmbedder(), gen))
    monkeypatch.setattr(routes, "index_store", lambda: store)
    monkeypatch.setattr(routes, "answer_cache", lambda: AnswerCache(blobs))
    monkeypatch.setattr(routes, "synopsis_blobs", lambda: syn_blobs)
    from app.ai.documents import Gathered as G
    monkeypatch.setattr(pl, "gather", lambda tender: G(list(golden_docs), [{"name": "Bid document", "status": "ok"}]))

    s = session_factory()
    users = {n: User(email=f"{n}@example.com", email_verified=(n != "unverified"))
             for n in ("alice", "bob", "unverified")}
    s.add_all(users.values())
    s.add(Source(id=1, name="GeM", base_url="https://bidplus.gem.gov.in"))
    s.add(Source(id=2, name="Tenderleo private", base_url="https://www.tenderleo.com"))
    s.add(Tender(id=501, source_id=1, external_ref="GEM/2026/B/9100001", title="Security guards for KV",
                 source_url="https://bidplus.gem.gov.in/x", raw_payload={}, document_url="https://bidplus.gem.gov.in/d/1"))
    for tid, status in ((502, "live"), (503, "removed")):
        s.add(Tender(id=tid, source_id=2, external_ref=f"TDLEO_000{tid}", title="Private: cleaning",
                     source_url=f"https://www.tenderleo.com/t/{tid}", raw_payload={}))
    s.flush()
    co = Company(user_id=users["bob"].id, name="Bob Facilities")
    s.add(co)
    s.flush()
    s.add_all([PrivateTender(company_id=co.id, status="live", tender_id=502, title="Private: cleaning"),
               PrivateTender(company_id=co.id, status="removed", tender_id=503, title="Private: cleaning")])
    s.commit()
    app.dependency_overrides[get_db] = lambda: session_factory()
    client = TestClient(app)

    class Api:
        def __init__(self):
            self.client, self.users, self.gen, self.store, self.blobs = client, users, gen, store, blobs
            self.session_factory = session_factory

        def as_(self, name):
            self.client.cookies.clear()
            if name:
                self.client.cookies.set(SESSION_COOKIE, make_session(self.users[name]))
            return self.client

        def ask(self, tid=501, question="What is the EMD amount?", who="alice", **kw):
            return self.as_(who).post(f"/ai/tenders/{tid}/ask", json={"question": question}, **kw)
    yield Api()
    app.dependency_overrides.clear()
