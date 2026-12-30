"""GeM bids from a partner tender aggregator, read over plain HTTP.

Read with its owner's written permission (December 2026): the data may be kept in our
database and shown on our site only. The partner is never named or linked: its address
comes from the PARTNER_URL setting (a secret, never in this repository), its rows show
as GeM (facts.SHOWN_AS), and web.py gives them no "View on portal" link. Without
PARTNER_URL the connector is not registered and does not run.

GeM bids only, for now. Every list and search on the site stops at page 200 (10,000
rows), and its GeM list holds ~51,000. So the bids are found through its search, one
closing date at a time: "Bids Are invited for", the title it gives every GeM bid. A
search row gives only the notice's address; the buyer, bid number, value, EMD and dates
are on the notice page, read once per bid not already held. Unlike GeM itself it answers
any address, not only Indian ones, so it needs no laptop in India.

A bid we also hold from the GeM connector is stored too, but linked to that row by its
bid number (duplicate_of), so one copy shows and the next run need not re-read it.

The page's download buttons open a contact form, but its own script lists every
attachment's direct address. Only their paths are stored ("files"); the file server's
address is a secret too (PARTNER_FILES_URL). The first is GeM's own bid document (the
second, for a reverse auction: see bid_document_path), which web.py serves to signed-in
visitors from our site at /t/<id>/document. The notice page says "Ref. Documents" for the
EMD and value of most bids, so a new bid missing either has that document read once, for
the EMD and the estimated value it states (bidpdf.py). Figures from the notice win.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterator
from urllib.parse import urlsplit

import httpx
from selectolax.parser import HTMLParser
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from ..bidpdf import is_wrong_document, parse_bid_pdf
from ..models import Source, Tender, today_ist
from ..schemas import TenderRecord
from .base import BaseConnector, load_approved_sources
from .listpage import iso

log = logging.getLogger(__name__)

SEARCH = "/AdvanceSearch/Indian"
NOTICES = "/Indian-Tenders/TenderNotice/"
PHRASE = "Bids Are invited for"
DAYS_AHEAD = 120            # GeM bids close within weeks; empty days cost one request
PAGE_CAP = 200              # the search stops near page 198 (about 9,900 rows)
REACHABLE = 9_900
# A date with no match makes the search drop its filters and count every tender it
# has ever held (6,482,353 on 19 Dec 2026). No day has a fraction of that in GeM bids.
NO_MATCH = 100_000
# A date with more bids than REACHABLE is read again in these orders too. Ties (bids
# with no value) may still hide a few on such a day; on 19 Dec 2026 one day had 10,034.
MORE_ORDERS = ("TenderValue-D", "SubmDate")
# Bids read at once, each a notice page and a PDF. The shared pace (rate_limit_seconds)
# caps them together, so more workers only fill it, never exceed it.
WORKERS = 8
# Bids found but not read yet. The search goes on meanwhile, up to this many ahead.
AHEAD = 100
# An answer slower than this (retries included, our own waiting for the pace not), or a
# refused or dropped one, means the site is busy: the wait between requests doubles, up to
# SLOWEST seconds. RECOVER good answers in a row halve it again, never below the usual
# pace. It used to stay slow for the rest of the run: 9 bids a minute on 21 Dec 2026.
SLOW = 5.0
SLOWEST = 5.0
RECOVER = 50
# Bumped when notice_row() saves more: a stored row from an older version is read again.
# Not bumped for "files" (Dec 2026): a re-read of every held bid would not fit beside the
# daily run's backlog, so only bids read since then carry their files.
FIELDS = 2
_NOTICE = re.compile(r'href="(/Indian-Tenders/TenderNotice/(\d+)/\w+)"')
# "files.push('https://<file server>/tenderdocuments/122026/11/<id>?FileName=x.pdf')"
_FILES = re.compile(r"files\.push\('https://[^/']+(/tenderdocuments/[^'\s]+)'\)")
# A bid document is ~0.1-2 MB; anything bigger is not read for its figures.
PDF_MAX = 4 * 1024 * 1024
_RA_DOCUMENT = re.compile(r"[?&]FileName=\d+\.pdf$")
_DATES = ("%d %b %Y", "%b %d, %Y")       # summary rows, JSON-LD
_UNITS = {"": 1, "lakh": 10**5, "lakhs": 10**5, "crore": 10**7, "crores": 10**7}


def notice_links(html: str) -> dict[str, str]:
    """{tender id: notice path} for the rows of one listing page."""
    return {m[2]: m[1] for m in _NOTICE.finditer(html)}


def bid_document_path(raw) -> str | None:
    """The path of GeM's own bid document among a bid's files, or None.

    An ordinary bid's is the first file (later ones are specifications, some named by
    digits too). A reverse auction's first is a 1-2 page RA sheet with no EMD or value;
    its second, named by digits only ("10185268.pdf"), is the real one. With no such
    second file only the sheet exists, so there is no bid document.
    The paths come from a scraped page, so only ones under /tenderdocuments/ are used."""
    files = raw.get("files") if isinstance(raw, dict) else None
    if not files or not isinstance(files[0], str):
        return None
    path = files[0]
    if raw.get("bid_type") == "Reverse Auction":
        if len(files) < 2 or not isinstance(files[1], str) or not _RA_DOCUMENT.search(files[1]):
            return None
        path = files[1]
    if not path.startswith("/tenderdocuments/") or ".." in path or "@" in path:
        return None
    return path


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
    (which alone says "Tender Type"), the overview box (quantity, bidding type, EMD
    exemption), then the page's JSON-LD for what a page without the summary (about one
    in seven) still has: title, dates, place and, as "ld:..." keys, the category.
    "_documents" is the attached files' names, "_files" their paths, one a line."""
    tree = HTMLParser(page)
    out: dict[str, str] = {}
    for box, lbl, val in ((".ai-sum-row", ".ai-sum-lbl", ".ai-sum-val"),
                          (".ks-cell", ".ks-lbl", ".ks-val"),
                          (".sg-cell", ".sg-lbl", ".sg-val")):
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
    for prop in ld.get("additionalProperty") or []:
        if isinstance(prop, dict) and isinstance(prop.get("value"), str) and prop.get("name"):
            out.setdefault("ld:" + prop["name"], " ".join(html.unescape(prop["value"]).split()))
    out["_documents"] = "\n".join(
        n.text(strip=True) for n in tree.css(".docs-list .doc-meta h4") if n.text(strip=True))
    out["_files"] = "\n".join(_FILES.findall(page))
    return out


def notice_row(tid: str, path: str, f: dict[str, str]) -> dict | None:
    """The stored row for one notice; None unless it is a GeM bid."""
    ref = f.get("Tender No", "").strip().upper()
    # A page without the summary rows has no bid number, but its key figures say "Gem".
    if not ref.startswith("GEM/") and f.get("Tender Type", "").lower() != "gem":
        return None
    emd = rupees(f.get("EMD"))
    fee = rupees(f.get("Tender Fee") or f.get("Document Fee"))
    qty = f.get("Quantity", "").replace(",", "")
    # "Tender" says nothing; the JSON-LD then says which kind ("Open Tender").
    bidding = f.get("Bidding Type", "")
    if bidding.lower() == "tender":
        bidding = f.get("ld:Tender Type", "")
    # "01 Jan 0001" is the page's way of saying it does not know.
    opening = f.get("Open Date", "")
    opening = opening if iso(opening, *_DATES) and not opening.endswith("0001") else ""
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
        # The keys the tender page already shows for GeM's own bids (facts.py).
        "quantity": qty if qty.isdigit() else None,
        "bid_type": bidding or None,
        "bid_opening": opening or None,
        "emd_exemption": f.get("EMD Exemption") or None,
        "doc_fee": (int(fee) if fee == int(fee) else float(fee)) if fee else None,
        "category": f.get("ld:Tender Category") or None,
        "documents": [d for d in f.get("_documents", "").split("\n") if d],
        # Paths on the file server, in the page's order: the first is the bid document.
        "files": [p for p in f.get("_files", "").split("\n") if p],
        "v": FIELDS,
    }


class PartnerConnector(BaseConnector):
    source_name = "GeM Partner"                    # facts.SHOWN_AS shows it as GeM
    base_url = os.environ.get("PARTNER_URL", "").rstrip("/")
    paths = (SEARCH, NOTICES)
    license = "owner-permission"
    # At most 4 requests a second, all workers together. The owner's target (21 Dec 2026) is
    # 10,000 bids in two hours: 20,000 requests and 1,500 searches take 90 minutes at this.
    rate_limit_seconds = 0.25

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._easing = threading.Lock()
        self._eased_at = 0.0            # when the pace was last slowed (time.perf_counter)
        self._usual: float | None = None    # the pace to return to, while slowed
        self._good = 0                  # good answers in a row, while slowed

    def request(self, method: str, url: str, **kwargs):
        """BaseConnector.request, easing off while the site is busy."""
        self._waited.busy = False
        # perf_counter, not monotonic: on Windows monotonic moves in ~16 ms steps, so a
        # request started in the same step as a slowdown looked like a new busy sign and
        # one hiccup took the pace to SLOWEST (tests/test_partner.py failed there too).
        # perf_counter tells a later request from an earlier one; "<=" in _ease covers the rest.
        started = time.perf_counter()
        waited = getattr(self._waited, "total", 0.0)
        try:
            return super().request(method, url, **kwargs)
        finally:
            took = time.perf_counter() - started - (getattr(self._waited, "total", 0.0) - waited)
            self._ease(started, took > SLOW or self._waited.busy)

    def _ease(self, started: float, busy: bool) -> None:
        with self._easing:
            if busy:
                self._good = 0
                # Requests already under way when the pace was slowed are the same busy
                # moment: counted again, one hiccup would take the pace to SLOWEST.
                # "<=": started in the very tick of the slowdown is still that moment, so a
                # clock that does not move between them cannot count one hiccup twice.
                if started <= self._eased_at or self.rate_limit_seconds >= SLOWEST:
                    return
                if self._usual is None:
                    self._usual = self.rate_limit_seconds
                self.rate_limit_seconds = min(self.rate_limit_seconds * 2, SLOWEST)
                self._eased_at = time.perf_counter()
            elif self._usual is None:
                return
            else:
                self._good += 1
                if self._good < RECOVER:
                    return
                self._good = 0
                self.rate_limit_seconds = max(self.rate_limit_seconds / 2, self._usual)
                if self.rate_limit_seconds == self._usual:
                    self._usual = None
            log.warning("%s: %s; now %.2f s between requests", self.source_name,
                        "slow answer" if busy else "answering well", self.rate_limit_seconds)

    max_pages = PAGE_CAP        # per closing date; /cron/ingest lowers it

    def _read_notice(self, tid: str, path: str) -> dict | None:
        """One notice page -> its row, with any EMD and value it lacks filled in."""
        try:
            page = self.get(self.base_url + path).text
        except httpx.HTTPError as exc:     # after its retries; the next run reads it again
            log.warning("%s: notice %s skipped: %s", self.source_name, tid, exc)
            return None
        row = notice_row(tid, path, notice_fields(page))
        return self._fill_from_document(row) if row else None

    def _fill_from_document(self, row: dict) -> dict:
        """Read the bid document for the EMD and estimated value the notice left out,
        and fill in only those. Never loses the row: a failure stores it as it is.
        ponytail: a file over PDF_MAX is downloaded whole before it is refused."""
        base = os.environ.get("PARTNER_FILES_URL", "").rstrip("/")
        path = bid_document_path(row)
        if not base or not path or (row.get("emd_amount") and rupees(row.get("value"))):
            return row
        # The file server needs its own approval entry; the check in run() covers only
        # the notice host.
        if (urlsplit(base).hostname or "").lower() not in load_approved_sources():
            return row
        try:
            resp = self.get(base + path)
            if (resp.status_code != 200 or len(resp.content) > PDF_MAX
                    or not resp.content.startswith(b"%PDF")):
                log.warning("%s: bid document of %s not usable (HTTP %s, %d bytes)",
                            self.source_name, row["id"], resp.status_code, len(resp.content))
                return row
            if is_wrong_document(resp.content, row.get("reference_no")):
                log.warning("%s: file of %s is not its bid document", self.source_name, row["id"])
                return row
            got = parse_bid_pdf(resp.content)
        except Exception as exc:           # a bad document must not lose the bid
            log.warning("%s: bid document of %s: %s", self.source_name, row["id"], exc)
            return row
        if not got:
            return row
        row["bid_doc_read"] = True
        if not row.get("emd_amount"):
            if got.get("emd_amount"):
                row["emd_amount"] = int(got["emd_amount"]) if got["emd_amount"] == int(
                    got["emd_amount"]) else got["emd_amount"]
            elif got.get("emd_required") is False:
                row["emd_required"] = False
        if rupees(row.get("value")) is None and got.get("estimated_value"):
            row["value"] = f"{got['estimated_value']:.2f}".rstrip("0").rstrip(".")
        return row

    def _search(self, day: date, page: int, order: str = "") -> tuple[dict[str, str], int]:
        """One page of the search's own AJAX answer: {id: notice path}, and the
        day's live total (sent with page 1 only, else 0)."""
        d = day.strftime("%d/%m/%Y")
        resp = self.request(
            "POST", self.base_url + SEARCH, headers={"X-Requested-With": "XMLHttpRequest"},
            data={"keyword": PHRASE, "tenderType": "2", "isstate": "1", "Page": str(page),
                  "FilterDueDateFrom": d, "FilterDueDateTo": d, "FilterOrderBy": order})
        resp.raise_for_status()
        answer = resp.json()
        return notice_links(answer.get("result") or ""), int(answer.get("lcount") or 0)

    def _pages(self, day: date) -> Iterator[dict[str, str]]:
        """Every search page of bids closing on `day`, as {id: notice path}."""
        orders = [""]
        for order in orders:                    # grows by MORE_ORDERS on a big day
            for page in range(1, min(self.max_pages, PAGE_CAP) + 1):
                links, total = self._search(day, page, order)
                if page == 1 and not order:
                    if total > NO_MATCH:
                        return
                    if total > REACHABLE:
                        log.warning("%s: %s bids close on %s; reading it in %d"
                                    " orders", self.source_name, total, day, 1 + len(MORE_ORDERS))
                        orders.extend(MORE_ORDERS)
                if not links:
                    break
                yield links

    def _held(self, ids) -> set[str]:
        """Which of these ids we already store, with every detail this version saves:
        one small query per search page."""
        with self.session_factory() as db:
            return set(db.scalars(
                select(Tender.external_ref).join(Source, Source.id == Tender.source_id)
                .where(Source.name == self.source_name, Tender.external_ref.in_(ids),
                       Tender.raw_payload["v"].as_integer() == FIELDS)))

    def fetch_batch(self, since: datetime | None) -> Iterator[dict | None]:
        """`since` is ignored: every open bid is searched for, soonest closing first, but
        those closing today last: they are the most (10,276 on 21 Dec 2026, 15 minutes of
        searching), nearly all held already, and useful for only a few hours more.

        A bid already held is not read again, so a later change to its notice (an
        extended closing date) is not picked up.
        ponytail: a notice the phrase finds that is not a GeM bid is re-read each run;
        remember such ids if they turn out to be many.
        """
        self._linked = 0
        seen: set[str] = set()
        found_any = False
        today = today_ist()
        # Bids are read while the search goes on: one search page at a time, with nothing
        # read meanwhile, cost about a second for each of 1,500 pages.
        reading: deque[Future] = deque()
        pool = ThreadPoolExecutor(WORKERS)
        try:
            for offset in (*range(1, DAYS_AHEAD), 0):
                day = today + timedelta(days=offset)
                for links in self._pages(day):
                    found_any = True
                    # Results shift between pages as bids are added, so one can repeat.
                    fresh = {k: v for k, v in links.items() if k not in seen}
                    seen |= fresh.keys()
                    # run() commits what it holds on None. Uncommitted, those rows were lost
                    # when _held's session closed on SQLite's one shared connection.
                    yield None
                    for tid in self._held(list(fresh)):
                        del fresh[tid]
                    reading.extend(pool.submit(self._read_notice, *item) for item in fresh.items())
                    while reading and (len(reading) > AHEAD or reading[0].done()):
                        if row := reading.popleft().result():
                            yield row
            while reading:
                if row := reading.popleft().result():
                    yield row
        finally:                        # also when run() stops at its deadline
            pool.shutdown(cancel_futures=True)
        if not found_any:
            raise RuntimeError(f"{self.source_name}: the search found no GeM bids; has it changed?")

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
            category=raw.get("category"),
            estimated_value=rupees(raw.get("value")),
            published_date=date.fromisoformat(raw["published"]) if raw.get("published") else None,
            deadline=date.fromisoformat(raw["deadline"]) if raw.get("deadline") else None,
            source_url=self.base_url + raw["url"], raw_payload=raw,
        )
