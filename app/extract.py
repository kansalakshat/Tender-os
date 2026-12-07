"""Read the facts off an uploaded company document: text plus regex, no AI.

`extract(doc_type, content_type, data)` returns the `fields` keys CONTRACT.md
lists for that type, only the ones it found. Images and scanned PDFs have no text
layer, so they return {} and the user types the fields in on the confirm step.
It never raises: a document that cannot be read just pre-fills nothing.
"""
from __future__ import annotations

import logging
import re
from datetime import date

log = logging.getLogger(__name__)

_MAX_PAGES = 10
_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


def pdf_text(data: bytes) -> str:
    """Text layer of the first pages, '' when there is none or it is unreadable."""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(data)
        try:
            return "\n".join(
                doc[i].get_textpage().get_text_range()
                for i in range(min(len(doc), _MAX_PAGES)))
        finally:
            doc.close()
    except Exception as exc:
        log.warning("document text unreadable: %s", exc)
        return ""


def rupees(number: str, unit: str | None = None) -> float | None:
    """"2.5", "Crore" -> 25000000.0. The one place lakh and crore are applied."""
    try:
        n = float(number.replace(",", ""))
    except ValueError:
        return None
    unit = (unit or "").lower()
    return n * (1e7 if unit.startswith("cr") else 1e5 if unit.startswith(("lakh", "lac")) else 1)


def _money(text: str) -> float | None:
    """First rupee amount in `text`, with Lakh / Crore words applied."""
    m = re.search(
        r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d+)?)\s*(crores?|cr\b|lakhs?|lacs?)?",
        text, re.I)
    if not m:
        return None
    return rupees(m.group(1), m.group(2))


def _date(text: str) -> str | None:
    """First date in `text` as ISO: 12/03/2024, 12-03-2024 or 12 March 2024."""
    m = re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b", text)
    if m:
        d, mo, y = map(int, m.groups())
    else:
        m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})\b", text)
        if not m or m.group(2).lower() not in _MONTHS:
            return None
        d, mo, y = int(m.group(1)), _MONTHS[m.group(2).lower()], int(m.group(3))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def _line(text: str, label: str) -> str | None:
    m = re.search(label + r"\s*[:\-]\s*([^\n]{3,200})", text, re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else None


def _gst(t: str) -> dict:
    m = re.search(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", t)
    return {"gstin": m.group(0)} if m else {}


def _pan(t: str) -> dict:
    m = re.search(r"\b[A-Z]{5}\d{4}[A-Z]\b", t)
    return {"pan": m.group(0)} if m else {}


def _udyam(t: str) -> dict:
    out = {}
    m = re.search(r"UDYAM[-\s]?([A-Z]{2})[-\s]?(\d{2})[-\s]?(\d{7})", t, re.I)
    if m:
        out["udyam_number"] = f"UDYAM-{m.group(1).upper()}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"(?:type of enterprise|enterprise type|classification)[^A-Za-z]{0,40}"
                  r"(?:\w+\s+){0,3}?(micro|small|medium)\b", t, re.I | re.S)
    if m:
        out["enterprise_type"] = m.group(1).lower()
    return out


def _iso(t: str) -> dict:
    out = {}
    m = re.search(r"ISO\s*(\d{4,5})(?:\s*:\s*(\d{4}))?", t, re.I)
    if m:
        out["standard"] = f"ISO {m.group(1)}" + (f":{m.group(2)}" if m.group(2) else "")
    m = re.search(r"certificate\s*(?:no\.?|number)\s*[:.\-]?\s*([A-Z0-9][A-Z0-9/\-]{3,40})", t, re.I)
    if m:
        out["certificate_no"] = m.group(1)
    return out


def _turnover(t: str) -> dict:
    out = {}
    m = re.search(r"\b(20\d{2})\s*[-–/]\s*(?:20)?(\d{2})\b", t)
    if m:
        out["financial_year"] = f"{m.group(1)}-{m.group(2)}"
    amount = _money(t)
    if amount is not None:
        out["amount"] = amount
    return out


def _work_order(t: str) -> dict:
    out = {}
    buyer = _line(t, r"(?:issued by|employer|client|department|organi[sz]ation)")
    if buyer:
        out["buyer"] = buyer
    work = _line(t, r"(?:name of (?:the )?work|work|subject)")
    if work:
        out["work"] = work
    value = _money(t)
    if value is not None:
        out["value"] = value
    m = re.search(r"complet(?:ed|ion)[^\n]{0,40}", t, re.I)
    done = _date(m.group(0)) if m else None
    if done:
        out["completed_on"] = done
    return out


_READERS = {"gst": _gst, "pan": _pan, "udyam": _udyam, "iso": _iso,
            "turnover": _turnover, "work_order": _work_order}


def extract(doc_type: str, content_type: str, data: bytes) -> dict:
    read = _READERS.get(doc_type)
    if read is None or content_type != "application/pdf":
        return {}
    text = pdf_text(data)
    if not text.strip():
        return {}
    try:
        return read(text)
    except Exception as exc:  # a regex surprise must not fail an upload
        log.warning("document extraction failed: %s", exc)
        return {}
