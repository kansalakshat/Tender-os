"""The signed-out landing page: its sign-up gate, the state picker beside the
map, the logo animation, and the /buyers state filter. The sections themselves
are covered in test_tenderleo.py."""
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import web
from app.api import app, get_db
from app.models import Source, Tender

TODAY = date(2026, 11, 18)


@pytest.fixture
def db_with_buyers(session_factory, monkeypatch):
    # One clock for the rows and for the pages that read them.
    monkeypatch.setattr(web, "today_ist", lambda: TODAY)
    soon = TODAY + timedelta(days=9)
    with session_factory() as db:
        cppp = Source(name="CPPP", base_url="https://eprocure.gov.in", license="p",
                      robots_txt_allowed=True)
        db.add(cppp)
        db.flush()
        rows = [
            ("g", "District Office Gwalior", "Hiring of vehicles", soon, None),
            ("p", "PWD Division Jaipur Rajasthan", "Road repair", soon, None),
            # one closed tender: counted in activity, not in "open"
            ("x", "Ministry of Railways", "Old works", TODAY - timedelta(days=3), TODAY),
            # a placeholder buyer is never listed, even under a state it names
            ("n", "N/A", "Road repair in Gwalior", soon, None),
        ]
        # weekly buckets: today and six days back share the last bar; seven
        # days back is the bar before; 55 days back is the first bar; 56 is out
        for i, back in enumerate((0, 6, 7, 55, 56)):
            rows.append((f"r{i}", "Ministry of Railways", f"Track work {i}", soon,
                         TODAY - timedelta(days=back)))
        for ref, org, title, deadline, pub in rows:
            db.add(Tender(source_id=cppp.id, external_ref=ref, source_url="u" + ref,
                          title=title, organization=org, deadline=deadline,
                          published_date=pub))
        db.commit()
    return session_factory


def test_buyer_activity_is_eight_seven_day_weeks(db_with_buyers):
    with db_with_buyers() as db:
        cards = web._buyer_cards(db, TODAY)
    rail = next(c for c in cards if c["name"] == "Ministry of Railways")
    assert rail["weeks"] == [1, 0, 0, 0, 0, 0, 1, 3]
    assert rail["open"] == 5                 # the closed tender is not open
    assert rail["latest"] == TODAY


def test_buyers_page_filters_by_state(db_with_buyers):
    app.dependency_overrides[get_db] = lambda: db_with_buyers()
    try:
        client = TestClient(app)
        mp = client.get("/buyers", params={"state": "Madhya Pradesh"}).text
        assert "District Office Gwalior" in mp and "PWD Division Jaipur" not in mp
        assert ">N/A<" not in mp
        assert "in Madhya Pradesh" in mp and "<option selected>Madhya Pradesh</option>" in mp
        # an unknown state is ignored, not an empty page
        every = client.get("/buyers", params={"state": "Atlantis"}).text
        assert "District Office Gwalior" in every and "PWD Division Jaipur" in every
    finally:
        app.dependency_overrides.clear()


def test_one_buyer_spelled_two_ways_is_one_buyer(db_with_buyers):
    """GeM writes "Ntpc Limited", the NTPC portals "NTPC Ltd." (app/names.py)."""
    with db_with_buyers() as db:
        src = db.query(Tender.source_id).first()[0]
        for ref, org in (("n1", "Ntpc Limited"), ("n2", "NTPC Ltd."), ("n3", "Ntpc Limited")):
            db.add(Tender(source_id=src, external_ref=ref, source_url="u" + ref, title="Coal " + ref,
                          organization=org, deadline=TODAY + timedelta(days=5)))
        db.commit()
    app.dependency_overrides[get_db] = lambda: db_with_buyers()
    try:
        client = TestClient(app)
        strip = dict(client.get("/buyers/strip").json())
        assert strip.get("NTPC Ltd.") == 3 and "Ntpc Limited" not in strip
        for spelling in ("NTPC Ltd.", "Ntpc Limited"):       # old links still work
            page = client.get("/buyer", params={"name": spelling}).text
            assert all(f"Coal n{i}" in page for i in (1, 2, 3))
            assert "Track work" not in page
    finally:
        app.dependency_overrides.clear()


STATIC = Path(__file__).parent.parent / "static"


def _home(db_with_buyers, monkeypatch):
    monkeypatch.setitem(web._env.globals, "demo_video", "")
    app.dependency_overrides[get_db] = lambda: db_with_buyers()
    try:
        return TestClient(app).get("/").text
    finally:
        app.dependency_overrides.clear()


def test_every_product_link_on_the_landing_asks_for_an_account(db_with_buyers, monkeypatch):
    """Signed out, a link into the product (Browse, Buyers) first asks for a free
    account; landing.js does that for every link and form marked data-gate.
    Signing up and signing in themselves are never gated."""
    html = _home(db_with_buyers, monkeypatch)
    page = html[html.index("class=lpbar"):html.index("<header")] + \
        html[html.index("<div class=lp>"):html.index("<dialog class=signpop id=gatepop")]
    # the map's own state links are gated by the script (they also drive the picker)
    page = re.sub(r"<svg class=indiamap.*?</svg>", "", page, flags=re.S)
    links = re.findall(r"<a\b[^>]*>", page)
    product = [a for a in links if re.search(r'href="/(browse|buyers)', a)]
    assert len(product) >= 20
    ungated = [a for a in product if "data-gate" not in a]
    assert not ungated, ungated
    assert not [a for a in links if re.search(r'href="/(signup|login)', a) and "data-gate" in a]
    # the search box is a form the gate catches too, and works without JavaScript
    assert '<form class=lpsearch action="/browse" method=get role=search data-gate>' in page
    # the dialog the script opens, and the sign-in link it points back at
    js = (STATIC / "js" / "landing.js").read_text(encoding="utf-8")
    for el in ("gatepop", "gateLogin", "lpmark"):
        assert f"getElementById('{el}')" in js and f"id={el}" in html
    assert "const next = encodeURIComponent(target(el));" in js
    assert "login.href = '/login?next=' + next;" in js and "signup.href = '/signup?next=' + next;" in js
    assert "id=gateSignup" in html
    # the page's own links into the map are gated by the script, after the picker
    assert "e.defaultPrevented" in js and "#states .indiamap a[href]" in js
    assert '<script defer src="/static/js/landing.js?v=' in html


def test_landing_has_no_inline_styles_and_its_pictures_exist(db_with_buyers, monkeypatch):
    """The site CSP drops inline style attributes, so the landing has none;
    its two pictures are real files served from /static."""
    html = _home(db_with_buyers, monkeypatch)
    lp = html[html.index("<div class=lp>"):]
    assert " style=" not in lp
    for pic in ("img/portal-mp.jpg", "img/tenderleo-seal.png"):
        assert (STATIC / pic).is_file(), pic
        assert f'src="/static/{pic}?v=' in lp
    # no em dashes (house style), and the demo button is the configured one
    assert "\u2014" not in lp and "&mdash;" not in lp
    assert f'href="{web._env.globals["demo"]}"' in lp


def test_logo_animation_only_runs_for_people_who_have_not_asked_for_less_motion():
    """The big logo and the stamps move only inside prefers-reduced-motion:
    no-preference; without JavaScript the logo simply shows (it is hidden only
    once landing.js has marked it ready)."""
    css = (STATIC / "css" / "site.css").read_text(encoding="utf-8")
    lp = css[css.index("/* --- landing (templates/home.html)"):]
    lp = lp[:lp.find("\n/* --- ", 1)] if "\n/* --- " in lp else lp   # the landing's rules only
    moving = lp[lp.index("@media (prefers-reduced-motion:no-preference){"):lp.index("@keyframes lpRise")]
    for rule in (".lpmark.lpready.lpon .lpmarkword span{animation:lpRise", ".lpworks .stamp{animation:lpUp"):
        assert rule in moving, rule
    outside = lp.replace(moving, "")
    assert "animation:" not in outside
    js = (STATIC / "js" / "landing.js").read_text(encoding="utf-8")
    assert "classList.add('lpready')" in js and "prefers-reduced-motion: reduce" in js
    # it plays again each time it comes back into view
    assert "classList.remove('lpon')" in js


def test_state_picker_fills_the_space_beside_the_map(session_factory, monkeypatch):
    """No open tender names a state (a national portal's only): a picker stands
    beside the map instead of an empty Top States list. Its links open Browse
    with filters Browse already reads."""
    monkeypatch.setattr(web, "today_ist", lambda: TODAY)
    with session_factory() as db:
        cppp = Source(name="CPPP", base_url="https://eprocure.gov.in", license="p",
                      robots_txt_allowed=True)
        db.add(cppp)
        db.flush()
        db.add(Tender(source_id=cppp.id, external_ref="r", source_url="ur", title="Track work",
                      organization="Ministry of Railways", deadline=TODAY + timedelta(days=9)))
        db.commit()
    html = _home(session_factory, monkeypatch)
    side = html[html.index("<div class=sxside id=sxside>"):html.index("id=work")]

    # the ids the script fills are the ones the page draws
    js = (STATIC / "js" / "indiamap.js").read_text(encoding="utf-8")
    for el in ("sxside", "sxname", "sxhint", "sxlinks", "sxall", "sxweek"):
        assert f"getElementById('{el}')" in js and f"id={el}" in html
    # before a pick: no state's links yet, and they open Browse without one
    assert "<ul class=sxlinks id=sxlinks hidden>" in side
    assert 'href="/browse?closing=7"' in side
    # six popular states, each a plain link to Browse that works without JavaScript
    assert side.count("class=sxchip data-gate href=") == 6
    assert 'href="/browse?state=Madhya%20Pradesh" data-state="Madhya Pradesh"' in side
    # the sign-up card goes where the header's button goes
    assert 'href="/signup">Get ranked matches</a>' in side
    # Browse reads both filters from its URL
    bjs = (STATIC / "js" / "browse.js").read_text(encoding="utf-8")
    assert "'state'" in bjs and "'closing'" in bjs


def test_landing_lists_top_states_when_tenders_name_them(db_with_buyers, monkeypatch):
    """With stored tender states the map's side shows Top States with counts,
    each a gated link to that state's tenders, and the picker is not drawn."""
    html = _home(db_with_buyers, monkeypatch)
    states = html[html.index("id=states"):html.index("id=work")]
    assert "<h3>Top States</h3>" in states and "id=sxside" not in states
    assert '<a data-gate href="/browse?state=Madhya%20Pradesh" data-state="Madhya Pradesh">' in states
    assert "<span>Madhya Pradesh</span><b>2</b>" in states


def test_landing_header_is_short_and_the_footer_follows_without_a_gap(db_with_buyers, monkeypatch):
    """The landing's header has only its two in-page links; the theme switch and
    the header's sign-up button are hidden there, and the page meets the footer
    with no band of background between them."""
    html = _home(db_with_buyers, monkeypatch)
    assert html.startswith("<!doctype html><html lang=en class=lphome>")
    nav = html[html.index('<nav aria-label="Main">'):html.index("</nav>")]
    assert re.findall(r'href="([^"]+)"', nav) == ["#what", "#how"]
    css = (STATIC / "css" / "site.css").read_text(encoding="utf-8")
    assert ".lphome main{padding-bottom:0}" in css
    assert ".lphome .top .tswitch,.lphome #me .btn{display:none}" in css
    # other pages keep the full menu
    app.dependency_overrides[get_db] = lambda: db_with_buyers()
    try:
        about = TestClient(app).get("/about").text
    finally:
        app.dependency_overrides.clear()
    assert "class=lphome" not in about
    nav = about[about.index('<nav aria-label="Main">'):about.index("</nav>")]
    assert re.findall(r'href="([^"]+)"', nav) == ["/browse", "/matches", "/dashboard", "/competitors", "/trends", "/about"]
    assert "Live Tenders</a>" in nav and "data-more" in about


def test_landing_footer_feature_list_stamps_and_map(db_with_buyers, monkeypatch):
    """The landing has its own footer (product links gated like the rest), the
    feature list follows the cards and marks the one in view, stamp text stays
    white on hover, and the map's outline glows."""
    html = _home(db_with_buyers, monkeypatch)
    foot = html[html.index('<footer class="foot lpfooter">'):html.index("</footer>")]
    for text in ("Find tenders", "Product", "Company", "Instagram @tender_leo",
                 "+91 89649 09090", "contact@tenderleo.com", "AI tender analysis"):
        assert text in foot, text
    gated = [a for a in re.findall(r"<a\b[^>]*>", foot) if re.search(r'href="/(browse|buyers)', a)]
    assert gated and all("data-gate" in a for a in gated)
    assert "<footer class=foot>" not in html          # the site footer is replaced, not doubled
    # the site footer is still there on other pages
    app.dependency_overrides[get_db] = lambda: db_with_buyers()
    try:
        assert "<footer class=foot>" in TestClient(app).get("/about").text
    finally:
        app.dependency_overrides.clear()
    # the feature list: one marked to start, the script moves the mark
    assert html.count('aria-current=true') == 1 and "id=lpfeatnav" in html
    js = (STATIC / "js" / "landing.js").read_text(encoding="utf-8")
    assert "getElementById('lpfeatnav')" in js and "setAttribute('aria-current', 'true')" in js
    css = (STATIC / "css" / "site.css").read_text(encoding="utf-8")
    assert "@media (min-width:56rem){.lpfeatnav{position:sticky;top:6rem}}" in css
    assert ".stamp,.stamp:hover,.stamp:focus-visible{color:#fff}" in css
    assert ".lp .sxmap .indiamap{filter:drop-shadow(" in css
