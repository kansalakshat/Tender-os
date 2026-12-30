"""index_tender, get_index and ask: the RAG pipeline end to end.

Retrieval is hybrid: the cosine of the question's embedding with each chunk's, plus
a word-overlap score, because the words people ask about in tenders (EMD, turnover,
PSARA, a reference number) must match exactly and embeddings blur them. The details
chunk is always sent: it is short and holds the facts most answers need.

The router sends short, plain questions to the fast model and eligibility checks,
comparisons and long questions to the smart one.

Every call logs one JSON line ("ai" logger): tender, model, prompt version, chunks
used, tokens and milliseconds; never the question's text, which may hold a company's
own details. That is the start of observability; a table and an admin page follow.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .chunk import DOCUMENT, Chunk, Doc, chunk_documents, details_text, source_hash
from .documents import gather
from .config import Settings, cost_usd, settings as current_settings
from .errors import RagError
from .guard import MAX_QUESTION, check_question, clean_answer  # noqa: F401 -- re-exported
from .numbers import numbers
from .privacy import clean_question
from .gemini import FakeEmbedder, FakeGenerator, GeminiEmbedder, GeminiError, GeminiGenerator
from .pdf import read_pages
from .prompt import PROMPT_VERSION, SYSTEM_PROMPT, build
from .store import Index, default_store

log = logging.getLogger("ai")

_BUSY = re.compile(r"HTTP (?:429|500|502|503|504)\b|did not answer")
_SMART = re.compile(r"eligib|qualif|compar|criteria|turnover|experience|can (we|i) (bid|apply)|"
                    r"should (we|i)|risk|penalt|scope|summar|explain|why|patra|yogya", re.I)
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set("the a an of to in on for and or is are what which who when how does do this that "
            "it be by with as at from tender please kya hai ka ki ke me".split())


_CITE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
_RETRY_PAUSE = 0.5          # seconds before the one retry of a busy embedding call


def _embed(embedder, texts: list[str], task: str) -> list[list[float]]:
    """embedder.embed, tried once more after a short pause when Gemini is busy (429,
    5xx, a timeout). Embeddings have no second model to fall back to, and one busy
    moment should not cost the user their question. Other errors are not retried."""
    try:
        return embedder.embed(texts, task)
    except GeminiError as exc:
        if not _BUSY.search(str(exc)):
            raise
        log.warning("ai embed busy (%s), trying once more", exc)
        time.sleep(_RETRY_PAUSE)
        return embedder.embed(texts, task)


def fix_citations(text: str, sources: list[Chunk]) -> tuple[str, list[int]]:
    """Keeps only the source numbers that were sent ([7] of 6 sources goes), and
    returns the ones cited, in order. Page numbers come from the code, never the model."""
    cited: list[int] = []

    def keep(m):
        nums = [int(n) for n in re.findall(r"\d+", m.group(1)) if 1 <= int(n) <= len(sources)]
        for n in nums:
            if n not in cited:
                cited.append(n)
        return "[" + ", ".join(str(n) for n in dict.fromkeys(nums)) + "]" if nums else ""
    text = _CITE.sub(keep, text)
    return re.sub(r"[ \t]+([.,;:])", r"\1", text).strip(), cited


# An answer whose figures could not be found in its sources (BUG-001, 30 Dec 2026).
UNSUPPORTED = ("I could not confirm this from the tender documents we have. "
               "Please check the NIT on the official portal.")
_SENTENCE = re.compile(r"(?<=[.!?\u0964])\s+")
_PAGE_REF = re.compile(r"\b(?:pages?|p\.)\s*\d+(?:\s*(?:-|to|,|and)\s*\d+)*", re.I)


def _cites(text: str) -> list[int]:
    return [int(n) for m in _CITE.finditer(text) for n in re.findall(r"\d+", m.group(1))]


def ground(text: str, sources: list[Chunk], allowed: str = "") -> tuple[str, int]:
    """(text, removed). Each claim (a sentence, or a line of a list) that states a
    figure keeps it only when every figure is in a source it cites, or in `allowed`
    (the question, the company profile). A sentence with no citation of its own is
    checked against the next citation on its line ("A penalty of Rs 500 ... The cap
    is 10% [4]."); a figure with no citation at all is unsupported. Page numbers
    ("page 4") are references, not figures. Claims without figures stay as they are."""
    ok_anyway = numbers(allowed)
    lines_out, removed = [], 0
    for line in (text or "").split("\n"):
        parts = [x for x in _SENTENCE.split(line) if x.strip()]
        kept = []
        for i, claim in enumerate(parts):
            cited = _cites(claim) or next((c for c in (_cites(x) for x in parts[i + 1:]) if c), [])
            said = numbers(_PAGE_REF.sub(" ", _CITE.sub(" ", claim))) - ok_anyway
            if said:
                backed = set()
                for n in cited:
                    if 1 <= n <= len(sources):
                        backed |= numbers(sources[n - 1].text)
                if not said <= backed:
                    removed += 1
                    continue
            kept.append(claim)
        if kept or not line.strip():
            lines_out.append(" ".join(kept))
    return "\n".join(lines_out).strip(), removed


@dataclass
class Answer:
    text: str
    model: str
    sources: list[Chunk]
    prompt_version: str = PROMPT_VERSION
    tokens_in: int = 0
    tokens_out: int = 0
    timings: dict = field(default_factory=dict)
    cited: list[int] = field(default_factory=list)     # numbers into `sources`, 1-based
    fallback_from: str = ""
    cached: bool = False
    pdf_status: str = ""                                 # of the index it came from
    request_id: str = ""
    scores: list = field(default_factory=list)          # retrieval score of each source, in order
    unsupported: int = 0                                 # claims removed: a figure not in their sources

    @property
    def references(self) -> list[str]:
        """"[2] Bid document, page 3" for each source the answer cites."""
        return [f"[{n}] {self.sources[n - 1].cite}" for n in self.cited]


def _clients(cfg: Settings, fake: bool):
    if fake:
        return FakeEmbedder(), FakeGenerator()
    if not cfg.enabled:
        raise RagError("The AI assistant is not switched on yet.")
    return (GeminiEmbedder(cfg.api_key, cfg.embed_model, cfg.embed_dim),
            GeminiGenerator(cfg.api_key, thinking=cfg.thinking, timeout=cfg.timeout))


# ---- indexing -------------------------------------------------------------------------

def load_documents(tender, cfg: Settings, pdf: bytes | None = None, fetch_pdf: bool = True, docs=None):
    """(docs, pdf_status, files) for a tender. `pdf` is the bid document's bytes when
    the caller already holds them (the CLI, enrich); else every document the tender
    points to is fetched (app/ai/documents.py). pdf_status: ok (text read), empty
    (only scanned pages), failed (nothing could be fetched; retried later), none
    (nothing to fetch). `docs` (already read) skips fetching and reading."""
    if docs is not None:
        return list(docs), ("ok" if any(p.strip() for d in docs for p in d.pages) else "empty"), []
    if pdf is not None:
        pages = read_pages(pdf, cfg.max_pages)
        docs = [Doc(DOCUMENT, pages)] if pages else []
        return docs, ("ok" if any(p.strip() for p in pages) else "empty"), []
    if not fetch_pdf:
        return [], "none", []
    got = gather(tender)
    if got.docs:
        status = "ok" if any(p.strip() for d in got.docs for p in d.pages) else "empty"
    elif any(f.get("status") == "failed" for f in got.status):
        status = "failed"
    else:
        status = "none"
    return got.docs, status, got.status


def index_tender(tender, *, embedder, store=None, cfg: Settings | None = None,
                 pdf: bytes | None = None, fetch_pdf: bool = True, docs=None) -> Index:
    """Builds and saves a tender's index from all of its documents. Only cleaned
    text is kept (app/ai/privacy.py); the files themselves are not stored."""
    cfg = cfg or current_settings()
    store = store if store is not None else default_store()
    docs, status, files = load_documents(tender, cfg, pdf, fetch_pdf, docs)
    details = details_text(tender)
    chunks = chunk_documents(details, docs, words=cfg.chunk_words, overlap=cfg.chunk_overlap)
    if not chunks:
        raise RagError("This tender has no text to answer from yet.")
    try:
        vectors = _embed(embedder, [c.text for c in chunks], "RETRIEVAL_DOCUMENT")
    except GeminiError as exc:
        log.warning("ai index %s: %s", tender.id, exc)
        raise RagError("The AI assistant is busy. Please try again in a minute.") from None
    index = Index(tender.id, source_hash(details, docs, cfg.fingerprint), cfg.fingerprint,
                  getattr(embedder, "model", ""), chunks, vectors,
                  time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), status, files)
    try:
        store.save(index)
    except Exception as exc:                     # noqa: BLE001 -- R2Error, OSError: answer anyway
        log.warning("ai index %s not saved: %s", tender.id, exc)
    return index


def _stamp(tender) -> str:
    """What makes a stored index stale without downloading anything: the tender row
    changed (a corrigendum, enrich) since the index was built."""
    t = getattr(tender, "last_updated_at", None)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def _due_for_retry(index: Index, cfg: Settings) -> bool:
    """A bid PDF that failed to download (GeM busy, the portal down) is tried again,
    but only every few hours, not on every question."""
    if index.pdf_status != "failed":
        return False
    try:
        built = datetime.strptime(index.built_at, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return True
    return datetime.now(timezone.utc).replace(tzinfo=None) - built >= timedelta(hours=cfg.retry_hours)


def get_index(tender, *, embedder, store=None, cfg: Settings | None = None,
              before_build=None) -> Index:
    """The stored index, or a new one when there is none, the settings changed, the
    tender was updated after it was built, or its PDF failed and is due a retry.
    `before_build` is called just before building, which costs embeddings."""
    cfg = cfg or current_settings()
    store = store if store is not None else default_store()
    try:
        index = store.load(tender.id)
    except Exception as exc:                     # noqa: BLE001 -- a broken file is rebuilt
        log.warning("ai index %s unreadable: %s", tender.id, exc)
        index = None
    if (index is not None and index.fingerprint == cfg.fingerprint
            and index.model == getattr(embedder, "model", "")
            and index.built_at >= _stamp(tender)
            and not _due_for_retry(index, cfg)):
        return index
    if before_build is not None:
        before_build()
    return index_tender(tender, embedder=embedder, store=store, cfg=cfg)


# ---- retrieval -----------------------------------------------------------------------

def _words(text: str) -> list[str]:
    return [w for w in _TOKEN.findall(text.lower()) if w not in _STOP]


def rank(index: Index, question: str, qvec: list[float]) -> list[tuple[float, Chunk]]:
    """Every chunk with its score, best first: 0.7 x cosine + 0.3 x keyword (idf, scaled
    to the best keyword match). Scores are for comparing chunks of one question."""
    q = Counter(_words(question))
    docs = [Counter(_words(c.text)) for c in index.chunks]
    n = len(docs)
    idf = {w: math.log(1 + n / (1 + sum(1 for d in docs if w in d))) for w in q}
    scored = []
    for i, (c, v, d) in enumerate(zip(index.chunks, index.vectors, docs)):
        cos = sum(a * b for a, b in zip(qvec, v))
        kw = sum(idf[w] * min(d[w], 3) for w in q) / (1 + math.log(1 + sum(d.values())))
        scored.append((cos, kw, i, c))
    top_kw = max((s[1] for s in scored), default=0) or 1.0
    ranked = sorted(scored, key=lambda s: (-(0.7 * s[0] + 0.3 * s[1] / top_kw), s[2]))
    return [(0.7 * cos + 0.3 * kw / top_kw, c) for cos, kw, _i, c in ranked]


def retrieve(index: Index, question: str, qvec: list[float], k: int) -> list[Chunk]:
    """The tender details (always) and the k best chunks, in document order."""
    return pick(index, rank(index, question, qvec), k)


def pick(index: Index, ranked: list[tuple[float, Chunk]], k: int) -> list[Chunk]:
    """retrieve's choice from chunks already ranked."""
    pinned = [c for c in index.chunks if c.page is None][:1]      # the details, always
    out = list(pinned)
    for _score, c in ranked:
        if len(out) >= k + len(pinned):
            break
        if c not in out:
            out.append(c)
    # Document order reads better than score order, and keeps pages together.
    order = {c.id: i for i, c in enumerate(index.chunks)}
    return sorted(out, key=lambda c: order[c.id])


def route(question: str, cfg: Settings) -> str:
    if len(question) > 300 or _SMART.search(question):
        return cfg.smart_model
    return cfg.fast_model


# ---- answering ---------------------------------------------------------------------------

def ask(tender, question: str, *, profile: str = "", store=None, cfg: Settings | None = None,
        embedder=None, generator=None, fake: bool = False, cache=None, on_spend=None,
        request_id: str = "") -> Answer:
    """Answers `question` about `tender` from its own documents. The caller decides
    who may ask about which tender (RBAC) before calling this.

    `cache` (an AnswerCache) answers a repeated question for free. `on_spend` is
    called once, just before the first thing that costs money (building the index,
    embedding the question); the daily limits raise RagError from it, so a cached
    answer never uses up anyone's quota."""
    cfg = cfg or current_settings()
    request_id = request_id or uuid.uuid4().hex[:16]
    q = check_question(question)                  # also takes personal data out (BUG-003)
    profile = clean_question(profile) if profile else profile
    if embedder is None or generator is None:
        e, g = _clients(cfg, fake)
        embedder, generator = embedder or e, generator or g
    spent = []

    def spend():
        if not spent:
            spent.append(1)
            if on_spend is not None:
                on_spend()

    t0 = time.monotonic()
    index = get_index(tender, embedder=embedder, store=store, cfg=cfg, before_build=spend)
    t1 = time.monotonic()
    version = f"{PROMPT_VERSION}|{cfg.fast_model}|{cfg.smart_model}|{cfg.top_k}"
    use_cache = cache is not None and not profile
    if use_cache:
        hit = cache.get(tender.id, index.source_hash, q, version)
        if hit is not None:
            answer = Answer(hit["text"], hit["model"], hit["sources"], hit.get("prompt_version", ""),
                            cited=hit["cited"], fallback_from=hit.get("fallback_from", ""),
                            cached=True, pdf_status=index.pdf_status,
                            timings={"index_ms": round((t1 - t0) * 1000)}, request_id=request_id)
            _log(tender, answer, q)
            return answer
    spend()
    try:
        qvec = _embed(embedder, [q], "RETRIEVAL_QUERY")[0]
        ranked = rank(index, q, qvec)
        sources = pick(index, ranked, cfg.top_k)
        score_of = {c.id: sc for sc, c in ranked}
        t2 = time.monotonic()
        model = route(q, cfg)
        prompt = build(q, sources, profile)
        fallback_from = ""
        try:
            got = generator.generate(model, SYSTEM_PROMPT, prompt, cfg.max_answer_tokens)
        except GeminiError as exc:
            # The router's fallback: when the smart model is overloaded, slow or
            # down (Gemini 503 "high demand", 429, 5xx, a timeout), the fast one
            # answers instead.
            if model == cfg.fast_model or not _BUSY.search(str(exc)):
                raise
            log.warning("ai ask %s: %s busy, falling back to %s", tender.id, model, cfg.fast_model)
            fallback_from = model
            got = generator.generate(cfg.fast_model, SYSTEM_PROMPT, prompt, cfg.max_answer_tokens)
    except GeminiError as exc:
        log.warning("ai ask %s: %s", tender.id, exc)
        raise RagError("The AI assistant is busy. Please try again in a minute.") from None
    t3 = time.monotonic()
    text, removed = ground(got.text, sources, allowed=f"{q}\n{profile}")
    if removed and not re.search(r"[A-Za-z\u0900-\u097F]{3}", _CITE.sub("", text)):
        text = UNSUPPORTED                    # nothing true is left to say
    elif removed and not _CITE.search(text) and _CITE.search(got.text):
        text = UNSUPPORTED                    # what is left cites nothing: it was the claims that went
    text, cited = fix_citations(text, sources)
    answer = Answer(clean_answer(text), got.model, sources, PROMPT_VERSION, got.tokens_in,
                    got.tokens_out,
                    {"index_ms": round((t1 - t0) * 1000), "retrieve_ms": round((t2 - t1) * 1000),
                     "generate_ms": round((t3 - t2) * 1000)}, cited, fallback_from,
                    pdf_status=index.pdf_status, request_id=request_id,
                    scores=[round(score_of[c.id], 3) for c in sources], unsupported=removed)
    if removed:
        log.warning("ai ask %s: %d claim(s) with a figure not in their sources removed", tender.id, removed)
    if use_cache and answer.text and not removed:      # an answer that had to be cut is asked again next time
        cache.put(tender.id, index.source_hash, q, answer, version)
    _log(tender, answer, q)
    return answer


def _log(tender, answer: Answer, q: str) -> None:
    # cost_usd is the answering model call only (embeddings are not counted); 0 when
    # the answer came from the cache, null when the model's price is not known.
    cost = 0.0 if answer.cached else cost_usd(answer.model, answer.tokens_in, answer.tokens_out)
    log.info("%s", json.dumps({
        "event": "ai.ask", "request_id": answer.request_id, "tender_id": tender.id, "model": answer.model,
        "prompt": answer.prompt_version, "chunks": [c.id for c in answer.sources],
        "cited": answer.cited, "fallback_from": answer.fallback_from, "cached": answer.cached,
        "scores": answer.scores, "unsupported": answer.unsupported, "pdf": answer.pdf_status,
        "tokens_in": answer.tokens_in,
        "tokens_out": answer.tokens_out, "cost_usd": cost,
        "question_chars": len(q), **answer.timings}))
