"""Load a tender's text and cut it into chunks.

A chunk is about `words` words, starts `words - overlap` words after the last one
(so a fact on a boundary is whole in one of them), and never crosses a page, so each
one can say where it came from: "Tender details" or "Bid document, page 4".
Breaks prefer the end of a sentence near the limit, so a chunk rarely stops mid-line.

Version 2 (CHUNKER_VERSION) also follows the document's own sections: a chunk never
mixes two of them, and starts "Section: <heading>." (carried over to the next page
while the section goes on), so a question about penalties finds the penalty clause
and the model knows what it is reading. GeM's standard text, printed the same in
every bid (the MSE/Startup policy paragraphs, the ATC disclaimer and all after it),
is left out: it is about half of a bid PDF, and none of it is about this tender.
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


CHUNKER_VERSION = 2

# ---- headings ----------------------------------------------------------------------------

_SECTION_WORD = re.compile(r"^(SECTION|CHAPTER|PART|ANNEXURE|APPENDIX|SCHEDULE|FORM)\b", re.I)
_NUMBERED = re.compile(r"^(?:\d{1,2}\.|\d{1,2}(?:\.\d{1,2}){1,3}\.?)\s+(?=[A-Z])")
_KEYWORDS = re.compile(
    r"scope of (?:work|services?|supply)|technical specifications?|specifications?$|eligibility|"
    r"qualifying criteria|pre-?qualification|penalt(?:y|ies)|liquidated damages|payment terms?|"
    r"terms (?:and|&) conditions|evaluation|earnest money|performance (?:security|guarantee)|"
    r"bid details|emd detail|epbg detail|consignees|special conditions|general conditions|"
    r"instructions to (?:bidders|tenderers)|schedule of (?:quantities|rates|requirements)|"
    r"bill of quantities|key dates|important dates|critical dates|tender fee|security deposit",
    re.I)


def _heading(line: str) -> str | None:
    """The heading this line is, or None. Short, not a sentence, and either a
    numbered/section title, a line in capitals, or a short line naming a usual
    section of a tender."""
    s = line.strip().lstrip("/").strip()
    words = s.split()
    if (not 1 <= len(words) <= 12 or len(s) > 90 or s[-1] in ".,;" or not s[0].isalnum()
            or not re.search(r"[A-Za-z]{2}", s) or re.search(r"\d{5,}", s)):
        return None
    if _SECTION_WORD.match(s):
        return s
    if _NUMBERED.match(s) and len(words) <= 9:
        return s
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 4 and sum(c.isupper() for c in letters) / len(letters) >= 0.85:
        return s
    if len(words) <= 6 and _KEYWORDS.search(s):
        return s
    return None


def headings(text: str) -> list[str]:
    return [h for h in (_heading(line) for line in text.split("\n")) if h]


def _label(heading: str) -> str:
    return _NUMBERED.sub("", heading).strip() or heading


# ---- GeM's standard text ---------------------------------------------------------------------

_GEM_BID = re.compile(r"GEM/\d{4}/[BR]/\d+")
_DISCLAIMER = re.compile(r"^\s*/?\s*Disclaimer\s*$", re.I)
_PARA_START = re.compile(r"^\s*\d{1,2}\.\s")
_GEM_POLICY = re.compile(
    r"If the bidder is a (?:Micro or Small Enterprise|DPIIT registered Startup)"
    r"|The minimum average annual financial turnover of the bidder during the last three"
    r"|Years of Past Experience required: The bidder must have experience"
    r"|Purchase preference to Micro and Small Enterprises"
    r"|Estimated Bid Value indicated above is being declared solely", re.I)


# Rule #7 in GeM's tables: the consignee row is "<no> <officer's name> <PIN>,<address>",
# on one line or two; the EMD beneficiary block names the officer too. The name goes,
# the number and address stay. Only for GeM, whose layout this is.
_CONSIGNEE_ONE = re.compile(r"^(\s*\d{1,3}\s+)[A-Za-z][A-Za-z .'()-]{1,60}?\s+(\d{6},)")
_CONSIGNEE_NAME = re.compile(r"^\s*(\d{1,3})\s+[A-Za-z][A-Za-z .'()-]{1,60}\s*$")
_PIN_START = re.compile(r"^\s*\d{6},")
_NAME_LINE = re.compile(r"\s*[A-Za-z][A-Za-z .'()-]{0,60}\s*")
_BENEFICIARY = re.compile(r"^\s*/?\s*Beneficiary\s*:")
_BENEFICIARY_END = re.compile(r"Bid splitting|MII Compliance|^\s*/")


def _drop_names(lines: list[str]) -> list[str]:
    out, skipping = [], False
    for i, line in enumerate(lines):
        if _BENEFICIARY.match(line):
            skipping = True
            continue
        if skipping:
            if not _BENEFICIARY_END.search(line):
                continue
            skipping = False
        nxt = next((x for x in lines[i + 1:] if x.strip()), "")
        if _CONSIGNEE_NAME.match(line) and _PIN_START.match(nxt):
            line = _CONSIGNEE_NAME.sub(r"\1", line)
        out.append(_CONSIGNEE_ONE.sub(r"\1\2", line))
    # The row split over lines: "1", then the name on one or two lines, then the PIN.
    for j, line in enumerate(out):
        if not _PIN_START.match(line):
            continue
        names, k = [], j - 1
        while k >= 0 and len(names) <= 3:
            if not out[k].strip():
                k -= 1
                continue
            if re.fullmatch(r"\s*\d{1,3}\s*", out[k]):
                for n in names:
                    out[n] = ""
                break
            if not _NAME_LINE.fullmatch(out[k]) or len(out[k].split()) > 4:
                break
            names.append(k)
            k -= 1
    return out


# GeM's category-search dump ("GeMARPTS ... Searched Strings used ...") is not about the bid.
_GEM_SEARCH = re.compile(r"GeMARPTS|Searched Strings|Searched Result|Relevant Categories selected", re.I)


def is_gem(pages: list[str]) -> bool:
    head = "\n".join(pages[:2])
    return bool(_GEM_BID.search(head)) and "Bid Number" in head


def strip_gem(pages: list[str]) -> list[str]:
    """GeM's bid PDF without the text GeM prints in every bid. Numbered policy
    paragraphs go up to the next numbered paragraph or heading (on the next page if
    they run on); the ATC disclaimer goes with everything after it."""
    out, dropping, ended = [], False, False
    for page in pages:
        if ended:
            out.append("")
            continue
        kept = []
        lines = page.split("\n")
        for i, line in enumerate(lines):
            if _DISCLAIMER.match(line):
                ended = True
                break
            if _PARA_START.match(line) or _heading(line):
                ahead = " ".join(lines[i:i + 2])
                dropping = bool(_PARA_START.match(line) and _GEM_POLICY.search(ahead))
            if not dropping and not _GEM_SEARCH.search(line):
                kept.append(line)
        out.append("\n".join(_drop_names(kept)))
    return out


# ---- chunks -----------------------------------------------------------------------------

def _sections(page: str, carried: str | None) -> tuple[list[tuple[str | None, list[str]]], str | None]:
    """The page as (heading, lines) runs; the first run goes on under `carried`.
    A run's own heading line is not in its lines (it becomes the chunk's prefix)."""
    runs: list[tuple[str | None, list[str]]] = [(carried, [])]
    for line in page.split("\n"):
        h = _heading(line)
        if h:
            runs.append((_label(h), []))
        else:
            runs[-1][1].append(line)
    last = runs[-1][0]
    return [r for r in runs if " ".join(r[1]).split()], last


def chunk_tender(details: str, pages: list[str], *, words: int, overlap: int) -> list[Chunk]:
    """The details (always one chunk first, never split: they are short and every
    answer needs them) and then each page of the bid document, section by section.
    A section shorter than a third of a chunk is joined to its neighbour, with its
    heading kept as text."""
    out = [Chunk("d0", DETAILS, None, details)] if details else []
    pages = [_clean(drop_garbled_hindi(p)) for p in pages]
    if is_gem(pages):
        pages = strip_gem(pages)
    carried = None
    small = max(1, words // 3)
    for n, page in enumerate(pages, 1):
        runs, carried_next = _sections(page, carried)
        groups: list[tuple[str | None, list[str]]] = []
        for heading, lines in runs:
            size = len(" ".join(lines).split())
            if groups and len(" ".join(groups[-1][1]).split()) < small:
                groups[-1][1].extend(([heading] if heading else []) + lines)
            elif groups and size < small and len(" ".join(groups[-1][1]).split()) + size <= words:
                groups[-1][1].extend(([heading] if heading else []) + lines)
            else:
                groups.append((heading, list(lines)))
        i = 0
        for heading, lines in groups:
            prefix = f"Section: {heading}. " if heading else ""
            size = max(20, words - len(prefix.split()))
            for piece in split(" ".join(lines), words=size, overlap=min(overlap, size // 2)):
                if len(piece.split()) >= 5:          # page numbers, stray headers
                    out.append(Chunk(f"p{n}-{i}", DOCUMENT, n, prefix + piece))
                    i += 1
        carried = carried_next
    return out


def source_hash(details: str, pdf: bytes | None, fingerprint: str) -> str:
    h = hashlib.sha256()
    for part in (fingerprint.encode(), details.encode(), pdf or b""):
        h.update(hashlib.sha256(part).digest())
    return h.hexdigest()
