"""The one-page portals (GePNIC and otherlists.py) and portal_watch.py. The GePNIC page
is hptenders.gov.in's home page as captured on 18 Dec 2026, its tables only; the other
parsers get cells copied from their pages the same day."""
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

import portal_watch
from app.connectors import REGISTRY
from app.connectors.base import load_approved_sources
from app.connectors.gepnic import (
    LATEST_ROWS,
    STATE_INSTANCES,
    BHELConnector,
    GePNICConnector,
    HPTendersConnector,
    parse_row,
    read_latest,
)
from app.connectors.otherlists import (
    OTHER_LISTS,
    APConnector,
    CochinShipyardConnector,
    IREDAConnector,
    ISROConnector,
    NTPCConnector,
    RVNLConnector,
    TelanganaConnector,
)
from app.models import Tender

FIXTURE = Path(__file__).parent / "fixtures" / "gepnic_hp_home.html"
ROW = parse_row(["Road repair", "NIT 7", "28-Dec-2099 05:00 PM", "29-Dec-2099 11:00 AM"])
key = GePNICConnector.row_key


def client():
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))


# ---- the page ----

@pytest.fixture(scope="module")
def browser_page():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser.new_page()
        browser.close()


def test_reads_the_tenders_and_not_the_corrigendums(browser_page):
    browser_page.set_content(FIXTURE.read_text(encoding="utf-8"))
    rows = [parse_row(c) for c in browser_page.evaluate(LATEST_ROWS)]
    assert len(rows) == 10                      # the page holds 10 corrigendums as well
    assert rows[0] == {
        "title": "Restoration of rain damages to LWSS Kalahod in Tehsil Sundernagar Distt. Mandi H.P.",
        "reference_no": "EE JSD SNR TA etender 2026-18779-99 dt. 17.12.2026",
        "closing": "28-Dec-2026 05:00 PM", "opening": "29-Dec-2026 11:00 AM",
        "deadline": "2026-12-28"}


def test_a_page_with_no_list_is_a_failure_not_an_empty_day():
    """The old page went dead and every portal logged "ok, 0 tenders" for weeks."""
    class Page:
        def goto(self, *a, **kw): pass
        def wait_for_function(self, *a, **kw): pass
        def evaluate(self, js): return []
    with pytest.raises(RuntimeError, match="no tenders"):
        read_latest(Page(), "https://hptenders.gov.in")


# ---- one row ----

def test_normalizes_a_row():
    rec = HPTendersConnector(client=client()).normalize(ROW)
    assert (rec.title, rec.deadline, rec.status) == ("Road repair", date(2099, 12, 28), "open")
    assert rec.organization is None             # the list does not say who is buying
    assert rec.published_date is None
    assert rec.source_url == "https://hptenders.gov.in/"


def test_a_companys_own_portal_names_the_buyer():
    assert BHELConnector(client=client()).normalize(ROW).organization == "Bharat Heavy Electricals Limited"


def test_an_extended_closing_date_is_the_same_tender():
    assert key(ROW) == key({**ROW, "closing": "30-Dec-2099 05:00 PM", "deadline": "2099-12-30"})
    # One reference number often covers many works.
    assert key(ROW) != key({**ROW, "title": "Bridge repair"})


# ---- the other one-page portals ----

def test_isro_row():
    row = ISROConnector.parse(["HS202600026401", "HSFC", "Fabrication of Test System",
                               "06-January-2027 11:00", "06-January-2027 11:05", "Tender Document"])
    rec = ISROConnector(client=client()).normalize(row)
    assert (rec.external_ref, rec.deadline) == ("HS202600026401", date(2027, 1, 6))
    assert (rec.organization, rec.department) == ("Indian Space Research Organisation", "HSFC")


def test_ntpc_row_links_to_its_notice_and_skips_gem_bids():
    raw = {"ref": "9900337324", "title": "WEIGHBRIDGES  AT NTPC BARH", "source": "Corporate Contracts",
           "close": "2027-01-05T15:00:00", "href": "/NITDetails/NITs/30616"}
    rec = NTPCConnector(client=client()).normalize(NTPCConnector.parse(raw))
    assert (rec.external_ref, rec.title, rec.deadline) == ("30616", "WEIGHBRIDGES AT NTPC BARH",
                                                          date(2027, 1, 5))
    assert rec.source_url == "https://ntpctender.ntpc.co.in/NITDetails/NITs/30616"
    assert NTPCConnector.parse({**raw, "ref": "GEM/2026/B/8367953"}) is None


def test_rvnl_row_reads_the_closing_date_past_its_hidden_sort_key():
    row = RVNLConnector.parse(["20260072", "RVNL/EL/WAT/02", "TRD modification works",
                               "202612152026-12-15", "22/12/2026", "", ""])
    assert (row["id"], row["deadline"]) == ("20260072", "2026-12-22")


def test_ap_row_moves_the_division_into_the_buyer():
    row = APConnector.parse({"id": "1015184", "closing": "24/12/2026 03:00 PM",
                             "ref": "NIT No. 661/DB/NMC/GEN/2026-27",
                             "text": "Supply of Electrical Man Power in Division No:Nellore Municipal Corporation."})
    assert row["title"] == "Supply of Electrical Man Power"
    assert row["organization"] == "Nellore Municipal Corporation"
    assert row["deadline"] == "2026-12-24"


def test_telangana_row_gets_the_year_the_page_leaves_out():
    raw = {"when": ["January", "7", "05:00 PM"], "id": "755350", "ref": "E1626O0245",
           "text": "Operation and Maintenance Contract in Division No:Corp-MP."}
    assert TelanganaConnector.parse(raw, date(2026, 12, 18))["deadline"] == "2027-01-07"
    assert TelanganaConnector.parse({**raw, "when": ["December", "10", ""]},
                                    date(2026, 12, 18))["deadline"] == "2026-12-10"



def test_cochin_shipyard_row_splits_the_run_together_date_and_skips_gem():
    row = CochinShipyardConnector.parse([["UCSL/MAT/PROJ/2026-27/2190 dt. 07.12.2026", ""],
                                         ["Procurement of Hooks", ""], ["21-12-20263:30 pm", ""],
                                         ["21-12-20264:00 pm", ""]])
    assert (row["title"], row["deadline"]) == ("Procurement of Hooks", "2026-12-21")
    assert CochinShipyardConnector.parse([["GEM/2026/B/8401217 Dt. 17.12.2026", ""],
                                          ["Aluminium plates", ""], ["28-12-2026 3:00 pm", ""],
                                          ["", ""]]) is None


def test_ireda_row_keeps_its_view_link():
    row = IREDAConnector.parse([["1", ""], ["Internal Audit", "/IredaWebPortal/tenders/view/5e17"],
                                ["NA", ""], ["14/12/2026 15:00 Hrs", ""], ["Download", ""]])
    assert (row["id"], row["deadline"]) == ("5e17", "2026-12-14")
    assert row["url"] == "https://www.ireda.in/IredaWebPortal/tenders/view/5e17"

# ---- which portals ----

def test_every_portal_is_registered_approved_and_scoped_to_its_one_page():
    approved = load_approved_sources()
    assert len(STATE_INSTANCES) == 45
    for source, host, _ in STATE_INSTANCES.values():
        assert REGISTRY[source].base_url == f"https://{host}"
        assert REGISTRY[source].paths == ("/",)
        assert approved[host]["paths"] == ["/"] and approved[host]["robots_verified_on"]
    for cls in OTHER_LISTS:
        assert REGISTRY[cls.source_name] is cls and cls.requires_browser
        assert approved[cls.base_url.removeprefix("https://")]["paths"] == list(cls.paths)


def test_an_unapproved_portal_does_not_run(session_factory):
    class UnverifiedState(GePNICConnector):
        source_name = "Some State"
        base_url = "https://someotherstate.gov.in"

    summary = UnverifiedState(session_factory=session_factory, client=client()).run()
    assert summary.status == "refused"
    assert "approved_sources.yaml" in summary.message


# ---- portal_watch.py ----

def test_the_watcher_stores_what_it_saw_once(session_factory, db, monkeypatch):
    class HP(HPTendersConnector):
        def __init__(self):
            super().__init__(session_factory=session_factory, client=client())

    portal = portal_watch.Portal(HP, {})
    closed = parse_row(["Old", "NIT 1", "01-Jan-2020 05:00 PM", ""])
    assert portal.add([ROW, closed]) == 1
    assert portal.add([ROW]) == 0               # seen already
    portal.store()
    assert db.execute(select(Tender.title, Tender.deadline)).all() == [("Road repair", date(2099, 12, 28))]
    assert portal.waiting == {}

    assert portal.add([parse_row(["Road repair", "NIT 7", "30-Dec-2099 05:00 PM", ""])]) == 1  # extended
    portal.store()
    db.expire_all()
    assert db.execute(select(Tender.deadline)).scalars().all() == [date(2099, 12, 30)]


def test_rows_that_could_not_be_stored_are_kept(monkeypatch):
    class Down(HPTendersConnector):
        def __init__(self): pass
        def close(self): pass
        def run(self):
            return type("S", (), {"status": "error"})()

    portal = portal_watch.Portal(Down, {})
    portal.add([ROW])
    portal.store()
    assert len(portal.waiting) == 1


def test_a_quiet_portal_is_visited_less_often():
    assert portal_watch.next_wait(3600, found=3) == portal_watch.SHORTEST
    assert portal_watch.next_wait(300, found=0) == 600
    assert portal_watch.next_wait(3600, found=0) == portal_watch.LONGEST
