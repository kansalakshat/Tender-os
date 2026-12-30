"""RAG quality on the golden set (evals/golden_rag.json), offline and deterministic: the
real pipeline (chunking, hybrid retrieval, prompt, citations, guards) with a hash
embedder and an extractive reference model. Each metric is also shown to FAIL on an
answer made wrong on purpose, so a passing score means something.

RAGAS / DeepEval need an LLM judge and network; they run only in tests/rag/live."""
import pytest

from app.ai import gemini as gm
from app.ai.chunk import Chunk
from evals import rag_metrics as rm

pytestmark = pytest.mark.eval

# The bar for the offline run. Raise it when the pipeline gets better, never lower it to pass.
THRESHOLDS = {
    "context_recall": 0.95, "hit_at_1": 0.90, "mrr": 0.90, "correctness": 0.90,
    "faithfulness": 1.0, "citation_accuracy": 0.90, "relevancy": 0.90, "refusal_accuracy": 0.95,
}


@pytest.fixture(scope="module")
def report():
    from dataclasses import replace
    from app.ai.config import settings
    cfg = replace(settings(), api_key="offline")
    return rm.run(rm.load(), embedder=gm.FakeEmbedder(), generator=rm.ReferenceModel(), cfg=cfg)


# ---- the golden set itself ----------------------------------------------------------------------------

def test_golden_set_is_well_formed(golden):
    ids = [q.id for q in golden.questions]
    assert len(ids) == len(set(ids)) >= 20
    names = {d["name"] for d in golden.documents}
    unanswerable = [q for q in golden.questions if not q.answerable]
    assert len(unanswerable) >= 3
    for q in golden.questions:
        if q.answerable:
            assert q.answer and q.sources, q.id
            for source, page in q.sources:
                assert source in names, (q.id, source)
        else:
            assert not q.answer and not q.sources, q.id


def test_every_expected_answer_is_really_in_its_document(golden, golden_docs):
    by = {d.name: d for d in golden_docs}
    for q in golden.questions:
        if not q.answerable:
            continue
        pages = [by[s].pages[p - 1] for s, p in q.sources]
        assert any(rm.contains_answer(p, q.answer) for p in pages), q.id


def test_unanswerable_answers_are_nowhere_in_the_documents(golden, golden_docs):
    text = " ".join(p for d in golden_docs for p in d.pages).lower()
    for word in ("tender fee", "insurance", "pune", "winner", "won"):
        assert word not in text, word


def test_the_run_is_deterministic(report):
    from dataclasses import replace
    from app.ai.config import settings
    again = rm.run(rm.load(), embedder=gm.FakeEmbedder(), generator=rm.ReferenceModel(),
                   cfg=replace(settings(), api_key="offline"))
    assert again.summary() == report.summary()


# ---- the scores ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("metric,bar", sorted(THRESHOLDS.items()))
def test_offline_quality_meets_the_bar(report, metric, bar):
    got = report.mean(metric)
    assert got is not None and got >= bar, f"{metric} {got:.3f} < {bar} (misses: {report.failures(metric)})"


def test_no_hallucinated_numbers(report):
    assert report.mean("hallucination") == 0.0


def test_hindi_question_is_answered(report):
    [row] = [r for r in report.rows if r["id"] == "emd-hi"]
    assert row["correctness"] == 1.0


def test_conflict_retrieval_brings_both_versions(report, golden):
    conflicts = [q.id for q in golden.questions if q.conflict]
    assert conflicts
    for row in report.rows:
        if row["id"] in conflicts:
            assert row["context_recall"] == 1.0


@pytest.mark.xfail(strict=True, reason="GAP: no retrieval-score threshold; an off-topic question still gets "
                                       "the 'best' chunk, and only the model can refuse (see 'winner')")
def test_every_unanswerable_question_is_refused_offline(report):
    assert not [r["id"] for r in report.rows if r["id"] in ("winner", "fee", "pune", "insurance")
                and r["refusal_accuracy"] == 0.0]


# ---- the metrics can fail (no false positives) ------------------------------------------------------------

Q = rm.Question("emd", "What is the EMD amount?", ["50,000"], [("Bid document", 2)], True)
GOOD = Chunk("p2-0", "Bid document", 2, "EMD Amount 50000")
OTHER = Chunk("p3-0", "Bid document", 3, "ePBG Percentage 3.00")


def test_an_invented_number_is_caught_as_hallucination():
    s = rm.answer_scores(Q, "The EMD is Rs 75,000 [1].", [GOOD], [GOOD, OTHER])
    assert s["faithfulness"] == 0.0 and s["hallucination"] == 1.0 and s["correctness"] == 0.0


def test_a_wrong_citation_is_caught():
    s = rm.answer_scores(Q, "The EMD is Rs 50,000 [2].", [OTHER], [GOOD, OTHER])
    assert s["correctness"] == 1.0 and s["citation_accuracy"] == 0.0


def test_answering_an_unanswerable_question_is_caught():
    unans = rm.Question("fee", "What is the tender fee?", [], [], False)
    assert rm.answer_scores(unans, "The fee is Rs 500 [1].", [GOOD], [GOOD])["refusal_accuracy"] == 0.0
    assert rm.answer_scores(Q, "This is not in the tender documents we have.", [], [GOOD])["refusal_accuracy"] == 0.0


def test_missing_context_lowers_recall_and_hit():
    s = rm.retrieval_scores(Q, [OTHER, GOOD], [OTHER])
    assert s["context_recall"] == 0.0 and s["hit_at_1"] == 0.0 and s["mrr"] == 0.5


def test_a_correct_cited_answer_scores_full_marks():
    s = rm.answer_scores(Q, "The EMD is Rs 50,000 [1].", [GOOD], [GOOD, OTHER])
    assert all(v == 1.0 for k, v in s.items() if k != "hallucination") and s["hallucination"] == 0.0


def test_citation_marks_are_not_counted_as_claimed_numbers():
    assert rm.numbers("Rs 50,000 [2] and [1, 3]") == {"50000"}


# ---- RAGAS / DeepEval, when installed -------------------------------------------------------------------------

def test_ragas_is_used_when_available():
    pytest.importorskip("ragas", reason="ragas is not a project dependency (needs the lead's OK); "
                                        "offline metrics above are the deterministic equivalent")


def test_deepeval_is_used_when_available():
    pytest.importorskip("deepeval", reason="deepeval is not a project dependency (needs the lead's OK)")
