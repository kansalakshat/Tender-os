from datetime import date
from pathlib import Path

import httpx
from sqlalchemy import select

from app import gem_pace
from app.connectors import gem_results
from app.connectors.gem_results import awarded, fetch_results, parse_result
from app.models import BidResult

FIXTURE = Path(__file__).parent / "fixtures" / "gem_results" / "result_10256799.html"
URL = "https://bidplus.gem.gov.in/bidding/bid/getBidResultView/10256799"


def test_parses_the_saved_result_page():
    row = parse_result(FIXTURE.read_text(encoding="utf-8"), URL)
    assert row["bid_number"] == "GEM/2026/R/782534"
    assert row["buyer"] == "Directorate Of Elementary Education"
    assert row["department"] == "Elementary Education Department Haryana"
    assert row["quantity"] == 454 and row["bid_end_date"] == date(2026, 12, 7)
    assert row["item"].startswith("Whiteboard,Teacher table")
    assert [(b["rank"], b["seller"], b["price"]) for b in row["bidders"]] == [
        ("L1", "R.V.L. SALES PRIVATE LIMITED", 499289.0),
        ("L2", "ANMOL MERCHANTS", 500000.0),
        ("L3", "UNITY GOODS PRIVATE LIMITED", 535037.0),
    ]
    assert row["award_value"] == 499289.0 and row["result_url"] == URL
    assert "buyer@" not in repr(row) and "Buyer Officer" not in repr(row)


def test_not_a_result_page_is_none():
    assert parse_result("<html>nothing</html>", URL) is None


def test_reads_an_awarded_list_row():
    doc = {"b_id": [10256799], "b_bid_number": ["GEM/2026/R/782534"],
           "final_end_date_sort": ["2026-12-07T10:00:00Z"]}
    assert awarded(doc) == {"id": "10256799", "number": "GEM/2026/R/782534",
                            "end": date(2026, 12, 7)}
    assert awarded({"b_bid_number": ["x"]}) is None


class _Listing:
    """Stands in for the browser half: the awarded bids, page by page."""
    base_url = "https://bidplus.gem.gov.in"
    paths = ("/all-bids", gem_results.RESULT_PATH)

    def __init__(self, pages, hits):
        self._pages, self.hits = pages, hits
        self._client = httpx.Client(transport=httpx.MockTransport(self._serve))

    def _serve(self, request):
        self.hits.append(request.url.path)
        return httpx.Response(200, text=FIXTURE.read_text(encoding="utf-8"))

    def _approval(self): return {}
    def check_robots_allowed(self, paths): return True
    def pages(self, max_pages): yield from self._pages[:max_pages]
    def close(self): self._client.close()


def test_stores_each_result_once_and_purges_old_ones(session_factory, monkeypatch):
    for name in ("wait", "answered", "dropped"):
        monkeypatch.setattr(gem_pace, name, lambda: None)
    monkeypatch.setattr(gem_results, "STALE_PAGES", 1)
    fresh = {"id": "10256799", "number": "GEM/2026/R/782534", "end": date(2099, 1, 1)}
    with session_factory() as db:
        db.add(BidResult(bid_number="GEM/2020/B/1", item="old", bidders=[],
                         bid_end_date=date(2020, 1, 1), result_url="u"))
        db.commit()
    hits = []
    old_page = [{"id": "1", "number": "GEM/2020/B/9", "end": date(2020, 1, 1)}]
    counts = fetch_results(connector=_Listing([[fresh], old_page, [fresh]], hits),
                           session_factory=session_factory)
    assert hits == ["/bidding/bid/getBidResultView/10256799"]   # the old page stopped the walk
    assert counts["stored"] == 1 and counts["purged"] == 1
    with session_factory() as db:
        rows = db.execute(select(BidResult.bid_number, BidResult.award_value)).all()
    assert [(n, float(v)) for n, v in rows] == [("GEM/2026/R/782534", 499289.0)]

    hits.clear()                                    # held already: not asked again
    fetch_results(connector=_Listing([[fresh]], hits), session_factory=session_factory)
    assert hits == []
