"""The numbers a text states, one rule for every check that compares figures: the
Tender Record's grounding (app/ai/record.py) and the chat's (app/ai/pipeline.py)."""
from __future__ import annotations

import re

_SCALE = {"lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
          "crore": 10_000_000, "crores": 10_000_000, "cr": 10_000_000}


def _plain_number(n: str) -> str:
    n = n.replace(",", "").rstrip(".")
    if "." in n:
        n = n.rstrip("0").rstrip(".")
    return n.lstrip("0") or "0"


def numbers(text: str) -> set[str]:
    """The numbers a text states, written plainly ("5,00,000" -> "500000", "3.00" -> "3").
    "25 Lakh" also states 2500000, and "1.5 Crore" 15000000."""
    out = set()
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|cr)?\b", text or "", re.I):
        n = _plain_number(m.group(1))
        out.add(n)
        if m.group(2):
            out.add(_plain_number(f"{float(n) * _SCALE[m.group(2).lower()]:.2f}"))
    return out
