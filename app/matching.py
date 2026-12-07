"""Company profile -> tender matching.

Why this is title-driven rather than category-driven: `tenders.category` and
`tenders.estimated_value` are null on 100% of rows from both live connectors.
CPPP and MP eProcurement publish neither on the listing page (value lives on a
per-tender detail page; category is never published as a field at all). So the
sector a tender belongs to has to be *derived from its title*, and any scoring
that depends on a tender's declared value has to degrade to "unknown does not
disqualify" -- the same rule `dedup.values_match` already follows.

The weights below are calibration knobs, not constants of nature. They were set
against the live MP listing; retune them when the corpus grows.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections import namedtuple
from dataclasses import dataclass
from functools import lru_cache
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .db import SessionLocal, memo
from .districts import DISTRICTS
from .models import Tender, today_ist

# ---- Sector taxonomy -------------------------------------------------------
# Derived from the real mptenders.gov.in listing, not invented. A tender may
# land in more than one sector (a solar EPC contract is both power and civil),
# which is more honest than forcing a single label.

SECTOR_PATTERNS: dict[str, tuple[str, str]] = {
    "electrical_power": (
        "Electrical & power infrastructure",
        r"kv\b|kva\b|mva\b|\bptr\b|\bbay\b|feeder|bifurcat|substation|sub-station|"
        r"\bs/s\b|transformer|electrificat|transmission|\bht\b|\blt\b|switchgear|"
        r"solar|power\s+(?:project|plant|supply)|electric",
    ),
    "vehicle_hire": (
        "Vehicle hiring & transport",
        # No \bbus\b: in MP power tenders "BUS" is a busbar, and "Bus Stand" is a
        # locality being electrified. Neither is a vehicle contract.
        r"vehicle|bolero|\bjeep\b|pickup|sedan|\bcar\b|\btaxi\b|tata\s*407|"
        r"light\s+motor|transport",
    ),
    "civil_construction": (
        "Civil construction & roads",
        r"construction|\broad\b|paver|building|civil|bridge|culvert|drain|"
        r"boundary\s+wall|renovat|\brcc\b|earthwork|\bepc\b",
    ),
    "medical_pharma": (
        "Medical & pharmaceutical",
        r"medicine|medical|\bdrug|surgical|hospital|pharma|patholog|diagnostic|"
        r"x-?ray|ambulance",
    ),
    "it_services": (
        "IT, software & electronics",
        r"computer|software|laptop|printer|network|cctv|server|\bit\b|hardware|"
        r"scanner|\bups\b|website|digital",
    ),
    "office_supplies": (
        "Office supplies & furniture",
        r"station[ae]ry|furniture|watercooler|water\s+cooler|\bro\b|printing|"
        r"photocop|\bdesk\b|chair|cupboard",
    ),
    "maintenance_amc": (
        "Maintenance, AMC & servicing",
        r"\bamc\b|\bcamc\b|servicing|maintenance|\brepair|overhaul|upkeep",
    ),
    "agriculture": (
        "Agriculture & allied inputs",
        # No "irrigation": on this portal it nearly always means an AG (pump)
        # feeder, i.e. an electrical job. Real canal work still hits civil.
        r"pesticide|insecticide|fertili[sz]er|\bseed\b|chlorpyrifos|agricultur|"
        r"\bcrop\b|manure",
    ),
    "industrial_supply": (
        "Industrial supplies & spares",
        r"consumable|spare|flame\s+arrestor|steam\s+seal|\bvalve\b|\bpump\b|"
        r"bearing|boiler|turbine|\bpipe\b|compressor|lubricant",
    ),
    "manpower_security": (
        "Manpower, security & housekeeping",
        r"manpower|security|\bguard\b|housekeeping|outsourc|\blabour\b|"
        r"sanitation|cleaning|deployment\s+of",
    ),
    "scrap_auction": (
        "Scrap & asset disposal",
        r"\bscrap\b|auction|disposal|condemn",
    ),
}

_COMPILED = {
    key: (label, re.compile(pat, re.I)) for key, (label, pat) in SECTOR_PATTERNS.items()
}
# The same patterns without re.I, for titles already lower-cased: every pattern
# above is lower-case, and re.I case-folds every character it compares. Scoring
# runs these on every open tender.
_LOWER = {key: re.compile(pat) for key, (_label, pat) in SECTOR_PATTERNS.items()}


def _anchors(pattern: str) -> tuple[str, ...]:
    """The literal text each top-level alternative of a pattern must start with:
    'x-?ray' -> 'x', r'\\bdrug' -> 'drug', r'power\\s+(?:plant|...)' -> 'power'.

    A title containing none of them cannot match, and `in` is a C substring
    search, so this rules out most titles before the regex runs at all.
    """
    alts, depth, cur = [], 0, ""
    for ch in pattern:
        if ch == "|" and depth == 0:
            alts.append(cur)
            cur = ""
            continue
        depth += (ch == "(") - (ch == ")")
        cur += ch
    alts.append(cur)
    out = []
    for alt in alts:
        lit = ""
        for ch in alt.removeprefix(r"\b"):
            if ch in "?*{":          # the character before is optional
                lit = lit[:-1]
                break
            if not (ch.isalnum() or ch in "-/"):
                break
            lit += ch
        if not lit:
            raise ValueError(f"alternative {alt!r} starts with no literal")
        out.append(lit)
    return tuple(out)


_ANCHORS = {key: _anchors(pat) for key, (_label, pat) in SECTOR_PATTERNS.items()}

SECTOR_LABELS = {key: label for key, (label, _) in SECTOR_PATTERNS.items()}

# Districts, for the "where do you operate" question. Matched against the
# organisation/department text, which is where GePNIC actually puts the place
# ("District Excise Office Gwalior", "Chief Engineer(R and M)-Jabalpur").
# Every state and UT, grouped by state in app/districts.py.
ALL_DISTRICTS = tuple(sorted({d for ds in DISTRICTS.values() for d in ds}))

# States/UTs. MP's districts alone were dead weight on the national corpus: 95% of
# rows come from CPPP, whose buyers are ministries that never name an MP district.
# Measured before this was added: 1 of 488 matches earned a district bonus.
STATES = (
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa",
    "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala",
    "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland",
    "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura",
    "Uttar Pradesh", "Uttarakhand", "West Bengal", "Delhi", "Jammu and Kashmir",
    "Ladakh", "Puducherry", "Chandigarh", "Andaman and Nicobar",
)

# ---- Weights (tune these, not the logic) -----------------------------------
# A flat "sector matched" bonus made the score a binary flag with noise on top:
# measured on the live corpus, 397 of 488 matches (81%) landed in one 10-point
# bucket. So the sector award is now split -- a base for matching at all, plus a
# strength term for *how emphatically* the title matches, which spreads rows that
# previously tied.
SECTOR_BASE = 18            # any sector overlap at all
SECTOR_INFORM = 32          # ...plus this much, scaled by how informative the hit was
SECTOR_EXTRA = 6            # per additional overlapping sector
SECTOR_EXTRA_CAP = 12
KEYWORD_WEIGHT = 12         # per distinct company keyword found in the title
KEYWORD_CAP = 36
GEO_WEIGHT = 12             # district or state named in the buyer/title text
BUYER_WEIGHT = 14           # a buyer the company said it wants to work with
DEFAULT_MIN_LEAD_DAYS = 7

# Lead time is deliberately NOT scored. It was worth up to 10 points for closing
# *later*, which is backwards -- the tender closing soonest is the one you must act
# on first -- and it added 10 points of noise to every row. It is the sort
# tiebreaker in find_matches instead, and still reported as a reason.


def derive_sectors(*texts: str | None) -> set[str]:
    """Which sectors a tender belongs to, read off its title/org/department."""
    blob = " ".join(t for t in texts if t)
    if not blob.strip():
        return set()
    return {key for key, (_, pat) in _COMPILED.items() if pat.search(blob)}


# One entry per (sector, title) pair the corpus can produce: rows x the sectors
# on a profile. At 8192 -- sized when the corpus was ~8k rows -- a 25k-row search
# measured 1,334 hits against 83,378 misses, so the memo was pure overhead and
# every title paid the regex twice. Size it for the corpus, not for a past one.
_TERM_CACHE = 250_000


# Terms read out of a candidates snapshot (load_snapshot): {sector: {title:
# terms}}, and every title the snapshot covered. A covered title missing from a
# sector's dict hit nothing there. Assigned once, whole, never mutated.
_SEEDED: dict[str, dict[str, frozenset[str]]] = {}
_SEEDED_TITLES: frozenset[str] = frozenset()
_NO_TERMS: frozenset[str] = frozenset()


def sector_terms(sector: str, title: str | None) -> frozenset[str]:
    """The distinct terms of a sector's pattern that the title actually hit.

    Returns a frozenset so a caller cannot corrupt the cache: within one search
    each (sector, title) is asked for twice -- once to build the corpus term
    frequencies, once to score and explain the row -- and the regex is the
    single most expensive thing in the request. A title the snapshot covered
    is answered from it, with no regex at all.
    """
    if title in _SEEDED_TITLES:
        return _SEEDED[sector].get(title, _NO_TERMS)
    return _sector_terms(sector, title)


@lru_cache(maxsize=_TERM_CACHE)
def _sector_terms(sector: str, title: str | None) -> frozenset[str]:
    low = (title or "").lower()
    if not any(a in low for a in _ANCHORS[sector]):
        return frozenset()
    return frozenset(m.strip() for m in _LOWER[sector].findall(low) if m.strip())


def build_idf(rows, sectors, keywords=()) -> dict[str, float]:
    """How informative each matched term is, over the candidate set.

    Measured on the live corpus: 375 of 449 sector matches hit exactly one term,
    and that term was nearly always "maintenance" or "repair" -- words that appear
    in a large share of all government tenders regardless of trade. Counting them
    the same as "chlorpyrifos" is what collapsed 82% of results into one bucket.

    Standard inverse document frequency, normalised to 0..1: a term matching almost
    every candidate scores ~0, a term matching one scores ~1.
    """
    df: dict[str, int] = {}
    for row in rows:
        seen: set[str] = set()
        for sec in sectors:
            seen |= sector_terms(sec, row.title)
        # The company's own keywords are measured the same way, or a keyword that
        # matches half the corpus would keep its full weight by simply being absent
        # from the table.
        seen.update(_keyword_hits(keywords, row.title))
        for term in seen:
            df[term] = df.get(term, 0) + 1
    n = max(len(rows), 1)
    ceiling = math.log(n + 1)
    if ceiling <= 0:
        return {t: 1.0 for t in df}
    return {t: min(1.0, math.log((n + 1) / c) / ceiling) for t, c in df.items()}


def term_informativeness(terms, idf) -> float:
    """1.0 when we have no corpus to compare against -- a lone tender is scored on
    its own terms, which is what match_score's standalone callers expect."""
    if not terms:
        return 0.0
    if not idf:
        return 1.0
    return max(idf.get(t, 1.0) for t in terms)


# One pass for every state instead of 34 searches. No state name contains
# another, so a single alternation finds exactly what the 34 did.
_STATE_RE = re.compile(r"\b(" + "|".join(re.escape(s) for s in STATES) + r")\b", re.I)
_STATE_OF = {s.lower(): s for s in STATES}


def derive_states(*texts: str | None) -> set[str]:
    blob = " ".join(t for t in texts if t)
    return {_STATE_OF[m.lower()] for m in _STATE_RE.findall(blob)}


def _buyer_hits(wanted, *texts: str | None) -> list[str]:
    """Buyer names match as case-insensitive substrings, not word-bounded: the
    questionnaire offers the exact strings out of `tenders.organization`, and
    "Ministry of Railways" must still match inside a longer department chain.
    """
    blob = " ".join(t for t in texts if t).lower()
    return sorted({b for b in (wanted or []) if (b or "").strip() and b.strip().lower() in blob})


def district_names(district: str) -> tuple[str, ...]:
    """'Ballari (Bellary)' -> ('Ballari', 'Bellary'): tenders use either name."""
    return tuple(p.strip() for p in re.split(r"[()]", district) if p.strip())


@lru_cache(maxsize=None)
def _district_re(district: str) -> re.Pattern:
    names = "|".join(re.escape(n) for n in district_names(district))
    return re.compile(rf"\b(?:{names})\b", re.I)


@lru_cache(maxsize=None)
def _district_lower(district: str) -> tuple[str, ...]:
    return tuple(n.lower() for n in district_names(district))


def derive_districts(*texts: str | None, among=None) -> set[str]:
    """Word-bounded: bare containment would find 'Dhar' inside 'Dhariwal'.

    `among` limits the search to those districts. Matching passes the company's
    own few, because testing all ~770 on every candidate row is the difference
    between one regex and hundreds per tender.

    Containment is still the first test: a name that is not in the text at all
    cannot match word-bounded either, and the substring check rules out nearly
    all ~770 at C speed. Every tender card runs this with among=None.
    """
    blob = " ".join(t for t in texts if t)
    if not blob.strip():
        return set()
    low = blob.lower()
    return {d for d in (ALL_DISTRICTS if among is None else among)
            if any(n in low for n in _district_lower(d)) and _district_re(d).search(blob)}


@lru_cache(maxsize=4096)
def _keyword_re(kw: str) -> re.Pattern:
    return re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])")


def _keyword_hits(keywords, title: str) -> list[str]:
    """Whole-word-ish containment. Plain substring would match 'ac' in 'contract'."""
    low = (title or "").lower()
    hits = []
    for kw in keywords or []:
        kw = (kw or "").strip().lower()
        # The plain substring test first: it rules out nearly every title at C
        # speed, and only a title that contains the word pays for the regex.
        if kw and kw in low and _keyword_re(kw).search(low):
            hits.append(kw)
    return hits


# The answers that can be a boundary instead of a leaning. Not every answer can:
# min_lead_days and max_project_value already disqualify, and the exclusions
# always did. These four are the ones that currently only deduct.
STRICT_FIELDS = ("sectors", "keywords", "location", "buyers")
STRICT_LABELS = {
    "sectors": "sector",
    "keywords": "keywords",
    "location": "location",
    "buyers": "buyer",
}


def answered_fields(profile) -> set[str]:
    """The boundary-capable answers this profile actually filled in.

    What "strict" means for someone who never ticked a box in the questionnaire:
    treat every answer they did give as a boundary. Fields left blank stay out,
    because a boundary with nothing behind it would hide the whole corpus.
    """
    got = set()
    if getattr(profile, "sectors", None):
        got.add("sectors")
    if getattr(profile, "keywords", None):
        got.add("keywords")
    if getattr(profile, "districts", None) or getattr(profile, "states", None):
        got.add("location")
    if getattr(profile, "buyers", None):
        got.add("buyers")
    return got


def strict_set(profile, override=None) -> set[str]:
    """Which answers to treat as filters for this search.

    `override` is the page's toggle and wins over the saved answer, including
    when it is an empty set -- that is how "show me everything as a preference"
    is said. None means "no opinion, use what the profile stored".
    """
    if override is not None:
        return {f for f in override if f in STRICT_FIELDS}
    saved = getattr(profile, "strict", None) or []
    return {f for f in saved if f in STRICT_FIELDS}


def match_score(
    profile, tender, today: date | None = None, idf: dict[str, float] | None = None,
    strict: set[str] | None = None,
) -> tuple[int, list[str]] | None:
    """Score one tender against one company profile.

    Returns (score 0-100, human-readable reasons), or None when the tender is
    disqualified outright. `profile` is duck-typed: anything with sectors,
    keywords, districts, min_lead_days and max_project_value works, so both the
    Company ORM row and the CompanyIn pydantic model can be passed directly.
    """
    today = today or today_ist()
    strict = strict_set(profile, strict)
    lead = profile.min_lead_days
    if lead is None:
        lead = DEFAULT_MIN_LEAD_DAYS

    # --- Hard filters: things you cannot bid on are not "weak matches". ---
    if tender.deadline is None:
        return None                      # historical/archival rows, not biddable
    days_left = (tender.deadline - today).days
    if days_left < lead:
        return None                      # already closed, or too soon to prepare
    if tender.status is not None and tender.status != "open":
        return None
    cap = getattr(profile, "max_project_value", None)
    if cap is not None and tender.estimated_value is not None:
        if Decimal(tender.estimated_value) > Decimal(cap):
            return None                  # beyond stated execution capacity
    # A null tender value never disqualifies -- see module docstring.

    # Exclusions are hard, not a penalty. "Never show me railway work" has to mean
    # never: on the live corpus one buyer (Ministry of Railways) is 58% of all rows,
    # so a company that does not do railways is otherwise reading mostly noise.
    if _keyword_hits(getattr(profile, "exclude_keywords", None), tender.title):
        return None
    if _buyer_hits(
        getattr(profile, "exclude_buyers", None), tender.organization, tender.department
    ):
        return None

    # --- Soft scoring ---
    score = 0
    reasons: list[str] = []

    # Title only, deliberately. The department says who is buying, not what is
    # being bought -- classifying by it makes a medical college's scrap auction
    # look like a pharma contract.
    # Only the company's own sector patterns are tested. derive_sectors() runs all
    # 11 and then throws away the ones the company does not work in -- for a
    # single-sector profile that is eleven regexes per row to use one.
    # sector_terms, not a second search: build_idf already ran it on this title,
    # so this is a cache hit where a search was one more regex per row per sector.
    # Per sector, not pooled: 'switchgear' explains an electrical match and must
    # not be offered as the reason a maintenance sector matched as well.
    per_sector = {
        sec: terms for sec in (profile.sectors or [])
        if sec in _COMPILED and (terms := sector_terms(sec, tender.title))
    }
    overlap = set(per_sector)
    if overlap:
        all_terms = frozenset().union(*per_sector.values()) if per_sector else frozenset()
        score += (
            SECTOR_BASE
            + round(SECTOR_INFORM * term_informativeness(all_terms, idf))
            + min(SECTOR_EXTRA * (len(overlap) - 1), SECTOR_EXTRA_CAP)
        )
        # Naming the term that drove the match is what lets a bidder tell a real
        # electrical job from a building repair that merely says "maintenance".
        for sec in sorted(overlap):
            terms = per_sector[sec]
            driver = max(terms, key=lambda t: (idf or {}).get(t, 1.0)) if terms else None
            reasons.append(
                f"sector: {SECTOR_LABELS[sec]}" + (f" (via '{driver}')" if driver else "")
            )

    hits = _keyword_hits(getattr(profile, "keywords", None), tender.title)
    if hits:
        # A keyword the company chose is weighted the same way: matching "cable"
        # across 2,000 tenders says less than matching "chlorpyrifos" across three.
        weight = sum(KEYWORD_WEIGHT * term_informativeness({h}, idf) for h in hits)
        score += round(min(weight, KEYWORD_CAP))
        reasons.append("keywords: " + ", ".join(sorted(hits)))

    # Sector or keyword is mandatory. Without one, every company sees every
    # tender and the whole thing is a listing page with extra steps.
    if not overlap and not hits:
        return None

    # A boundary only binds when there is an answer to bind to: marking sectors
    # strict and then naming none must not hide the entire corpus.
    if "sectors" in strict and profile.sectors and not overlap:
        return None
    if "keywords" in strict and getattr(profile, "keywords", None) and not hits:
        return None

    # Geography is one signal, awarded once: a district hit and its state hit are
    # the same fact stated twice, and paying for both double-counts it.
    places = []
    where = (tender.organization, tender.department, tender.title)
    if profile.districts:
        places += sorted(derive_districts(*where, among=profile.districts))
    if getattr(profile, "states", None):
        places += sorted(derive_states(*where) & set(profile.states))
    if places:
        score += GEO_WEIGHT
        reasons.append("location: " + ", ".join(places))
    elif "location" in strict and (profile.districts or getattr(profile, "states", None)):
        # Districts and states are one answer to a bidder ("where we work"), so
        # one boundary covers both: naming a district and a state means either
        # will do, not that both must match.
        return None

    buyers = _buyer_hits(
        getattr(profile, "buyers", None), tender.organization, tender.department
    )
    if buyers:
        score += BUYER_WEIGHT
        reasons.append("buyer: " + ", ".join(buyers))
    elif "buyers" in strict and getattr(profile, "buyers", None):
        return None

    # Reported, never scored -- see the note by the weights.
    reasons.append(f"closes in {days_left} day{'s' if days_left != 1 else ''}")

    return min(score, 100), reasons


# --- cached digest ----------------------------------------------------------
#
# Scoring walks every open notice and costs seconds on a 25k corpus, so a page
# that only needs totals and a handful of rows must not redo it on each load.
# The digest is everything the pages actually ask for, computed once during the
# scoring pass that already holds the rows, and reused until either the answers
# or the corpus change.
#
# ponytail: process-local dict, so each worker warms it separately and a restart
# clears it. That is fine for one process; move it to Redis keyed on the same
# stamp if this ever runs behind more than one.

_DIGESTS: dict[tuple, "MatchDigest"] = {}
_DIGEST_MAX = 128


@dataclass(frozen=True)
class MatchDigest:
    """What the matches and home pages need, without holding ORM rows.

    Ids only: a cached Tender would be detached from the session that loaded it,
    and the next request would touch a dead instance.
    """

    total: int
    closing_within_7: int
    scored: tuple[tuple[int, tuple[str, ...], int], ...]   # score, reasons, id
    by_deadline: tuple[int, ...]                            # ids, soonest first
    buyers: tuple[tuple[str, int], ...]                     # name, count
    published: tuple[tuple[date, int], ...] = ()            # day, matches published


def _profile_stamp(profile) -> tuple:
    """Any answer that changes the ranking has to change the key."""
    def get(name):
        v = getattr(profile, name, None)
        return tuple(v) if isinstance(v, (list, tuple)) else v

    return (
        get("sectors"), get("keywords"), get("states"), get("districts"),
        get("buyers"), get("exclude_keywords"), get("exclude_buyers"),
        get("min_lead_days"), get("max_project_value"),
        # Which answers bind as filters changes the result set, not just the
        # order, so it has to be part of the key. Without it the page toggle
        # would hand back the previous mode's cached list.
        get("strict"),
    )


def _corpus_stamp(db: Session) -> tuple:
    """Cheap and sufficient: ingest and enrichment bump last_updated_at, retention
    drops rows. Read once per request: the matches page asks for two digests."""
    return memo(db, "corpus_stamp", lambda: tuple(
        db.execute(
            select(func.count(), func.max(Tender.last_updated_at)).select_from(Tender)
        ).one()
    ))


# Only what match_score reads, plus duplicate_of to drop rows that become one.
# Whole rows dragged raw_payload (~1 KB each) across the ocean for every
# candidate: 22k rows measured 150 s from here to us-east-1.
_SCORE_COLUMNS = (Tender.id, Tender.title, Tender.organization, Tender.department,
                  Tender.estimated_value, Tender.status, Tender.deadline,
                  Tender.duplicate_of,
                  # Not scored: the per-day charts count matches by it, which
                  # took one IN (...) query per 500 matches when read back.
                  Tender.published_date)
# One copy of every biddable row's scoring columns, shared by every profile:
# stamp (corpus stamp it reflects), gen (bumped on each full load), rows {id: row},
# list (rows as a list), full_at (monotonic time of the last full load).
_CANDIDATES: dict = {}
_CANDIDATES_LOCK = threading.Lock()
# How far a delta reaches back past the newest timestamp seen: several workers on
# different machines write last_updated_at, and their clocks are not in step.
_CLOCK_SLACK = timedelta(minutes=2)
# A full reload now and then, as a backstop for anything no timestamp records.
# Dedup links and purges both bump last_updated_at now, so the delta sees them;
# each full reload is the whole open corpus from Neon, so it is rare.
_FULL_EVERY_SECONDS = 24 * 3600


def _biddable(row, today: date) -> bool:
    return (row.duplicate_of is None and row.deadline is not None
            and row.deadline >= today and row.status in (None, "open"))


def _load_all(db: Session, today: date) -> dict:
    rows = db.execute(select(*_SCORE_COLUMNS).where(
        Tender.duplicate_of.is_(None), Tender.deadline >= today,
        or_(Tender.status.is_(None), Tender.status == "open"),
    )).all()
    return {r.id: r for r in rows}


def _candidates(db: Session, today: date) -> tuple[tuple, list]:
    """(version, rows): every biddable row's scoring columns.

    Loaded whole once, then kept current by fetching only rows whose
    last_updated_at moved -- usually a handful, against 35 s for all of them.
    Rows past their deadline stay in the set; callers filter by date anyway.
    """
    stamp = _corpus_stamp(db)
    with _CANDIDATES_LOCK:
        c = _CANDIDATES
        if not c:
            # A new serverless instance starts from the snapshot in R2 and then
            # takes only the rows changed since it from Neon, below: a full load
            # is ~18 MB of Neon transfer, paid by every instance Vercel starts.
            snap = load_snapshot() if _snapshots_on() else None
            if snap is not None:
                c.update(snap, gen=0, list=None, full_at=time.monotonic())
            else:
                c.update(stamp=stamp, gen=0, rows=_load_all(db, today), list=None,
                         full_at=time.monotonic(), full_on=today)
        if c["stamp"] != stamp:
            since = c["stamp"][1]
            fresh = db.execute(select(*_SCORE_COLUMNS).where(
                Tender.last_updated_at > since - _CLOCK_SLACK)).all() if since else None
            # A row inserted with an older timestamp than any seen would slip past
            # the delta; more new rows than the delta returned means exactly that.
            if fresh is None or stamp[0] - c["stamp"][0] > len(fresh):
                c.update(rows=_load_all(db, today), gen=c["gen"] + 1,
                         full_at=time.monotonic(), full_on=today)
            else:
                for r in fresh:
                    if _biddable(r, today):
                        c["rows"][r.id] = r
                    else:
                        c["rows"].pop(r.id, None)
            c.update(stamp=stamp, list=None)
        if c["list"] is None:
            c["list"] = list(c["rows"].values())
        if (time.monotonic() - c["full_at"] > _FULL_EVERY_SECONDS
                and not c.get("reloading")):
            c["reloading"] = True
            threading.Thread(target=_reload_candidates, args=(stamp, today),
                             daemon=True).start()
        return (c["stamp"], c["gen"]), c["list"]


def warm_candidates() -> None:
    """Run at server start, in a thread, so the one full load (~35 s from here)
    is not paid by whoever signs in first."""
    try:
        with SessionLocal() as db:
            _candidates(db, today_ist())
    except Exception:
        logging.getLogger(__name__).exception("warming match candidates failed")


def _reload_candidates(stamp: tuple, today: date) -> None:
    """The periodic full load, off the request path. Current rows keep being
    served meanwhile; the stamp taken before the load makes the next delta
    re-read anything written while it ran."""
    try:
        with SessionLocal() as db:
            rows = _load_all(db, today)
        with _CANDIDATES_LOCK:
            _CANDIDATES.update(rows=rows, stamp=stamp, gen=_CANDIDATES["gen"] + 1,
                               list=None, full_at=time.monotonic(), full_on=today)
    except Exception:
        logging.getLogger(__name__).exception("reloading match candidates failed")
    finally:
        _CANDIDATES["reloading"] = False


# ---- candidates snapshot ---------------------------------------------------
#
# Every new Vercel instance used to load all open tenders' scoring columns from
# Neon (~18 MB, and the free plan has 5 GB of transfer a month) and run every
# sector regex over every title (~8 s) before it could show anyone a match.
# /cron/purge writes the candidates, with each title's sector terms, to R2
# once a day; an instance starts from that (R2 charges nothing to read) and
# asks Neon only for the rows changed since, through the usual delta.

SNAPSHOT_KEY = "cache/match-candidates.json.gz"
# The snapshot is kept current by deltas; a full reload this often catches
# anything no timestamp records (a row deleted while still open).
_SNAPSHOT_FULL_EVERY_DAYS = 7
_Row = namedtuple("_Row", [col.key for col in _SCORE_COLUMNS])
# Terms are only valid for the patterns that found them.
_PATTERNS_HASH = hashlib.sha1(
    json.dumps(SECTOR_PATTERNS, sort_keys=True).encode()).hexdigest()[:12]


def _snapshots_on() -> bool:
    """Serverless, with R2 set up. A long-lived server loads once and keeps it."""
    from . import r2
    return bool(os.getenv("VERCEL")) and r2.configured()


def _encode(row) -> list:
    return [v.isoformat() if isinstance(v, date) else str(v) if isinstance(v, Decimal) else v
            for v in row]


def _decode(values: list) -> _Row:
    r = _Row(*values)
    return r._replace(
        estimated_value=Decimal(r.estimated_value) if r.estimated_value is not None else None,
        deadline=date.fromisoformat(r.deadline) if r.deadline else None,
        published_date=date.fromisoformat(r.published_date) if r.published_date else None)


def save_snapshot(db: Session) -> int:
    """Bring the candidates up to date and write them to R2. Returns rows saved.
    Raises r2.R2Error if storage is unavailable."""
    from . import r2
    today = today_ist()
    _candidates(db, today)
    with _CANDIDATES_LOCK:
        c = _CANDIDATES
        if (today - c["full_on"]).days >= _SNAPSHOT_FULL_EVERY_DAYS:
            c.update(rows=_load_all(db, today), gen=c["gen"] + 1, list=None,
                     full_at=time.monotonic(), full_on=today)
        rows = [r for r in c["rows"].values() if _biddable(r, today)]
        stamp, full_on = c["stamp"], c["full_on"]
    # {sector: {term: [row positions]}}: far smaller than terms per title.
    terms: dict[str, dict[str, list[int]]] = {s: {} for s in SECTOR_PATTERNS}
    for i, r in enumerate(rows):
        for sec in SECTOR_PATTERNS:
            for term in sector_terms(sec, r.title):
                terms[sec].setdefault(term, []).append(i)
    body = {"v": 1, "patterns": _PATTERNS_HASH, "full_on": full_on.isoformat(),
            "stamp": [stamp[0], stamp[1].isoformat() if stamp[1] else None],
            "rows": [_encode(r) for r in rows], "terms": terms}
    r2.put(SNAPSHOT_KEY, gzip.compress(json.dumps(body, separators=(",", ":")).encode(), 6),
           "application/gzip")
    return len(rows)


def load_snapshot() -> dict | None:
    """The snapshot as _CANDIDATES fields, seeding sector terms, or None when
    there is none or it cannot be read (the caller then loads from Neon)."""
    global _SEEDED, _SEEDED_TITLES
    from . import r2
    try:
        body = json.loads(gzip.decompress(r2.get(SNAPSHOT_KEY)))
        if body.get("v") != 1:
            return None
        rows = [_decode(v) for v in body["rows"]]
        count, newest = body["stamp"]
        snap = {"rows": {r.id: r for r in rows}, "full_on": date.fromisoformat(body["full_on"]),
                "stamp": (count, datetime.fromisoformat(newest) if newest else None)}
    except Exception:
        logging.getLogger(__name__).exception("no usable match snapshot; loading from the database")
        return None
    if body.get("patterns") == _PATTERNS_HASH:
        seeded: dict[str, dict[str, set]] = {s: {} for s in SECTOR_PATTERNS}
        for sec, by_term in body["terms"].items():
            for term, positions in by_term.items():
                for i in positions:
                    seeded[sec].setdefault(rows[i].title, set()).add(term)
        _SEEDED = {s: {t: frozenset(v) for t, v in d.items()} for s, d in seeded.items()}
        _SEEDED_TITLES = frozenset(r.title for r in rows)
    return snap


def match_digest(db: Session, profile, today: date | None = None,
                 strict: set[str] | None = None) -> MatchDigest:
    """The digest for one profile, computed at most once per corpus change."""
    today = today or today_ist()
    # The override belongs in the key too: the same profile viewed strictly and
    # loosely is two different result sets.
    version, rows = _candidates(db, today)
    key = (_profile_stamp(profile), version, today,
           tuple(sorted(strict)) if strict is not None else None)
    hit = _DIGESTS.get(key)
    if hit is not None:
        return hit

    scored = _score_all(rows, profile, today, strict)
    horizon = today + timedelta(days=7)
    tally: dict[str, int] = {}
    per_day: dict[date, int] = {}
    soon = 0
    for _s, _r, t in scored:
        if t.organization:
            tally[t.organization] = tally.get(t.organization, 0) + 1
        if t.deadline and t.deadline <= horizon:
            soon += 1
        if t.published_date:
            per_day[t.published_date] = per_day.get(t.published_date, 0) + 1

    digest = MatchDigest(
        total=len(scored),
        closing_within_7=soon,
        scored=tuple((s, tuple(r), t.id) for s, r, t in scored),
        by_deadline=tuple(
            t.id for _s, _r, t in
            sorted((x for x in scored if x[2].deadline),
                   key=lambda x: (x[2].deadline, -x[0]))
        ),
        buyers=tuple(sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))),
        published=tuple(sorted(per_day.items())),
    )
    if len(_DIGESTS) >= _DIGEST_MAX:
        _DIGESTS.clear()
    _DIGESTS[key] = digest
    return digest


def hydrate(db: Session, ids) -> dict[int, Tender]:
    """Fetch just the rows a page is about to print."""
    ids = list(ids)
    if not ids:
        return {}
    rows = db.execute(select(Tender).where(Tender.id.in_(ids))).scalars()
    return {t.id: t for t in rows}


def find_matches(
    db: Session,
    profile,
    limit: int | None = 50,
    today: date | None = None,
    strict: set[str] | None = None,
) -> list[tuple[int, list[str], Tender]]:
    """Rank open tenders for one profile, best first.

    limit=None returns every match. Scoring already walks the whole
    candidate set whatever the limit is, so the full list costs nothing
    extra and is what a caller needs to report a true total rather than
    its own cut-off.

    The cheap, index-friendly filters (deadline, duplicate, status) run in SQL so
    Python only scores tenders that are actually biddable.

    Read from the same cached digest the pages use: scoring a 66k-row corpus
    is seconds of regex, and this re-ran it on every API call.
    """
    d = match_digest(db, profile, today, strict)
    scored = d.scored if limit is None else d.scored[:limit]
    full = hydrate(db, [tid for _s, _r, tid in scored])
    return [(sc, list(reasons), full[tid]) for sc, reasons, tid in scored if tid in full]


def _score_all(candidates, profile, today: date, strict: set[str] | None) -> list:
    """(score, reasons, row) for every match, best first. Rows carry only
    _SCORE_COLUMNS; find_matches loads full rows for the slice it returns."""
    lead = profile.min_lead_days
    if lead is None:
        lead = DEFAULT_MIN_LEAD_DAYS
    cutoff = today + timedelta(days=lead)
    rows = [r for r in candidates if r.deadline >= cutoff]
    # One extra pass over the candidates to learn which terms are common here. It
    # costs the same regexes the scoring pass runs anyway and is what stops a
    # near-universal word like "maintenance" from scoring like a rare one.
    idf = build_idf(rows, profile.sectors or [], getattr(profile, "keywords", None) or [])

    scored = []
    for row in rows:
        result = match_score(profile, row, today=today, idf=idf, strict=strict)
        if result is not None:
            scored.append((result[0], result[1], row))

    # Sort by score, then by soonest deadline: among equally good matches the
    # one closing first is the one you need to act on first.
    scored.sort(key=lambda s: (-s[0], s[2].deadline, s[2].id))
    return scored
