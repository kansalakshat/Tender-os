"""Load a tender's text and cut it into chunks.

A chunk is about `words` words, starts `words - overlap` words after the last one
(so a fact on a boundary is whole in one of them), and never crosses a page, so each
one can say where it came from: "Tender details" or "Bid document, page 4".
Breaks prefer the end of a sentence near the limit, so a chunk rarely stops mid-line.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from ..compliance import scrub_personal

DETAILS = "Tender details"
DOCUMENT = "Bid document"

# Public facts the tender page shows; read off raw_payload by the connectors and
# enrich (app/enrich.py). Never contacts: those are scrubbed on the way in, and
# scrubbed again here.
_FACTS = (
    ("tender_id", "Tender ID"), ("reference_no", "Reference no."), ("tender_type", "Tender type"),
    ("tender_category", "Tender category"), ("form_of_contract", "Form of contract"),
    ("covers", "No. of covers"), ("emd_amount", "EMD"), ("emd_required", "EMD required"),
    ("tender_fee", "Tender fee"), ("contract_period", "Contract period"), ("quantity", "Quantity"),
    ("office", "Office"), ("ministry", "Ministry / State"), ("bid_type", "Bid type"),
    ("offer_validity", "Bid validity"), ("bid_validity_days", "Bid validity (days)"),
    ("bid_submission_end", "Bid submission end"), ("bid_opening", "Bid opening"),
    ("prebid", "Pre-bid meeting"), ("mse_relaxation", "MSE relaxation"),
    ("startup_relaxation", "Startup relaxation"), ("min_turnover", "Minimum turnover"),
    ("min_experience_years", "Minimum experience (years)"), ("similar_work", "Similar work"),
    ("must_have", "Must have"), ("preferred", "Preferred"), ("payment_terms", "Payment terms"),
    ("budget_range", "Budget range"), ("required_documents", "Documents required"),
    ("scope", "Scope"), ("work", "Work"), ("pincode", "Pincode"),
)


@dataclass(frozen=True)
class Chunk:
    id: str          # stable within one index: "d0", "p4-1"
    source: str      # DETAILS or DOCUMENT
    page: int | None  # 1-based page of the bid document; None for the details
    text: str

    @property
    def cite(self) -> str:
        return f"{self.source}, page {self.page}" if self.page else self.source


def _clean(text: str) -> str:
    text = text.replace("\x00", " ").replace("\r", "\n")
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return scrub_personal(text.strip())


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, (list, tuple)):
        return "; ".join(_fmt(x) for x in v if x not in (None, ""))
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def details_text(tender) -> str:
    """The tender's public facts as plain lines, the same ones its page shows."""
    raw = tender.raw_payload if isinstance(tender.raw_payload, dict) else {}
    lines = [f"Title: {tender.title}"] if tender.title else []
    for label, value in (("Buyer", tender.organization), ("Department", getattr(tender, "department", None)),
                         ("Category", tender.category), ("Reference", tender.external_ref),
                         ("Estimated value (Rs)", tender.estimated_value),
                         ("Published", tender.published_date), ("Last date", tender.deadline),
                         ("Status", tender.status)):
        if value not in (None, ""):
            lines.append(f"{label}: {_fmt(value)}")
    for key, label in _FACTS:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            lines.append(f"{label}: {_fmt(value)}")
    return _clean("\n".join(lines))


_SENTENCE_END = re.compile(r"[.;:!?)]$")


def split(text: str, *, words: int, overlap: int) -> list[str]:
    """Overlapping pieces of about `words` words. A piece ends at a sentence end
    within the last fifth of the limit when there is one."""
    tokens = text.split()
    if not tokens:
        return []
    out, start, step_min = [], 0, max(1, words - overlap)
    while start < len(tokens):
        end = min(len(tokens), start + words)
        if end < len(tokens):
            floor = start + max(step_min, words * 4 // 5)
            for i in range(end, floor, -1):
                if _SENTENCE_END.search(tokens[i - 1]):
                    end = i
                    break
        out.append(" ".join(tokens[start:end]))
        if end >= len(tokens):
            break
        start = max(start + 1, end - overlap)
    return out


_DEVANAGARI_WORD = re.compile(r"[^\s/]*[\u0900-\u097F][^\s/]*")
_LATIN = re.compile(r"[A-Za-z]")


def drop_garbled_hindi(page: str) -> str:
    """GeM's bid PDFs print every label in Hindi and English together, and the PDF
    reader breaks the Hindi glyphs ("ईएमड ववरण/EMD Detail"). On a page that is mostly
    English, the Hindi words are only a garbled copy of the English beside them: they
    go (as in bidpdf._clean), which also saves tokens. A page that is mostly Hindi, as
    some state tenders are, is kept whole: there the Hindi is the text."""
    hindi = len(_DEVANAGARI_WORD.findall(page))
    latin = sum(1 for w in page.split() if _LATIN.search(w))
    if hindi == 0 or latin < hindi:
        return page
    text = _DEVANAGARI_WORD.sub(" ", page)
    text = re.sub(r"(?:(?<=\s)|^)/(?=\S)", "", text)      # "/EMD Detail" left by the Hindi half
    return re.sub(r"[ \t]+", " ", text)


def chunk_tender(details: str, pages: list[str], *, words: int, overlap: int) -> list[Chunk]:
    """The details (always one chunk first, never split: they are short and every
    answer needs them) and then each page of the bid document."""
    out = [Chunk("d0", DETAILS, None, details)] if details else []
    for n, page in enumerate(pages, 1):
        for i, piece in enumerate(split(_clean(drop_garbled_hindi(page)), words=words,
                                        overlap=overlap)):
            if len(piece.split()) >= 5:          # page numbers, stray headers
                out.append(Chunk(f"p{n}-{i}", DOCUMENT, n, piece))
    return out


def source_hash(details: str, pdf: bytes | None, fingerprint: str) -> str:
    h = hashlib.sha256()
    for part in (fingerprint.encode(), details.encode(), pdf or b""):
        h.update(hashlib.sha256(part).digest())
    return h.hexdigest()
