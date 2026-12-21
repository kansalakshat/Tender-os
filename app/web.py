"""The HTML pages: browse the corpus, or answer the questionnaire once and get
matches on every visit after that.

Routes and the data behind each page live here. The markup is in templates/
(Jinja2, autoescaped), the styling in static/css/site.css and the behaviour in
static/js/. Pages post/read JSON from the existing API with a few lines of
fetch, so there is no python-multipart, no second parsing path, and no filter
logic duplicated out of app/api.py.

Nothing loads from a CDN, and nothing is inline: the site CSP is default-src
'self', so the fonts, the stylesheet, the scripts, the animation library and the
icon set are all served from our own origin under /static.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               Response)
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from sqlalchemy import case, distinct, func, or_, select
from sqlalchemy.orm import Session

from .compliance import user_agent
from .connectors import REGISTRY
from .bidpdf import is_wrong_document
from .connectors.partner import bid_document_path
from . import admin as admin_data
from . import activity, adminjobs, cppp_relay, oauth, security
from .auth import current_user
from .db import get_db, shared
from .districts import DISTRICTS
from .eligibility import REGISTRATIONS, badges, checklist, needs_check, verdict, verdict_label
from .facts import (SHOWN_AS, links as tender_links, money, preview_facts, shown_name,
                    source_name, sources, tender_facts)
from .geo import PORTAL_STATE, place_of, state_clause, tender_states
from .names import merge as merge_buyers, name_key
from .names import spellings as buyer_spellings
from .tendermap import tender_map
from .matching import (
    SECTOR_LABELS,
    STATES,
    derive_districts,
    derive_sectors,
    derive_states,
    hydrate,
    match_digest,
    answered_fields,
    sector_terms,
    strict_set,
    STRICT_LABELS,
)
from .models import Company, CompanyDocument, ConnectorRun, PrivateTender, SavedSearch, Source, Tender, User, WishlistItem, ist, today_ist, utcnow

log = logging.getLogger(__name__)

router = APIRouter()

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "static"


# Phosphor Regular, one family for the whole site (plus a few Duotone glyphs,
# files named *-duotone.svg, drawn large on the home page's keyword and portal
# tiles; Phosphor is MIT licensed), read off disk once at import
# and inlined. An <svg><use href="/static/..."> would be a request per icon and
# is blocked cross-document in some browsers; inlining also lets each glyph
# inherit currentColor, and the theme with it.
_ICON_DIR = _STATIC / "icons"
_ICONS: dict[str, str] = {}
if _ICON_DIR.is_dir():
    for _f in _ICON_DIR.glob("*.svg"):
        _ICONS[_f.stem] = re.sub(
            r"^<svg[^>]*>|</svg>$", "", _f.read_text(encoding="utf-8").strip()
        )


def icon(name: str, cls: str = "i") -> Markup:
    """Inline one Phosphor glyph. Decorative by default: every icon here sits
    beside its own text label, so it is hidden from screen readers rather than
    announced twice."""
    return Markup(
        f'<svg class="{cls}" viewBox="0 0 256 256" fill="currentColor" '
        f'aria-hidden=true focusable=false>{_ICONS.get(name, "")}</svg>'
    )


def asset(path: str) -> str:
    """URL for a file under /static, versioned by a hash of its content, so a
    deploy that changes site.js is fetched fresh instead of served from cache.
    Not the mtime: Vercel stamps every deployed file with the same one, so the
    version never moved and browsers kept a year-old "immutable" stylesheet."""
    try:
        f = _STATIC / path
        return f"/static/{path}?v={_digest(str(f), f.stat().st_mtime_ns)}"
    except OSError:
        return f"/static/{path}"


@lru_cache(maxsize=64)
def _digest(file: str, _mtime: int) -> str:
    # mtime is only in the cache key, so a local edit re-hashes
    return hashlib.sha256(Path(file).read_bytes()).hexdigest()[:12]


# A ranked-list mark: three rules of decreasing width. Inline data: URI because
# img-src is 'self' data: and a favicon is somewhere CSS cannot reach.
FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'"
    "%3E%3Crect width='32' height='32' fill='%231D5BA8'/%3E%3Cg fill='%23FFFFFF'"
    "%3E%3Crect x='7' y='9' width='18' height='3'/%3E%3Crect x='7' y='14.5'"
    " width='12' height='3'/%3E%3C/g%3E%3Crect x='7' y='20' width='6' height='3'"
    " fill='%23FFFFFF' fill-opacity='.55'/%3E%3C/svg%3E"
)


_TILE_SKIP = {"of", "the", "and", "for", "in", "&", "-", "ltd", "limited", "pvt", "private"}


def initials(name: str) -> str:
    """Two letters for a buyer's monogram tile, for buyers with no logo file."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name or "") if w and w.lower() not in _TILE_SKIP]
    return "".join(w[0] for w in words[:2]).upper() or "?"


# Company logos live in static/logos, with logos.json mapping each file to the
# phrases that name that buyer: the corpus spells one buyer many ways ("NTPC
# Limited", "Ntpc Limited", "Bharat Heavy Electricals Limited bhel"), so a file
# per exact name would miss most of them. Read once at import, like the icons.
_LOGO_DIR = _STATIC / "logos"
try:
    _LOGO_INDEX = json.loads((_LOGO_DIR / "logos.json").read_text(encoding="utf-8"))
except (OSError, ValueError):
    _LOGO_INDEX = {}
# Longest phrase first, so "south eastern coalfields" wins over "eastern coalfields".
_LOGO_FILE = dict(sorted(((p.lower(), f) for f, ps in _LOGO_INDEX.items()
                          if (_LOGO_DIR / f).is_file() for p in ps), key=lambda pf: -len(pf[0])))
_LOGO_RE = (re.compile(r"(?<![a-z0-9])(" + "|".join(map(re.escape, _LOGO_FILE)) + r")(?![a-z0-9])")
            if _LOGO_FILE else None)


@lru_cache(maxsize=8192)
def logo_url(name: str) -> str:
    """The buyer's logo file, or '' for the monogram tile."""
    m = _LOGO_RE.search((name or "").lower()) if _LOGO_RE else None
    return asset("logos/" + _LOGO_FILE[m.group(1)]) if m else ""


def tile_tone(name: str) -> int:
    """Which of six tile colours a buyer gets: stable per name, so the same
    buyer is the same colour everywhere."""
    return sum(ord(c) for c in name or "") % 6


def days_left(deadline: date | None, today: date | None = None) -> tuple[str, str]:
    """The gutter label for a tender, and its rail weight. Mirrors left() in
    static/js/site.js, which does the same job on rows fetched by JSON."""
    if deadline is None:
        return "", "s0"
    n = (deadline - (today or today_ist())).days
    if n < 0:
        return "closed", "s0"
    if n == 0:
        return "today", "s3"
    return f"{n}d", "s3" if n <= 3 else "s2" if n <= 10 else "s1"


def rank_class(score: int, top: int) -> str:
    """Which of three weights the row's left rail gets.

    Relative to the best score on the page, not an absolute cutoff: scores are
    IDF-weighted sums with no fixed ceiling, so 40 is a strong match under one
    profile and a weak one under another. Ranking is the whole product, so it
    gets the one piece of non-text encoding on the page.
    """
    if top <= 0:
        return "s0"
    share = score / top
    return "s3" if share >= 0.75 else "s2" if share >= 0.45 else "s1"


def _summary(t: Tender, sectors: list[str], places: list[str], left: str) -> str:
    """One plain sentence, assembled from fields we already hold.

    Nothing here is fetched or invented: the trade comes from the same
    title classifier the matcher uses, the place from the same state and
    district lists, and the rest is the listing's own data.
    """
    trade = sectors[0].lower() if sectors else "procurement"
    where = f" in {places[0]}" if places else ""
    buyer = t.organization or "an unnamed buyer"
    when = {
        "": "",
        "closed": " Bidding has closed.",
        "today": " Bids close today.",
    }.get(left)
    if when is None:
        # days_left() gives "5d"; spell out the unit and its plural here.
        n = left[:-1] if left.endswith("d") else left
        when = f" Bids close in {n} day{'' if n == '1' else 's'}."

    # Enrichment reads these off the bid PDF (app/enrich.py). Most listings do not
    # publish a value, so each part appears only when we actually have it rather
    # than printing "not stated" three times.
    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    extra = ""
    emd = raw.get("emd_amount")
    # Read separately, not nested under the value: sampling bid documents found
    # the EMD printed on bids that carry no estimated value at all, and nesting
    # it meant those showed neither number.
    if t.estimated_value is not None and isinstance(emd, (int, float)):
        extra += f" Worth about {money(t.estimated_value)}, with an EMD of {money(emd)}."
    elif t.estimated_value is not None:
        extra += f" Worth about {money(t.estimated_value)}."
    elif isinstance(emd, (int, float)):
        extra += f" EMD is {money(emd)}."
    qty = raw.get("quantity")
    if qty and str(qty).strip().isdigit() and int(qty) > 1:
        extra += f" {int(qty):,} units."
    period = raw.get("contract_period")
    if period:
        extra += f" Contract runs {period}."
    return f"A {trade} notice from {buyer}{where}.{when}{extra}"


def summary_for(t: Tender) -> str:
    """The one-line summary, for anywhere a tender is listed."""
    sectors = sorted(SECTOR_LABELS[k] for k in derive_sectors(t.title))
    places = sorted(derive_states(t.title) | derive_districts(t.title))
    return _summary(t, sectors, places, days_left(t.deadline)[0])


# ---- templates --------------------------------------------------------------

_env = Environment(
    loader=FileSystemLoader(_ROOT / "templates"),
    autoescape=select_autoescape(["html"]),
    trim_blocks=False,
)
_env.globals.update(
    icon=icon, asset=asset, favicon=FAVICON, days_left=days_left,
    rank_class=rank_class, summary_for=summary_for, preview_facts=preview_facts,
    initials=initials, tile_tone=tile_tone, logo_url=logo_url, place_of=place_of,
    tender_links=tender_links,
)
_env.filters["num"] = lambda n: f"{n:,}"
# A big count, rounded down for a badge: 45,216 -> "45K+", 812 -> "812".
_env.filters["kfmt"] = lambda n: f"{n // 1000}K+" if n >= 1000 else f"{n}"
# For rendering a list of strict field keys as the words a bidder used.
_env.filters["extract"] = lambda key, mapping: mapping.get(key, key)
_env.filters["urlquote"] = quote
_env.filters["ist"] = lambda dt: ist(dt).strftime("%d %b %H:%M IST")
# A card's dates, the way shortDate() in site.js writes them: "23 Oct 2026".
_env.globals["verdict_label"] = verdict_label
_env.globals["timedelta_days"] = lambda n: timedelta(days=n)
# The kinds of work, as the home page's "By work" tiles and the Competitors
# page show them: (Hindi, English, the search Browse runs, icon path).
WORKS = (
    ("सड़क", "Road works", "Road", "M8 3 4 21M16 3l4 18M12 4v3M12 10v3M12 16v3"),
    ("भवन", "Buildings", "Building", "M4 21V5l8-3 8 3v16M3 21h18M9 8h2M13 8h2M9 12h2M13 12h2M10 21v-4h4v4"),
    ("जल आपूर्ति", "Water supply", "Water supply", "M4 5v6M4 8h8a3 3 0 0 1 3 3v2M15 15.5c0 1.9-.9 3-2 3s-2-1.1-2-3 2-4 2-4 2 2.1 2 4"),
    ("नाली व सीवर", "Drains and sewers", "Sewer", "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M6 9h12M5 12h14M6 15h12"),
    ("विद्युत", "Electrical", "Electrical", "M12 2 7 22M12 2l5 20M8 8h8M6 13h12M9.4 13l5.2 7M14.6 13l-5.2 7"),
    ("पुल", "Bridges", "Bridge", "M3 18c3 0 3-2 6-2s3 2 6 2 3-2 6-2M3 8h18M5 8v7M19 8v7M9 8c0 3 1.4 5 3 5s3-2 3-5"),
    ("सिंचाई", "Irrigation", "Irrigation", "M12 16V9M12 9c-3 0-5-2-5-5 3 0 5 2 5 5zM12 9c0-3 2-5 5-5 0 3-2 5-5 5zM3 19c2 0 2-1.5 4.5-1.5S10 19 12 19s2-1.5 4.5-1.5S19 19 21 19"),
    ("सौर ऊर्जा", "Solar", "Solar", "M3 21l2-8h14l2 8zM4 17h16M9.5 13 9 21M14.5 13l.5 8M18 3v2M21 6h-2M15.6 4.6 17 6"),
    ("चिकित्सा उपकरण", "Medical equipment", "Medical", "M9 3h6v6h6v6h-6v6H9v-6H3V9h6z"),
    ("कंप्यूटर", "Computers and IT", "Computer", "M3 4h18v12H3zM8 20h8M12 16v4M10 8l-2 2 2 2M14 8l2 2-2 2"),
    ("फर्नीचर", "Furniture", "Furniture", "M5 7h14M6 7v13M18 7v13M6 13h12M8 4h8"),
    ("जनशक्ति", "Manpower", "Manpower", "M12 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6M6 21c0-4 2.7-7 6-7s6 3 6 7M7 8h10"),
)
_env.globals["WORKS"] = WORKS
# The source of tenders companies post on Tenderleo themselves (app/private_tenders.py).
PRIVATE_SOURCE = "Tenderleo private"
# More kinds of work the Competitors page lists after those: (Hindi, English, icon path).
MORE_WORKS = (
    ("रेलवे", "Railways", "M7 3h10a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM5 10h14M9 19l-2 2M15 19l2 2M8.5 13h.01M15.5 13h.01"),
    ("रक्षा", "Defence", "M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6z"),
    ("परामर्श", "Consultancy", "M4 5h16v10H8l-4 4zM8 9h8M8 12h5"),
    ("सुरक्षा सेवाएँ", "Security services", "M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6zM9 12l2 2 4-4"),
    ("सफ़ाई", "Cleaning and housekeeping", "M14 3l-4 9M7 12h10l2 9H5zM9 16v2M12 16v2M15 16v2"),
    ("वाहन", "Vehicles and transport", "M3 13l2-6h14l2 6v5h-2M3 13v5h2M3 13h18M7 18a2 2 0 1 0 4 0M13 18a2 2 0 1 0 4 0"),
    ("छपाई व स्टेशनरी", "Printing and stationery", "M7 8V3h10v5M5 8h14a2 2 0 0 1 2 2v6h-4M3 16v-6a2 2 0 0 1 2-2M7 14h10v7H7z"),
    ("दूरसंचार", "Telecom and networking", "M12 20v-9M8.5 7.5a5 5 0 0 1 7 0M5.6 4.6a9 9 0 0 1 12.8 0M10 20h4"),
)
# Every kind of work the Competitors page lists: (Hindi, English, icon path).
COMPETITOR_WORKS = tuple((hi, en, d) for hi, en, _q, d in WORKS) + MORE_WORKS
_env.filters["short_date"] = lambda d: f"{d.day} {d:%b %Y}" if d else ""
# A naive-UTC timestamp's date and clock time in India: "8:00 am".
_env.filters["ist_date"] = lambda dt: ist(dt).date()
_env.filters["ist_time"] = lambda dt: ist(dt).strftime("%I:%M %p").lstrip("0").lower()


def render(name: str, **context) -> str:
    return _env.get_template(name).render(**context)


def extra_line(t: Tender) -> str:
    """Tender ID, publication date and the buyer's office, under a row's main
    meta line. The markup is the extra_line macro in templates/_macros.html."""
    return str(_env.get_template("_macros.html").module.extra_line(t))


def _profile_of(db: Session, user: User | None) -> Company | None:
    if user is None:
        return None
    return db.execute(
        select(Company).where(Company.user_id == user.id).order_by(Company.id.desc())
    ).scalars().first()


# ---- crawlers ---------------------------------------------------------------

# Every database read here counts against Neon's 5 GB monthly transfer, and a
# crawler reads far more than a person. Tender and buyer pages stay indexable;
# the JSON behind them, the per-visitor pages and endless sort/page variants do
# not, and crawlers that only harvest for AI training or SEO tools are refused.
ROBOTS = """User-agent: *
Disallow: /tenders
Disallow: /sources
Disallow: /t/*/extras
Disallow: /t/*/past-bids
Disallow: /t/*/cppp
Disallow: /buyers/strip
Disallow: /buyer?*sort=
Disallow: /buyer?*page=
Disallow: /browse?
Disallow: /c/
Disallow: /companies/
Disallow: /matches
Disallow: /profile
Disallow: /wishlist
Disallow: /dashboard
Disallow: /searches
Disallow: /participate/
Disallow: /buyers?
Disallow: /questionnaire
Disallow: /me
Disallow: /auth/
Disallow: /admin
Disallow: /runs
Disallow: /cron/
Disallow: /docs

""" + "".join(f"User-agent: {bot}\n" for bot in (
    "GPTBot", "ChatGPT-User", "CCBot", "ClaudeBot", "anthropic-ai", "Bytespider",
    "PerplexityBot", "Amazonbot", "meta-externalagent", "Applebot-Extended",
    "Google-Extended", "AhrefsBot", "SemrushBot", "MJ12bot", "DotBot", "PetalBot",
    "DataForSeoBot", "BLEXBot",
)) + "Disallow: /\n"


@router.get("/robots.txt", response_class=PlainTextResponse)
def robots() -> str:
    return ROBOTS


# ---- landing ---------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db),
         user: User | None = Depends(current_user), tab: str = "fit"):
    """The home page, whether or not you are signed in.

    It used to redirect straight to your matches once you had a profile, which
    meant the corpus figures, the closing-soonest list and the buyer index were
    unreachable the moment you had an account. Matches now have their own
    address instead.

    Signed in with no profile is the one case that cannot stay here: a new
    account has nothing to score against, and this page would have shown the
    signed-out landing to someone who is signed in. Send them to the tenders;
    the company questions are on /profile, to answer whenever they like (the
    header menu and the matches page both lead there).
    """
    profile = _profile_of(db, user)
    if user is not None and profile is None:
        # An operator has no company to profile; their home is the dashboard.
        target = "/admin" if admin_data.is_admin(user) else "/browse"
        return RedirectResponse(target, status_code=303)
    if profile is not None:
        return _welcome_signed_in(db, user, profile, tab)
    return _welcome(db)


def _figures(db: Session, today: date) -> dict:
    """The corpus counts both home pages print, in one round trip, shared by
    every visitor for a minute."""
    def compute(db):
        is_open = or_(Tender.deadline.is_(None), Tender.deadline >= today)
        live = Tender.duplicate_of.is_(None)
        row = db.execute(select(
            select(func.count()).where(live, is_open).scalar_subquery(),
            select(func.count()).where(
                live, Tender.deadline.between(today, today + timedelta(7))
            ).scalar_subquery(),
            select(func.count(distinct(Tender.organization))).where(
                Tender.organization.is_not(None), live, is_open
            ).scalar_subquery(),
            select(func.count()).select_from(Source).scalar_subquery(),
            # "Updated daily" would be a claim; the last successful run is a fact,
            # and it goes stale visibly if the scheduler process is not running.
            select(func.max(ConnectorRun.finished_at))
            .where(ConnectorRun.status == "ok").scalar_subquery(),
        )).one()
        return dict(zip(("n_open", "n_soon", "n_buyers", "n_sources", "last"), row))
    return shared(db, ("figures", today), 60, compute)


# The signed-in home's three orderings of the same matches.
HOME_TABS = {"fit": "Best fit", "soon": "Closing soon", "new": "New today"}
HOME_MATCHES = 4

# "Sharpen your matches": the answers that change what the matches say, in the
# order the questionnaire asks them. Each is (label, answered?).
SHARPEN = (
    ("What you do, where you work",
     lambda c: bool((c.sectors or c.keywords) and (c.states or c.districts))),
    ("Contract size and EMD budget",
     lambda c: c.max_project_value is not None and c.emd_budget is not None),
    ("Annual turnover (unlocks eligibility checks)", lambda c: c.annual_turnover is not None),
    ("Largest similar work done", lambda c: c.largest_similar_work is not None),
    ("Years in business", lambda c: c.years_in_business is not None),
    ("MSE, startup, OEM or dealer registration", lambda c: bool(c.registrations)),
)


def short_money(value) -> str:
    """A tender value the way a card has room for it: Rs 19.53 L, Rs 1.06 Cr."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1e7:
        return f"\u20b9{n / 1e7:.2f} Cr"
    if n >= 1e5:
        return f"\u20b9{n / 1e5:.2f} L"
    return f"\u20b9{n:,.0f}"


_env.filters["short_money"] = short_money


def real_buyer(name) -> str:
    """The buyer's name, or "" for a portal's empty-cell placeholder."""
    name = (name or "").strip()
    return "" if name.upper() in {"", "-", "--", "NA", "N/A"} else name


_env.filters["real_buyer"] = real_buyer


def _greeting(now) -> str:
    return ("Good morning" if 4 <= now.hour < 12 else
            "Good afternoon" if 12 <= now.hour < 17 else "Good evening")


def _chips(t: Tender, company: Company) -> list[tuple[str, str]]:
    """Up to three eligibility checks for a card: (class, text). Checks drawn
    from this tender's own data come first, then the general norms."""
    items = sorted(checklist(t, company), key=lambda i: not i.from_tender)
    return [("ok" if i.ok else "ask", ("\u2713 " if i.ok else "? ") + i.label)
            for i in items[:3]]


def _emd_of(t: Tender) -> Decimal | None:
    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    try:
        v = Decimal(str(raw.get("emd_amount")))
    except (ArithmeticError, ValueError, TypeError):
        return None
    return v if v.is_finite() and v > 0 else None


def _welcome_signed_in(db: Session, user: User, company: Company, tab: str = "fit") -> str:
    """The home page for someone who has answered the questions: today's
    numbers, their best matches, their bids, this week's deadlines, what
    would sharpen the matches, and who is buying."""
    today = today_ist()
    tab = tab if tab in HOME_TABS else "fit"
    # Everything below comes from one cached digest, so a page load does not
    # re-score the corpus. Only the rows actually printed are fetched.
    d = match_digest(db, company, today)
    f = _figures(db, today)
    per_day = dict(d.published)
    new_today = per_day.get(today, 0)
    new_before = per_day.get(today - timedelta(days=1), 0)

    score_of = {tid: sc for sc, _r, tid in d.scored}
    if tab == "soon":
        ids = list(d.by_deadline[:HOME_MATCHES])
    else:
        ids = [tid for _s, _r, tid in d.scored]
        if tab == "new" and new_today:
            # Published today, best first. Scoring rows carry no date, so read
            # today's ids (a day's worth, not the whole match list) and keep
            # the scored order.
            fresh = set(db.scalars(select(Tender.id).where(Tender.published_date == today)))
            ids = [i for i in ids if i in fresh]
        elif tab == "new":
            ids = []
        ids = ids[:HOME_MATCHES]
    rows_by_id = hydrate(db, ids)
    regs = set(company.registrations or [])
    matches = []
    for i in ids:
        t = rows_by_id.get(i)
        if t is None:           # purged between scoring and this render
            continue
        where = place_of(t)
        emd = _emd_of(t)
        matches.append({
            "t": t, "score": score_of.get(i, 0), "portal": shown_name(source_name(t)),
            "place": where[0] or "", "new": t.published_date == today,
            "chips": _chips(t, company),
            "emd": emd, "emd_exempt": emd is not None and bool(regs & {"mse", "startup"}),
            "days": (t.deadline - today).days if t.deadline else None,
        })

    # Saved and bidding, soonest first: the side panel and the week strip.
    mine = db.execute(
        select(Tender, WishlistItem.participating)
        .join(WishlistItem, WishlistItem.tender_id == Tender.id)
        .where(WishlistItem.user_id == user.id)
        .order_by(Tender.deadline.asc().nulls_last(), WishlistItem.created_at.desc())
    ).all()
    saved_ids = {t.id for t, _p in mine}
    live = [(t, p) for t, p in mine if t.deadline is None or t.deadline >= today]
    bids = [t for t, p in live if p]
    week = []
    for n in range(7):
        day = today + timedelta(days=n)
        due = [(t, p) for t, p in live if t.deadline == day]
        week.append({"day": day, "due": due, "bid": any(p for _t, p in due)})
    week_due = [(w["day"], t, p) for w in week for t, p in w["due"]]

    pct = profile_complete(company)
    sharpen = [(label, test(company)) for label, test in SHARPEN]
    missing = next((label for label, done in sharpen if not done), None)
    now = ist(utcnow())
    return render(
        "home_signed_in.html", title=f"Home | {company.name}", company=company,
        greeting=_greeting(now), last=f["last"], today=today, d=d,
        new_today=new_today, new_change=new_today - new_before,
        tab=tab, tabs=HOME_TABS, matches=matches, saved_ids=saved_ids,
        n_saved=len(mine), n_bids=sum(1 for _t, p in mine if p),
        bids=bids[:3], week=week, week_due=week_due[:4],
        pct=pct, missing=missing, sharpen=sharpen,
        buyers=[(n, c) for n, c in d.buyers if real_buyer(n)][:4],
    )


@router.get("/matches")
def my_matches(db: Session = Depends(get_db),
               user: User | None = Depends(current_user)):
    """A stable address for "my matches", so the nav can link to it without
    knowing anybody's company id."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    profile = _profile_of(db, user)
    if profile is None:
        # Signed in but never finished the questionnaire (e.g. it failed
        # validation during signup). Ask for it now rather than showing an
        # empty matches page.
        return RedirectResponse("/profile", status_code=303)
    # "Matches" in the menu is the signed-in home: today's best matches with
    # the bids and deadlines beside them. The full list is /c/<id>, one click on.
    return RedirectResponse("/", status_code=303)


def _welcome(db: Session) -> str:
    """The landing figures, counted rather than claimed.

    Same "open" rule as GET /tenders: the deadline decides, not tenders.status,
    which is derived once at ingest and is stale the morning after a tender
    closes. A hard-coded "8,000+" was wrong within weeks; this cannot be.
    """
    today = today_ist()
    return shared(db, ("welcome", today), 60, lambda db: _render_welcome(db, today))


def _render_welcome(db: Session, today: date) -> str:
    f = _figures(db, today)
    return render(
        "home.html", title="Tenderleo | AI-powered tender intelligence",
        n_open=f["n_open"], n_soon=f["n_soon"],
        n_sources=f["n_sources"], n_buyers=f["n_buyers"], last=f["last"],
        states=STATES, state_counts=_state_counts(db, today),
        today=today,
    )


def _state_counts(db: Session, today: date) -> dict[str, int]:
    """{state: open tenders} for every state with any, by the same rule as
    /browse?state= (its own portal's tenders, or naming it or a district).

    Read from tenders.states, stored when each tender is saved: one GROUP BY
    over a short column, so a few hundred distinct rows come back, not 41,000.
    (Counting by regex over every tender's texts took minutes and timed the
    home page out.) A row not worked out yet -- saved by a fetcher still on
    older code -- is worked out here in memory, so the count never misses it.
    Shared for ten minutes."""
    def compute(db):
        counts: dict[str, int] = {}
        def add(states: str, n: int) -> None:
            for st in states.strip("|").split("|"):
                if st:
                    counts[st] = counts.get(st, 0) + n
        pending = False
        for states, n in db.execute(select(Tender.states, func.count())
                                    .where(*_open_now(today)).group_by(Tender.states)):
            if states is None:
                pending = True
            else:
                add(states, n)
        if pending:
            names = {s.id: s.name for s in sources(db).values()}
            for src, *texts in db.execute(
                    select(Tender.source_id, Tender.title, Tender.organization, Tender.department,
                           Tender.raw_payload["office"].as_string(),
                           Tender.raw_payload["organisation_chain"].as_string())
                    .where(Tender.states.is_(None), *_open_now(today))):
                add(tender_states(names.get(src), *texts), 1)
        return {st: counts[st] for st in STATES if st in counts}
    return shared(db, ("home_states", today), 600, compute)


HOME_BUYER_CARDS = 5
ACTIVITY_WEEKS = 8


def _buyer_cards(db: Session, today: date) -> list[dict]:
    """The home page's buyer directory: the busiest buyers with a logo, each
    with its open count, its latest tender and its tenders per week over the
    last eight weeks (the bars in the profile panel).

    The names come from the buyer list; the counts are counted again here, so
    a card never keeps a stale count from that list's cache for ten minutes more.
    """
    def compute(db):
        names = [n for n, _c in _logo_buyers(db, today)[:HOME_BUYER_CARDS]]
        if not names:
            return []
        # Every spelling of each card's buyer, counted under the card's name.
        card_of = {s: n for n in names for s in _spellings_of(db, today, n)}
        is_open = or_(Tender.deadline.is_(None), Tender.deadline >= today)
        live = Tender.duplicate_of.is_(None)
        open_n: dict[str, int] = {}
        for org, n in db.execute(
                select(Tender.organization, func.count())
                .where(Tender.organization.in_(card_of), live, is_open)
                .group_by(Tender.organization)):
            open_n[card_of[org]] = open_n.get(card_of[org], 0) + n
        latest: dict[str, date] = {}
        for org, day in db.execute(
                select(Tender.organization, func.max(Tender.published_date))
                .where(Tender.organization.in_(card_of), live)
                .group_by(Tender.organization)):
            if day and (card_of[org] not in latest or day > latest[card_of[org]]):
                latest[card_of[org]] = day
        # Eight whole weeks ending today: 56 days, seven to a bar.
        start = today - timedelta(days=7 * ACTIVITY_WEEKS - 1)
        weeks = {n: [0] * ACTIVITY_WEEKS for n in names}
        for org, day, n in db.execute(
                select(Tender.organization, Tender.published_date, func.count())
                .where(Tender.organization.in_(card_of), live,
                       Tender.published_date >= start, Tender.published_date <= today)
                .group_by(Tender.organization, Tender.published_date)):
            weeks[card_of[org]][(day - start).days // 7] += n
        cards = [{"name": n, "open": open_n.get(n, 0), "latest": latest.get(n),
                  "weeks": weeks[n]} for n in names]
        return sorted(cards, key=lambda c: -c["open"])
    return shared(db, ("home_buyer_cards", today), 600, compute)


PORTAL_NOTES = {"CPPP": "Central Government", "GeM": "Government e-Marketplace",
                "data.gov.in": "Open Government Data"}


def portal_note(name: str) -> str:
    """The line under a portal's name: who runs it."""
    return PORTAL_NOTES.get(name) or (f"{PORTAL_STATE[name]} Government"
                                      if name in PORTAL_STATE else "Official portal")


def india_svg() -> Markup:
    """The India map's shapes again, as one plain picture: the hero's
    illustration. No links and hidden from screen readers -- the working map
    is further down the page."""
    paths = "".join(f'<path d="{d}"/>' for _box, d in _STATE_SHAPES.values())
    return Markup(f'<svg class=hxindia viewBox="0 0 600 676" aria-hidden=true '
                  f'focusable=false>{paths}</svg>')


# Words people search for most, each a tile on the home page that opens
# /browse?q=<word>. Counted the way that search counts: open tenders whose
# title contains the word.
KEYWORD_ICONS = {
    "CCTV": "security-camera", "Solar": "solar-panel", "Road": "road-horizon",
    "Construction": "hard-hat", "Repair": "wrench", "Computer": "desktop",
    "Laptop": "laptop", "Printer": "printer", "Furniture": "chair",
    "Transformer": "lightning", "Cable": "plugs", "Pump": "drop", "Pipe": "pipe",
    "Medicine": "pill", "Ambulance": "ambulance", "Hiring": "car",
    "Security": "shield-check", "Cleaning": "broom", "Uniform": "t-shirt",
}
HOME_KEYWORDS = tuple(KEYWORD_ICONS)

# A portal's picture on its tile: the national portals get a glyph, a state's
# own portal the outline of its state (PORTAL_STATE).
PORTAL_ICONS = {"GeM": "storefront", "CPPP": "bank", "data.gov.in": "database"}


def _state_shapes() -> dict[str, tuple[str, str]]:
    """{state: (viewBox, path)} cut from the home page's India map, so a state
    portal's tile shows its state alone, framed tight."""
    out = {}
    try:
        text = (_ROOT / "templates" / "_india_map.html").read_text(encoding="utf-8")
    except OSError:
        return out
    for state, d in re.findall(r'data-state="([^"]+)"><path d="([^"]+)"', text):
        nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]
        xs, ys = nums[0::2], nums[1::2]
        x, y = min(xs), min(ys)
        side = max(max(xs) - x, max(ys) - y) or 1      # square, so shapes keep their proportions
        x -= (side - (max(xs) - x)) / 2
        y -= (side - (max(ys) - y)) / 2
        out[state] = (f"{x:g} {y:g} {side:g} {side:g}", d)
    return out


_STATE_SHAPES = _state_shapes()


def keyword_art(word: str) -> Markup:
    """The glyph on a keyword's tile, in a tinted square like a logo tile."""
    return Markup(f'<span class="logo big art t{tile_tone(word)}" aria-hidden=true>'
                  f'{icon(KEYWORD_ICONS.get(word, "magnifying-glass") + "-duotone")}</span>')


def portal_art(name: str) -> Markup:
    """A portal's picture: its logo file if one is listed in static/logos,
    else its glyph, else its state's outline, else its two-letter tile."""
    if logo_url(name):
        return Markup(f'<img class="logo img big" src="{escape(logo_url(name))}" alt="" loading=lazy>')
    tone = tile_tone(name)
    if name in PORTAL_ICONS:
        art = icon(PORTAL_ICONS[name] + "-duotone")
    elif PORTAL_STATE.get(name) in _STATE_SHAPES:
        box, d = _STATE_SHAPES[PORTAL_STATE[name]]
        art = Markup(f'<svg class="i shape" viewBox="{box}" fill="currentColor" '
                     f'aria-hidden=true focusable=false><path d="{d}"/></svg>')
    else:
        return Markup(f'<span class="logo big t{tone}" aria-hidden=true>{escape(initials(name))}</span>')
    return Markup(f'<span class="logo big art t{tone}" aria-hidden=true>{art}</span>')


_env.globals.update(keyword_art=keyword_art, portal_art=portal_art, india_svg=india_svg,
                    portal_note=portal_note)


def _open_now(today: date):
    """The same "open" rule as GET /tenders: the deadline decides, and a row
    already linked to an earlier duplicate is not counted twice."""
    return (or_(Tender.deadline.is_(None), Tender.deadline >= today),
            Tender.duplicate_of.is_(None))


def _keyword_counts(db: Session, today: date) -> list[tuple[str, int]]:
    """(keyword, open tenders) for HOME_KEYWORDS, busiest first; none at 0.
    One pass over the table for all of them, shared for ten minutes."""
    def compute(db):
        row = db.execute(select(*[
            func.coalesce(func.sum(case((Tender.title.ilike(f"%{k}%"), 1), else_=0)), 0)
            for k in HOME_KEYWORDS]).where(*_open_now(today))).one()
        found = [(k, int(n)) for k, n in zip(HOME_KEYWORDS, row) if n]
        return sorted(found, key=lambda kn: -kn[1])
    return shared(db, ("home_keywords", today), 600, compute)


def _portal_counts(db: Session, today: date) -> list[tuple[int, str, int]]:
    """(source id, portal name, open tenders) for every portal with an open
    tender, busiest first. Each opens /browse?source_id=<id>."""
    def compute(db):
        names = {i: r.name for i, r in sources(db).items()}
        rows = db.execute(
            select(Tender.source_id, func.count())
            .where(Tender.source_id.is_not(None), *_open_now(today))
            .group_by(Tender.source_id)
            .order_by(func.count().desc()))
        return [(i, names[i], n) for i, n in rows if i in names]
    return shared(db, ("home_portals", today), 600, compute)


# Company logos running across the home page; every company is on /buyers.
HOME_BUYERS = 40


def _logo_buyers(db: Session, today: date) -> list[tuple[str, int]]:
    """The busiest buyers that have a logo, one buyer per logo: every ministry
    shares the national emblem and every railway zone the Railways mark, and a
    strip of forty identical emblems says nothing."""
    seen, out = set(), []
    for name, n in _open_buyers(db, today):
        src = logo_url(name)
        if src and src not in seen:
            seen.add(src)
            out.append((name, n))
    return out[:HOME_BUYERS]
# "Book a Demo": a WhatsApp chat with the sales number, message pre-typed.
DEMO_URL = os.environ.get("DEMO_URL") or "https://wa.me/918964909090?" + urlencode(
    {"text": "Hi, I would like to book a demo of Tenderleo."})
_env.globals["demo"] = DEMO_URL
# A demo video to watch, if there is one; without it the home page offers
# "Book a Demo" instead of a "Watch Demo" that would open a chat.
_env.globals["demo_video"] = os.environ.get("DEMO_VIDEO_URL", "")


# Trends: the two lists of top tenders, as ?tab= on /trends.
TREND_TABS = {"new": "Biggest new this week", "closing": "Big ones closing soon"}
TREND_TOP = 5


def _trends(db: Session, today: date) -> dict:
    """The Trends page's figures, all from the tenders we hold: counts only
    (one bad value on one tender cannot skew them), and the top tenders by
    their own stated value. Shared by every visitor for ten minutes."""
    def compute(db):
        week = today - timedelta(days=6)
        live = Tender.duplicate_of.is_(None)
        new_today, new_last_week, new_week, closing = db.execute(select(
            select(func.count()).where(live, Tender.published_date == today).scalar_subquery(),
            select(func.count()).where(live, Tender.published_date == today - timedelta(days=7))
            .scalar_subquery(),
            select(func.count()).where(live, Tender.published_date >= week,
                                       Tender.published_date <= today).scalar_subquery(),
            select(func.count()).where(live, Tender.deadline.between(today, today + timedelta(7)))
            .scalar_subquery(),
        )).one()

        # Kinds of work new this week, by the same title search Browse runs.
        row = db.execute(select(*[
            func.coalesce(func.sum(case((Tender.title.ilike(f"%{q}%"), 1), else_=0)), 0)
            for _hi, _en, q, _d in WORKS
        ]).where(live, Tender.published_date >= week, Tender.published_date <= today)).one()
        works = sorted(((en, q, int(n)) for (_hi, en, q, _d), n in zip(WORKS, row) if n),
                       key=lambda w: -w[2])

        # States new this week, by the same rule as the home page's state
        # counts: tenders.states when it was worked out on saving, else
        # worked out here from the tender's own words.
        per_state: dict[str, int] = {}
        def add(states: str, n: int) -> None:
            for st in states.strip("|").split("|"):
                if st in STATES:
                    per_state[st] = per_state.get(st, 0) + n
        this_week = (live, Tender.published_date >= week, Tender.published_date <= today)
        pending = False
        for states, n in db.execute(select(Tender.states, func.count())
                                    .where(*this_week).group_by(Tender.states)):
            if states is None:
                pending = True
            else:
                add(states, n)
        if pending:
            names = {r.id: r.name for r in sources(db).values()}
            for src, *texts in db.execute(
                    select(Tender.source_id, Tender.title, Tender.organization, Tender.department,
                           Tender.raw_payload["office"].as_string(),
                           Tender.raw_payload["organisation_chain"].as_string())
                    .where(Tender.states.is_(None), *this_week)):
                add(tender_states(names.get(src), *texts), 1)
        week_states = sorted(per_state.items(), key=lambda kv: -kv[1])

        valued = (live, Tender.estimated_value > 0, *_open_now(today))
        top_new = db.scalars(
            select(Tender.id).where(*valued, Tender.published_date >= week,
                                    Tender.published_date <= today)
            .order_by(Tender.estimated_value.desc(), Tender.id).limit(TREND_TOP)).all()
        top_closing = db.scalars(
            select(Tender.id).where(*valued, Tender.deadline.between(today, today + timedelta(7)))
            .order_by(Tender.estimated_value.desc(), Tender.id).limit(TREND_TOP)).all()
        return {"new_today": new_today, "new_last_week": new_last_week, "new_week": new_week,
                "closing": closing, "works": works, "week_states": week_states,
                "top": {"new": list(top_new), "closing": list(top_closing)}}
    return shared(db, ("trends", today), 600, compute)


@router.get("/trends", response_class=HTMLResponse)
def trends(tab: str = "new", db: Session = Depends(get_db)) -> str:
    """What is moving in tenders: today's counts, the top tenders, and the
    busiest kinds of work and states this week. From our own tender data only."""
    today = today_ist()
    tab = tab if tab in TREND_TABS else "new"
    t = _trends(db, today)
    rows = hydrate(db, t["top"][tab])
    top = [rows[i] for i in t["top"][tab] if i in rows]
    return render(
        "trends.html", title="Trends | Tenderleo", today=today, t=t, tab=tab, tabs=TREND_TABS,
        top=[{"t": r, "place": place_of(r)[0] or "",
              "days": (r.deadline - today).days if r.deadline else None} for r in top],
        states_open=_state_counts(db, today),
    )


@router.get("/competitors", response_class=HTMLResponse)
def competitors() -> str:
    """The Competitors section while it is being built: what it will show,
    and the kinds of work it will cover. No bid data here:
    CONTRACT.md keeps bid history to the tender page's panel for now."""
    return render("competitors.html", title="Competitors | Tenderleo", works=COMPETITOR_WORKS)


@router.get("/about", response_class=HTMLResponse)
def about(db: Session = Depends(get_db)) -> str:
    """The About page. Its figures are the home page's, counted the same way
    (and shared from the same minute-long cache), never typed in."""
    f = _figures(db, today_ist())
    n_state = sum(1 for s in sources(db).values() if s.name in PORTAL_STATE)
    return render("about.html", title="About Tenderleo", n_open=f["n_open"],
                  n_buyers=f["n_buyers"], n_sources=f["n_sources"],
                  last=ist(f["last"]).date() if f["last"] else None,
                  n_state_portals=n_state)


# ---- the questionnaire, asked once ----------------------------------------

def _questionnaire(db: Session) -> dict:
    """Option lists for templates/_profile_fields.html."""
    # Offered from the corpus, not a hard-coded list: the option text is exactly the
    # string stored in tenders.organization, so anything offered here can match.
    top = shared(db, ("top_buyers",), 600, lambda db: merge_buyers(db.execute(
        select(Tender.organization, func.count())
        .where(Tender.organization.is_not(None))
        .group_by(Tender.organization)
    ))[:40])
    return {
        "sectors": sorted(SECTOR_LABELS.items(), key=lambda kv: kv[1]),
        "states": STATES,
        "districts": [(st, sorted(ds)) for st, ds in DISTRICTS.items()],
        "top_buyers": top,
        "registrations": list(REGISTRATIONS.items()),
        "google_configured": oauth.configured(),
    }


def _signed_in_away(user: User | None, next_: str | None, verify: str | None = None):
    """Someone already signed in has no use for these two pages: send them on
    (to ?next= when it is a path on this site, else to the tenders).

    Except when the site itself sent them here to sign in as someone else: an
    email-confirmation link opened while signed in to another account comes
    here with ?verify=signin and its own address as ?next=. Sending them back
    would bounce between the two for ever, so they get the form."""
    if user is None or verify:
        return None
    safe = next_ if next_ and next_.startswith("/") and not next_.startswith(("//", "/\\")) else "/browse"
    return RedirectResponse(safe, status_code=303)


@router.get("/signup", response_class=HTMLResponse)
def signup_page(next: str | None = None, verify: str | None = None,
                user: User | None = Depends(current_user)):
    """The account only: email and password (or Google). It opens straight away;
    the questions about the company are on /profile, to answer any time."""
    return _signed_in_away(user, next, verify) or render(
        "auth.html", title="Create account", mode="create", google_configured=oauth.configured(),
        next=next)


@router.get("/login", response_class=HTMLResponse)
def login_page(next: str | None = None, verify: str | None = None,
               user: User | None = Depends(current_user)):
    return _signed_in_away(user, next, verify) or render(
        "auth.html", title="Sign in", mode="signin", google_configured=oauth.configured(),
        next=next)


@router.get("/profile", response_class=HTMLResponse)
def profile_page(db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    """Edit the answers given at signup. Signed out this is the no-account preview
    path -- answer, see matches by link, decide whether to sign up afterwards."""
    existing = _profile_of(db, user)
    if user is None:
        heading, hint = "Try it without an account", (
            "Answers are scored against every open tender and shown below. Nothing "
            "is stored, so create an account if you want them saved."
        )
    elif existing is None:
        heading, hint = "Finish your profile", "One step left, then you are done."
    else:
        heading, hint = "Edit your answers", "Saving overwrites your saved profile."
    return render("profile.html", title=heading, heading=heading, hint=hint,
                  **_questionnaire(db))


# ---- matches ---------------------------------------------------------------

# key -> (label, the order it starts in). Every key sorts the whole match list,
# not just the 50 rows printed, so "highest EMD" really is the highest.
MATCH_SORTS = {
    "score": ("Best match", "desc"),
    "deadline": ("Closing date", "asc"),
    "published": ("Published date", "desc"),
    "window": ("Days given to bid", "desc"),
    "value": ("Estimated value", "desc"),
    "emd": ("EMD amount", "desc"),
    "quantity": ("Quantity", "desc"),
    "distance": ("Distance from you", "asc"),
    "buyer": ("Buyer name", "asc"),
    "title": ("Title", "asc"),
}


def _number(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def sort_matches(db: Session, company: Company, scored, key: str, order: str):
    """Re-order (score, reasons, id) triples. Rows with no value for the key go
    last in both directions; ties keep best-match order.

    Distance has no coordinates behind it: a named district of yours is nearest,
    then a state of yours, then everything that names neither.
    """
    if key == "score":
        return list(scored) if order == "desc" else list(reversed(scored))
    ids = [tid for _s, _r, tid in scored]
    cols = {}
    if key != "distance" and ids:
        # raw_payload is most of a row's bytes; only the EMD and quantity sorts
        # read it, and every column crosses the ocean for every match.
        extra = [Tender.raw_payload] if key in ("emd", "quantity") else []
        cols = {r.id: r for r in db.execute(
            select(Tender.id, Tender.deadline, Tender.published_date, Tender.title,
                   Tender.estimated_value, Tender.organization, *extra)
            .where(Tender.id.in_(ids))
        )}
    mine = set(company.districts or [])

    def value(reasons, tid):
        if key == "distance":
            loc = next((r for r in reasons if r.startswith("location: ")), "")
            places = set(loc.removeprefix("location: ").split(", ")) if loc else set()
            return 2 if not places else 0 if places & mine else 1
        r = cols.get(tid)
        if r is None:
            return None
        raw = getattr(r, "raw_payload", None)
        raw = raw if isinstance(raw, dict) else {}
        if key == "deadline":
            return r.deadline
        if key == "published":
            return r.published_date
        if key == "window":
            return (r.deadline - r.published_date).days if r.deadline and r.published_date else None
        if key == "value":
            return _number(r.estimated_value)
        if key == "emd":
            return _number(raw.get("emd_amount")) or None
        if key == "quantity":
            return _number(raw.get("quantity")) or None
        if key == "buyer":
            return (r.organization or "").strip().lower() or None
        return (r.title or "").strip().lower() or None

    keyed = [(value(reasons, tid), item) for item in scored for _s, reasons, tid in [item]]
    have = sorted((kv for kv in keyed if kv[0] is not None), key=lambda kv: kv[0],
                  reverse=order == "desc")
    return [item for _v, item in have] + [item for v, item in keyed if v is None]


# The answers that make matches better, for "Profile Complete": each one
# filled in counts the same.
PROFILE_PARTS = (
    lambda c: c.sectors, lambda c: c.keywords, lambda c: c.states or c.districts,
    lambda c: c.buyers, lambda c: c.max_project_value is not None,
    lambda c: c.years_in_business is not None, lambda c: c.annual_turnover is not None,
    lambda c: c.largest_similar_work is not None, lambda c: c.bid_capacity is not None,
    lambda c: c.emd_budget is not None, lambda c: c.registrations,
)


def profile_complete(company) -> int:
    """How much of the questionnaire is answered, 0-100."""
    done = sum(1 for part in PROFILE_PARTS if part(company))
    return round(100 * done / len(PROFILE_PARTS))


TREND_DAYS = 14


def _match_trend(published, today: date) -> list[int]:
    """New matches per day: how many of this company's matching tenders were
    published on each of the last fourteen days, oldest first. `published` is
    the digest's (day, count) pairs, so this costs no query."""
    return _per_day(published, today - timedelta(days=TREND_DAYS - 1), TREND_DAYS)


# What each kind of reason means to the reader, for "Why These Match?".
WHY_LABELS = {"sector": "Your business category matches", "keywords": "Your keywords are in the title",
              "location": "Preferred location", "buyer": "A buyer you follow"}


def _why_matched(shown) -> list[tuple[str, int]]:
    """(what matched, how many of the listed tenders it matched), commonest
    first, from the reasons the scorer gave each one."""
    seen: dict[str, int] = {}
    for _t, _s, reasons, *_rest in shown:
        kinds = {r.split(":", 1)[0] for r in reasons if ":" in r}
        for k in kinds & WHY_LABELS.keys():
            seen[k] = seen.get(k, 0) + 1
    # Ties keep WHY_LABELS' order: a set's order changes from run to run.
    rank = list(WHY_LABELS)
    return [(WHY_LABELS[k], seen[k]) for k in sorted(seen, key=lambda k: (-seen[k], rank.index(k)))]


def _my_documents(db: Session, company: Company | None):
    """doc_type and confirmed for the company's documents: all eligibility reads."""
    if company is None:
        return []
    return db.execute(
        select(CompanyDocument.doc_type, CompanyDocument.confirmed)
        .where(CompanyDocument.company_id == company.id)).all()


@router.get("/c/{company_id}", response_class=HTMLResponse)
def results(
    company_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    sort: str = "score",
    order: str = "",
    # "" means no opinion: use whatever the profile saved. "off" relaxes every
    # boundary for this view without touching the saved answers, which is the
    # escape hatch when strict answers leave too little to look at.
    filters: str = "",
) -> str:
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="company not found")
    # Same rule as api._owned: signed in, and it is yours. 404, not 403, so the
    # existence of an id is not confirmed to a stranger.
    if user is None or company.user_id is None or company.user_id != user.id:
        raise HTTPException(status_code=404, detail="company not found")
    sort = sort if sort in MATCH_SORTS else "score"
    order = order if order in ("asc", "desc") else MATCH_SORTS[sort][1]
    saved_strict = strict_set(company)
    # What "strict" means here. A profile that ticked boundaries in the
    # questionnaire gets those; one that ticked none still gets a usable switch,
    # by treating every answer it did give as a boundary. Blank answers are left
    # out either way -- a boundary with nothing behind it hides the whole corpus.
    tight = saved_strict or answered_fields(company)
    # "" is the profile's own setting, which is strict only if it asked to be.
    if filters == "off":
        chosen = set()
    elif filters == "on":
        chosen = tight
    else:
        chosen = saved_strict
    relaxed = not chosen
    d = match_digest(db, company, strict=chosen)
    scored = sort_matches(db, company, d.scored, sort, order)[:50]
    # What the other mode would show, so the page can say what is being hidden
    # rather than leaving the reader to click and find out. One extra scoring
    # pass, cached on the same digest key as everything else.
    other_total = match_digest(db, company, strict=set() if chosen else tight).total
    rows_by_id = hydrate(db, [tid for _s, _r, tid in scored])
    verdicts = badges(db, company, list(rows_by_id), _my_documents(db, company))
    shown = [
        (rows_by_id[tid], score, list(reasons), needs_check(rows_by_id[tid], company),
         verdicts.get(tid, "check"))
        for score, reasons, tid in scored
        if tid in rows_by_id      # purged between scoring and this render
    ]
    return render("matches.html", title="Matches", company=company, total=d.total,
                  shown=shown, top=max((sc for sc, _r, _t in scored), default=0),
                  profile_pct=profile_complete(company),
                  trend=_match_trend(d.published, today_ist()),
                  why=_why_matched(shown),
                  sorts=[(k, v[0]) for k, v in MATCH_SORTS.items()],
                  sort=sort, order=order,
                  saved_strict=sorted(saved_strict), relaxed=relaxed,
                  tight=sorted(tight),
                  strict_labels=STRICT_LABELS, other_total=other_total)


# ---- one tender --------------------------------------------------------

# Their active tenders page, whose keyword box matches a Tender ID and sits next to
# its CAPTCHA, for every central buyer. Used where our own CAPTCHA box cannot help.
CPPP_SEARCH = "https://eprocure.gov.in/cppp/#/activeTenders"


def _portal_url(src: Source | None) -> str | None:
    """Where "View on portal" goes. GeM's bare address did not reliably open.
    None for a partner (facts.SHOWN_AS): it lets us show its tenders, not send visitors there."""
    if src and src.name in SHOWN_AS:
        return None
    if not src or src.name == "CPPP":
        return CPPP_SEARCH
    return src.base_url + "/all-bids" if src.name == "GeM" else src.base_url


def _fit(db: Session, company: Company | None, t: Tender, today: date) -> str:
    """Whether this tender is one of the signed-in company's matches, and why.

    Read from the cached digest, not a fresh match_score: a standalone score has
    no corpus to weigh terms against, so it would disagree with the number the
    matches page showed for the same row.
    """
    hit = None
    if company is not None:
        d = match_digest(db, company, today)
        hit = next(((s, r) for s, r, tid in d.scored if tid == t.id), None)
    return render("_fit.html", company=company, hit=hit)


def _open_mentioning(db: Session, term: str, today: date) -> int:
    """Open tenders whose title contains `term`, shared for ten minutes.

    Every tender page asks this for the same few hundred sector terms. Counted
    all at once per page it was a full scan of the table on every view (0.6 s
    on 66k rows); one term at a time uses the trigram index (a few ms) and,
    once cached, costs no query at all."""
    return shared(db, ("open_mentioning", term, today), 600, lambda db: db.scalar(
        select(func.count()).select_from(Tender)
        .where(Tender.title.ilike(f"%{term}%"), *_open_now(today))))


def _related(db: Session, t: Tender, today: date) -> str:
    """Same tender on other sources, more from this buyer, and similar work."""
    # A null deadline is unknown, not expired -- the same rule GET /tenders
    # follows -- so those rows belong in "more open tenders" too.
    others = (Tender.id != t.id, Tender.duplicate_of.is_(None),
              or_(Tender.deadline.is_(None), Tender.deadline >= today))

    twin = Tender.duplicate_of == t.id
    if t.duplicate_of:
        twin = or_(twin, Tender.id == t.duplicate_of)
    sections = [{
        "heading": "Same tender on other sources",
        "rows": db.scalars(select(Tender).where(twin, Tender.id != t.id)).all(),
    }]

    if t.organization:
        q = select(Tender).where(
            Tender.organization.in_(_spellings_of(db, today_ist(), t.organization)), *others)
        n = db.scalar(select(func.count()).select_from(q.subquery()))
        sections.append({
            "heading": f"More open tenders from this buyer ({n:,})",
            "rows": db.scalars(q.order_by(Tender.deadline).limit(5)).all(),
            "link": f"/browse?organization={quote(t.organization)}",
            "link_text": "See all from this buyer",
        })

    # The rarest sector term in the title, measured against open tenders. The
    # commonest ones ("maintenance", "repair") appear in most notices and would
    # make every tender "similar" to every other -- see build_idf.
    terms = sorted({x for s in derive_sectors(t.title) for x in sector_terms(s, t.title)})
    # The term is read out of this title, so this tender is in its own count
    # whenever it is open itself.
    mine = int(t.duplicate_of is None and (t.deadline is None or t.deadline >= today))
    counts = {term: n for term in terms if (n := _open_mentioning(db, term, today) - mine) > 0}
    if counts:
        term = min(counts, key=counts.get)
        sections.append({
            "heading": f"Other open tenders mentioning '{term}' ({counts[term]:,})",
            "rows": db.scalars(select(Tender).where(Tender.title.ilike(f"%{term}%"), *others)
                               .order_by(Tender.deadline).limit(5)).all(),
            "link": f"/browse?q={quote(term)}",
            "link_text": "See all",
        })
    return render("_related.html", sections=sections, today=today)


def _web_link(url: str | None) -> bool:
    return bool(url) and url.lower().startswith(("https://", "http://"))


def _document_for(db: Session, t: Tender) -> tuple[str, str] | None:
    """(url, source_name) for a downloadable document, or None.

    A tender's own document_url wins. Failing that, look at the cross-source
    duplicates link_duplicates() found: CPPP and the state portals gate their
    detail pages behind a CAPTCHA and so carry no document, but the very same
    notice republished on GeM has a PDF that answers an ordinary GET. Showing
    that twin's document is what lets a CPPP tender skip the copy-the-ID dance.
    """
    # The URL is scraped, so it is untrusted: a javascript: or data: href would
    # run on our origin when clicked. Only web links are ever printed.
    if _web_link(t.document_url):
        src = sources(db).get(t.source_id)
        return t.document_url, (src.name if src else "the source portal")

    twins = db.execute(
        select(Tender).where(
            or_(Tender.duplicate_of == t.id,
                Tender.id == t.duplicate_of) if t.duplicate_of
            else Tender.duplicate_of == t.id,
            Tender.document_url.is_not(None),
        ).limit(1)
    ).scalars().first()
    if twins is not None and _web_link(twins.document_url):
        src = sources(db).get(twins.source_id)
        return twins.document_url, (src.name if src else "another portal")
    # A GeM partner bid with no GeM twin: its bid document, served from our site.
    if _partner_file(t.raw_payload):
        return f"/t/{t.id}/document", "GeM"
    return None


# Vercel answers with at most 4.5 MB; GeM bid documents are ~0.1-2 MB.
PARTNER_FILE_MAX = 4 * 1024 * 1024
# One per process, reused (connections pooled). Redirects are not followed: the
# address is ours to build, and a redirect could lead anywhere.
_files_client = httpx.Client(timeout=30, follow_redirects=False)


def _partner_file(raw) -> str | None:
    """The full address of a GeM partner bid's own document, or None.

    The paths come from a scraped page, so only ones under /tenderdocuments/ are
    used (bid_document_path), always on the file server named by PARTNER_FILES_URL
    (a secret)."""
    base = os.environ.get("PARTNER_FILES_URL", "").rstrip("/")
    path = bid_document_path(raw)
    if not base or not path:
        return None
    return base + path


@router.get("/t/{tender_id}/document")
def tender_document(tender_id: int, db: Session = Depends(get_db),
                    user: User | None = Depends(current_user)) -> Response:
    """A GeM partner bid's document, fetched and passed through. Visitors stay on
    our site and never see the partner's address. Signed-in only, as on the page."""
    if user is None:
        return RedirectResponse("/login?" + urlencode({"next": f"/t/{tender_id}"}), 303)
    security.enforce(db, f"doc:{user.id}", 60, 3600,
                     "Too many downloads in an hour. Please try again later.")
    raw = db.scalar(select(Tender.raw_payload).where(Tender.id == tender_id))
    url = _partner_file(raw)
    if url is None:
        raise HTTPException(status_code=404, detail="No document for this tender.")
    body = bytearray()
    try:
        with _files_client.stream("GET", url, headers={"User-Agent": user_agent()}) as resp:
            if resp.status_code == 200:
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > PARTNER_FILE_MAX:
                        break
            status = resp.status_code
    except (httpx.HTTPError, RuntimeError) as exc:    # RuntimeError: CONTACT_EMAIL unset
        log.warning("partner document for tender %s: %s", tender_id, exc)
        status = 0
    if status != 200 or len(body) > PARTNER_FILE_MAX or not body.startswith(b"%PDF"):
        log.warning("partner document for tender %s: status %s, %d bytes",
                    tender_id, status, len(body))
        raise HTTPException(status_code=502,
                            detail="The document could not be fetched just now. Please try again shortly.")
    if is_wrong_document(bytes(body), raw.get("reference_no")):
        log.warning("partner document for tender %s is not its bid document", tender_id)
        raise HTTPException(status_code=502,
                            detail="The document could not be fetched just now. Please try again shortly.")
    ref = re.sub(r"[^A-Za-z0-9-]+", "_", str(raw.get("reference_no") or f"tender-{tender_id}"))
    return Response(bytes(body), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{ref}.pdf"',
        "Cache-Control": "private, max-age=3600"})


@router.get("/t/{tender_id}", response_class=HTMLResponse)
def tender_detail(
    tender_id: int, request: Request, db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
) -> str:
    """Everything the aggregator holds for one notice, on our own page."""
    t = db.get(Tender, tender_id)
    if t is None:
        raise HTTPException(status_code=404, detail="tender not found")
    src = sources(db).get(t.source_id)
    if src is None and t.source_id:
        # The list is cached for 5 minutes; a source made since (the first
        # private tender's) is read on its own rather than shown as unknown.
        src = db.get(Source, t.source_id)

    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    sectors = sorted(SECTOR_LABELS[k] for k in derive_sectors(t.title))
    places = sorted(derive_states(t.title) | derive_districts(t.title))

    today = today_ist()
    company = _profile_of(db, user)
    code, items, missing = verdict(t, company, _my_documents(db, company))
    label, _rank = days_left(t.deadline, today)
    facts = tender_facts(t, today)
    found = _document_for(db, t)
    state, city = place_of(t)
    mine = _saved_item(db, user, t.id)
    # Absolute, for the WhatsApp share text: PUBLIC_BASE_URL in production,
    # where the request's own host is Vercel's internal one.
    page_url = (os.environ.get("PUBLIC_BASE_URL") or str(request.base_url)).rstrip("/") \
        + f"/t/{t.id}"
    # Posted on Tenderleo by a verified company: who to send a bid to. The email
    # is for signed-in visitors only; the phone and site address are never shown.
    private = None
    from .private_tenders import schema_ready
    if src is not None and src.name == PRIVATE_SOURCE and schema_ready(db):
        pt = db.execute(select(PrivateTender).where(PrivateTender.tender_id == t.id)
                        ).scalar_one_or_none()
        private = {"name": pt.contact_name if pt and user else "",
                   "email": pt.contact_email if pt and user else "", "nit": None,
                   "bidding": None}
        # Written with the govt-style pages: the notice section by section.
        # public_view() leaves out the openers, invited list and site address.
        if pt is not None and pt.tender_no and (pt.nit or {}).get("basic"):
            from .private_nit import public_view
            private["nit"] = public_view(pt, signed_in=user is not None)
            from .private_bids import bids_ready, tender_side
            if bids_ready(db) and pt.status == "live":
                private["bidding"] = tender_side(db, pt, user, company)
    return render(
        "tender.html", title=t.title[:60], t=t, company=company, raw=raw,
        state=state, city=city, tmap=tender_map(state, city), today=today, page_url=page_url,
        share_url="https://wa.me/?" + urlencode({"text": f"{t.title}\n{page_url}"}),
        # Signed out the heart still draws, and says what it needs: hiding it
        # would make saving a feature nobody discovers.
        saved=mine is not None, participating=bool(mine and mine.participating),
        signed_in=user is not None,
        company_answered=company is not None and not (
            company.years_in_business is None and company.annual_turnover is None
            and company.largest_similar_work is None and company.bid_capacity is None
            and company.emd_budget is None and not company.registrations),
        checklist=items, verdict=code, verdict_label=verdict_label(code),
        missing_documents=missing, summary=_summary(t, sectors, places, label),
        sectors=sectors, facts=facts, days_label=label,
        # The bid document is for signed-in visitors only. Signed out, its link
        # is not printed at all; the page shows a sign-in button in its place.
        document={"url": found[0], "source": found[1]} if found and user else None,
        document_locked=bool(found) and user is None,
        login_url="/login?" + urlencode({"next": f"/t/{t.id}"}),
        ref=_cppp_id(raw, t.external_ref) or "not recorded",
        source_name=shown_name(src.name) if src else "the source portal",
        licence=src.license if src else "see /sources",
        search_url=_portal_url(src),
        cppp_box=bool(src and src.name == "CPPP" and _cppp_can_open(t, raw)),
        private=private,
    )


@router.get("/t/{tender_id}/extras")
def tender_extras(
    tender_id: int, db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
) -> dict:
    """The slow parts of the tender page, fetched by its script after it shows:
    the signed-in company's fit and the related-tender lists."""
    t = db.get(Tender, tender_id)
    if t is None:
        raise HTTPException(status_code=404, detail="tender not found")
    today = today_ist()
    return {"fit": _fit(db, _profile_of(db, user), t, today),
            "more": _related(db, t, today)}


# ---- CPPP lookup: the visitor types CPPP's CAPTCHA here, we fetch the tender ---

def _cppp_id(raw: dict, external_ref: str | None) -> str:
    return (raw.get("tender_id") or external_ref or "").strip()


def _cppp_can_open(t: Tender, raw: dict) -> bool:
    return cppp_relay.can_open(_cppp_id(raw, t.external_ref), t.deadline)


def _cppp_tender(db: Session, tender_id: int) -> Tender:
    t = db.get(Tender, tender_id)
    src = db.get(Source, t.source_id) if t and t.source_id else None
    raw = t.raw_payload if t and isinstance(t.raw_payload, dict) else {}
    if (t is None or src is None or src.name != "CPPP"
            or not _cppp_can_open(t, raw)):
        raise HTTPException(status_code=404, detail="no CPPP lookup for this tender")
    return t


def _cppp_failed(t: Tender, problem: str = "") -> HTMLResponse:
    return HTMLResponse(
        render("cppp_failed.html", title="CPPP unavailable", t=t, problem=problem,
               search_url=CPPP_SEARCH, ref=_cppp_id(t.raw_payload or {}, t.external_ref)),
        status_code=404 if problem else 502,
    )


def _cppp_limit(request: Request, db: Session) -> None:
    # Every request here costs CPPP a hit and Kernel's credit some browser time.
    security.enforce(db, f"cppp:{security.client_ip(request)}", 30, 3600,
                     "Too many CPPP lookups. Try again in an hour.")


# Kernel's free $5 a month is about 83 browser hours. 60 a day at 90 active seconds
# each is 45 hours, so a busy day or a bot cannot spend the month's credit.
CPPP_LOOKUPS_PER_DAY = 60


@router.post("/t/{tender_id}/cppp/captcha")
def cppp_captcha(request: Request, tender_id: int, body: dict = Body(default={}),
                 db: Session = Depends(get_db)):
    """Starts only on the visitor's click, because each start runs a cloud browser."""
    t = _cppp_tender(db, tender_id)
    _cppp_limit(request, db)
    ref = _cppp_id(t.raw_payload or {}, t.external_ref)
    state = str(body.get("state") or "")
    if not state:
        security.enforce(db, "cppp:all", CPPP_LOOKUPS_PER_DAY, 86400,
                         "Tender lookups are busy today. Please use the CPPP link below.")
    try:
        cap = cppp_relay.new_image(state, ref) if state else cppp_relay.start(ref, t.deadline)
    except cppp_relay.Expired:
        return JSONResponse({"error": "This took too long. Please reload the page and try again."}, 410)
    except cppp_relay.NotListed:
        return JSONResponse({"error": "CPPP's list does not show this tender now."}, 404)
    except (httpx.HTTPError, cppp_relay.RelayError, RuntimeError):
        log.exception("CPPP lookup failed to start")
        return JSONResponse({"error": "CPPP is not answering. Please use the link below."}, 502)
    return {"state": cap.state, "image": cap.image}


@router.post("/t/{tender_id}/cppp", response_class=HTMLResponse)
async def cppp_open(request: Request, tender_id: int, db: Session = Depends(get_db)):
    # Sync database calls go to the threadpool: run here they would stall the
    # event loop, and every other request with it, for each round trip.
    t = await run_in_threadpool(_cppp_tender, db, tender_id)
    await run_in_threadpool(_cppp_limit, request, db)
    form = parse_qs((await request.body()).decode(errors="replace"))
    state = form.get("state", [""])[0]
    captcha = form.get("captcha", [""])[0].strip()[:20]
    ref = _cppp_id(t.raw_payload or {}, t.external_ref)
    try:
        got = await run_in_threadpool(cppp_relay.submit, state, ref, captcha)
    except cppp_relay.Expired:
        return _cppp_failed(t, "That took too long and CPPP's page has closed")
    except (httpx.HTTPError, cppp_relay.RelayError, RuntimeError):
        log.exception("CPPP lookup failed")
        return _cppp_failed(t)
    if isinstance(got, cppp_relay.Captcha):
        return render("cppp_captcha.html", title="Open tender details", t=t, captcha=got)
    return render("cppp_tender.html", title=t.title, t=t, sections=got.sections, ref=ref)


# ---- corpus browser --------------------------------------------------------

@router.get("/browse", response_class=HTMLResponse)
def browse(db: Session = Depends(get_db)) -> str:
    """Read-only view of the whole corpus. Filtering happens in GET /tenders --
    this page is the form around it, not a second query path."""
    return shared(db, ("browse",), 300, _browse_page)


def _browse_page(db: Session) -> str:
    # A partner shown under another portal's name (facts.SHOWN_AS) is not offered on
    # its own: choosing that portal includes it (api.listing_filters).
    rows = db.execute(select(Source.id, Source.name).where(Source.name.not_in(SHOWN_AS))
                      .order_by(Source.name)).all()
    # The "Private tenders only" box: which source holds them, for the tag the
    # script puts on each private row, and how many are open now, for its count.
    pvt = next((sid for sid, name in rows if name == PRIVATE_SOURCE), None)
    open_private = db.execute(
        select(func.count()).select_from(Tender)
        .where(Tender.source_id == pvt, Tender.duplicate_of.is_(None),
               or_(Tender.deadline.is_(None), Tender.deadline >= today_ist()))
    ).scalar_one() if pvt is not None else 0
    return render(
        "browse.html", title="Browse tenders", sources=rows,
        states=STATES, sectors=sorted(SECTOR_LABELS.items(), key=lambda kv: kv[1]),
        quick_sectors=BROWSE_QUICK_SECTORS, private_source=pvt, open_private=open_private,
        districts={st: sorted(ds) for st, ds in DISTRICTS.items()})


# The category buttons over the results: short names for the busiest sectors.
# "More" opens the full Category list in the filters.
BROWSE_QUICK_SECTORS = (("civil_construction", "Construction"), ("it_services", "IT"),
                        ("medical_pharma", "Health"), ("electrical_power", "Power"),
                        ("manpower_security", "Manpower"))


# ---- buyers ----------------------------------------------------------------
#
# The strip on the home pages and the page each name in it opens. A buyer is one
# name_key (app/names.py): every spelling of it, exactly, never a substring that
# pulls in a neighbouring office.

# Placeholders some portals print in the buyer column; never a buyer.
NO_BUYER = ("n/a", "na", "-", "--", "")


def _named_buyer():
    return (Tender.organization.is_not(None),
            func.lower(Tender.organization).not_in(NO_BUYER))


def _open_spellings(db: Session, today: date) -> list[tuple[str, int]]:
    """(spelling, open notices) for every buyer name with an open notice, shared
    for ten minutes."""
    def compute(db):
        is_open = or_(Tender.deadline.is_(None), Tender.deadline >= today)
        return [tuple(r) for r in db.execute(
            select(Tender.organization, func.count())
            .where(*_named_buyer(), Tender.duplicate_of.is_(None), is_open)
            .group_by(Tender.organization)
        )]
    return shared(db, ("open_spellings", today), 600, compute)


def _open_buyers(db: Session, today: date) -> list[tuple[str, int]]:
    """Every buyer with an open notice, spellings merged, busiest first."""
    return shared(db, ("open_buyers", today), 600,
                  lambda db: merge_buyers(_open_spellings(db, today)))


def _spellings_of(db: Session, today: date, name: str) -> list[str]:
    """Every spelling of `name`'s buyer that has an open notice, and `name` itself."""
    by_key = shared(db, ("buyer_spellings", today), 600,
                    lambda db: buyer_spellings(n for n, _c in _open_spellings(db, today)))
    return sorted({name, *by_key.get(name_key(name), ())})


@router.get("/buyers/strip")
def buyers_strip(db: Session = Depends(get_db)) -> JSONResponse:
    """All buyers for the home-page strip. Fetched after the page shows, so the
    thousand-odd names do not weigh down every home page load."""
    return JSONResponse([[n, c] for n, c in _open_buyers(db, today_ist())])


BUYERS_PAGE = 60


def _state_buyers(db: Session, today: date, state: str) -> list[tuple[str, int]]:
    """(buyer, open tenders in the state) for every buyer with one there, by
    the same state rule as /browse?state=, busiest first."""
    def compute(db):
        portals = [s.id for s in sources(db).values() if PORTAL_STATE.get(s.name) == state]
        rows = db.execute(
            select(Tender.organization, func.count())
            .where(*_named_buyer(), *_open_now(today),
                   state_clause(state, portals, db.get_bind().dialect.name))
            .group_by(Tender.organization))
        return merge_buyers(rows)
    return shared(db, ("state_buyers", today, state), 600, compute)


@router.get("/buyers", response_class=HTMLResponse)
def buyers_page(q: str = "", state: str = "", page: int = 1,
                db: Session = Depends(get_db)) -> str:
    """Every company with an open tender, as logo tiles, searchable by name
    and narrowed to one state (buyers with an open tender there). An unknown
    state is ignored rather than showing nothing."""
    q = q.strip()[:100]
    state = state if state in STATES else ""
    today = today_ist()
    every = _state_buyers(db, today, state) if state else _open_buyers(db, today)
    hits = [b for b in every if q.lower() in b[0].lower()] if q else every
    pages = max(1, -(-len(hits) // BUYERS_PAGE))
    page = min(max(page, 1), pages)
    return render("buyers.html", title="Find tenders by company", q=q, state=state,
                  states=STATES, page=page,
                  pages=pages, total=len(hits),
                  buyers=hits[(page - 1) * BUYERS_PAGE: page * BUYERS_PAGE])


BUYER_PAGE = 30


@router.get("/buyer", response_class=HTMLResponse)
def buyer_page(name: str = "", sort: str = "", page: int = 1,
               db: Session = Depends(get_db),
               user: User | None = Depends(current_user)) -> str:
    """One buyer's open tenders, by relevance to your answers or closing soonest.

    Relevance needs a profile to rank against. Without one the page says so and
    lists by deadline, rather than pretending some other order is "relevant".
    """
    name = name.strip()
    if not name:
        raise HTTPException(status_code=404, detail="no buyer named")
    today = today_ist()
    profile = _profile_of(db, user)
    if sort not in ("relevance", "deadline"):
        sort = "relevance" if profile is not None else "deadline"
    page = max(page, 1)
    live = (Tender.organization.in_(_spellings_of(db, today, name)), Tender.duplicate_of.is_(None),
            or_(Tender.deadline.is_(None), Tender.deadline >= today))
    by_deadline = select(Tender.id).where(*live).order_by(
        Tender.deadline.is_(None), Tender.deadline, Tender.id)

    score_of: dict[int, tuple[int, tuple]] = {}
    if profile is not None:
        ids = set(db.scalars(select(Tender.id).where(*live)))
        # Relaxed on purpose: on one buyer's page a saved state boundary would
        # hide most of what the visitor clicked through to see.
        d = match_digest(db, profile, today, strict=set())
        score_of = {tid: (s, r) for s, r, tid in d.scored if tid in ids}

    if sort == "relevance" and profile is not None:
        ranked = sorted(score_of, key=lambda tid: -score_of[tid][0])
        order = ranked + [i for i in db.scalars(by_deadline) if i not in score_of]
        total = len(order)
    else:
        order = None
        total = db.scalar(select(func.count()).select_from(Tender).where(*live)) or 0
    pages = max(1, -(-total // BUYER_PAGE))
    page = min(page, pages)
    if order is not None:
        page_ids = order[(page - 1) * BUYER_PAGE: page * BUYER_PAGE]
    else:
        page_ids = list(db.scalars(by_deadline.offset((page - 1) * BUYER_PAGE).limit(BUYER_PAGE)))

    rows_by_id = hydrate(db, page_ids)
    top = max((s for s, _r in score_of.values()), default=0)
    shown = []
    for tid in page_ids:
        t = rows_by_id.get(tid)
        if t is None:
            continue
        if tid in score_of:
            s, r = score_of[tid]
            shown.append((t, str(s), rank_class(s, top), list(r)))
        else:
            gutter, rank = days_left(t.deadline, today)
            shown.append((t, gutter, rank, []))
    return render("buyer.html", title=name, buyer=name, sort=sort, page=page,
                  pages=pages, total=total,
                  matched=len(score_of) if profile is not None else None,
                  has_profile=profile is not None, shown=shown)


# ---- wishlist --------------------------------------------------------------
#
# Saving needs an account: the list belongs to a person, and an anonymous one
# could not be shown back to them on their next visit.


def _saved_item(db: Session, user: User | None, tender_id: int) -> WishlistItem | None:
    """This user's save of this tender, or None (always None signed out)."""
    if user is None:
        return None
    return db.execute(
        select(WishlistItem).where(WishlistItem.user_id == user.id,
                                   WishlistItem.tender_id == tender_id)
    ).scalar_one_or_none()


@router.get("/wishlist", response_class=HTMLResponse)
def wishlist(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if user is None:
        return RedirectResponse("/login?next=/wishlist", status_code=303)
    rows = db.execute(
        select(Tender, WishlistItem.created_at)
        .join(WishlistItem, WishlistItem.tender_id == Tender.id)
        .where(WishlistItem.user_id == user.id)
        # Soonest deadline first: a saved list is a to-do list, and the one
        # closing next is the one that needs deciding.
        .order_by(Tender.deadline.asc().nulls_last(), WishlistItem.created_at.desc())
    ).all()
    return render("wishlist.html", title="Saved tenders",
                  saved=[t for t, _ in rows], today=today_ist())


@router.post("/wishlist/{tender_id}")
def wishlist_add(tender_id: int, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to save tenders")
    _save(db, user, tender_id)
    db.commit()
    return JSONResponse({"saved": True})


def _save(db: Session, user: User, tender_id: int) -> WishlistItem:
    if db.get(Tender, tender_id) is None:
        raise HTTPException(status_code=404, detail="tender not found")
    item = _saved_item(db, user, tender_id)
    # Saving something already saved is not an error; it is what a second tab
    # or an impatient second click looks like.
    if item is None:
        item = WishlistItem(user_id=user.id, tender_id=tender_id)
        db.add(item)
    return item


@router.delete("/wishlist/{tender_id}")
def wishlist_remove(tender_id: int, db: Session = Depends(get_db),
                    user: User | None = Depends(current_user)):
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to save tenders")
    item = _saved_item(db, user, tender_id)
    if item is not None:
        db.delete(item)
        db.commit()
    return JSONResponse({"saved": False})


@router.post("/participate/{tender_id}")
def participate(tender_id: int, db: Session = Depends(get_db),
                user: User | None = Depends(current_user)):
    """Ready to fill this tender: saved, and listed on the dashboard as a bid
    in progress."""
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to track your bids")
    _save(db, user, tender_id).participating = True
    db.commit()
    return JSONResponse({"participating": True})


@router.delete("/participate/{tender_id}")
def participate_stop(tender_id: int, db: Session = Depends(get_db),
                     user: User | None = Depends(current_user)):
    """Back to a plain save; the tender stays saved."""
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to track your bids")
    item = _saved_item(db, user, tender_id)
    if item is not None:
        item.participating = False
        db.commit()
    return JSONResponse({"participating": False})


# ---- dashboard ---------------------------------------------------------------
#
# One page per person: the bids they are working on, what they saved, and the
# browse searches they run again and again.

# The /browse parameters a saved search may carry. Anything else is dropped, so
# a stored query can only ever reproduce a browse page.
# `closing` (a "Closing" button) is kept and turned back into a deadline on
# reopen; the deadline_to it produced is not, since that date goes stale.
SEARCH_KEYS = ("q", "organization", "source_id", "state", "city", "sector", "sort",
               "include_closed", "closing", "private", "min_value", "max_value")
MAX_SEARCHES = 50


def clean_query(query: str) -> str:
    """The browse query string, keeping only SEARCH_KEYS, each value capped."""
    got = parse_qs(query.lstrip("?")[:1000])
    return urlencode([(k, got[k][0][:100]) for k in SEARCH_KEYS if got.get(k)])


DASH_RANGES = (7, 30, 90)


def _per_day(pairs, start: date, days: int) -> list[int]:
    """Counts per day from (date, n) pairs, oldest first, for `days` days."""
    out = [0] * days
    for day, n in pairs:
        if day is not None and 0 <= (day - start).days < days:
            out[(day - start).days] += n
    return out


def _weekly(daily: list[int]) -> list[int]:
    """Seven days to a point, for the long range: 90 daily points are noise."""
    return [sum(daily[i:i + 7]) for i in range(0, len(daily), 7)]


def _published_per_day(db: Session, start: date, today: date) -> list[tuple[date, int]]:
    """Every tender published per day since `start`: the chart's "Total" line.
    The same for everyone, so shared for ten minutes."""
    def compute(db):
        return [tuple(r) for r in db.execute(
            select(Tender.published_date, func.count())
            .where(Tender.duplicate_of.is_(None), Tender.published_date >= start,
                   Tender.published_date <= today)
            .group_by(Tender.published_date))]
    return shared(db, ("published_per_day", start, today), 600, compute)


def _change(now: int, before: int) -> tuple[str, str]:
    """The small badge under a figure: (text, "up" | "down" | "flat")."""
    if not before:
        return (f"+{now} new" if now else "No change", "up" if now else "flat")
    pct = round(100 * (now - before) / before)
    return (f"{'+' if pct >= 0 else ''}{pct}%", "up" if pct > 0 else "down" if pct < 0 else "flat")


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(db: Session = Depends(get_db), user: User | None = Depends(current_user),
              days: int = 30):
    """One person's own page: four figures with how they moved over the chosen
    range, tenders published against tenders matched, the deadlines coming
    up, then the searches, bids and saves themselves."""
    if user is None:
        return RedirectResponse("/login?next=/dashboard", status_code=303)
    days = days if days in DASH_RANGES else 30
    today = today_ist()
    start = today - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    rows = db.execute(
        select(Tender, WishlistItem.participating, WishlistItem.created_at)
        .join(WishlistItem, WishlistItem.tender_id == Tender.id)
        .where(WishlistItem.user_id == user.id)
        .order_by(Tender.deadline.asc().nulls_last(), WishlistItem.created_at.desc())
    ).all()
    searches = db.execute(
        select(SavedSearch.id, SavedSearch.name, SavedSearch.query)
        .where(SavedSearch.user_id == user.id)
        .order_by(SavedSearch.created_at.desc())
    ).all()
    company = _profile_of(db, user)

    def added_in(since: date, until: date, bidding: bool) -> int:
        return sum(1 for _t, p, at in rows if bool(p) == bidding and at is not None
                   # created_at is naive UTC; the period is India's dates
                   and since <= ist(at).date() <= until)

    # Matches: the company's open matches, and how many of them were
    # published in this range against the range before it.
    matched_total, matched_days, matched_prev = 0, [0] * days, 0
    if company is not None:
        d = match_digest(db, company, strict=strict_set(company))
        matched_total = d.total
        matched_days = _per_day(d.published, start, days)
        matched_prev = sum(_per_day(d.published, prev_start, days))
    total_days = _per_day(_published_per_day(db, start, today), start, days)
    if days > 30:
        total_days, matched_days = _weekly(total_days), _weekly(matched_days)

    open_rows = [(t, p) for t, p, _at in rows if t.deadline is None or t.deadline >= today]
    upcoming = [(t, p) for t, p in open_rows if t.deadline is not None]
    soon = [x for x in upcoming if (x[0].deadline - today).days <= 7]
    stats = [
        ("Matched Tenders", "target", matched_total,
         _change(sum(matched_days), matched_prev) if company else ("Set up your profile", "flat")),
        ("Saved Tenders", "heart", sum(1 for _t, p, _a in rows if not p),
         _change(added_in(start, today, False), added_in(prev_start, start - timedelta(days=1), False))),
        ("Bids in Progress", "check-circle", sum(1 for _t, p, _a in rows if p),
         _change(added_in(start, today, True), added_in(prev_start, start - timedelta(days=1), True))),
        ("Upcoming Deadlines", "calendar", len(soon), (f"{len(upcoming)} still open", "flat")),
    ]
    return render("dashboard.html", title="Your dashboard", email=user.email,
                  company=company, days=days,
                  profile_pct=profile_complete(company) if company else 0, ranges=DASH_RANGES, stats=stats,
                  trend_total=total_days, trend_matched=matched_days, trend_start=start,
                  trend_step=7 if days > 30 else 1, upcoming=upcoming[:5],
                  bidding=[t for t, p, _a in rows if p], saved=[t for t, p, _a in rows if not p],
                  searches=searches, today=today)


@router.post("/searches")
def search_save(db: Session = Depends(get_db), user: User | None = Depends(current_user),
                name: str = Body("", embed=True), query: str = Body("", embed=True)):
    if user is None:
        raise HTTPException(status_code=401, detail="sign in to save searches")
    query = clean_query(query)
    if not query:
        raise HTTPException(status_code=422, detail="nothing to save: pick a filter first")
    n = db.scalar(select(func.count()).select_from(SavedSearch)
                  .where(SavedSearch.user_id == user.id))
    if n >= MAX_SEARCHES:
        raise HTTPException(status_code=422,
                            detail=f"you have {MAX_SEARCHES} saved searches; delete one first")
    item = SavedSearch(user_id=user.id, name=name.strip()[:80] or "My search", query=query)
    db.add(item)
    db.commit()
    return JSONResponse({"id": item.id, "name": item.name, "query": item.query}, 201)


@router.delete("/searches/{search_id}")
def search_delete(search_id: int, db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    if user is None:
        raise HTTPException(status_code=401, detail="sign in first")
    # Scoped to the owner: someone else's id is simply not found.
    item = db.execute(select(SavedSearch).where(
        SavedSearch.id == search_id, SavedSearch.user_id == user.id)).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="no such saved search")
    db.delete(item)
    db.commit()
    return JSONResponse({"deleted": True})


# ---- operator dashboard -----------------------------------------------------
# Not linked from anywhere a visitor can see, and 404 rather than 403 for
# everyone else: a 403 confirms the page exists, which is the one thing a
# stranger probing for an admin panel is trying to learn.


def _require_admin(user) -> None:
    if not admin_data.is_admin(user):
        raise HTTPException(status_code=404, detail="Not found")


@router.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    _require_admin(user)
    job = adminjobs.current()
    return render(
        "admin.html",
        title="Operations",
        activity=activity.current(),
        totals=admin_data.totals(db),
        daily=admin_data.daily_intake(db, days=7),
        sources=admin_data.by_source(db),
        failing=admin_data.failing_sources(db),
        collection=admin_data.collection_progress(db),
        disabled=admin_data.disabled_sources(db),
        enrichment=admin_data.enrichment_progress(db),
        runs=admin_data.recent_runs(db),
        connectors=[adminjobs.DAILY_JOB, adminjobs.ENRICH_JOB, *REGISTRY],
        enrich_job=adminjobs.ENRICH_JOB,
        max_workers=adminjobs.MAX_WORKERS,
        job=job.as_dict() if job else None,
        # The panel says which machine would do the fetching, because that is
        # the whole question with GeM: it answers a home connection and refuses
        # a datacenter one.
        host=platform.node(),
        can_browser=adminjobs.can_run_jobs(),
    )


@router.get("/admin/stats")
def admin_stats(db: Session = Depends(get_db), user=Depends(current_user)):
    """The same numbers as JSON, so the page can refresh without a reload."""
    _require_admin(user)
    job = adminjobs.current()
    return JSONResponse({
        "totals": admin_data.totals(db),
        "daily": admin_data.daily_intake(db, days=7),
        "sources": [
            {**s, "last_seen": s["last_seen"].isoformat() if s["last_seen"] else None}
            for s in admin_data.by_source(db)
        ],
        "failing": [{**f, "at": f["at"].isoformat()} for f in admin_data.failing_sources(db)],
        "enrichment": admin_data.enrichment_progress(db),
        "job": job.as_dict() if job else None,
    })


@router.get("/admin/live")
def admin_live(db: Session = Depends(get_db), user=Depends(current_user)):
    """Cheap counters for the ticker. Polled, so it stays two counts wide."""
    _require_admin(user)
    job = adminjobs.current()
    return JSONResponse({
        **admin_data.live_counts(db),
        "job": job.as_dict() if job else None,
        "activity": activity.current(),
    })


@router.post("/admin/fetch")
def admin_fetch(
    user=Depends(current_user),
    # JSON, like every other write in this app. An earlier version read a form
    # here, which needs python-multipart -- a dependency this project does not
    # carry and does not need, since nothing else posts forms either.
    connector: str = Body("GeM", embed=True),
    pages: int | None = Body(None, embed=True),
    since_hours: float | None = Body(None, embed=True),
    # How many bid documents to read in the same job once the listing is in.
    # A listing row without its document has no EMD, no value and no links, so
    # fetching without this leaves half a tender behind for a later pass.
    enrich: int | None = Body(None, embed=True),
    workers: int | None = Body(None, embed=True),
):
    """Start a connector in THIS process, using THIS machine's connection."""
    _require_admin(user)
    ok, message = adminjobs.start(
        connector,
        max_pages=pages if pages and pages > 0 else None,
        since_hours=since_hours if since_hours and since_hours > 0 else None,
        then_enrich=enrich if enrich and enrich > 0 else 0,
        workers=workers if workers and workers > 0 else 4,
    )
    return JSONResponse({"ok": ok, "message": message}, status_code=200 if ok else 409)
