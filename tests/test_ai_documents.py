"""All of a tender's documents, fetched on request: the partner's files, GeM's bid PDF
and the attachments it links to, each only from an approved host whose robots.txt
allows it. No real network: a MockTransport answers, and records what was asked."""
import io
import zipfile

import httpx
import pytest

from app.ai import documents as dc
from app.models import Tender
from tests.pdfmaker import make_pages_pdf

PARTNER = "https://files.partner.test"
NIT = make_pages_pdf(["Bid Number: GEM/2026/B/1 Bid Details", "EMD Amount 50000 payable online before the end date."])
ATC = make_pages_pdf(["PENALTY CLAUSE Rs 500 per guard per day of absence, up to ten percent of the bill."])


def docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
                   f'2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


class Site:
    def __init__(self, files, robots=None):
        self.files, self.robots, self.asked = files, robots or {}, []

    def __call__(self, request):
        url = str(request.url)
        self.asked.append(url)
        if request.url.path == "/robots.txt":
            body = self.robots.get(request.url.host)
            return httpx.Response(200, text=body) if body is not None else httpx.Response(404)
        hit = self.files.get(url)
        if hit is None:
            return httpx.Response(404)
        if isinstance(hit, httpx.Response):
            return hit
        return httpx.Response(200, content=hit)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("PARTNER_FILES_URL", PARTNER)
    monkeypatch.setenv("CONTACT_EMAIL", "team@tenderleo.test")
    # These tests are about following links and reading files, on a test allowlist that
    # approves these two hosts whole ("/"). The real allowlist's paths: test_ai_documents_paths.py.
    monkeypatch.setattr(dc, "approved_paths", lambda: {"files.partner.test": ["/"], "bidplus.gem.gov.in": ["/"]})
    monkeypatch.setattr(dc.gem_pace, "wait", lambda: None)
    monkeypatch.setattr(dc.gem_pace, "answered", lambda: None)
    monkeypatch.setattr(dc.gem_pace, "dropped", lambda: None)
    dc._robots.clear()


def client(site):
    return httpx.Client(transport=httpx.MockTransport(site))


def tender(**kw):
    raw = kw.pop("raw", {})
    return Tender(id=kw.pop("id", 7), title="Security guards", external_ref="GEM/2026/B/1", source_url="",
                  raw_payload=raw, document_url=kw.pop("document_url", None), **kw)


def names(got):
    return [d.name for d in got.docs]


def test_partner_files_are_all_read_and_named(env):
    raw = {"files": ["/tenderdocuments/122026/11/1?FileName=GeM-Bidding-1.pdf",
                     "/tenderdocuments/122026/11/2?FileName=Scope_of_work.docx",
                     "/tenderdocuments/122026/11/3?FileName=notice.htm"]}
    site = Site({PARTNER + raw["files"][0]: NIT, PARTNER + raw["files"][1]: docx("SCOPE OF WORK: clean daily."),
                 PARTNER + raw["files"][2]: b"<html>login</html>"})
    got = dc.gather(tender(raw=raw), client=client(site))
    assert names(got) == ["Bid document", "Attachment: Scope_of_work.docx"]
    assert "EMD Amount 50000" in got.docs[0].pages[1]
    by = {s["name"]: s for s in got.status}
    assert by["Attachment: notice.htm"]["status"] == "skipped" and "not a document" in by["Attachment: notice.htm"]["reason"]
    assert all(PARTNER not in str(s) for s in got.status)              # the partner's address stays a secret


def test_gem_links_are_followed_only_where_allowed(env):
    raw = {"links": [
        {"label": "Bid attachment", "url": "https://bidplus.gem.gov.in/bidding/downloadOmppdfile/"},
        {"label": "bidplus.gem.gov.in", "url": "https://bidplus.gem.gov.in/resources/upload_nas/x/1795076721.pdf"},
        {"label": "SLA / annexure", "url": "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=ATC.pdf"},
        {"label": "General terms & conditions", "url": "https://admin.gem.gov.in/apis/v1/gtc/pdfByDate/?date=20261119"},
        {"label": "ATC", "url": "https://bidplus.gem.gov.in/bidding/atc/9.pdf"},
    ]}
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": NIT, "https://bidplus.gem.gov.in/bidding/atc/9.pdf": ATC},
                robots={"bidplus.gem.gov.in": "User-agent: *\nDisallow: /resources/\n"})
    got = dc.gather(tender(raw=raw, document_url="https://bidplus.gem.gov.in/showbidDocument/1"), client=client(site))
    assert names(got) == ["Bid document", "Attachment: ATC"]
    reasons = {s["name"]: s["reason"] for s in got.status if s["status"] == "skipped"}
    assert "robots.txt" in reasons["Attachment: bidplus.gem.gov.in"]
    assert "not approved" in reasons["Attachment: SLA / annexure"]
    assert "same for every bid" in reasons["Attachment: General terms & conditions"]
    asked = " ".join(site.asked)
    assert "/resources/" not in asked and "fulfilment.gem.gov.in" not in asked and "admin.gem.gov.in" not in asked


def test_links_inside_the_bid_pdf_are_followed_when_the_listing_has_none(env, monkeypatch):
    monkeypatch.setattr(dc, "extract_links", lambda data: [{"label": "ATC", "url": "https://bidplus.gem.gov.in/a/9.pdf"}])
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": NIT, "https://bidplus.gem.gov.in/a/9.pdf": ATC})
    got = dc.gather(tender(document_url="https://bidplus.gem.gov.in/showbidDocument/1"), client=client(site))
    assert names(got) == ["Bid document", "Attachment: ATC"]


@pytest.mark.parametrize("answer,reason", [
    (httpx.Response(302, headers={"location": "https://evil.test/x.pdf"}), "redirect"),
    (httpx.Response(503), "HTTP 503"),
    (httpx.Response(200, content=b"%PDF-" + b"0" * (dc.FILE_MAX + 1)), "too large"),
    (httpx.Response(200, content=b"%PDF-1.4 broken"), "could not be read"),
])
def test_a_bad_answer_is_recorded_not_raised(env, answer, reason):
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": answer})
    got = dc.gather(tender(document_url="https://bidplus.gem.gov.in/showbidDocument/1"), client=client(site))
    assert got.docs == [] and got.status[0]["status"] == "failed" and reason in got.status[0]["reason"]
    assert "evil.test" not in " ".join(site.asked)


def test_the_same_file_twice_is_read_once(env):
    raw = {"files": ["/tenderdocuments/a?FileName=bid.pdf", "/tenderdocuments/b?FileName=copy.pdf"]}
    site = Site({PARTNER + raw["files"][0]: NIT, PARTNER + raw["files"][1]: NIT})
    got = dc.gather(tender(raw=raw), client=client(site))
    assert names(got) == ["Bid document"]
    assert any(s["status"] == "skipped" and "same file" in s["reason"] for s in got.status)


def test_a_zip_gives_one_document_per_file(env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("NIT.pdf", NIT)
        z.writestr("Scope.docx", docx("SCOPE OF WORK: clean daily."))
    raw = {"files": ["/tenderdocuments/z?FileName=work_1.zip"]}
    got = dc.gather(tender(raw=raw), client=client(Site({PARTNER + raw["files"][0]: buf.getvalue()})))
    assert names(got) == ["Bid document: NIT.pdf", "Bid document: Scope.docx"]


def test_at_most_max_files_are_fetched(env):
    raw = {"files": [f"/tenderdocuments/{i}?FileName=f{i}.pdf" for i in range(12)]}
    site = Site({PARTNER + p: make_pages_pdf([f"Document number {i} of the tender, with enough words."])
                 for i, p in enumerate(raw["files"])})
    got = dc.gather(tender(raw=raw), client=client(site), max_files=4)
    assert len(got.docs) == 4 and len([u for u in site.asked if "robots" not in u]) == 4


def test_unsafe_partner_paths_and_unapproved_hosts_are_never_asked(env):
    raw = {"files": ["/../etc/passwd", "/tenderdocuments/../x", "https://evil.test/a.pdf", "/tenderdocuments/a@b"]}
    site = Site({})
    got = dc.gather(tender(raw=raw, document_url="https://evil.test/doc.pdf"), client=client(site))
    assert got.docs == [] and site.asked == []


def test_robots_unreachable_means_do_not_fetch(env):
    site = Site({"https://bidplus.gem.gov.in/robots.txt": httpx.Response(500)})
    site.robots = {}
    site.files["https://bidplus.gem.gov.in/robots.txt"] = httpx.Response(500)

    def answer(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(500)
        site.asked.append(str(request.url))
        return httpx.Response(200, content=NIT)
    got = dc.gather(tender(document_url="https://bidplus.gem.gov.in/showbidDocument/1"),
                    client=httpx.Client(transport=httpx.MockTransport(answer)))
    assert got.docs == [] and "robots.txt" in got.status[0]["reason"] and site.asked == []


def test_no_contact_email_means_no_request(env, monkeypatch):
    monkeypatch.delenv("CONTACT_EMAIL")
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": NIT})
    got = dc.gather(tender(document_url="https://bidplus.gem.gov.in/showbidDocument/1"), client=client(site))
    assert got.docs == [] and site.asked == [] and "CONTACT_EMAIL" in got.status[0]["reason"]


def test_a_tender_with_no_documents(env):
    got = dc.gather(tender(), client=client(Site({})))
    assert got.docs == [] and got.status == []


# ---- fulfilment.gem.gov.in: the buyer's ATC / SLA files (approved 30 Dec 2026) -----------------------

SLA = "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=ATC.pdf"


def test_the_real_allowlist_approves_gem_atc_files_only_where_meant():
    from app.connectors.base import load_approved_sources
    approved = load_approved_sources()
    assert approved["fulfilment.gem.gov.in"]["paths"] == ["/contract/slafds"]
    assert "bidplus.gem.gov.in" in approved and "admin.gem.gov.in" not in approved


@pytest.fixture
def with_fulfilment(env, monkeypatch):
    paced = []
    monkeypatch.setattr(dc, "approved_paths", lambda: {"files.partner.test": ["/"], "bidplus.gem.gov.in": ["/"],
                                                       "fulfilment.gem.gov.in": ["/contract/slafds"]})
    monkeypatch.setattr(dc.gem_pace, "wait", lambda: paced.append("wait"))
    monkeypatch.setattr(dc.gem_pace, "answered", lambda: paced.append("answered"))
    return paced


def test_an_atc_linked_from_the_bid_is_read_through_gems_pace(with_fulfilment):
    raw = {"links": [{"label": "SLA / annexure", "url": SLA}]}
    site = Site({"https://bidplus.gem.gov.in/showbidDocument/1": NIT, SLA: ATC})     # no robots.txt: 404
    got = dc.gather(tender(raw=raw, document_url="https://bidplus.gem.gov.in/showbidDocument/1"), client=client(site))
    assert names(got) == ["Bid document", "Attachment: SLA / annexure"]
    assert "PENALTY CLAUSE" in got.docs[1].pages[0]
    assert with_fulfilment.count("wait") == 2 == with_fulfilment.count("answered")   # the bid and the ATC


@pytest.mark.parametrize("answer,why", [
    (httpx.Response(200, html="<html><body>Enter the captcha</body></html>"), "not a document"),
    (httpx.Response(302, headers={"Location": "https://fulfilment.gem.gov.in/login"}), "redirect"),
    (httpx.Response(403), "HTTP 403"),
])
def test_a_login_captcha_or_refusal_is_skipped_never_worked_around(with_fulfilment, answer, why):
    site = Site({SLA: answer})
    got = dc.gather(tender(raw={"links": [{"label": "SLA", "url": SLA}]}), client=client(site))
    assert got.docs == []
    [s] = [s for s in got.status if s["name"] == "Attachment: SLA"]
    assert s["status"] in ("skipped", "failed") and why in s["reason"]
    assert [u for u in site.asked if "fulfilment" in u and "robots" not in u] == [SLA]   # asked once, no retry


def test_a_robots_txt_that_disallows_is_still_obeyed(with_fulfilment):
    site = Site({SLA: ATC}, robots={"fulfilment.gem.gov.in": "User-agent: *\nDisallow: /contract/\n"})
    got = dc.gather(tender(raw={"links": [{"label": "SLA", "url": SLA}]}), client=client(site))
    assert got.docs == [] and SLA not in site.asked
