"""Score a set of Tender Records against the hand-checked answer key.

Every AI step in docs/the AI plan is judged with this, before it merges:

    python -m evals.scorer evals/answer_key.csv records.json [--min-found 0.9]

The key (evals/answer_key.csv) has one row per fact a person checked against the
document: tender, field, expected value, page, the words in the document, a note, and
who checked it. "not stated" means the document does not say it; "not required" means
the document says it is not needed (an EMD, a performance security). A row with an
empty expected value is a note and is not scored.

records.json is what the pipeline produced: {tender: {field: {"value", "page"}}}.

Each fact gets one verdict:
  correct     the same value (in any spelling: "25 Lakh" = 2500000) and page
  wrong_page  the right value, pointing at another page
  wrong       a different value
  invented    a value where the document says nothing
  missing     nothing, where the document states a value
Wrong, invented and wrong_page fail the run: a bidder acts on them. Missing only lowers
the found share, which --min-found can require.

Exit code: 0 passed, 1 failed, 2 the key or the records could not be read.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

DEFAULT_KEY = Path(__file__).with_name("answer_key.csv")
COLUMNS = ["tender", "field", "expected", "page", "quote_in_document", "note", "checked_by"]

# Each field and how its value is compared.
FIELDS = {
    **dict.fromkeys(["emd_rs", "turnover_rs", "estimated_value_rs", "similar_work_rs", "tender_fee_rs"], "money"),
    **dict.fromkeys(["validity_days", "experience_years", "epbg_months", "option_clause_pct",
                     "clarification_days", "period_days"], "int"),
    **dict.fromkeys(["epbg_percent", "mse_purchase_preference"], "percent"),
    **dict.fromkeys(["bid_end", "bid_opening", "prebid"], "datetime"),
    **dict.fromkeys(["published"], "date"),
    **dict.fromkeys(["mse_relaxation", "startup_relaxation", "reverse_auction", "emd_exemption"], "yesno"),
    **dict.fromkeys(["contract_period"], "period"),
    **dict.fromkeys(["bid_type", "evaluation_method", "local_office_state", "payment_terms", "prebid_venue",
                     "buyer", "item", "location", "penalties", "certificates", "special_conditions"], "text"),
}

NOT_STATED, NOT_REQUIRED = "<not stated>", "<not required>"
_BAD = object()                       # a value that could not be read: equal to nothing
_UNITS = {"lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
          "crore": 10_000_000, "crores": 10_000_000, "cr": 10_000_000}
_PERIOD = re.compile(r"(\d+)\s*(year|month|week|day)", re.I)
VERDICTS = ("correct", "missing", "wrong", "invented", "wrong_page")


@dataclass(frozen=True)
class Expected:
    value: str
    page: int | None
    quote: str


@dataclass
class Key:
    facts: dict[str, dict[str, Expected]]
    unchecked: list[tuple[str, str]] = field(default_factory=list)


def load_key(path) -> Key:
    path = Path(path)
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or not set(COLUMNS) <= set(reader.fieldnames):
            raise ValueError(f"{path.name}: columns must be {', '.join(COLUMNS)}")
        facts: dict[str, dict[str, Expected]] = {}
        unchecked = []
        for n, row in enumerate(reader, 2):
            tender, name = (row["tender"] or "").strip(), (row["field"] or "").strip()
            expected = (row["expected"] or "").strip()
            if not tender or not name:
                raise ValueError(f"line {n}: tender and field are needed")
            if name not in FIELDS:
                raise ValueError(f"line {n}: unknown field {name!r}")
            if not expected:
                continue                                   # a note for people, not scored
            page = (row["page"] or "").strip()
            if page and not page.isdigit():
                raise ValueError(f"line {n}: page must be a number, not {page!r}")
            if name in facts.get(tender, {}):
                raise ValueError(f"line {n}: {name} twice for {tender}")
            facts.setdefault(tender, {})[name] = Expected(expected, int(page) if page else None,
                                                          (row["quote_in_document"] or "").strip())
            if not (row["checked_by"] or "").strip():
                unchecked.append((tender, name))
    return Key(facts, unchecked)


# ---- values in any spelling ---------------------------------------------------------------------

def _special(value):
    if value is None:
        return NOT_STATED
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("", "-", "na", "n/a", "none", "null") or s.startswith("not stated"):
            return NOT_STATED
        if s.startswith("not required") or s in ("no emd", "nil"):
            return NOT_REQUIRED
    return None


def _number(text: str) -> float | None:
    m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    return float(m.group(0).replace(",", "")) if m else None


def _money(value):
    if isinstance(value, bool):
        return _BAD
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).lower().replace("₹", " ").replace("rs.", " ").replace("rs", " ").replace("inr", " ")
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|cr)?\b", s)
    if not m:
        return _BAD
    n = float(m.group(1).replace(",", ""))
    return n * _UNITS.get(m.group(2) or "", 1)


def _when(value, with_time: bool):
    s = str(value).strip()
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            d = datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
        return d.strftime("%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d")
    return _BAD


def _yesno(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    s = str(value).strip().lower()
    return "yes" if s.startswith("yes") else "no" if s.startswith("no") else _BAD


def normalize(name: str, value):
    special = _special(value)
    if special is not None:
        return special
    kind = FIELDS[name]
    if kind in ("money", "percent") and isinstance(value, str) and value.strip().lower() == "no":
        return NOT_REQUIRED                # "EMD: No", "MSE Purchase Preference: No"
    if kind == "money":
        return _money(value)
    if kind in ("int", "percent"):
        if isinstance(value, bool):
            return _BAD
        if isinstance(value, (int, float)):
            return float(value)
        nums = re.findall(r"\d[\d,]*(?:\.\d+)?", str(value))
        # "L1 + 15%" -> 15: the last number is the value, "L1" is a name
        return float(nums[-1].replace(",", "")) if nums else _BAD
    if kind == "datetime":
        return _when(value, True)
    if kind == "date":
        return _when(value, False)
    if kind == "yesno":
        return _yesno(value)
    if kind == "period":
        parts = [(int(n), u.lower()) for n, u in _PERIOD.findall(str(value))]
        return tuple(parts) if parts else _BAD
    return _words(value)


def _words(value):
    """Text as a set of words, spelling aside: "on-line" is "online", "bills" is
    "bill". A different number or word is still different."""
    s = re.sub(r"(?<=[a-z])-(?=[a-z])", "", str(value).lower())
    words = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and not w[:-1].isdigit() else w
             for w in re.findall(r"[a-z0-9]+", s)]
    return frozenset(words) if words else _BAD


def same(name: str, expected, actual) -> bool:
    """True when `actual` means the same as `expected` for this field."""
    e, a = normalize(name, expected), normalize(name, actual)
    if e is _BAD or a is _BAD:
        return False
    if FIELDS[name] == "text" and isinstance(e, frozenset) and isinstance(a, frozenset):
        return e <= a                     # every word of the key in the answer
    if FIELDS[name] == "money" and isinstance(e, float) and isinstance(a, float):
        return abs(e - a) <= 1            # paise dropped or rounded are not a different amount
    return e == a


# ---- scoring ---------------------------------------------------------------------------------

@dataclass
class Result:
    tender: str
    field: str
    verdict: str
    expected: Expected
    got: object = None
    got_page: object = None


@dataclass
class Report:
    results: list[Result]
    unchecked: int = 0

    @property
    def counts(self) -> dict[str, int]:
        return {v: sum(r.verdict == v for r in self.results) for v in VERDICTS}

    @property
    def found_share(self) -> float:
        stated = [r for r in self.results if normalize(r.field, r.expected.value) != NOT_STATED]
        return sum(r.verdict == "correct" for r in stated) / len(stated) if stated else 1.0

    def passed(self, min_found: float = 0.0) -> bool:
        c = self.counts
        return c["wrong"] == 0 and c["invented"] == 0 and c["wrong_page"] == 0 and self.found_share >= min_found

    def summary(self) -> str:
        lines = []
        for verdict in ("wrong", "invented", "wrong_page", "missing"):
            for r in self.results:
                if r.verdict == verdict:
                    page = f" (p. {r.got_page})" if r.got_page else ""
                    want = f"expected {r.expected.value}" + (f" on p. {r.expected.page}" if r.expected.page else "")
                    lines.append(f"{verdict.upper():<8} {r.tender} {r.field}: {want}, got {r.got!r}{page}")
        c = self.counts
        lines.append(f"{c['correct']}/{len(self.results)} correct · {c['wrong']} wrong · {c['invented']} invented"
                     f" · {c['wrong_page']} wrong page · {c['missing']} missing · found {self.found_share:.0%}"
                     f" · {self.unchecked} unchecked")
        return "\n".join(lines)


def _page(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def score(key: Key, records: dict, pages: bool = True) -> Report:
    """`pages=False` judges values only: for a reader that gives no pages (a baseline)."""
    results = []
    for tender, facts in key.facts.items():
        got_facts = records.get(tender) or {}
        for name, exp in facts.items():
            got = got_facts.get(name)
            value, page = (got.get("value"), got.get("page")) if isinstance(got, dict) else (got, None)
            e, g = normalize(name, exp.value), normalize(name, value)
            if e == NOT_STATED:
                verdict = "correct" if g == NOT_STATED else "invented"
            elif g == NOT_STATED:
                verdict = "missing"
            elif not same(name, exp.value, value):
                verdict = "wrong"
            elif pages and exp.page is not None and _page(page) != exp.page:
                verdict = "wrong_page"
            else:
                verdict = "correct"
            results.append(Result(tender, name, verdict, exp, value, page))
    return Report(results, len(key.unchecked))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.scorer", description=__doc__.split("\n\n")[0])
    ap.add_argument("key", help=f"the answer key, usually {DEFAULT_KEY.relative_to(DEFAULT_KEY.parents[1])}")
    ap.add_argument("records")
    ap.add_argument("--no-pages", action="store_true", help="judge values only, not their pages")
    ap.add_argument("--min-found", type=float, default=0.0, help="share of stated facts that must be found, 0 to 1")
    args = ap.parse_args(argv)
    try:
        key = load_key(args.key)
        records = json.loads(Path(args.records).read_text(encoding="utf-8"))
        if not isinstance(records, dict):
            raise ValueError("records must be a JSON object: {tender: {field: {value, page}}}")
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    report = score(key, records, pages=not args.no_pages)
    print(report.summary())
    return 0 if report.passed(args.min_found) else 1


if __name__ == "__main__":
    sys.exit(main())
