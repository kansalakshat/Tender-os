"""GeM bid results (L1/L2/L3, award value) into `bid_results`. CONTRACT.md.

Owned by the `bids` worker. Run with `tenders fetch-results`.
"""
from __future__ import annotations

import html as htmllib
import re
from datetime import date, datetime

# Page headline: "RA Number: GEM/2026/R/782534" or "Bid Number: GEM/2026/B/1234567".
_NUMBER = re.compile(r"(?:RA|Bid)\s*Number:\s*(?:<[^>]+>\s*)*(GEM/\d{4}/[A-Z]/\d+)", re.I)
_TAG = re.compile(r"<[^>]+>")
# Comments (the page comments out a stray </td>) and labels the page hides.
_NOISE = re.compile(r"<!--.*?-->|<span[^>]*display:\s*none[^>]*>.*?</span>", re.S | re.I)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
# "(MSE,MII)" and the like: seller class labels, not part of the firm's name.
_SUFFIX = re.compile(r"\s*\((?:\s*[A-Za-z]{2,5}\s*,?)+\)\s*$")
MAX_ITEM = 300
MAX_BIDDERS = 10


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(_TAG.sub(" ", fragment))).strip()


def _field(page: str, label: str) -> str | None:
    """The value after a `<strong>Label:</strong> <span>value</span>` pair."""
    m = re.search(rf"<strong>\s*{label}\s*:?\s*</strong>\s*<span>(.*?)</span>", page, re.S | re.I)
    return _text(m.group(1)) or None if m else None


def _day(value: str | None) -> date | None:
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y"):
        try:
            return datetime.strptime(value or "", fmt).date()
        except ValueError:
            continue
    return None


def parse_result(page: str, url: str) -> dict | None:
    """A saved getBidResultView page -> a dict shaped like a BidResult row.

    None when the page has no bid number or no seller table (not a result page).
    Reads only business facts; the page's "Buyer Details" name, address, email and
    phone are never touched.
    """
    page = _NOISE.sub("", page)
    m = _NUMBER.search(page)
    if not m:
        return None
    start = page.lower().find("list of sellers")
    bidders: list[dict] = []
    item = None
    for row in _ROW.findall(page[start:] if start >= 0 else ""):
        cells = _CELL.findall(row)
        rank = re.search(r"\bL\d+\b", _text(cells[4])) if len(cells) >= 5 else None
        if not rank:
            continue
        seller = _SUFFIX.sub("", _text(cells[1]))
        price = re.search(r"[\d,]+(?:\.\d+)?", _text(cells[3]).replace(",", ""))
        bidders.append({"rank": rank.group(), "seller": seller,
                        "price": float(price.group()) if price else None})
        if item is None:
            item = re.sub(r"^Item Categories\s*:?\s*", "", _text(cells[2]))[:MAX_ITEM] or None
    if not bidders:
        return None
    bidders = sorted(bidders, key=lambda b: int(b["rank"][1:]))[:MAX_BIDDERS]
    quantity = (_field(page, "Quantity") or "").replace(",", "")
    return {
        "bid_number": m.group(1),
        "item": item or "(item not shown)",
        "buyer": _field(page, "Organisation"),
        "department": _field(page, "Department"),
        "quantity": int(quantity) if quantity.isdigit() else None,
        "bid_end_date": _day(_field(page, r"(?:RA|Bid) End Date(?: / Time)?")),
        "awarded_on": None,
        # The page prints no award value. L1 is the lowest offer and the contract
        # goes to it, so it stands in. ponytail: an L1 that is later disqualified
        # or negotiated down shows its offered price here, not the real award.
        "award_value": bidders[0]["price"],
        "bidders": bidders,
        "result_url": url,
    }


def cmd_fetch_results(args) -> int:
    print("fetch-results is not built yet")
    return 1
