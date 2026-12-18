"""Publishing a private tender the way CPPP/GePNIC publishes one.

Three pages, in GePNIC's order (canvas boards "Govt-style · Publish 1-3"):

  1. Basic details and covers: reference number, tender type, category, form
     of contract, number of covers and the documents asked in each, payment
     instruments, resubmission and withdrawal.
  2. Tender fee, EMD and the work item, with the BOQ items bidders will price.
  3. Critical dates, tender documents (NIT and others), the two bid openers and
     the Tender Inviting Authority, then Publish.

Publish runs the same email code and automatic checks as before
(app/private_tenders.py). When they pass, the tender goes live and gets its
Tender ID: TDLEO_000001, TDLEO_000002, ... in the order tenders go live.

Each page saves on its own, so a draft can be left and finished later. The
fields that have a column of their own (title, state, deadline, ...) are kept
there; the rest of the notice is in PrivateTender.nit. The bank account, the
openers, the invited companies and the site address are never published:
public_view() is the only way out of here to a public page.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from . import r2, security
from .auth import current_user
from .db import get_db
from .districts import DISTRICTS
from .documents import MAX_BYTES
from .matching import STATES
from .models import Company, PrivateTender, User, utcnow
from .private_tenders import (FORM_BYTES, WORK_KINDS, _money, _owned, _submit, _who,
                              is_verified, tables_ready)
from .web import _profile_of, render

router = APIRouter(dependencies=[Depends(tables_ready)])

TENDER_TYPES = ("Open", "Limited", "Single")
CATEGORIES = ("Goods", "Works", "Services")
CONTRACT_FORMS = ("Item Rate", "Lump-sum", "Percentage", "Service Contract", "Supply")
INSTRUMENTS = ("Demand Draft", "Bank Guarantee", "Banker's Cheque", "NEFT / RTGS")
CONTRACT_TYPES = ("Tender", "Empanelment")
EMD_TYPES = ("Fixed", "Percentage")
UNITS = ("Numbers", "Persons", "Persons per month", "Kg", "Tonnes", "Litres", "Metres",
         "Sq ft", "Sq m", "Cubic m", "Months", "Lot", "Job")
# The covers a bidder seals, as GePNIC names them; the last one always holds the BOQ.
COVER_TYPES = {1: ("Fee / PQ / Technical / Finance",),
               2: ("Fee / PQ / Technical", "Finance"),
               3: ("Fee", "PQ / Technical", "Finance"),
               4: ("Fee", "PQ", "Technical", "Finance")}
DOC_KINDS = {"nit": "NIT (Notice Inviting Tender)", "tender": "Tender document",
             "other": "Other document"}
MAX_DOCS = 6
MAX_BOQ_ROWS = 50
MAX_MONEY = Decimal("100000000000")         # 10,000 crore
_IST = timedelta(hours=5, minutes=30)


def tender_code(n: int | None) -> str:
    """TDLEO_000118 for tender number 118; "" before a tender has one."""
    return f"TDLEO_{n:06d}" if n else ""


# ---- reading a submitted page --------------------------------------------------------

class _Form:
    """One submitted page: the values as typed (to show again) and the problems."""

    def __init__(self, raw: dict[str, list[str]]):
        self.raw = raw
        self.values = {k: v[0] for k, v in raw.items()}
        self.errors: dict[str, str] = {}

    def text(self, name, lo, hi, required=True, pattern=None, msg=None):
        v = (self.values.get(name) or "").strip()
        if not v:
            if required:
                self.errors[name] = "Please fill this in."
            return None
        if not lo <= len(v) <= hi:
            self.errors[name] = (f"Write between {lo} and {hi} characters." if lo > 1
                                 else f"Keep it under {hi} characters.")
            return None
        if pattern and not re.fullmatch(pattern, v):
            self.errors[name] = msg or "That does not look right."
            return None
        return v

    def choice(self, name, options, required=True):
        v = (self.values.get(name) or "").strip()
        if not v:
            if required:
                self.errors[name] = "Pick one."
            return None
        if v not in options:
            self.errors[name] = "Pick one from the list."
            return None
        return v

    def yes(self, name):
        v = (self.values.get(name) or "").strip()
        if v not in ("yes", "no"):
            self.errors[name] = "Pick yes or no."
            return None
        return v == "yes"

    def number(self, name, required=False, lo=Decimal(0), hi=MAX_MONEY, whole=False):
        v = (self.values.get(name) or "").strip().replace(",", "")
        if not v:
            if required:
                self.errors[name] = "Please fill this in."
            return None
        try:
            n = Decimal(v)
            if not n.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            self.errors[name] = "Write a number."
            return None
        if whole and n != n.to_integral_value():
            self.errors[name] = "Write a whole number."
            return None
        if not lo <= n <= hi:
            self.errors[name] = f"Write a number from {lo:,} to {hi:,}."
            return None
        return int(n) if whole else n

    def email(self, name, required=True):
        return self.text(name, 5, 120, required,
                         r"[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}",
                         "Write an email address like name@company.com.")

    def when(self, name, required=True):
        """A datetime-local box ("2026-12-30T14:00"), typed in India's time, as UTC."""
        v = (self.values.get(name) or "").strip()
        if not v:
            if required:
                self.errors[name] = "Pick a date and time."
            return None
        try:
            local = datetime.fromisoformat(v)
        except ValueError:
            self.errors[name] = "Pick a date and time."
            return None
        if local.tzinfo is not None:
            self.errors[name] = "Pick a date and time."
            return None
        return local.replace(second=0, microsecond=0) - _IST

    def lines(self, name, most, hi=160):
        out = []
        for line in (self.values.get(name) or "").splitlines():
            line = line.strip(" \t-•*")
            if not line:
                continue
            if len(line) > hi:
                self.errors[name] = f"Keep each line under {hi} characters."
                return []
            out.append(line)
        if len(out) > most:
            self.errors[name] = f"Up to {most} lines."
            return []
        return list(dict.fromkeys(out))


def _local(dt: datetime | None) -> str:
    """UTC -> the value a datetime-local box shows, in India's time."""
    return (dt + _IST).strftime("%Y-%m-%dT%H:%M") if dt else ""


def _shown(dt: datetime | None) -> str:
    """UTC -> "30 Dec 2026, 2:00 PM" in India's time."""
    if not dt:
        return ""
    d = dt + _IST
    return f"{d.day} {d:%b %Y}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


def _parse_iso(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


# ---- page 1: basic details and covers --------------------------------------------------

def read_basic(f: _Form) -> dict:
    out = {
        "reference_no": f.text("reference_no", 3, 60, pattern=r"[A-Za-z0-9][A-Za-z0-9/._\- ]*",
                               msg="Use letters, numbers and / . _ - only."),
        "tender_type": f.choice("tender_type", TENDER_TYPES),
        "category": f.choice("category", CATEGORIES),
        "form_of_contract": f.choice("form_of_contract", CONTRACT_FORMS),
        "allow_resubmission": f.yes("allow_resubmission"),
        "allow_withdrawal": f.yes("allow_withdrawal"),
    }
    covers = f.number("covers", required=True, lo=Decimal(1), hi=Decimal(4), whole=True)
    out["covers"] = covers
    instruments = [i for i in f.raw.get("instruments", []) if i in INSTRUMENTS]
    if not instruments:
        f.errors["instruments"] = "Pick at least one way bidders can pay."
    out["instruments"] = instruments
    invited = f.lines("invited", 50, 120)
    bad = [e for e in invited if not re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}", e)]
    if bad:
        f.errors["invited"] = f"Not an email address: {bad[0][:60]}"
    if out["tender_type"] in ("Limited", "Single") and not invited and "invited" not in f.errors:
        f.errors["invited"] = "List the companies you invite, one email a line."
    if out["tender_type"] == "Single" and len(invited) > 1:
        f.errors["invited"] = "A single tender invites one company."
    out["invited"] = invited if out["tender_type"] in ("Limited", "Single") else []
    cover_docs = []
    if covers:
        types = COVER_TYPES[covers]
        for i, kind in enumerate(types, 1):
            if kind == "Finance":
                cover_docs.append({"cover": i, "type": kind, "docs": ["BOQ (price sheet)"]})
                continue
            docs = f.lines(f"cover{i}_docs", 15)
            if not docs and f"cover{i}_docs" not in f.errors:
                f.errors[f"cover{i}_docs"] = "List at least one document for this cover."
            if covers == 1:
                docs = docs + ["BOQ (price sheet)"]
            cover_docs.append({"cover": i, "type": kind, "docs": docs})
    out["cover_docs"] = cover_docs
    return out


def save_basic(p: PrivateTender, d: dict) -> None:
    nit = dict(p.nit or {})
    nit["basic"] = {k: d[k] for k in ("tender_type", "category", "form_of_contract", "covers",
                                      "allow_resubmission", "allow_withdrawal", "instruments",
                                      "invited")}
    nit["basic"]["payment_mode"] = "Offline"
    nit["cover_docs"] = d["cover_docs"]
    p.nit = nit
    p.reference_no = d["reference_no"]


def basic_values(p: PrivateTender | None) -> dict:
    if p is None:
        return {"allow_resubmission": "yes", "allow_withdrawal": "yes", "covers": "2",
                "tender_type": "Open", "instruments": list(INSTRUMENTS),
                "cover1_docs": "Tender fee and EMD proof, or the exemption certificate\n"
                               "GST registration\nCompany PAN"}
    b = (p.nit or {}).get("basic", {})
    v = {"reference_no": p.reference_no or "", "tender_type": b.get("tender_type", "Open"),
         "category": b.get("category", ""), "form_of_contract": b.get("form_of_contract", ""),
         "covers": str(b.get("covers", 2)),
         "allow_resubmission": "yes" if b.get("allow_resubmission", True) else "no",
         "allow_withdrawal": "yes" if b.get("allow_withdrawal", True) else "no",
         "instruments": b.get("instruments", list(INSTRUMENTS)),
         "invited": "\n".join(b.get("invited", []))}
    for c in (p.nit or {}).get("cover_docs", []):
        v[f"cover{c['cover']}_docs"] = "\n".join(x for x in c["docs"] if x != "BOQ (price sheet)")
    return v


# ---- page 2: fee, EMD, work item, BOQ ---------------------------------------------------

def read_work(f: _Form) -> dict:
    out = {
        "tender_fee": f.number("tender_fee", required=True, hi=Decimal(1_000_000)),
        "fee_exemption": f.yes("fee_exemption"),
        "emd_type": f.choice("emd_type", EMD_TYPES),
        "emd_exemption": f.yes("emd_exemption"),
        "emd_payable_to": f.text("emd_payable_to", 3, 120),
        "emd_bank": f.text("emd_bank", 5, 200, required=False),
        "title": f.text("title", 20, 150),
        "work": f.choice("work", WORK_KINDS),
        "scope": f.text("scope", 40, 4000),
        "prequal": f.text("prequal", 5, 1000),
        "tender_value": f.number("tender_value"),
        "hide_value": f.yes("hide_value"),
        "bid_validity_days": f.number("bid_validity_days", True, Decimal(30), Decimal(365), True),
        "period_days": f.number("period_days", True, Decimal(1), Decimal(3650), True),
        "state": f.choice("state", STATES),
        "pincode": f.text("pincode", 6, 6, pattern=r"[1-9]\d{5}", msg="Write the 6 digit pincode."),
        "site_address": f.text("site_address", 5, 300, required=False),
        "prebid": f.text("prebid", 5, 200, required=False),
        "contract_type": f.choice("contract_type", CONTRACT_TYPES),
    }
    st = out["state"]
    district = (f.values.get("district") or "").strip()
    if district and st and district not in DISTRICTS.get(st, ()):
        f.errors["district"] = "Pick a district of the state above."
        district = None
    out["district"] = district or None
    if out["emd_type"] == "Percentage":
        pct = f.number("emd_percent", True, Decimal("0.1"), Decimal(20))
        out["emd_percent"] = pct
        if pct is not None and out["tender_value"] is None and "tender_value" not in f.errors:
            f.errors["tender_value"] = "EMD as a percentage needs the tender value."
        out["emd"] = (out["tender_value"] * pct / 100).quantize(Decimal(1)) \
            if pct is not None and out["tender_value"] is not None else None
    else:
        out["emd_percent"] = None
        out["emd"] = f.number("emd", required=True)
    if out["emd"] and not out["emd_bank"] and "emd_bank" not in f.errors:
        f.errors["emd_bank"] = "Bidders need your bank details to pay the EMD."
    boq = []
    for i in range(1, MAX_BOQ_ROWS + 1):
        item = (f.values.get(f"boq_item_{i}") or "").strip()
        qty = (f.values.get(f"boq_qty_{i}") or "").strip()
        unit = (f.values.get(f"boq_unit_{i}") or "").strip()
        if not item and not qty:
            continue
        if not 3 <= len(item) <= 200:
            f.errors[f"boq_item_{i}"] = "Describe the item in 3 to 200 characters."
            continue
        n = f.number(f"boq_qty_{i}", True, Decimal("0.001"), Decimal(1_000_000_000))
        if unit not in UNITS:
            f.errors[f"boq_unit_{i}"] = "Pick a unit."
            continue
        if n is not None:
            boq.append({"item": item, "qty": format(n.normalize(), "f"), "unit": unit})
    if not boq and not any(k.startswith("boq_") for k in f.errors):
        f.errors["boq"] = "Add at least one item bidders will price."
    out["boq"] = boq
    return out


def save_work(p: PrivateTender, d: dict) -> None:
    p.title, p.work, p.scope, p.state, p.district = (d["title"], d["work"], d["scope"],
                                                    d["state"], d["district"])
    p.site_address, p.must_have, p.emd = d["site_address"], d["prequal"], d["emd"]
    p.budget_min, p.budget_max = None, d["tender_value"]
    nit = dict(p.nit or {})
    nit["fee"] = {"tender_fee": str(d["tender_fee"]), "fee_exemption": d["fee_exemption"],
                  "emd_type": d["emd_type"],
                  "emd_percent": str(d["emd_percent"]) if d["emd_percent"] is not None else None,
                  "emd_exemption": d["emd_exemption"], "emd_payable_to": d["emd_payable_to"],
                  "emd_bank": d["emd_bank"]}
    nit["work"] = {"hide_value": d["hide_value"], "bid_validity_days": d["bid_validity_days"],
                   "period_days": d["period_days"], "pincode": d["pincode"],
                   "prebid": d["prebid"], "contract_type": d["contract_type"]}
    nit["boq"] = d["boq"]
    p.nit = nit


def work_values(p: PrivateTender) -> dict:
    fee, w = (p.nit or {}).get("fee", {}), (p.nit or {}).get("work", {})
    dec = lambda x: "" if x is None else format(Decimal(x).normalize(), "f")
    v = {"tender_fee": fee.get("tender_fee", "0"),
         "fee_exemption": "yes" if fee.get("fee_exemption", True) else "no",
         "emd_type": fee.get("emd_type", "Fixed"), "emd": dec(p.emd),
         "emd_percent": fee.get("emd_percent") or "",
         "emd_exemption": "yes" if fee.get("emd_exemption", True) else "no",
         "emd_payable_to": fee.get("emd_payable_to") or "", "emd_bank": fee.get("emd_bank") or "",
         "title": p.title or "", "work": p.work or "", "scope": p.scope or "",
         "prequal": p.must_have or "", "tender_value": dec(p.budget_max),
         "hide_value": "yes" if w.get("hide_value") else "no",
         "bid_validity_days": str(w.get("bid_validity_days", 90)),
         "period_days": str(w.get("period_days", "")), "state": p.state or "",
         "district": p.district or "", "pincode": w.get("pincode", ""),
         "site_address": p.site_address or "", "prebid": w.get("prebid") or "",
         "contract_type": w.get("contract_type", "Tender")}
    for i, row in enumerate((p.nit or {}).get("boq", []), 1):
        v[f"boq_item_{i}"], v[f"boq_qty_{i}"], v[f"boq_unit_{i}"] = row["item"], row["qty"], row["unit"]
    return v


# ---- page 3: critical dates, documents, openers, TIA -----------------------------------

def read_dates(f: _Form, user: User, now: datetime) -> dict:
    out = {"clar_end": f.when("clar_end"), "sub_start": f.when("sub_start", required=False),
           "sub_end": f.when("sub_end"), "opening_at": f.when("opening_at"),
           "tia_name": f.text("tia_name", 2, 80), "tia_role": f.text("tia_role", 2, 80),
           "contact_email": f.email("contact_email"),
           "opener2_name": f.text("opener2_name", 2, 80),
           "opener2_email": f.email("opener2_email")}
    end, clar, start, opening = out["sub_end"], out["clar_end"], out["sub_start"], out["opening_at"]
    if end and "sub_end" not in f.errors and not now + timedelta(hours=1) < end <= now + timedelta(days=365):
        f.errors["sub_end"] = "Pick a time later today or within a year."
    if clar and end and not clar < end:
        f.errors["clar_end"] = "Questions must close before bids close."
    if clar and clar < now and "clar_end" not in f.errors:
        f.errors["clar_end"] = "Pick a time that has not passed."
    if start and end and not start < end:
        f.errors["sub_start"] = "Bids must open before they close."
    if opening and end and not end <= opening <= end + timedelta(days=30):
        f.errors["opening_at"] = "Open the bids after they close, within 30 days."
    o2 = (out["opener2_email"] or "").lower()
    if o2 and o2 == (user.email or "").lower():
        f.errors["opener2_email"] = "The second opener must be another person."
    return out


def save_dates(p: PrivateTender, d: dict, user: User) -> None:
    p.submission_end, p.opening_at = d["sub_end"], d["opening_at"]
    p.deadline = (d["sub_end"] + _IST).date() if d["sub_end"] else None
    p.contact_name, p.contact_email = d["tia_name"], d["contact_email"]
    nit = dict(p.nit or {})
    nit["dates"] = {"clar_end": d["clar_end"].isoformat() if d["clar_end"] else None,
                    "sub_start": d["sub_start"].isoformat() if d["sub_start"] else None}
    nit["tia"] = {"name": d["tia_name"], "role": d["tia_role"]}
    nit["openers"] = [{"name": d["tia_name"], "email": user.email, "role": "Opener 1"},
                      {"name": d["opener2_name"], "email": d["opener2_email"], "role": "Opener 2"}]
    p.nit = nit


def dates_values(p: PrivateTender, user: User) -> dict:
    nit = p.nit or {}
    dates, tia, openers = nit.get("dates", {}), nit.get("tia", {}), nit.get("openers", [])
    o2 = openers[1] if len(openers) > 1 else {}
    return {"clar_end": _local(_parse_iso(dates.get("clar_end"))),
            "sub_start": _local(_parse_iso(dates.get("sub_start"))),
            "sub_end": _local(p.submission_end), "opening_at": _local(p.opening_at),
            "tia_name": tia.get("name") or p.contact_name or "",
            "tia_role": tia.get("role") or "",
            "contact_email": p.contact_email or user.email,
            "opener2_name": o2.get("name", ""), "opener2_email": o2.get("email", "")}


def missing(p: PrivateTender) -> list[str]:
    """What still has to be filled before the tender can be published, in words."""
    nit = p.nit or {}
    out = []
    if not nit.get("basic") or not p.reference_no:
        out.append("basic details (page 1)")
    if not p.title or not nit.get("boq") or not nit.get("fee"):
        out.append("fee, EMD and work item (page 2)")
    if not p.submission_end or not p.opening_at or len(nit.get("openers", [])) < 2:
        out.append("critical dates and openers (page 3)")
    if not any(d.get("kind") == "nit" for d in p.docs or []):
        out.append("the NIT document (page 3)")
    return out


# ---- the pages --------------------------------------------------------------------------

STEPS = ("Basic details", "Covers", "Fee and EMD", "Work item", "Critical dates", "Documents",
         "Bid openers", "Review and publish")
PAGE_STEPS = {1: (1, 2), 2: (3, 4), 3: (5, 6, 7, 8)}


def _boq_rows(p: PrivateTender | None, values: dict) -> int:
    """Empty rows to draw: what is saved plus 5, or what was typed plus 2, at least 10."""
    saved = len((p.nit or {}).get("boq", [])) if p else 0
    typed = max([int(k.rsplit("_", 1)[1]) for k, v in values.items()
                 if re.fullmatch(r"boq_(?:item|qty)_\d+", k) and str(v).strip()] or [0])
    return min(MAX_BOQ_ROWS, max(10, saved + 5, typed + 2))


def _page(step: int, company: Company, user: User, values: dict, errors=None,
          p: PrivateTender | None = None, status: int = 200, note: str = ""):
    html = render(f"private_nit{step}.html", title="Create tender", company=company, user=user,
                  values=values, errors=errors or {}, p=p, step=step, steps=STEPS,
                  on=PAGE_STEPS[step], tender_types=TENDER_TYPES, categories=CATEGORIES,
                  forms=CONTRACT_FORMS, instruments=INSTRUMENTS, contract_types=CONTRACT_TYPES,
                  works=WORK_KINDS, states=STATES, units=UNITS, cover_types=COVER_TYPES,
                  doc_kinds=DOC_KINDS, max_docs=MAX_DOCS, enabled=r2.configured(),
                  boq_rows=_boq_rows(p, values),
                  districts={st: sorted(ds) for st, ds in DISTRICTS.items()},
                  missing=missing(p) if p else [], note=note, tender_code=tender_code)
    return HTMLResponse(html, status_code=status)


def _verified_owner(db: Session, user: User | None, pid: int | None, path: str):
    """(company, tender or None, None) or (None, None, redirect)."""
    company, away = _who(db, user, path)
    if away:
        return None, None, away
    p = _owned(db, company, pid) if pid is not None else None
    if not is_verified(db, company):
        return None, None, RedirectResponse("/private/access", status_code=303)
    if p is not None and p.status not in ("draft", "held"):
        raise HTTPException(409, "This tender can no longer be changed.")
    return company, p, None


@router.get("/private/new", response_class=HTMLResponse)
def new_tender(db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    company, _p, away = _verified_owner(db, user, None, "/private/new")
    return away or _page(1, company, user, basic_values(None))


@router.get("/private/{pid}/step/{step}", response_class=HTMLResponse)
def step_page(pid: int, step: int, need: str = "", db: Session = Depends(get_db),
              user: User | None = Depends(current_user)):
    if step not in PAGE_STEPS:
        raise HTTPException(404, "not found")
    company, p, away = _verified_owner(db, user, pid, f"/private/{pid}/step/{step}")
    if away:
        return away
    values = (basic_values(p) if step == 1 else work_values(p) if step == 2
              else dates_values(p, user))
    note = "Please tick the box to confirm before publishing." if need == "agree" else ""
    return _page(step, company, user, values, p=p, note=note)


@router.get("/private/{pid}/edit")
def edit(pid: int):
    return RedirectResponse(f"/private/{pid}/step/1", status_code=303)


@router.get("/private/{pid}/review")
def review(pid: int):
    return RedirectResponse(f"/private/{pid}/step/3", status_code=303)


def _save_step(db: Session, user: User | None, pid: int | None, step: int, raw: bytes):
    path = f"/private/{pid}/step/{step}" if pid else "/private/new"
    company, p, away = _verified_owner(db, user, pid, path)
    if away:
        return away
    security.enforce(db, f"pvtsave:{user.id}", 120, 3600,
                     "Too many saves. Please try again in an hour.")
    f = _Form(parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True))
    if step == 1:
        d = read_basic(f)
    elif step == 2:
        d = read_work(f)
    else:
        d = read_dates(f, user, utcnow())
    if f.errors:
        shown = dict(f.values)
        if step == 1:
            shown["instruments"] = f.raw.get("instruments", [])
        return _page(step, company, user, shown, f.errors, p, 422)
    if p is None:
        p = PrivateTender(company_id=company.id, status="draft")
        db.add(p)
    (save_basic(p, d) if step == 1 else save_work(p, d) if step == 2 else save_dates(p, d, user))
    p.status, p.hold_reason, p.checks = "draft", None, []
    p.updated_at = utcnow()
    db.commit()
    if step < 3:
        return RedirectResponse(f"/private/{p.id}/step/{step + 1}", status_code=303)
    if f.values.get("go") != "publish":
        return RedirectResponse(f"/private/{p.id}/step/3", status_code=303)
    gaps = missing(p)
    if gaps:
        return _page(3, company, user, dates_values(p, user), {"publish": "Still to do: "
                     + ", ".join(gaps) + "."}, p, 422)
    return _submit(db, user, p.id, b"agree=" + (b"yes" if f.values.get("agree") == "yes" else b""))


async def _body(request: Request) -> bytes:
    raw = await request.body()
    if len(raw) > FORM_BYTES:
        raise HTTPException(413, "That is too much text.")
    return raw


@router.post("/private/step/1")
async def save_new(request: Request, db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    return await run_in_threadpool(_save_step, db, user, None, 1, await _body(request))


@router.post("/private/{pid}/step/{step}")
async def save_step(pid: int, step: int, request: Request, db: Session = Depends(get_db),
                    user: User | None = Depends(current_user)):
    if step not in PAGE_STEPS:
        raise HTTPException(404, "not found")
    return await run_in_threadpool(_save_step, db, user, pid, step, await _body(request))


# ---- tender documents --------------------------------------------------------------------

_MAGIC = ((b"%PDF-", "application/pdf", ".pdf"), (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
          (b"\x89PNG\r\n\x1a\n", "image/png", ".png"))


def _add_doc(db: Session, user: User | None, pid: int, kind: str, name: str, data: bytes) -> dict:
    company, p, away = _verified_owner(db, user, pid, f"/private/{pid}/step/3")
    if away:
        raise HTTPException(403, "Get your company verified first.")
    security.enforce(db, f"pvtdoc:{user.id}", 60, 3600, "Too many uploads. Please wait an hour.")
    if kind not in DOC_KINDS:
        raise HTTPException(422, "Pick what kind of document this is.")
    if not data:
        raise HTTPException(422, "That file is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That file is too big. The limit is 4 MB.")
    sniff = next(((ct, ext) for magic, ct, ext in _MAGIC if data.startswith(magic)), None)
    if sniff is None or (kind == "nit" and sniff[0] != "application/pdf"):
        raise HTTPException(415, "Upload a PDF" + ("." if kind == "nit" else ", JPG or PNG."))
    docs = [d for d in (p.docs or []) if not (kind == "nit" and d["kind"] == "nit")]
    if len(docs) >= MAX_DOCS:
        raise HTTPException(409, f"Up to {MAX_DOCS} documents. Remove one first.")
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", (name or "").rsplit(".", 1)[0]).strip(" ._")[:80]
    filename = (stem or DOC_KINDS[kind].split(" (")[0].replace(" ", "_")) + sniff[1]
    key = f"private/{company.id}/{p.id}/{uuid.uuid4().hex}{sniff[1]}"
    try:
        r2.put(key, data, sniff[0])
    except r2.R2Error:
        raise HTTPException(502, "We could not save the file. Please try again.") from None
    old = [d for d in (p.docs or []) if kind == "nit" and d["kind"] == "nit"]
    docs.append({"kind": kind, "name": filename, "key": key, "size": len(data),
                 "type": sniff[0], "sha256": hashlib.sha256(data).hexdigest()})
    p.docs = docs
    p.updated_at = utcnow()
    db.commit()
    for d in old:                       # a new NIT replaces the old one
        try:
            r2.delete(d["key"])
        except r2.R2Error:
            pass
    return {"ok": True, "name": filename, "size": len(data), "n": len(docs) - 1}


@router.post("/private/{pid}/doc")
async def upload_doc(pid: int, request: Request, db: Session = Depends(get_db),
                     user: User | None = Depends(current_user)):
    if not r2.configured():
        raise HTTPException(503, "Document upload is coming soon.")
    if user is None:
        raise HTTPException(401, "sign in required")
    data = await request.body()
    name = unquote(request.headers.get("x-filename", ""))[:200]
    kind = request.headers.get("x-doc-kind", "")
    return JSONResponse(await run_in_threadpool(_add_doc, db, user, pid, kind, name, data),
                        status_code=201)


def _remove_doc(db: Session, user: User | None, pid: int, n: int):
    company, p, away = _verified_owner(db, user, pid, f"/private/{pid}/step/3")
    if away:
        return away
    docs = list(p.docs or [])
    if not 0 <= n < len(docs):
        raise HTTPException(404, "not found")
    gone = docs.pop(n)
    p.docs = docs
    p.updated_at = utcnow()
    db.commit()
    try:
        r2.delete(gone["key"])
    except r2.R2Error:
        pass
    return RedirectResponse(f"/private/{pid}/step/3", status_code=303)


@router.post("/private/{pid}/doc/{n}/delete")
def remove_doc(pid: int, n: int, db: Session = Depends(get_db),
               user: User | None = Depends(current_user)):
    return _remove_doc(db, user, pid, n)


def _readable(db: Session, user: User | None, pid: int) -> PrivateTender:
    """A live tender's documents are public, as on CPPP. Before that, only the
    company that is writing it may read them."""
    p = db.get(PrivateTender, pid)
    if p is None:
        raise HTTPException(404, "not found")
    if p.status == "live":
        return p
    if user is not None:
        company = _profile_of(db, user)
        if company is not None and company.id == p.company_id:
            return p
    raise HTTPException(404, "not found")


@router.get("/private/{pid}/doc/{n}")
def get_doc(pid: int, n: int, db: Session = Depends(get_db),
            user: User | None = Depends(current_user)):
    p = _readable(db, user, pid)
    docs = p.docs or []
    if not 0 <= n < len(docs):
        raise HTTPException(404, "not found")
    d = docs[n]
    try:
        data = r2.get(d["key"])
    except r2.R2Error:
        raise HTTPException(502, "We could not fetch the file. Please try again.") from None
    return Response(data, media_type=d["type"], headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(d["name"], safe=""),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


def boq_csv(p: PrivateTender) -> str:
    """The price sheet a bidder fills: every column fixed except Rate."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([f"BOQ for {tender_code(p.tender_no) or 'draft'} · {p.reference_no or ''}"])
    w.writerow(["Do not rename this file or change any cell except Rate."])
    w.writerow(["Sl", "Item", "Quantity", "Unit", "Rate (Rs, before GST)", "Amount"])
    for i, row in enumerate((p.nit or {}).get("boq", []), 1):
        # A leading = + - @ would run as a formula in a spreadsheet.
        item = row["item"]
        item = "'" + item if item[:1] in "=+-@" else item
        w.writerow([i, item, row["qty"], row["unit"], "", ""])
    return out.getvalue()


@router.get("/private/{pid}/boq.csv")
def get_boq(pid: int, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    p = _readable(db, user, pid)
    name = f"BOQ_{tender_code(p.tender_no) or 'draft_' + str(p.id)}.csv"
    return Response(boq_csv(p), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename={name}", "X-Content-Type-Options": "nosniff"})


# ---- what a public page may show ----------------------------------------------------------

def public_view(p: PrivateTender, signed_in: bool) -> dict:
    """The notice, section by section, as on a CPPP tender page. Never the bank
    account to signed-out visitors; never the openers, invited companies or the
    site address to anyone."""
    nit = p.nit or {}
    b, fee, w = nit.get("basic", {}), nit.get("fee", {}), nit.get("work", {})
    dates, tia = nit.get("dates", {}), nit.get("tia", {})
    yn = lambda x: "Yes" if x else "No"
    money = lambda x: _money(Decimal(x)) if x not in (None, "") else "Not stated"
    value = "Not published" if w.get("hide_value") or p.budget_max is None else money(p.budget_max)
    emd = money(p.emd) if p.emd is not None else "Not stated"
    if fee.get("emd_type") == "Percentage" and fee.get("emd_percent"):
        emd += f" ({Decimal(fee['emd_percent']).normalize():f}% of the value)"
    published = _shown(p.live_at)
    start = _parse_iso(dates.get("sub_start"))
    if start and p.live_at and start < p.live_at:
        start = p.live_at
    return {
        "tender_id": tender_code(p.tender_no),
        "basic": [("Tender ID", tender_code(p.tender_no)), ("Tender Reference No.", p.reference_no),
                  ("Tender Type", b.get("tender_type")), ("Tender Category", b.get("category")),
                  ("Form of Contract", b.get("form_of_contract")), ("No. of Covers", b.get("covers")),
                  ("Payment Mode", "Offline"),
                  ("Payment Instruments", ", ".join(b.get("instruments", []))),
                  ("Allow Resubmission", yn(b.get("allow_resubmission"))),
                  ("Allow Withdrawal", yn(b.get("allow_withdrawal")) + (" (2 times)" if b.get("allow_withdrawal") else ""))],
        "covers": nit.get("cover_docs", []),
        "fee": [("Tender Fee", money(fee.get("tender_fee"))),
                ("Fee Exemption Allowed", yn(fee.get("fee_exemption"))),
                ("EMD Amount", emd), ("EMD Exemption Allowed", yn(fee.get("emd_exemption"))),
                ("EMD Payable To / At", fee.get("emd_payable_to")),
                ("Bank account for EMD", fee.get("emd_bank") if signed_in
                 else "Sign in to see")],
        "work": [("Title", p.title), ("Work Description", p.scope),
                 ("Pre-qualification", p.must_have), ("Product Category", p.work),
                 ("Tender Value", value), ("Bid Validity", f"{w.get('bid_validity_days')} days"),
                 ("Period of Work", f"{w.get('period_days')} days"),
                 ("Location", ", ".join(x for x in (p.district, p.state) if x)),
                 ("Pincode", w.get("pincode")), ("Pre-bid Meeting", w.get("prebid") or "None"),
                 ("Contract Type", w.get("contract_type")), ("Bid Opening Place", "Online on Tenderleo")],
        "boq": nit.get("boq", []),
        "dates": [("Published", published), ("Document Download Start", published),
                  ("Clarification Start", published),
                  ("Clarification End", _shown(_parse_iso(dates.get("clar_end")))),
                  ("Bid Submission Start", _shown(start) or published),
                  ("Bid Submission End", _shown(p.submission_end)),
                  ("Bid Opening", _shown(p.opening_at))],
        "docs": [{"n": i, "name": d["name"], "label": DOC_KINDS.get(d["kind"], "Document"),
                  "size": d["size"]} for i, d in enumerate(p.docs or [])],
        "tia": [("Name", tia.get("name") or p.contact_name), ("Designation", tia.get("role")),
                ("Email", p.contact_email if signed_in else "Sign in to see")],
        "invited_only": b.get("tender_type") in ("Limited", "Single"),
        "tender_type": b.get("tender_type"),
        "pid": p.id,
    }
