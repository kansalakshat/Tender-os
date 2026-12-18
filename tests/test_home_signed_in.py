"""The home page once you have a profile: today's numbers, the three orders of
top matches, bids, this week's deadlines, what would sharpen the matches, and
the buyers behind them."""
import re
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import web
from app.api import app, get_db
from app.models import Source, Tender, User, WishlistItem

from conftest import page_scripts

TODAY = date(2026, 12, 7)
CREDS = {"email": "home@example.invalid", "password": "coconut-husk-2026"}
PROFILE = {"name": "Rudansh Security", "sectors": ["manpower_security"],
           "keywords": ["security guard"], "states": ["Madhya Pradesh"], "min_lead_days": 0}


@pytest.fixture
def home(session_factory, monkeypatch):
    """A signed-in client with a profile, and tenders that match it."""
    monkeypatch.setattr(web, "today_ist", lambda: TODAY)
    monkeypatch.setattr("app.matching.today_ist", lambda: TODAY)
    with session_factory() as db:
        src = Source(name="GeM", base_url="https://gem.gov.in", license="p", robots_txt_allowed=True)
        db.add(src)
        db.flush()
        rows = [
            # ref, title, buyer, deadline in days, published days ago, value
            ("a", "Security guard services for 1 year at Indore office", "State Bank of India", 9, 0, 1_06_00_000),
            ("b", "Security guard manpower for hostel, Bhopal", "AIIMS Bhopal", 3, 1, 19_53_000),
            ("c", "Security guard and housekeeping, Gwalior", "N/A", 20, 2, None),
            ("d", "Security guard <script>alert(1)</script> Jabalpur", "KVS Jabalpur", 5, 0, 50_000),
            ("x", "Security guard services, closed already", "Old buyer", -2, 9, None),
        ]
        for ref, title, org, due, ago, value in rows:
            db.add(Tender(source_id=src.id, external_ref=ref, source_url="u" + ref, title=title,
                          organization=org, deadline=TODAY + timedelta(days=due),
                          published_date=TODAY - timedelta(days=ago), estimated_value=value,
                          raw_payload={"emd_amount": 50000} if ref == "a" else None))
        db.commit()
    app.dependency_overrides[get_db] = lambda: session_factory()
    c = TestClient(app)
    c.post("/auth/signup", json=CREDS)
    assert c.post("/companies", json=PROFILE).status_code == 201
    yield c, session_factory
    app.dependency_overrides.clear()


def _ids(session_factory):
    with session_factory() as db:
        return {t.external_ref: t.id for t in db.query(Tender)}


def _cards(html):
    return re.findall(r'<a class=hintitle href="/t/(\d+)">', html)


def test_hero_numbers_and_sections(home):
    c, _sf = home
    html = c.get("/").text
    assert "Rudansh Security</h1>" in html
    # a and d were published today; b yesterday
    assert "<b>2 new tenders</b> fit Rudansh Security today." in html
    # b (3 days) and d (5 days) close within a week; the closed one is gone
    assert "<b>2</b> of your matches close this week." in html
    for part in ("Today's top matches", "Bids in progress", "Your deadlines this week",
                 "Sharpen your matches", "Who is buying what you do"):
        assert part in html, part
    assert "closed already" not in html
    # titles are escaped, and the page carries no inline styles (the CSP drops them)
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert " style=" not in html.split("<main", 1)[1]
    # a placeholder buyer is not shown as a buyer
    assert ">N/A<" not in html and "State Bank of India</b>" in html
    assert "<p class=hinorg>Unnamed buyer</p>" in html
    assert any("data-save" in s for s in page_scripts(html))


def test_value_emd_and_deadline_on_a_card(home):
    c, sf = home
    html = c.get("/").text
    card = html[html.index(f'href="/t/{_ids(sf)["a"]}"'):]
    card = card[:card.index("</li>")]
    assert "₹1.06 Cr" in card and "EMD ₹50,000" in card and "Closes in 9 days" in card


def test_the_three_orders(home):
    c, sf = home
    ids = _ids(sf)
    soon = _cards(c.get("/?tab=soon").text)
    assert soon[:3] == [str(ids["b"]), str(ids["d"]), str(ids["a"])]
    new = _cards(c.get("/?tab=new").text)
    assert set(new) == {str(ids["a"]), str(ids["d"])}
    # an unknown tab is the default order, not an error
    r = c.get("/?tab=<x>")
    assert r.status_code == 200 and 'href="/?tab=fit#top" aria-current=true' in r.text


def test_no_new_matches_today_says_so(home, monkeypatch):
    c, _sf = home
    monkeypatch.setattr(web, "today_ist", lambda: TODAY + timedelta(days=1))
    monkeypatch.setattr("app.matching.today_ist", lambda: TODAY + timedelta(days=1))
    html = c.get("/?tab=new").text
    assert "No new matching tenders today yet." in html
    assert "None of today's new tenders match your answers yet." in html


def test_saves_bids_and_the_week(home):
    c, sf = home
    ids = _ids(sf)
    assert c.post(f"/wishlist/{ids['a']}").status_code == 200
    assert c.post(f"/participate/{ids['b']}").status_code == 200
    assert c.post(f"/wishlist/{ids['c']}").status_code == 200        # closes in 20 days
    html = c.get("/").text
    assert f'data-save="{ids["a"]}" aria-pressed="true"' in html
    assert f'data-save="{ids["d"]}" aria-pressed="false"' in html
    assert "<b>2 &middot; 1</b>" in html                             # two saved, one bid
    bids = html[html.index("id=hinbids"):html.index("id=hinweek")]
    assert "Bhopal" in bids and "Indore" not in bids
    week = html[html.index("id=hinweek"):html.index("id=hinsharp")]
    assert "(your bid)" in week and "Bhopal" in week                  # 3 days: in
    assert "Indore office" not in week                                # 9 days: next week
    assert "Gwalior" not in week


def test_week_strip_marks_only_this_weeks_deadlines(home):
    c, sf = home
    ids = _ids(sf)
    c.post(f"/wishlist/{ids['d']}")                                   # closes in 5 days
    html = c.get("/").text
    strip = html[html.index("<ol class=hinweek>"):html.index("</ol>", html.index("<ol class=hinweek>"))]
    days = re.findall(r'<li class="([^"]*)">', strip)
    assert days == ["today", "", "", "", "", "due", ""]


def test_sharpen_list_follows_the_answers(home, session_factory):
    c, _sf = home
    html = c.get("/").text
    assert "Next: Contract size and EMD budget." in html
    assert '<li class="done"><span aria-hidden=true>✓</span>What you do, where you work' in html
    assert 'href="/profile/documents"' in html


def test_empty_account_pieces(home, session_factory):
    c, _sf = home
    html = c.get("/").text
    assert "None yet. Open a tender and press" in html
    assert "Nothing you saved closes this week." in html


def test_short_money_and_greeting():
    assert web.short_money(1_06_00_000) == "₹1.06 Cr"
    assert web.short_money(19_53_000) == "₹19.53 L"
    assert web.short_money(50_000) == "₹50,000"
    for bad in (None, "", "abc", 0, -5):
        assert web.short_money(bad) == ""
    assert web._greeting(datetime(2026, 1, 1, 8)) == "Good morning"
    assert web._greeting(datetime(2026, 1, 1, 13)) == "Good afternoon"
    assert web._greeting(datetime(2026, 1, 1, 21)) == "Good evening"
    assert web._greeting(datetime(2026, 1, 1, 2)) == "Good evening"


def test_a_bad_emd_never_breaks_the_page(home):
    c, sf = home
    with sf() as db:
        t = db.get(Tender, _ids(sf)["a"])
        t.raw_payload = {"emd_amount": "NaN"}
        db.commit()
    from app import db as appdb, matching
    matching._DIGESTS.clear(); matching._CANDIDATES.clear(); appdb._SHARED.clear()
    html = c.get("/").text
    assert "EMD" not in html.split("Indore office", 1)[1].split("</li>", 1)[0]


def test_signed_out_and_no_profile_are_unchanged(home, session_factory):
    c, _sf = home
    assert "Today's top matches" not in TestClient(app).get("/").text
    other = TestClient(app)
    other.post("/auth/signup", json={"email": "new@example.invalid", "password": "coconut-husk-2026"})
    r = other.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/browse"


def test_menu_live_tenders_matches_and_more(home):
    """The header: Live Tenders first, then Matches (this page), Dashboard and
    About; Home is gone. More lists three features: Post a private tender and
    See private tenders open; Find a JV partner is not built yet, so it is
    marked Soon and leads nowhere."""
    c, _sf = home
    html = c.get("/").text
    nav = html[html.index('<nav aria-label="Main">'):html.index("</nav>")]
    assert re.findall(r'href="([^"]+)"', nav) == ["/browse", "/matches", "/dashboard", "/competitors", "/trends", "/about"]
    assert ">Home<" not in nav and "Live Tenders</a>" in nav
    # Competitors sits beside Dashboard and opens its own page
    assert '<a href="/competitors">Competitors</a>' in nav
    assert nav.index("Dashboard</a>") < nav.index("Competitors") < nav.index("About</a>")
    more = html[html.index("<details class=more"):html.index("</details>")]
    for item in ("Post a private tender", "See private tenders", "Find a JV partner"):
        assert item in more, item
    assert more.count("<em>Soon</em>") == 1
    assert re.findall(r'href="([^"]+)"', more) == ["/private/post", "/browse?private=true"]
    js = "".join(page_scripts(html))
    assert "_path === '/'           ? '/matches'" in js and "[data-more]" in js
    # /matches opens this page; the full list stays one click away
    r = c.get("/matches", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "See all" in html and re.search(r'class=hinmore href="/c/\d+"', html)
