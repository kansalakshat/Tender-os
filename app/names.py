"""One buyer, however each portal spells it.

"NTPC Limited", "Ntpc Limited" and "NTPC LIMITED" are one buyer; so are "Bharat
Petroleum Corporation Ltd" and "... Limited", and "Central Public Works Department
(CPWD)" and "... cpwd". On the corpus of 18 Dec 2026, 74 buyers came in two or more
spellings, NTPC alone in 650 tenders, and each spelling had its own tile, page and count.

name_key() is the comparison: case, punctuation, "M/s", a leading "The" and the common
abbreviations do not count. The stored names are never rewritten; pages group by key.
"""
from __future__ import annotations

import re
from collections import defaultdict
from functools import lru_cache
from typing import Iterable

_WORDS = {
    "ltd": "limited", "pvt": "private", "co": "company", "corp": "corporation",
    "corpn": "corporation", "govt": "government", "dept": "department",
    "deptt": "department", "depts": "departments", "dist": "district",
    "distt": "district", "engg": "engineering", "mfg": "manufacturing",
    "univ": "university",
}


@lru_cache(maxsize=50_000)
def name_key(name: str | None) -> str:
    """'M/s. The NTPC Ltd.' -> 'ntpc limited'."""
    text = re.sub(r"\bm/s\b", " ", (name or "").casefold().replace("&", " and "))
    words = [_WORDS.get(w, w) for w in re.sub(r"[^\w\s]", " ", text).split()]
    if words[:1] == ["the"]:
        words = words[1:]
    return " ".join(words)


def _display_rank(name: str, count: int) -> tuple:
    """Which spelling a merged buyer is shown under: not shouting, acronyms kept
    ("NTPC Limited" over "Ntpc Limited"), then the most used."""
    return (not name.isupper(), sum(c.isupper() for c in name), count)


def merge(rows: Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
    """(name, count) per spelling -> (name, count) per buyer, busiest first."""
    groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for name, count in rows:
        groups[name_key(name)].append((name, count))
    out = [(max(g, key=lambda nc: _display_rank(*nc))[0], sum(c for _, c in g))
           for g in groups.values()]
    return sorted(out, key=lambda nc: (-nc[1], nc[0]))


def spellings(names: Iterable[str]) -> dict[str, list[str]]:
    """key -> every spelling of it among `names`."""
    out: dict[str, list[str]] = defaultdict(list)
    for name in names:
        out[name_key(name)].append(name)
    return dict(out)


if __name__ == "__main__":
    assert name_key("M/s. The NTPC Ltd.") == name_key("Ntpc Limited") == "ntpc limited"
    assert name_key("Central Public Works Department (CPWD)") == name_key(
        "Central Public Works Department cpwd")
    assert name_key("Balmer Lawrie & Co. Ltd") == name_key("Balmer Lawrie and Company Limited")
    assert name_key("Ministry of Railways") != name_key("Ministry of Defence")
    assert merge([("Ntpc Limited", 427), ("NTPC Limited", 223), ("BHEL", 5)]) == [
        ("NTPC Limited", 650), ("BHEL", 5)]
    assert merge([("KOLKATA MUNICIPAL CORPORATION", 98), ("Kolkata Municipal Corporation", 1)]) \
        == [("Kolkata Municipal Corporation", 99)]
    print("names ok")
