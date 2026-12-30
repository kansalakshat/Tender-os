"""The rules' records (app/ai/gemfacts.py) for a folder of GeM bid PDFs, in the
scorer's field names, so step 4's rules can be checked against the answer key:

    python -m evals.rules_records <folder of bid PDFs> records.json
    python -m evals.scorer evals/answer_key.csv records.json

The PDFs stay outside the repository (they carry officers' names, rule #7). Nothing
here calls a model or the network: it is the free part of the Tender Record.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from app.ai import gemfacts
from app.ai.pdf import read_pages

NOT_REQUIRED, NOT_STATED = "not required", None


def to_scorer(facts: dict) -> dict:
    """gemfacts' facts -> {scorer field: {"value", "page"}}. A field the rules did not
    find is left out (the scorer reads that as "not stated")."""
    out: dict = {}

    def put(name, fact, value=None):
        if fact is not None:
            out[name] = {"value": fact.value if value is None else value, "page": fact.page}

    same = {"published": "published", "bid_end": "bid_end", "bid_opening": "bid_opening", "prebid": "prebid",
            "validity_days": "validity_days", "turnover_rs": "turnover_rs", "experience_years": "experience_years",
            "epbg_months": "epbg_months", "clarification_days": "clarification_days",
            "option_clause_pct": "option_clause_pct", "estimated_value": "estimated_value_rs",
            "contract_period": "contract_period", "bid_type": "bid_type", "evaluation_method": "evaluation_method",
            "payment_terms": "payment_terms", "local_presence": "local_office_state"}
    for theirs, ours in same.items():
        put(ours, facts.get(theirs))

    if "emd_rs" in facts:
        put("emd_rs", facts["emd_rs"])
    elif facts.get("emd_required") is not None and facts["emd_required"].value is False:
        put("emd_rs", facts["emd_required"], NOT_REQUIRED)

    if "epbg_percent" in facts:
        put("epbg_percent", facts["epbg_percent"])
    elif facts.get("epbg_required") is not None and facts["epbg_required"].value is False:
        put("epbg_percent", facts["epbg_required"], NOT_REQUIRED)

    pref = facts.get("mse_preference")
    if pref is not None:
        if pref.value is False:
            put("mse_purchase_preference", pref, NOT_REQUIRED)
        elif "mse_margin" in facts:
            put("mse_purchase_preference", facts["mse_margin"], f"L1 + {facts['mse_margin'].value}%")

    for name in ("mse_relaxation", "startup_relaxation"):
        f = facts.get(name)
        if f is not None:
            full = name == "mse_relaxation" and "mse_relaxation_full" in facts
            put(name, f, "Yes, complete" if full else f.value)

    put("reverse_auction", facts.get("reverse_auction"))
    return out


def records(folder: Path) -> dict:
    out = {}
    for pdf in sorted(Path(folder).glob("*.pdf")):
        facts = gemfacts.read_pages(read_pages(pdf.read_bytes(), 400))
        bid = facts.get("bid_no")
        if bid is not None:
            out[bid.value] = to_scorer(facts)
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print(__doc__)
        return 2
    recs = records(Path(argv[0]))
    Path(argv[1]).write_text(json.dumps(recs, indent=1, ensure_ascii=False))
    print(f"{len(recs)} bids -> {argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
