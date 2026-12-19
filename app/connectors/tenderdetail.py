"""Tender Detail (tenderdetail.com), a tender aggregator, read over plain HTTP.

Read with its owner's written permission (December 2026): the data may be kept in our
database and shown on our site, and visitors are not sent to tenderdetail.com
(web.py gives these tenders no "View on portal" link). robots.txt allows every crawler.

GeM bids only, for now (owner's call, 19 Dec 2026). Its GeM list counts 51,040 bids
but pages stop at 200 x 50, so 10,000 are reachable at a time, in no stated order
(sorting needs its signed form). A listing row gives only the notice's address; the
buyer, bid number, value, EMD and dates are on the notice page, read once per bid not
already held. Unlike GeM itself it answers any address, not only Indian ones, so it
needs no laptop in India.

A bid we also hold from the GeM connector is stored too, but linked to that row by its
bid number (duplicate_of), so one copy shows and the next run need not re-read it.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Iterator

from selectolax.parser import HTMLParser
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from ..models import Source, Tender
from ..schemas import TenderRecord
from .base import BaseConnector
from .listpage import iso

LISTING = "/e-procurement-tender-list/gem-tender"
NOTICES = "/Indian-Tenders/TenderNotice/"
_NOTICE = re.compile(r'href="(/Indian-Tenders/TenderNotice/(\d+)/\w+)"')
_DATES = ("%d %b %Y", "%b %d, %Y")       # summary rows, JSON-LD
_UNITS = {"": 1, "lakh": 10**5, "lakhs": 10**5, "crore": 10**7, "crores": 10**7}


def notice_links(html: str) -> dict[str, str]:
    """{tender id: notice path} for the rows of one listing page."""
    return {m[2]: m[1] for m in _NOTICE.finditer(html)}


def rupees(text: str | None) -> Decimal | None:
    """'8.44 Lakhs' -> 844000, '45,000' -> 45000; None for 'Ref. Documents' or 0."""
    m = re.fullmatch(r"(\d[\d,]*(?:\.\d+)?)\s*([A-Za-z]*)", (text or "").strip())
    if not m or m[2].lower() not in _UNITS:
        return None
    try:
        value = Decimal(m[1].replace(",", "")) * _UNITS[m[2].lower()]
    except InvalidOperation:
        return None
    return value or None


def _dataset(tree: HTMLParser) -> dict:
    """The page's schema.org Dataset (JSON-LD), {} if absent or unreadable."""
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Dataset":
            return data
    return {}


def notice_fields(page: str) -> dict[str, str]:
    """A notice page's label -> value pairs: the summary rows, the key-figure strip
    (which alone says "Tender Type"), then the page's JSON-LD for what a page without
    the summary (about one in seven) still has: title, dates and place. No buyer there."""
    tree = HTMLParser(page)
    out: dict[str, str] = {}
    for box, lbl, val in ((".ai-sum-row", ".ai-sum-lbl", ".ai-sum-val"),
                          (".ks-cell", ".ks-lbl", ".ks-val")):
        for node in tree.css(box):
            k, v = node.css_first(lbl), node.css_first(val)
            if k and v:
                out.setdefault(k.text(strip=True), " ".join(v.text(separator=" ").split()))
    ld = _dataset(tree)
    addr = (ld.get("spatialCoverage") or {}).get("address") or {}
    for label, value in (("Work Description", ld.get("name")),
                         ("Publish Date", ld.get("datePublished")),
                         ("Submission Date", ld.get("expires")),
                         ("City", addr.get("addressLocality")),
                         ("State", addr.get("addressRegion"))):
        if value and isinstance(value, str):
            # The site HTML-escapes inside its JSON ("Bodies &amp; Commissions").
            out.setdefault(label, " ".join(html.unescape(value).split()))
    return out


def notice_row(tid: str, path: str, f: dict[str, str]) -> dict | None:
    """The stored row for one notice; None unless it is a GeM bid."""
    ref = f.get("Tender No", "").strip().upper()
    # A page without the summary rows has no bid number, but its key figures say "Gem".
    if not ref.startswith("GEM/") and f.get("Tender Type", "").lower() != "gem":
        return None
    emd = rupees(f.get("EMD"))
    return {
        "id": tid, "url": path, "title": f.get("Work Description"),
        "organization": f.get("Authority Name"), "reference_no": ref,
        # Where the buyer is: shown as "Buying office", and how the state is found.
        "office": ", ".join(x for x in (f.get("City"), f.get("State")) if x),
        "value": f.get("Tender Value"), "closing": f.get("Submission Date", ""),
        "published": iso(f.get("Publish Date", ""), *_DATES),
        "deadline": iso(f.get("Submission Date", ""), *_DATES),
        # A number, as enrich.py stores it; JSON has no Decimal.
        "emd_amount": (int(emd) if emd == int(emd) else float(emd)) if emd else None,
    }


class TenderDetailConnector(BaseConnector):
    source_name = "Tender Detail"
    base_url = "https://www.tenderdetail.com"
    paths = (LISTING, NOTICES)
    license = "owner-permission"
    rate_limit_seconds = 1.0
    max_pages = 200             # the listing ends there; /cron/ingest lowers it

    def _held(self, ids) -> set[str]:
        """Which of these ids we already store: one small query per listing page."""
        with self.session_factory() as db:
            return set(db.scalars(
                select(Tender.external_ref).join(Source, Source.id == Tender.source_id)
                .where(Source.name == self.source_name, Tender.external_ref.in_(ids))))

    def fetch_batch(self, since: datetime | None) -> Iterator[dict | None]:
        """`since` is ignored: the listing gives no dates to stop at.

        A bid already held is not read again, so a later change to its notice (an
        extended closing date) is not picked up.
        ponytail: a notice that is not a GeM bid (none seen on this list) is re-read
        each run; remember such ids if they turn up.
        """
        self._linked = 0
        seen: set[str] = set()
        for page in range(1, self.max_pages + 1):
            links = notice_links(
                self.get(self.base_url + LISTING + (f"/{page}" if page > 1 else "")).text)
            if not links:
                if page == 1:
                    raise RuntimeError("Tender Detail: no tenders on the listing; has it changed?")
                break
            # The listing shifts between pages, so a row can show up twice.
            fresh = {k: v for k, v in links.items() if k not in seen}
            seen |= fresh.keys()
            # run() commits what it holds on None. Uncommitted, those rows were lost
            # when _held's session closed on SQLite's one shared connection.
            yield None
            for tid in self._held(list(fresh)):
                del fresh[tid]
            for tid, path in fresh.items():
                row = notice_row(tid, path, notice_fields(self.get(self.base_url + path).text))
                if row:
                    yield row

    def committed(self) -> None:
        """After each commit: hide each new row whose bid number the GeM connector
        already stored. Only this run's new rows, by the (source, ref) unique index."""
        ids = self.created_ids[getattr(self, "_linked", 0):]
        self._linked = len(self.created_ids)
        if not ids:
            return
        gem = aliased(Tender)
        twin = (select(gem.id).join(Source, Source.id == gem.source_id)
                .where(Source.name == "GeM",
                       gem.external_ref == Tender.raw_payload["reference_no"].as_string())
                .limit(1).scalar_subquery())
        with self.session_factory() as db:
            db.execute(update(Tender).where(Tender.id.in_(ids)).values(duplicate_of=twin))
            db.commit()

    def normalize(self, raw: dict) -> TenderRecord:
        return TenderRecord(
            external_ref=raw["id"], title=raw["title"], organization=raw.get("organization"),
            estimated_value=rupees(raw.get("value")),
            published_date=date.fromisoformat(raw["published"]) if raw.get("published") else None,
            deadline=date.fromisoformat(raw["deadline"]) if raw.get("deadline") else None,
            source_url=self.base_url + raw["url"], raw_payload=raw,
        )
