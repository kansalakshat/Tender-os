from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import activity
from ..geo import clear_states, refill_states, tender_states
from ..enrich import DONE_KEY
from ..compliance import (
    BlockedSourceError,
    RobotsDisallowedError,
    assert_not_blocked,
    user_agent,
)
from ..db import SessionLocal
from ..models import ConnectorRun, Source, Tender, utcnow
from ..retention import DEFAULT_RETENTION_DAYS, cutoff_date
from ..schemas import RunSummary, TenderRecord

log = logging.getLogger(__name__)

APPROVED_SOURCES_FILE = (
    Path(__file__).resolve().parents[2] / "config" / "approved_sources.yaml"
)
ROBOTS_RECHECK = timedelta(days=7)
# Flush a long backfill to disk periodically rather than in one giant transaction.
COMMIT_EVERY = 200
# Rows checked and inserted per database round trip. Neon is ~300 ms away from
# the fetching laptop, and one SELECT (plus one INSERT) per row held a crawl to
# a few rows a second whatever the portal's own pace.
UPSERT_BATCH = 50


def _insert_new(db: Session):
    """INSERT INTO tenders that skips a (source, ref) another writer just added."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:                                   # SQLite, under test
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    return dialect_insert(Tender).on_conflict_do_nothing(
        index_elements=["source_id", "external_ref"])


def load_approved_sources() -> dict[str, dict]:
    """Domains a human has manually verified. No entry -> the connector refuses to run.

    One state's permissive robots.txt says nothing about another's, so every domain
    is approved individually (required for the Tier-2 GePNIC instances).
    """
    if not APPROVED_SOURCES_FILE.exists():
        return {}
    data = yaml.safe_load(APPROVED_SOURCES_FILE.read_text(encoding="utf-8")) or {}
    out = {}
    for entry in data.get("sources", []):
        domain = entry["domain"].lower()
        if domain.startswith("env:"):   # an address kept out of the repository
            domain = (urlsplit(os.environ.get(entry["domain"][4:], "")).hostname or "").lower()
        if domain:
            out[domain] = entry
    return out


def _block_gem(request: httpx.Request) -> None:
    """httpx hook: fires per request, so redirects are checked too."""
    assert_not_blocked(str(request.url))


# Kept in raw_payload: a fingerprint of the listing as last applied. See _upsert.
FP_KEY = "_listing_fp"
# Listing fields that change on every crawl without the tender changing: CPPP's
# detail link carries a fresh token each fetch, and a row's serial shifts as new
# tenders are published above it. Fingerprinted, they made every known CPPP row
# look changed, so each one was loaded whole from Neon and rewritten.
FP_VOLATILE = {"url", "serial"}


class BaseConnector(ABC):
    source_name: str
    base_url: str
    license: str | None = None
    rate_limit_seconds: float = 2.0
    paths: tuple[str, ...] = ("/",)  # paths robots.txt must permit for us to run
    max_retries: int = 4
    # Set per instance (__init__, run); None here only so a connector built
    # without __init__ still works. Never a list here: it would be shared.
    states_todo: list[int] | None = None
    # True when fetch_batch drives a real browser. Such a connector cannot run in
    # a serverless function -- there is no Chromium there and no room in a 300s
    # ceiling for one -- so /cron/ingest skips it rather than logging the same
    # ImportError every night. It still runs from app/scheduler.py on a host that
    # has a browser.
    requires_browser: bool = False
    # Set by a connector that can see the portal's own count of what it
    # publishes; persisted to the source row at the end of a run. None where the
    # portal publishes no such number.
    listing_total: int | None = None

    def __init_subclass__(cls, **kw):
        """Rule #1 at class-definition time: a GeM connector cannot even be declared."""
        super().__init_subclass__(**kw)
        if getattr(cls, "base_url", None):
            assert_not_blocked(cls.base_url)

    def __init__(self, session_factory=SessionLocal, client: httpx.Client | None = None):
        assert_not_blocked(self.base_url)
        self.session_factory = session_factory
        self._last_request = 0.0
        # One pace for every thread a connector fetches with (the partner reads
        # several notice pages at once): request starts stay rate_limit apart.
        self._pace = threading.Lock()
        # Seconds this thread has spent waiting for that pace, ever: ours, not the site's.
        self._waited = threading.local()
        # Why the last robots check said no. "Unreachable" and "disallowed" are very
        # different operational problems and must not be reported as the same thing.
        self.robots_reason: str | None = None
        # Ids this run created, for whoever reads their documents next. On the
        # instance, never the class: a shared list would hand one run's rows to
        # another.
        self.created_ids: list[int] = []
        # Changed rows whose states are filled once their batch commits.
        self.states_todo: list[int] = []
        self._client = client or httpx.Client(
            headers={"User-Agent": user_agent()},
            timeout=httpx.Timeout(45.0),
            follow_redirects=True,
            event_hooks={"request": [_block_gem]},
        )

    # ---- HTTP ----

    @property
    def host(self) -> str:
        return (urlsplit(self.base_url).hostname or "").lower()

    def get(self, url: str, **kwargs) -> httpx.Response:
        """Rate-limited GET with exponential backoff (rules #3, #4)."""
        return self.request("GET", url, **kwargs)

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """get(), for any method: a search form that only answers POST."""
        assert_not_blocked(url)
        delay = self.rate_limit_seconds
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            queued = time.monotonic()
            with self._pace:
                wait = self._last_request + self.rate_limit_seconds - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._last_request = time.monotonic()
            self._waited.total = getattr(self._waited, "total", 0.0) + time.monotonic() - queued
            try:
                resp = self._client.request(method, url, **kwargs)
            except BlockedSourceError:
                raise
            except httpx.HTTPError as exc:
                last_exc = exc
                self._waited.busy = True       # partner.py eases off on this
                log.warning("%s: %s (attempt %d)", self.source_name, exc, attempt + 1)
            else:
                # 429/5xx are the site telling us to slow down. We slow down; we do
                # not rotate proxies or otherwise evade the limit (rule #3).
                if resp.status_code == 429 or resp.status_code >= 500:
                    self._waited.busy = True
                    last_exc = httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp
                    )
                    log.warning(
                        "%s: HTTP %s, backing off", self.source_name, resp.status_code
                    )
                else:
                    return resp
            if attempt < self.max_retries - 1:
                time.sleep(delay)
                delay *= 2
        raise last_exc or httpx.HTTPError("request failed")

    # ---- Compliance ----

    def check_robots_allowed(self, paths: Iterable[str]) -> bool:
        """Fetch and evaluate robots.txt for the paths we need. Fails closed.

        Returns a plain bool (any falsehood means do not fetch); the reason is left
        on self.robots_reason for the operator-facing log.
        """
        self.robots_reason = None
        robots_url = urljoin(self.base_url, "/robots.txt")
        assert_not_blocked(robots_url)
        try:
            # Via self.get so a flaky network gets the same retry/backoff as any other
            # request -- a dropped connection should not read as "we are unwelcome".
            resp = self.get(robots_url)
        except httpx.HTTPError as exc:
            self.robots_reason = (
                f"could not reach {robots_url} ({exc}); refusing until it answers"
            )
            log.error("%s: robots.txt unreachable (%s) -> refusing", self.source_name, exc)
            return False

        if resp.status_code in (401, 403):
            # Access to the rules themselves is restricted; assume we are not welcome.
            self.robots_reason = f"robots.txt returned HTTP {resp.status_code} (access restricted)"
            log.error(
                "%s: robots.txt returned %s -> refusing", self.source_name, resp.status_code
            )
            return False
        if resp.status_code >= 500:
            self.robots_reason = f"robots.txt returned HTTP {resp.status_code} (server error)"
            log.error(
                "%s: robots.txt HTTP %s -> refusing", self.source_name, resp.status_code
            )
            return False
        if resp.status_code >= 400:
            # RFC 9309: robots.txt unavailable (404/410) means crawling is unrestricted.
            log.info(
                "%s: no robots.txt (HTTP %s) -> allowed", self.source_name, resp.status_code
            )
            return True

        parser = RobotFileParser()
        parser.parse(resp.text.splitlines())
        ua = user_agent()
        for path in paths:
            url = urljoin(self.base_url, path)
            if not parser.can_fetch(ua, url) or not parser.can_fetch("*", url):
                self.robots_reason = f"robots.txt disallows {path}"
                log.error("%s: robots.txt disallows %s -> refusing", self.source_name, path)
                return False
        return True

    def _approval(self) -> dict:
        entry = load_approved_sources().get(self.host)
        if not entry:
            raise RobotsDisallowedError(
                f"{self.host!r} is not in config/approved_sources.yaml. A human must "
                "verify its robots.txt and terms and add it there before it can run."
            )
        return entry

    def ensure_source_row(self, db: Session) -> Source:
        src = db.execute(
            select(Source).where(Source.name == self.source_name)
        ).scalar_one_or_none()
        if src is None:
            src = Source(name=self.source_name, base_url=self.base_url, license=self.license)
            db.add(src)
        src.base_url = self.base_url
        src.license = self.license
        src.rate_limit_seconds = self.rate_limit_seconds
        db.flush()
        return src

    def robots_allowed_cached(self, db: Session, src: Source) -> bool:
        """Weekly re-check; the cached answer is reused in between (rule #2).

        Only a positive answer is cached. A refusal is re-checked on the next run,
        because we cannot tell a real Disallow from a dropped connection, and one
        bad network moment must not mute a source for a week. The cost of being
        wrong in this direction is a single extra robots.txt request per run.
        """
        fresh = (
            src.robots_txt_checked_at is not None
            and utcnow() - src.robots_txt_checked_at < ROBOTS_RECHECK
        )
        if fresh and src.robots_txt_allowed:
            return True
        allowed = self.check_robots_allowed(self.paths)
        src.robots_txt_checked_at = utcnow()
        src.robots_txt_allowed = allowed
        db.flush()
        return allowed

    # ---- Per-source implementation ----

    @abstractmethod
    def fetch_batch(self, since: datetime | None) -> Iterator[dict]:
        """Yield raw source records."""

    @abstractmethod
    def normalize(self, raw: dict) -> TenderRecord:
        """Map one raw record onto TenderRecord."""

    def committed(self) -> None:
        """Called after each commit of fetched rows; GeM records its page here."""

    # ---- Orchestration ----

    def run(
        self, since: datetime | None = None, deadline: float | None = None
    ) -> RunSummary:
        """`deadline` is a time.monotonic() value to stop by, not a duration.

        Needed because /cron/ingest runs against a hard 300s function ceiling and
        a single connector can outlast it on its own -- CPPP alone is 3s a page.
        Checking a budget only between connectors, which is what this did first,
        never gets the chance to fire, and the function is killed mid-request
        with no response at all. Stopping here costs nothing: rows commit in
        batches as they arrive, and the next run's overlapping `since` window
        re-reads whatever this one did not reach.
        """
        summary = RunSummary(source=self.source_name)
        self.created_ids = []           # a second run() must start clean
        self.states_todo = []           # changed rows whose states are refilled after each commit
        db = self.session_factory()
        src = None
        try:
            self._approval()
            src = self.ensure_source_row(db)
            # One guard, here, because every caller routes through run(): the
            # scheduler, the CLI, /cron/ingest and the dashboard button. Checked
            # before robots, since asking a portal we have switched off whether
            # we may read it is a request that should not happen at all.
            if not src.enabled:
                summary.status = "disabled"
                summary.message = "switched off by an operator; nothing was fetched"
                db.commit()
                return summary
            if not self.robots_allowed_cached(db, src):
                src.active = False
                summary.status = "refused"
                summary.message = self.robots_reason or (
                    "robots.txt disallows the paths this connector needs"
                )
                db.commit()
                return summary

            src.active = True
            activity.beat("fetching", f"{self.source_name}: starting")
            # A row the purge would delete the moment it lands is not worth
            # writing. CPPP's "latest active tenders" listing is not actually
            # filtered to active ones past roughly page 1000 -- one ten-minute
            # stretch of backfilling produced 1,487 already-closed rows -- so
            # without this the crawl writes rows for the next purge to delete.
            # The condition mirrors purge_expired's exactly, grace period and
            # all, so the two can never disagree about what "expired" means.
            # Retention unset (archive mode) keeps everything, as before.
            expiry_cutoff = (
                None if DEFAULT_RETENTION_DAYS is None
                else cutoff_date(DEFAULT_RETENTION_DAYS)
            )
            batch: list[TenderRecord] = []

            def save() -> None:
                nonlocal batch
                if batch:
                    summary.new += self._upsert_many(db, src, batch)
                    batch = []
                # Record the portal's own total as soon as it is known, not
                # at the end: a shard walking 1,600 pages runs for hours, and
                # "how much is left" is a question worth answering while it
                # is still running rather than once it no longer matters.
                if self.listing_total is not None and src.listing_total != self.listing_total:
                    src.listing_total = self.listing_total
                    src.listing_total_at = utcnow()
                db.commit()
                self.committed()
                refill_states(db, self.states_todo or [])
                db.commit()             # refill may only have read; leave nothing open

            db.commit()                 # no transaction open while the portal is opened
            for raw in self.fetch_batch(since):
                # Checked on a None too: a stretch of rows already held yields nothing else.
                if deadline is not None and time.monotonic() >= deadline:
                    summary.message = (
                        f"stopped at the time budget after {summary.fetched} records"
                    )
                    log.warning("%s: %s", self.source_name, summary.message)
                    break
                if raw is None:         # the connector is about to wait, perhaps for long
                    save()
                    continue
                summary.fetched += 1
                try:
                    record = self.normalize(raw)
                except Exception as exc:  # one bad row must not kill the run
                    summary.errors += 1
                    log.warning("%s: normalize failed: %s", self.source_name, exc)
                    continue
                if (
                    expiry_cutoff is not None
                    and record.deadline is not None
                    and record.deadline < expiry_cutoff
                ):
                    summary.skipped += 1
                    continue
                batch.append(record)
                # Written before every commit, so a commit always covers all
                # rows fetched up to it.
                if len(batch) >= UPSERT_BATCH or summary.fetched % COMMIT_EVERY == 0:
                    summary.new += self._upsert_many(db, src, batch)
                    batch = []
                    activity.beat("fetching", f"{self.source_name}: {summary.fetched:,} read,"
                                              f" {summary.new:,} new")
                # Commit as we go. A full CPPP backfill is ~3,200 pages over a
                # couple of hours; holding that in one transaction means a failure
                # on the last page throws away every row before it.
                if summary.fetched % COMMIT_EVERY == 0:
                    save()
                    log.info("%s: committed %d records so far, %d new", self.source_name,
                             summary.fetched, summary.new)
            if batch:
                summary.new += self._upsert_many(db, src, batch)
            summary.updated = (
                summary.fetched - summary.new - summary.skipped - summary.errors
            )
            # What the portal says it publishes, if this connector saw it. Kept
            # on the source row so the dashboard can report what is left to
            # collect rather than only what we already hold.
            if self.listing_total is not None:
                src.listing_total = self.listing_total
                src.listing_total_at = utcnow()
            db.commit()
            self.committed()
            refill_states(db, self.states_todo or [])
        except (BlockedSourceError, RobotsDisallowedError) as exc:
            db.rollback()
            summary.status = "refused"
            summary.message = str(exc)
        except Exception as exc:
            db.rollback()
            summary.status = "error"
            summary.errors += 1
            summary.message = str(exc)
            log.exception("%s: run failed", self.source_name)
        finally:
            summary.finished_at = utcnow()
            db.add(
                ConnectorRun(
                    source_id=src.id if src is not None else None,
                    source_name=self.source_name,
                    started_at=summary.started_at,
                    finished_at=summary.finished_at,
                    status=summary.status,
                    fetched=summary.fetched,
                    new=summary.new,
                    updated=summary.updated,
                    errors=summary.errors,
                    message=summary.message,
                )
            )
            db.commit()
            db.close()
        return summary

    def _upsert(self, db: Session, src: Source, rec: TenderRecord) -> int:
        """Returns 1 if the row was created, 0 if it already existed."""
        return self._upsert_many(db, src, [rec])

    def _upsert_many(self, db: Session, src: Source, recs: list[TenderRecord]) -> int:
        """Returns how many rows were created.

        Most of a crawl is listings we already hold, unchanged. Loading each
        whole row to find that out was the bulk of Neon's transfer (the free
        plan has 5 GB a month); a fingerprint of what the listing said last time
        answers it in a few bytes, and only a changed listing is loaded. The
        whole batch's fingerprints come back in one query.
        """
        hits = {
            ref: (tid, fp)
            for ref, tid, fp in db.execute(
                select(Tender.external_ref, Tender.id, Tender.raw_payload[FP_KEY].as_string())
                .where(Tender.source_id == src.id,
                       Tender.external_ref.in_({r.external_ref for r in recs}))
            )
        }
        prepared = [(rec, *self._fingerprint(rec)) for rec in recs]
        # Every changed listing in one query, rather than a load per row: the
        # loop's db.get then finds each one already in the session. Kept in a
        # variable because the session holds its rows only weakly.
        changed = [hits[r.external_ref][0] for r, _, fp in prepared
                   if r.external_ref in hits and hits[r.external_ref][1] != fp]
        loaded = db.execute(select(Tender).where(Tender.id.in_(changed))).scalars().all()             if changed else []
        created: dict[str, dict] = {}
        for rec, values, fp in prepared:
            self._apply(db, src, rec, values, fp, hits.get(rec.external_ref), created)
        del loaded
        if created:
            # One multi-row INSERT for the batch, returning the ids now. Whoever
            # runs next wants to read the documents behind exactly these rows,
            # and the general queue is ordered by soonest deadline -- a bid
            # closing in a fortnight sits behind every one closing tomorrow, so
            # "enrich after crawling" would not reach today's new bids for hours.
            #
            # ON CONFLICT DO NOTHING: two crawls of the same listing (the Daily
            # run's pages 1-500 and a deep crawler from 501, as the listing shifts
            # under them) can insert the same bid moments apart, and the loser's
            # unique-key error used to end its whole crawl. The row is there
            # either way; only the inserts that happened count as new.
            ids = list(db.execute(
                _insert_new(db).returning(Tender.id),
                [{"source_id": src.id, "external_ref": ref, **v} for ref, v in created.items()],
            ).scalars())
            self.created_ids.extend(ids)
            return len(ids)
        return 0

    @staticmethod
    def _fingerprint(rec: TenderRecord) -> tuple[dict, str]:
        values = rec.model_dump()
        values.pop("external_ref")
        stable = {
            **values, "source_url": None,
            "raw_payload": {k: v for k, v in (values.get("raw_payload") or {}).items()
                            if k not in FP_VOLATILE},
        }
        return values, hashlib.sha1(
            json.dumps(stable, sort_keys=True, default=str).encode()).hexdigest()

    def _apply(self, db: Session, src: Source, rec: TenderRecord, values: dict, fp: str,
               hit: tuple | None, created: dict[str, dict]) -> None:
        if hit is not None and hit[1] == fp:
            return
        values["raw_payload"] = {**(values.get("raw_payload") or {}), FP_KEY: fp}
        if hit is None:
            # A listing can repeat inside one batch: the later copy is the
            # fresher one, and replacing it here keeps the INSERT to one row.
            raw = values["raw_payload"]
            # Its states, worked out once now rather than by every state filter
            # (tenders.states, read by geo.state_clause).
            values["states"] = tender_states(src.name, values.get("title"), values.get("organization"),
                                             values.get("department"), raw.get("office"),
                                             raw.get("organisation_chain"))
            created[rec.external_ref] = values
            return
        existing = db.get(Tender, hit[0])

        old_payload = existing.raw_payload if isinstance(existing.raw_payload, dict) else {}
        # MERGE raw_payload, never replace it. app/enrich.py writes what it reads
        # out of the bid document into this same column -- emd_amount, links,
        # bid_type, the enriched-already marker -- and a plain setattr wiped all
        # of it every time the listing was crawled again. The listing's own keys
        # still win, because that is the fresher copy of what the listing says.
        values["raw_payload"] = {**old_payload, **(values.get("raw_payload") or {})}

        # A listing that does not publish a value must not erase one we already
        # read off the document. Unconditional: "the source stopped saying" is
        # never a reason to forget, whatever put the number there.
        if values.get("estimated_value") is None and existing.estimated_value is not None:
            values.pop("estimated_value", None)

        if old_payload.get(DONE_KEY):
            # These two come out better from the document than from the card,
            # which is the entire reason enrichment reads it: the card truncates
            # the title at ~33 characters and names only the ministry. Re-crawling
            # must not undo that, and the enriched marker means no second pass
            # would come along to fix it.
            if len(values.get("title") or "") < len(existing.title or ""):
                values.pop("title", None)
            if existing.organization:
                values.pop("organization", None)

        for key, val in values.items():
            setattr(existing, key, val)
        # Only a real change counts. Every re-crawled row used to get a new
        # timestamp, and each site instance then re-downloaded all of them
        # (matching._candidates) -- Neon free-plan transfer spent on nothing.
        if db.is_modified(existing):
            existing.last_updated_at = utcnow()
            # The texts may have changed; so may the states they name. Not
            # worked out from this copy: it was loaded pages ago, and enrichment
            # may have saved newer text since. Filled from the saved row once
            # this batch commits (run -> refill_states).
            clear_states(existing)
            if self.states_todo is None:
                self.states_todo = []
            self.states_todo.append(existing.id)

    def close(self) -> None:
        self._client.close()
