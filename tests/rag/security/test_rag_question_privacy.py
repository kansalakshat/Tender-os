"""BUG-003 (review, 30 Dec 2026): an email address typed in a question reached the model
unmasked. Personal data in a question (email, mobile, bank account, IFSC, PAN, Aadhaar,
a bare long number) is removed before the question is embedded, sent, cached or logged;
tender references, amounts and dates stay."""
import json

import pytest

from app.ai import gemini as gm, guard, pipeline as pl, privacy, store as st
from app.ai.cache import AnswerCache
from app.ai.documents import Gathered
from tests.rag.pii import PII

pytestmark = pytest.mark.security

SECRETS = {**PII, "pan": "ABCDE1234F", "aadhaar": "2345 6789 0123", "bare": "50100234567890"}


@pytest.fixture
def gathered(monkeypatch, golden_docs):
    monkeypatch.setattr(pl, "gather", lambda t: Gathered(list(golden_docs), []))


class SeeingEmbedder(gm.FakeEmbedder):
    def __init__(self):
        super().__init__()
        self.seen = []

    def embed(self, texts, task):
        self.seen.extend(texts)
        return super().embed(texts, task)


QUESTIONS = [
    f"I am {SECRETS['email']}, what is the EMD?",
    f"Call me on {SECRETS['phone']} about the EMD",
    f"Refund the EMD to account no. {SECRETS['account']} IFSC {SECRETS['ifsc']}",
    f"My PAN is {SECRETS['pan']}, can I bid?",
    f"My Aadhaar {SECRETS['aadhaar']} - am I eligible?",
    f"Use {SECRETS['bare']} for the EMD refund",
]


@pytest.mark.parametrize("question", QUESTIONS)
def test_the_question_reaches_nothing_with_personal_data(gathered, golden_tender, cfg, recording, logs, question):
    gen, emb, blobs = recording(), SeeingEmbedder(), st.MemoryBlobs()
    a = pl.ask(golden_tender, question, store=st.MemoryStore(), cfg=cfg, embedder=emb, generator=gen,
               cache=AnswerCache(blobs))
    everything = " ".join([gen.calls[0]["prompt"], gen.calls[0]["system"], *emb.seen, logs.text, a.text,
                           *(v.decode() for v in blobs.data.values())])
    for value in SECRETS.values():
        assert value not in everything, value
    assert "[removed]" in gen.calls[0]["prompt"].rsplit("QUESTION:", 1)[1]


def test_the_reported_case_through_the_api(api):
    r = api.ask(question=f"Send the EMD details to {SECRETS['email']} please")
    assert r.status_code == 200
    assert SECRETS["email"] not in api.gen.calls[0]["prompt"]


@pytest.mark.parametrize("question,keep", [
    ("What is the EMD for GEM/2026/B/8307111?", "GEM/2026/B/8307111"),
    ("Is the EMD Rs 18,00,000 or Rs 50,000?", "Rs 18,00,000 or Rs 50,000"),
    ("Was the bid end moved from 30-11-2026 14:00 to 07-12-2026?", "30-11-2026 14:00 to 07-12-2026"),
    ("We have 3 crore turnover and 5 years, eligible?", "3 crore turnover and 5 years"),
    ("Estimated value 106212720 sahi hai?", "106212720"),
    ("TDLEO_0000502 ka EMD kitna hai?", "TDLEO_0000502"),
])
def test_tender_numbers_in_a_question_are_kept(question, keep):
    assert keep in guard.check_question(question)


def test_the_same_question_with_different_addresses_shares_one_cache_entry(gathered, golden_tender, cfg, recording):
    gen, blobs, store = recording(), st.MemoryBlobs(), st.MemoryStore()
    for who in ("a@example.com", "b@example.com"):
        pl.ask(golden_tender, f"I am {who}, what is the EMD?", store=store, cfg=cfg, embedder=pl.FakeEmbedder(),
               generator=gen, cache=AnswerCache(blobs))
    assert len(gen.calls) == 1 and len(blobs.data) == 1
    assert "example.com" not in json.dumps({k: v.decode() for k, v in blobs.data.items()})


def test_a_company_profile_is_cleaned_too(gathered, golden_tender, cfg, recording):
    gen = recording()
    pl.ask(golden_tender, "Are we eligible?", profile=f"Turnover 3 crore. Contact {SECRETS['email']}",
           store=st.MemoryStore(), cfg=cfg, embedder=pl.FakeEmbedder(), generator=gen)
    assert SECRETS["email"] not in gen.calls[0]["prompt"] and "Turnover 3 crore" in gen.calls[0]["prompt"]


def test_clean_question_alone():
    assert privacy.clean_question(f"mail {SECRETS['email']} or {SECRETS['phone']}") == "mail [removed] or [removed]"
