"""GeM bid results (L1/L2/L3, award value) into `bid_results`. CONTRACT.md.

Run with `tenders fetch-results`; gem_deep.py runs it after its document pass.

Where the results are: /all-bids, with the page's own "Bid/RA Status" choice and its
"Bid/RA Awarded" box ticked, lists awarded bids. Each row the page receives carries the
bid's internal id, and /bidding/bid/getBidResultView/<id> is its public result page: no
login, no CAPTCHA. The list is read in a browser, as gem.py reads it (the rows come from
a POST the page signs itself); the result pages are plain GETs. Every request takes its
turn from gem_pace, shared with the listing crawl and the document readers.
"""
from __future__ import annotations

import html as htmllib
import logging
import re
from datetime import date, datetime, timedelta
from typing import Iterator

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


log = logging.getLogger(__name__)

RESULT_PATH = "/bidding/bid/getBidResultView/"
# The bids /all-bids receives, kept as the page draws them. Set by the page's
# own POST to /all-bids-data; nothing here builds or signs that request.
_DATA = "/all-bids-data"
# Pages in a row with nothing inside the window before the walk stops: the list is
# newest first, so after a few the rest are older still.
STALE_PAGES = 5


def first(v):
    """Solr hands every field back as a one-item list."""
    return v[0] if isinstance(v, list) and v else v


def awarded(doc: dict) -> dict | None:
    """One /all-bids-data row -> {"id", "number", "end"}; None without an id."""
    bid_id, number = first(doc.get("b_id")), first(doc.get("b_bid_number"))
    if not bid_id or not number:
        return None
    end = str(first(doc.get("final_end_date_sort")) or "")[:10]
    try:
        end_day = date.fromisoformat(end)
    except ValueError:
        end_day = None
    return {"id": str(bid_id), "number": str(number), "end": end_day}


def _results_connector():
    from .base import BaseConnector
    from .gem import LISTING_PATH, SORT

    class GeMResults(BaseConnector):
        source_name = "GeM results"
        base_url = "https://bidplus.gem.gov.in"
        license = "public-published"
        paths = (LISTING_PATH, RESULT_PATH)
        requires_browser = True

        def fetch_batch(self, since):            # not a tender source; see pages()
            return iter(())

        def normalize(self, raw):
            raise NotImplementedError

        def pages(self, max_pages: int) -> Iterator[list[dict]]:
            """Awarded bids, newest first, one list per listing page."""
            from playwright.sync_api import sync_playwright

            from .. import gem_pace
            from ..compliance import user_agent

            seen: list[dict] = []

            def on_response(resp):
                if resp.url.startswith(self.base_url + _DATA):
                    try:
                        seen.append(resp.json())
                    except Exception:
                        pass

            def answer(action) -> list[dict]:
                """Do `action` and return the rows of the list it brings."""
                before = len(seen)
                gem_pace.wait()
                action()
                for _ in range(60):
                    if len(seen) > before:
                        gem_pace.answered()
                        docs = (seen[-1].get("response") or {}).get("response") or {}
                        return [r for r in map(awarded, docs.get("docs") or []) if r]
                    page.wait_for_timeout(500)
                gem_pace.dropped()
                raise RuntimeError("GeM did not send the list")

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_context(user_agent=user_agent()).new_page()
                    page.on("response", on_response)
                    answer(lambda: page.goto(self.base_url + LISTING_PATH,
                                             wait_until="domcontentloaded", timeout=60_000))
                    # The page's own choices, as a visitor makes them: the status
                    # view, then its "awarded" box, newest first.
                    # Choosing the view only unlocks its boxes; it may load nothing.
                    gem_pace.wait()
                    page.locator("label:has(#bidrastatus)").first.click()
                    page.wait_for_timeout(3000)
                    page.evaluate(f"window.filter.sort = '{SORT}'")
                    yield answer(lambda: page.locator("label:has(#bid_awarded)").first.click())
                    for n in range(2, max_pages + 1):
                        rows = answer(lambda: page.evaluate(f"loadBids({n})"))
                        if not rows:
                            return
                        yield rows
                finally:
                    browser.close()

    return GeMResults


def save(db, rows: list[dict]) -> int:
    """Upsert by bid_number in one statement; returns how many were written."""
    from ..models import BidResult, utcnow
    if not rows:
        return 0
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    stmt = insert(BidResult).values(rows)
    keep = ("item", "buyer", "department", "quantity", "bid_end_date", "award_value",
            "bidders", "result_url")
    db.execute(stmt.on_conflict_do_update(
        index_elements=["bid_number"],
        set_={**{k: stmt.excluded[k] for k in keep}, "fetched_at": utcnow()}))
    return len(rows)


def fetch_results(months: int = 6, max_pages: int | None = None, dry_run: bool = False,
                  connector=None, session_factory=None) -> dict:
    """Read awarded bids newest first until a few pages fall outside the window, store
    the results not yet held, and delete those older than `months`."""
    import httpx
    from sqlalchemy import delete, select

    from .. import gem_pace
    from ..db import SessionLocal
    from ..models import BidResult, today_ist

    session_factory = session_factory or SessionLocal
    conn = connector or _results_connector()()
    conn._approval()
    if not conn.check_robots_allowed(conn.paths):
        raise RuntimeError(f"not read: {conn.robots_reason}")
    cutoff = today_ist() - timedelta(days=30 * months)
    counts = {"listed": 0, "new": 0, "read": 0, "stored": 0, "failed": 0, "purged": 0}
    stale = 0
    with session_factory() as db:
        for listed in conn.pages(max_pages or 10_000):
            counts["listed"] += len(listed)
            fresh = [b for b in listed if b["end"] is None or b["end"] >= cutoff]
            stale = 0 if fresh else stale + 1
            if stale >= STALE_PAGES:
                break
            held = set(db.scalars(select(BidResult.bid_number).where(
                BidResult.bid_number.in_([b["number"] for b in fresh]))))
            rows = []
            for bid in (b for b in fresh if b["number"] not in held):
                counts["new"] += 1
                url = conn.base_url + RESULT_PATH + bid["id"]
                gem_pace.wait()
                try:
                    resp = conn._client.get(url)
                    resp.raise_for_status()
                except httpx.HTTPError as exc:
                    gem_pace.dropped()
                    counts["failed"] += 1
                    log.warning("result %s: %s", bid["number"], exc)
                    continue
                gem_pace.answered()
                row = parse_result(resp.text, url)
                counts["read"] += 1
                if row:
                    rows.append(row)
            if not dry_run:
                counts["stored"] += save(db, rows)
                db.commit()                      # page by page: nothing waits on GeM open
        if not dry_run:
            counts["purged"] = db.execute(
                delete(BidResult).where(BidResult.bid_end_date < cutoff)).rowcount or 0
            db.commit()
    conn.close()
    return counts


def cmd_fetch_results(args) -> int:
    try:
        counts = fetch_results(months=args.months, max_pages=args.max_pages,
                               dry_run=args.dry_run)
    except Exception as exc:
        print(f"fetch-results failed: {exc}")
        return 1
    print("fetch-results: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0
