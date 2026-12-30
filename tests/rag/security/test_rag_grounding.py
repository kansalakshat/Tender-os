"""BUG-001 (review, 30 Dec 2026): a chat answer with an invented amount and a valid
citation was returned as it was. Every figure an answer states (amounts, dates,
counts, percentages) must be in the sources it cites; a claim that is not is removed,
an answer left with nothing is replaced by a safe one, and none of it is cached."""
import pytest

from app.ai import pipeline as pl, store as st
from app.ai.cache import AnswerCache
from app.ai.documents import Gathered

pytestmark = pytest.mark.security

FALLBACK = "could not confirm"


@pytest.fixture
def gathered(monkeypatch, golden_docs):
    monkeypatch.setattr(pl, "gather", lambda t: Gathered(list(golden_docs), []))


def n_of(prompt, text):
    n = None
    for line in prompt.splitlines():
        if line.startswith("[") and "] (" in line:
            n = int(line[1:line.index("]")])
        elif text in line and n is not None:
            return n
    raise AssertionError(text)


def ask(t, cfg, gen, q="What is the EMD amount?", cache=None, store=None):
    return pl.ask(t, q, store=store or st.MemoryStore(), cfg=cfg, embedder=pl.FakeEmbedder(), generator=gen,
                  cache=cache)


def test_the_reported_case_an_invented_amount_with_a_valid_citation(gathered, golden_tender, cfg, recording, api):
    """The review's own reproduction, through the API."""
    api.gen.reply = lambda p: "The EMD is Rs 98,76,543 [%d]." % n_of(p, "EMD Amount")
    r = api.ask(question="What is the EMD amount?")
    assert r.status_code == 200
    body = r.json()
    assert "98,76,543" not in body["answer"] and FALLBACK in body["answer"].lower()
    assert body["sources"] == []


def test_an_invented_amount_is_never_cached(gathered, golden_tender, cfg, recording):
    blobs = st.MemoryBlobs()
    gen = recording(reply=lambda p: "The EMD is Rs 98,76,543 [%d]." % n_of(p, "EMD Amount"))
    first = ask(golden_tender, cfg, gen, cache=AnswerCache(blobs))
    assert FALLBACK in first.text.lower() and blobs.data == {}
    again = ask(golden_tender, cfg, gen, cache=AnswerCache(blobs))
    assert not again.cached and len(gen.calls) == 2


def test_only_the_unsupported_sentence_goes(gathered, golden_tender, cfg, recording, logs):
    gen = recording(reply=lambda p: ("The EMD is Rs 50,000 [%d]. The tender fee is Rs 5,000 [%d]."
                                     % (n_of(p, "EMD Amount"), n_of(p, "EMD Amount"))))
    a = ask(golden_tender, cfg, gen)
    assert "Rs 50,000" in a.text and "5,000" not in a.text
    assert logs.events("ai.ask")[0]["unsupported"] == 1


@pytest.mark.parametrize("reply,keep", [
    ("The EMD is Rs 50,000 [{emd}].", "Rs 50,000"),                                     # Indian grouping
    ("The EMD is ₹50000 [{emd}].", "50000"),
    ("Bids close on 7 Dec 2026, 14:00 [{corr}].", "7 Dec 2026"),                         # the prompt's date style
    ("ePBG is 3% of the contract value [{epbg}].", "3%"),
    ("EMD 50,000 hai [{emd}].", "50,000"),                                              # Hindi
    ("This is not in the tender documents we have. Please check the NIT.", "not in the tender"),
])
def test_figures_that_are_in_the_cited_source_stay(gathered, golden_tender, cfg, recording, reply, keep):
    def make(p):
        return reply.format(emd=n_of(p, "EMD Amount"), corr=n_of(p, "New Bid End"), epbg=n_of(p, "ePBG Percentage"))
    a = ask(golden_tender, cfg, recording(reply=make), q="What is the EMD, bid end and ePBG?")
    assert keep in a.text and FALLBACK not in a.text.lower()


def test_a_figure_must_be_in_the_source_it_cites_not_just_any_source(gathered, golden_tender, cfg, recording):
    """50,000 is on the bid's page 2, not on the corrigendum it cites."""
    gen = recording(reply=lambda p: "The EMD is Rs 50,000 [%d]." % n_of(p, "New Bid End"))
    assert FALLBACK in ask(golden_tender, cfg, gen, q="EMD and bid end?").text.lower()


def test_an_uncited_figure_is_unsupported(gathered, golden_tender, cfg, recording):
    gen = recording(reply="The EMD is Rs 50,000.")
    assert FALLBACK in ask(golden_tender, cfg, gen).text.lower()


def test_a_figure_from_the_question_may_be_repeated(gathered, golden_tender, cfg, recording):
    gen = recording(reply="With your 3 crore turnover, check the bid's turnover rule [1].")
    a = ask(golden_tender, cfg, gen, q="We have 3 crore turnover, are we eligible?")
    assert "3 crore" in a.text and FALLBACK not in a.text.lower()


def test_bullets_are_checked_one_by_one(gathered, golden_tender, cfg, recording):
    def make(p):
        e = n_of(p, "EMD Amount")
        return f"EMD details:\n- Amount: Rs 50,000 [{e}]\n- Validity: 999 days [{e}]"
    a = ask(golden_tender, cfg, recording(reply=make))
    assert "Rs 50,000" in a.text and "999" not in a.text


def test_one_citation_after_several_sentences_covers_them(gathered, golden_tender, cfg, recording):
    """Models often cite once at the end; the sentences before it are checked against it."""
    def make(p):
        n = n_of(p, "PENALTY CLAUSE")
        return f"A penalty of Rs 500 per guard per day is deducted for absence. The total is capped at 10% [{n}]."
    a = ask(golden_tender, cfg, recording(reply=make), q="What is the penalty for absence?")
    assert "Rs 500" in a.text and "10%" in a.text


def test_the_borrowed_citation_must_still_hold_the_figure(gathered, golden_tender, cfg, recording):
    def make(p):
        n = n_of(p, "PENALTY CLAUSE")
        return f"A penalty of Rs 900 per guard per day is deducted. The total is capped at 10% [{n}]."
    a = ask(golden_tender, cfg, recording(reply=make), q="What is the penalty for absence?")
    assert "900" not in a.text and "10%" in a.text


def test_page_numbers_are_references_not_figures(gathered, golden_tender, cfg, recording):
    gen = recording(reply=lambda p: "The EMD is on page 2 of the bid document [%d]." % n_of(p, "EMD Amount"))
    assert "page 2" in ask(golden_tender, cfg, gen).text


@pytest.mark.parametrize("said,kept", [
    ("The bid closes at 2 PM [1].", True), ("The bid closes at 2:00 pm [1].", True),
    ("The bid closes at 14:00 [1].", True), ("The bid closes at 3 PM [1].", False),
    ("The bid closes at 2 AM [1].", False), ("Opening is at 11 AM [1].", False),
])
def test_a_time_in_12_hour_form_is_the_same_figure(said, kept):
    from app.ai.chunk import Chunk
    src = [Chunk("c1", "Bid document", 1, "Bid End Date/Time 07-12-2026 14:00:00")]
    _text, removed = pl.ground(said, src)
    assert (removed == 0) is kept
