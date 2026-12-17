"""Fill in tenders from their bid document.

A listing row is thin by design: GeM's card truncates the title at ~33 characters
and publishes no value at all. The bid PDF has the full item list, the buying
organisation, the estimated value and the EMD. This fetches it once per tender
and writes the better data back.

Runs as its own scheduled job rather than inside the connector: a connector pass
walks hundreds of listing rows in seconds, while a PDF is a ~150 KB download
each. Tying the two together would make every ingest as slow as the slowest
document, and a failed download would cost the listing row too.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from decimal import Decimal

import httpx
from sqlalchemy.exc import OperationalError
from sqlalchemy import Text, func, or_, select
from sqlalchemy.orm import Session

from . import activity, gem_pace
from .bidpdf import parse_bid_pdf
from .compliance import assert_not_blocked, scrub_personal, user_agent
from .db import SessionLocal
from .geo import clear_states, refill_states
from .models import Source, Tender, today_ist, utcnow

log = logging.getLogger(__name__)

# Set on raw_payload once a tender has been through here, so a second pass skips
# it. A tender whose PDF yielded nothing is still marked: re-downloading 150 KB
# every six hours to re-learn that it is unparseable helps nobody.
DONE_KEY = "_enriched"
# Tenders loaded and committed per database round trip.
BATCH = 25
# Seconds to wait after the database connection drops before the next tender.
OUTAGE_PAUSE = 10

# Parsing, not downloading, is the cost of a document: pypdf's text extraction
# is pure Python, ~2s of CPU for a 10-page bid against ~0.5s to fetch it. The
# workers are threads, so under the GIL they all queued for one core however
# many were started. Handing the parse to a process pool puts every core on it;
# the threads just wait on the result with the GIL released.
_pool: ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()


def _parse(data: bytes) -> dict:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max(1, (os.cpu_count() or 2) - 1))
        pool = _pool
    try:
        return pool.submit(parse_bid_pdf, data).result()
    except BrokenProcessPool:
        # A child was killed (memory, task manager). Drop the pool so the next
        # call builds a fresh one, and parse this document here.
        with _pool_lock:
            if _pool is pool:
                _pool = None
        return parse_bid_pdf(data)


def needs_enrichment(limit: int = 200, shard: tuple[int, int] | None = None,
                     skip_sources: set[str] | None = None,
                     only: list[int] | None = None) -> list[int]:
    """Ids of tenders with a document we have not read yet, soonest-closing first.

    `shard` is (index, count): take only ids where id % count == index. A bulk
    pass over tens of thousands of documents is one ~150 KB download each, so it
    is run as several processes at once; sharding on id keeps their work disjoint
    without any coordination between them.

    `skip_sources` drops rows by source name. It exists because where this runs
    decides what it can read: GeM's documents are on bidplus.gem.gov.in, which
    refuses connections from datacenter addresses, so a hosted runner would spend
    the whole pass failing on rows a laptop reads without trouble.
    """
    db = SessionLocal()
    try:
        # Ids only, and the already-read test done in SQL. Selecting
        # raw_payload to check one key meant ~30,000 JSON blobs crossing the
        # network before the first PDF was fetched -- per shard -- and the pass
        # looked wedged because nothing happened for minutes.
        #
        # Matched as text rather than with a JSON operator so the same query
        # runs on Postgres and on SQLite under test. The marker is a fixed key
        # this code writes; scraped content cannot collide with it.
        query = (
            select(Tender.id)
            .where(Tender.document_url.is_not(None))
            .where(Tender.duplicate_of.is_(None))
            # A closed tender is purged, not bid on. Ordered by deadline, the
            # expired ones used to come first and eat the whole pass.
            .where(or_(Tender.deadline.is_(None), Tender.deadline >= today_ist()))
            .where(
                or_(
                    Tender.raw_payload.is_(None),
                    func.cast(Tender.raw_payload, Text).notlike(f'%"{DONE_KEY}"%'),
                )
            )
        )
        if skip_sources:
            query = query.where(
                Tender.source_id.not_in(
                    select(Source.id).where(Source.name.in_(skip_sources))
                )
            )
        if only is not None:
            # A crawl handing over the rows it just created. Without this they
            # join the back of a queue ordered by soonest deadline -- a bid
            # closing in a fortnight sits behind every one closing tomorrow, so
            # today's new bids would wait hours to be read.
            if not only:
                return []
            query = query.where(Tender.id.in_(only))
        if shard is not None:
            index, count = shard
            query = query.where(Tender.id % count == index)
        return list(db.execute(
            query.order_by(Tender.deadline.asc().nulls_last()).limit(limit)
        ).scalars())
    finally:
        db.close()


def enrich_one(db: Session, tender: Tender, client: httpx.Client) -> bool:
    """Read one tender's document and write back what it holds. True if changed."""
    assert_not_blocked(tender.document_url)
    gem = gem_pace.covers(tender.document_url)
    if gem:
        gem_pace.wait()
    try:
        resp = client.get(tender.document_url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("enrich %s: %s", tender.external_ref, exc)
        # A 404 is about this document; anything else is GeM turning us away.
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        if gem and (status is None or status in (429, 503)):
            gem_pace.dropped()
        return False
    if gem:
        gem_pace.answered()

    fields = _parse(resp.content)
    payload = dict(tender.raw_payload) if isinstance(tender.raw_payload, dict) else {}
    # Mark even an empty result, so an unparseable document is not retried forever.
    payload[DONE_KEY] = True
    changed = False

    # The full item list replaces the card's truncated stub. This is what lets
    # dedup match a GeM row against the same notice on another portal.
    items = fields.get("item_category")
    if items and len(items) > len(tender.title or ""):
        tender.title = items
        changed = True

    org = fields.get("organisation")
    if org and org != tender.organization:
        # "Damodar Valley Corporation" beats "Ministry Of Power" -- the listing
        # only names the ministry, the document names who is actually buying.
        tender.organization = org
        changed = True
    dept = fields.get("department")
    if dept and not tender.department:
        tender.department = dept
        changed = True

    value = fields.get("estimated_value")
    if value is not None and tender.estimated_value is None:
        tender.estimated_value = Decimal(str(value))
        changed = True

    # None of these has a column, and none needs one -- they are read off the
    # document and only ever displayed. "links" is the attachments the bid points
    # at (specification, terms, annexures); see bidpdf.extract_links.
    for key in ("emd_amount", "contract_period", "quantity", "office", "ministry",
                "bid_type", "offer_validity", "bid_opening", "mse_relaxation",
                "startup_relaxation", "min_turnover", "min_experience_years",
                "required_documents", "links"):
        value_ = fields.get(key)
        # An empty link list is not worth storing, and writing a key that is
        # already identical would mark the row updated for no reason.
        if value_ in (None, [], "") or payload.get(key) == value_:
            continue
        payload[key] = value_
        changed = True

    # raw_payload is scrubbed on the way in everywhere else; do the same here.
    tender.raw_payload = scrub_personal(payload)
    # Written every time, even with nothing new (the done marker), and from this
    # object, loaded before the download: a fetcher may have saved newer text
    # since, which this write can put back to the older payload. So the states
    # are never worked out here: NULL now, and enrich_pending fills them from
    # the row as saved after it commits, whatever this write did.
    clear_states(tender)
    if changed:
        tender.last_updated_at = utcnow()
    return changed


def enrich_pending(limit: int = 200, session_factory=SessionLocal,
                   shard: tuple[int, int] | None = None,
                   skip_sources: set[str] | None = None,
                   only: list[int] | None = None) -> int:
    """Enrich up to `limit` tenders. Returns how many changed."""
    try:
        ids = needs_enrichment(limit, shard, skip_sources, only)
    except OperationalError as exc:
        # Database unreachable (the laptop's internet dropped at 03:20 on 14 Oct
        # 2026 and this took the whole deep crawl's document pass down). Every
        # unread document is still unread; the next pass finds them.
        log.warning("enrich: could not list unread documents: %s",
                    str(exc).splitlines()[0][:120])
        return 0
    if not ids:
        return 0
    changed = 0
    db = session_factory()
    client = httpx.Client(
        headers={"User-Agent": user_agent()},
        timeout=httpx.Timeout(60.0),
        follow_redirects=True,
    )
    loaded: dict[int, Tender] = {}
    # Rows read since the last commit: their states were set to NULL and are
    # filled once the commit has landed (geo.refill_states).
    unfilled: list[int] = []
    saved_at = time.monotonic()
    try:
        for n, tid in enumerate(ids, 1):
            activity.beat("reading", f"bid documents: a pass of {len(ids):,}")
            try:
                if tid not in loaded:
                    # The next BATCH rows in one query: a db.get per tender was a
                    # ~270 ms round trip to Neon each, on top of the download.
                    chunk = ids[n - 1:n - 1 + BATCH]
                    loaded = {t.id: t for t in db.scalars(
                        select(Tender).where(Tender.id.in_(chunk)))}
                    loaded.update((i, None) for i in chunk if i not in loaded)
                tender = loaded[tid]
                if tender is None:
                    continue
                # GeM's pace can hold this thread for minutes, and Neon closes a
                # transaction left open for five: save what is read first.
                if gem_pace.covers(tender.document_url) and (
                        time.monotonic() - saved_at > 60 or gem_pace.delay() > 20):
                    db.commit()
                    refill_states(db, unfilled)
                    db.commit()
                    saved_at = time.monotonic()
                if enrich_one(db, tender, client):
                    changed += 1
                # Queued whatever enrich_one returned: it clears states whenever
                # it writes the payload, which it does even with nothing new. A
                # row it did not touch is refilled to the same value: no write.
                unfilled.append(tid)
                if n % BATCH == 0:
                    db.commit()
                    refill_states(db, unfilled)
                    log.info("enrich: %d/%d processed, %d changed", n, len(ids), changed)
            except gem_pace.GeMRefusing as exc:
                log.warning("enrich: stopped at %d/%d: %s", n, len(ids), exc)
                break                # the rest stay unread for the next pass
            except OperationalError as exc:
                # A deadlock is transient by definition: the loser is told to
                # retry, not to stop. Two shards died mid-pass this way, minutes
                # after the nightly purge started deleting expired rows -- a
                # bulk DELETE against per-row UPDATEs -- and took 20,000
                # remaining documents with them, silently.
                #
                # Roll back and move on rather than retry this one tender: it
                # stays unmarked, so the next pass picks it up anyway.
                db.rollback()
                loaded = {}          # rolled-back rows are stale; reload from the next one
                unfilled.clear()     # and their states were never set to NULL
                log.warning("enrich: %s on tender %s, skipping it: %s",
                            type(exc).__name__, tid, str(exc).splitlines()[0][:120])
                if exc.connection_invalidated:
                    # The connection is gone, not one row deadlocked: give the
                    # network a moment rather than skipping through the whole
                    # list in seconds, one failed query per tender.
                    time.sleep(OUTAGE_PAUSE)
        db.commit()
        refill_states(db, unfilled)
    finally:
        client.close()
        db.close()
    log.info("enrich: %d of %d tenders updated from their bid document", changed, len(ids))
    return changed
