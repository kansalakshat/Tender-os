"""Unit: reading files, chunking, metadata and the privacy cleaner, one function at a time.
Edge cases the module tests (tests/test_ai_*.py) do not already pin down."""
import io
import zipfile

import pytest

from app.ai import chunk as ch, privacy, reader
from app.ai.chunk import Chunk, Doc
from tests.pdfmaker import make_pages_pdf
from tests.rag.pii import PII

pytestmark = pytest.mark.unit


# ---- parsing ----------------------------------------------------------------------------------

@pytest.mark.parametrize("data,kind", [
    (b"%PDF-1.4\n...", "pdf"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 32, "xls"),
    (b"plain tender text, EMD 5000", "text"),
    (b"<!DOCTYPE html><html><body>login</body></html>", None),   # a portal's error page
    (b"\x00\x01\x02\xff\xfe" * 20, None),                          # binary junk
    (b"", None),
])
def test_sniff_knows_each_format_and_rejects_pages_and_junk(data, kind):
    assert reader.sniff(data) == kind


def test_a_pdf_keeps_page_order_and_marks_scanned_pages():
    data = make_pages_pdf(["First page EMD Amount 50000", "", "Third page Bid End Date"])
    [part] = reader.read(data, "NIT.pdf")
    assert part.kind == "pdf" and len(part.pages) == 3
    assert "EMD Amount 50000" in part.pages[0] and "Bid End Date" in part.pages[2]
    assert part.pages[1].strip() == ""


def test_a_pdf_longer_than_the_limit_is_cut_and_says_so():
    data = make_pages_pdf([f"Page {i} text of the tender" for i in range(1, 8)])
    [part] = reader.read(data, "long.pdf", max_pages=3)
    assert len(part.pages) == 3 and part.truncated


def test_a_corrupt_file_reads_as_nothing_never_raises():
    assert reader.read(b"%PDF-1.4 this is not really a pdf", "bad.pdf") == []
    assert reader.read(b"PK\x03\x04broken zip", "bad.zip") == []


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_a_zip_inside_a_zip_is_not_opened():
    inner = _zip({"deep.txt": "Hidden EMD 1"})
    parts = reader.read(_zip({"inner.zip": inner, "a.txt": "Scope of work: guarding"}), "docs.zip")
    assert [p.name.rsplit("/", 1)[-1] for p in parts] == ["a.txt"]
    assert not any("Hidden" in pg for p in parts for pg in p.pages)


def test_a_zip_with_too_many_files_stops_at_the_limit():
    parts = reader.read(_zip({f"f{i}.txt": f"Document number {i} text" for i in range(40)}), "many.zip")
    assert 0 < len(parts) <= 30


# ---- chunking ------------------------------------------------------------------------------------

def test_split_boundaries_chunk_size_and_overlap():
    words = " ".join(f"w{i}" for i in range(100))
    pieces = ch.split(words, words=40, overlap=10)
    assert all(len(p.split()) <= 40 for p in pieces)
    assert pieces[0].split()[-10:] == pieces[1].split()[:10]                   # the overlap
    assert pieces[-1].split()[-1] == "w99"                                       # nothing lost
    assert ch.split("", words=40, overlap=10) == []
    assert ch.split("one two", words=40, overlap=10) == ["one two"]


def test_every_word_of_every_document_reaches_some_chunk():
    docs = [Doc("Bid document", [" ".join(f"bid{i}" for i in range(900))]),
            Doc("Attachment: ATC", [" ".join(f"atc{i}" for i in range(300))])]
    chunks = ch.chunk_documents("Title: X", docs, words=120, overlap=20)
    text = " ".join(c.text for c in chunks)
    assert all(f"bid{i}" in text.split() for i in range(900))
    assert all(f"atc{i}" in text.split() for i in range(300))
    assert all(len(c.text.split()) <= 120 for c in chunks)


def test_chunk_ids_are_unique_and_say_which_document():
    docs = [Doc("Bid document", ["Section one text " * 30, "Page two text " * 30]),
            Doc("Attachment: ATC", ["ATC text " * 30])]
    chunks = ch.chunk_documents("Title: X", docs, words=50, overlap=5)
    ids = [c.id for c in chunks]
    assert len(ids) == len(set(ids))
    assert ids[0] == "d0"
    assert any(i.startswith("p2-") for i in ids) and any(i.startswith("a1p1-") for i in ids)


def test_an_empty_or_scanned_document_adds_no_chunks():
    chunks = ch.chunk_documents("Title: X", [Doc("Bid document", ["", "   ", "12"])], words=50, overlap=5)
    assert [c.id for c in chunks] == ["d0"]


# ---- metadata ---------------------------------------------------------------------------------

@pytest.mark.parametrize("chunk,cite", [
    (Chunk("d0", "Tender details", None, "x"), "Tender details"),
    (Chunk("p4-0", "Bid document", 4, "x"), "Bid document, page 4"),
    (Chunk("a2p1-0", "BoQ", 1, "x", "Sheet BoQ1"), "BoQ, Sheet BoQ1"),
])
def test_each_chunk_says_where_it_came_from(chunk, cite):
    assert chunk.cite == cite


def test_sheet_labels_follow_their_pages():
    docs = [Doc("Bid document", ["Bid text " * 10]),
            Doc("BoQ", ["Item Qty Unit guard 3 Nos and more words here", "Item Qty supervisor 1 Nos and more words"],
                ["Sheet BoQ1", "Sheet BoQ2"])]
    by_id = {c.id: c for c in ch.chunk_documents("", docs, words=80, overlap=5)}
    assert by_id["a1p1-0"].label == "Sheet BoQ1" and by_id["a1p2-0"].label == "Sheet BoQ2"


def test_source_hash_changes_with_any_text_name_or_setting_and_only_then():
    docs = [Doc("Bid document", ["EMD 50000"])]
    h = ch.source_hash("Title: X", docs, "fp1")
    assert h == ch.source_hash("Title: X", [Doc("Bid document", ["EMD 50000"])], "fp1")
    assert h != ch.source_hash("Title: X", [Doc("Bid document", ["EMD 50001"])], "fp1")
    assert h != ch.source_hash("Title: X", [Doc("Corrigendum", ["EMD 50000"])], "fp1")
    assert h != ch.source_hash("Title: Y", docs, "fp1")
    assert h != ch.source_hash("Title: X", docs, "fp2")


# ---- privacy -----------------------------------------------------------------------------------

def test_clean_text_removes_every_kind_of_personal_data(pii_doc):
    out = privacy.clean_text(pii_doc.pages[0])
    for value in PII.values():
        assert value not in out, value
    assert "EMD Amount 50000" in out             # the facts stay


@pytest.mark.parametrize("text", [
    "EMD Amount 50000", "Contract period 12 months", "Bid Number GEM/2026/B/9100001",
    "Estimated value 18,00,000", "Turnover Rs 1,20,00,000 in 3 years",
])
def test_clean_text_leaves_tender_numbers_alone(text):
    assert privacy.clean_text(text) == text


def test_chunks_never_carry_personal_data(pii_doc):
    chunks = ch.chunk_documents("Title: X", [pii_doc], words=80, overlap=10)
    joined = " ".join(c.text for c in chunks)
    for value in PII.values():
        assert value not in joined, value
    assert "50000" in joined
