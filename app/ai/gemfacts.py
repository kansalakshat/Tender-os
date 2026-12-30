"""Facts from a GeM bid PDF, read by rules: free, exact, and each with its page.

Every GeM bid document prints the same labels ("EMD Amount", "Type of Bid", ...) in
the same order, so a pattern per label reads them without any AI. A value that is
not printed is left out, never guessed: a missing turnover stays missing (the old
reader in app/bidpdf.py took the "3" of "For the last 3 Financial Years" as the
turnover; this one reads the figure and its unit, or nothing).

The text is app.bidpdf._clean's flattening, where " /" separates a label's value from
the next label. Values that look like contacts are dropped (rule #7).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..bidpdf import _clean as _flatten

_GEM_BID = re.compile(r"GEM/\d{4}/[BR]/\d+")
_CONTACT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\b\d{10}\b")
_END = r"(?=\s/|\s\d{1,2} / \d{1,2}\b|$)"          # the next label, a page footer, or the end
_DATE_TIME = r"(\d{2}-\d{2}-\d{4})\s+(\d{2}:\d{2})"
_UNITS = {"lakh": 100_000, "lac": 100_000, "lakhs": 100_000, "crore": 10_000_000, "cr": 10_000_000}


@dataclass(frozen=True)
class Fact:
    value: object
    page: int


def read_pages(raw_pages: list[str]) -> dict[str, Fact]:
    """From the PDF's page texts as read (Hindi halves and all)."""
    return read([_flatten(p) for p in raw_pages])


def _yes(s: str) -> bool:
    return s.strip().lower() == "yes"


def _int(s: str) -> int:
    return int(s.replace(",", ""))


def _period(s: str) -> str:
    def unit(m):
        n, u = int(m.group(1)), m.group(2)
        return f"{n} {u}{'s' if n != 1 else ''}"
    s = re.sub(r"(\d+)\s+(Year|Month|Day|Week)\s*s?\b", unit, s)
    return re.sub(r"\s+", " ", s).strip()


def _docs(s: str) -> list[str]:
    out = []
    for d in s.split(","):
        d = re.sub(r"\s*\(?\s*Requested in ATC\s*\)?", " (Requested in ATC)", d.strip(" .*"))
        if 2 < len(d) <= 80:
            out.append(d.strip())
    return out[:20]


def read(pages: list[str]) -> dict[str, Fact]:
    """Flattened page texts -> facts. Empty for a document that is not a GeM bid."""
    if not any(_GEM_BID.search(p) for p in pages[:3]):
        return {}
    starts, parts, pos = [], [], 0
    for p in pages:
        starts.append(pos)
        parts.append(p)
        pos += len(p) + 1
    text = " ".join(parts)

    def page_of(i: int) -> int:
        n = 0
        while n + 1 < len(starts) and starts[n + 1] <= i:
            n += 1
        return n + 1

    out: dict[str, Fact] = {}

    def put(key, pattern, conv=lambda m: m.group(1).strip(), flags=re.I):
        if key in out:
            return
        m = re.search(pattern, text, flags)
        if not m:
            return
        try:
            value = conv(m)
        except (ValueError, KeyError, IndexError):
            return
        if value in (None, "", []):
            return
        if isinstance(value, str):
            value = value[:300].strip()
            if _CONTACT.search(value):
                return
        out[key] = Fact(value, page_of(m.start()))

    text_value = r"\s*:?\s*(.+?)" + _END
    put("bid_no", r"Bid Number\s*:?\s*(GEM/\d{4}/[BR]/\d+)")
    put("published", r"Dated\s*:\s*(\d{2}-\d{2}-\d{4})")
    put("bid_end", r"Bid End Date/Time\s*" + _DATE_TIME, lambda m: f"{m.group(1)} {m.group(2)}")
    put("bid_opening", r"Bid Opening Date/Time\s*" + _DATE_TIME, lambda m: f"{m.group(1)} {m.group(2)}")
    put("validity_days", r"Bid Offer Validity\s*\(?From End Date\)?\s*(\d{1,4})\s*\(?\s*Days",
        lambda m: int(m.group(1)))
    put("ministry", r"Ministry/State Name" + text_value)
    put("department", r"Department Name" + text_value)
    put("organisation", r"Organisation Name" + text_value)
    put("office", r"Office Name" + text_value)
    put("item_category", r"Item Category" + text_value,
        lambda m: re.split(r"\s*GeMARPTS", m.group(1))[0].strip(" ,"))
    put("contract_period", r"Contract Period" + text_value, lambda m: _period(m.group(1)))
    put("quantity", r"Total Quantity\s*:?\s*(\d[\d,]*)", lambda m: _int(m.group(1)))

    def turnover(m):
        n, unit = float(m.group(1).replace(",", "")), (m.group(2) or "").lower()
        if unit:
            return round(n * _UNITS[unit])
        return round(n) if n >= 1000 else None
    # "(For the last 3 Financial Years)" on most bids, "For 3 Years" on some.
    turnover_re = (r"Minimum Average Annual Turnover of the bidder\s*\(?\s*For (?:the last )?3 (?:Financial )?Years\s*\)?"
                   r"\s*(\d[\d,]*(?:\.\d+)?)\s*(Lakhs|Lakh|Lac|Crore|Cr)?\b")
    put("turnover_rs", turnover_re, turnover)
    put("turnover_text", turnover_re,
        lambda m: f"Rs {m.group(1)} {'Crore' if (m.group(2) or '').lower().startswith('cr') else 'Lakh'}"
        if m.group(2) else None)
    put("experience_years", r"Years of Past Experience Required for same/similar service\s*(\d{1,2})\s*Year",
        lambda m: int(m.group(1)))
    put("similar_experience", r"Past Experience of Similar Services required\s*(Yes|No)\b",
        lambda m: _yes(m.group(1)))
    put("turnover_check", r"Turnover eligibility criteria" + text_value)
    # "... and Turnover" on service bids; goods bids end at "for Years Of Experience".
    put("mse_relaxation", r"MSE Relaxation for Years of Experience(?: and Turnover)?\s*(Yes|No)\b",
        lambda m: m.group(1).title())
    put("mse_relaxation_full", r"MSE Relaxation for Years of Experience(?: and Turnover)?\s*Yes\s*\|?\s*(Complete)\b",
        lambda m: True)
    put("startup_relaxation", r"Startup Relaxation for Years of Experience(?: and Turnover)?\s*(Yes|No)\b",
        lambda m: m.group(1).title())
    put("documents", r"Document required from seller\s*(.+?)(?=\s*\*?\s*In case any bidder|\s/|$)",
        lambda m: _docs(m.group(1)))
    put("auto_extension_days", r"Number of days for which Bid would be auto-extended\s*(\d{1,2})\b",
        lambda m: int(m.group(1)))
    put("reverse_auction", r"Bid to RA enabled\s*(Yes|No)\b", lambda m: _yes(m.group(1)))
    put("bid_type", r"Type of Bid" + text_value)
    put("clarification_days",
        r"Time allowed for Technical Clarifications during technical evaluation\s*(\d{1,2})\s*Days",
        lambda m: int(m.group(1)))
    # "Estimated Bid Value in INR (Inclusive of all taxes)" or just "Estimated Bid Value";
    # paise are kept (409004.52).
    put("estimated_value", r"Estimated Bid Value(?:\s*in INR)?\s*(?:\(?\s*Inclusive of all taxes\s*\)?)?\s*"
        r"(\d[\d,]*(?:\.\d{1,2})?)\b",
        lambda m: float(m.group(1).replace(",", "")) if "." in m.group(1) else _int(m.group(1)))
    put("payment_terms", r"Payment Timelines" + text_value)
    put("evaluation_method", r"Evaluation Method" + text_value)
    put("price_breakup", r"Price Breakup Required\s*(Yes|No)\b", lambda m: _yes(m.group(1)))
    _FOOTER = r"(?:\d{1,2}\s*/\s*\d{1,2}\s*)?"          # a page break between label and value
    put("emd_required", r"EMD Detail\s*" + _FOOTER + r"(?:/\s*)+Required\s*(No)\b", lambda m: False)
    put("emd_rs", r"EMD Amount\s*(\d[\d,]*)", lambda m: _int(m.group(1)))
    if "emd_rs" in out:
        out["emd_required"] = Fact(True, out["emd_rs"].page)
    put("emd_bank", r"EMD Detail\s*/\s*Advisory Bank" + text_value)
    put("epbg_required", r"ePBG Detail\s*" + _FOOTER + r"(?:/\s*)+Required\s*(No)\b", lambda m: False)
    put("epbg_percent", r"ePBG Percentage\s*\(?%?\)?\s*%?\s*(\d{1,2}(?:\.\d+)?)", lambda m: float(m.group(1)))
    put("epbg_months", r"Duration of ePBG required\s*\(?Months\)?\s*\.?\s*(\d{1,3})", lambda m: int(m.group(1)))
    if "epbg_percent" in out and "epbg_required" not in out:
        out["epbg_required"] = Fact(True, out["epbg_percent"].page)
    put("mii", r"MII Compliance\s*(Yes|No)\b", lambda m: _yes(m.group(1)))
    put("mse_preference", r"MSE Purchase Preference\s*(Yes|No)\b", lambda m: _yes(m.group(1)))
    put("mse_margin", r"L1\+X%\s*(\d{1,2})\b", lambda m: int(m.group(1)))
    put("prebid", r"Pre-Bid Date and Time\s*/\s*Pre-Bid Venue\s*" + _DATE_TIME,
        lambda m: f"{m.group(1)} {m.group(2)}")
    put("local_presence", r"geographical presence is required" + text_value)
    items, first = [], None
    # The categories GeM lists under "Item Category" mark where each item's heading starts,
    # so a table cell printed before it (a pre-bid venue, an add-on) is not read as part of it.
    cats = [re.sub(r"\s*Version\s*[\d.]+\s*$", "", c.split(" - ")[0]).strip().lower()[:25]
            for c in str(out["item_category"].value if "item_category" in out else "").split(" , ")]
    for m in re.finditer(r"/\s*Technical Specifications", text):
        head = text[max(0, m.start() - 300):m.start()]
        head = re.split(r"\s/(?=\S)|\.pdf\s|Additional Requirement\s|Addon\s*\(?s\)?\s", head)[-1].strip()
        found = [head.lower().rfind(c) for c in cats if c]
        if found and max(found) > 0:
            head = head[max(found):]
        head = re.sub(r"\s+\d{1,2} / \d{1,2}$", "", head)            # a page footer before the label
        q = re.search(r"\s(\d{1,5})$", head)
        if not q or " - " not in head:
            continue
        category, _, rest = head[:q.start()].partition(" - ")
        category = re.sub(r"\s*Version\s*[\d.]+\s*$", "", category).strip()
        parts = [x.strip() for x in rest.split(";")]
        parts = [x for x in parts if x and x.lower() not in ("not required", "others", "na", "admin")
                 and "/" not in x and len(x) <= 60]
        label = ", ".join(parts[-2:]) if len(parts) > 2 else (parts[-1] if parts else category[:80])
        wage = re.match(r"Minimum Wage\s*-\s*(.+)", label, re.I)
        if wage:
            label = f"{wage.group(1)} staff"
        if category and not _CONTACT.search(head):
            items.append({"category": category[:80], "label": label, "qty": int(q.group(1))})
            first = first or page_of(m.start())
    if items:
        out["items"] = Fact(items[:12], first)
    put("option_clause_pct", r"OPTION CLAUSE\s*\(?(\d{1,3})\s*%", lambda m: int(m.group(1)))
    # The buyer's own wording: "Generic OPTION CLAUSE: ... up to 25 percent of bid quantity".
    put("option_clause_pct", r"OPTION CLAUSE\b[^/]{0,200}?\bup to\s*(\d{1,3})\s*(?:%|per\s*cent)",
        lambda m: int(m.group(1)))
    return out
