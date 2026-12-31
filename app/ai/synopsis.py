"""The tender synopsis, in Tenderleo's format (2 to 4 pages, the template the team made).

Rules first, AI last, so a synopsis costs as little as possible:

1. Facts the rules can read for free: the tender's own columns and raw_payload, and
   for GeM the bid PDF's fixed labels (app/ai/gemfacts.py). These fill the header,
   the four boxes, "Tender at a glance", the key dates, eligibility and MSME check,
   and most of the notes. Each fact keeps the page it came from.
   The Tender Record (app/ai/record.py, kept per tender) adds what only its own AI
   call found, each fact grounded word for word in a document page: a gap the rules
   left, or a value a corrigendum or a prevailing attachment changes. Its conflicts
   and the buyer's special conditions come first in the notes.
2. One AI call (the fast model, JSON out) for what only reading can give: the
   requirement table, scope, penalties, marks, extra rates and the risks worth a
   note. It gets the facts as KNOWN FACTS (not to repeat), and only the buyer's own
   text: GeM's standard text is left out by the chunker, and a long document is cut
   to AI_SYNOPSIS_WORDS by section keywords, with no embeddings at all.
3. Made once per tender and kept in the blobs (R2), not the database; made again only
   when the tender changes (a corrigendum) or this code's version does.

If the AI fails or answers in a wrong shape, the rules' synopsis is returned (and
not kept, so the next request tries again). Nothing personal is kept: no names,
emails or phone numbers (rule #7), whatever the document or the AI says.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..compliance import scrub_personal
from . import gemfacts, record as rec
from .chunk import DOCUMENT, Chunk, chunk_documents, details_text
from .config import Settings, settings as current_settings
from .errors import RagError
from .gemini import GeminiError, GeminiGenerator
from .pipeline import _BUSY, keep_meta, kept_is_stale, load_documents
from .store import default_blobs

log = logging.getLogger("ai")

SYNOPSIS_VERSION = "2026-12-30.1"
CAPS = {"requirements": 8, "rates": 5, "evaluation": 8, "scope": 6, "penalties": 6, "suits": 3, "notes": 5}
MAX_TEXT = 240
_ROOT = Path(__file__).resolve().parents[2]
_CITE = re.compile(r"\s*\[(\d+(?:\s*,\s*\d+)*)\]")

# ---- money and dates, the way the template writes them ---------------------------------------


def inr(n) -> str:
    """₹ with Indian grouping: 1952971 -> ₹19,52,971. Paise the document prints are
    kept (409004.52 -> ₹4,09,004.52), never rounded into another rupee figure."""
    n = round(float(n), 2)
    paise = round(abs(n) * 100) % 100
    s = str(int(abs(n)))
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + ",".join(([head] if head else []) + groups + [tail]) + (f".{paise:02d}" if paise else "")


def lakh(n) -> str:
    """₹19.53 Lakh, ₹1.85 Crore; whole numbers without decimals (₹25 Lakh)."""
    n = float(n)
    value, unit = (n / 1e7, "Crore") if n >= 1e7 else (n / 1e5, "Lakh")
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"₹{text} {unit}"


def money(n) -> str:
    return inr(n) if float(n) < 1e5 else lakh(n)


def _when(text: str) -> datetime | None:
    for fmt in ("%d-%m-%Y %H:%M", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    return None


def pretty_when(text: str) -> str:
    d = _when(text or "")
    if not d:
        return text or ""
    return f"{d.day} {d:%b %Y}" + (f", {d:%H:%M}" if len(text.strip()) > 10 else "")


def date_status(events: list[dict], now: datetime) -> list[dict]:
    """The template's status column, worked out at the time the page is shown."""
    out = []
    for e in events:
        d, name = _when(e.get("when", "")), e.get("event", "")
        if d is None:
            status = "—"
        elif name == "Published":
            status = "Done" if d <= now else "Open"
        elif name == "Pre-bid meeting":
            status = "Over" if d <= now else "Upcoming"
        elif name == "Bid submission end":
            status = "Closed" if d <= now else "Deadline"
        else:
            status = "Over" if d <= now else "—"
        out.append(dict(e, status=status))
    return out


# ---- facts: GeM's labels over the listing's own --------------------------------------------------

def _facts(tender, pages: list[str]) -> dict:
    """key -> (value, page or None). The listing first, the bid PDF over it."""
    raw = tender.raw_payload if isinstance(tender.raw_payload, dict) else {}
    f: dict = {}

    def put(key, value):
        if value not in (None, "", [], {}):
            f[key] = (value, None)
    put("emd_rs", raw.get("emd_amount"))
    if raw.get("emd_required") is False:
        put("emd_required", False)
    # app/enrich.py has read the "3" of "last 3 Financial Years" as a turnover: a
    # figure under ₹1,000 is not a turnover.
    t = raw.get("min_turnover")
    if isinstance(t, (int, float)) and t >= 1000:
        put("turnover_rs", t)
    put("experience_years", raw.get("min_experience_years"))
    for key in ("mse_relaxation", "startup_relaxation", "bid_type", "contract_period", "ministry", "office",
                "payment_terms"):
        put(key, raw.get(key))
    put("documents", raw.get("required_documents"))
    put("tender_fee_text", raw.get("tender_fee"))
    if tender.estimated_value:
        put("estimated_value", float(tender.estimated_value))
    if tender.published_date:
        put("published", tender.published_date.strftime("%d-%m-%Y"))
    if tender.deadline:
        put("bid_end", tender.deadline.strftime("%d-%m-%Y"))
    for key, fact in (gemfacts.read_pages(pages) if pages else {}).items():
        f[key] = (fact.value, fact.page)
    return f


# The Tender Record's fields (app/ai/record.py) -> this module's fact keys.
_FROM_RECORD = {
    "emd_rs": "emd_rs", "turnover_rs": "turnover_rs", "estimated_value_rs": "estimated_value",
    "validity_days": "validity_days", "experience_years": "experience_years", "epbg_months": "epbg_months",
    "option_clause_pct": "option_clause_pct", "epbg_percent": "epbg_percent", "bid_end": "bid_end",
    "bid_opening": "bid_opening", "prebid": "prebid", "published": "published",
    "contract_period": "contract_period", "bid_type": "bid_type", "evaluation_method": "evaluation_method",
    "local_office_state": "local_presence", "payment_terms": "payment_terms",
    "mse_relaxation": "mse_relaxation", "startup_relaxation": "startup_relaxation",
    "reverse_auction": "reverse_auction", "mse_purchase_preference": "mse_margin",
}
_LABEL = {"bid_end": "Bid end", "bid_opening": "Bid opening", "prebid": "Pre-bid meeting", "emd_rs": "EMD",
          "turnover_rs": "Turnover", "experience_years": "Experience", "estimated_value_rs": "Estimated value",
          "contract_period": "Contract period", "epbg_percent": "Performance security"}
_SCALE = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7, "cr": 1e7}


def _typed(field: str, value: str):
    """A record value (text, as the AI wrote it) in the type this module uses, or None."""
    kind, v = rec.FIELDS[field], str(value).strip()
    if v.lower().startswith("not required"):
        return False
    if kind == "money":
        m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|cr)?\b", v, re.I)
        return float(m.group(1).replace(",", "")) * _SCALE.get((m.group(2) or "").lower(), 1) if m else None
    if kind in ("int", "percent"):
        nums = re.findall(r"\d+(?:\.\d+)?", v)
        if not nums:
            return None
        n = float(nums[-1])
        return int(n) if kind == "int" or n.is_integer() else n
    if kind == "datetime":
        d, t = re.search(r"\d{2}-\d{2}-\d{4}", v), re.search(r"\b\d{2}:\d{2}", v)
        return f"{d.group(0)} {t.group(0)}" if d and t else (d.group(0) if d else None)
    if kind == "date":
        d = re.search(r"\d{2}-\d{2}-\d{4}", v)
        return d.group(0) if d else None
    if kind == "yesno":
        return v.lower().startswith("yes")
    return v


def _with_record(f: dict, record: dict) -> list[dict]:
    """The record's AI facts into `f` where the rules left a gap, or where a corrigendum
    or a prevailing attachment won; returns notes on its conflicts and special conditions."""
    won = {c["field"] for c in record.get("conflicts", []) if c.get("kept") != "bid document"}
    for field, fact in record.get("facts", {}).items():
        key = _FROM_RECORD.get(field)
        if fact.get("how") != "ai" or key is None or (key in f and field not in won):
            continue
        value, page = _typed(field, fact["value"]), fact.get("page")
        if value is None:
            continue
        if field == "emd_rs" and value is False:
            f.pop("emd_rs", None)
            f["emd_required"] = (False, page)
        elif field == "epbg_percent" and value is False:
            f.pop("epbg_percent", None)
            f["epbg_required"] = (False, page)
        elif field == "mse_purchase_preference":
            f["mse_preference"] = (value is not False, page)
            if value is not False:
                f["mse_margin"] = (int(value), page)
        elif field in ("mse_relaxation", "startup_relaxation"):
            f[key] = ("Yes" if value else "No", page)
            if field == "mse_relaxation" and value and "complete" in str(fact["value"]).lower():
                f["mse_relaxation_full"] = (True, page)
        else:
            f[key] = (value, page)
    def said(v):
        return ("Yes" if v else "No") if isinstance(v, bool) else v
    notes = []
    for c in record.get("conflicts", []):
        b, o = c["bid_document"], c["other"]
        label = _LABEL.get(c["field"], c["field"].replace("_", " ").capitalize())
        kept = {"corrigendum": "the corrigendum is newer and is used",
                "attachment": f"{o['file']} says it prevails and is used"}.get(c.get("why"),
                                                                               "the bid document's value is used")
        notes.append({"text": f"{label}: the bid document says {said(b['value'])}, {o['file']} says {said(o['value'])}; {kept}.",
                      "pages": sorted({p for p in (b.get("page"), o.get("page")) if p})})
    sc = record.get("facts", {}).get("special_conditions")
    if sc and sc.get("how") == "ai":
        notes.append({"text": f"Buyer's conditions: {sc['value']}.",
                      "pages": sorted({sc.get("page"), *sc.get("pages", [])} - {None})})
    return notes


def _v(f, key, default=None):
    return f[key][0] if key in f else default


def _pages(f, *keys) -> list[int]:
    return sorted({f[k][1] for k in keys if k in f and f[k][1]})


def _join(*parts) -> str:
    return " · ".join(str(p) for p in parts if p not in (None, "", []))


def _relax(f, key) -> str:
    v = str(_v(f, key, "")).lower()
    return "Relaxed" if v.startswith("yes") else "Not relaxed" if v.startswith("no") else "Not stated"


def _count(n: int, label: str) -> str:
    """3 Unarmed Security Guards; 8 Housekeeping, Skilled; 2 Unskilled staff."""
    if n != 1 and "," not in label and re.search(r"[A-Za-z]$", label) and not re.search(
            r"(?:s|staff|personnel|manpower|work|service)$", label, re.I):
        label += "s"
    return f"{n} {label}"


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0].rstrip(" ,;-") + "…"


def _row(label, value, pages=None, **extra) -> dict:
    return {"label": label, "value": value or "Not stated in the bid document", "pages": pages or [], **extra}


def _rules(tender, f: dict, source_name: str, documents: str) -> dict:
    gem = "bid_no" in f
    ref = _v(f, "bid_no") or tender.external_ref
    est, emd = _v(f, "estimated_value"), _v(f, "emd_rs")
    emd_needed = _v(f, "emd_required", True if emd else None)
    mse, startup = _relax(f, "mse_relaxation"), _relax(f, "startup_relaxation")
    office = _v(f, "office") or tender.organization
    org = _v(f, "organisation")

    if emd_needed is False:
        emd_text, emd_box = "Not required", "No EMD"
    elif emd:
        emd_text = _join(inr(emd), f"online through {_v(f, 'emd_bank')} or a surety bond" if gem else "",
                         "MSE makers / service providers can be exempt (Udyam)" if gem else "")
        emd_box = inr(emd)
    else:
        emd_text, emd_box = "", "Not stated"
    if _v(f, "epbg_required") is False:
        security = "Not required (ePBG: No)"
    elif _v(f, "epbg_percent"):
        security = _join(f"{_v(f, 'epbg_percent'):g}% of contract value",
                         f"{_v(f, 'epbg_months')} months" if _v(f, "epbg_months") else "")
    else:
        security = ""
    fee = "None (GeM bids carry no tender fee)" if gem else str(_v(f, "tender_fee_text", ""))
    method = _v(f, "evaluation_method", "")
    bid_system = _join(_v(f, "bid_type"), f"L1, {method.lower()}" if method else "",
                       ("reverse auction: yes" if _v(f, "reverse_auction") else "reverse auction: no")
                       if "reverse_auction" in f else "",
                       f"bid validity {_v(f, 'validity_days')} days" if _v(f, "validity_days") else "")

    experience = ""
    if _v(f, "experience_years"):
        n = int(_v(f, "experience_years"))
        experience = f"{n} year{'s' if n != 1 else ''} of similar service (to March before bid opening)"
    if _v(f, "similar_experience") and est:
        experience = _join(experience, "similar works in the last 3 FYs: 3 of ≥ " + lakh(est * 0.4)
                           + ", or 2 of ≥ " + lakh(est * 0.5) + ", or 1 of ≥ " + lakh(est * 0.8))
    turnover = ""
    if _v(f, "turnover_rs"):
        check = str(_v(f, "turnover_check", ""))
        turnover = _join(f"{lakh(_v(f, 'turnover_rs'))} average of the last 3 FYs",
                         "GeM verified" if check.lower().startswith("gem") else check[:80])
    margin = _v(f, "mse_margin")
    docs = _v(f, "documents") or []
    other = _join(", ".join(docs[:8]) if docs else "",
                  f"office in {_v(f, 'local_presence')}" if _v(f, "local_presence") else "")
    relaxed = "Relaxed" in (mse, startup)

    items = _v(f, "items") or []
    if items:
        first = items[0]
        what = _count(first["qty"], first["label"]) + (f" + {len(items) - 1} more" if len(items) > 1 else "")
        title = " – ".join(x for x in (first["category"], what, office, _v(f, "contract_period")) if x)
        work_row = "; ".join(f"{i['qty']} × {i['label']}" for i in items)
    else:
        # A goods bid has no item headings: its item category says what is bought, and
        # the organisation says who (GeM's "Office Name" is often only a state).
        what = re.sub(r"\s+,\s*", ", ", _short(_v(f, "item_category") or "", 110)) or tender.title
        title = " – ".join(x for x in (what, org or office, _v(f, "contract_period")) if x)
        work_row = _short(_v(f, "item_category") or tender.title or "", 170)
    syn = {
        "version": SYNOPSIS_VERSION, "tender_id": tender.id, "ref": ref, "portal": source_name,
        "documents": documents, "ai": False, "model": "",
        "title": title,
        "subtitle": _join(_v(f, "ministry"), _v(f, "department"), org, tender.external_ref
                          if tender.external_ref != ref else "", f"Portal: {source_name}"),
        "boxes": [
            {"value": lakh(est) if est else "Not stated",
             "label": "Estimated bid value" + (f" ({_join('incl. taxes' if gem else '', _v(f, 'contract_period'))})"
                                               .replace(" · ", ", ") if gem or _v(f, "contract_period") else "")},
            {"value": emd_box, "label": ("EMD – only MSE service providers exempt" if gem and emd and emd_needed
                                         else "EMD" if emd_needed is not False else "No EMD to pay")},
            {"value": pretty_when(_v(f, "bid_end", "")) or "Not stated", "label": "Bid end date"},
            {"value": ("MSE: fully relaxed" if mse == "Relaxed" and _v(f, "mse_relaxation_full") else
                       {"Relaxed": "MSE: relaxed", "Not relaxed": "MSE: no relaxation"}.get(mse, "MSE: not stated")),
             "label": {"Relaxed": "Experience + turnover", "Not relaxed": "Experience + turnover apply to all"}
             .get(mse, "MSME relaxation")},
        ],
        "requirement_title": "",
        "_mse": mse, "_office": office or "", "_period": _v(f, "contract_period") or "", "_items": bool(items),
        "glance": [
            _row("Tender ID / Ref.", _join(ref, tender.external_ref if tender.external_ref != ref else ""),
                 _pages(f, "bid_no")),
            _row("Buyer", _join(office, org if org and org not in (office or "") else ""),
                 _pages(f, "office", "organisation")),
            _row("Work / Service", work_row, _pages(f, "items", "item_category")),
            _row("Contract", _join(_v(f, "contract_period"), f"option clause ±{_v(f, 'option_clause_pct')}%"
                                   if _v(f, "option_clause_pct") else ""),
                 _pages(f, "contract_period", "option_clause_pct")),
            _row("Bid system", bid_system, _pages(f, "bid_type", "evaluation_method", "reverse_auction")),
            _row("Tender fee", fee),
            _row("EMD", emd_text, _pages(f, "emd_rs", "emd_required")),
            _row("Performance security", security, _pages(f, "epbg_percent", "epbg_required")),
        ],
        "requirements": [],
        "dates": [
            {"event": "Published", "when": _v(f, "published", ""), "pages": _pages(f, "published")},
            {"event": "Pre-bid meeting", "when": _v(f, "prebid", "") or "NA", "pages": _pages(f, "prebid")},
            {"event": "Bid submission end", "when": _v(f, "bid_end", ""), "pages": _pages(f, "bid_end")},
            {"event": "Bid opening (technical)", "when": _v(f, "bid_opening", ""),
             "pages": _pages(f, "bid_opening")},
            {"event": "Price bid opening", "when": "To be informed" if "Two" in str(_v(f, "bid_type", ""))
             else ("With the technical bid" if "Single" in str(_v(f, "bid_type", "")) else ""), "pages": []},
        ],
        "rates": ([_row("Estimated value", _join(inr(est), "inclusive of all taxes" if gem else ""),
                        _pages(f, "estimated_value"))] if est else []),
        "eligibility": [
            _row("Experience", experience, _pages(f, "experience_years", "similar_experience"),
                 mse=mse if experience else "Not asked"),
            _row("Turnover", turnover, _pages(f, "turnover_rs"), mse=mse if turnover else "Not asked"),
            _row("EMD", inr(emd) if emd else ("No EMD" if emd_needed is False else ""), _pages(f, "emd_rs"),
                 mse="Exempt – Udyam makers / service providers, not traders" if gem and emd
                 else ("—" if emd_needed is False else "Not stated")),
            _row("Tender fee", fee, mse="—" if gem else "Not stated"),
            _row("Purchase preference", f"L1 + {margin}%" if _v(f, "mse_preference") and margin else
                 ("NA" if _v(f, "mse_preference") is False else ""), _pages(f, "mse_preference"),
                 mse="Yes" if _v(f, "mse_preference") else ("No" if "mse_preference" in f else "Not stated")),
            _row("Who qualifies", "Micro / Small (Udyam) · DPIIT Startup" if gem else "",
                 mse="Upload Udyam / DPIIT proof with the bid" if relaxed else "Not stated"),
            _row("Other mandatory", other, _pages(f, "documents", "local_presence"), mse="Mandatory for all"),
        ],
        "evaluation": {"rows": [], "qualifying": "",
                       "none": "Not marks-based: the lowest price (L1) among the qualified bids wins."
                       if gem and method else ""},
        "scope": [], "penalties": [],
        "suits": [], "notes": [],
    }
    suits = []
    if relaxed:
        suits.append("MSEs and startups: the experience and turnover criteria are relaxed.")
    if emd_needed is False:
        suits.append("No EMD to block.")
    elif emd and gem:
        suits.append(f"EMD of {inr(emd)}, waived for Udyam-registered makers and service providers.")
    if est and est < 50e5:
        suits.append(f"A small contract ({lakh(est)}) within reach of small firms.")
    if _v(f, "local_presence"):
        suits.append(f"Firms with an office in {_v(f, 'local_presence')}.")
    notes = []
    if _v(f, "bid_end"):
        notes.append("Bid closes " + pretty_when(_v(f, "bid_end"))
                     + (f"; pre-bid meeting {pretty_when(_v(f, 'prebid'))}" if _v(f, "prebid") else "") + ".")
    if relaxed:
        notes.append("Upload the Udyam or DPIIT certificate to claim the relaxation and the EMD exemption.")
    check = str(_v(f, "turnover_check", "")).lower()
    if check.startswith("gem"):
        notes.append("Turnover is checked from your GeM profile: keep its financial data up to date.")
    elif check:
        notes.append("The buyer checks turnover during evaluation: upload audited statements or a CA certificate.")
    if _v(f, "option_clause_pct"):
        notes.append(f"The buyer can change quantity or duration by up to {_v(f, 'option_clause_pct')}%.")
    syn["suits"] = [{"text": s, "pages": []} for s in suits[:CAPS["suits"]]]
    syn["notes"] = [{"text": s, "pages": []} for s in notes[:CAPS["notes"]]]
    return syn


# ---- the one AI call -------------------------------------------------------------------------------

_STR = {"type": "string"}
_PAIR = lambda a, b: {"type": "array", "items": {"type": "object", "properties": {a: _STR, b: _STR},  # noqa: E731
                                                  "required": [a, b]}}
SCHEMA = {
    "type": "object",
    "properties": {
        "work_name": _STR, "quantity": _STR, "location": _STR, "buyer_short": _STR, "buyer_address": _STR,
        "requirement_title": _STR, "extra_eligibility": _PAIR("criterion", "requirement"),
        "contract_terms": _STR, "performance_terms": _STR, "tender_fee": _STR, "prebid": _STR,
        "price_bid_opening": _STR, "experience_detail": _STR,
        "requirements": _PAIR("item", "requirement"),
        "rates": _PAIR("item", "amount"),
        "evaluation": {"type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {
                "parameter": _STR, "basis": _STR, "min": _STR, "max": _STR}, "required": ["parameter", "basis"]}},
            "qualifying": _STR}},
        "scope": {"type": "array", "items": _STR},
        "penalties": _PAIR("default", "penalty"),
        "suits": {"type": "array", "items": _STR},
        "watch": {"type": "array", "items": _STR},
    },
}

SYSTEM = """You fill in parts of a one-page Indian government tender synopsis for bidders.

Rules:
1. Use only the numbered SOURCES. Never use outside knowledge, never guess.
2. After every fact put the source number in square brackets, like [3].
3. Leave a field empty ("" or []) when the sources do not say it.
4. Do not repeat what KNOWN FACTS already says. Add only what is new.
5. Keep each value short: one line, at most 25 words. Plain English, no markdown.
6. Never write a person's name, an email address or a phone number.
7. requirements: what is to be supplied or done (profile, model, capacity, standard, hours,
   quantity per site, accessories, support), one row each, at most 8.
8. rates: rates and charges beyond the estimated value (wages, per-unit or per-km rates,
   escalation clauses), at most 5.
9. evaluation: only if bids are scored by marks (QCBS / technical marks); else empty.
10. scope: who bears which costs, staff conditions, reporting, payment cycle, special clauses,
    at most 6 points. penalties: each default and its penalty, and the maximum cap, at most 6.
11. suits: which kind of bidder this fits and why, at most 2. watch: risks and conflicts a
    bidder could miss (for example the buyer's terms adding to GeM's), at most 4.
12. The title is built from work_name – quantity – buyer_short. Together they must tell a
    reader at once what is being bought, how much, and for whom. work_name is the plain name
    of the work, not GeM's category code. quantity gives the count and the key specification.
    buyer_short is the buying office and its city, without the full address.
13. requirement_title names the requirement table for this tender ("Vehicle requirement",
    "Guard requirement", "Equipment specification").
14. extra_eligibility: conditions a bidder must meet beyond experience, turnover and EMD
    (own asset, solvency, local office, licence, registration), at most 4.
15. Each field holds only its own kind of fact, or stays empty:
    contract_terms: the contract period, extension, renewal, option clause, termination;
    performance_terms: the performance security / PBG (amount, validity, when to submit);
    experience_detail: the experience asked (years, similar works), never relaxations;
    payment terms, delivery and warranty go in scope, not in those fields.
16. Copy every number, amount, number of days and date exactly as the source writes it.
    If two places in the sources differ, give both and put the conflict in watch.
17. Ignore GeM's search strings (GeMARPTS, "Searched Strings") and GeM's standard text.

Example of the style wanted (a taxi hiring bid):
work_name "Monthly Taxi Hiring"; quantity "3 AC Sedans (1500 km × 260 hrs, Local)";
buyer_short "Department of Telecommunications, MP LSA, Bhopal"; requirement_title "Vehicle requirement";
requirements: {"item": "Models", "requirement": "Maruti Dzire, Ciaz, Ertiga, Honda City, Hyundai Verna [4]"},
{"item": "Model / km", "requirement": "2025 or 2026, up to 25,000 km, AC, white, no accident history [4]"};
extra_eligibility: {"criterion": "Own vehicle", "requirement": "At least 1 taxi sedan in the firm's name – RC,
insurance, fitness, permit [6]"}; penalties: {"default": "Late reporting", "penalty": "₹100 per day [7]"};
watch: "Solvency of about ₹5 lakh or a net-worth certificate is still needed [6]."
Answer with JSON only."""

_KEYWORDS = re.compile(
    r"scope|specification|eligib|experience|turnover|penalt|liquidated|deduction|evaluation|marks|"
    r"payment|performance security|security deposit|tender fee|pre-?bid|rate|escalation|price variation|"
    r"wage|duty|deploy|terms and conditions|atc|certificate|licen[cs]e|registration", re.I)


def _select(chunks: list[Chunk], budget: int) -> list[Chunk]:
    """All of the document when it fits the budget; else the chunks with the most
    section words, kept in document order. No embeddings: this costs nothing."""
    details = [c for c in chunks if not c.page]
    doc = [c for c in chunks if c.page]
    if sum(len(c.text.split()) for c in doc) <= budget:
        return details + doc
    ranked = sorted(range(len(doc)), key=lambda i: (-len(_KEYWORDS.findall(doc[i].text)), i))
    keep, used = set(), 0
    for i in ranked:
        n = len(doc[i].text.split())
        if used + n > budget:
            continue
        keep.add(i)
        used += n
    return details + [doc[i] for i in sorted(keep)]


def _known(syn: dict) -> str:
    lines = [f"{r['label']}: {r['value']}" for r in syn["glance"] if not r["value"].startswith("Not stated")]
    lines += [f"{r['label']}: {r['value']}" for r in syn["eligibility"] if not r["value"].startswith("Not stated")]
    lines += [f"{d['event']}: {d['when']}" for d in syn["dates"] if d["when"]]
    return "\n".join(lines)


def _prompt(syn: dict, sources: list[Chunk]) -> str:
    body = "\n\n".join(f"[{n}] ({c.cite})\n{c.text}" for n, c in enumerate(sources, 1))
    return f"KNOWN FACTS (already on the synopsis):\n{_known(syn)}\n\nSOURCES:\n{body}"


def _parse(text: str) -> dict | None:
    """The AI's JSON if it has the expected shape, else None (and the rules' synopsis stands)."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    try:
        data = json.loads(t)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    for key, spec in SCHEMA["properties"].items():
        if key not in data:
            continue
        v = data[key]
        if spec.get("type") == "string" and not isinstance(v, str):
            return None
        if spec.get("type") == "array":
            if not isinstance(v, list):
                return None
            item = spec["items"]
            if item.get("type") == "string" and not all(isinstance(x, str) for x in v):
                return None
            if item.get("type") == "object" and not all(
                    isinstance(x, dict) and all(isinstance(x.get(k, ""), str) for k in item["properties"])
                    for x in v):
                return None
        if spec.get("type") == "object":
            if not isinstance(v, dict) or not isinstance(v.get("rows", []), list) \
                    or not isinstance(v.get("qualifying", ""), str):
                return None
            if not all(isinstance(r, dict) and all(isinstance(r.get(k, ""), str) for k in
                                                   ("parameter", "basis", "min", "max")) for r in v.get("rows", [])):
                return None
    return data


def _cited(text: str, sources: list[Chunk]) -> tuple[str, list[int]]:
    pages = set()
    for m in _CITE.finditer(text or ""):
        for n in re.findall(r"\d+", m.group(1)):
            i = int(n)
            if 1 <= i <= len(sources) and sources[i - 1].page:
                pages.add(sources[i - 1].page)
    clean = re.sub(r"\s+([.,;:])", r"\1", _CITE.sub("", text or ""))
    clean = re.sub(r",{2,}", ",", clean)
    clean = re.sub(r"[,;]+\s*(?=[.;]|$)", "", clean).strip()
    return clean, sorted(pages)


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    out = set()
    for n in _NUMBER.findall(text or ""):
        n = n.replace(",", "").rstrip(".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        if len(n) >= 2 or "." in n:
            out.add(n)
    return out


def _grounded(text: str, allowed: set[str]) -> bool:
    """Every number of two or more digits the AI wrote is one the sources contain:
    an amount, a count of days, a percentage it made up drops the line."""
    return _numbers(text) <= allowed


_GATES = {
    "contract_terms": re.compile(r"extend|extension|renew|terminat|notice|period|option|duration|month|year", re.I),
    "performance_terms": re.compile(r"security|guarantee|\bpbg\b|\bbg\b|deposit", re.I),
    "experience_detail": re.compile(r"experience|similar|work|order|year", re.I),
}
_NOT = {"experience_detail": re.compile(r"relax|exempt", re.I),
        "performance_terms": re.compile(r"warranty|delivery|payment|option clause|rfid", re.I),
        "contract_terms": re.compile(r"payment|warranty|tred", re.I)}


def _merge(syn: dict, data: dict, sources: list[Chunk], known: str = "") -> None:
    """The AI's fields into the rules' synopsis. A rule fact is never replaced, a
    field only takes its own kind of fact, and a line with a number the sources do
    not contain is dropped."""
    allowed = _numbers(known) | _numbers(" ".join(c.text for c in sources))
    dropped = []

    def cited(text):
        clean, pages = _cited(text, sources)
        if clean and not _grounded(clean, allowed):
            dropped.append(clean[:60])
            return "", []
        return clean, pages

    def txt(key):
        value, pages = cited(str(data.get(key) or ""))
        if value and key in _GATES and (not _GATES[key].search(value) or _NOT[key].search(value)):
            dropped.append(f"{key}: {value[:40]}")
            return "", []
        return value, pages

    glance = {r["label"]: r for r in syn["glance"]}

    def fill(row, *keys, append=False):
        for key in keys:
            value, pages = txt(key)
            if not value:
                continue
            if row["value"].startswith("Not stated"):
                row["value"], row["pages"] = value, pages
            elif append and value.lower() not in row["value"].lower() and not row["value"].startswith("Not required"):
                row["value"] = _join(row["value"], value)
                row["pages"] = sorted(set(row["pages"]) | set(pages))
    work, wp = txt("work_name")
    qty, _ = txt("quantity")
    place, _ = txt("location")
    buyer, _ = txt("buyer_short")
    if work:
        if glance["Work / Service"]["value"].startswith("Not stated") or not syn.get("_items"):
            glance["Work / Service"]["value"] = _join(work, qty, place)
        glance["Work / Service"]["pages"] = sorted(set(glance["Work / Service"]["pages"]) | set(wp))
        syn["title"] = " – ".join(x for x in (work, qty, buyer or syn.get("_office") or place,
                                             syn.get("_period")) if x)
    syn["requirement_title"] = txt("requirement_title")[0][:60]
    fill(glance["Buyer"], "buyer_address", append=True)
    fill(glance["Contract"], "contract_terms", append=True)
    fill(glance["Tender fee"], "tender_fee")
    fill(glance["Performance security"], "performance_terms", append=True)
    elig = {r["label"]: r for r in syn["eligibility"]}
    fill(elig["Experience"], "experience_detail")
    for label in ("Experience", "Turnover"):
        if not elig[label]["value"].startswith("Not stated") and elig[label]["mse"] == "Not asked":
            elig[label]["mse"] = syn.get("_mse", "Not stated")
    if elig["Tender fee"]["value"].startswith("Not stated"):
        elig["Tender fee"].update(value=glance["Tender fee"]["value"], pages=glance["Tender fee"]["pages"])
    dates = {d["event"]: d for d in syn["dates"]}
    for event, key in (("Pre-bid meeting", "prebid"), ("Price bid opening", "price_bid_opening")):
        value, pages = txt(key)
        if value and dates[event]["when"] in ("", "NA", "To be informed"):
            dates[event].update(when=value, pages=pages)

    def pairs(key, a, b, label_key="label"):
        out = []
        for x in data.get(key) or []:
            left, p1 = cited(x.get(a, ""))
            right, p2 = cited(x.get(b, ""))
            if left and right:
                out.append({label_key: left, "value": right, "pages": sorted(set(p1) | set(p2))})
        return out
    syn["requirements"] = pairs("requirements", "item", "requirement")[:CAPS["requirements"]]
    extra = pairs("extra_eligibility", "criterion", "requirement")[:4]
    syn["eligibility"] += [dict(r, mse="Mandatory for all") for r in extra]
    syn["rates"] = (syn["rates"] + pairs("rates", "item", "amount"))[:CAPS["rates"]]
    syn["penalties"] = pairs("penalties", "default", "penalty")[:CAPS["penalties"]]
    ev = data.get("evaluation") or {}
    rows = []
    for r in ev.get("rows") or []:
        p, pages = cited(r.get("parameter", ""))
        b, pages2 = cited(r.get("basis", ""))
        if p:
            rows.append({"parameter": p, "basis": b, "min": r.get("min", ""), "max": r.get("max", ""),
                         "pages": sorted(set(pages) | set(pages2))})
    if rows:
        syn["evaluation"].update(rows=rows[:CAPS["evaluation"]], none="",
                                 qualifying=_cited(ev.get("qualifying", ""), sources)[0])

    def points(key):
        out = []
        for x in data.get(key) or []:
            text, pages = cited(x)
            if text and not any(text.lower() == o["text"].lower() for o in out):
                out.append({"text": text, "pages": pages})
        return out
    syn["scope"] = points("scope")[:CAPS["scope"]]
    syn["suits"] = (syn["suits"] + points("suits"))[:CAPS["suits"]]
    syn["notes"] = (syn["notes"] + points("watch"))[:CAPS["notes"]]
    if dropped:
        log.info("synopsis: %d AI lines dropped (wrong field or a number not in the sources)", len(dropped))


def _scrub(value):
    """Every string: no emails or phone numbers, no leftover [n], at most MAX_TEXT long."""
    if isinstance(value, dict):
        return {k: (_scrub(v) if k not in ("pages", "version", "tender_id") else v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, str):
        s = scrub_personal(value)
        s = re.sub(r"\[[^\]]*(?:removed|redacted)[^\]]*\]", "", s, flags=re.I) if s != value else s
        s = re.sub(r"[ ,;]*\(\s*\)", "", s)
        s = re.sub(r"\s{2,}", " ", s).strip(" ,;")
        return s if len(s) <= MAX_TEXT else s[:MAX_TEXT].rsplit(" ", 1)[0] + "…"
    return value


# ---- made once per tender ------------------------------------------------------------------------

def _stamp(tender, cfg: Settings) -> str:
    raw = json.dumps([SYNOPSIS_VERSION, _model(cfg), cfg.fast_model, cfg.enabled, cfg.chunk_words, details_text(tender),
                      str(tender.document_url or ""), str(tender.last_updated_at or "")], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _key(tender_id) -> str:
    return f"ai/synopsis/v1/{int(tender_id)}.json"


def _old(blobs, tender_id) -> dict | None:
    try:
        raw = blobs.get(_key(tender_id))
        return json.loads(raw) if raw else None
    except Exception:                            # noqa: BLE001 -- unreadable: start counting again
        return None


def cached(tender, *, blobs=None, cfg: Settings | None = None) -> dict | None:
    """The kept synopsis if it is still current, without downloading anything."""
    blobs = blobs if blobs is not None else default_blobs()
    try:
        raw = blobs.get(_key(tender.id))
        d = json.loads(raw) if raw else None
    except Exception as exc:                     # noqa: BLE001 -- unreadable is a miss
        log.warning("ai synopsis %s unreadable: %s", tender.id, exc.__class__.__name__)
        return None
    cfg = cfg or current_settings()
    if not isinstance(d, dict) or d.get("stamp") != _stamp(tender, cfg) or kept_is_stale(d, cfg):
        return None
    return d.get("synopsis")


def make(tender, *, source_name: str, cfg: Settings | None = None, generator=None, blobs=None,
         pdf: bytes | None = None, fetch_pdf: bool = True, on_spend=None, now: datetime | None = None) -> dict:
    """The synopsis of `tender`, from the cache or made now. The caller decides who
    may see which tender first; `on_spend` (the daily limits) runs just before the
    AI call and may raise LimitReached."""
    cfg = cfg or current_settings()
    blobs = blobs if blobs is not None else default_blobs()
    hit = cached(tender, blobs=blobs, cfg=cfg)
    if hit is not None:
        return hit
    docs, documents, files = load_documents(tender, cfg, pdf, fetch_pdf)
    # GeM's form facts come from the bid document; every document feeds the AI part.
    pages = docs[0].pages if docs and docs[0].name == DOCUMENT else []
    f = _facts(tender, pages)
    details = details_text(tender)
    chunks = chunk_documents(details, docs, words=cfg.chunk_words, overlap=cfg.chunk_overlap)
    wanted_ai = cfg.enabled and any(c.page for c in chunks)
    spent = []

    def spend_once():                       # the record's call and this one count as one synopsis
        if not spent:
            spent.append(1)
            if on_spend is not None:
                on_spend()
    if wanted_ai:
        # The smart model reading a whole bid can take a while: 90 s (Vercel allows 300).
        generator = generator or GeminiGenerator(cfg.api_key, thinking=cfg.thinking, timeout=max(cfg.timeout, 90))
    # The Tender Record (kept, so made once): rules, then the AI's grounded facts and
    # conflicts. Only its AI facts are new here; a failure leaves the rules as they were.
    try:
        record = rec.build(tender, cfg=cfg, generator=generator, blobs=blobs,          # it checks the key itself
                           docs=docs, files=files, on_spend=spend_once)
        record_notes = _with_record(f, record)
    except RagError:
        raise                                # a daily limit: nothing is spent
    except Exception as exc:                 # noqa: BLE001 -- the synopsis goes on without it
        log.warning("synopsis %s: the record failed: %s", tender.id, exc.__class__.__name__)
        record_notes = []
    syn = _rules(tender, f, source_name, documents)
    syn["notes"] = (record_notes + syn["notes"])[:CAPS["notes"]]
    if wanted_ai:
        spend_once()
        sources = _select(chunks, _budget())
        prompt = _prompt(syn, sources)
        # The smart model writes it (made once per tender, accuracy first); the fast
        # one tries once when it is overloaded (503 "high demand", 429, a timeout). Not on a 400.
        model, backup = _model(cfg), cfg.fast_model
        try:
            try:
                got = generator.generate(model, SYSTEM, prompt, cfg.max_answer_tokens, json_schema=SCHEMA)
            except GeminiError as exc:
                if not _BUSY.search(str(exc)) or backup == model:
                    raise
                log.warning("synopsis %s: %s busy, trying %s", tender.id, model, backup)
                got = generator.generate(backup, SYSTEM, prompt, cfg.max_answer_tokens, json_schema=SCHEMA)
            data = _parse(got.text)
            if data is None:
                log.warning("ai synopsis %s: the AI's JSON had the wrong shape", tender.id)
                syn["ai_error"] = "the AI's answer was not in the expected shape"
            else:
                _merge(syn, data, sources, _known(syn))
                syn.update(ai=True, model=got.model)
            log.info("%s", json.dumps({"event": "ai.synopsis", "tender_id": tender.id, "model": got.model,
                                       "ok": data is not None, "sources": len(sources),
                                       "tokens_in": got.tokens_in, "tokens_out": got.tokens_out}))
        except GeminiError as exc:
            log.warning("synopsis %s: %s", tender.id, exc)
            syn["ai_error"] = str(exc)[:200]
    syn = {k: v for k, v in syn.items() if not k.startswith("_")}
    syn = json.loads(json.dumps(_scrub(syn), ensure_ascii=False))
    if syn["ai"] or not wanted_ai:
        try:
            stamp = _stamp(tender, cfg)
            meta = keep_meta(_old(blobs, tender.id), stamp, files, documents)
            blobs.put(_key(tender.id), json.dumps({"stamp": stamp, "synopsis": syn, **meta},
                                                  ensure_ascii=False).encode())
        except Exception as exc:                 # noqa: BLE001 -- the synopsis still goes out
            log.warning("ai synopsis %s not saved: %s", tender.id, exc.__class__.__name__)
    return syn


def _model(cfg: Settings) -> str:
    return (os.getenv("AI_SYNOPSIS_MODEL") or "").strip() or cfg.smart_model


def _budget() -> int:
    try:
        return max(500, min(20000, int(os.getenv("AI_SYNOPSIS_WORDS", "6000"))))
    except ValueError:
        return 6000


# ---- the page -------------------------------------------------------------------------------------

_env = Environment(loader=FileSystemLoader(_ROOT / "templates"), autoescape=select_autoescape(["html"]))
_env.filters["when"] = pretty_when


def _now_ist() -> datetime:
    from datetime import timezone, timedelta
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).replace(tzinfo=None)


def render(syn: dict, *, now: datetime | None = None, stylesheet: str | None = None,
           script: str | None = None) -> str:
    """The synopsis as an A4 page in the template's layout. With `stylesheet`, linked
    (the site, whose CSP drops inline styles); without, inlined (a file to open).
    With `script` (the site), a "Save as PDF / Print" button that script runs."""
    css = None if stylesheet else (_ROOT / "static" / "css" / "synopsis.css").read_text(encoding="utf-8")
    return _env.get_template("synopsis.html").render(
        s=syn, dates=date_status(syn["dates"], now or _now_ist()), stylesheet=stylesheet, css=css,
        script=script)


def render_part(syn: dict, *, now: datetime | None = None) -> str:
    """The synopsis alone, without a page around it: the tender page shows it in its
    AI Analysis tab (static/css/ai.css styles it there). Autoescaped like the page."""
    return _env.get_template("_synopsis_body.html").render(
        s=syn, dates=date_status(syn["dates"], now or _now_ist()))
