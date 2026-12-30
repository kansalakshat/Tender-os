"""BUG-002 (review, 30 Dec 2026): a URL on an approved host but outside its approved
paths was fetched. The host AND the path must be approved (config/approved_sources.yaml),
on the URL as normalised, before robots.txt or any request; redirects are never followed."""
import httpx
import pytest

from app.ai import documents as dc
from tests.test_ai_documents import ATC, NIT, Site, client, names, tender


@pytest.fixture
def real_allowlist(monkeypatch):
    """The real config/approved_sources.yaml, the partner's file server at a test address."""
    monkeypatch.setenv("PARTNER_FILES_URL", "https://files.partner.test")
    monkeypatch.setenv("CONTACT_EMAIL", "team@tenderleo.test")
    for name in ("wait", "answered", "dropped"):
        monkeypatch.setattr(dc.gem_pace, name, lambda: None)
    dc._robots.clear()


def fetch(raw=None, document_url=None, files=None):
    site = Site(files or {})
    got = dc.gather(tender(raw=raw or {}, document_url=document_url), client=client(site))
    return got, site


def asked_files(site):
    return [u for u in site.asked if not u.endswith("/robots.txt")]


def test_the_reported_case_an_unapproved_path_on_an_approved_host(real_allowlist):
    bad = "https://fulfilment.gem.gov.in/admin/export?all=1"
    got, site = fetch(raw={"links": [{"label": "Export", "url": bad}]}, files={bad: ATC})
    assert got.docs == [] and asked_files(site) == [] and site.asked == []      # not even robots.txt
    [s] = got.status
    assert s["status"] == "skipped" and "path" in s["reason"] and "not approved" in s["reason"]


def test_an_approved_path_is_still_read(real_allowlist):
    ok = "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=ATC.pdf"
    got, site = fetch(raw={"links": [{"label": "ATC", "url": ok}]}, files={ok: ATC})
    assert names(got) == ["Attachment: ATC"] and asked_files(site) == [ok]


@pytest.mark.parametrize("url", [
    "https://fulfilment.gem.gov.in/contract/slafdsX",                     # a longer name, not the path
    "https://fulfilment.gem.gov.in/contract/slafds/../../admin/x",        # climbs out
    "https://fulfilment.gem.gov.in/contract/slafds/%2e%2e/%2e%2e/admin",  # climbs out, encoded
    "https://fulfilment.gem.gov.in//contract/slafds",                    # an empty segment
    "https://fulfilment.gem.gov.in/contract%2Fslafds",                   # an encoded slash
    "https://user@fulfilment.gem.gov.in/contract/slafds",                # credentials in the address
    "https://fulfilment.gem.gov.in:8443/contract/slafds",                # another port
    "ftp://fulfilment.gem.gov.in/contract/slafds",                       # another scheme
    "https://FULFILMENT.gem.gov.in.evil.test/contract/slafds",           # a look-alike host
])
def test_tricks_around_the_path_are_refused_before_any_request(real_allowlist, url):
    got, site = fetch(raw={"links": [{"label": "ATC", "url": url}]}, files={url: ATC})
    assert got.docs == [] and site.asked == []


def test_bidplus_reads_the_bid_pdf_but_not_paths_the_lead_has_not_approved(real_allowlist):
    pdf = "https://bidplus.gem.gov.in/showbidDocument/1"
    sla = "https://bidplus.gem.gov.in/bidding/bid/bidsla/123"                # linked by 13 of the 16 key bids
    omp = "https://bidplus.gem.gov.in/bidding/downloadOmppdfile/"             # linked by 12
    got, site = fetch(raw={"links": [{"label": "SLA", "url": sla}, {"label": "Bid attachment", "url": omp}]},
                      document_url=pdf, files={pdf: NIT, sla: ATC, omp: ATC})
    assert names(got) == ["Bid document"] and asked_files(site) == [pdf]
    reasons = {s["name"]: s.get("reason", "") for s in got.status}
    assert "not approved" in reasons["Attachment: SLA"] and "not approved" in reasons["Attachment: Bid attachment"]


def test_the_partners_files_stay_under_their_approved_folder(real_allowlist):
    raw = {"files": ["/tenderdocuments/a/bid.pdf"]}
    good = "https://files.partner.test/tenderdocuments/a/bid.pdf"
    got, site = fetch(raw=raw, files={good: NIT})
    assert names(got) == ["Bid document"] and asked_files(site) == [good]


def test_a_redirect_from_an_approved_path_is_not_followed(real_allowlist):
    ok = "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=ATC.pdf"
    got, site = fetch(raw={"links": [{"label": "ATC", "url": ok}]},
                      files={ok: httpx.Response(302, headers={"Location": "https://fulfilment.gem.gov.in/admin"})})
    assert got.docs == [] and asked_files(site) == [ok]


@pytest.mark.parametrize("url,ok", [
    ("https://fulfilment.gem.gov.in/contract/slafds", True),
    ("https://fulfilment.gem.gov.in/contract/slafds?x=1", True),
    ("https://fulfilment.gem.gov.in/contract/slafds/a.pdf", True),
    ("https://fulfilment.gem.gov.in/contract/slafdsX", False),
    ("https://fulfilment.gem.gov.in/contract", False),
    ("https://bidplus.gem.gov.in/showbidDocument/9", True),
    ("https://bidplus.gem.gov.in/showbidDocumentX", False),
    ("https://bidplus.gem.gov.in/resources/upload_nas/x.pdf", False),
    ("https://admin.gem.gov.in/apis/v1/gtc", False),                     # not an approved host at all
    ("ftp://fulfilment.gem.gov.in/contract/slafds", False),
    ("https://fulfilment.gem.gov.in:8443/contract/slafds", False),
    ("https://fulfilment.gem.gov.in:443/contract/slafds", True),          # the default port, written out
])
def test_path_matching(real_allowlist, url, ok):
    assert (dc.path_problem(url) is None) == ok, dc.path_problem(url)
