"""The Competitors page while the section is being built: what it will show,
and the kinds of work, each opening its open tenders. It must carry no bid data
(CONTRACT.md keeps bid history to the tender page's panel)."""
import re

from fastapi.testclient import TestClient

from app.api import app, get_db
from app.web import WORKS


def _page():
    r = TestClient(app).get("/competitors")
    assert r.status_code == 200
    return r.text


def test_competitors_page_opens_for_everyone():
    html = _page()
    assert "<title>Competitors | Tenderleo</title>" in html
    assert "Know who you are bidding against</h1>" in html
    assert html.count(">Coming soon<") == 4          # the banner and the three cards
    for h in ("By work</h2>", "Biggest bidders</h2>", "Top companies in your work",
              "Who won tenders like yours", "Look up a company"):
        assert h in html, h


def test_every_kind_of_work_opens_its_open_tenders():
    html = _page()
    tiles = re.findall(r'<li><a href="/browse\?q=([^"]+)">', html)
    assert len(tiles) == len(WORKS) == 12
    for hi, en, q, _d in WORKS:
        assert f"<span lang=hi>{hi}</span><b>{en}</b>" in html, en


def test_hindi_only_on_the_work_tiles():
    html = _page()
    body = html[html.index("<section class=cp>"):html.index("</section>\n\n</div></section>")]
    tiles = body[body.index("<ul class=cpworks>"):body.index("</ul>")]
    outside = body.replace(tiles, "")
    assert not re.search("[ऀ-ॿ]", outside)
    nav = html[html.index('<nav aria-label="Main">'):html.index("</nav>")]
    assert not re.search("[ऀ-ॿ]", nav)


def test_no_bid_data_and_no_inline_styles():
    html = _page()
    page = html[html.index("<section class=cp>"):]
    assert " style=" not in page                     # the CSP drops inline styles
    assert "₹" not in page and "%" not in re.sub(r"<[^>]+>", "", page)  # no money, no win rates
    assert "past-bids" not in page and "bid_results" not in page


def test_the_home_page_by_work_tiles_are_unchanged(session_factory):
    """The landing's tiles now read the same list; nothing on them moved."""
    app.dependency_overrides[get_db] = lambda: session_factory()
    try:
        html = TestClient(app).get("/").text
    finally:
        app.dependency_overrides.clear()
    for hi, en, q, d in WORKS:
        assert f'href="/browse?q={q.replace(" ", "%20")}"><span class=lpw><span lang=hi>{hi}</span>' in html, en
        assert f'<path d="{d}"/></svg><b>{en}</b>' in html, en
