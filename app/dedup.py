"""Cross-source duplicate linking.

The same tender legitimately appears on more than one source (CPPP mirrors a
GeM-integrated listing, a state dataset repeats a central one). We keep both rows
-- each is a faithful record of what its source published -- and link them with
`duplicate_of` after the fact, rather than dropping data at ingest time where a
wrong guess is unrecoverable.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import activity
from .db import SessionLocal
from .models import Tender, today_ist, utcnow

log = logging.getLogger(__name__)

TITLE_THRESHOLD = 0.88
ORG_THRESHOLD = 0.80
VALUE_TOLERANCE = Decimal("0.02")  # 2%
DEADLINE_SLACK = timedelta(days=3)

_NOISE = re.compile(
    r"\b(tender|notice|nit|e-?tender|for|the|of|and|work|works|supply|"
    r"procurement|invitation|bid|bids|corrigendum|ltd|limited)\b",
    re.I,
)


@lru_cache(maxsize=200_000)          # each text is compared many times in a run
def _canon(text: str | None) -> str:
    text = _NOISE.sub(" ", (text or "").lower())
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text).split())


def similarity(a: str | None, b: str | None) -> float:
    ca, cb = _canon(a), _canon(b)
    if not ca or not cb:
        return 0.0
    return SequenceMatcher(None, ca, cb).ratio()


def _alike(ca: str, cb: str, threshold: float) -> bool:
    """similarity() >= threshold for two _canon()ed texts, but the ratio itself (slow)
    is worked out only when the lengths, and then the letters, leave that possible."""
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    if 2 * min(len(ca), len(cb)) / (len(ca) + len(cb)) < threshold:
        return False
    m = SequenceMatcher(None, ca, cb)
    return m.quick_ratio() >= threshold and m.ratio() >= threshold


def values_match(a: Decimal | None, b: Decimal | None) -> bool:
    """Unknown values must not block a match -- most listings omit the value."""
    if a is None or b is None:
        return True
    if a == 0 or b == 0:
        return a == b
    return abs(a - b) / max(a, b) <= VALUE_TOLERANCE


def deadlines_match(a: date | None, b: date | None) -> bool:
    if a is None or b is None:
        return True
    return abs(a - b) <= DEADLINE_SLACK


def is_duplicate(a: Tender, b: Tender) -> bool:
    return (
        _alike(_canon(a.title), _canon(b.title), TITLE_THRESHOLD)
        and _alike(_canon(a.organization), _canon(b.organization), ORG_THRESHOLD)
        and values_match(a.estimated_value, b.estimated_value)
        and deadlines_match(a.deadline, b.deadline)
    )


def survivor(a: Tender, b: Tender) -> tuple[Tender, Tender]:
    """(keep, hide) for two rows that are the same notice on different portals.

    A row whose document can actually be downloaded wins, whatever its age. The
    same tender appears on CPPP and on GeM; CPPP gates its detail page behind a
    CAPTCHA and so carries no document, while GeM serves the bid PDF to an
    ordinary GET. Keeping the older row (which is usually CPPP, ingested first)
    would hide the only copy a user can actually open.

    Age breaks the tie, so the result is stable when neither has a document.
    """
    if bool(a.document_url) != bool(b.document_url):
        return (a, b) if a.document_url else (b, a)
    return (a, b) if a.id < b.id else (b, a)


def _root(row: Tender, by_id: dict[int, Tender]) -> int:
    """Follow a duplicate_of chain to the surviving row, so nothing points at a
    row that is itself hidden. Guards against a cycle rather than trusting one
    cannot form."""
    seen: set[int] = set()
    while row.duplicate_of is not None and row.duplicate_of not in seen:
        seen.add(row.duplicate_of)
        nxt = by_id.get(row.duplicate_of)
        if nxt is None:
            break
        row = nxt
    return row.id


# Duplicates need alike buyers, and there are few buyers (1,789 names across 52,000
# open tenders in Dec 2026), so rows are filed by deadline and buyer, and a row meets
# only rows of buyers alike to its own. Filed by title word instead, a run gathered
# most of 44,000 bids from one source ("Bids Are invited for ...") for every row and
# had not finished after three hours (20 Dec 2026).
#
# This narrows the candidate set only: every pair it leaves out fails is_duplicate().
Buckets = dict[date | None, dict[str, list[Tender]]]


def _bucketed(rows: list[Tender]) -> Buckets:
    """deadline -> buyer (canonical name) -> rows."""
    buckets: Buckets = {}
    for row in rows:
        buckets.setdefault(row.deadline, {}).setdefault(_canon(row.organization), []).append(row)
    return buckets


def _candidates(row: Tender, buckets: Buckets, buyers: list[str]) -> list[Tender]:
    """Rows worth comparing with `row`: another source (one source's own repeats are
    handled by the (source_id, external_ref) unique key), deadline within
    DEADLINE_SLACK, and one of `buyers`, the names alike to its own."""
    if row.deadline is None:
        near = list(buckets.values())   # undated pairs with any deadline
    else:
        near = [buckets.get(row.deadline + timedelta(days=d), {})
                for d in range(-DEADLINE_SLACK.days, DEADLINE_SLACK.days + 1)]
        near.append(buckets.get(None, {}))   # no deadline can pair with any
    return [other for bucket in near for buyer in buyers for other in bucket.get(buyer, ())
            if other.source_id != row.source_id]


# Only what is_duplicate() and survivor() read. survivor() only asks whether
# there is a document, so its URL never crosses the network.
_COLUMNS = (Tender.id, Tender.source_id, Tender.title, Tender.organization,
            Tender.estimated_value, Tender.deadline,
            Tender.document_url.is_not(None).label("document_url"),
            Tender.duplicate_of, Tender.last_updated_at)
_FIELDS = ("id", "source_id", "title", "organization", "estimated_value", "deadline",
           "document_url", "duplicate_of")
# A delta reaches back this far past the newest timestamp seen: writers run on
# different machines whose clocks are not in step.
_CLOCK_SLACK = timedelta(hours=1)
# The cache is thrown away and rebuilt after this long, so a change nothing
# timestamped cannot linger for more than a week.
_CACHE_MAX_AGE = timedelta(days=7)


def _row(r) -> SimpleNamespace:
    return SimpleNamespace(**{f: getattr(r, f) for f in _FIELDS})


def _in_scope(cutoff: date) -> tuple:
    return (Tender.duplicate_of.is_(None),
            (Tender.deadline.is_(None)) | (Tender.deadline >= cutoff))


def _read_cache(path: str | None):
    """(rows by id, stamp, built) from a previous run, or None to load everything."""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        built = datetime.fromisoformat(data["written"])
        if datetime.now() - built > _CACHE_MAX_AGE:
            return None
        rows = {}
        for i, src, title, org, value, deadline, has_doc in data["rows"]:
            rows[i] = SimpleNamespace(
                id=i, source_id=src, title=title, organization=org,
                estimated_value=Decimal(value) if value is not None else None,
                deadline=date.fromisoformat(deadline) if deadline else None,
                document_url=has_doc, duplicate_of=None)
        return rows, datetime.fromisoformat(data["stamp"]), built
    except Exception:                        # a bad cache costs one full load, never a run
        log.warning("dedup: ignoring unreadable cache %s", path, exc_info=True)
        return None


def _write_cache(path: str, rows: list, stamp: datetime | None,
                 built: datetime | None) -> None:
    """`built` is when the last full load happened, kept across delta runs: it is
    what ages the cache out, and a daily run used to reset it every time."""
    if stamp is None:
        return
    data = {"written": (built or datetime.now()).isoformat(), "stamp": stamp.isoformat(), "rows": [
        [r.id, r.source_id, r.title, r.organization,
         str(r.estimated_value) if r.estimated_value is not None else None,
         r.deadline.isoformat() if r.deadline else None, bool(r.document_url)]
        for r in rows if r.duplicate_of is None]}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _load(db: Session, cutoff: date, cache_path: str | None):
    """(every row in scope, newest last_updated_at seen, ids new or changed since
    the cache -- None without one). With a cache, only rows changed since the
    last run cross the network, plus the ids still in scope."""
    cache = _read_cache(cache_path)
    fresh = built = None
    if cache is None:
        fetched = db.execute(select(*_COLUMNS).where(*_in_scope(cutoff))).all()
        rows = {r.id: _row(r) for r in fetched}
        stamp = None
    else:
        cached, stamp, built = cache
        ids = set(db.scalars(select(Tender.id).where(*_in_scope(cutoff))))
        fetched = db.execute(select(*_COLUMNS).where(*_in_scope(cutoff)).where(
            Tender.last_updated_at > stamp - _CLOCK_SLACK)).all()
        rows = {i: r for i, r in cached.items() if i in ids}
        rows.update((r.id, _row(r)) for r in fetched)
        missing = list(ids - rows.keys())    # in scope but not cached: read them too
        for n in range(0, len(missing), 5000):
            extra = db.execute(select(*_COLUMNS).where(
                Tender.id.in_(missing[n:n + 5000]))).all()
            rows.update((r.id, _row(r)) for r in extra)
            fetched += extra
        fresh = {r.id for r in fetched}
        log.info("dedup: %d rows in scope, %d fetched, the rest from %s",
                 len(rows), len(fetched), cache_path)
    stamps = [r.last_updated_at for r in fetched if r.last_updated_at]
    if stamps:
        stamp = max([*stamps, stamp] if stamp else stamps)
    return sorted(rows.values(), key=lambda r: r.id), stamp, fresh, built


def link_duplicates(db: Session | None = None, window_days: int = 120,
                    cache_path: str | None = None) -> int:
    """Point each duplicate at its surviving twin. Returns links created.

    Which row survives is survivor()'s call, not id order: the downloadable copy
    wins. Hiding is done with duplicate_of, never a DELETE -- every listing,
    search and match query already filters duplicate_of IS NULL, so a hidden row
    vanishes from the product while staying auditable and reachable by URL.

    `cache_path` (default: $DEDUP_CACHE) keeps the compared columns on disk
    between runs, so a run downloads only what changed rather than every open
    tender -- Neon's free plan has 5 GB of transfer a month. Every new or changed
    row is compared with every row; two rows unchanged since the last run are not
    compared again, as they already were.

    ponytail: O(n^2) within a buyer and deadline, and in the number of buyers. If that
    stops being tolerable, block on a trigram index or a title MinHash instead.
    """
    own_session = db is None
    db = db or SessionLocal()
    cache_path = cache_path or os.getenv("DEDUP_CACHE") or None
    linked = 0
    try:
        cutoff = today_ist() - timedelta(days=window_days)
        rows, stamp, fresh, built = _load(db, cutoff, cache_path)
        # The rows are plain copies, so the read's transaction can end here.
        # Comparing takes minutes to half an hour; held open that long, Neon
        # closed it (IdleInTransactionSessionTimeout) and the final write failed.
        db.rollback()

        buckets = _bucketed(rows)
        names = sorted({name for bucket in buckets.values() for name in bucket})
        alike: dict[str, list[str]] = {}         # buyer -> buyers alike to it
        for n, row in enumerate(rows):
            if n % 500 == 0:
                activity.beat("dedup", f"{n:,} of {len(rows):,} tenders compared")
            # Two rows that both sat unchanged in the cache were compared last
            # run, and the test is deterministic: only pairs with a new or
            # changed row can have a new answer. Comparing every pair again took
            # 65 minutes on 10 Oct 2026 to link nothing. The cache is rebuilt
            # weekly, so a change to the rules is applied to every pair then.
            if fresh is not None and row.id not in fresh:
                continue
            if row.duplicate_of is not None:
                continue  # already hidden by an earlier pairing
            buyer = _canon(row.organization)
            if buyer not in alike:
                alike[buyer] = [n for n in names if _alike(buyer, n, ORG_THRESHOLD)]
            for other in _candidates(row, buckets, alike[buyer]):
                if other.duplicate_of is not None:
                    continue
                if is_duplicate(row, other):
                    keep, hide = survivor(row, other)
                    hide.duplicate_of = keep.id
                    linked += 1
                    if hide is row:
                        break
        # Collapse any chain so a visible row never points at a hidden one.
        by_id = {r.id: r for r in rows}
        for row in rows:
            if row.duplicate_of is not None:
                row.duplicate_of = _root(row, by_id)
        # last_updated_at moves so the site's cached match list
        # (matching._candidates) picks the link up in its delta.
        now = utcnow()
        changes = [{"id": r.id, "duplicate_of": r.duplicate_of, "last_updated_at": now}
                   for r in rows if r.duplicate_of is not None]
        if changes:
            db.execute(update(Tender), changes)
        db.commit()
        if cache_path:
            _write_cache(cache_path, rows, stamp, built)
        log.info("dedup: linked %d duplicate tenders", linked)
    finally:
        if own_session:
            db.close()
    return linked
