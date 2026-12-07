"""/t/{id}/past-bids: similar finished GeM bids, from hand-made BidResult rows."""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import app, get_db
from app.models import BidResult, Source, Tender


def bid(n, item, buyer="Ministry of Railways", end=date(2026, 11, 1), value=500000, bidders=None):
    return BidResult(
        bid_number=f"GEM/2026/B/{n}", item=item, buyer=buyer, bid_end_date=end,
        award_value=value, result_url=f"https://bidplus.gem.gov.in/x/{n}",
        bidders=bidders if bidders is not None else [
            {"rank": "L1", "seller": "Alpha Traders", "price": 480000.0},
            {"rank": "L2", "seller": "Beta <b>Co</b>", "price": 510000.0},
            {"rank": "L3", "seller": "Gamma Ltd", "price": None},
            {"rank": "L4", "seller": "Delta Ltd", "price": 600000.0},
        ])


@pytest.fixture
def client(session_factory):
    with session_factory() as db:
        src = Source(name="CPPP", base_url="https://eprocure.gov.in", license="x",
                     robots_txt_allowed=True)
        db.add(src)
        db.flush()
        db.add(Tender(source_id=src.id, external_ref="a", source_url="u",
                      title="Supply of laptop computers", organization="Ministry of Railways",
                      status="open"))
        db.add_all([bid(i, "Laptop Computer 15 inch", end=date(2026, 10, i)) for i in range(1, 8)]
                  + [bid(20, "Road roller")])
        db.commit()
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_shows_five_newest_similar_with_l1_to_l3(client):
    r = client.get("/t/1/past-bids")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    html = r.text
    assert html.count("<li class=row>") == 5
    assert "Road roller" not in html
    # newest first: Oct 7 before Oct 3, and Oct 1/2 cut off
    assert html.index("GEM/2026/B/7") < html.index("GEM/2026/B/3")
    assert "GEM/2026/B/2<" not in html
    assert "L1</b> Alpha Traders: Rs 4.80 lakh" in html
    assert "L3</b> Gamma Ltd" in html and "Delta" not in html
    assert "<b>Rs 5 lakh</b>" in html           # award value
    assert "Beta <b>Co</b>" not in html and "Beta &lt;b&gt;Co&lt;/b&gt;" in html  # autoescaped


def test_nothing_similar_is_empty_and_missing_tender_404(client):
    with client.app.dependency_overrides[get_db]() as db:
        db.add(Tender(source_id=1, external_ref="b", source_url="u2", title="Cement", status="open"))
        db.commit()
    assert client.get("/t/2/past-bids").text == ""
    assert client.get("/t/999/past-bids").status_code == 404


def test_older_closer_match_beats_many_recent_one_word_matches(client):
    with client.app.dependency_overrides[get_db]() as db:
        db.add(Tender(source_id=1, external_ref="c", source_url="u3",
                      title="Steel almirah cupboard", status="open"))
        db.add_all([bid(100 + i, "Steel table", buyer="Other", end=date(2026, 11, 20))
                    for i in range(120)])
        db.add(bid(999, "Steel almirah cupboard large", buyer="Other", end=date(2025, 1, 1)))
        db.commit()
        tid = db.scalar(select(Tender.id).where(Tender.external_ref == "c"))
    html = client.get(f"/t/{tid}/past-bids").text
    assert "GEM/2026/B/999<" in html
