"""Typical eligibility checks for one tender against one company's answers.

What a tender actually demands is in its bid documents, and those sit behind a
CAPTCHA on every portal we read (see report.md). So this is two weaker things,
and the page says so: the norms most Indian government tenders apply, and the
few clues a title does carry. Measured on the live 25.7k-row corpus, turnover,
solvency and experience requirements appear in zero titles; OEM/dealer,
MSE/startup, empanelment and PPP wording is what titles actually say.

Nothing here hides a tender. A guessed rule must not cost a bidder a real
opportunity, so the most it does is flag a row for a closer look.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

REGISTRATIONS = {
    "mse": "Udyam-registered micro or small enterprise",
    "startup": "DPIIT-recognised startup",
    "oem": "Original equipment manufacturer (OEM)",
    "dealer": "Authorised dealer or distributor",
}

# CPWD Works Manual norms, which most works tenders copy: one completed similar
# work of 80% of the estimated cost (or two of 50%, or three of 40%) in the last
# 7 years, and average annual turnover of 30% of it over the last 3 years.
SIMILAR_SHARE = Decimal("0.8")
TURNOVER_SHARE = Decimal("0.3")
MIN_YEARS = 3

# Word-bounded on purpose. Bare "startup" hit "BOILER STARTUP VENT" and bare
# "manufacturer" hits "as per manufacturer's specification".
_OEM = re.compile(
    r"\boem\b|authori[sz]ed\s+(dealer|distributor|agent|partner|representative)"
    r"|original\s+manufacturers?|manufacturers?\s+only",
    re.I,
)
_MSE = re.compile(r"\bmsm?es?\b|\bstart-?ups\b", re.I)
_PQ = re.compile(
    r"empanel|pre-?qualif|expression\s+of\s+interest|\beoi\b|\brfq\b", re.I
)
_PPP = re.compile(r"\bppp\b|\bdbfot\b|hybrid\s+annuity", re.I)


@dataclass(frozen=True)
class Item:
    ok: bool                   # the company's own answers settle it
    label: str
    detail: str
    from_tender: bool = False  # grounded in this tender's data, not a general norm


def _decimal(value) -> Decimal | None:
    """raw_payload holds JSON, so a money field arrives as float, int or str."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def _inr(v: Decimal) -> str:
    return f"INR {v:,.0f}"


def _against_value(label, norm, share, mine, value, ask) -> Item:
    """A norm stated as a share of the tender value, checked when both are known."""
    if value is not None and mine is not None:
        need = Decimal(value) * share
        return Item(mine >= need, label,
                    f"{norm} Needed here: {_inr(need)}. Yours: {_inr(mine)}.", True)
    if mine is not None:
        return Item(False, label,
                    f"{norm} Yours ({_inr(mine)}) covers tenders up to about "
                    f"{_inr(mine / share)}; this one's value is not published.")
    return Item(False, label, f"{norm} {ask}")


def checklist(tender, company=None) -> list[Item]:
    """`company` is duck-typed and may be None (a visitor with no profile)."""
    regs = set(getattr(company, "registrations", None) or [])
    title = tender.title or ""
    value = tender.estimated_value
    items: list[Item] = []

    if _OEM.search(title):
        ok = bool(regs & {"oem", "dealer"})
        items.append(Item(ok, "OEM or authorised dealer",
                          "The title asks for the manufacturer or an authorised dealer."
                          + (" Your profile says you are one." if ok else
                             " Keep the OEM authorisation letter ready."), True))
    if _MSE.search(title):
        ok = bool(regs & {"mse", "startup"})
        items.append(Item(ok, "Aimed at MSEs or startups",
                          "The title mentions MSEs or startups."
                          + (" Your profile says you are registered as one." if ok else
                             " Udyam or DPIIT registration is likely needed."), True))
    if _PQ.search(title):
        items.append(Item(False, "Separate qualification stage",
                          "Empanelment, EOI or pre-qualification: expect to submit "
                          "experience, turnover and registration documents first.", True))
    if _PPP.search(title):
        items.append(Item(False, "PPP concession",
                          "PPP and DBFOT projects usually test net worth and financing "
                          "capacity, not just past work.", True))

    items.append(_against_value(
        "Similar work, last 7 years",
        "Usually one completed work of 80% of the tender value, or two of 50%, "
        "or three of 40%.",
        SIMILAR_SHARE, getattr(company, "largest_similar_work", None), value,
        "Add your largest similar work to your profile to see your limit.",
    ))
    items.append(_against_value(
        "Average annual turnover",
        "Usually 30% of the tender value, averaged over the last 3 years.",
        TURNOVER_SHARE, getattr(company, "annual_turnover", None), value,
        "Add your turnover to your profile to see your limit.",
    ))

    years = getattr(company, "years_in_business", None)
    items.append(Item(
        years is not None and years >= MIN_YEARS, "Time in business",
        f"Many tenders ask for {MIN_YEARS}+ years of operation."
        + (f" Yours: {years} years." if years is not None else
           " Add it to your profile."),
    ))
    # These three read fields that only exist once app/enrich.py has been over the
    # tender: the listing publishes neither the EMD nor the contract period, so
    # before enrichment there was nothing here to check.
    raw = getattr(tender, "raw_payload", None)
    raw = raw if isinstance(raw, dict) else {}

    emd = _decimal(raw.get("emd_amount"))
    if emd is not None:
        exempt = bool(regs & {"mse", "startup"})
        budget = _decimal(getattr(company, "emd_budget", None))
        if exempt:
            detail = (f"This tender asks for {_inr(emd)} as EMD. Your Udyam/DPIIT "
                      "registration normally exempts you -- claim the exemption in "
                      "the bid rather than paying it.")
            ok = True
        elif budget is not None:
            ok = budget >= emd
            detail = (f"This tender asks for {_inr(emd)}, locked up until the bid is "
                      f"decided. Your EMD budget: {_inr(budget)}."
                      + ("" if ok else " This one would exceed it."))
        else:
            ok = False
            detail = (f"This tender asks for {_inr(emd)} as EMD, payable up front and "
                      "refunded after the bid is decided. Add your EMD budget to your "
                      "profile to see whether it fits.")
        items.append(Item(ok, "Earnest money deposit", detail, True))

    capacity = _decimal(getattr(company, "bid_capacity", None))
    if value is not None:
        if capacity is not None:
            fits = capacity >= Decimal(value)
            items.append(Item(
                fits, "Fits your bid capacity",
                f"This tender is worth {_inr(Decimal(value))}. You can carry "
                f"{_inr(capacity)} of work at once."
                + ("" if fits else " This one alone is more than that."), True))
        else:
            items.append(Item(
                False, "Fits your bid capacity",
                f"This tender is worth {_inr(Decimal(value))}. Add how much work you "
                "can run at once to your profile to see whether it fits.", True))

    # Not .strip() directly: a scraped payload can hold a number here, and an
    # int has no strip(), which turned the tender page into a 500.
    period = str(raw.get("contract_period") or "").strip()
    if period:
        items.append(Item(
            True, "Contract period",
            f"Runs {period} from award. Check you can staff it for that long "
            "alongside your current work.", True))

    quantity = raw.get("quantity")
    if quantity and str(quantity).isdigit() and int(quantity) > 1:
        items.append(Item(
            True, "Quantity", f"{int(quantity):,} units in one order. Confirm you "
            "can supply the full quantity; most tenders do not allow part bids.",
            True))

    if regs & {"mse", "startup"}:
        items.append(Item(True, "MSE or startup benefits",
                          "Registered MSEs are usually exempt from EMD (bid security), "
                          "and MSEs and startups can often get prior turnover and "
                          "experience relaxed. Confirm the tender allows it."))
    return items


def needs_check(tender, company) -> bool:
    """Flag only what this tender's own data raises. General norms are 'check'
    whenever the value is unpublished, which is nearly every row, so flagging on
    them would flag everything and mean nothing."""
    return any(i.from_tender and not i.ok for i in checklist(tender, company))


# Document labels a GeM bid asks for -> the company_documents type that answers it.
_DOC_WORDS = (("turnover", "turnover"), ("experience", "work_order"),
              ("past performance", "work_order"), ("gst", "gst"),
              ("udyam", "udyam"), ("msme", "udyam"), ("mse", "udyam"),
              ("pan", "pan"), ("iso", "iso"))
_LABELS = {"eligible": "Eligible", "check": "Check", "not_eligible": "Not eligible"}


def _doc_type_for(label: str) -> str | None:
    return next((t for w, t in _DOC_WORDS
                 if re.search(rf"\b{w}" + (r"\b" if len(w) <= 4 else ""), label, re.I)), None)


def verdict(tender, company, documents) -> tuple[str, list[Item], list[str]]:
    """("eligible" | "check" | "not_eligible", items, missing document labels).

    `documents` is the company's CompanyDocument rows (only doc_type and
    confirmed are read). Not eligible only when a figure the tender prints is
    definitely failed by the company's own figure; anything unknown is "check".
    Never filters: callers show every tender whatever this says.
    """
    items = checklist(tender, company)
    regs = set(getattr(company, "registrations", None) or [])
    raw = getattr(tender, "raw_payload", None)
    raw = raw if isinstance(raw, dict) else {}
    failed = unknown = False
    printed = False
    have = {getattr(d, "doc_type", None) for d in documents or []
            if getattr(d, "confirmed", False)}

    need = _decimal(raw.get("min_turnover"))
    if need is not None:
        printed = True
        mine = _decimal(getattr(company, "annual_turnover", None))
        if mine is None:
            unknown = True
            items.append(Item(False, "Minimum turnover", f"The bid asks for average "
                              f"annual turnover of {_inr(need)}. Add your turnover to "
                              "your profile to check.", True))
        else:
            ok = mine >= need
            relaxed = any(
                kind in regs and str(raw.get(kind + "_relaxation") or "").lower() == "yes"
                for kind in ("mse", "startup"))
            if not ok and relaxed:
                items.append(Item(False, "Minimum turnover", f"The bid asks for {_inr(need)} "
                                  f"and you have {_inr(mine)}, but it relaxes turnover for "
                                  "MSEs and startups. Check the bid to see if you qualify.", True))
            else:
                # Only a confirmed turnover document makes the figure firm enough
                # to turn a shortfall into "not eligible"; a typed one is "check".
                failed |= not ok and "turnover" in have
                items.append(Item(ok, "Minimum turnover", f"The bid asks for {_inr(need)}. "
                                  f"Yours: {_inr(mine)}.", True))

    years = _decimal(raw.get("min_experience_years"))
    if years is not None:
        printed = True
        mine = getattr(company, "years_in_business", None)
        if mine is None:
            unknown = True
            items.append(Item(False, "Years of experience", f"The bid asks for {int(years) if years == int(years) else years} "
                              "years of past experience. Add your years in business.", True))
        else:
            ok = mine >= years       # typed only, so a shortfall is "check", never "not eligible"
            items.append(Item(ok, "Years of experience", f"The bid asks for {int(years) if years == int(years) else years} "
                              f"years. Yours: {mine}.", True))

    required = raw.get("required_documents")
    missing = []
    if isinstance(required, list):
        printed = True
        labels = [x for x in required if isinstance(x, str)]
        missing = [x for x in labels if (t := _doc_type_for(x)) and t not in have]
        extra = [x for x in labels if _doc_type_for(x) is None]
        if extra:
            items.append(Item(True, "Also asked for", ", ".join(extra) + ".", False))
    if failed:
        return "not_eligible", items, missing
    clear = printed and not unknown and not missing and \
        not any(i.from_tender and not i.ok for i in items)
    return ("eligible" if clear else "check"), items, missing


def verdict_label(code: str) -> str:
    return _LABELS.get(code, "Check")


def badges(db, company, tender_ids, documents) -> dict[int, str]:
    """tender id -> verdict code, for a page of matches. Reads only the three
    keys from raw_payload in SQL, never the whole payloads."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from .models import Tender

    if not tender_ids:
        return {}
    p = Tender.raw_payload
    rows = db.execute(select(
        Tender.id, Tender.title, Tender.estimated_value,
        p["min_turnover"].as_float(), p["min_experience_years"].as_float(),
        p["required_documents"].as_json(), p["emd_amount"].as_float(),
        p["mse_relaxation"].as_string(), p["startup_relaxation"].as_string(),
    ).where(Tender.id.in_(list(tender_ids)))).all()
    out = {}
    keys = ("min_turnover", "min_experience_years", "required_documents",
            "emd_amount", "mse_relaxation", "startup_relaxation")
    for tid, title, value, *found in rows:
        raw = {k: v for k, v in zip(keys, found) if v is not None}
        out[tid] = verdict(SimpleNamespace(title=title, estimated_value=value,
                                           raw_payload=raw), company, documents)[0]
    return out
