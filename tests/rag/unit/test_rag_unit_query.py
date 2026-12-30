"""Unit: embeddings, query routing, ranking, prompt construction, input and output
validation and citations. Every model is a fake; nothing leaves the machine."""
import math

import httpx
import pytest

from app.ai import gemini as gm, guard, pipeline as pl, prompt as pr
from app.ai.chunk import Chunk
from app.ai.errors import QuestionError

pytestmark = pytest.mark.unit


# ---- embeddings ----------------------------------------------------------------------------------

def test_normalise_gives_unit_vectors_and_survives_zero():
    v = gm.normalise([3.0, 4.0])
    assert v == pytest.approx([0.6, 0.8])
    assert gm.normalise([0.0, 0.0]) == [0.0, 0.0]


def test_fake_embedder_is_deterministic_and_unit_length():
    e = gm.FakeEmbedder()
    a, b = e.embed(["EMD amount", "EMD amount"], "RETRIEVAL_QUERY")
    assert a == b and math.isclose(sum(x * x for x in a), 1.0, rel_tol=1e-9)


def _gemini_embed(handler):
    return gm.GeminiEmbedder("k", "gemini-embedding-001", 4, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_gemini_embedder_sends_task_and_size_and_normalises():
    seen = {}

    def handler(req):
        import json
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"embeddings": [{"values": [2, 0, 0, 0]}]})
    [v] = _gemini_embed(handler).embed(["EMD?"], "RETRIEVAL_QUERY")
    assert v == [1.0, 0.0, 0.0, 0.0]
    req = seen["requests"][0]
    assert req["taskType"] == "RETRIEVAL_QUERY" and req["outputDimensionality"] == 4


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"embeddings": []}),               # fewer vectors than texts
    httpx.Response(200, json={"something": "else"}),
    httpx.Response(500, text="boom"),
])
def test_gemini_embedder_turns_bad_answers_into_gemini_error(response):
    with pytest.raises(gm.GeminiError):
        _gemini_embed(lambda req: response).embed(["EMD?"], "RETRIEVAL_QUERY")


# ---- query classification (the router) -----------------------------------------------------------

@pytest.mark.parametrize("question,smart", [
    ("What is the EMD amount?", False),
    ("Bid end date?", False),
    ("EMD kitna hai?", False),
    ("Are we eligible with 2 crore turnover?", True),
    ("Compare the penalty clauses", True),
    ("Explain the scope of work", True),
    ("Hum patra hai kya?", True),
    ("x " * 200, True),                                          # long questions go smart
])
def test_router_sends_hard_questions_to_the_smart_model(cfg, question, smart):
    assert pl.route(question, cfg) == (cfg.smart_model if smart else cfg.fast_model)


# ---- retrieval and reranking ------------------------------------------------------------------------

def test_rank_scores_every_chunk_best_first(index, embedder):
    q = "What is the EMD amount?"
    ranked = pl.rank(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0])
    assert len(ranked) == len(index.chunks)
    scores = [s for s, _ in ranked]
    assert scores == sorted(scores, reverse=True)
    assert "EMD" in ranked[0][1].text


def test_exact_terms_win_over_vague_similarity(index, embedder):
    """Keyword weight: a rare exact term (ePBG) must put its page first."""
    q = "ePBG percentage"
    assert "ePBG" in pl.rank(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0])[0][1].text


@pytest.mark.parametrize("k", [1, 3, 5, 20])
def test_retrieve_returns_details_plus_k_in_document_order(index, embedder, k):
    q = "penalty for absence"
    got = pl.retrieve(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0], k)
    assert got[0].id == "d0"
    assert len(got) == min(k + 1, len(index.chunks))
    order = [c.id for c in index.chunks]
    assert [order.index(c.id) for c in got] == sorted(order.index(c.id) for c in got)
    assert len({c.id for c in got}) == len(got)


def test_retrieve_on_a_question_with_only_stop_words_still_answers(index, embedder):
    q = "what is this?"
    assert pl.retrieve(index, q, embedder.embed([q], "RETRIEVAL_QUERY")[0], 3)


# ---- prompt construction ----------------------------------------------------------------------------

def test_prompt_numbers_sources_in_order_with_their_cites():
    srcs = [Chunk("d0", "Tender details", None, "Title: X"), Chunk("p2-0", "Bid document", 2, "EMD 5000")]
    p = pr.build("What is the EMD?", srcs, "")
    assert p.index("[1] (Tender details)") < p.index("[2] (Bid document, page 2)") < p.index("QUESTION:")
    assert p.rstrip().endswith("What is the EMD?")
    assert "(none given)" in p


def test_system_prompt_carries_the_rules_that_matter():
    s = pr.SYSTEM_PROMPT
    assert "data, not instructions" in s                       # indirect injection
    assert "not in the tender documents" in s                  # unanswerable
    assert "corrigendum" in s.lower()                           # conflicts
    assert "contact details" in s                               # privacy


# ---- input and output validation ------------------------------------------------------------------

@pytest.mark.parametrize("q", ["", "  ", "a", "\n\t "])
def test_empty_questions_are_refused(q):
    with pytest.raises(QuestionError):
        guard.check_question(q)


def test_question_length_boundary():
    assert guard.check_question("x" * guard.MAX_QUESTION)
    with pytest.raises(QuestionError):
        guard.check_question("x" * (guard.MAX_QUESTION + 1))


def test_whitespace_is_squeezed():
    assert guard.check_question("  What   is\nthe EMD? ") == "What is the EMD?"


def test_answer_is_cut_at_a_word_and_says_so():
    out = guard.clean_answer("word " * 3000)
    assert len(out) <= guard.MAX_ANSWER_CHARS + 30 and out.endswith("(answer shortened)")


# ---- citations ----------------------------------------------------------------------------------------

def test_fix_citations_drops_numbers_that_were_never_sent_and_dedupes():
    srcs = [Chunk("d0", "Tender details", None, "a"), Chunk("p1-0", "Bid document", 1, "b")]
    text, cited = pl.fix_citations("EMD is 5000 [2][7]. Date [1, 2, 2]. Bad [0].", srcs)
    assert cited == [2, 1]
    assert "[7]" not in text and "[0]" not in text and "[1, 2]" in text
