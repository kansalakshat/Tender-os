"""Documents that disagree, and questions the documents cannot answer.

A corrigendum (addendum, amendment) is newer than the documents it changes, and the
latest one wins. The system prompt says the newer value applies; when an answer
still gives only the old value of a field that a retrieved amendment changes
("New Bid End Date/Time 07-12-2026 14:00:00"), the new value is added, cited to
the amendment, because a bidder who misses an extension loses the bid. Two
documents that disagree without an amendment are left to the model, which gives
both.

Who won this tender, or an earlier one, is never in a tender's own bid documents.
Such a question is refused without a model call unless a retrieved source speaks of
an award: the evidence decides, not the wording alone.
"""
from __future__ import annotations

import re
from datetime import date

from .numbers import numbers

_AMENDMENT = re.compile(r"\b(?:corrigend(?:um|a)|addend(?:um|a)|amendment)\b", re.I)
_AMENDMENT_HEAD = re.compile(r"^\s*(?:corrigend(?:um|a)|addend(?:um|a)|amendment)\b", re.I)
_AMENDMENT_NO = re.compile(r"\b(?:corrigendum|addendum|amendment)\s*(?:no\.?\s*|-\s*)?(\d{1,3})\b", re.I)
_DATED = re.compile(r"\bdated\s*:?\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", re.I)
_DATE = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# "New Bid End Date/Time 07-12-2026 14:00:00", "Revised EMD Amount: Rs 60,000"
_NEW = re.compile(r"\b(?:New|Revised|Extended|Amended)\s+([A-Za-z][A-Za-z/()%&\- ]{1,60}?)\s*(?:is|shall be|:|to|-)?\s*"
                  r"((?:Rs\.?\s*|INR\s*|₹\s*)?\d{1,2}[-/.]\d{1,2}[-/.]\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?"
                  r"|(?:Rs\.?\s*|INR\s*|₹\s*)?\d[\d,]*(?:\.\d+)?(?:\s*(?:lakh|lakhs|crore|crores|%|percent|days))?)",
                  re.I)
_GENERIC = set("""what is the of for a an and or to in on at by new revised date time amount value bid tender
number no rs inr details detail kya hai hain ka ki ke kitna kitni kab""".split())


def is_amendment(chunk) -> bool:
    """A chunk of a corrigendum, addendum or amendment: by its document's name, or a
    page that starts with that heading."""
    if getattr(chunk, "page", None) is None:
        return False
    return bool(_AMENDMENT.search(chunk.source or "") or _AMENDMENT_HEAD.search(chunk.text or ""))


def recency(chunk) -> tuple:
    """(number, date) of an amendment: Corrigendum 2 is newer than 1; then its date."""
    text = f"{chunk.source} {chunk.text[:300]}"
    m = _AMENDMENT_NO.search(text)
    d = _DATED.search(text)
    try:
        when = date(int(d.group(3)), int(d.group(2)), int(d.group(1))) if d else date.min
    except ValueError:
        when = date.min
    return (int(m.group(1)) if m else 0, when)



def _content(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _GENERIC and len(w) > 1}


def _forms(value: str) -> list[str]:
    """Ways an answer may write `value`: a date as 07-12-2026, 7-12-2026, 07/12/2026,
    7 Dec 2026 or 7 December 2026; anything else by its digits."""
    m = _DATE.search(value)
    if not m:
        return []
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    if not 1 <= mo <= 12:
        return []
    mon = _MONTHS[mo - 1]
    out = []
    for dd in {str(d), f"{d:02d}"}:
        for mm in {str(mo), f"{mo:02d}"}:
            out += [f"{dd}-{mm}-{y}", f"{dd}/{mm}/{y}", f"{dd}.{mm}.{y}"]
        out += [f"{dd} {mon} {y}", f"{dd} {mon}. {y}", f"{dd}{_th(d)} {mon} {y}"]
    return out


def _th(d: int) -> str:
    return "th" if 10 <= d % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")


def _states(answer: str, value: str) -> bool:
    forms = _forms(value)
    if forms:
        a = re.sub(r"\s+", " ", answer.lower())
        a = re.sub(r"\b(" + "|".join(_MONTHS) + r")[a-z]*\.?", lambda m: m.group(1), a)
        return any(re.search(rf"(?<![\d]){re.escape(f)}(?![\d])", a) for f in forms)
    want = numbers(value)
    return bool(want) and want <= numbers(answer)


def changes(sources: list, question: str) -> list[tuple[int, str, str]]:
    """(source number, label, new value) for each field a retrieved amendment changes
    that the question asks about: the latest amendment's value per field."""
    asked = _content(question)
    best: dict[str, tuple] = {}
    for n, c in enumerate(sources, 1):
        if not is_amendment(c):
            continue
        for m in _NEW.finditer(c.text):
            label, value = m.group(1).strip(" .:-"), m.group(2).strip()
            words = _content(label)
            if not words or not (words & asked):
                continue
            key = " ".join(sorted(words))
            if key not in best or recency(c) > best[key][0]:
                best[key] = (recency(c), n, label, value)
    return [(n, label, value) for _r, n, label, value in best.values()]


def supersede(text: str, sources: list, question: str) -> tuple[str, int]:
    """The answer, with the newer value added for each field a retrieved amendment
    changes and the answer does not state; and how many were added."""
    added = []
    for n, label, value in changes(sources, question):
        if text and not _states(text, value):
            added.append(f"Note: a corrigendum changes this (newer, it applies): {label} {value} [{n}].")
    if not added:
        return text, 0
    return (text.rstrip() + "\n\n" + "\n".join(added)).strip(), len(added)


# ---- who won ------------------------------------------------------------------------------------------

_WHO = r"(?:\bwho\b|\bwhich\s+(?:company|firm|bidder|vendor|agency|contractor|party|seller|supplier)\b|\bkaun\b|" \
       r"\bkisne\b|\bkis\s+(?:company|firm|bidder)\b|\bname\s+of\s+the\s+(?:winner|l1|successful))"
_RESULT = r"(?:\bwon\b|\bwinner\b|\bjeet[aei]?\b|\bjit[aei]\b|\bwas\s+awarded\b|\bwere\s+awarded\b|" \
          r"\bgot\s+(?:the|this)\s+(?:tender|contract|order|work)\b|\b(?:was|is|tha|thi)\s+(?:the\s+)?l1\b|" \
          r"\bl1\s+(?:bidder|vendor|firm|company)\b|\bsuccessful\s+bidder\b)"
_PAST_RESULT = re.compile(rf"{_WHO}.*{_RESULT}|{_RESULT}.*{_WHO}", re.I | re.S)
_FUTURE = re.compile(r"\b(?:will|shall|would|should|must|hoga|hogi|kaise)\b", re.I)
_AWARD_EVIDENCE = re.compile(r"\b(?:awarded|award\s+of\s+contract|contract\s+award|successful\s+bidder|"
                             r"l1\s+bidder\s+is|winner|letter\s+of\s+(?:award|acceptance)|purchase\s+order\s+(?:is\s+)?issued)\b",
                             re.I)
NOT_IN_DOCUMENTS = ("This is not in the tender documents we have: they do not say who won this tender or an "
                    "earlier one. Please check the award details on the official portal.")


def asks_who_won(question: str) -> bool:
    """Who won (or was L1 in) this or an earlier tender: a result, not a condition.
    "What happens if the L1 bidder does not deploy guards?" is a condition."""
    return bool(_PAST_RESULT.search(question or "")) and not _FUTURE.search(question or "")


def speaks_of_award(sources: list) -> bool:
    return any(c.page is not None and _AWARD_EVIDENCE.search(c.text or "") for c in sources)
