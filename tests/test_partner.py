"""GeM partner: search by closing date -> notice pages -> stored rows, linked to our own GeM rows, and
no link back to the site."""
import json
import os
import subprocess
import time
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app.connectors import partner
from app.connectors.partner import FIELDS, SEARCH, PartnerConnector, rupees
from app.facts import tender_facts
from app.models import Source, Tender, today_ist

BASE = "https://partner.example"
# The real address, if this machine has it (.env, loaded by app.db), read before the
# fixture below swaps in BASE.
REAL_URL = os.environ.get("PARTNER_URL", "")
REAL_FILES_URL = os.environ.get("PARTNER_FILES_URL", "")
FILE = "/tenderdocuments/122026/11/abc?FileName=abc.pdf"


@pytest.fixture(autouse=True)
def partner_address(monkeypatch):
    """The real address is a secret (PARTNER_URL); these tests use a made-up one."""
    monkeypatch.setenv("PARTNER_URL", BASE)
    monkeypatch.setattr(PartnerConnector, "base_url", BASE)


def card(tid):
    return f'<a class="tc-title" href="/Indian-Tenders/TenderNotice/{tid}/ab12cd">x</a>'


def notice(rows, kind="Gem"):
    cells = "".join(f'<div class="ai-sum-row"><span class="ai-sum-lbl">{k}</span>'
                    f'<span class="ai-sum-val">{v}</span></div>' for k, v in rows.items())
    # The overview box, the page's JSON-LD and its documents list, as on the live site.
    overview = "".join(f'<div class="sg-cell"><div class="sg-lbl">{k}</div>'
                       f'<div class="sg-val">{v}</div></div>'
                       for k, v in (("Bidding Type", "Reverse Auction"),
                                    ("EMD Exemption", "Available"), ("Quantity", "1,200")))
    ld = ('<script type="application/ld+json">{"@type": "Dataset", "additionalProperty":'
          ' [{"name": "Tender Category", "value": "Goods"}]}</script>')
    docs = ('<div class="docs-list"><div class="doc-meta"><h4>bid.pdf</h4></div>'
            '<div class="doc-meta"><h4>boq.xlsx</h4></div></div>'
            f"<script>var files = [];files.push('https://files.example{FILE}');"
            "files.push('https://files.example/tenderdocuments/122026/11/abc?FileName=boq.xlsx');"
            "</script>")
    return (f'{cells}<div class="ks-cell"><div class="ks-lbl">Tender Type</div>'
            f'<div class="ks-val green"> <span>{kind}</span> </div></div>{overview}{ld}{docs}')


VHF = {"Authority Name": "Indian Air Force", "Work Description": "Digital VHF transceiver",
       "Tender No": "GEM/2026/B/8238616", "City": "Dibrugarh", "State": "Assam",
       "Publish Date": "18 Dec 2026", "Submission Date": "21 Dec 2099",
       "Tender Value": "8.44 Lakhs", "EMD": "21123", "Open Date": "22 Dec 2099",
       "Tender Fee": "1865"}
HELD = {**VHF, "Tender No": "GEM/2026/B/1000001", "Work Description": "Office chairs"}
KERALA = {**VHF, "Tender No": "TN-6/2026-27/22", "Work Description": "School repairs"}
# About one notice in seven has no summary rows; its JSON-LD and key figures remain.
BARE = ('<script type="application/ld+json">{"@type": "Dataset", "name": "Solar plant &amp; road",'
        ' "datePublished": "Dec 19, 2026", "expires": "Dec 28, 2099", "spatialCoverage":'
        ' {"address": {"addressLocality": "kanpur nagar", "addressRegion": "Uttar Pradesh"}}}'
        '</script><div class="ks-cell"><div class="ks-lbl">Tender Value</div>'
        '<div class="ks-val">8.45 Lakhs</div></div><div class="ks-cell">'
        '<div class="ks-lbl">Tender Type</div><div class="ks-val"><span>Gem</span></div></div>')


def site(requested):
    n = "/Indian-Tenders/TenderNotice/"
    today, tomorrow, after = (f"{today_ist() + timedelta(days=i):%d/%m/%Y}" for i in range(3))
    # (closing date, page, order) -> rows of the search's answer; anything else is empty.
    # Today holds more than REACHABLE (patched to 2), so bid 6 shows only in another order.
    search = {(today, "1", ""): card(1) + card(2) + card(3) + card(1),
              (today, "2", ""): card(3) + card(4),           # 3 again: results shifted
              (today, "1", "TenderValue-D"): card(6) + card(4),
              (tomorrow, "1", ""): card(5),
              # No match: the search drops its filters and answers with everything.
              (after, "1", ""): card(9)}
    totals = {today: 5, tomorrow: 1, after: 6_482_353}
    pages = {"/robots.txt": "User-agent: *\nAllow: /",
             n + "1/ab12cd": notice(VHF), n + "2/ab12cd": notice(KERALA, "Online"),
             n + "4/ab12cd": notice(HELD), n + "5/ab12cd": BARE,
             n + "6/ab12cd": notice({**VHF, "Tender No": "GEM/2026/B/6"}),
             n + "9/ab12cd": notice({**VHF, "Tender No": "GEM/2019/B/9"})}

    def handle(req):
        requested.append(req.url.path)
        if req.url.path == SEARCH:
            assert req.method == "POST"
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            assert form["keyword"] == "Bids Are invited for"
            assert form["FilterDueDateFrom"] == form["FilterDueDateTo"]
            day = form["FilterDueDateFrom"]
            rows = search.get((day, form["Page"], form.get("FilterOrderBy", "")), "")
            total = totals.get(day, 0) if form["Page"] == "1" else 0
            return httpx.Response(200, text=json.dumps({"result": rows, "lcount": total}))
        body = pages.get(req.url.path)
        return httpx.Response(200 if body else 404, text=body or "")
    return httpx.Client(transport=httpx.MockTransport(handle))


def test_rupees():
    assert rupees("8.44 Lakhs") == 844000 and rupees("1.2 Crore") == 12000000
    assert rupees("45,000") == 45000
    assert rupees("Ref. Documents") is None and rupees("0.0") is None and rupees("") is None


def test_stores_gem_bids_links_our_own_and_never_links_out(session_factory, monkeypatch):
    # Rows written one at a time, so a page boundary falls mid-transaction.
    monkeypatch.setattr("app.connectors.base.UPSERT_BATCH", 1)
    monkeypatch.setattr(partner, "DAYS_AHEAD", 5)
    monkeypatch.setattr(partner, "REACHABLE", 2)
    with session_factory() as db:
        td = Source(name="GeM Partner", base_url=BASE, license="owner-permission")
        gem = Source(name="GeM", base_url="https://bidplus.gem.gov.in", license="p")
        db.add_all([td, gem]); db.flush()
        db.add(Tender(source_id=td.id, external_ref="3", title="Old", source_url="u",
                      raw_payload={"v": FIELDS}))
        # Saved by an earlier version, without the newer details: read again once.
        db.add(Tender(source_id=td.id, external_ref="1", title="VHF", source_url="u",
                      raw_payload={"reference_no": "GEM/2026/B/8238616"}))
        own = Tender(source_id=gem.id, external_ref="GEM/2026/B/1000001", title="Chairs",
                     source_url="g")
        db.add(own); db.commit()
        own_id, gem_id = own.id, gem.id

    requested = []
    conn = PartnerConnector(session_factory=session_factory, client=site(requested))
    conn.rate_limit_seconds = 0
    summary = conn.run()
    assert summary.status == "ok", summary.message
    assert summary.new == 3                                  # 4, 5 and 6; 1 updated

    notices = sorted(p for p in requested if "TenderNotice" in p)
    assert notices == [f"/Indian-Tenders/TenderNotice/{i}/ab12cd" for i in (1, 2, 4, 5, 6)]  # never 9

    with session_factory() as db:
        t = db.query(Tender).filter_by(external_ref="1").one()
        assert t.organization == "Indian Air Force" and t.duplicate_of is None
        assert t.estimated_value == 844000 and str(t.deadline) == "2099-12-21"
        assert t.raw_payload["reference_no"] == "GEM/2026/B/8238616"
        assert t.raw_payload["emd_amount"] == 21123 and "|Assam|" in t.states
        facts = dict((label, value) for label, value, _ in tender_facts(t))
        assert facts["Quantity"] == "1,200" and facts["Category"] == "Goods"
        assert facts["Bid type"] == "Reverse Auction" and facts["Bids opened at"] == "22 Dec 2099"
        assert facts["EMD exemption"] == "Available" and facts["Document fee"] == "Rs 1,865"
        assert facts["Attached documents"] == "bid.pdf, boq.xlsx"
        assert t.raw_payload["files"][0] == FILE and len(t.raw_payload["files"]) == 2
        assert db.query(Tender).filter_by(external_ref="2").count() == 0   # not GeM
        assert db.query(Tender).filter_by(external_ref="4").one().duplicate_of == own_id
        bare = db.query(Tender).filter_by(external_ref="5").one()
        assert bare.title == "Solar plant & road" and bare.duplicate_of is None
        assert bare.estimated_value == 845000 and "|Uttar Pradesh|" in bare.states
        tid = t.id

    from app.api import app, get_db
    app.dependency_overrides[get_db] = lambda: session_factory()
    try:
        client = TestClient(app)
        html = client.get(f"/t/{tid}").text
        # The JSON API too: one row, the list, and the list's newest-first sort.
        api = [client.get(f"/tenders/{tid}").text,
               client.get("/tenders", params={"sort": "first_seen_at"}).text]
        # Every public page that names portals: the partner's name is on none of them.
        public = [html, *api, client.get("/sources").text, client.get("/browse").text,
                  client.get("/").text]
        as_gem = client.get("/tenders", params={"source_id": gem_id}).json()["items"]
    finally:
        app.dependency_overrides.clear()
    assert "Digital VHF transceiver" in html and "partner.example" not in html
    assert "View on portal" not in html
    assert "Digital VHF transceiver" in api[0] and "Digital VHF transceiver" in api[1]
    assert not any("partner.example" in a or "TenderNotice" in a for a in api)
    assert not any("partner.example" in p or "GeM Partner" in p for p in public)
    # It shows as GeM, under the GeM bid number, and the GeM filter includes it.
    assert facts["Source"] == "GeM" and facts["Tender ID"] == "GEM/2026/B/8238616"
    assert "GEM/2026/B/8238616" in [r["external_ref"] for r in as_gem]

    # A second run reads the search and only the one notice that is not a GeM bid.
    requested.clear()
    conn.run()
    assert [p for p in requested if "TenderNotice" in p] == ["/Indian-Tenders/TenderNotice/2/ab12cd"]


def test_eases_off_when_the_site_answers_slowly(monkeypatch):
    monkeypatch.setattr(partner, "SLOW", -1)          # every answer counts as slow
    monkeypatch.setattr(partner, "SLOWEST", 0.03)
    conn = PartnerConnector(session_factory=None, client=site([]))
    conn.rate_limit_seconds = 0.01
    conn.get(BASE + "/robots.txt")
    assert conn.rate_limit_seconds == 0.02
    conn.get(BASE + "/robots.txt")
    conn.get(BASE + "/robots.txt")
    assert conn.rate_limit_seconds == 0.03                 # never past SLOWEST


def test_the_pace_recovers_once_the_site_answers_well(monkeypatch):
    """Three slow answers held the whole run of 21 Dec 2026 at 9 bids a minute."""
    monkeypatch.setattr(partner, "RECOVER", 3)
    codes = [503, 200] + [200] * 20
    conn = PartnerConnector(session_factory=None, client=httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(codes.pop(0)))))
    conn.rate_limit_seconds = 0.01
    conn.get(BASE + "/a")                                  # refused once, then answered
    assert conn.rate_limit_seconds == 0.02
    for _ in range(2):
        conn.get(BASE + "/a")
    assert conn.rate_limit_seconds == 0.02                 # not yet
    for _ in range(7):
        conn.get(BASE + "/a")
    assert conn.rate_limit_seconds == 0.01                 # back, and never faster


def test_one_busy_moment_slows_the_pace_once():
    conn = PartnerConnector(session_factory=None, client=site([]))
    before = time.perf_counter()                           # the clock the connector times requests with
    for _ in range(8):                                     # eight requests under way together
        conn._ease(before, busy=True)
    assert conn.rate_limit_seconds == 0.5
    conn._ease(time.perf_counter(), busy=True)             # a later one is a new sign
    assert conn.rate_limit_seconds == 1.0


def test_a_coarse_clock_does_not_turn_one_hiccup_into_many(monkeypatch):
    """Windows' time.monotonic() moves in ~16 ms steps: requests started in the step of
    a slowdown must still count as that one busy moment. Here no clock moves at all."""
    monkeypatch.setattr(partner.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(partner.time, "perf_counter", lambda: 1000.0)
    conn = PartnerConnector(session_factory=None, client=site([]))
    for _ in range(8):                                     # eight requests in the tick of the slowdown
        conn._ease(1000.0, busy=True)
    assert conn.rate_limit_seconds == 0.5


def test_one_unreachable_notice_does_not_end_the_run(monkeypatch):
    def handle(req):
        if req.url.path == "/bad":
            raise httpx.ConnectError("dropped", request=req)
        return httpx.Response(200, text=notice(VHF))
    conn = PartnerConnector(session_factory=None,
                            client=httpx.Client(transport=httpx.MockTransport(handle)))
    conn.rate_limit_seconds = 0
    assert conn._read_notice("1", "/bad") is None
    assert conn._read_notice("2", "/good")["id"] == "2"


def test_waiting_for_our_own_pace_is_not_a_slow_site(monkeypatch):
    """Two threads sharing a pace wait for each other; on 21 Dec 2026 that wait was
    read as a slow site and slowed the run to a crawl."""
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(partner, "SLOW", 0.15)
    conn = PartnerConnector(session_factory=None, client=site([]))
    conn.rate_limit_seconds = 0.1
    with ThreadPoolExecutor(4) as pool:             # each waits up to 0.4 s for its turn
        list(pool.map(lambda _: conn.get(BASE + "/robots.txt"), range(8)))
    assert conn.rate_limit_seconds == 0.1


def test_the_partner_is_named_nowhere_in_the_repository():
    """Its contract keeps it unnamed: the address lives only in PARTNER_URL (a
    secret, in .env here). Checked against every tracked file, when it is set."""
    hosts = [u.split("//")[-1].split("/")[0].removeprefix("www.")
             for u in (REAL_URL, REAL_FILES_URL) if u]
    if not hosts:
        pytest.skip("PARTNER_URL is not set here")
    for host in hosts:
        word = host.split(".")[0]
        hits = subprocess.run(["git", "grep", "-il", word], capture_output=True, text=True).stdout
        assert hits == "", host


def test_bid_document_is_served_from_our_site(session_factory, monkeypatch):
    """A partner bid's own PDF downloads through /t/<id>/document, for signed-in
    visitors only; the file server's address is never on the page."""
    from app import web
    from app.api import app, get_db
    monkeypatch.setenv("PARTNER_FILES_URL", "https://files.example")
    monkeypatch.setenv("CONTACT_EMAIL", "ops@tenders.test")
    fetched = []

    def files(req):
        fetched.append(str(req.url))
        if req.url.params.get("FileName") == "html.pdf":
            return httpx.Response(200, text="<html>form</html>")
        return httpx.Response(200, content=b"%PDF-1.4 bid")
    monkeypatch.setattr(web, "_files_client", httpx.Client(transport=httpx.MockTransport(files)))

    with session_factory() as db:
        td = Source(name="GeM Partner", base_url=BASE, license="owner-permission")
        db.add(td); db.flush()
        rows = [Tender(source_id=td.id, external_ref=str(i), title=f"Bid {i}", source_url="u",
                       deadline=today_ist() + timedelta(days=5),
                       raw_payload={"reference_no": "GEM/2026/B/8378763", "files": f})
                for i, f in enumerate(([FILE], ["https://evil.example/x"],
                                       ["/tenderdocuments/1/2?FileName=html.pdf"]))]
        db.add_all(rows); db.commit()
        good, evil, html_file = (r.id for r in rows)

    app.dependency_overrides[get_db] = lambda: session_factory()
    try:
        client = TestClient(app)
        page = client.get(f"/t/{good}").text
        assert f"/t/{good}/document" not in page and "Sign in to download" in page
        assert client.get(f"/t/{good}/document", follow_redirects=False).status_code == 303
        client.post("/auth/signup", json={"email": "pdf@example.invalid",
                                          "password": "coconut-husk-2026"})
        page = client.get(f"/t/{good}").text
        pdf = client.get(f"/t/{good}/document")
        bad = client.get(f"/t/{evil}/document")
        not_pdf = client.get(f"/t/{html_file}/document")
    finally:
        app.dependency_overrides.clear()
    assert f'href="/t/{good}/document"' in page and "files.example" not in page
    assert pdf.status_code == 200 and pdf.content == b"%PDF-1.4 bid"
    assert pdf.headers["content-type"] == "application/pdf"
    assert 'filename="GEM_2026_B_8378763.pdf"' in pdf.headers["content-disposition"]
    assert fetched[0] == "https://files.example" + FILE
    assert bad.status_code == 404 and not any("evil" in u for u in fetched)
    assert not_pdf.status_code == 502


# ---- EMD and value read from the bid document when the notice has none ----

RA_SHEET = "/tenderdocuments/122026/11/abc-uuid?FileName=abc-uuid.pdf"
RA_BID = "/tenderdocuments/122026/11/abc?FileName=10185268.pdf"
NO_FIGURES = {**VHF, "Tender Value": "Ref. Documents", "EMD": "Ref. Documents"}


def doc_site(notice_rows, files, pdfs, requested):
    """One notice (id 7) and a file server answering `pdfs` by path."""
    page = notice(notice_rows).replace(f"files.push('https://files.example{FILE}');",
                                       "".join(f"files.push('https://files.example{f}');"
                                               for f in files))

    def handle(req):
        requested.append(str(req.url))
        if req.url.host == "files.example":
            return pdfs.get(req.url.path + "?" + req.url.query.decode()) or httpx.Response(404)
        if req.url.path == SEARCH:
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            rows = card(7) if form["Page"] == "1" else ""
            return httpx.Response(200, text=json.dumps({"result": rows, "lcount": 1}))
        body = {"/robots.txt": "User-agent: *\nAllow: /",
                "/Indian-Tenders/TenderNotice/7/ab12cd": page}.get(req.url.path)
        return httpx.Response(200 if body else 404, text=body or "")
    return httpx.Client(transport=httpx.MockTransport(handle))


def run_doc(session_factory, monkeypatch, notice_rows, files, pdfs, files_url="https://files.example"):
    monkeypatch.setattr(partner, "DAYS_AHEAD", 1)
    monkeypatch.setenv("PARTNER_FILES_URL", files_url)
    monkeypatch.setattr(partner, "load_approved_sources",
                        lambda: {"files.example": {}, "partner.example": {}})
    with session_factory() as db:
        db.add(Source(name="GeM Partner", base_url=BASE, license="owner-permission")); db.commit()
    requested = []
    conn = PartnerConnector(session_factory=session_factory,
                            client=doc_site(notice_rows, files, pdfs, requested))
    conn.rate_limit_seconds = 0
    summary = conn.run()
    assert summary.status == "ok", summary.message
    with session_factory() as db:
        t = db.query(Tender).filter_by(external_ref="7").one()
        return t.raw_payload, t.estimated_value, requested, dict(
            (a, b) for a, b, _ in tender_facts(t))


def pdf_at(path, *lines):
    from tests.pdfmaker import make_pdf
    return {path: httpx.Response(200, content=make_pdf(list(lines)))}


def test_reverse_auction_bid_reads_its_second_file_and_fills_the_figures(session_factory, monkeypatch):
    pdfs = {**pdf_at(RA_BID, "EMD Detail", "EMD Amount 18000", "/ePBG Detail",
                     "Estimated Bid Value 250000"),
            **pdf_at(RA_SHEET, "RA Number: GEM/2026/R/1")}
    raw, value, requested, facts = run_doc(session_factory, monkeypatch, NO_FIGURES,
                                           [RA_SHEET, RA_BID], pdfs)
    assert raw["emd_amount"] == 18000 and value == 250000 and raw["bid_doc_read"]
    assert [u for u in requested if "files.example" in u] == ["https://files.example" + RA_BID]
    assert facts["EMD (bid security)"] == "Rs 18,000"


def test_required_no_is_stored_and_shown_as_not_required(session_factory, monkeypatch):
    pdfs = pdf_at(RA_BID, "EMD Detail", "/Required No", "/ePBG Detail", "/Required Yes")
    raw, value, _, facts = run_doc(session_factory, monkeypatch, NO_FIGURES, [RA_SHEET, RA_BID], pdfs)
    assert raw["emd_required"] is False and not raw["emd_amount"] and value is None
    assert facts["EMD (bid security)"] == "Not required"
    assert facts["Estimated value"] == "not stated in the bid document"


def test_notice_figures_win_over_the_document_and_it_is_not_even_fetched(session_factory, monkeypatch):
    pdfs = pdf_at(RA_BID, "EMD Amount 99999", "Estimated Bid Value 777777")
    raw, value, requested, _ = run_doc(session_factory, monkeypatch, VHF, [RA_SHEET, RA_BID], pdfs)
    assert raw["emd_amount"] == 21123 and value == 844000
    assert not any("files.example" in u for u in requested)


def test_a_figure_the_notice_has_stays_while_the_missing_one_is_filled(session_factory, monkeypatch):
    pdfs = pdf_at(RA_BID, "EMD Amount 99999", "Estimated Bid Value 777777")
    raw, value, _, _ = run_doc(session_factory, monkeypatch, {**VHF, "Tender Value": "Ref. Documents"},
                               [RA_SHEET, RA_BID], pdfs)
    assert raw["emd_amount"] == 21123 and value == 777777


def test_a_broken_or_odd_document_still_stores_the_bid(session_factory, monkeypatch):
    for answer in (httpx.Response(200, content=b"<html>form</html>"),
                   httpx.Response(200, content=b"%PDF-1.4 garbage"),
                   httpx.Response(200, content=b"%PDF" + b"0" * (partner.PDF_MAX + 1)),
                   httpx.Response(404)):
        with session_factory() as db:
            db.query(Tender).delete(); db.query(Source).delete(); db.commit()
        raw, value, _, _ = run_doc(session_factory, monkeypatch, NO_FIGURES, [RA_SHEET, RA_BID], {RA_BID: answer})
        assert raw["reference_no"] == "GEM/2026/B/8238616" and value is None
        assert not raw["emd_amount"]


def test_no_files_url_or_unapproved_file_server_means_no_download(session_factory, monkeypatch):
    for url in ("", "https://elsewhere.example"):
        with session_factory() as db:
            db.query(Tender).delete(); db.query(Source).delete(); db.commit()
        _, _, requested, _ = run_doc(session_factory, monkeypatch, NO_FIGURES, [RA_SHEET, RA_BID],
                                     pdf_at(RA_BID, "EMD Amount 18000"), files_url=url)
        assert not any(u.startswith("https://files.example") or "elsewhere" in u for u in requested)


def test_bid_document_path_picks_the_real_document():
    ra = {"bid_type": "Reverse Auction", "files": [RA_SHEET, RA_BID]}
    assert partner.bid_document_path(ra) == RA_BID
    # An ordinary bid keeps its first file even when a later one is named by digits.
    assert partner.bid_document_path({**ra, "bid_type": "Open"}) == RA_SHEET
    # A reverse auction with only its RA sheet has no bid document to offer.
    assert partner.bid_document_path({**ra, "files": [RA_SHEET]}) is None
    assert partner.bid_document_path({**ra, "files": [RA_SHEET, "/tenderdocuments/1?FileName=boq.pdf"]}) is None
    assert partner.bid_document_path({**ra, "files": [RA_SHEET, "/tenderdocuments/1?FileName=1.pdf@x"]}) is None
    assert partner.bid_document_path({"files": ["https://evil.example/x"]}) is None
    assert partner.bid_document_path({"files": ["/tenderdocuments/../x"]}) is None


def test_a_wrong_file_is_never_read_or_served(session_factory, monkeypatch):
    from app import web
    from app.api import app, get_db
    ref = "GEM/2026/B/8238616"
    sheet = pdf_at(RA_BID, "RA Number: GEM/2026/R/1", ref)[RA_BID]
    other = pdf_at(RA_BID, "EMD Amount 18000", "Some other bid GEM/2026/B/1 " + "text " * 40)[RA_BID]
    for bad in (sheet, other):
        with session_factory() as db:
            db.query(Tender).delete(); db.query(Source).delete(); db.commit()
        raw, _, _, _ = run_doc(session_factory, monkeypatch, NO_FIGURES, [RA_SHEET, RA_BID], {RA_BID: bad})
        assert not raw["emd_amount"] and "bid_doc_read" not in raw
    # The same checks guard the download.
    monkeypatch.setenv("PARTNER_FILES_URL", "https://files.example")
    monkeypatch.setenv("CONTACT_EMAIL", "ops@tenders.test")
    served = {"sheet": sheet, "other": other,
              "good": pdf_at(RA_BID, ref, "EMD Amount 18000")[RA_BID]}
    monkeypatch.setattr(web, "_files_client", httpx.Client(transport=httpx.MockTransport(
        lambda req: served[req.url.params["FileName"].removesuffix(".pdf")])))
    with session_factory() as db:
        db.query(Tender).delete(); db.commit()
        src = db.query(Source).one()
        rows = [Tender(source_id=src.id, external_ref=k, title=k, source_url="u",
                       deadline=today_ist() + timedelta(days=5),
                       raw_payload={"reference_no": ref, "files": [f"/tenderdocuments/1/2?FileName={k}.pdf"]})
                for k in served]
        db.add_all(rows); db.commit()
        ids = {r.external_ref: r.id for r in rows}
    app.dependency_overrides[get_db] = lambda: session_factory()
    try:
        client = TestClient(app)
        client.post("/auth/signup", json={"email": "wrong@example.invalid",
                                          "password": "coconut-husk-2026"})
        got = {k: client.get(f"/t/{i}/document").status_code for k, i in ids.items()}
    finally:
        app.dependency_overrides.clear()
    assert got == {"sheet": 502, "other": 502, "good": 200}
