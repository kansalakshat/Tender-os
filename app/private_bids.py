"""Bidding on a private tender the way a bidder bids on CPPP/GePNIC.

One page, in GePNIC's order (canvas board "Govt-style · Bid"):

  1. Agree to the terms          2. Bidder details
  3. Tender fee (or exemption)    4. EMD (or exemption)
  5. Cover documents, one file for each document the buyer asked for
  6. BOQ: the rate for each row, typed in the online sheet or uploaded as the
     filled BOQ CSV the tender page gives
  7. Freeze the bid with a 4-digit email code -> acknowledgement receipt

Tenderleo never takes the fee or EMD: the bidder pays the buyer and writes the
instrument details here. A frozen bid is copied to PrivateBid.sealed and gets
its Bid ID (BID_TDLEO_000118_0007). Before bids close it can be frozen again
if the tender allows resubmission, or withdrawn up to twice. Nobody but the
bidder sees a bid before the bid opening (PR 3).

Bidders can also ask the buyer a question until the clarification end date.
The buyer answers on its tender's page; answers are public, the asker is not.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import parse_qs, quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from . import auth, mailer, r2, security
from .auth import current_user
from .db import get_db
from .documents import MAX_BYTES
from .models import (Company, PrivateBid, PrivateQuestion, PrivateTender, User, today_ist,
                     utcnow)
from .private_nit import _MAGIC, _Form, _parse_iso, _shown, tender_code
from .private_tenders import (CODE_SECONDS, CODE_TRIES, CODES_PER_HOUR, FORM_BYTES, _EMAIL,
                              _LINK, _PHONE, _base, _mail, _masked, _who,
                              schema_ready)
from .web import render

log = logging.getLogger(__name__)

_BIDS_READY = False


def bids_ready(db: Session) -> bool:
    """True once migration 0022 has run (and 0021 before it). Until then the
    pages here answer 503 and the tender page shows no bid parts."""
    global _BIDS_READY
    if _BIDS_READY:
        return True
    if schema_ready(db) and {"private_bids", "private_questions"} <= set(
            inspect(db.get_bind()).get_table_names()):
        _BIDS_READY = True
    return _BIDS_READY


def _ready(db: Session = Depends(get_db)) -> None:
    if not bids_ready(db):
        raise HTTPException(503, "Bidding on private tenders opens soon. Please check back "
                                 "in a little while.")


router = APIRouter(dependencies=[Depends(_ready)])

MAX_WITHDRAWALS = 2
QUESTIONS_PER_COMPANY = 5
CSV_BYTES = 200_000
MAX_RATE = Decimal("1000000000")
EXEMPT_SLOT = "exempt"
BOQ_DOC = "BOQ (price sheet)"
STEPS = ("Agree", "Bidder details", "Tender fee", "EMD", "Cover documents", "BOQ", "Freeze bid")
STATUS_LABELS = {"draft": "Not frozen yet", "submitted": "Submitted", "withdrawn": "Withdrawn"}
_PAISE = Decimal("0.01")


def bid_code(p: PrivateTender, b: PrivateBid) -> str:
    """BID_TDLEO_000118_0007; "" before the first freeze."""
    return f"BID_{tender_code(p.tender_no)}_{b.bid_no:04d}" if b.bid_no and p.tender_no else ""


def inr(n) -> str:
    """₹19,22,078 or ₹1,250.50: Indian grouping, paise only when there are any."""
    if n is None:
        return ""
    n = Decimal(n).quantize(_PAISE, ROUND_HALF_UP)
    whole, paise = divmod(abs(n), 1)
    s = str(int(whole))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1]
        s = head + "," + tail
    out = "₹" + s + (f".{int(paise * 100):02d}" if paise else "")
    return "-" + out if n < 0 else out


# ---- what a tender asks for ------------------------------------------------------------

def _nit(p: PrivateTender) -> dict:
    return p.nit or {}


def fee_due(p: PrivateTender) -> Decimal:
    try:
        return Decimal(_nit(p).get("fee", {}).get("tender_fee") or 0)
    except InvalidOperation:
        return Decimal(0)


def emd_due(p: PrivateTender) -> Decimal:
    return Decimal(p.emd or 0)


def slots(p: PrivateTender) -> list[dict]:
    """Every document the bidder must upload: one per line of each cover's
    list, except the BOQ, which is the price sheet."""
    out = []
    for c in _nit(p).get("cover_docs", []):
        for i, name in enumerate(c.get("docs", [])):
            if name != BOQ_DOC:
                out.append({"slot": f"{c['cover']}:{i}", "cover": c["cover"],
                            "cover_type": c.get("type", ""), "doc": name})
    return out


def boq(p: PrivateTender) -> list[dict]:
    return _nit(p).get("boq", [])


def window(p: PrivateTender, now: datetime | None = None) -> tuple[bool, str]:
    """(open, why not). Bids open at the submission start (or when the tender
    went live) and close at the submission end, as on CPPP."""
    now = now or utcnow()
    if p.status != "live":
        return False, "This tender is not open for bids."
    start = _parse_iso(_nit(p).get("dates", {}).get("sub_start")) or p.live_at
    if start and now < start:
        return False, f"Bids open on {_shown(start)}."
    if p.submission_end is None or now >= p.submission_end:
        return False, f"Bids closed on {_shown(p.submission_end)}."
    return True, ""


def may_bid(p: PrivateTender, company: Company, user: User) -> str:
    """"" when this company may bid at all, else why not."""
    if company.id == p.company_id:
        return "You posted this tender, so you cannot bid on it."
    basic = _nit(p).get("basic", {})
    if basic.get("tender_type") in ("Limited", "Single"):
        invited = {e.lower() for e in basic.get("invited", [])}
        if (user.email or "").lower() not in invited:
            return "Only the companies the buyer invited can bid on this tender."
    return ""


# ---- reading the bid form ---------------------------------------------------------------

def _payment(f: _Form, prefix: str, due: Decimal, exempt_ok: bool, instruments: list[str],
             today: date) -> dict | None:
    """The fee or EMD part: {mode: none|paid|exempt, instrument, ref, date, bank}."""
    if due <= 0:
        return {"mode": "none"}
    modes = ("paid", "exempt") if exempt_ok else ("paid",)
    mode = (f.values.get(f"{prefix}_mode") or "").strip()
    if not mode:
        return None                                   # not filled yet
    if mode not in modes:
        f.errors[f"{prefix}_mode"] = "Pick one."
        return None
    if mode == "exempt":
        return {"mode": "exempt"}
    out = {"mode": "paid",
           "instrument": f.choice(f"{prefix}_instrument", instruments, required=False),
           "ref": f.text(f"{prefix}_ref", 3, 40, required=False,
                         pattern=r"[A-Za-z0-9][A-Za-z0-9/._\- ]*",
                         msg="Use letters, numbers and / . _ - only."),
           "bank": f.text(f"{prefix}_bank", 2, 80, required=False)}
    raw = (f.values.get(f"{prefix}_date") or "").strip()
    out["date"] = None
    if raw:
        try:
            d = date.fromisoformat(raw)
        except ValueError:
            f.errors[f"{prefix}_date"] = "Pick a date."
        else:
            if not today - timedelta(days=365) <= d <= today:
                f.errors[f"{prefix}_date"] = "Pick a date in the last year, not in the future."
            else:
                out["date"] = d.isoformat()
    return out


def _rates(f: _Form, rows: list[dict]) -> list[str | None]:
    out = []
    for i, _row in enumerate(rows, 1):
        v = (f.values.get(f"rate_{i}") or "").strip().replace(",", "").lstrip("₹").strip()
        if not v:
            out.append(None)
            continue
        out.append(_rate(v, lambda m, i=i: f.errors.__setitem__(f"rate_{i}", m)))
    return out


def _rate(v: str, fail) -> str | None:
    try:
        n = Decimal(v)
        if not n.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        fail("Write the rate as a number, like 18500 or 18500.50.")
        return None
    if n <= 0 or n > MAX_RATE:
        fail("The rate must be more than 0 and at most ₹100 crore.")
        return None
    if n != n.quantize(_PAISE):
        fail("Up to 2 digits after the point.")
        return None
    return format(n.quantize(_PAISE), "f")


def amounts(p: PrivateTender, rates: list) -> tuple[list[Decimal | None], Decimal | None]:
    """Each row's amount (quantity x rate) and the total, or None where a rate is missing."""
    out = []
    for i, row in enumerate(boq(p)):
        r = rates[i] if i < len(rates) else None
        out.append(None if r is None else
                   (Decimal(row["qty"]) * Decimal(r)).quantize(_PAISE, ROUND_HALF_UP))
    total = None if not out or any(a is None for a in out) else sum(out, Decimal(0))
    return out, total


def gaps(p: PrivateTender, d: dict) -> list[str]:
    """What is still missing before the bid can be frozen, in words."""
    out = []
    if not d.get("agree"):
        out.append("agree to the terms (step 1)")
    if not (d.get("bidder") or {}).get("name") or not (d.get("bidder") or {}).get("role"):
        out.append("your name and designation (step 2)")
    docs = {x["slot"] for x in d.get("docs", [])}
    for prefix, label, step in (("fee", "tender fee", 3), ("emd", "EMD", 4)):
        pay = d.get(prefix) or {}
        mode = pay.get("mode")
        if mode == "paid" and all(pay.get(k) for k in ("instrument", "ref", "date", "bank")):
            continue
        if mode in ("none", "exempt"):
            if mode == "exempt" and EXEMPT_SLOT not in docs:
                out.append(f"the exemption certificate for the {label} (step {step})")
            continue
        out.append(f"the {label} payment details (step {step})")
    left = [s["doc"] for s in slots(p) if s["slot"] not in docs]
    if left:
        out.append(f"{len(left)} cover document{'s' if len(left) > 1 else ''} (step 5)")
    rates = d.get("rates") or []
    if len([r for r in rates if r]) < len(boq(p)):
        out.append("a rate for every BOQ row (step 6)")
    return out


# ---- the bid page -----------------------------------------------------------------------

def _live_tender(db: Session, pid: int) -> PrivateTender:
    p = db.get(PrivateTender, pid)
    if p is None or p.status not in ("live",) or not p.tender_no:
        raise HTTPException(404, "not found")
    return p


def _mine(db: Session, p: PrivateTender, company: Company) -> PrivateBid | None:
    return db.execute(select(PrivateBid).where(PrivateBid.tender_id == p.id,
                                               PrivateBid.company_id == company.id)
                      ).scalar_one_or_none()


def _editable(p: PrivateTender, b: PrivateBid | None) -> tuple[bool, str]:
    ok, why = window(p)
    if not ok:
        return False, why
    if b is not None and b.status == "submitted" and \
            not _nit(p).get("basic", {}).get("allow_resubmission"):
        return False, "Your bid is frozen. This tender does not allow resubmission."
    return True, ""


def _values(p: PrivateTender, b: PrivateBid | None, user: User, company: Company) -> dict:
    d = (b.draft if b else None) or {}
    v = {"agree": "yes" if d.get("agree") else "",
         "bidder_name": (d.get("bidder") or {}).get("name") or "",
         "bidder_role": (d.get("bidder") or {}).get("role") or ""}
    for prefix in ("fee", "emd"):
        pay = d.get(prefix) or {}
        for k in ("mode", "instrument", "ref", "date", "bank"):
            v[f"{prefix}_{k}"] = pay.get(k) or ""
    for i, r in enumerate(d.get("rates") or [], 1):
        v[f"rate_{i}"] = r or ""
    return v


def _page(db: Session, p: PrivateTender, company: Company, user: User, b: PrivateBid | None,
          values: dict | None = None, errors: dict | None = None, status: int = 200,
          note: str = ""):
    d = (b.draft if b else None) or {}
    can_edit, why = _editable(p, b)
    rates = [(values or {}).get(f"rate_{i}") or None for i in range(1, len(boq(p)) + 1)] \
        if values else (d.get("rates") or [])
    amts, total = amounts(p, [r if r and _is_num(r) else None for r in rates])
    uploaded = {x["slot"]: x for x in d.get("docs", [])}
    sealed = (b.sealed if b else None) or {}
    basic, fee = _nit(p).get("basic", {}), _nit(p).get("fee", {})
    questions = db.execute(select(PrivateQuestion).where(
        PrivateQuestion.tender_id == p.id, PrivateQuestion.company_id == company.id)
        .order_by(PrivateQuestion.asked_at)).scalars().all()
    clar_end = _parse_iso(_nit(p).get("dates", {}).get("clar_end"))
    html = render(
        "private_bid.html", title=f"Bid on {tender_code(p.tender_no)}", p=p, b=b,
        company=company, user=user, values=values or _values(p, b, user, company),
        errors=errors or {}, note=note, steps=STEPS, code=tender_code(p.tender_no),
        bid_id=bid_code(p, b) if b else "", can_edit=can_edit, why=why,
        boq=list(zip(boq(p), amts)), total=total, inr=inr, slots=slots(p), uploaded=uploaded,
        fee_due=fee_due(p), emd_due=emd_due(p), basic=basic, fee=fee,
        instruments=basic.get("instruments", []), gaps=gaps(p, d) if b else [],
        sealed=sealed, shown=_shown, enabled=r2.configured(),
        can_withdraw=bool(b and b.status == "submitted" and basic.get("allow_withdrawal")
                          and b.withdrawals < MAX_WITHDRAWALS and window(p)[0]),
        withdrawals_left=MAX_WITHDRAWALS - (b.withdrawals if b else 0),
        questions=questions, can_ask=clar_end is not None and utcnow() < clar_end
        and window(p)[0] and len(questions) < QUESTIONS_PER_COMPANY,
        clar_end=_shown(clar_end), closes=_shown(p.submission_end), labels=STATUS_LABELS)
    return HTMLResponse(html, status_code=status)


def _is_num(v) -> bool:
    try:
        n = Decimal(str(v).replace(",", ""))
        return n.is_finite() and 0 < n <= MAX_RATE
    except InvalidOperation:
        return False


def _who_bids(db: Session, user: User | None, pid: int, path: str):
    """(tender, company, bid, None) or (..., redirect). 404 for a tender that is
    not live; 403 with the reason for a company that may not bid."""
    company, away = _who(db, user, path)
    if away:
        return None, None, None, away
    p = _live_tender(db, pid)
    why = may_bid(p, company, user)
    if why:
        raise HTTPException(403, why)
    return p, company, _mine(db, p, company), None


@router.get("/private/{pid}/bid", response_class=HTMLResponse)
def bid_page(pid: int, need: str = "", db: Session = Depends(get_db),
             user: User | None = Depends(current_user)):
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        return away
    note = "Your bid is frozen and submitted." if need == "done" else ""
    return _page(db, p, company, user, b, note=note)


def _new_bid(db: Session, p: PrivateTender, company: Company, user: User) -> PrivateBid:
    b = PrivateBid(tender_id=p.id, company_id=company.id, user_id=user.id, status="draft",
                   draft={})
    db.add(b)
    db.flush()
    # Tracks it on the dashboard like the "Ready to fill" button does.
    from .web import _save
    if p.tender_id:
        _save(db, user, p.tender_id).participating = True
    return b


def _save_bid(db: Session, user: User | None, pid: int, raw: bytes):
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        return away
    can_edit, why = _editable(p, b)
    if not can_edit:
        raise HTTPException(409, why)
    security.enforce(db, f"bidsave:{user.id}", 120, 3600,
                     "Too many saves. Please try again in an hour.")
    f = _Form(parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True))
    basic, fee = _nit(p).get("basic", {}), _nit(p).get("fee", {})
    today = today_ist()
    d = {"agree": f.values.get("agree") == "yes",
         "bidder": {"name": f.text("bidder_name", 2, 80, required=False),
                    "role": f.text("bidder_role", 2, 80, required=False)},
         "fee": _payment(f, "fee", fee_due(p), bool(fee.get("fee_exemption")),
                         basic.get("instruments", []), today),
         "emd": _payment(f, "emd", emd_due(p), bool(fee.get("emd_exemption")),
                         basic.get("instruments", []), today),
         "rates": _rates(f, boq(p))}
    if f.errors:
        return _page(db, p, company, user, b, dict(f.values), f.errors, 422)
    if b is None:
        b = _new_bid(db, p, company, user)
    old = dict(b.draft or {})
    d["docs"] = old.get("docs", [])
    b.draft = d
    b.user_id = user.id
    b.updated_at = utcnow()
    db.commit()
    if f.values.get("go") != "freeze":
        return RedirectResponse(f"/private/{pid}/bid#s7", status_code=303)
    missing = gaps(p, d)
    if missing:
        return _page(db, p, company, user, b, errors={"freeze": "Still to do: "
                     + ", ".join(missing) + "."}, status=422)
    return _send_code(db, user, p, b)


@router.post("/private/{pid}/bid")
async def save_bid(pid: int, request: Request, db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_save_bid, db, user, pid, raw)


# ---- documents -------------------------------------------------------------------------

def _bid_for_files(db: Session, user: User | None, pid: int):
    if user is None:
        raise HTTPException(401, "sign in required")
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        raise HTTPException(403, "Set up your company profile first.")
    can_edit, why = _editable(p, b)
    if not can_edit:
        raise HTTPException(409, why)
    return p, company, b


def _keys(b: PrivateBid) -> set[str]:
    out = set()
    for d in ((b.draft or {}).get("docs", []), ((b.sealed or {}).get("docs", []))):
        out |= {x["key"] for x in d}
    return out


def _drop_unused(b: PrivateBid, keys: set[str]) -> None:
    """Deletes files no draft or sealed copy points at any more."""
    for key in keys - _keys(b):
        try:
            r2.delete(key)
        except r2.R2Error:
            log.warning("could not delete %s", key)


def _add_doc(db: Session, user: User | None, pid: int, slot: str, name: str, data: bytes):
    p, company, b = _bid_for_files(db, user, pid)
    security.enforce(db, f"biddoc:{user.id}", 80, 3600, "Too many uploads. Please wait an hour.")
    known = {s["slot"]: s for s in slots(p)}
    fee = _nit(p).get("fee", {})
    exempt_ok = (fee.get("fee_exemption") and fee_due(p) > 0) or \
        (fee.get("emd_exemption") and emd_due(p) > 0)
    if slot not in known and not (slot == EXEMPT_SLOT and exempt_ok):
        raise HTTPException(422, "Pick which document this is.")
    if not data:
        raise HTTPException(422, "That file is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That file is too big. The limit is 4 MB.")
    sniff = next(((ct, ext) for magic, ct, ext in _MAGIC if data.startswith(magic)), None)
    if sniff is None:
        raise HTTPException(415, "Upload a PDF, JPG or PNG file.")
    if b is None:
        b = _new_bid(db, p, company, user)
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", (name or "").rsplit(".", 1)[0]).strip(" ._")[:80]
    filename = (stem or "document") + sniff[1]
    key = f"bids/{p.id}/{company.id}/{uuid.uuid4().hex}{sniff[1]}"
    try:
        r2.put(key, data, sniff[0])
    except r2.R2Error:
        raise HTTPException(502, "We could not save the file. Please try again.") from None
    before = _keys(b)
    d = dict(b.draft or {})
    info = known.get(slot, {"cover": 1, "doc": "Exemption certificate (MSE / Startup)"})
    d["docs"] = [x for x in d.get("docs", []) if x["slot"] != slot] + [{
        "slot": slot, "cover": info["cover"], "doc": info["doc"], "name": filename,
        "key": key, "size": len(data), "type": sniff[0],
        "sha256": hashlib.sha256(data).hexdigest()}]
    b.draft = d
    b.updated_at = utcnow()
    db.commit()
    _drop_unused(b, before | {key})
    return {"ok": True, "name": filename, "size": len(data), "slot": slot}


@router.post("/private/{pid}/bid/doc")
async def upload_doc(pid: int, request: Request, db: Session = Depends(get_db),
                     user: User | None = Depends(current_user)):
    if not r2.configured():
        raise HTTPException(503, "Document upload is coming soon.")
    if user is None:
        raise HTTPException(401, "sign in required")
    data = await request.body()
    name = unquote(request.headers.get("x-filename", ""))[:200]
    slot = request.headers.get("x-slot", "")[:20]
    return JSONResponse(await run_in_threadpool(_add_doc, db, user, pid, slot, name, data),
                        status_code=201)


@router.post("/private/{pid}/bid/doc/remove")
async def remove_doc(pid: int, request: Request, db: Session = Depends(get_db),
                     user: User | None = Depends(current_user)):
    raw = await request.body()
    slot = (parse_qs(raw.decode("utf-8", "replace")).get("slot") or [""])[0][:20]

    def go():
        p, company, b = _bid_for_files(db, user, pid)
        if b is None or not any(x["slot"] == slot for x in (b.draft or {}).get("docs", [])):
            raise HTTPException(404, "not found")
        before = _keys(b)
        d = dict(b.draft)
        d["docs"] = [x for x in d["docs"] if x["slot"] != slot]
        b.draft = d
        b.updated_at = utcnow()
        db.commit()
        _drop_unused(b, before)
        return RedirectResponse(f"/private/{pid}/bid#s5", status_code=303)
    return await run_in_threadpool(go)


@router.get("/private/{pid}/bid/doc/{slot}")
def get_doc(pid: int, slot: str, db: Session = Depends(get_db),
            user: User | None = Depends(current_user)):
    """The bidder's own file. The buyer gets them at the opening (PR 3)."""
    if user is None:
        raise HTTPException(404, "not found")
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away or b is None:
        raise HTTPException(404, "not found")
    doc = next((x for x in (b.draft or {}).get("docs", []) + (b.sealed or {}).get("docs", [])
                if x["slot"] == slot), None)
    if doc is None:
        raise HTTPException(404, "not found")
    try:
        data = r2.get(doc["key"])
    except r2.R2Error:
        raise HTTPException(502, "We could not fetch the file. Please try again.") from None
    return Response(data, media_type=doc["type"], headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(doc["name"], safe=""),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ---- the BOQ as a filled CSV ------------------------------------------------------------

def read_boq_csv(p: PrivateTender, text: str) -> tuple[list[str], str]:
    """(rates, "") from the BOQ CSV the tender page gives, with the Rate column
    filled in; or ([], what is wrong). Every other cell must be as it was."""
    rows = list(csv.reader(io.StringIO(text)))
    head = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Sl"), None)
    if head is None:
        return [], "This is not the BOQ file from this tender. Download it again from the tender page."
    first = (rows[0][0] if rows and rows[0] else "")
    if tender_code(p.tender_no) not in first:
        return [], "This BOQ file is for another tender. Download this tender's BOQ."
    body = [r for r in rows[head + 1:] if any(c.strip() for c in r)]
    want = boq(p)
    if len(body) != len(want):
        return [], f"The file has {len(body)} rows; the tender has {len(want)}. Do not add or remove rows."
    rates = []
    for i, (r, w) in enumerate(zip(body, want), 1):
        r = r + [""] * (6 - len(r))
        item = r[1].strip()
        item = item[1:] if item.startswith("'") else item
        if r[0].strip() != str(i) or item != w["item"] or r[2].strip() != w["qty"] or \
                r[3].strip() != w["unit"]:
            return [], f"Row {i} was changed. Only fill the Rate column."
        v = r[4].strip().replace(",", "").lstrip("₹").strip()
        if not v:
            return [], f"Row {i} has no rate."
        problem = []
        rate = _rate(v, problem.append)
        if problem:
            return [], f"Row {i}: {problem[0]}"
        rates.append(rate)
    return rates, ""


@router.post("/private/{pid}/bid/boq")
async def upload_boq(pid: int, request: Request, db: Session = Depends(get_db),
                     user: User | None = Depends(current_user)):
    data = await request.body()
    if len(data) > CSV_BYTES:
        raise HTTPException(413, "That file is too big for a BOQ.")

    def go():
        p, company, b = _bid_for_files(db, user, pid)
        security.enforce(db, f"bidsave:{user.id}", 120, 3600,
                         "Too many saves. Please try again in an hour.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(422, "Save the BOQ as CSV (UTF-8) and upload it again.") from None
        rates, problem = read_boq_csv(p, text)
        if problem:
            raise HTTPException(422, problem)
        if b is None:
            b = _new_bid(db, p, company, user)
        d = dict(b.draft or {})
        d["rates"] = rates
        b.draft = d
        b.updated_at = utcnow()
        db.commit()
        return JSONResponse({"ok": True, "total": inr(amounts(p, rates)[1])})
    return await run_in_threadpool(go)


# ---- freezing with the email code -------------------------------------------------------

def _digest(bid_id: int, uid: int, code: str) -> str:
    return hmac.new(auth.SECRET, f"bidcode:{bid_id}:{uid}:{code}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def _code_page(user: User, p: PrivateTender, b: PrivateBid, token: str, error: str = "",
               status: int = 200):
    return HTMLResponse(render(
        "private_bid_code.html", title="Enter your code", p=p, b=b, token=token, error=error,
        code=tender_code(p.tender_no), email=_masked(user.email),
        minutes=max(1, CODE_SECONDS // 60)), status_code=status)


def _send_code(db: Session, user: User, p: PrivateTender, b: PrivateBid):
    security.enforce(db, f"bidcode:{user.id}", CODES_PER_HOUR, 3600,
                     "Too many codes asked for. Please try again in an hour.")
    code = f"{secrets.randbelow(10000):04d}"
    try:
        mailer.send(user.email, f"Your Tenderleo code to freeze your bid on {tender_code(p.tender_no)}",
                    f"Your Tenderleo code is {code}.\n\nType it on the page to freeze your bid "
                    f"on {tender_code(p.tender_no)}, \"{(p.title or '')[:80]}\". It works for "
                    f"{max(1, CODE_SECONDS // 60)} minutes.\n\nIf you did not try to submit a "
                    "bid, someone may be using your account: change your password.")
    except Exception:       # noqa: BLE001 -- smtplib raises many kinds
        log.exception("could not email the bid code")
        raise HTTPException(502, "We could not send the code. Please try again in a few "
                                 "minutes.") from None
    token = auth.sign("bidcode", f"{b.id}-{user.id}-{_digest(b.id, user.id, code)}",
                      CODE_SECONDS)
    return _code_page(user, p, b, token)


def _code_problem(db: Session, user: User, b: PrivateBid, token: str, code: str) -> str:
    security.enforce(db, f"bidtry:{user.id}:{b.id}", CODE_TRIES, 600,
                     "Too many wrong codes. Please ask for a new code in 10 minutes.")
    subject = auth.unsign("bidcode", token)
    if subject is None:
        return "That code has expired or is not right. Ask for a new code."
    if not re.fullmatch(r"\d{4}", code or ""):
        return "That code is not right. Type the 4 digits from the email."
    if not hmac.compare_digest(subject, f"{b.id}-{user.id}-{_digest(b.id, user.id, code)}"):
        return "That code is not right. Please check the email and try again."
    return ""


def seal(db: Session, p: PrivateTender, b: PrivateBid) -> None:
    """Copies the draft into `sealed` with a digest, and gives the bid its
    number. The tender row is locked first, so two bids frozen at once on
    Postgres never get the same number; the unique constraint backs it up."""
    db.execute(select(PrivateTender.id).where(PrivateTender.id == p.id).with_for_update()).first()
    if not b.bid_no:
        top = db.execute(select(func.max(PrivateBid.bid_no))
                         .where(PrivateBid.tender_id == p.id)).scalar_one()
        b.bid_no = (top or 0) + 1
    before = _keys(b)
    d = json.loads(json.dumps(b.draft))
    amts, total = amounts(p, d["rates"])
    d["boq"] = [{**row, "rate": d["rates"][i], "amount": format(amts[i], "f")}
                for i, row in enumerate(boq(p))]
    d["total"] = format(total, "f")
    d["at"] = utcnow().replace(microsecond=0).isoformat()
    d["bid_id"] = bid_code(p, b)
    d["digest"] = hashlib.sha256(json.dumps(d, sort_keys=True, ensure_ascii=False)
                                 .encode()).hexdigest()
    b.sealed = d
    b.status = "submitted"
    b.submitted_at = utcnow()
    b.updated_at = utcnow()
    _drop_unused(b, before)


def _freeze(db: Session, user: User | None, pid: int, raw: bytes):
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        return away
    if b is None:
        raise HTTPException(404, "not found")
    form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
    if "code" not in form:                           # "send a new code"
        can_edit, why = _editable(p, b)
        if not can_edit:
            raise HTTPException(409, why)
        if gaps(p, b.draft or {}):
            return RedirectResponse(f"/private/{pid}/bid#s7", status_code=303)
        return _send_code(db, user, p, b)
    problem = _code_problem(db, user, b, form.get("token", ""), form.get("code", "").strip())
    if problem:
        return _code_page(user, p, b, form.get("token", ""), problem, 422)
    can_edit, why = _editable(p, b)        # checked again: time may have passed
    if not can_edit:
        return _code_page(user, p, b, "", why, 409)
    missing = gaps(p, b.draft or {})
    if missing:
        return RedirectResponse(f"/private/{pid}/bid#s7", status_code=303)
    seal(db, p, b)
    db.commit()
    s = b.sealed
    _mail(user.email, f"Bid received: {s['bid_id']}",
          f"Your bid on {tender_code(p.tender_no)}, \"{(p.title or '')[:80]}\", is frozen and "
          f"submitted.\n\nBid ID: {s['bid_id']}\nSubmitted: {_shown(b.submitted_at)} (India time)"
          f"\nDigest: {s['digest']}\n\nBids close {_shown(p.submission_end)} and open "
          f"{_shown(p.opening_at)}.\nReceipt: {_base()}/private/{p.id}/bid/receipt\n")
    return RedirectResponse(f"/private/{pid}/bid/receipt", status_code=303)


@router.post("/private/{pid}/bid/freeze")
async def freeze(pid: int, request: Request, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_freeze, db, user, pid, raw)


@router.get("/private/{pid}/bid/receipt", response_class=HTMLResponse)
def receipt(pid: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, f"/private/{pid}/bid/receipt")
    if away:
        return away
    p = db.get(PrivateTender, pid)
    b = _mine(db, p, company) if p else None
    if b is None or not b.sealed:
        raise HTTPException(404, "not found")
    s = b.sealed
    return render("private_bid_receipt.html", title=f"Receipt {s['bid_id']}", p=p, b=b, s=s,
                  company=company, code=tender_code(p.tender_no), shown=_shown,
                  at=_shown(datetime.fromisoformat(s["at"])), opens=_shown(p.opening_at),
                  closes=_shown(p.submission_end), labels=STATUS_LABELS)


def _withdraw(db: Session, user: User | None, pid: int, raw: bytes):
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        return away
    form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
    if b is None or b.status != "submitted":
        raise HTTPException(409, "There is no submitted bid to withdraw.")
    if not _nit(p).get("basic", {}).get("allow_withdrawal"):
        raise HTTPException(409, "This tender does not allow withdrawal.")
    ok, why = window(p)
    if not ok:
        raise HTTPException(409, why)
    if b.withdrawals >= MAX_WITHDRAWALS:
        raise HTTPException(409, "A bid can be withdrawn only twice.")
    if form.get("confirm") != "yes":
        return _page(db, p, company, user, b, errors={"withdraw": "Tick the box to confirm."},
                     status=422)
    db.execute(select(PrivateTender.id).where(PrivateTender.id == p.id).with_for_update()).first()
    old = b.sealed or {}
    before = _keys(b)
    b.sealed, b.status = None, "withdrawn"
    b.withdrawals += 1
    b.withdrawn_at = b.updated_at = utcnow()
    db.commit()
    _drop_unused(b, before)
    _mail(user.email, f"Bid withdrawn: {old.get('bid_id', '')}",
          f"Your bid {old.get('bid_id', '')} on {tender_code(p.tender_no)} is withdrawn. "
          f"It will not be opened.\n\nYou can freeze a bid again before "
          f"{_shown(p.submission_end)}. Withdrawals left: {MAX_WITHDRAWALS - b.withdrawals}.")
    return RedirectResponse(f"/private/{pid}/bid", status_code=303)


@router.post("/private/{pid}/bid/withdraw")
async def withdraw(pid: int, request: Request, db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_withdraw, db, user, pid, raw)


# ---- My bids ---------------------------------------------------------------------------------

@router.get("/private/bids", response_class=HTMLResponse)
def my_bids(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, away = _who(db, user, "/private/bids")
    if away:
        return away
    rows = db.execute(select(PrivateBid, PrivateTender)
                      .join(PrivateTender, PrivateTender.id == PrivateBid.tender_id)
                      .where(PrivateBid.company_id == company.id)
                      .order_by(PrivateBid.updated_at.desc(), PrivateBid.id.desc())).all()
    now = utcnow()
    items = [{"b": b, "p": p, "code": tender_code(p.tender_no), "bid_id": bid_code(p, b),
              "label": STATUS_LABELS[b.status], "open": window(p, now)[0],
              "closes": _shown(p.submission_end)} for b, p in rows]
    return render("private_bids.html", title="My bids", items=items, company=company)


# ---- clarifications ----------------------------------------------------------------------

def _ask(db: Session, user: User | None, pid: int, raw: bytes):
    p, company, b, away = _who_bids(db, user, pid, f"/private/{pid}/bid")
    if away:
        return away
    clar_end = _parse_iso(_nit(p).get("dates", {}).get("clar_end"))
    ok, why = window(p)
    if clar_end is None or utcnow() >= clar_end or not ok:
        raise HTTPException(409, "Questions are closed for this tender.")
    security.enforce(db, f"bidask:{user.id}", 20, 3600, "Too many questions. Please wait an hour.")
    asked = db.execute(select(func.count()).select_from(PrivateQuestion).where(
        PrivateQuestion.tender_id == p.id, PrivateQuestion.company_id == company.id)).scalar_one()
    if asked >= QUESTIONS_PER_COMPANY:
        raise HTTPException(409, f"Each company can ask up to {QUESTIONS_PER_COMPANY} questions.")
    f = _Form(parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True))
    q = f.text("question", 10, 1000)
    if q and any(rx.search(q) for rx in (_PHONE, _EMAIL, _LINK)):
        f.errors["question"] = "Answers are public, so leave out phone numbers, emails and links."
    if f.errors:
        return _page(db, p, company, user, b, {**_values(p, b, user, company), **f.values},
                     f.errors, 422)
    db.add(PrivateQuestion(tender_id=p.id, company_id=company.id, user_id=user.id, question=q))
    db.commit()
    _mail(p.contact_email, f"New question on {tender_code(p.tender_no)}",
          f"A bidder asked a question on {tender_code(p.tender_no)}, \"{(p.title or '')[:80]}\":"
          f"\n\n{q}\n\nAnswer it here: {_base()}/private/{p.id}#questions\n"
          "Your answer is shown on the tender page for every bidder.")
    return RedirectResponse(f"/private/{pid}/bid#questions", status_code=303)


@router.post("/private/{pid}/questions")
async def ask(pid: int, request: Request, db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_ask, db, user, pid, raw)


def _answer(db: Session, user: User | None, pid: int, qid: int, raw: bytes):
    company, away = _who(db, user, f"/private/{pid}")
    if away:
        return away
    p = db.get(PrivateTender, pid)
    q = db.get(PrivateQuestion, qid)
    if p is None or p.company_id != company.id or q is None or q.tender_id != p.id:
        raise HTTPException(404, "not found")
    if not window(p)[0]:
        raise HTTPException(409, "Bids have closed, so answers can no longer change.")
    security.enforce(db, f"bidanswer:{user.id}", 60, 3600, "Too many answers. Please wait an hour.")
    f = _Form(parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True))
    a = f.text("answer", 2, 2000)
    if f.errors:
        raise HTTPException(422, f.errors["answer"])
    first = q.answer is None
    q.answer, q.answered_at = a, utcnow()
    db.commit()
    if first and q.user_id:
        asker = db.get(User, q.user_id)
        _mail(asker.email if asker else None, f"The buyer answered on {tender_code(p.tender_no)}",
              f"Your question:\n{q.question}\n\nAnswer:\n{a}\n\n"
              f"{_base()}/private/{p.id}/bid#questions")
    return RedirectResponse(f"/private/{pid}#questions", status_code=303)


@router.post("/private/{pid}/questions/{qid}/answer")
async def answer(pid: int, qid: int, request: Request, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return await run_in_threadpool(_answer, db, user, pid, qid, raw)


# ---- for other pages ---------------------------------------------------------------------

def public_answers(db: Session, p: PrivateTender) -> list[dict]:
    """Answered questions for the tender page; never who asked."""
    rows = db.execute(select(PrivateQuestion).where(PrivateQuestion.tender_id == p.id,
                                                    PrivateQuestion.answer.is_not(None))
                      .order_by(PrivateQuestion.asked_at)).scalars().all()
    return [{"q": r.question, "a": r.answer, "at": _shown(r.answered_at)} for r in rows]


def tender_side(db: Session, p: PrivateTender, user: User | None, company: Company | None) -> dict:
    """What the tender page needs: whether this visitor can bid, their bid if
    any, and the public answers."""
    ok, why = window(p)
    out = {"open": ok, "why": why, "answers": public_answers(db, p), "bid": None,
           "closes": _shown(p.submission_end), "can_bid": False, "blocked": ""}
    if user is not None and company is not None:
        out["blocked"] = may_bid(p, company, user)
        out["can_bid"] = ok and not out["blocked"]
        b = _mine(db, p, company)
        if b is not None:
            out["bid"] = {"status": STATUS_LABELS[b.status], "id": bid_code(p, b),
                          "submitted": b.status == "submitted"}
    return out


def buyer_side(db: Session, p: PrivateTender) -> dict:
    """For the buyer's own page: questions to answer and, once bids close, how
    many came in. Nothing about any bid's content."""
    qs = db.execute(select(PrivateQuestion).where(PrivateQuestion.tender_id == p.id)
                    .order_by(PrivateQuestion.asked_at)).scalars().all()
    closed = p.submission_end is not None and utcnow() >= p.submission_end
    count = db.execute(select(func.count()).select_from(PrivateBid).where(
        PrivateBid.tender_id == p.id, PrivateBid.status == "submitted")).scalar_one() \
        if closed else None
    return {"questions": [{"id": q.id, "q": q.question, "a": q.answer,
                           "asked": _shown(q.asked_at)} for q in qs],
            "can_answer": window(p)[0], "bids": count, "closed": closed,
            "opens": _shown(p.opening_at)}
