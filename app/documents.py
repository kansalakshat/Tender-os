"""Company documents: upload, confirm, download, delete. Routes: CONTRACT.md.

Owned by the `docs` worker. Mounted in app/api.py.

Files live in private R2 storage (app/r2.py); the database keeps only the facts
read out of them. The client's filename is for display and never reaches a
storage key or a path.
"""
from __future__ import annotations

import logging
import re
import secrets
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import extract, r2, security
from .auth import current_user
from .db import get_db
from .models import Company, CompanyDocument, User
from .web import _profile_of, render

log = logging.getLogger(__name__)
router = APIRouter()

MAX_BYTES = 4_000_000          # Vercel rejects request bodies over 4.5 MB
UPLOADS_PER_HOUR = 20

DOC_TYPES = {
    "gst": "GST registration",
    "udyam": "Udyam (MSME) certificate",
    "pan": "PAN card",
    "turnover": "Turnover certificate (CA)",
    "work_order": "Work order or completion certificate",
    "iso": "ISO certificate",
    "other": "Other document",
}
# The ones the page asks for; "other" is never "missing".
CHECKLIST = ("gst", "udyam", "pan", "turnover", "work_order", "iso")

# Editable fields per type for the confirm form: (key, label, html input type).
FIELD_SPECS = {
    "gst": [("gstin", "GSTIN (15 characters)", "text")],
    "udyam": [("udyam_number", "Udyam number (UDYAM-XX-00-0000000)", "text"),
              ("enterprise_type", "Enterprise type", "select")],
    "pan": [("pan", "PAN (10 characters)", "text")],
    "iso": [("standard", "Standard (for example ISO 9001:2015)", "text"),
            ("certificate_no", "Certificate number", "text")],
    "turnover": [("financial_year", "Financial year (for example 2023-24)", "text"),
                 ("amount", "Turnover in rupees", "number")],
    "work_order": [("buyer", "Buyer", "text"), ("work", "Work done", "text"),
                   ("value", "Value in rupees", "number"),
                   ("completed_on", "Completed on", "date")],
    "other": [("label", "What is this document?", "text")],
}

_MAGIC = ((b"%PDF-", "application/pdf"), (b"\xff\xd8\xff", "image/jpeg"),
          (b"\x89PNG\r\n\x1a\n", "image/png"))
_ALLOWED = {ct for _m, ct in _MAGIC}


# ---- field validation, per doc_type ----------------------------------------

Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _upper(v):
    return v.strip().upper() if isinstance(v, str) else v


class GstFields(_Fields):
    gstin: str | None = None

    @field_validator("gstin", mode="before")
    @classmethod
    def _check(cls, v):
        v = _upper(v)
        if v and not re.fullmatch(r"[0-9A-Z]{15}", v):
            raise ValueError("GSTIN is 15 letters and digits")
        return v


class PanFields(_Fields):
    pan: str | None = None

    @field_validator("pan", mode="before")
    @classmethod
    def _check(cls, v):
        v = _upper(v)
        if v and not re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", v):
            raise ValueError("PAN looks like ABCDE1234F")
        return v


class UdyamFields(_Fields):
    udyam_number: str | None = None
    enterprise_type: Literal["micro", "small", "medium"] | None = None

    @field_validator("udyam_number", mode="before")
    @classmethod
    def _check(cls, v):
        v = _upper(v)
        if v and not re.fullmatch(r"UDYAM-[A-Z]{2}-\d{2}-\d{7}", v):
            raise ValueError("Udyam number looks like UDYAM-XX-00-0000000")
        return v


class IsoFields(_Fields):
    standard: Text | None = None
    certificate_no: Text | None = None


class TurnoverFields(_Fields):
    financial_year: str | None = None
    amount: float | None = None

    @field_validator("financial_year")
    @classmethod
    def _fy(cls, v):
        if v and not re.fullmatch(r"\d{4}-\d{2}", v.strip()):
            raise ValueError("financial year looks like 2023-24")
        return v.strip() if v else v

    @field_validator("amount")
    @classmethod
    def _amount(cls, v):
        if v is not None and not 0 <= v <= 1e13:
            raise ValueError("amount is out of range")
        return v


class WorkOrderFields(_Fields):
    buyer: Text | None = None
    work: Text | None = None
    value: float | None = None
    completed_on: date | None = None

    @field_validator("value")
    @classmethod
    def _value(cls, v):
        if v is not None and not 0 <= v <= 1e13:
            raise ValueError("value is out of range")
        return v


class OtherFields(_Fields):
    label: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None


_FIELD_MODELS = {"gst": GstFields, "udyam": UdyamFields, "pan": PanFields,
                 "iso": IsoFields, "turnover": TurnoverFields,
                 "work_order": WorkOrderFields, "other": OtherFields}


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: dict = {}
    issued_on: date | None = None
    expires_on: date | None = None


def _clean_fields(doc_type: str, raw: dict) -> dict:
    """Validated, JSON-safe, and with blank answers dropped."""
    model = _FIELD_MODELS[doc_type].model_validate(
        {k: v for k, v in raw.items() if v not in (None, "")})
    return {k: v for k, v in model.model_dump(mode="json").items()
            if v not in (None, "")}


# ---- helpers ---------------------------------------------------------------

def _out(d: CompanyDocument) -> dict:
    return {"id": d.id, "doc_type": d.doc_type, "filename": d.filename,
            "size_bytes": d.size_bytes, "fields": d.fields or {},
            "confirmed": bool(d.confirmed),
            "issued_on": d.issued_on.isoformat() if d.issued_on else None,
            "expires_on": d.expires_on.isoformat() if d.expires_on else None,
            "created_at": d.created_at.isoformat() if d.created_at else None}


def _company(db: Session, user: User | None) -> Company:
    if user is None:
        raise HTTPException(401, "sign in required")
    company = _profile_of(db, user)
    if company is None:
        raise HTTPException(409, "create your profile first")
    return company


def _own_doc(db: Session, user: User, doc_id: int) -> CompanyDocument:
    """The document, only if its company belongs to this user. 404 otherwise, so
    the existence of an id is not confirmed to anyone else."""
    doc = db.execute(
        select(CompanyDocument).join(Company, Company.id == CompanyDocument.company_id)
        .where(CompanyDocument.id == doc_id, Company.user_id == user.id)
    ).scalar_one_or_none()
    if doc is None:
        raise HTTPException(404, "document not found")
    return doc


def _filename(raw: str) -> str:
    name = unquote(raw or "")
    name = re.sub(r"[\x00-\x1f\x7f]", "", name.replace("\\", "/").rsplit("/", 1)[-1])
    return name.strip()[:200]


def recompute(db: Session, company: Company) -> None:
    """Company figures the confirmed documents state, written onto the company.
    A figure the documents do not give stays as the user typed it."""
    rows = db.execute(
        select(CompanyDocument.doc_type, CompanyDocument.fields)
        .where(CompanyDocument.company_id == company.id,
               CompanyDocument.confirmed.is_(True))
    ).all()
    years: dict[str, float] = {}
    works: list[float] = []
    mse = False
    for doc_type, fields in rows:
        f = fields or {}
        if doc_type == "turnover" and f.get("financial_year") and f.get("amount") is not None:
            years[f["financial_year"]] = float(f["amount"])
        elif doc_type == "work_order" and f.get("value") is not None:
            works.append(float(f["value"]))
        elif doc_type == "udyam" and f.get("enterprise_type") in ("micro", "small"):
            mse = True
    if years:
        latest = [years[y] for y in sorted(years, reverse=True)[:3]]
        company.annual_turnover = Decimal(str(round(sum(latest) / len(latest), 2)))
    if works:
        company.largest_similar_work = Decimal(str(max(works)))
    regs = list(company.registrations or [])
    if mse and "mse" not in regs:
        company.registrations = regs + ["mse"]


def _checklist(docs: list[CompanyDocument]) -> list[dict]:
    have = {d.doc_type for d in docs if d.confirmed}
    return [{"type": t, "label": DOC_TYPES[t], "have": t in have} for t in CHECKLIST]


# ---- routes ----------------------------------------------------------------

@router.get("/profile/documents", response_class=HTMLResponse)
def documents_page(db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    if user is None:
        return RedirectResponse("/login?next=/profile/documents", status_code=303)
    company = _profile_of(db, user)
    if company is None:     # a browser gets the profile form, not a JSON 409
        return RedirectResponse("/profile", status_code=303)
    docs = db.execute(
        select(CompanyDocument).where(CompanyDocument.company_id == company.id)
        .order_by(CompanyDocument.created_at.desc(), CompanyDocument.id.desc())
    ).scalars().all()
    return render("documents.html", title="Your documents", docs=docs,
                  doc_types=DOC_TYPES, specs=FIELD_SPECS,
                  checklist=_checklist(docs), max_mb=MAX_BYTES // 1_000_000)


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BYTES:
        raise HTTPException(413, "That file is too big. The limit is 4 MB.")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BYTES:
            raise HTTPException(413, "That file is too big. The limit is 4 MB.")
        chunks.append(chunk)
    return b"".join(chunks)


def _store(db: Session, company: Company, doc_type: str, name: str,
           content_type: str, data: bytes) -> dict:
    fields = extract.extract(doc_type, content_type, data)
    key = f"docs/{company.id}/{secrets.token_hex(16)}"
    try:
        r2.put(key, data, content_type)
    except r2.R2Error:
        raise HTTPException(502, "We could not store the file. Please try again.") from None
    doc = CompanyDocument(company_id=company.id, doc_type=doc_type, filename=name,
                          storage_key=key, content_type=content_type,
                          size_bytes=len(data), fields=fields, confirmed=False)
    try:
        db.add(doc)
        db.commit()
    except Exception:
        db.rollback()
        try:
            r2.delete(key)      # no row will ever point at it
        except r2.R2Error:
            log.error("orphaned object %s", key)
        raise
    return _out(doc)


@router.post("/profile/documents", status_code=201)
async def upload(request: Request, db: Session = Depends(get_db),
                 user: User | None = Depends(current_user)):
    company = _company(db, user)
    doc_type = request.headers.get("x-doc-type", "")
    if doc_type not in DOC_TYPES:
        raise HTTPException(400, "Choose what kind of document this is.")
    name = _filename(request.headers.get("x-filename", ""))
    if not name:
        raise HTTPException(400, "The file needs a name.")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in _ALLOWED:
        raise HTTPException(415, "Upload a PDF, JPEG or PNG file.")
    await run_in_threadpool(
        security.enforce, db, f"docs:{user.id}", UPLOADS_PER_HOUR, 3600,
        "Too many uploads. Please try again in an hour.")
    data = await _read_body(request)
    if not data:
        raise HTTPException(400, "The file is empty.")
    if not any(data.startswith(m) and ct == content_type for m, ct in _MAGIC):
        raise HTTPException(415, "That file is not the type it says it is.")
    return JSONResponse(
        await run_in_threadpool(_store, db, company, doc_type, name, content_type, data),
        status_code=201)


@router.post("/profile/documents/{doc_id}")
async def confirm(doc_id: int, request: Request, db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    company = _company(db, user)
    doc = _own_doc(db, user, doc_id)
    try:
        body = ConfirmIn.model_validate(await request.json())
        fields = _clean_fields(doc.doc_type, body.fields)
    except (ValidationError, ValueError, TypeError):
        raise HTTPException(422, "Some of those details look wrong. Please check them.") from None
    doc.fields, doc.confirmed = fields, True
    doc.issued_on, doc.expires_on = body.issued_on, body.expires_on
    recompute(db, company)
    db.commit()
    return _out(doc)


@router.get("/profile/documents/{doc_id}/file")
def download(doc_id: int, db: Session = Depends(get_db),
             user: User | None = Depends(current_user)):
    _company(db, user)
    doc = _own_doc(db, user, doc_id)
    try:
        data = r2.get(doc.storage_key)
    except r2.R2Error:
        raise HTTPException(502, "We could not fetch the file. Please try again.") from None
    return Response(data, media_type=doc.content_type, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(doc.filename, safe=""),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    })


@router.post("/profile/documents/{doc_id}/delete")
def delete(doc_id: int, db: Session = Depends(get_db),
           user: User | None = Depends(current_user)):
    company = _company(db, user)
    doc = _own_doc(db, user, doc_id)
    try:
        r2.delete(doc.storage_key)      # first: a failure keeps the row, so a retry works
    except r2.R2Error:
        raise HTTPException(502, "We could not delete the file. Please try again.") from None
    db.delete(doc)
    db.flush()
    recompute(db, company)
    db.commit()
    return RedirectResponse("/profile/documents", status_code=303)
