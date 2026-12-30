"""Documents that contradict each other (review, 30 Dec 2026, RAG eval: the `bid-end`
and `winner` misses).

- A corrigendum (or addendum, amendment) is newer than the documents it changes:
  the prompt says so, and an answer that gives only the old value gets the new
  one added (the latest corrigendum's), cited to the corrigendum.
- Two documents that disagree without a corrigendum are left to the model, which
  is told to give both; nothing is added.
- A question about who won (this or an earlier tender) is refused without a model
  call unless a retrieved source speaks of an award: the evidence decides.
"""
import re

import pytest

from app.ai import gemini as gm, pipeline as pl, store as st
from app.ai.chunk import DOCUMENT, Doc
from app.models import Tender

pytestmark = pytest.mark.integration

BID = Doc(DOCUMENT, ["Bid Number: GEM/2026/B/9100001 Dated: 19-11-2026\nBid End Date/Time 30-11-2026 14:00:00\n"
                     "Bid Opening Date/Time 01-12-2026 14:00:00",
                     "EMD Detail\nEMD Amount 50000\nePBG Percentage(%) 3.00"])
ATC = Doc("Attachment: ATC", ["PENALTY CLAUSE A penalty of Rs 500 per guard per day for absence."])
COR1 = Doc("Attachment: Corrigendum", ["CORRIGENDUM 1 dated 25-11-2026\nThe bid end date is extended. "
                                       "New Bid End Date/Time 07-12-2026 14:00:00. All other terms remain the same."])
COR2 = Doc("Attachment: Corrigendum 2", ["CORRIGENDUM 2 dated 03-12-2026\nThe bid end date is extended again. "
                                         "New Bid End Date/Time 14-12-2026 14:00:00."])
COR_EMD = Doc("Attachment: Addendum", ["ADDENDUM 1 dated 26-11-2026\nNew EMD Amount Rs 60,000. Other terms unchanged."])


class Script:
    """A model that answers with `reply(prompt)`; counts its calls."""

    model = "script"

    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        self.prompts.append(prompt)
        text = self.reply(prompt)
        return gm.Generated(text, model, 100, 10)


class CountingEmbedder(gm.FakeEmbedder):
    def __init__(self):
        super().__init__()
        self.queries = 0

    def embed(self, texts, task):
        if task == "RETRIEVAL_QUERY":
            self.queries += 1
        return super().embed(texts, task)


def n_of(prompt, name):
    """The source number the prompt gave the first chunk of document `name`."""
    m = re.search(rf"^\[(\d+)\] \({re.escape(name)}[,)]", prompt, re.M)
    assert m, f"{name} was not retrieved"
    return int(m.group(1))


def n_with(prompt, needle):
    """The number of the source whose text holds `needle`."""
    for m in re.finditer(r"^\[(\d+)\] \([^)]*\)\n(.*?)(?=^\[\d+\] \(|^COMPANY PROFILE:)", prompt, re.S | re.M):
        if needle in m.group(2):
            return int(m.group(1))
    raise AssertionError(f"no source holds {needle!r}")


def order(prompt):
    return [m.group(1) for m in re.finditer(r"^\[\d+\] \(([^,)]+)", prompt, re.M)]


@pytest.fixture
def world(cfg):
    def make(*docs, tid=601):
        t = Tender(id=tid, title="Security guard services", external_ref="GEM/2026/B/9100001",
                   organization="Kendriya Vidyalaya", source_url="", raw_payload={})
        store, emb = st.MemoryStore(), CountingEmbedder()
        pl.index_tender(t, embedder=emb, store=store, cfg=cfg, docs=list(docs))

        def ask(q, reply):
            gen = Script(reply)
            return pl.ask(t, q, store=store, cfg=cfg, embedder=emb, generator=gen), gen, emb
        return ask
    return make


def old_value(prompt):
    return f"The bid end date is 30-11-2026 14:00 [{n_with(prompt, '30-11-2026')}]."


# ---- corrigendum precedence --------------------------------------------------------------------

def test_both_documents_reach_the_model_in_document_order(world):
    a, gen, _ = world(BID, ATC, COR1)("What is the bid end date?", old_value)
    names = order(gen.prompts[0])
    assert names.index(DOCUMENT) < names.index("Attachment: Corrigendum")


def test_an_answer_with_only_the_old_date_gets_the_new_one(world):
    a, gen, _ = world(BID, ATC, COR1)("What is the bid end date?", old_value)
    assert "07-12-2026" in a.text and "30-11-2026" in a.text          # both, as the prompt asks
    cor = n_of(gen.prompts[0], "Attachment: Corrigendum")
    assert cor in a.cited and a.unsupported == 0
    assert a.text.index("30-11-2026") < a.text.index("07-12-2026")    # the newer is the note


def test_the_latest_of_two_corrigenda_wins(world):
    a, gen, _ = world(BID, COR1, COR2)("What is the bid end date?", old_value)
    assert "14-12-2026" in a.text and n_of(gen.prompts[0], "Attachment: Corrigendum 2") in a.cited
    assert "07-12-2026" not in a.text.split("30-11-2026", 1)[1]        # not the superseded corrigendum


def test_an_amended_amount_is_added_too(world):
    def emd(prompt):
        return f"The EMD is Rs 50,000 [{n_with(prompt, 'EMD Amount 50000')}]."
    a, gen, _ = world(BID, COR_EMD)("What is the EMD amount?", emd)
    assert "60,000" in a.text and n_of(gen.prompts[0], "Attachment: Addendum") in a.cited


@pytest.mark.parametrize("reply", [
    lambda p: f"The bid end date is 07-12-2026 [{n_of(p, 'Attachment: Corrigendum')}].",
    lambda p: f"The bid closes on 7 Dec 2026 at 2 PM [{n_of(p, 'Attachment: Corrigendum')}] "
              f"(it was 30 Nov 2026 [{n_with(p, '30-11-2026')}]).",
])
def test_nothing_is_added_when_the_answer_already_has_the_new_value(world, reply):
    a, gen, _ = world(BID, COR1)("What is the bid end date?", reply)
    assert a.text.count("07-12-2026") + a.text.count("7 Dec 2026") == 1
    assert "corrigendum changes" not in a.text.lower()


def test_a_corrigendum_about_something_else_adds_nothing(world):
    def emd(prompt):
        return f"The EMD is Rs 50,000 [{n_with(prompt, 'EMD Amount 50000')}]."
    a, _gen, _ = world(BID, COR1)("What is the EMD amount?", emd)
    assert "07-12-2026" not in a.text and "corrigendum" not in a.text.lower()


def test_documents_that_disagree_without_a_corrigendum_are_left_to_the_model(world):
    other = Doc("Attachment: ATC", ["EMD Detail\nEMD Amount 60000 payable online."])

    def emd(prompt):
        return f"The EMD is Rs 50,000 [{n_with(prompt, 'EMD Amount 50000')}]."
    a, gen, _ = world(BID, other)("What is the EMD amount?", emd)
    assert a.text == f"The EMD is Rs 50,000 [{n_with(gen.prompts[0], 'EMD Amount 50000')}]."
    names = [n for n in order(gen.prompts[0]) if n in (DOCUMENT, "Attachment: ATC")]
    assert names == sorted(names, key=[DOCUMENT, "Attachment: ATC"].index)   # document order, as before


def test_new_wording_outside_a_corrigendum_adds_nothing(world):
    """Only a corrigendum, addendum or amendment overrides: an ATC that says "New ..."
    is one more source that disagrees, left to the model."""
    atc = Doc("Attachment: ATC", ["For re-tendered lots: New Bid End Date/Time 10-12-2026 14:00:00."])
    a, _gen, _ = world(BID, atc)("What is the bid end date?", old_value)
    assert "10-12-2026" not in a.text and "corrigendum" not in a.text.lower()


def test_the_prompt_says_the_corrigendum_applies():
    from app.ai.prompt import SYSTEM_PROMPT
    assert re.search(r"corrigendum[^.]*newer[^.]*appl", SYSTEM_PROMPT, re.I | re.S)


# ---- who won: refused on the evidence ------------------------------------------------------------

@pytest.mark.parametrize("q", [
    "Which company won this tender last year?",
    "Who won the previous tender?",
    "Who was the L1 bidder?",
    "Which firm was awarded this contract?",
    "is tender ka winner kaun tha?",
    "pichli baar kisne jeeta?",
])
def test_who_won_is_refused_without_a_model_call_when_no_source_speaks_of_it(world, q):
    a, gen, emb = world(BID, ATC, COR1)(q, old_value)
    assert gen.prompts == [] and "not in the tender documents" in a.text
    assert a.cited == [] and a.unsupported == 0


def test_who_won_goes_to_the_model_when_a_source_speaks_of_an_award(world):
    award = Doc("Attachment: Award", ["AWARD OF CONTRACT\nThe contract is awarded to Shakti Security Services, "
                                      "the L1 bidder."])
    a, gen, _ = world(BID, award)("Which company won this tender?",
                                  lambda p: f"Shakti Security Services [{n_of(p, 'Attachment: Award')}].")
    assert len(gen.prompts) == 1 and "Shakti" in a.text


@pytest.mark.parametrize("q", [
    "What is the turnover required for the last 3 years?",
    "What happens if the L1 bidder does not deploy guards?",
    "Who will evaluate the bids?",
    "Which documents must the winning bidder submit?",
    "Who will be the successful bidder if two bidders quote the same price?",
    "What is the penalty for absence?",
])
def test_ordinary_questions_still_reach_the_model(world, q):
    _a, gen, _ = world(BID, ATC)(q, lambda p: "This is not in the tender documents we have.")
    assert len(gen.prompts) == 1


# ---- the offline eval ----------------------------------------------------------------------------

def test_the_golden_set_now_gets_bid_end_and_winner_right(cfg):
    from evals import rag_metrics as rm
    report = rm.run(rm.load(), embedder=gm.FakeEmbedder(), generator=rm.ReferenceModel(), cfg=cfg)
    rows = {r["id"]: r for r in report.rows}
    assert rows["bid-end"]["correctness"] == 1.0 and rows["bid-end"]["citation_accuracy"] == 1.0
    assert rows["bid-end"]["conflict_coverage"] == 1.0
    assert rows["winner"]["refusal_accuracy"] == 1.0
    s = report.summary()
    assert s["hallucination"] == 0.0 and s["faithfulness"] == 1.0
