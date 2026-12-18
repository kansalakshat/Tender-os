from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

def utcnow() -> datetime:
    """Naive UTC, matching the naive DateTime columns below."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


IST = timezone(timedelta(hours=5, minutes=30))


def today_ist() -> date:
    """Today in India. Deadlines are Indian calendar dates; the server's own date
    is UTC on Vercel and GitHub Actions, a day behind from 00:00 to 05:30 IST."""
    return datetime.now(IST).date()


def ist(dt: datetime) -> datetime:
    """A naive-UTC column value as India time, for showing to the operator."""
    return dt.replace(tzinfo=timezone.utc).astimezone(IST)


# JSONB on Postgres, plain JSON elsewhere (so tests can run on SQLite).
JSONType = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    license: Mapped[str | None] = mapped_column(Text)  # e.g. "NDSAP", "public-published"
    robots_txt_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    robots_txt_allowed: Mapped[bool | None] = mapped_column(Boolean)
    rate_limit_seconds: Mapped[Decimal] = mapped_column(Numeric, default=2)
    # Health, written by the connector on every run: False when robots refuses.
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Intent, written only by an operator. Separate from `active` precisely
    # because a run overwrites that one, so a source turned off would turn
    # itself back on at the next attempt.
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # The portal's own count of what it publishes, and when we last read it.
    # Lets the dashboard say what is left to collect rather than only what we
    # hold. Null where a portal publishes no total, or none has been seen yet.
    listing_total: Mapped[int | None] = mapped_column()
    listing_total_at: Mapped[datetime | None] = mapped_column(DateTime)


class Tender(Base):
    __tablename__ = "tenders"
    __table_args__ = (
        UniqueConstraint("source_id", "external_ref", name="uq_tenders_source_ref"),
        Index("idx_tenders_deadline", "deadline"),
        Index("idx_tenders_category", "category"),
        Index("idx_tenders_status", "status"),
        # Postgres does not index the referencing side of a foreign key. Without
        # this, deleting one tender scans the table to check nothing points at it,
        # and purging 5,335 rows ran for minutes. See migration 0008.
        Index("idx_tenders_duplicate_of", "duplicate_of"),
        # One buyer's open tenders, and the match cache's staleness check and
        # delta fetch. See migration 0018.
        Index("idx_tenders_live_org", "organization",
              postgresql_where=text("duplicate_of IS NULL")),
        Index("idx_tenders_last_updated", "last_updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    external_ref: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    organization: Mapped[str | None] = mapped_column(Text)
    department: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    estimated_value: Mapped[Decimal | None] = mapped_column(Numeric)
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    published_date: Mapped[date | None] = mapped_column(Date)
    deadline: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str | None] = mapped_column(Text)  # open|closed|awarded|cancelled
    document_url: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    # default=utcnow, not server_default=func.now(): func.now() is the DATABASE
    # clock, which is server-local, while every other timestamp in this schema is
    # Python UTC. Two naive columns on different clocks cannot be compared, and
    # last_updated_at was the worse case -- server-local on insert (here) and UTC
    # on update (BaseConnector._upsert), inside one column. Same reasoning as
    # Company.created_at below.
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    raw_payload: Mapped[dict | None] = mapped_column(JSONType)
    # Cross-source duplicates stay as distinct rows; a periodic fuzzy job links them.
    duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("tenders.id"))
    # Every state the tender is in, worked out once when it is saved (app/geo.py
    # tender_states): "|Rajasthan|", "|Gujarat|Rajasthan|" for a road between
    # two, "|" for none. NULL means not worked out yet. Read by state_clause,
    # so a state filter is a lookup, not a regex over every row (migration 0015).
    states: Mapped[str | None] = mapped_column(Text)


class Company(Base):
    """A bidder's profile: the answers that drive tender matching.

    `contact_email` is first-party account data the company volunteers about
    itself, which is a different thing from compliance rule #7 -- that rule bans
    storing third-party personal data scraped *out of a source*, and is enforced
    on TenderRecord.raw_payload. Nothing here comes from a scrape.
    """

    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Nullable on purpose: an anonymous visitor can still score a profile without
    # signing up. Claiming it later just sets this column.
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    contact_email: Mapped[str | None] = mapped_column(Text)
    # Answers. Lists live as JSON: they are read whole, never queried by element.
    sectors: Mapped[list] = mapped_column(JSONType, default=list)
    keywords: Mapped[list] = mapped_column(JSONType, default=list)
    districts: Mapped[list] = mapped_column(JSONType, default=list)
    states: Mapped[list] = mapped_column(JSONType, default=list)
    buyers: Mapped[list] = mapped_column(JSONType, default=list)
    # Which of the answers above are boundaries rather than leanings. A name in
    # here ("location", "buyers", "sectors", "keywords") turns that answer into
    # a filter: a tender that does not match is not shown at all, instead of
    # being shown with a lower score. Empty for every profile that predates the
    # question, which is the right default -- it is what they were told.
    strict: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    # Exclusions, not preferences: these disqualify rather than deduct.
    exclude_keywords: Mapped[list] = mapped_column(JSONType, default=list)
    exclude_buyers: Mapped[list] = mapped_column(JSONType, default=list)
    min_lead_days: Mapped[int] = mapped_column(default=7)
    max_project_value: Mapped[Decimal | None] = mapped_column(Numeric)
    # Eligibility. Optional, and checked against typical criteria rather than used
    # to filter -- see app/eligibility.py.
    years_in_business: Mapped[int | None] = mapped_column()
    annual_turnover: Mapped[Decimal | None] = mapped_column(Numeric)
    largest_similar_work: Mapped[Decimal | None] = mapped_column(Numeric)
    # How much work can run at once, and how much cash can sit in bid securities.
    # Checked against the estimated value and EMD that app/enrich.py reads off the
    # bid document; before enrichment there was no per-tender figure to test.
    bid_capacity: Mapped[Decimal | None] = mapped_column(Numeric)
    emd_budget: Mapped[Decimal | None] = mapped_column(Numeric)
    registrations: Mapped[list] = mapped_column(JSONType, default=list)
    # default=utcnow, not server_default=func.now(): the DB clock is server-local
    # (IST here) while every timestamp we write in Python is naive UTC. Mixing the
    # two put created_at 5h30m *ahead* of updated_at on the same row.
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CompanyDocument(Base):
    """A file a company uploaded (GST, Udyam, turnover certificate, work order...)
    and the facts read out of it. The file itself lives privately in Cloudflare R2
    under `storage_key`; only these facts live here. See CONTRACT.md.

    The cascade removes rows with their company, but not the R2 objects: any path
    that deletes a company must delete its objects first.
    """

    __tablename__ = "company_documents"
    __table_args__ = (
        Index("ix_company_documents_company", "company_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    # gst|udyam|pan|iso|turnover|work_order|other
    doc_type: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)  # display only
    storage_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # Extracted, then confirmed by the user. Keys per doc_type: CONTRACT.md.
    fields: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False,
                                            server_default="false")
    issued_on: Mapped[date | None] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BuyerAccessRequest(Base):
    """A company's request to post private tenders, and the team's answer.

    One row per company, reused when it asks again. The papers are the
    company's own company_documents rows ({kind: document id}); the files stay in
    R2. A company may post private tenders while status is "approved".
    See app/private_tenders.py and migration 0020.
    """

    __tablename__ = "buyer_access_requests"
    __table_args__ = (
        Index("ix_buyer_access_requests_status", "status", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, unique=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # pending|changes|approved|rejected|revoked
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending",
                                        server_default="pending")
    gstin: Mapped[str] = mapped_column(Text, nullable=False)
    contact_name: Mapped[str] = mapped_column(Text, nullable=False)
    contact_role: Mapped[str] = mapped_column(Text, nullable=False)
    phone: Mapped[str] = mapped_column(Text, nullable=False)
    work_kinds: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    yearly: Mapped[str | None] = mapped_column(Text)
    papers: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    # What the website checked by itself: [{"label", "ok", "detail"}]
    checks: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    reason: Mapped[str | None] = mapped_column(Text)       # shown to the user
    team_note: Mapped[str | None] = mapped_column(Text)    # staff only
    decided_by: Mapped[str | None] = mapped_column(Text)   # the staff email
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PrivateTender(Base):
    """A tender a verified company posts on Tenderleo.

    Kept here, apart from `tenders`, until it passes the checks: nothing in a
    draft or a held tender can reach a public page. Going live writes a normal
    Tender row (source "Tenderleo private") and links it in `tender_id`. The
    contact person, phone and site address stay only in this table.
    """

    __tablename__ = "private_tenders"
    __table_args__ = (
        Index("ix_private_tenders_company", "company_id", "created_at"),
        Index("ix_private_tenders_status", "status"),
        Index("ix_private_tenders_tender", "tender_id"),
        UniqueConstraint("tender_no", name="uq_private_tenders_tender_no"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    # draft|held|live|rejected|removed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft",
                                        server_default="draft")
    title: Mapped[str | None] = mapped_column(Text)
    work: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric)
    unit: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(Text)
    district: Mapped[str | None] = mapped_column(Text)
    site_address: Mapped[str | None] = mapped_column(Text)
    deadline: Mapped[date | None] = mapped_column(Date)
    questions_until: Mapped[date | None] = mapped_column(Date)
    start_date: Mapped[date | None] = mapped_column(Date)
    duration_months: Mapped[int | None] = mapped_column(Integer)
    budget_min: Mapped[Decimal | None] = mapped_column(Numeric)
    budget_max: Mapped[Decimal | None] = mapped_column(Numeric)
    emd: Mapped[Decimal | None] = mapped_column(Numeric)
    payment_terms: Mapped[str | None] = mapped_column(Text)
    min_turnover: Mapped[Decimal | None] = mapped_column(Numeric)
    min_years: Mapped[int | None] = mapped_column(Integer)
    similar_work: Mapped[Decimal | None] = mapped_column(Numeric)
    must_have: Mapped[str | None] = mapped_column(Text)
    preferred: Mapped[str | None] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(Text)
    contact_email: Mapped[str | None] = mapped_column(Text)
    # Migration 0021: the government-style notice (app/private_nit.py).
    # TDLEO_000001, TDLEO_000002, ...: given when the tender first goes live,
    # never reused. None while it is a draft or held.
    tender_no: Mapped[int | None] = mapped_column(Integer)
    reference_no: Mapped[str | None] = mapped_column(Text)      # the buyer's own NIT number
    # Basic details, covers, fee and EMD, work item, BOQ items, openers and TIA,
    # as app/private_nit.py validates them. Never sent to a public API as is.
    nit: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    # Tender documents: [{kind, name, key, size, type, sha256}], files in R2.
    docs: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    submission_end: Mapped[datetime | None] = mapped_column(DateTime)   # UTC
    opening_at: Mapped[datetime | None] = mapped_column(DateTime)       # UTC
    contact_phone: Mapped[str | None] = mapped_column(Text)
    # The last automatic check: [{"label", "ok", "detail"}]
    checks: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    hold_reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(Text)
    tender_id: Mapped[int | None] = mapped_column(
        ForeignKey("tenders.id", ondelete="SET NULL"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    live_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)



class PrivateBid(Base):
    """A company's bid on a live private tender (app/private_bids.py).

    `draft` is what the bidder is still editing; `sealed` is the copy frozen
    with the email code, and the only one that counts. Freezing again before
    bids close replaces it (resubmission); withdrawing empties it. Nobody but
    the bidder sees either before the bid opening.

    draft / sealed hold: bidder {name, role}, fee and emd {mode, instrument,
    ref, date, bank}, docs [{cover, doc, name, key, size, type, sha256}] and
    rates [one per BOQ row]. sealed also keeps the BOQ it was priced on, the
    total, the time and a SHA-256 digest of all of it, shown on the receipt.
    """

    __tablename__ = "private_bids"
    __table_args__ = (
        UniqueConstraint("tender_id", "company_id", name="uq_private_bids_tender_company"),
        UniqueConstraint("tender_id", "bid_no", name="uq_private_bids_tender_bid_no"),
        Index("ix_private_bids_company", "company_id", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tender_id: Mapped[int] = mapped_column(
        ForeignKey("private_tenders.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # draft (never frozen) | submitted | withdrawn
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft",
                                        server_default="draft")
    bid_no: Mapped[int | None] = mapped_column(Integer)     # 7 -> BID_TDLEO_000118_0007
    draft: Mapped[dict] = mapped_column(JSONType, default=dict, server_default="{}")
    sealed: Mapped[dict | None] = mapped_column(JSONType)
    withdrawals: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                             server_default="0")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PrivateQuestion(Base):
    """A bidder's question on a live private tender, and the buyer's answer.
    Answers are shown on the tender page without the asker's name, as a
    corrigendum-style clarification is on CPPP."""

    __tablename__ = "private_questions"
    __table_args__ = (Index("ix_private_questions_tender", "tender_id", "asked_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tender_id: Mapped[int] = mapped_column(
        ForeignKey("private_tenders.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str | None] = mapped_column(Text)
    asked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime)

class BidResult(Base):
    """One finished GeM bid: who bid, at what price, who won. The one exception to
    "only active tenders": kept apart from `tenders`, only result fields, and only
    the last 6 months (purged by `tenders fetch-results`). See CONTRACT.md."""

    __tablename__ = "bid_results"
    __table_args__ = (
        Index("ix_bid_results_end", "bid_end_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    bid_number: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    item: Mapped[str] = mapped_column(Text, nullable=False)
    buyer: Mapped[str | None] = mapped_column(Text)
    department: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[int | None] = mapped_column(Integer)
    bid_end_date: Mapped[date | None] = mapped_column(Date)
    awarded_on: Mapped[date | None] = mapped_column(Date)
    award_value: Mapped[Decimal | None] = mapped_column(Numeric)
    # [{"rank": "L1", "seller": "ABC Pvt Ltd", "price": 12345.0}, ...], cheapest
    # first, at most 10. Business names and prices only, never contact details.
    bidders: Mapped[list] = mapped_column(JSONType, default=list, server_default="[]")
    result_url: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class User(Base):
    """A login. Deliberately thin -- the profile lives on Company.

    `password_hash` is a self-describing scrypt string (see app/auth.py); no plain
    password is ever stored, logged, or returned by any endpoint.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stored lower-cased so "Ops@Acme" and "ops@acme" are the same account.
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # Nullable: an account created through Google has no password and never will.
    # Every password check must treat None as "cannot sign in this way".
    password_hash: Mapped[str | None] = mapped_column(Text)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    # Google's stable subject id, not the email -- people change their address and
    # Google reuses none of these. Unique so two accounts cannot claim one identity.
    google_sub: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Part of every session's stamp (app/auth.py). Signing out bumps it, which
    # revokes every session cookie issued before -- a copied cookie included.
    session_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                                               nullable=False)


class RateLimit(Base):
    """One fixed-window counter per key (app/security.py). In the database, not
    in memory, because serverless instances share nothing else."""

    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    # Epoch seconds: compared as numbers on Postgres and SQLite alike.
    window_start: Mapped[float] = mapped_column(Float, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


class WishlistItem(Base):
    """A tender someone saved to come back to.

    Both foreign keys cascade on delete. Expired tenders are purged daily, and
    a restricting key would have that purge fail the first time a saved tender
    closed -- the whole ingest breaking nightly over a bookmark. A saved tender
    that closes leaves the list, which is what a bidder expects anyway.
    """

    __tablename__ = "wishlist_items"
    __table_args__ = (
        # One save per tender per person: a double-click or a second tab would
        # otherwise store it twice and show it twice.
        UniqueConstraint("user_id", "tender_id", name="uq_wishlist_user_tender"),
        Index("ix_wishlist_user", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tender_id: Mapped[int] = mapped_column(
        ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # "Ready to fill this tender" was pressed: the dashboard lists it as a bid
    # in progress, not just a bookmark.
    participating: Mapped[bool] = mapped_column(Boolean, default=False,
                                                server_default="false")


class SavedSearch(Base):
    """A browse search someone named so they can run it again: the query string
    exactly as /browse puts it in the address bar."""

    __tablename__ = "saved_searches"
    __table_args__ = (Index("ix_saved_search_user", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ConnectorRun(Base):
    __tablename__ = "connector_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"))
    source_name: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # ok|refused|error
    fetched: Mapped[int] = mapped_column(default=0)
    new: Mapped[int] = mapped_column(default=0)
    updated: Mapped[int] = mapped_column(default=0)
    errors: Mapped[int] = mapped_column(default=0)
    message: Mapped[str | None] = mapped_column(Text)
