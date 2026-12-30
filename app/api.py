from __future__ import annotations

import csv
import hmac
import io
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from urllib.parse import urlencode
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exception_handlers import http_exception_handler
from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session

from . import mailer, oauth, security
from .admin import is_admin
from .auth import (
    AuthError,
    authenticate,
    clear_session_cookie,
    current_user,
    make_verification_token,
    user_from_verification_token,
    register,
    set_session_cookie,
    user_from_google,
)
from .connectors import REGISTRY
from .db import SessionLocal, get_db
from .districts import DISTRICTS
from .facts import SHOWN_AS, shown_name, sources
from .names import merge
from .geo import PORTAL_STATE, city_clause, fill_states, sector_clause, state_clause
from .matching import (ALL_DISTRICTS, SECTOR_LABELS, STATES, find_matches, save_snapshot,
                       warm_candidates)
from .matching import _snapshots_on as matching_snapshots_on
from .models import Company, ConnectorRun, Source, Tender, User
from .models import today_ist, utcnow
from .retention import DEFAULT_RETENTION_DAYS, purge_expired
from .schemas import (
    CompanyIn,
    CompanyOut,
    MatchOut,
    Page,
    SourceOut,
    TenderFullOut,
    TenderOut,
)
from .web import PRIVATE_SOURCE, asset, render, router as web_router
from .bids import router as bids_router
from .documents import router as documents_router
from .private_bids import router as private_bids_router
from .private_nit import router as private_nit_router
from .private_tenders import router as private_router
from .ai.routes import router as ai_router

log = logging.getLogger(__name__)

# Swagger's default page is served by FastAPI itself, which leaves no room for
# our stylesheet or our nav. Turning the built-in route off and rendering the
# same helper by hand gets both, without reimplementing anything Swagger does.
DOCS_PATHS = {"/docs", "/redoc", "/docs/oauth2-redirect"}

@asynccontextmanager
async def lifespan(_app):
    # Not on serverless: a frozen instance would never finish the load.
    if not os.getenv("VERCEL"):
        threading.Thread(target=warm_candidates, daemon=True).start()
    # The fetching laptop starts the day's run with the server (mac/start.sh),
    # so the admin page opens onto it already going.
    job = os.getenv("AUTOSTART_JOB", "").strip()
    from . import adminjobs
    if job and adminjobs.can_run_jobs():
        log.info("autostart %s: %s", job, adminjobs.start(job)[1])
    yield


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    title="Tenderleo",
    version="0.1.0",
    description=(
        "Aggregated public procurement notices from official Indian government "
        "sources. Every record carries its source and licence -- see GET /sources. "
        "GeM (gem.gov.in) is not and will not be a source: its robots.txt "
        "disallows automated access, so that data requires a data-sharing "
        "agreement rather than a scraper."
    ),
)


# The site is served from a home connection through a tunnel, so upload bandwidth
# is the narrow pipe: text shrinks to about a fifth.
app.add_middleware(GZipMiddleware, minimum_size=1000)


# No database behind these (or, for cron, a secret in front), so no throttle.
UNTHROTTLED = ("/static/", "/healthz", "/health", "/robots.txt", "/cron/")

# Public JSON that reads no session: identical for everyone, so edge-cacheable.
EDGE_CACHED = {"/tenders", "/sources", "/buyers/strip", "/robots.txt"}


@app.middleware("http")
async def harden(request: Request, call_next):
    """One nonce per response, and the headers that make the CSP meaningful.

    The nonce is put on request.state before the handler runs so page() can stamp
    it onto every <script> and <style> tag it emits.
    """
    nonce = security.make_nonce()
    request.state.csp_nonce = nonce
    # CSRF, second layer. SameSite=Lax keeps the session cookie off cross-site
    # POSTs, but a cross-site form can still hit /auth/logout (the response's
    # Set-Cookie clears the session) or /auth/login (signs the victim into the
    # attacker's account). Browsers label every request with Sec-Fetch-Site;
    # curl and API clients send none and are unaffected.
    path = request.url.path
    ip = None if path.startswith(UNTHROTTLED) else security.client_ip(request)
    if (request.method not in ("GET", "HEAD", "OPTIONS")
            and request.headers.get("sec-fetch-site") == "cross-site"):
        response = JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    elif ip and (security.over_read_budget(ip, security.READ_LIMIT) or (
            path == "/tenders"
            and security.over_read_budget("list:" + ip, security.LIST_LIMIT))):
        response = JSONResponse({"detail": "Too many requests. Wait a minute."},
                                status_code=429, headers={"Retry-After": "60"})
    else:
        response = await call_next(request)
    # Read off the app rather than hard-coded, so moving docs_url moves the
    # exemption with it.
    is_docs = request.url.path in DOCS_PATHS
    policy = security.csp_docs() if is_docs else security.csp(nonce)
    response.headers.setdefault("Content-Security-Policy", policy)
    for header, value in security.SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    # Every HTML page here is personalised by the session cookie -- the same URL
    # is the signed-out pitch, a finished profile's matches, or a redirect to
    # finish answering. With no Cache-Control at all a browser is free to fall
    # back on heuristic caching and re-show a page from before you signed in,
    # which reads as "it ignored my sign-in". Static assets keep their own
    # caching; everything else is personalised or live. JSON too: /me names the
    # signed-in account, and the site is served through a Cloudflare tunnel, so
    # nothing may be left for a shared cache to decide on its own.
    if request.url.path in EDGE_CACHED or request.url.path.startswith("/tenders/"):
        # The same for every visitor (no session read), so Vercel's CDN may keep
        # a copy. Bots re-fetching the same URL then never reach Neon, whose free
        # plan has 5 GB of transfer a month. Vercel drops s-maxage on the way to
        # the browser.
        if request.method == "GET" and response.status_code == 200:
            response.headers.setdefault(
                "Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
        else:
            response.headers.setdefault("Cache-Control", "no-store, private")
    elif not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store, private")
    elif "v=" in request.url.query:
        # asset() stamps a hash of the file into ?v=, so this URL's content never
        # changes: the browser need not even ask again.
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    else:
        # Fonts and icons, linked without a version. A day, then revalidate.
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    if security.https_only():
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


@app.exception_handler(StarletteHTTPException)
async def html_errors(request: Request, exc: StarletteHTTPException):
    """A browser opening a page gets a page, not {"detail": ...}. fetch() and API
    clients do not ask for text/html, so they keep the JSON they parse."""
    if "text/html" not in request.headers.get("accept", ""):
        return await http_exception_handler(request, exc)
    heading = "Page not found" if exc.status_code == 404 else "Something went wrong"
    message = ("This page does not exist, or it belongs to another account. "
               "If it is yours, sign in first.") if exc.status_code == 404 else str(exc.detail)
    return HTMLResponse(render("error.html", title=heading, heading=heading,
                               message=message), status_code=exc.status_code)


# The font, the animation library and the icons are served from our own origin,
# not a CDN. That is what keeps the strict CSP intact: script-src 'self' and the
# default-src 'self' fallback for font-src already allow these, so nothing here
# needs 'unsafe-inline' or a third-party host allow-listed.
_STATIC = Path(__file__).resolve().parent.parent / "static"
if _STATIC.is_dir():
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")

DOCS_BAR = """<div class=tos-bar><div class=wrap>
 <a class=tos-brand href="/">
  <svg class=tos-mark viewBox="0 0 32 32" aria-hidden="true">
   <rect width="32" height="32" fill="#1D5BA8"/>
   <g fill="#FFFFFF"><rect x="7" y="9" width="18" height="3"/>
   <rect x="7" y="14.5" width="12" height="3"/></g>
   <rect x="7" y="20" width="6" height="3" fill="#FFFFFF" fill-opacity=".55"/>
  </svg>
  <b>Tender</b><span>leo</span></a>
 <nav class=tos-nav><a href="/">Home</a><a href="/matches">Matches</a>
 <a href="/browse">Browse</a><a class=on href="/docs">API</a></nav>
</div></div>"""


@app.get("/docs", include_in_schema=False)
def docs() -> HTMLResponse:
    """Swagger UI wearing the site's stylesheet, plus the site's own nav.

    swagger_css_url points at /static, which the docs CSP already allows under
    'self' -- no new host, and the strict policy on every other page is
    untouched.
    """
    # swagger_css_url REPLACES Swagger's own stylesheet rather than adding to
    # it, which leaves the page with no layout at all. Ours goes in as a second
    # sheet after it, so it overrides rather than removes.
    page = get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{app.title} API",
        swagger_favicon_url="/static/favicon.svg",
    ).body.decode()
    page = page.replace(
        "</head>", f'<link rel="stylesheet" href="{asset("docs.css")}"></head>', 1
    )
    return HTMLResponse(page.replace("<body>", "<body>" + DOCS_BAR, 1))


app.include_router(web_router)
app.include_router(documents_router)
app.include_router(private_bids_router)   # before /private/{pid}: has /private/bids
app.include_router(private_nit_router)
app.include_router(private_router)
app.include_router(bids_router)
app.include_router(ai_router)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/sources", response_model=list[SourceOut])
def list_sources(db: Session = Depends(get_db)):
    """Sources with their compliance metadata -- transparency for our own users.
    A partner shown under another portal's name (facts.SHOWN_AS) is left out."""
    return list(db.execute(select(Source).where(Source.name.not_in(SHOWN_AS))
                           .order_by(Source.name)).scalars())


def _contains(text: str) -> str:
    """A LIKE pattern for `text` as typed: % and _ in a search are characters."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"


def listing_filters(
    db: Session = Depends(get_db),
    q: str | None = Query(None, description="Substring match on title or tender number"),
    category: str | None = None,
    status: str | None = None,
    department: str | None = None,
    organization: str | None = None,
    source_id: int | None = None,
    state: str | None = Query(None, description="A state or UT, as in GET /questionnaire"),
    city: str | None = Query(None, description="A district, as in GET /questionnaire"),
    sector: str | None = Query(None, description="A sector key, as in GET /questionnaire"),
    published_from: date | None = None,
    published_to: date | None = None,
    deadline_from: date | None = None,
    deadline_to: date | None = None,
    closing: str | None = Query(
        None, pattern="^(today|7|30)$",
        description="Closing within: today, or the next 7 or 30 days (India's date)"),
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
    include_duplicates: bool = Query(
        False, description="Include rows already linked to an earlier duplicate"
    ),
    include_closed: bool = Query(
        False, description="Include tenders whose deadline has already passed"
    ),
    private: bool = Query(
        False, description="Only private tenders: posted on Tenderleo by verified companies"
    ),
) -> list:
    """The WHERE clauses GET /tenders and GET /tenders.csv share, so the export
    is always exactly the list on screen."""
    filters = []
    if q:
        # The tender number as well as the title: people paste the number off
        # a notice to find it. Both columns have a trigram index (0005, 0023).
        like = _contains(q)
        filters.append(or_(Tender.title.ilike(like, escape="\\"),
                           Tender.external_ref.ilike(like, escape="\\")))
    if category:
        filters.append(Tender.category == category)
    if status:
        filters.append(Tender.status == status)
    if department:
        filters.append(Tender.department.ilike(_contains(department), escape="\\"))
    if organization:
        filters.append(Tender.organization.ilike(_contains(organization), escape="\\"))
    if source_id is not None:
        # A portal's own rows and any partner's shown under its name (facts.SHOWN_AS).
        chosen = sources(db).get(source_id)
        ids = [i for i, s in sources(db).items()
               if chosen is not None and shown_name(s.name) == chosen.name] or [source_id]
        filters.append(Tender.source_id.in_(ids))
    if private:
        # The private tenders are the rows of one source; until the first one
        # goes live that source does not exist, and the answer is no rows.
        pvt = [i for i, s in sources(db).items() if s.name == PRIVATE_SOURCE]
        filters.append(Tender.source_id == pvt[0] if pvt else false())
    # Exact names only: each one picks a regex out of a fixed table, and an
    # unknown one would otherwise silently filter on nothing.
    dialect = db.get_bind().dialect.name
    if state:
        if state not in STATES:
            raise HTTPException(status_code=422, detail="unknown state")
        portals = [s.id for s in sources(db).values() if PORTAL_STATE.get(s.name) == state]
        filters.append(state_clause(state, portals, dialect))
    if city:
        if city not in ALL_DISTRICTS:
            raise HTTPException(status_code=422, detail="unknown city")
        filters.append(city_clause(city, dialect))
    if sector:
        if sector not in SECTOR_LABELS:
            raise HTTPException(status_code=422, detail="unknown sector")
        filters.append(sector_clause(sector, dialect))
    if published_from:
        filters.append(Tender.published_date >= published_from)
    if published_to:
        filters.append(Tender.published_date <= published_to)
    if deadline_from:
        filters.append(Tender.deadline >= deadline_from)
    if deadline_to:
        filters.append(Tender.deadline <= deadline_to)
    if closing:
        # Worked out here, against India's date at the moment of the request,
        # not by the browser: a page left open across midnight, or a device
        # clock in another zone, would send a stale date and match nothing.
        # Both ends: "closing within 7 days" means from today on, even when
        # include_closed is set, or it would also match tenders long closed.
        days = 0 if closing == "today" else int(closing)
        today = today_ist()
        filters.append(Tender.deadline.between(today, today + timedelta(days=days)))
    if min_value is not None:
        filters.append(Tender.estimated_value >= min_value)
    if max_value is not None:
        filters.append(Tender.estimated_value <= max_value)
    if not include_duplicates:
        filters.append(Tender.duplicate_of.is_(None))
    if not include_closed:
        # Compared against today, not against Tender.status: status is derived
        # once at ingest (schemas.py) and is therefore stale the morning after a
        # tender closes. The deadline is the only field that stays true.
        # A null deadline is unknown, not expired -- the same rule retention.py
        # follows -- so those rows stay visible.
        filters.append(
            or_(Tender.deadline.is_(None), Tender.deadline >= today_ist())
        )
    return filters


SORTS = "^(deadline|published_date|first_seen_at)$"


def _order(sort: str):
    return {
        "deadline": Tender.deadline.asc(),
        "published_date": Tender.published_date.desc().nulls_last(),
        "first_seen_at": Tender.first_seen_at.desc(),
    }[sort]


@app.get("/tenders", response_model=Page)
def list_tenders(
    db: Session = Depends(get_db),
    filters: list = Depends(listing_filters),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1_000_000),
    sort: str = Query("deadline", pattern=SORTS),
):
    order = _order(sort)
    # The total rides along on every row: one round trip instead of two. As an
    # uncorrelated subquery, which Postgres counts once; a window count() over()
    # made it build every matching row before LIMIT could stop it (798 ms
    # against 14 ms for the default listing of 66k open tenders).
    # Only a page past the end has no row to carry it.
    total_q = select(func.count()).select_from(Tender).where(*filters).scalar_subquery()
    rows = db.execute(
        select(Tender, total_q)
        .where(*filters).order_by(order, Tender.id).limit(limit).offset(offset)
    ).all()
    if rows:
        total = rows[0][1]
    elif offset:
        total = db.execute(
            select(func.count()).select_from(Tender).where(*filters)
        ).scalar_one()
    else:
        total = 0
    return Page(
        total=total,
        limit=limit,
        offset=offset,
        items=[TenderOut.model_validate(r) for r, _n in rows],
    )


EXPORT_ROWS = 1000          # one spreadsheet; ~400 KB of Neon transfer at most
EXPORTS_PER_HOUR = 10


def _cell(value) -> str:
    """One CSV cell. Text that starts like a formula is prefixed with a quote,
    so a title such as "=HYPERLINK(...)" stays text when opened in Excel."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@app.get("/tenders.csv")
def export_tenders(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    filters: list = Depends(listing_filters),
    sort: str = Query("deadline", pattern=SORTS),
):
    """The list on /browse as a spreadsheet: the same filters as GET /tenders,
    first EXPORT_ROWS rows, only the columns written out. Signed-in only, and
    a few an hour, because every export is read out of Neon's monthly budget."""
    if user is None:
        back = "/browse" + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": back}), status_code=303)
    if security.over_read_budget(f"csv:{user.id}", EXPORTS_PER_HOUR, 3600):
        return JSONResponse({"detail": "Ten downloads an hour at most. Try again later."},
                            status_code=429, headers={"Retry-After": "3600"})
    rows = db.execute(
        select(Tender.id, Tender.external_ref, Tender.raw_payload["reference_no"].as_string()
               .label("reference_no"), Tender.title, Tender.organization,
               Tender.department, Tender.estimated_value, Tender.published_date,
               Tender.deadline, Tender.source_id, Tender.source_url)
        .where(*filters).order_by(_order(sort), Tender.id).limit(EXPORT_ROWS)
    ).all()
    names = {sid: s.name for sid, s in sources(db).items()}
    base = mailer.public_base_url()
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Tender number", "Title", "Buyer", "Department", "Value (INR)",
                  "Published", "Closing date", "Portal", "Tenderleo page", "Portal page"])
    for r in rows:
        out.writerow([_cell(v) for v in (
            r.reference_no if names.get(r.source_id) in SHOWN_AS else r.external_ref,
            r.title, r.organization, r.department, r.estimated_value,
            r.published_date, r.deadline, shown_name(names.get(r.source_id) or ""),
            f"{base}/t/{r.id}",
            # The partner lets us show its tenders, never link to its site.
            "" if names.get(r.source_id) in SHOWN_AS else r.source_url)])
    # The byte-order mark tells Excel the file is UTF-8 (the rupee sign, Hindi).
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             f'attachment; filename="tenderleo-{today_ist()}.csv"'})


@app.get("/tenders/{tender_id}", response_model=TenderFullOut)
def get_tender(tender_id: int, db: Session = Depends(get_db)):
    row = db.get(Tender, tender_id)
    if row is None:
        raise HTTPException(status_code=404, detail="tender not found")
    return row


# ---- Company profiles & matching ----

TOP_BUYERS = 40


@app.get("/questionnaire")
def questionnaire(db: Session = Depends(get_db)) -> dict:
    """The answer options, served from the taxonomy so the form and the API can
    never drift apart.

    Buyers are read from the corpus rather than hard-coded: they are exactly the
    strings in `tenders.organization`, so what the form offers is guaranteed to be
    something that can actually match.
    """
    buyers = db.execute(
        select(Tender.organization, func.count().label("n"))
        .where(Tender.organization.is_not(None))
        .group_by(Tender.organization)
    ).all()
    buyers = merge(buyers)[:TOP_BUYERS]                 # spellings of one buyer as one
    return {
        "sectors": [{"key": k, "label": v} for k, v in sorted(SECTOR_LABELS.items())],
        "districts": list(ALL_DISTRICTS),
        "districts_by_state": {st: list(ds) for st, ds in DISTRICTS.items()},
        "states": list(STATES),
        "buyers": [{"name": name, "tenders": n} for name, n in buyers],
    }


# ---- Accounts ----

def _owned(company: Company, user: User | None) -> Company:
    """Every saved profile belongs to exactly one account and is private to it.

    This used to let an unowned profile be read by anyone with the id. Company
    ids are sequential, so that was an enumerable leak of company names and
    contact addresses -- walking /companies/1,2,3 returned real people's email
    addresses. Signed-out visitors now preview through POST /match, which scores
    a profile without ever storing it.
    """
    if user is None or company.user_id is None or company.user_id != user.id:
        # 404 rather than 403: telling a stranger the id exists is itself a leak.
        raise HTTPException(status_code=404, detail="company not found")
    return company


def _send_verification(user: User) -> bool:
    """Never lets a mail failure break signup: the account exists either way and
    the address can be confirmed later from the banner."""
    try:
        return mailer.send_verification(user.email, make_verification_token(user))
    except Exception:
        log.exception("could not send verification mail to %s", user.email)
        return False


@app.post("/auth/signup", status_code=201)
def signup(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
):
    security.enforce(
        db, f"signup:{security.client_ip(request)}",
        security.SIGNUP_LIMIT, security.SIGNUP_WINDOW,
        "too many accounts created from this address; try again later",
    )
    try:
        user = register(db, email, password)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    set_session_cookie(response, user, request)
    _send_verification(user)
    return {"id": user.id, "email": user.email, "email_verified": user.email_verified}


@app.post("/auth/resend-verification")
def resend_verification(request: Request, db: Session = Depends(get_db),
                        user: User | None = Depends(current_user)):
    if user is None:
        raise HTTPException(status_code=401, detail="sign in first")
    # Without this, one account is a free mail cannon pointed at its own address.
    security.enforce(
        db, f"verify:{user.id}", security.MAIL_LIMIT, security.MAIL_WINDOW,
        "too many verification emails requested; try again later",
    )
    if user.email_verified:
        return {"status": "already verified"}
    delivered = _send_verification(user)
    return {
        "status": "sent" if delivered else "written to outbox.log",
        # True only when a real mail server took it; the UI says so plainly rather
        # than claiming "check your inbox" when nothing was ever sent.
        "delivered": delivered,
    }


@app.get("/auth/verify")
def verify_email(request: Request, token: str, db: Session = Depends(get_db),
                 me: User | None = Depends(current_user)):
    """Clicked from the email. Confirms the address only for someone signed in to
    that account; anyone else is sent to sign in first and comes back here.

    Signing up with another person's address costs nothing. If their click
    confirmed it, the squatter would hold a verified account -- an admin one, for
    an address on ADMIN_EMAILS -- whose password they chose. Signing in proves the
    clicker knows the password. It also means a mail scanner's prefetch changes
    nothing, and the link is never a login on its own.
    """
    user = user_from_verification_token(db, token)
    if user is None:
        return RedirectResponse("/?verify=invalid", status_code=303)
    if me is None or me.id != user.id:
        back = f"{request.url.path}?{request.url.query}"
        return RedirectResponse("/login?" + urlencode({"verify": "signin", "next": back}),
                                status_code=303)
    if not user.email_verified:
        user.email_verified = True
        db.commit()
    return RedirectResponse("/?verify=ok", status_code=303)


# ---- Google sign-in ----

def _origin(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


@app.get("/auth/google")
def google_start(request: Request):
    if not oauth.configured():
        raise HTTPException(status_code=404, detail="Google sign-in is not configured")
    state = oauth.make_state()
    response = RedirectResponse(
        oauth.authorize_url(state, _origin(request)), status_code=303
    )
    # The state is echoed by Google in the URL; keeping a copy in a cookie means a
    # forged callback needs both, which an attacker crafting a link does not have.
    response.set_cookie(
        "oauth_state", state, max_age=oauth.STATE_TTL_SECONDS, httponly=True,
        samesite="lax",
        secure=security.cookie_secure(request),
    )
    return response


@app.get("/auth/google/callback")
def google_callback(
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    if error:                       # the user pressed Cancel on the consent screen
        return RedirectResponse("/login?error=cancelled", status_code=303)
    cookie_state = request.cookies.get("oauth_state") or ""
    if (
        not code
        or not oauth.check_state(state)
        or not hmac.compare_digest(state or "", cookie_state)
    ):
        return RedirectResponse("/login?error=state", status_code=303)
    try:
        claims = oauth.exchange_code(code, _origin(request))
        user = user_from_google(
            db,
            sub=claims["sub"],
            email=claims["email"],
            email_verified=bool(claims.get("email_verified")),
        )
    except (oauth.OAuthError, AuthError) as exc:
        log.warning("google sign-in failed: %s", exc)
        return RedirectResponse("/login?error=google", status_code=303)
    # An operator signing in goes straight to the dashboard. Everyone else lands
    # on the home page and never learns the dashboard exists.
    response = RedirectResponse(
        "/admin" if is_admin(user) else "/", status_code=303
    )
    set_session_cookie(response, user, request)
    response.delete_cookie("oauth_state")
    return response


@app.post("/auth/login")
def login(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
):
    # Keyed on address AND account: one attacker cannot lock every user out by
    # spraying their emails, and one account cannot be sprayed from one host.
    ip = security.client_ip(request)
    address = (email or "").strip().lower()
    key = f"login:{ip}:{address}"
    security.enforce(
        db, key, security.LOGIN_LIMIT, security.LOGIN_WINDOW,
        "too many sign-in attempts; try again in a few minutes",
    )
    # And per account from everywhere, or an attacker with many addresses gets
    # LOGIN_LIMIT guesses per address. Higher, so a victim is not trivially
    # locked out by someone spraying their email.
    security.enforce(
        db, f"login-any:{address}", security.LOGIN_ACCOUNT_LIMIT, security.LOGIN_WINDOW,
        "too many sign-in attempts; try again in a few minutes",
    )
    try:
        user = authenticate(db, email, password)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    # A success clears both budgets; otherwise a victim who finally types the
    # right password is still refused by the per-account counter.
    security.reset_key(db, key)
    security.reset_key(db, f"login-any:{address}")
    set_session_cookie(response, user, request)
    # Same landing rule as the Google callback. "/" would bounce an operator
    # with no company profile to /profile.
    return {"id": user.id, "email": user.email,
            "next": "/admin" if is_admin(user) else "/"}


@app.post("/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db),
           user: User | None = Depends(current_user)):
    # Deleting the cookie only cleans this browser. Bumping the epoch revokes
    # the session itself, so a copy of the cookie taken earlier stops working.
    # ponytail: revokes every device's session, not just this one; a sessions
    # table is the upgrade if per-device sign-out is ever wanted.
    if user is not None:
        user.session_epoch = (user.session_epoch or 0) + 1
        db.commit()
    clear_session_cookie(response, request)
    return {"status": "signed out"}


@app.get("/healthz")
def healthz():
    """For .github/workflows/keep-warm.yml. Loading this app is ~2 s of a
    Vercel cold start, and a ping every few minutes keeps an instance loaded.
    No database dependency on purpose: Neon may keep scaling to zero, so the
    warm-up does not spend its free compute hours."""
    return {"ok": True}


@app.get("/me")
def me(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """Who am I, and which profile is mine. Drives the form's pre-fill."""
    if user is None:
        return {"user": None, "company": None}
    company = db.execute(
        select(Company).where(Company.user_id == user.id).order_by(Company.id.desc())
    ).scalars().first()
    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "email_verified": user.email_verified,
            "via_google": user.google_sub is not None,
        },
        "company": CompanyOut.model_validate(company) if company else None,
        "smtp_configured": mailer.smtp_configured(),
    }


def _apply(company: Company, payload: CompanyIn) -> Company:
    # CompanyIn has no user_id field, so ownership cannot be set from a request body.
    for field, value in payload.model_dump().items():
        setattr(company, field, value)
    company.updated_at = utcnow()
    return company


@app.post("/companies", response_model=CompanyOut, status_code=201)
def create_company(
    payload: CompanyIn,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Saves the signed-in account's one profile, overwriting rather than piling
    up a new row per edit. Signing in is required: an unowned profile could not be
    protected by anything, and it stores a company name and contact address."""
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="sign in to save a profile, or use POST /match to score one "
                   "without saving",
        )
    company = db.execute(
        select(Company).where(Company.user_id == user.id).order_by(Company.id.desc())
    ).scalars().first()
    if company is None:
        company = Company(user_id=user.id)
        db.add(company)
    _apply(company, payload)
    db.commit()
    return company


@app.get("/companies/{company_id}", response_model=CompanyOut)
def get_company(
    company_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="company not found")
    return _owned(company, user)


@app.put("/companies/{company_id}", response_model=CompanyOut)
def update_company(
    company_id: int,
    payload: CompanyIn,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="company not found")
    _apply(_owned(company, user), payload)
    db.commit()
    return company


@app.get("/companies/{company_id}/matches", response_model=list[MatchOut])
def company_matches(
    company_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    limit: int = Query(50, ge=1, le=200),
):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="company not found")
    _owned(company, user)
    return [
        MatchOut(score=score, reasons=reasons, tender=TenderOut.model_validate(t))
        for score, reasons, t in find_matches(db, company, limit=limit)
    ]


@app.post("/match", response_model=list[MatchOut])
def match_preview(
    request: Request,
    payload: CompanyIn,
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
):
    """Score a profile without saving it. This is the no-account path, so nothing
    it receives is persisted -- no row, no company name, no contact address.

    Rate limited because it is both unauthenticated and the most expensive
    endpoint here: it scans every open tender and runs regexes over each one.
    """
    security.enforce(
        db, f"match:{security.client_ip(request)}", 30, 300,
        "too many preview requests; sign in or try again shortly",
    )
    return [
        MatchOut(score=score, reasons=reasons, tender=TenderOut.model_validate(t))
        for score, reasons, t in find_matches(db, payload, limit=limit)
    ]


@app.get("/runs", include_in_schema=False)
def list_runs(db: Session = Depends(get_db), user: User | None = Depends(current_user),
              limit: int = Query(20, ge=1, le=200)):
    """Recent connector runs -- how you notice a source started refusing us.

    Operators only, and 404 like /admin for everyone else: run messages carry
    raw exception text -- hostnames, portal responses, internal paths."""
    if not is_admin(user):
        raise HTTPException(status_code=404, detail="Not found")
    rows = db.execute(
        select(ConnectorRun).order_by(ConnectorRun.started_at.desc()).limit(limit)
    ).scalars()
    return [
        {
            "source": r.source_name,
            "status": r.status,
            "started_at": r.started_at,
            "finished_at": r.finished_at,
            "fetched": r.fetched,
            "new": r.new,
            "updated": r.updated,
            "errors": r.errors,
            "message": r.message,
        }
        for r in rows
    ]


def _require_cron_secret(request: Request) -> None:
    """Shared by both cron endpoints -- one door, one lock.

    No secret configured -> 503. An endpoint that writes to the database must
    never be reachable by default because someone forgot a variable.
    """
    secret = os.getenv("CRON_SECRET", "").strip()
    if not secret:
        log.error("cron endpoint called but CRON_SECRET is not configured")
        raise HTTPException(status_code=503, detail="CRON_SECRET is not configured")
    if not hmac.compare_digest(
        request.headers.get("authorization", "").encode(), f"Bearer {secret}".encode()
    ):
        log.warning("cron: rejected a request with a bad or missing secret")
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/cron/ingest")
def cron_ingest(request: Request):
    """Fetch newly published tenders. Called daily by Vercel Cron.

    A full backfill cannot run here -- 3,200 pages at 3s is hours, against a
    300s function ceiling. An incremental run can: CPPP's listing is sorted by
    publication date descending, so `since` makes fetch_batch stop as soon as it
    reaches a record older than the window, which for one day is ~17 pages.

    Two bounds keep it inside the ceiling rather than hoping:

      * max_pages, so a connector whose listing is not date-sorted (the GePNIC
        ones are ordered by closing date) cannot walk forever.
      * a wall-clock deadline passed INTO each connector, so it stops mid-crawl
        rather than only between sources. Checking between connectors was not
        enough: CPPP is first in the registry and 40 pages at 3s is 120s on its
        own, so the between-check never got the chance to fire and the function
        was killed at the ceiling with no response body at all.

    Nothing is lost when it stops early -- rows commit in batches as they
    arrive, and the next run's overlapping `since` window re-reads whatever this
    one did not reach.
    """
    _require_cron_secret(request)

    budget = float(os.getenv("INGEST_BUDGET_SECONDS", "240"))
    since_hours = int(os.getenv("INGEST_SINCE_HOURS", "48"))
    max_pages = int(os.getenv("INGEST_MAX_PAGES", "25"))
    since = utcnow() - timedelta(hours=since_hours)

    started = time.monotonic()
    deadline = started + budget
    results, unreached, skipped = [], [], []
    for name, connector_cls in REGISTRY.items():
        if getattr(connector_cls, "requires_browser", False):
            # Needs Chromium, which this function does not have. Runs from
            # app/scheduler.py on a host with a browser instead.
            skipped.append(name)
            continue
        if time.monotonic() >= deadline:
            unreached.append(name)
            continue
        # Construction inside the try: a connector that raises on import or
        # setup must not abort every source after it in the registry.
        connector = None
        try:
            connector = connector_cls()
            if hasattr(connector, "max_pages"):
                connector.max_pages = max_pages
            summary = connector.run(since=since, deadline=deadline)
            results.append({
                "source": name, "status": summary.status,
                "fetched": summary.fetched, "new": summary.new,
                "updated": summary.updated, "skipped": summary.skipped,
                "errors": summary.errors, "message": summary.message,
            })
        except Exception as exc:                      # one source must not sink the run
            log.exception("cron/ingest: %s failed", name)
            results.append({"source": name, "status": "error", "message": str(exc)})
        finally:
            if connector is not None:
                connector.close()

    # Rows saved by a fetcher still on older code have no states yet; work
    # them out now, a bounded number, so the state filter stays a lookup.
    try:
        with SessionLocal() as db:
            filled = fill_states(db, only_open_on=today_ist(), limit=20_000)
    except Exception:
        log.exception("cron/ingest: filling tender states failed")
        filled = None
    return {
        "filled_states": filled,
        "ran": results,
        "skipped": skipped,                # browser-driven; not runnable here
        "not_reached": unreached,          # ran out of budget; next run picks them up
        "seconds": round(time.monotonic() - started, 1),
        "since_hours": since_hours,
    }


@app.get("/cron/purge")
def cron_purge(request: Request):
    """Delete expired tenders. Meant to be called once a day by Vercel Cron.

    `app/scheduler.py` holds the same job on a timer, but serverless has no
    always-on process to hold a timer in -- so on Vercel the trigger has to
    arrive as an HTTP request. Vercel Cron sends `Authorization: Bearer
    $CRON_SECRET` on every scheduled call; that shared secret is the only thing
    standing between this URL and anyone who can guess a path, so:

      * no secret configured -> refuse (503). An endpoint that deletes rows must
        never be reachable by default just because someone forgot a variable.
      * wrong secret -> 401, compared with hmac.compare_digest so a timing
        difference cannot be used to feel out the right value.

    The response says what it did, because a cron job whose only record is a
    202 is a cron job nobody notices has stopped working.
    """
    _require_cron_secret(request)

    if DEFAULT_RETENTION_DAYS is None:
        return {
            "deleted": 0,
            "detail": "RETENTION_DAYS is unset, so nothing is deleted",
            "snapshot": _write_snapshot(),
        }
    deleted = purge_expired(DEFAULT_RETENTION_DAYS, session_factory=SessionLocal)
    log.info("cron/purge deleted %d tender(s)", deleted)
    return {"deleted": deleted, "retention_days": DEFAULT_RETENTION_DAYS,
            "snapshot": _write_snapshot()}


def _write_snapshot() -> int | None:
    """Match candidates to R2 for new instances to start from (matching.
    save_snapshot), right after the purge so it holds no expired rows. Rows
    saved, or None if it failed or is off: instances then load from Neon."""
    if not matching_snapshots_on():
        return None
    try:
        with SessionLocal() as db:
            return save_snapshot(db)
    except Exception:
        log.exception("cron/purge: writing the match snapshot failed")
        return None
