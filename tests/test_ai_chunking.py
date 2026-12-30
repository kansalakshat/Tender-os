"""Chunking v2: chunks follow the document's own sections, carry their heading,
and GeM's standard text (the same in every bid) is left out.

Why: a question about penalties should land on the penalty clause, and its chunk
should say "Penalty" even when the words are on the next page. And about half of a
GeM bid PDF is boilerplate printed in every bid; sending it to Gemini costs money
and buries the buyer's own terms."""
from app.ai import chunk as ch
from app.ai.config import settings

SCOPE = " ".join(f"The contractor shall clean area {i} daily." for i in range(30))
PENALTY = " ".join(f"A penalty of Rs {i}00 per day applies to default {i}." for i in range(30))


def texts(chunks):
    return [c.text for c in chunks if c.page]


# ---- headings ---------------------------------------------------------------------------

def test_a_chunk_never_mixes_two_sections_and_carries_its_heading():
    page = f"1. SCOPE OF WORK\n{SCOPE}\n2. PENALTY CLAUSE\n{PENALTY}"
    chunks = ch.chunk_tender("", [page], words=120, overlap=20)
    scope = [t for t in texts(chunks) if "clean area" in t]
    penalty = [t for t in texts(chunks) if "penalty of Rs" in t]
    assert scope and penalty
    assert all(t.startswith("Section: SCOPE OF WORK.") and "penalty of Rs" not in t for t in scope)
    assert all(t.startswith("Section: PENALTY CLAUSE.") and "clean area" not in t for t in penalty)


def test_the_heading_carries_over_to_the_next_page():
    pages = [f"PENALTY CLAUSE\n{PENALTY}", "Late reporting by more than one hour is a default of the day."]
    chunks = ch.chunk_tender("", pages, words=400, overlap=40)
    second = [c for c in chunks if c.page == 2]
    assert second and second[0].text.startswith("Section: PENALTY CLAUSE.")


def test_tiny_sections_are_joined_not_left_as_scraps():
    page = "\n".join(f"{n}. HEADING NUMBER {n}\nOnly a few words here {n}." for n in range(1, 9))
    chunks = [c for c in ch.chunk_tender("", [page], words=200, overlap=20) if c.page]
    assert len(chunks) == 1
    assert "Only a few words here 1." in chunks[0].text and "here 8." in chunks[0].text


def test_ordinary_lines_are_not_mistaken_for_headings():
    page = ("The bidder must have completed three similar works in the last seven years.\n"
            "5. Publishing bids on GeM for procurement of works.\n"
            "Rs 30,525\n"
            "EMD shall be paid online through the portal before the last date.")
    assert ch.headings(page) == []
    assert ch.headings("SECTION-II\nANNEXURE A: FORMAT OF UNDERTAKING\n3.2 Penalty for delay\n"
                       "Scope of Work\n/Technical Specifications") == [
        "SECTION-II", "ANNEXURE A: FORMAT OF UNDERTAKING", "3.2 Penalty for delay",
        "Scope of Work", "Technical Specifications"]


def test_pages_without_headings_chunk_as_before():
    text = " ".join(f"word{i}" for i in range(500)) + "."
    plain = ch.chunk_tender("", [text], words=120, overlap=20)
    assert [c.text for c in plain] == ch.split(text, words=120, overlap=20)
    assert [c.id for c in plain] == [f"p1-{i}" for i in range(len(plain))]


def test_limits_hold_with_the_heading_prefix():
    page = "SCOPE OF WORK\n" + " ".join(f"w{i}" for i in range(2000))
    for c in ch.chunk_tender("", [page], words=150, overlap=30):
        assert len(c.text.split()) <= 150 + 8          # "Section: SCOPE OF WORK." at most
    ids = [c.id for c in ch.chunk_tender("Title: X", [page, page], words=150, overlap=30)]
    assert len(ids) == len(set(ids))


# ---- GeM boilerplate ---------------------------------------------------------------------

GEM_P3 = """Bid Number: GEM/2026/B/8293735
1. If the bidder is a Micro or Small Enterprise as per latest orders issued by Ministry of MSME, the bidder shall be
relaxed from the eligibility criteria of "Experience Criteria" as defined above subject to meeting of quality.
2. If the bidder is a DPIIT registered Startup, the bidder shall be relaxed from the the eligibility criteria of
"Bidder Turnover" as defined above.
5. The minimum average annual financial turnover of the bidder during the last three financial years, ending on
31st March of the previous financial year, should be as indicated in the bid document.
8. Estimated Bid Value indicated above is being declared solely for the purpose of guidance on EMD amount and
for determining the Eligibility Criteria related to Turn Over.
9. Past Experience of Similar Services: The bidder must have successfully executed three similar services
costing not less than 40% of the estimated cost."""

GEM_P10 = """Buyer Added Bid Specific Terms and Conditions
1. BIDDER INSTALLED BIOMETRIC ATTENDANCE MACHINE AT VIDYALAYA AND SHOULD SUBMIT THE ATTENDANCE WITH EVERY BILL.
Disclaimer
The Additional Terms and Conditions (ATC) have been incorporated by the Buyer after approval of their
Competent Authority. The Buyer is solely responsible for the impact of these clauses.
1. Publishing Custom / BOQ bids for items for which regular GeM categories are available."""

GEM_P11 = """2. Mandating procurement of / from specific Brand / Make / Model.
All GeM Sellers/Service Providers shall ensure full compliance with all applicable labour laws.
---Thank You---"""


def test_gem_boilerplate_is_dropped_and_the_buyers_terms_kept():
    chunks = ch.chunk_tender("", [GEM_P3, GEM_P10, GEM_P11], words=300, overlap=40)
    body = " ".join(texts(chunks))
    for gone in ("If the bidder is a Micro or Small", "DPIIT registered Startup",
                 "minimum average annual financial turnover", "declared solely",
                 "incorporated by the Buyer", "Publishing Custom", "specific Brand",
                 "applicable labour laws"):
        assert gone not in body, gone
    for kept in ("Past Experience of Similar Services", "40% of the estimated cost",
                 "BIOMETRIC ATTENDANCE MACHINE"):
        assert kept in body, kept
    assert not [c for c in chunks if c.page == 3]          # nothing but boilerplate left


def test_a_state_tender_keeps_its_disclaimer_and_everything_after():
    nit = ("NOTICE INVITING TENDER\nDisclaimer\nThe department is not bound to accept the lowest bid.\n"
           "PENALTY CLAUSE\nRs 500 per day for delay in deployment of guards at the site.")
    body = " ".join(texts(ch.chunk_tender("", [nit], words=300, overlap=40)))
    assert "not bound to accept" in body and "Rs 500 per day" in body


def test_is_gem_needs_the_bid_number_and_gem_wording():
    assert ch.is_gem(["Bid Number: GEM/2026/B/8293735\nBid Details"])
    assert not ch.is_gem(["Tender No. MPPGCL/2026/45\nNotice Inviting Tender"])


def test_the_fingerprint_names_the_chunker_version(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert f":c{ch.CHUNKER_VERSION}" in settings().fingerprint


GEM_P6 = """Bid Number: GEM/2026/B/8307111
/ Consignees/Reporting Officer and Quantity
1 Sunita Verma
452010,State Bank Foundation
Institute Chetana Indore Plot No 5
2 Mohan Lal Gupta 481776,Kendriya Vidyalaya Samnapur Nainpur, Dist. Mandla
3

Ravi Shankar

Tiwari

482001,Kendriya Vidyalaya No 1 Jabalpur
Beneficiary :
PRINCIPAL
KENDRIYA VIDYALAYA SAMNAPUR NAINPUR, PIN - 481776
(Mohan Lal Gupta)
/ Bid splitting not applied.
3 Year (s) experience of similar work is required for this service contract."""


def test_gem_officer_names_never_reach_a_chunk():
    body = " ".join(texts(ch.chunk_tender("", [GEM_P6], words=300, overlap=40)))
    assert "Sunita" not in body and "Mohan Lal" not in body and "PRINCIPAL" not in body
    assert "Ravi" not in body and "Tiwari" not in body and "482001,Kendriya Vidyalaya No 1" in body
    assert "452010,State Bank Foundation" in body and "481776,Kendriya Vidyalaya" in body
    assert "Bid splitting not applied" in body and "3 Year (s) experience" in body


def test_numbers_codes_and_addresses_are_not_headings():
    for line in ("1 Sunita Verma", ": GEM/2026/B/8293735", "476001,\"PMSHRI KENDRIYA",
                 "KENDRIYA VIDYALAYA SAMNAPUR NAINPUR, DISTT MANDLA, PIN - 481776",
                 "12 / 14"):
        assert ch.headings(line) == [], line


def test_gem_search_strings_are_left_out():
    page = ("Bid Number: GEM/2026/B/1\nGeMARPTS Searched Strings used in GeMARPTS gear box drum\n"
            "Searched Result generated in GeMARPTS gear box\nRelevant Categories selected for notification x\n"
            "Drum complete fitted for the 37 kW tugger haulage, one unit, as per the BoQ attached.")
    body = " ".join(texts(ch.chunk_tender("", [page], words=200, overlap=20)))
    assert "GeMARPTS" not in body and "Searched" not in body and "tugger haulage" in body


# ---- several documents ----------------------------------------------------------------------

def test_chunks_from_several_documents_name_their_file_and_page():
    docs = [ch.Doc("Bid document", ["Bid Number: GEM/2026/B/1 Bid Details\nEMD Amount 50000 payable online before the end date."]),
            ch.Doc("Attachment: ATC", ["PENALTY CLAUSE\n" + PENALTY]),
            ch.Doc("BoQ", ["Item | Qty\nSecurity guard | 3 for the whole contract period of one year"], ["Sheet BoQ1"])]
    chunks = ch.chunk_documents("Title: Guards", docs, words=120, overlap=20)
    assert chunks[0].id == "d0" and chunks[0].cite == "Tender details"
    bid = [c for c in chunks if c.source == "Bid document"]
    atc = [c for c in chunks if c.source == "Attachment: ATC"]
    boq = [c for c in chunks if c.source == "BoQ"]
    assert bid[0].id == "p1-0" and bid[0].cite == "Bid document, page 1"
    assert atc and all(c.id.startswith("a1p1-") and c.cite == "Attachment: ATC, page 1" for c in atc)
    assert boq[0].cite == "BoQ, Sheet BoQ1" and boq[0].page == 1
    assert len({c.id for c in chunks}) == len(chunks)


def test_one_document_chunks_as_before():
    pages = [f"1. SCOPE OF WORK\n{SCOPE}\n2. PENALTY CLAUSE\n{PENALTY}"]
    old = ch.chunk_tender("Title: X", pages, words=120, overlap=20)
    new = ch.chunk_documents("Title: X", [ch.Doc(ch.DOCUMENT, pages)], words=120, overlap=20)
    assert [(c.id, c.text, c.cite) for c in old] == [(c.id, c.text, c.cite) for c in new]


def test_bank_accounts_never_reach_a_chunk():
    page = ("Bid Number: GEM/2026/B/1\nForms of EMD and PBG\nBeneficiary name KV Vikas Nidhi Account No.\n"
            "123456789012345\nIFSC Code SBIN0001234 Bank Name State Bank of India. The EMD is Rs 50000 online.")
    body = " ".join(c.text for c in ch.chunk_documents("", [ch.Doc(ch.DOCUMENT, [page])], words=200, overlap=20))
    assert "123456789012345" not in body and "SBIN0001234" not in body and "Rs 50000" in body
