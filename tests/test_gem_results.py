from datetime import date
from pathlib import Path

from app.connectors.gem_results import parse_result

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
