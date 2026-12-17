"""Private tenders: companies post their own work for bids.

Three parts, in the order a company meets them:

1. Access. Nobody posts until the Tenderleo team has checked the company once.
   The company sends its papers (they are its own company_documents rows, files
   in R2) and a few details; the website checks what it can by itself and the
   request waits for a person. Only staff (app/admin.is_admin) can approve.
2. Posting. An approved company fills one form and sees a review page.
3. Checks. "Send for review" runs the automatic checks at once. When every one
   passes, the tender goes live with no person involved: a normal tenders row is
   written (source PRIVATE_SOURCE) and it shows in Live Tenders and in matches.
   When one fails it is held for the team, and the company is told why.

Until a tender is live it exists only in private_tenders, so a draft or a held
tender cannot reach any public page or API. The contact person, phone and site
address never leave private_tenders: the public tenders row and its raw_payload
(served as-is by GET /tenders/{id}) do not carry them.

Mounted in app/api.py. Tables: migration 0020.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from urllib.parse import parse_qs, quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from . import auth, mailer, r2, security
from .admin import admin_emails, is_admin
from .auth import current_user
from .db import get_db
from .districts import DISTRICTS
from .geo import tender_states
from .matching import STATES
from .models import (BuyerAccessRequest, Company, CompanyDocument, PrivateTender, Source,
                     Tender, User, ist, today_ist, utcnow)
from .web import MORE_WORKS, PRIVATE_SOURCE, WORKS, _profile_of, render

log = logging.getLogger(__name__)

_READY = False


def tables_ready(db: Session = Depends(get_db)) -> None:
    """Vercel does not run migrations. If this code is deployed before migration
    0020 has run on the database, every page here answers 503 "coming soon"
    instead of failing, and the rest of the site is untouched. Once both tables
    are seen the answer is remembered for the life of the process."""
    global _READY
    if _READY:
        return
    names = set(inspect(db.get_bind()).get_table_names())
    if {"buyer_access_requests", "private_tenders"} <= names:
        _READY = True
        return
    raise HTTPException(503, "Posting private tenders opens soon. Please check back in a little while.")


router = APIRouter(dependencies=[Depends(tables_ready)])

# ---- what a company sends to get access ---------------------------------------------

# kind -> what it is. doc_type is the company_documents type it is uploaded as.
PAPERS: dict[str, dict] = {
    "gst": {"label": "GST registration certificate", "doc_type": "gst", "required": True,
            "help": "Form GST REG-06 for the GSTIN above"},
    "pan": {"label": "Company PAN card", "doc_type": "pan", "required": True,
            "help": "PAN of the company, not of a person"},
    "registration": {"label": "Registration proof", "doc_type": "other", "required": True,
                     "help": "Certificate of incorporation, partnership deed, or shop and "
                             "establishment licence"},
    "authorisation": {"label": "Authorisation letter", "doc_type": "other", "required": True,
                      "help": "On company letterhead, signed by the owner or a director, "
                              "saying you may post tenders for the company"},
    "photo_id": {"label": "Your photo ID", "doc_type": "other", "required": True,
                 "help": "Aadhaar, PAN, passport or voter ID of the person posting. "
                         "Hide the first 8 digits of Aadhaar."},
    "address": {"label": "Office address proof", "doc_type": "other", "required": False,
                "help": "Electricity bill, rent agreement or property tax receipt, not older "
                        "than 3 months"},
    "udyam": {"label": "Udyam (MSE) certificate", "doc_type": "udyam", "required": False,
              "help": "Adds an MSE badge to your tenders"},
}
REQUIRED_PAPERS = tuple(k for k, p in PAPERS.items() if p["required"])

WORK_KINDS = tuple(en for _hi, en, _q, _d in WORKS) + tuple(en for _hi, en, _d in MORE_WORKS)
YEARLY = ("1 to 5", "6 to 20", "More than 20")
REAPPLY_AFTER = timedelta(days=30)
MONTHLY_LIMIT = 10          # live private tenders per company per calendar month
MIN_BID_DAYS = 7
# The 4-digit code emailed before a tender is sent: how long it works, how many
# wrong tries one code gets, and how many codes a person may ask for in an hour.
CODE_SECONDS = 600
CODE_TRIES = 5
CODES_PER_HOUR = 5
FORM_BYTES = 50_000

# The letter a company prints, signs and uploads as its authorisation.
LETTER = ("To Tenderleo,\n\nThis is to confirm that {name}, {role} of our company, may post "
          "tenders for us on Tenderleo.\n\nCompany: {company}\nGSTIN: {gstin}\n\n"
          "Signature and seal of the owner or a director\nName:\nDate:")

_GST_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_checksum_ok(gstin: str) -> bool:
    """The 15th character of a GSTIN is a check digit over the first 14."""
    if not re.fullmatch(r"[0-9A-Z]{15}", gstin or ""):
        return False
    total = 0
    for i, ch in enumerate(gstin[:14]):
        product = _GST_CHARS.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return _GST_CHARS[(36 - total % 36) % 36] == gstin[14]


def clean_phone(raw: str) -> str | None:
    """An Indian mobile number as 10 digits, or None."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]


class AccessIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gstin: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True,
                                            pattern=r"^\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")]
    contact_name: Name
    contact_role: Name
    phone: str
    work_kinds: list[str] = Field(min_length=1, max_length=20)
    yearly: Literal["1 to 5", "6 to 20", "More than 20"]
    papers: dict[str, int]
    agree: bool

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        p = clean_phone(v)
        if p is None:
            raise ValueError("phone")
        return p

    @field_validator("work_kinds")
    @classmethod
    def _kinds(cls, v: list[str]) -> list[str]:
        if any(k not in WORK_KINDS for k in v):
            raise ValueError("work")
        return list(dict.fromkeys(v))


_FIELD_PROBLEMS = {
    "gstin": "The GSTIN does not look right. It has 15 letters and numbers.",
    "contact_name": "Please write your name.",
    "contact_role": "Please write your role in the company.",
    "phone": "Please give a 10 digit mobile number.",
    "work_kinds": "Pick at least one kind of work from the list.",
    "yearly": "Pick about how many tenders you will post a year.",
    "papers": "Please upload your papers again.",
    "agree": "Please tick the box to confirm the papers are true.",
}


# ---- shared helpers -------------------------------------------------------------

def access_of(db: Session, company: Company | None) -> BuyerAccessRequest | None:
    if company is None:
        return None
    return db.execute(select(BuyerAccessRequest)
                      .where(BuyerAccessRequest.company_id == company.id)).scalar_one_or_none()


def is_verified(db: Session, company: Company | None) -> bool:
    req = access_of(db, company)
    return bool(req and req.status == "approved")


def _login(path: str) -> RedirectResponse:
    return RedirectResponse("/login?" + urlencode({"next": path}), status_code=303)


def _who(db: Session, user: User | None, path: str):
    """(company, None) for a signed-in user with a profile, else (None, redirect)."""
    if user is None:
        return None, _login(path)
    company = _profile_of(db, user)
    if company is None:
        return None, RedirectResponse("/profile", status_code=303)
    return company, None


def _mail(to: str | None, subject: str, body: str) -> None:
    """Best effort: a mail server being down must not undo a decision."""
    if not to:
        return
    try:
        mailer.send(to, subject, body)
    except Exception:       # noqa: BLE001 -- smtplib raises many kinds
        log.exception("could not send %r", subject)


def _base() -> str:
    return mailer.public_base_url().rstrip("/")


def _can_reapply(req: BuyerAccessRequest) -> bool:
    if req.status == "changes":
        return True
    if req.status in ("rejected", "revoked"):
        return bool(req.decided_at) and utcnow() - req.decided_at >= REAPPLY_AFTER
    return False


# ---- 1. access -------------------------------------------------------------------

@router.get("/private/post")
def entry(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """Where the More menu's "Post a private tender" goes."""
    company, away = _who(db, user, "/private/post")
    if away:
        return away
    return RedirectResponse("/private/new" if is_verified(db, company) else "/private/access",
                            status_code=303)


def _paper_rows(db: Session, company: Company, req: BuyerAccessRequest | None) -> list[dict]:
    """One row per paper, with the file already chosen for it when there is one:
    the one sent with the last request, else (for GST, PAN and Udyam) the newest
    such document the company already has on its documents page."""
    sent = dict(req.papers or {}) if req else {}
    docs = {d.id: d for d in db.execute(
        select(CompanyDocument).where(CompanyDocument.company_id == company.id)
        .order_by(CompanyDocument.created_at.desc(), CompanyDocument.id.desc())).scalars()}
    rows = []
    for kind, spec in PAPERS.items():
        doc = docs.get(sent.get(kind)) if sent.get(kind) else None
        if doc is None and spec["doc_type"] != "other":
            doc = next((d for d in docs.values() if d.doc_type == spec["doc_type"]), None)
        rows.append({"kind": kind, **spec, "doc": doc})
    return rows


@router.get("/private/access", response_class=HTMLResponse)
def access_page(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, "/private/access")
    if away:
        return away
    req = access_of(db, company)
    if req and req.status == "approved":
        return RedirectResponse("/private/new", status_code=303)
    show_form = req is None or _can_reapply(req)
    reapply_on = (ist(req.decided_at + REAPPLY_AFTER).date()
                  if req and req.status in ("rejected", "revoked") and req.decided_at else None)
    return render(
        "private_access.html", title="Post a private tender", company=company, req=req,
        show_form=show_form, enabled=r2.configured(), works=WORK_KINDS, yearly=YEARLY,
        papers=_paper_rows(db, company, req), required=len(REQUIRED_PAPERS),
        reapply_on=reapply_on, user=user)


@router.get("/private/letter.txt")
def letter(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    """The authorisation letter to print on letterhead, filled in where we can."""
    company = _profile_of(db, user)
    req = access_of(db, company)
    text = LETTER.format(name=req.contact_name if req else "________",
                         role=req.contact_role if req else "________",
                         company=company.name if company else "________",
                         gstin=req.gstin if req else "________")
    return Response(text, media_type="text/plain; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename=tenderleo-authorisation-letter.txt",
        "X-Content-Type-Options": "nosniff"})


def _access_checks(db: Session, company: Company, user: User, body: AccessIn,
                   docs: dict[str, CompanyDocument]) -> list[dict]:
    """What the website can check by itself, for the team to see. None of these
    blocks a request: a person decides. ok is True, False, or None (could not tell)."""
    checks = []
    ok = gstin_checksum_ok(body.gstin)
    checks.append({"label": "GSTIN check digit is right", "ok": ok,
                   "detail": body.gstin if ok else "The last character does not fit the rest. "
                                                    "It may be typed wrong."})
    pan = (docs["pan"].fields or {}).get("pan")
    checks.append({"label": "PAN inside the GSTIN matches the PAN card",
                   "ok": None if not pan else pan == body.gstin[2:12],
                   "detail": f"Card: {pan}, GSTIN: {body.gstin[2:12]}" if pan
                   else "Could not read the PAN card. Check it by eye."})
    read = (docs["gst"].fields or {}).get("gstin")
    checks.append({"label": "GSTIN on the GST paper matches",
                   "ok": None if not read else read == body.gstin,
                   "detail": f"Paper: {read}" if read
                   else "Could not read the GST paper. Check it by eye."})
    checks.append({"label": "Account email is verified", "ok": bool(user.email_verified),
                   "detail": user.email})
    turned_down = db.execute(
        select(func.count()).select_from(BuyerAccessRequest)
        .where(BuyerAccessRequest.gstin == body.gstin,
               BuyerAccessRequest.company_id != company.id,
               BuyerAccessRequest.status.in_(("rejected", "revoked")))).scalar_one()
    checks.append({"label": "GSTIN not used by a company we turned down",
                   "ok": turned_down == 0,
                   "detail": "No match" if not turned_down
                   else f"Used by {turned_down} turned-down request(s)"})
    used = db.execute(
        select(func.count()).select_from(BuyerAccessRequest)
        .where(BuyerAccessRequest.phone == body.phone,
               BuyerAccessRequest.company_id != company.id)).scalar_one()
    checks.append({"label": "Mobile number not used by another company", "ok": used == 0,
                   "detail": "No match" if not used else f"Also on {used} other request(s)"})
    return checks


def _send_access(db: Session, user: User | None, raw: bytes) -> dict:
    if user is None:
        raise HTTPException(401, "sign in required")
    company = _profile_of(db, user)
    if company is None:
        raise HTTPException(409, "create your profile first")
    security.enforce(db, f"pvtaccess:{user.id}", 10, 3600,
                     "Too many tries. Please try again in an hour.")
    try:
        body = AccessIn.model_validate(json.loads(raw or b"{}"))
    except ValidationError as exc:
        field = str(exc.errors()[0]["loc"][0]) if exc.errors()[0]["loc"] else ""
        raise HTTPException(422, _FIELD_PROBLEMS.get(
            field, "Some of those details look wrong. Please check them.")) from None
    except (ValueError, TypeError):
        raise HTTPException(422, "Some of those details look wrong. Please check them.") from None
    if not body.agree:
        raise HTTPException(422, _FIELD_PROBLEMS["agree"])
    unknown = set(body.papers) - set(PAPERS)
    if unknown:
        raise HTTPException(422, "Please upload your papers again.")
    missing = [PAPERS[k]["label"] for k in REQUIRED_PAPERS if k not in body.papers]
    if missing:
        raise HTTPException(422, "Please upload: " + ", ".join(missing) + ".")
    found = {d.id: d for d in db.execute(
        select(CompanyDocument).where(CompanyDocument.company_id == company.id,
                                      CompanyDocument.id.in_(list(body.papers.values())))
    ).scalars()}
    docs = {}
    for kind, doc_id in body.papers.items():
        doc = found.get(doc_id)
        if doc is None:
            raise HTTPException(422, f"Please upload the {PAPERS[kind]['label']} again.")
        if doc.doc_type != PAPERS[kind]["doc_type"]:
            raise HTTPException(422, f"The file for {PAPERS[kind]['label']} is filed as "
                                     "another kind of paper. Please upload it again.")
        docs[kind] = doc

    req = access_of(db, company)
    if req is not None and not _can_reapply(req):
        raise HTTPException(409, "Your request is already with our team." if req.status in
                            ("pending", "approved") else
                            "You can send a new request 30 days after our answer.")
    if req is None:
        req = BuyerAccessRequest(company_id=company.id)
        db.add(req)
    req.user_id = user.id
    req.status, req.gstin = "pending", body.gstin
    req.contact_name, req.contact_role, req.phone = body.contact_name, body.contact_role, body.phone
    req.work_kinds, req.yearly = body.work_kinds, body.yearly
    req.papers = {k: d.id for k, d in docs.items()}
    req.checks = _access_checks(db, company, user, body, docs)
    req.reason = None
    req.updated_at = utcnow()
    db.commit()
    for staff in sorted(admin_emails()):
        _mail(staff, f"New request to post private tenders: {company.name}",
              f"{company.name} (GSTIN {body.gstin}) asked to post private tenders.\n\n"
              f"Check the papers: {_base()}/admin/private?id={req.id}")
    return {"ok": True, "next": "/private/access"}


@router.post("/private/access")
async def send_access(request: Request, db: Session = Depends(get_db),
                      user: User | None = Depends(current_user)):
    if not r2.configured():
        raise HTTPException(503, "Paper upload is coming soon.")
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return JSONResponse(await run_in_threadpool(_send_access, db, user, raw))


# ---- 2. posting ------------------------------------------------------------------

# name -> (kind, required, limit). kind: text|long|date|money|int|qty|email|phone|choice
FORM: dict[str, tuple[str, bool, tuple]] = {
    "title": ("text", True, (20, 150)),
    "work": ("choice", True, ()),
    "scope": ("long", True, (40, 4000)),
    "quantity": ("qty", False, ()),
    "unit": ("text", False, (1, 30)),
    "state": ("choice", True, ()),
    "district": ("choice", False, ()),
    "site_address": ("text", False, (1, 300)),
    "deadline": ("date", True, ()),
    "questions_until": ("date", False, ()),
    "start_date": ("date", False, ()),
    "duration_months": ("int", False, (1, 120)),
    "budget_min": ("money", False, ()),
    "budget_max": ("money", False, ()),
    "emd": ("money", False, ()),
    "payment_terms": ("text", False, (1, 300)),
    "min_turnover": ("money", False, ()),
    "min_years": ("int", False, (0, 100)),
    "similar_work": ("money", False, ()),
    "must_have": ("text", False, (1, 500)),
    "preferred": ("text", False, (1, 300)),
    "contact_name": ("text", True, (2, 80)),
    "contact_email": ("email", True, ()),
    "contact_phone": ("phone", False, ()),
}
MAX_MONEY = Decimal("100000000000")         # 10,000 crore
UNITS = ("Persons", "Numbers", "Kg", "Tonnes", "Litres", "Metres", "Sq ft", "Sq m",
         "Cubic m", "Months", "Lot")


def _parse(values: dict[str, str], today: date) -> tuple[dict, dict[str, str]]:
    """Typed values for PrivateTender, and {field: problem} in plain words."""
    out, err = {}, {}
    for name, (kind, required, limit) in FORM.items():
        v = (values.get(name) or "").strip()
        if not v:
            if required:
                err[name] = "Please fill this in."
            out[name] = None
            continue
        try:
            if kind in ("text", "long"):
                lo, hi = limit
                if not lo <= len(v) <= hi:
                    raise ValueError(f"Write between {lo} and {hi} characters." if lo > 1
                                     else f"Keep it under {hi} characters.")
                out[name] = v
            elif kind == "choice":
                ok = {"work": WORK_KINDS, "state": STATES}.get(name)
                if name == "district":
                    ok = DISTRICTS.get(values.get("state", "").strip(), ())
                if v not in ok:
                    raise ValueError("Pick one from the list.")
                out[name] = v
            elif kind == "date":
                d = date.fromisoformat(v)
                out[name] = d
            elif kind in ("money", "qty"):
                n = Decimal(v.replace(",", ""))
                if not n.is_finite() or n < 0 or n > MAX_MONEY:
                    raise ValueError("Write a number, 0 or more.")
                out[name] = n
            elif kind == "int":
                n, (lo, hi) = int(v), limit
                if not lo <= n <= hi:
                    raise ValueError(f"Write a number from {lo} to {hi}.")
                out[name] = n
            elif kind == "email":
                if len(v) > 120 or not re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}", v):
                    raise ValueError("Write an email address like name@company.com.")
                out[name] = v
            elif kind == "phone":
                p = clean_phone(v)
                if p is None:
                    raise ValueError("Write a 10 digit mobile number.")
                out[name] = p
        except (ValueError, InvalidOperation) as exc:
            msg = str(exc)
            err[name] = msg if msg and msg[0].isupper() else (
                "Pick a date." if kind == "date" else "Write a number.")
            out[name] = None
    d = out.get("deadline")
    if d and "deadline" not in err and not today < d <= today + timedelta(days=365):
        err["deadline"] = "Pick a date after today and within a year."
    lo, hi = out.get("budget_min"), out.get("budget_max")
    if lo is not None and hi is not None and lo > hi:
        err["budget_max"] = "The top of the budget is lower than the bottom."
    return out, err


def _owned(db: Session, company: Company, pid: int) -> PrivateTender:
    p = db.get(PrivateTender, pid)
    if p is None or p.company_id != company.id:
        raise HTTPException(404, "not found")
    return p


def _form_values(p: PrivateTender | None, req: BuyerAccessRequest | None, user: User) -> dict:
    if p is None:
        return {"contact_name": req.contact_name if req else "", "contact_email": user.email,
                "unit": "Numbers"}
    out = {}
    for name in FORM:
        v = getattr(p, name)
        if isinstance(v, Decimal):
            v = format(v.normalize(), "f")
        out[name] = "" if v is None else str(v)
    return out


def _form_page(db, company, user, values, errors=None, pid=None, status_code=200):
    html = render("private_form.html", title="Post a private tender", company=company,
                  values=values, errors=errors or {}, pid=pid, works=WORK_KINDS,
                  states=STATES, units=UNITS, today=today_ist(),
                  districts={st: sorted(ds) for st, ds in DISTRICTS.items()})
    return HTMLResponse(html, status_code=status_code)


@router.get("/private/new", response_class=HTMLResponse)
def new_form(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, "/private/new")
    if away:
        return away
    req = access_of(db, company)
    if not (req and req.status == "approved"):
        return RedirectResponse("/private/access", status_code=303)
    return _form_page(db, company, user, _form_values(None, req, user))


@router.get("/private/{pid}/edit", response_class=HTMLResponse)
def edit_form(pid: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, f"/private/{pid}/edit")
    if away:
        return away
    p = _owned(db, company, pid)
    if not is_verified(db, company):
        return RedirectResponse("/private/access", status_code=303)
    if p.status not in ("draft", "held"):
        raise HTTPException(409, "This tender can no longer be changed.")
    return _form_page(db, company, user, _form_values(p, None, user), pid=p.id)


def _save(db: Session, user: User | None, raw: bytes):
    company, away = _who(db, user, "/private/new")
    if away:
        return away
    if not is_verified(db, company):
        return RedirectResponse("/private/access", status_code=303)
    security.enforce(db, f"pvtsave:{user.id}", 60, 3600,
                     "Too many saves. Please try again in an hour.")
    values = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"),
                                           keep_blank_values=True).items()}
    pid = values.get("id", "").strip()
    p = None
    if pid:
        if not pid.isdigit():
            raise HTTPException(404, "not found")
        p = _owned(db, company, int(pid))
        if p.status not in ("draft", "held"):
            raise HTTPException(409, "This tender can no longer be changed.")
    data, errors = _parse(values, today_ist())
    if errors:
        return _form_page(db, company, user, values, errors, pid=p.id if p else None,
                          status_code=422)
    if p is None:
        p = PrivateTender(company_id=company.id)
        db.add(p)
    for name, v in data.items():
        setattr(p, name, v)
    p.status, p.hold_reason, p.checks = "draft", None, []
    p.updated_at = utcnow()
    db.commit()
    return RedirectResponse(f"/private/{p.id}/review", status_code=303)


@router.post("/private/save")
async def save(request: Request, db: Session = Depends(get_db),
               user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_save, db, user, raw)


def _money(n) -> str:
    """Indian style: ₹18,00,000, or ₹1.2 crore for big figures."""
    if n is None:
        return ""
    n = Decimal(n)
    if n >= 10_000_000:
        return f"₹{(n / 10_000_000).quantize(Decimal('0.01')).normalize():f} crore"
    whole = str(int(n))
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1] if head else ""
        whole = head + "," + tail
    return "₹" + whole


def _summary(p: PrivateTender) -> list[dict]:
    """The review page: everything the company typed, grouped like the form."""
    d = lambda x: f"{x.day} {x:%b %Y}" if x else ""
    qty = f"{format(p.quantity.normalize(), 'f')} {p.unit or ''}".strip() if p.quantity else ""
    budget = (f"{_money(p.budget_min)} to {_money(p.budget_max)}" if p.budget_min is not None
              and p.budget_max is not None else _money(p.budget_max or p.budget_min))
    rows = lambda *pairs: [{"k": k, "v": v} for k, v in pairs if v not in (None, "")]
    return [
        {"t": "1. What you need", "rows": rows(
            ("Title", p.title), ("Kind of work", p.work), ("Scope", p.scope),
            ("Quantity", qty),
            ("Place", ", ".join(x for x in (p.district, p.state) if x)),
            ("Site address", (p.site_address or "") and p.site_address + " (kept private)"))},
        {"t": "2. Dates and money", "rows": rows(
            ("Last date to bid", d(p.deadline)), ("Questions until", d(p.questions_until)),
            ("Work starts", d(p.start_date)),
            ("Contract period", f"{p.duration_months} months" if p.duration_months else ""),
            ("Budget", budget), ("EMD", _money(p.emd)), ("Payment terms", p.payment_terms))},
        {"t": "3. Who can bid", "rows": rows(
            ("Annual turnover", p.min_turnover is not None and f"At least {_money(p.min_turnover)}"),
            ("Years in business", p.min_years is not None and f"{p.min_years} or more"),
            ("Similar work", p.similar_work is not None
             and f"One contract of {_money(p.similar_work)} or more"),
            ("Must have", p.must_have), ("Preferred", p.preferred))},
        {"t": "4. Contact", "rows": rows(
            ("Contact person", p.contact_name),
            ("Email for bids", p.contact_email + " (shown to signed-in companies)"),
            ("Phone", (p.contact_phone or "") and p.contact_phone + " (kept private)"))},
    ]


@router.get("/private/{pid}/review", response_class=HTMLResponse)
def review(pid: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, f"/private/{pid}/review")
    if away:
        return away
    p = _owned(db, company, pid)
    return render("private_review.html", title="Check and send", p=p, groups=_summary(p),
                  company=company, error="")


# ---- 3. the automatic checks -------------------------------------------------------

_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{2}[\s-]?\d{2}[\s-]?\d{5}(?!\d)|"
                    r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
_LINK = re.compile(r"https?://|www\.", re.I)
# Asking bidders to pay just to see or apply is the usual shape of a scam.
_SCAM = re.compile(r"\b(registration fee|processing fee|application fee|pay to apply|"
                   r"advance fee|guaranteed (?:profit|returns?)|whats ?app me)\b", re.I)


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _month_start_utc(today: date) -> datetime:
    start = datetime(today.year, today.month, 1) - timedelta(hours=5, minutes=30)
    return start


def run_checks(db: Session, company: Company, p: PrivateTender, today: date) -> list[dict]:
    """Every check, in the order the result page lists them. ok is True/False."""
    checks = []

    def add(key, label, ok, detail):
        checks.append({"key": key, "label": label, "ok": bool(ok), "detail": detail})

    add("verified", "Posted by a verified buyer", is_verified(db, company),
        company.name if is_verified(db, company) else "Your company's access is not approved.")

    missing = [n for n, (_k, req, _l) in FORM.items() if req and getattr(p, n) in (None, "")]
    add("details", "All needed details are filled", not missing,
        "Title, scope, place, last date and contact" if not missing
        else "Missing: " + ", ".join(missing))

    problems = []
    if p.deadline < today + timedelta(days=MIN_BID_DAYS):
        days = (p.deadline - today).days
        problems.append(f"Give bidders at least {MIN_BID_DAYS} days. The last date is in "
                        f"{days} day{'' if days == 1 else 's'}.")
    if p.deadline > today + timedelta(days=365):
        problems.append("The last date is more than a year away.")
    if p.questions_until and p.questions_until > p.deadline:
        problems.append("Questions close after the last date to bid.")
    if p.start_date and p.start_date < p.deadline:
        problems.append("The work starts before the last date to bid.")
    add("dates", "Dates make sense", not problems,
        " ".join(problems) or f"At least {MIN_BID_DAYS} days to bid")

    text = " ".join(x for x in (p.title, p.scope, p.payment_terms, p.must_have, p.preferred,
                                p.unit) if x)
    found = [w for w, rx in (("phone number", _PHONE), ("email address", _EMAIL),
                             ("web link", _LINK)) if rx.search(text)]
    add("contact", "No phone numbers, emails or links in the text", not found,
        "Your contact stays private; bidders reach you through Tenderleo" if not found
        else f"We found a {' and a '.join(found)} in the text. Contact details must stay "
             "in the contact section, so bidders reach you through Tenderleo.")

    me = _norm_title(p.title)
    twin = any(_norm_title(t) == me for t in db.execute(
        select(PrivateTender.title).where(PrivateTender.company_id == company.id,
                                          PrivateTender.id != p.id,
                                          PrivateTender.status.in_(("live", "held")))).scalars())
    add("copy", "Not a copy of another tender", not twin,
        "Compared with your other tenders" if not twin
        else "You already have a live or waiting tender with this title.")

    money = []
    if p.emd is not None and p.budget_max:
        if p.emd > p.budget_max * Decimal("0.1"):
            money.append("The EMD is more than 10% of the top of your budget.")
    elif p.emd is not None and p.emd > Decimal("10000000"):
        money.append("The EMD is more than ₹1 crore.")
    if _SCAM.search(text):
        money.append("The text asks bidders to pay a fee to apply.")
    add("money", "Words and money look normal", not money,
        " ".join(money) or "Budget and EMD fit; no fee asked from bidders")

    n = db.execute(select(func.count()).select_from(PrivateTender).where(
        PrivateTender.company_id == company.id, PrivateTender.id != p.id,
        PrivateTender.live_at >= _month_start_utc(today))).scalar_one()
    add("limit", f"Within {MONTHLY_LIMIT} tenders this month", n < MONTHLY_LIMIT,
        f"{n} this month" if n < MONTHLY_LIMIT
        else f"You have posted {n} this month, the most we allow in a month.")
    return checks


def _source(db: Session) -> Source:
    src = db.execute(select(Source).where(Source.name == PRIVATE_SOURCE)).scalar_one_or_none()
    if src is None:
        src = Source(name=PRIVATE_SOURCE, base_url=_base() or "https://www.tenderleo.com",
                     license="Posted on Tenderleo by the buyer")
        db.add(src)
        db.flush()
    return src


def go_live(db: Session, p: PrivateTender, company: Company, today: date) -> Tender:
    """Writes the public tenders row. Only the notice: no contact, no site address."""
    src = _source(db)
    office = ", ".join(x for x in (p.district, p.state) if x)
    raw = {"private": True, "office": office, "published": today.isoformat(),
           "scope": p.scope, "work": p.work}
    if p.quantity is not None:
        raw["quantity"] = f"{format(p.quantity.normalize(), 'f')} {p.unit or ''}".strip()
    if p.emd is not None:
        raw["emd_amount"] = int(p.emd) if p.emd == int(p.emd) else float(p.emd)
    if p.duration_months:
        raw["contract_period"] = f"{p.duration_months} months"
    if p.min_turnover is not None:
        raw["min_turnover"] = float(p.min_turnover)
    if p.min_years is not None:
        raw["min_experience_years"] = p.min_years
    for key in ("payment_terms", "must_have", "preferred"):
        if getattr(p, key):
            raw[key] = getattr(p, key)
    for key in ("questions_until", "start_date"):
        if getattr(p, key):
            raw[key] = getattr(p, key).isoformat()
    if p.similar_work is not None:
        raw["similar_work"] = float(p.similar_work)
    if p.budget_min is not None and p.budget_max is not None:
        raw["budget_range"] = f"{_money(p.budget_min)} to {_money(p.budget_max)}"
    t = Tender(source_id=src.id, external_ref=f"PVT-{p.id}", title=p.title,
               organization=company.name, category=p.work,
               estimated_value=p.budget_max if p.budget_max is not None else p.budget_min,
               published_date=today, deadline=p.deadline, status="open",
               source_url=_base() or "https://www.tenderleo.com", raw_payload=raw,
               states=tender_states(PRIVATE_SOURCE, p.title, company.name, None, office, None))
    db.add(t)
    db.flush()
    t.source_url = f"{_base()}/t/{t.id}"
    p.tender_id, p.status, p.live_at, p.hold_reason = t.id, "live", utcnow(), None
    p.updated_at = utcnow()
    return t


def _submit(db: Session, user: User | None, pid: int, raw: bytes):
    company, away = _who(db, user, f"/private/{pid}/review")
    if away:
        return away
    p = _owned(db, company, pid)
    if not is_verified(db, company):
        return RedirectResponse("/private/access", status_code=303)
    if p.status not in ("draft", "held"):
        raise HTTPException(409, "This tender was already sent.")
    form = {k: v[0].strip() for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
    if form.get("agree") != "yes":
        return HTMLResponse(render(
            "private_review.html", title="Check and send", p=p, groups=_summary(p),
            company=company, error="Please tick the box to confirm."), status_code=422)
    token = form.get("token", "")
    if not token:
        return _send_code(db, user, p)
    problem = _check_code(db, user, p, token, form.get("code", ""))
    if problem:
        return _code_page(user, p, token, problem, 422)
    security.enforce(db, f"pvtsubmit:{user.id}", 30, 3600,
                     "Too many tries. Please try again in an hour.")
    today = today_ist()
    p.checks = run_checks(db, company, p, today)
    p.submitted_at = utcnow()
    failed = [c for c in p.checks if not c["ok"]]
    if failed:
        p.status = "held"
        p.hold_reason = " ".join(c["detail"] for c in failed)
        p.updated_at = utcnow()
        db.commit()
        for staff in sorted(admin_emails()):
            _mail(staff, f"Private tender held for a person: {p.title[:60]}",
                  f"{company.name}: {p.hold_reason}\n\n{_base()}/admin/private?tab=held")
    else:
        go_live(db, p, company, today)
        db.commit()
    return RedirectResponse(f"/private/{p.id}", status_code=303)


def _code_digest(pid: int, uid: int, code: str) -> str:
    return hmac.new(auth.SECRET, f"pvtcode:{pid}:{uid}:{code}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def _masked(email: str) -> str:
    """a***@example.com: enough to recognise, not enough to copy."""
    name, _, domain = (email or "").partition("@")
    return f"{name[:1]}***@{domain}" if domain else "your email"


def _code_page(user: User, p: PrivateTender, token: str, error: str = "", status: int = 200):
    return HTMLResponse(render(
        "private_verify.html", title="Enter your code", p=p, token=token, error=error,
        email=_masked(user.email), minutes=max(1, CODE_SECONDS // 60)), status_code=status)


def _send_code(db: Session, user: User, p: PrivateTender):
    """Emails a fresh 4-digit code and shows the form for it. Nothing is stored:
    the form carries a signed token holding the tender, the person and a keyed
    hash of the code, so the code itself is never in the page or the database."""
    security.enforce(db, f"pvtcode:{user.id}", CODES_PER_HOUR, 3600,
                     "Too many codes asked for. Please try again in an hour.")
    code = f"{secrets.randbelow(10000):04d}"
    try:
        mailer.send(user.email, "Your Tenderleo code to send a private tender",
                    f"Your Tenderleo code is {code}.\n\nType it on the page to send "
                    f"\"{p.title[:80]}\" for review. It works for "
                    f"{max(1, CODE_SECONDS // 60)} minutes.\n\nIf you did not try to post "
                    "a tender, someone may be using your account: change your password.")
    except Exception:       # noqa: BLE001 -- smtplib raises many kinds
        log.exception("could not email the tender code")
        raise HTTPException(502, "We could not send the code. Please try again in a few "
                                 "minutes.") from None
    token = auth.sign("pvtcode", f"{p.id}-{user.id}-{_code_digest(p.id, user.id, code)}",
                      CODE_SECONDS)
    return _code_page(user, p, token)


def _check_code(db: Session, user: User, p: PrivateTender, token: str, code: str) -> str:
    """"" when the code is right, else what to tell the person."""
    security.enforce(db, f"pvttry:{user.id}:{p.id}", CODE_TRIES, 600,
                     "Too many wrong codes. Please ask for a new code in 10 minutes.")
    subject = auth.unsign("pvtcode", token)
    if subject is None:
        try:
            expired = int(token.rsplit(".", 3)[2]) < datetime.now().timestamp()
        except (ValueError, IndexError):
            expired = False
        return ("That code has expired. Ask for a new code." if expired
                else "That code is not right. Please check the email and try again.")
    if not re.fullmatch(r"\d{4}", code or ""):
        return "That code is not right. Type the 4 digits from the email."
    want = f"{p.id}-{user.id}-{_code_digest(p.id, user.id, code)}"
    if not hmac.compare_digest(subject, want):
        return "That code is not right. Please check the email and try again."
    return ""


@router.post("/private/{pid}/submit")
async def submit(pid: int, request: Request, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_submit, db, user, pid, raw)


@router.get("/private/{pid}", response_class=HTMLResponse)
def result(pid: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, f"/private/{pid}")
    if away:
        return away
    p = _owned(db, company, pid)
    if p.status == "draft":
        return RedirectResponse(f"/private/{p.id}/review", status_code=303)
    passed = sum(1 for c in p.checks or [] if c.get("ok"))
    return render("private_result.html", title="Your private tender", p=p, company=company,
                  passed=passed, total=len(p.checks or []))


STATUS_LABELS = {"draft": "Draft", "held": "Waiting for our team", "live": "Live",
                 "rejected": "Not published", "removed": "Taken down"}


@router.get("/private", response_class=HTMLResponse)
def mine(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, "/private")
    if away:
        return away
    rows = db.execute(select(PrivateTender).where(PrivateTender.company_id == company.id)
                      .order_by(PrivateTender.created_at.desc(), PrivateTender.id.desc())
                      ).scalars().all()
    return render("private_list.html", title="Your private tenders", rows=rows,
                  labels=STATUS_LABELS, verified=is_verified(db, company), company=company)


# ---- the Tenderleo team --------------------------------------------------------------

def _staff(user: User | None) -> User:
    if not is_admin(user):
        raise HTTPException(404, "Not Found")
    return user


TABS = (("waiting", "Waiting"), ("changes", "Asked for a change"), ("verified", "Verified buyers"),
        ("held", "Tenders held"), ("live", "Live private tenders"))
_TAB_STATUS = {"waiting": "pending", "changes": "changes", "verified": "approved"}


@router.get("/admin/private", response_class=HTMLResponse)
def team_page(tab: str = "waiting", id: int | None = None, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    _staff(user)
    tab = tab if tab in dict(TABS) else "waiting"
    counts = dict(db.execute(select(BuyerAccessRequest.status, func.count())
                             .group_by(BuyerAccessRequest.status)).all())
    tcounts = dict(db.execute(select(PrivateTender.status, func.count())
                              .where(PrivateTender.status.in_(("held", "live")))
                              .group_by(PrivateTender.status)).all())
    badge = {"waiting": counts.get("pending", 0), "changes": counts.get("changes", 0),
             "verified": counts.get("approved", 0), "held": tcounts.get("held", 0),
             "live": tcounts.get("live", 0)}
    reqs, tenders, chosen, docs = [], [], None, []
    if tab in _TAB_STATUS:
        reqs = db.execute(
            select(BuyerAccessRequest, Company.name)
            .join(Company, Company.id == BuyerAccessRequest.company_id)
            .where(BuyerAccessRequest.status == _TAB_STATUS[tab])
            .order_by(BuyerAccessRequest.updated_at)).all()
    else:
        tenders = db.execute(
            select(PrivateTender, Company.name)
            .join(Company, Company.id == PrivateTender.company_id)
            .where(PrivateTender.status == tab)
            .order_by(PrivateTender.updated_at.desc()).limit(200)).all()
    if id is not None:
        chosen = db.get(BuyerAccessRequest, id)
    elif reqs:
        chosen = reqs[0][0]
    company = owner = None
    if chosen is not None:
        company = db.get(Company, chosen.company_id)
        owner = db.get(User, chosen.user_id)
        ids = [v for v in (chosen.papers or {}).values()]
        have = {d.id: d for d in db.execute(select(CompanyDocument).where(
            CompanyDocument.id.in_(ids), CompanyDocument.company_id == chosen.company_id)
        ).scalars()} if ids else {}
        docs = [{"kind": k, "label": PAPERS[k]["label"], "doc": have.get(v)}
                for k, v in (chosen.papers or {}).items() if k in PAPERS]
    now = utcnow()
    return render("admin_private.html", title="Private tenders: team", tabs=TABS, tab=tab,
                  badge=badge, reqs=reqs, tenders=tenders, chosen=chosen, company=company,
                  owner=owner, docs=docs, now=now, staff=user, ist=ist)


@router.get("/admin/private/paper/{rid}/{kind}")
def team_paper(rid: int, kind: str, db: Session = Depends(get_db),
               user: User | None = Depends(current_user)):
    _staff(user)
    req = db.get(BuyerAccessRequest, rid)
    doc_id = (req.papers or {}).get(kind) if req and kind in PAPERS else None
    doc = db.get(CompanyDocument, doc_id) if doc_id else None
    if doc is None or doc.company_id != req.company_id:
        raise HTTPException(404, "Not Found")
    try:
        data = r2.get(doc.storage_key)
    except r2.R2Error:
        raise HTTPException(502, "We could not fetch the file. Please try again.") from None
    return Response(data, media_type=doc.content_type, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(doc.filename, safe=""),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


async def _form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return {k: v[0].strip() for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}


# action -> (statuses it may come from, new status, reason needed)
DECISIONS = {"approve": (("pending", "changes"), "approved", False),
             "change": (("pending",), "changes", True),
             "reject": (("pending", "changes"), "rejected", True),
             "revoke": (("approved",), "revoked", True)}
_DECISION_MAIL = {
    "approved": ("You can now post private tenders on Tenderleo",
                 "Good news: your company is approved as a verified buyer. You can post "
                 "private tenders any time: {base}/private/post"),
    "changes": ("Please send one paper again", "Our team needs a change before approving "
                "your request:\n\n{reason}\n\nFix it here: {base}/private/access"),
    "rejected": ("Your request to post private tenders", "We could not verify your company."
                 "\n\nReason: {reason}\n\nYou can apply again after 30 days."),
    "revoked": ("Your access to post private tenders was taken back",
                "Reason: {reason}\n\nWrite to us if you think this is a mistake."),
}


def _decide(db: Session, user: User | None, rid: int, form: dict):
    staff = _staff(user)
    req = db.get(BuyerAccessRequest, rid)
    if req is None:
        raise HTTPException(404, "Not Found")
    action = form.get("action", "")
    if action not in DECISIONS:
        raise HTTPException(422, "Pick approve, ask for a change, reject or take back.")
    allowed, new, needs_reason = DECISIONS[action]
    reason = form.get("reason", "")[:500]
    if needs_reason and len(reason) < 3:
        raise HTTPException(422, "Write a reason the company will read.")
    if req.status not in allowed:
        raise HTTPException(409, "This request has already been answered.")
    req.status, req.reason = new, (reason or None)
    if form.get("note"):
        req.team_note = form["note"][:1000]
    req.decided_by, req.decided_at = staff.email, utcnow()
    req.updated_at = utcnow()
    db.commit()
    owner = db.get(User, req.user_id)
    subject, body = _DECISION_MAIL[new]
    _mail(owner.email if owner else None, subject, body.format(reason=reason, base=_base()))
    return RedirectResponse(f"/admin/private?id={req.id}", status_code=303)


@router.post("/admin/private/{rid}")
async def decide(rid: int, request: Request, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    _staff(user)
    return await run_in_threadpool(_decide, db, user, rid, await _form(request))


def _decide_tender(db: Session, user: User | None, pid: int, form: dict):
    staff = _staff(user)
    p = db.get(PrivateTender, pid)
    if p is None:
        raise HTTPException(404, "Not Found")
    action, reason = form.get("action", ""), form.get("reason", "")[:500]
    if action not in ("publish", "reject", "remove"):
        raise HTTPException(422, "Pick publish, reject or take down.")
    if action != "publish" and len(reason) < 3:
        raise HTTPException(422, "Write a reason the company will read.")
    need = "live" if action == "remove" else "held"
    if p.status != need:
        raise HTTPException(409, "This tender has already been answered.")
    company = db.get(Company, p.company_id)
    owner = db.get(User, company.user_id) if company and company.user_id else None
    if action == "publish":
        go_live(db, p, company, today_ist())
        subject = "Your private tender is live"
    elif action == "reject":
        p.status, p.hold_reason = "rejected", reason
        subject = "Your private tender was not published"
    else:
        p.status, p.hold_reason = "removed", reason
        t = db.get(Tender, p.tender_id) if p.tender_id else None
        if t is not None:
            t.status, t.last_updated_at = "cancelled", utcnow()
        subject = "Your private tender was taken down"
    p.decided_by, p.updated_at = staff.email, utcnow()
    db.commit()
    _mail(owner.email if owner else None, subject,
          f"{p.title}\n\n{('Reason: ' + reason) if reason else ''}\n\n{_base()}/private/{p.id}")
    return RedirectResponse(f"/admin/private?tab={'live' if action != 'reject' else 'held'}",
                            status_code=303)


@router.post("/admin/private/tender/{pid}")
async def decide_tender(pid: int, request: Request, db: Session = Depends(get_db),
                        user: User | None = Depends(current_user)):
    _staff(user)
    return await run_in_threadpool(_decide_tender, db, user, pid, await _form(request))
