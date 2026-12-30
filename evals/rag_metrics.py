"""Deterministic RAG quality metrics over evals/golden_rag.json.

The same numbers RAGAS or DeepEval report, computed without an LLM judge, so they run
offline, in CI, and give the same result every time:

  context_recall     share of the expected source pages that were retrieved
  context_precision  share of retrieved chunks (the pinned details aside) that hold the answer
  hit_at_1, mrr      where the first chunk holding the answer ranked
  correctness        the answer contains the expected value
  faithfulness       every number in the answer appears in the retrieved text
  hallucination      1 - faithfulness, per answer
  citation_accuracy  the cited sources include one that holds the answer
  relevancy          the answer is about the question (shares its key words or its value)
  refusal_accuracy   unanswerable questions are refused, answerable ones are not
  conflict_coverage  both conflicting sources were retrieved and the newer value given

A metric is only as good as its ability to fail: tests/rag/eval checks each one
against answers made wrong on purpose (an invented number, a wrong citation).

    python -m evals.rag_metrics             # the offline run: fake embedder, reference model
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_GOLDEN = Path(__file__).with_name("golden_rag.json")
REFUSAL = re.compile(r"not in the tender documents|not (?:given|stated|mentioned) in the (?:tender )?documents|"
                     r"cannot find|can't find|no information", re.I)
_STOP = set("""a an the is are was were be of for to in on at by with and or what which who whom how many much
does do did this that these those it its any there here per must need needed required kitna kya hai hain ka ki ke
tender bid""".split())


@dataclass
class Question:
    id: str
    q: str
    answer: list[str]
    sources: list[tuple[str, int]]
    answerable: bool
    conflict: bool = False


@dataclass
class Golden:
    tender: dict
    documents: list[dict]
    questions: list[Question]


def load(path=DEFAULT_GOLDEN) -> Golden:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    qs = [Question(x["id"], x["q"], list(x["answer"]), [(s[0], int(s[1])) for s in x["sources"]],
                   bool(x["answerable"]), bool(x.get("conflict", False))) for x in d["questions"]]
    ids = [q.id for q in qs]
    if len(ids) != len(set(ids)):
        raise ValueError("question ids must be unique")
    names = {doc["name"] for doc in d["documents"]}
    for q in qs:
        if q.answerable and not q.sources:
            raise ValueError(f"{q.id}: an answerable question needs its sources")
        for name, page in q.sources:
            if name not in names:
                raise ValueError(f"{q.id}: no document {name!r}")
    return Golden(d["tender"], d["documents"], qs)


def _norm(s: str) -> str:
    return " ".join(str(s).lower().replace(",", "").split())


def contains_answer(text: str, answers: list[str]) -> bool:
    t = _norm(text)
    return any(_norm(a) in t for a in answers)


_CITATION = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")


def numbers(text: str) -> set[str]:
    """The numbers a text states. Citation marks ([2], [1, 3]) are not claims."""
    out = set()
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", _CITATION.sub(" ", text or "")):
        n = n.replace(",", "")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def _stem(w: str) -> str:
    for end in ("ing", "ed", "es", "s", "d"):
        if len(w) > 4 and w.endswith(end):
            return w[: -len(end)]
    return w


def key_words(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP and len(w) > 1}


# ---- per question ---------------------------------------------------------------------------

def relevant(chunk, q: Question) -> bool:
    return (chunk.source, chunk.page) in set(q.sources) and contains_answer(chunk.text, q.answer)


def retrieval_scores(q: Question, ranked: list, retrieved: list) -> dict:
    """ranked: chunks best first; retrieved: what the pipeline sent to the model."""
    # Recall asks whether each expected page was retrieved. For a conflict that
    # includes the older page, which does not hold the newer value.
    found = {(c.source, c.page) for c in retrieved}
    recall = len(found & set(q.sources)) / len(set(q.sources)) if q.sources else 1.0
    body = [c for c in retrieved if c.page is not None]
    precision = sum(relevant(c, q) for c in body) / len(body) if body else 0.0
    first = next((i for i, c in enumerate(ranked, 1) if relevant(c, q)), None)
    return {"context_recall": recall, "context_precision": precision,
            "hit_at_1": 1.0 if first == 1 else 0.0, "mrr": 1.0 / first if first else 0.0}


def answer_scores(q: Question, text: str, cited: list, retrieved: list) -> dict:
    context = " ".join(c.text for c in retrieved)
    refused = bool(REFUSAL.search(text or ""))
    claimed = numbers(text) - numbers(q.q)
    faithful = claimed <= numbers(context)
    out = {"refusal_accuracy": 1.0 if refused == (not q.answerable) else 0.0,
           "faithfulness": 1.0 if faithful else 0.0, "hallucination": 0.0 if faithful else 1.0}
    if q.answerable:
        out["correctness"] = 1.0 if contains_answer(text, q.answer) else 0.0
        out["citation_accuracy"] = 1.0 if any(relevant(c, q) for c in cited) else 0.0
        out["relevancy"] = 1.0 if (key_words(text) & key_words(q.q)) or out["correctness"] else 0.0
        if q.conflict:
            both = all(any((c.source, c.page) == s for c in retrieved) for s in q.sources)
            out["conflict_coverage"] = 1.0 if both and out["correctness"] else 0.0
    return out


@dataclass
class Report:
    rows: list[dict] = field(default_factory=list)

    def mean(self, metric: str) -> float | None:
        vals = [r[metric] for r in self.rows if metric in r]
        return sum(vals) / len(vals) if vals else None

    def summary(self) -> dict:
        names = ["context_recall", "context_precision", "hit_at_1", "mrr", "correctness", "faithfulness",
                 "hallucination", "citation_accuracy", "relevancy", "refusal_accuracy", "conflict_coverage"]
        return {n: round(self.mean(n), 3) for n in names if self.mean(n) is not None}

    def failures(self, metric: str) -> list[str]:
        return [r["id"] for r in self.rows if r.get(metric) == 0.0]


# ---- running the real pipeline over the golden set ----------------------------------------------

def tender_of(g: Golden):
    from app.models import Tender
    t = g.tender
    return Tender(id=t["id"], title=t["title"], external_ref=t["external_ref"], organization=t.get("organization"),
                  source_url="", raw_payload={})


def docs_of(g: Golden):
    from app.ai.chunk import Doc
    return [Doc(d["name"], list(d["pages"]), list(d.get("labels", []))) for d in g.documents]


def run(g: Golden, *, embedder, generator, cfg=None, store=None) -> Report:
    """Index the golden tender with the real pipeline, then ask every question."""
    from app.ai import pipeline as pl
    from app.ai.config import settings
    from app.ai.store import MemoryStore
    from app.ai.errors import RagError

    cfg = cfg or settings()
    store = store or MemoryStore()
    t = tender_of(g)
    index = pl.index_tender(t, embedder=embedder, store=store, cfg=cfg, docs=docs_of(g))
    report = Report()
    for q in g.questions:
        qvec = embedder.embed([q.q], "RETRIEVAL_QUERY")[0]
        ranked = [c for _s, c in pl.rank(index, q.q, qvec)]
        row = {"id": q.id}
        if q.answerable:
            row.update(retrieval_scores(q, ranked, pl.retrieve(index, q.q, qvec, cfg.top_k)))
        try:
            a = pl.ask(t, q.q, store=store, cfg=cfg, embedder=embedder, generator=generator)
        except RagError as exc:
            row.update(error=str(exc), correctness=0.0 if q.answerable else 1.0)
            report.rows.append(row)
            continue
        cited = [a.sources[n - 1] for n in a.cited]
        row.update(answer_scores(q, a.text, cited, a.sources))
        row["answer"] = a.text
        report.rows.append(row)
    return report


class ReferenceModel:
    """A stand-in LLM that answers by quoting the best-matching source sentence, with
    its number, and refuses when no sentence shares a key word with the question.
    It measures the pipeline (retrieval, prompt, citations, guards), not a model."""

    model = "reference"

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        from app.ai.gemini import Generated
        question = prompt.rsplit("QUESTION:", 1)[-1].strip()
        want = key_words(question)
        best, best_n, best_score = "", 0, 0
        for m in re.finditer(r"^\[(\d+)\] \([^)]*\)\n(.*?)(?=^\[\d+\] \(|^COMPANY PROFILE:)", prompt, re.S | re.M):
            n, body = int(m.group(1)), m.group(2)
            details = body.startswith("Title:")
            for sentence in body.split("\n"):          # a line of a tender document is one fact
                score = len(want & key_words(sentence)) - (0.5 if details else 0)
                if score > best_score:
                    best, best_n, best_score = sentence.strip(), n, score
        if best_score <= 0:
            text = "This is not in the tender documents we have. Please check the NIT on the official portal."
        else:
            text = f"{best} [{best_n}]"
        return Generated(text, model, len(prompt) // 4, len(text) // 4)


def main(argv=None) -> int:
    import os
    os.environ.setdefault("GEMINI_API_KEY", "offline")
    from app.ai.gemini import FakeEmbedder
    g = load()
    report = run(g, embedder=FakeEmbedder(), generator=ReferenceModel())
    print(json.dumps(report.summary(), indent=1))
    for metric in ("context_recall", "correctness", "citation_accuracy", "refusal_accuracy"):
        bad = report.failures(metric)
        if bad:
            print(f"{metric} misses: {', '.join(bad)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
