"""Rule #7 for document text: nothing about a person is kept or sent to AI.

A tender document is read, cleaned here, and only the cleaned text is kept (the
original file is never stored). Removed: emails and mobile numbers (the same pattern
as app.compliance.scrub_personal), bank account numbers (printed after "Account No."
or "AC No" for the EMD), IFSC codes, and in GeM's layout the officers' names in the
consignee table and the EMD beneficiary block. Kept: amounts, dates, tender and bid
numbers, attachment ids, PIN codes and addresses of offices.

Account numbers are recognised by their label, not their length: a tender's value
(166888921) and an attachment id (1793255978.pdf) are digit runs too, and must stay.
"""
from __future__ import annotations

import re

from ..compliance import _PERSONAL_TEXT_RE

REMOVED = "[removed]"

_ACCOUNT = re.compile(
    r"(?i)\b(?:account|a/c|ac|acct)\.?\s*(?:no|number|num)?\.?\s*[:#.-]?\s*\d[\d\s-]{4,22}\d")
_IFSC = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")

# GeM's consignee row is "<no> <officer's name> <PIN>,<address>", on one line or split
# over several; the EMD beneficiary block names the officer too. The name goes, the
# number and the address stay.
_CONSIGNEE_ONE = re.compile(r"^(\s*\d{1,3}\s+)[A-Za-z][A-Za-z .'()-]{1,60}?\s+(\d{6},)")
_CONSIGNEE_NAME = re.compile(r"^\s*(\d{1,3})\s+[A-Za-z][A-Za-z .'()-]{1,60}\s*$")
_PIN_START = re.compile(r"^\s*\d{6},")
_NAME_LINE = re.compile(r"\s*[A-Za-z][A-Za-z .'()-]{0,60}\s*")
_BENEFICIARY = re.compile(r"^\s*/?\s*Beneficiary\s*:")
_BENEFICIARY_END = re.compile(r"Bid splitting|MII Compliance|^\s*/")
_GEM_BID = re.compile(r"GEM/\d{4}/[BR]/\d+")


def is_gem(pages: list[str]) -> bool:
    head = "\n".join(pages[:2])
    return bool(_GEM_BID.search(head)) and "Bid Number" in head


def clean_text(text: str) -> str:
    """Contacts, bank accounts and IFSC codes out of any text."""
    text = _PERSONAL_TEXT_RE.sub(REMOVED, text or "")
    text = _ACCOUNT.sub(lambda m: re.sub(r"\d[\d\s-]*\d$", REMOVED, m.group(0)), text)
    return _IFSC.sub(REMOVED, text)


# In what a user types (a question, a company profile) more is personal than in a tender:
# a PAN, an Aadhaar number, or a bare long number (an account, an Aadhaar, a phone with
# its code). Tender references keep their letters and slashes (GEM/2026/B/8307111),
# amounts their commas, and figures of up to ten digits stay.
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_AADHAAR = re.compile(r"(?<![\d/])\d{4}[ -]\d{4}[ -]\d{4}(?![\d/])")
_LONG_NUMBER = re.compile(r"(?<![\w/.-])\d{11,18}(?![\w/-])")
_REDACTED = re.compile(r"\[redacted[^\]]*\]")


def clean_question(text: str) -> str:
    """A user's own text without personal data, before it is embedded, sent to the
    model, cached or logged (BUG-003, 30 Dec 2026)."""
    from ..compliance import scrub_personal
    text = _REDACTED.sub(REMOVED, scrub_personal(text or ""))
    text = clean_text(text)
    for pattern in (_PAN, _AADHAAR, _LONG_NUMBER):
        text = pattern.sub(REMOVED, text)
    return text


def _drop_names(lines: list[str]) -> list[str]:
    out, skipping = [], False
    for i, line in enumerate(lines):
        if _BENEFICIARY.match(line):
            skipping = True
            continue
        if skipping:
            if not _BENEFICIARY_END.search(line):
                continue
            skipping = False
        nxt = next((x for x in lines[i + 1:] if x.strip()), "")
        if _CONSIGNEE_NAME.match(line) and _PIN_START.match(nxt):
            line = _CONSIGNEE_NAME.sub(r"\1", line)
        out.append(_CONSIGNEE_ONE.sub(r"\1\2", line))
    # The row split over lines: "1", then the name on one or two lines, then the PIN.
    for j, line in enumerate(out):
        if not _PIN_START.match(line):
            continue
        names, k = [], j - 1
        while k >= 0 and len(names) <= 3:
            if not out[k].strip():
                k -= 1
                continue
            if re.fullmatch(r"\s*\d{1,3}\s*", out[k]):
                for n in names:
                    out[n] = ""
                break
            if not _NAME_LINE.fullmatch(out[k]) or len(out[k].split()) > 4:
                break
            names.append(k)
            k -= 1
    return out


def clean_page(text: str, gem: bool) -> str:
    if gem:
        text = "\n".join(_drop_names(text.split("\n")))
    return clean_text(text)


def clean_pages(pages: list[str]) -> list[str]:
    gem = is_gem(pages)
    return [clean_page(p, gem) for p in pages]
