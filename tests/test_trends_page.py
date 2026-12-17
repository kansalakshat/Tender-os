"""The Trends page: today's counts, the top tenders by their stated value, and
the busiest kinds of work and states this week, all from the tenders we hold."""
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import web
from app.api import app, get_db
from app.models import Source, Tender

TODAY = date(2026, 12, 9)            # a Wednesday


@pytest.fixture
def client(session_factory, monkeypatch):
    monkeypatch.setattr(web, "today_ist", lambda: TODAY)
    with session_factory() as db:
        src = Source(name="CPPP", base_url="https://eprocure.gov.in",
                     license="public-published", robots_txt_allowed=True)
        db.add(src)
        db.flush()
        def t(ref, title, pub, due, value=None, org="PWD", states=None):
            db.add(Tender(source_id=src.id, external_ref=ref, source_url="u" + ref, title=title,
                          organization=org, published_date=TODAY - timedelta(days=pub),
                          deadline=TODAY + timedelta(days=due), estimated_value=value,
                          states=states))
        t("a", "Road repair works in Alwar district, Rajasthan", 0, 5, 50_00_00_000, states="|Rajasthan|")
        t("b", "Road widening near Jaipur, Rajasthan", 0, 20, 12_00_00_000, states="|Rajasthan|")
        t("c", "Supply of computers for schools in Odisha", 1, 3, 80_00_000)
        t("d", "Solar street lights, Indore, Madhya Pradesh", 3, 30, None, states="|Madhya Pradesh|")
        t("e", "Road marking works, last week", 7, 10, 9_00_00_000, states="|Rajasthan|")
        t("f", "Old road tender, already closed", 2, -1, 99_00_00_000, states="|Rajasthan|")
        db.commit()
        ids = {x.external_ref: x.id for x in db.query(Tender)}
    from app import db as appdb
    appdb._SHARED.clear()
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app), ids
    app.dependency_overrides.clear()
    appdb._SHARED.clear()


def _text(html, start, end):
    i = html.index(start)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html[i:html.index(end, i)]))


def test_numbers(client):
    c, _ids = client
    html = c.get("/trends").text
    nums = _text(html, "<section class=trnums", "</section>")
    assert "New tenders today 2 1 more than last Wednesday" in nums   # a, b today; e a week ago
    assert "New this week 5 last 7 days" in nums                     # a b c d f (e is 7 days back)
    assert "Closing this week 2 next 7 days" in nums                 # a (5 days), c (3 days)
    assert "Busiest state this week Rajasthan 3 new" in nums         # a, b, f
    assert "Busiest work this week Road works" in nums


def test_top_tenders_two_lists_open_only(client):
    c, ids = client
    first = c.get("/trends").text
    top = first[first.index("<ol class=trlist>"):first.index("</ol>", first.index("<ol class=trlist>"))]
    assert re.findall(r'href="/t/(\d+)"', top) == [str(ids["a"]), str(ids["b"]), str(ids["c"])]
    assert "₹50.00 Cr" in top and "Closes in 5 days" in top
    assert str(ids["f"]) not in top                                   # closed: never listed
    soon = c.get("/trends?tab=closing").text
    top = soon[soon.index("<ol class=trlist>"):soon.index("</ol>", soon.index("<ol class=trlist>"))]
    assert re.findall(r'href="/t/(\d+)"', top) == [str(ids["a"]), str(ids["c"])]
    assert 'href="/trends?tab=closing#top" aria-current=true' in soon
    odd = c.get("/trends?tab=<script>")
    assert odd.status_code == 200 and 'href="/trends?tab=new#top" aria-current=true' in odd.text


def test_ticker_shows_the_day_and_date_and_top_trends(client):
    c, _ids = client
    html = c.get("/trends").text
    assert 'aria-label="Wednesday, 9 December 2026. Top trends"' in html
    run = html[html.index("<div class=trrun"):html.index("</div>", html.index("<div class=trrun"))]
    assert run.count("<b>Wednesday</b>9 December 2026") == 4 and "Top trends" in run
    css = open("static/css/site.css", encoding="utf-8").read()
    # the ticker moves only for visitors who have not asked for less motion
    assert "@media (prefers-reduced-motion:no-preference){\n  .trrun{animation:trticker" in css


def test_busiest_work_and_states_link_to_live_tenders(client):
    c, _ids = client
    html = c.get("/trends").text
    work = html[html.index("<ul class=trbars>"):html.index("</ul>", html.index("<ul class=trbars>"))]
    assert 'href="/browse?q=road"' in work.lower() and "<meter" in work
    states = html[html.index("<ol class=trstates>"):html.index("</ol>", html.index("<ol class=trstates>"))]
    assert 'href="/browse?state=Rajasthan"' in states


def test_no_inline_styles_and_menu(client):
    c, _ids = client
    html = c.get("/trends").text
    page = html[html.index("<section class=tr>"):]
    assert " style=" not in page                       # the CSP drops inline styles
    nav = html[html.index('<nav aria-label="Main">'):html.index("</nav>")]
    assert nav.index("Competitors</a>") < nav.index('<a href="/trends">Trends</a>') < nav.index("About</a>")


def test_an_empty_week_says_so(session_factory, monkeypatch):
    monkeypatch.setattr(web, "today_ist", lambda: TODAY)
    from app import db as appdb
    appdb._SHARED.clear()
    app.dependency_overrides[get_db] = lambda: session_factory()
    try:
        html = TestClient(app).get("/trends").text
        assert "No tender with a stated value came in this week yet." in html
        assert "No new tenders this week yet." in html and "No open tenders yet." in html
        assert TestClient(app).get("/trends?tab=closing").text.count(
            "No tender with a stated value closes in the next 7 days.") == 1
    finally:
        app.dependency_overrides.clear()
        appdb._SHARED.clear()
