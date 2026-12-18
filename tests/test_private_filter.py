"""Live Tenders: the "Private tenders only" box, and the More menu's "See
private tenders", which opens the same list with the box ticked.

Written before the code, as the specification of what must hold.
"""
import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import app, get_db
from app.models import Source, Tender, today_ist
from app.web import PRIVATE_SOURCE, clean_query

ROOT = Path(__file__).parent.parent


@pytest.fixture
def client(session_factory):
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app)
    app.dependency_overrides.clear()


def seed(sf, private=True):
    """Two public tenders, and (unless private=False) a private source with two
    open private tenders and one already closed."""
    s = sf()
    today = today_ist()
    gem = Source(name="GeM", base_url="https://gem.gov.in")
    s.add(gem)
    s.flush()
    s.add_all([
        Tender(source_id=gem.id, external_ref="GEM/1", title="Supply of office chairs",
               source_url="https://gem.gov.in/1", deadline=today + timedelta(days=5),
               states="|Madhya Pradesh|"),
        Tender(source_id=gem.id, external_ref="GEM/2", title="Security guards for a hospital",
               source_url="https://gem.gov.in/2", deadline=today + timedelta(days=9)),
    ])
    if private:
        pvt = Source(name=PRIVATE_SOURCE, base_url="https://www.tenderleo.com")
        s.add(pvt)
        s.flush()
        s.add_all([
            Tender(source_id=pvt.id, external_ref="PVT-1",
                   title="Security guards for our Indore warehouse",
                   organization="Shree Logistics Pvt Ltd", source_url="https://x/t/1",
                   deadline=today + timedelta(days=12), states="|Madhya Pradesh|"),
            Tender(source_id=pvt.id, external_ref="PVT-2", title="Cleaning staff for our plant",
                   organization="Kaveri Foods LLP", source_url="https://x/t/2",
                   deadline=today + timedelta(days=8), states="|Karnataka|"),
            Tender(source_id=pvt.id, external_ref="PVT-3", title="An old private tender",
                   source_url="https://x/t/3", deadline=today - timedelta(days=3)),
        ])
    s.commit()


def refs(r):
    assert r.status_code == 200, r.text
    return sorted(t["external_ref"] for t in r.json()["items"])


# ---- the API ------------------------------------------------------------------

def test_private_true_lists_only_private_tenders(client, session_factory):
    seed(session_factory)
    assert refs(client.get("/tenders?private=true")) == ["PVT-1", "PVT-2"]
    assert refs(client.get("/tenders?private=true&include_closed=true")) == [
        "PVT-1", "PVT-2", "PVT-3"]
    assert refs(client.get("/tenders")) == ["GEM/1", "GEM/2", "PVT-1", "PVT-2"]
    assert refs(client.get("/tenders?private=false")) == ["GEM/1", "GEM/2", "PVT-1", "PVT-2"]


def test_private_works_with_the_other_filters(client, session_factory):
    seed(session_factory)
    assert refs(client.get("/tenders?private=true&q=guards")) == ["PVT-1"]
    assert refs(client.get("/tenders?private=true&state=Madhya+Pradesh")) == ["PVT-1"]
    assert refs(client.get("/tenders?q=guards")) == ["GEM/2", "PVT-1"]


def test_no_private_source_yet_means_an_empty_list_not_an_error(client, session_factory):
    seed(session_factory, private=False)
    r = client.get("/tenders?private=true")
    assert r.status_code == 200 and r.json()["total"] == 0


def test_a_bad_private_value_is_refused(client, session_factory):
    seed(session_factory)
    assert client.get("/tenders?private=maybe").status_code == 422


# ---- the Live Tenders page --------------------------------------------------------

def test_the_box_sits_between_keyword_search_and_state(client, session_factory):
    seed(session_factory)
    html = client.get("/browse").text
    side = html[html.index("<form id=f"):html.index("</form>")]
    kw, box, state = (side.index("Keyword Search"), side.index("name=private"),
                      side.index("<span>State</span>"))
    assert kw < box < state
    assert "Private tenders only" in side
    assert "RFQs from companies and private buyers" in side
    assert 'style="' not in side


def test_the_box_shows_how_many_private_tenders_are_open(client, session_factory):
    seed(session_factory)
    html = client.get("/browse").text
    badge = re.search(r"<span class=b2pvn[^>]*>(\d+)</span>", html)
    assert badge and badge.group(1) == "2"          # the closed one is not counted


def test_no_count_badge_when_there_are_none(client, session_factory):
    seed(session_factory, private=False)
    html = client.get("/browse").text
    assert "name=private" in html and "b2pvn" not in html


def test_the_page_tells_the_script_which_source_is_private(client, session_factory):
    seed(session_factory)
    s = session_factory()
    pid = s.query(Source).filter_by(name=PRIVATE_SOURCE).one().id
    html = client.get("/browse").text
    assert f'data-private-source="{pid}"' in html


def test_the_script_sends_reads_and_shows_the_filter():
    js = (ROOT / "static" / "js" / "browse.js").read_text(encoding="utf-8")
    assert "p.set('private', 'true')" in js                 # sent to GET /tenders
    assert "u.get('private') === 'true'" in js              # read back from the address
    assert "'private tenders only'" in js                   # its chip
    assert "privateSource" in js                            # the tag on each private row


def test_saved_searches_keep_the_private_filter():
    assert "private=true" in clean_query("q=guards&private=true&junk=1")
    assert "junk" not in clean_query("q=guards&private=true&junk=1")


# ---- the More menu ---------------------------------------------------------------

def test_more_menu_see_private_tenders_opens_the_ticked_list(client, session_factory):
    html = client.get("/about").text
    item = re.search(r'<a class=moreitem href="([^"]+)">(?:(?!</a>).)*See private tenders.*?</a>',
                     html, re.S)
    assert item and item.group(1) == "/browse?private=true"
    assert "Soon" not in item.group(0)


# ---- the filter panel scrolls on its own -------------------------------------------

def test_filter_panel_scrolls_by_itself_on_wide_screens():
    css = (ROOT / "static" / "css" / "site.css").read_text(encoding="utf-8")
    rule = re.search(r"@media \(min-width:62rem\)\{\.b2side\{([^}]*)\}", css)
    assert rule, "the wide-screen rule for the filter panel"
    body = rule.group(1)
    for part in ("position:sticky", "overflow-y:auto", "max-height:calc(100vh",
                 "overscroll-behavior:contain"):
        assert part in body, part
