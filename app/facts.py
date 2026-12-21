"""Every fact we hold about one tender, as (label, value, mono) rows.

The tender page shows all of them; list rows show preview_facts(), the same
rows minus what the row's own meta lines already print. One builder for both,
and for the JSON rows browse.js and profile.js draw, so the three cannot drift.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import object_session

from .db import shared
from .models import Source, Tender, today_ist

def money(value) -> str:
    """Rupees, in the units an Indian bidder actually reads them in."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    if n >= 1e7:
        return f"Rs {n / 1e7:.2f} crore".replace(".00 ", " ")
    if n >= 1e5:
        return f"Rs {n / 1e5:.2f} lakh".replace(".00 ", " ")
    return f"Rs {n:,.0f}"


def clean(v) -> str:
    """The listing prints an em-dash placeholder in empty cells."""
    # `v or ""` dropped a legitimate 0 (and False, which reads as empty anyway).
    if v is None or v is False:
        return ""
    v = str(v).strip()
    return "" if v in {"", "--", "-", "NA", "N/A"} else v


def sources(db) -> dict:
    """{id: (name, license, base_url)} for every source. A handful of rows that
    nearly every page needs, so they are held for everyone instead of re-read."""
    return shared(db, ("sources",), 300, lambda db: {
        r.id: r for r in db.execute(select(Source.id, Source.name, Source.license,
                                           Source.base_url))})


# What visitors see in place of a source's own name. The partner's bids are GeM bids,
# and its contract keeps its name off our site: it shows as the portal they came from.
SHOWN_AS = {"GeM Partner": "GeM"}       # connectors/partner.py


def shown_name(name: str) -> str:
    return SHOWN_AS.get(name, name)


def shown_ref(t: Tender) -> str:
    """The tender number a visitor sees. A partner row's own key is the partner's
    internal number, so the GeM bid number stands in for it."""
    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    if source_name(t) in SHOWN_AS:
        return clean(raw.get("reference_no"))
    return t.external_ref or ""


def source_name(t: Tender) -> str:
    # Not db.get(Source) per row: the identity map holds weak references, so each
    # Source was dropped once its name was read, and 50 rows meant 50 round trips
    # (16 s on /tenders in production).
    db = object_session(t)
    src = sources(db).get(t.source_id) if db is not None and t.source_id else None
    return src.name if src else ""


def tender_facts(t: Tender, today: date | None = None) -> list[tuple[str, str, bool]]:
    """(label, value, mono). A fact with no value is dropped by whoever prints it,
    so an un-enriched tender simply shows fewer rows."""
    today = today or today_ist()
    # The connector keeps the whole scraped listing row, so the closing *time*,
    # the bid-opening date, the corrigendum flag and the buyer's own reference
    # number are already here -- they just never had a column of their own.
    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    # Imported here, not at module scope: geo reads source names from this module.
    from .geo import place_of
    state, city = place_of(t)
    window = (t.deadline - t.published_date).days if t.published_date and t.deadline else None
    # The stored status is set at ingest and goes stale once the deadline passes.
    status = "closed" if t.deadline and t.deadline < today else (t.status or "")
    qty = str(raw.get("quantity", "")).strip()
    # GePNIC prints the buyer as "Org||Department||Office"; one part is just the buyer.
    chain = [p.strip() for p in clean(raw.get("organisation_chain")).split("||") if p.strip()]
    return [
        ("Tender ID", shown_ref(t), True),
        ("Buyer's reference", clean(raw.get("reference_no")), True),
        ("Buyer", t.organization or "unnamed buyer", False),
        ("Department", t.department or "", False),
        ("Organisation chain", " > ".join(chain) if len(chain) > 1 else "", False),
        # The listing carries a closing *time*, which the deadline column drops.
        # CPPP and GePNIC call it "closing", GeM "end".
        ("Bids close", (clean(raw.get("closing")) or clean(raw.get("end")) or str(t.deadline))
         if t.deadline else "not stated", True),
        ("Bids opened", clean(raw.get("opening")), True),
        ("Published", clean(raw.get("published")) or clean(raw.get("start"))
         or str(t.published_date or "not stated"), True),
        ("Bidding window",
         f"{window} day{'s' if window != 1 else ''}" if window is not None else "", True),
        ("Status", status, False),
        ("Corrigendum", clean(raw.get("corrigendum")), False),
        # app/geo.py: the same place every card, the tender page and the state
        # filter use. Reading only the title, as this once did, is why the state
        # showed on some cards and not others.
        ("Location", ", ".join(x for x in (city, state) if x), False),
        ("Estimated value", money(t.estimated_value) if t.estimated_value is not None
         else "not stated in the bid document" if raw.get("bid_doc_read")
         else "not published on the listing", True),
        # EMD, contract period and office are read off the bid document by
        # app/enrich.py; no listing publishes them.
        ("EMD (bid security)", money(raw.get("emd_amount")) if raw.get("emd_amount")
         else "Not required" if raw.get("emd_required") is False else "", True),
        ("Quantity", f"{int(qty):,}" if qty.isdigit() and int(qty) > 1 else "", True),
        ("Category", t.category or "", False),
        ("EMD exemption", clean(raw.get("emd_exemption")), False),
        ("Document fee", money(raw.get("doc_fee")) if raw.get("doc_fee") else "", True),
        ("Attached documents", ", ".join(str(d) for d in raw.get("documents") or []), True),
        ("Contract period", clean(raw.get("contract_period")), False),
        # Read off the bid document alongside the EMD. Sampling found the EMD and
        # the estimated value absent from most GeM documents, so on many tenders
        # these are the only hard terms published at all.
        ("Bid type", clean(raw.get("bid_type")), False),
        ("Offer validity", clean(raw.get("offer_validity")), True),
        ("Bids opened at", clean(raw.get("bid_opening")), True),
        ("MSE turnover relaxation", clean(raw.get("mse_relaxation")), False),
        ("Startup turnover relaxation", clean(raw.get("startup_relaxation")), False),
        ("Buying office", clean(raw.get("office")), False),
        ("Ministry", clean(raw.get("ministry")), False),
        ("Source", shown_name(source_name(t)) or "unknown", False),
        ("Listing position", clean(raw.get("serial")).rstrip("."), True),
        ("First collected",
         t.first_seen_at.strftime("%d %b %Y") if t.first_seen_at else "", True),
        ("Last updated",
         t.last_updated_at.strftime("%d %b %Y") if t.last_updated_at else "", True),
        ("Portal record no.", clean(raw.get("internal_id")), True),
    ]


# Already on a row's meta lines (buyer, closing date, ID, published, department),
# or bookkeeping that means nothing to a bidder skimming a list.
_NOT_IN_PREVIEW = {
    "Tender ID", "Buyer", "Department", "Published", "Status", "Listing position",
    "First collected", "Last updated", "Portal record no.",
    # On the tender page but not in a list row: a bidder skimming does not need
    # the opening time or the two relaxation flags, and five more cells per row
    # buries the ones that decide whether to click.
    "Bids opened at", "MSE turnover relaxation", "Startup turnover relaxation",
    "Category", "EMD exemption", "Document fee", "Attached documents",
}


def links(t: Tender) -> list[dict]:
    """The documents this bid points at: [{label, url}].

    Written by app/enrich.py from the PDF's link annotations -- they are not in
    its text, so nothing here can be recovered by reading the document body.
    Filtered to http(s) on the way in (bidpdf.extract_links) and again here,
    because these are rendered as real links on a page.
    """
    raw = t.raw_payload if isinstance(t.raw_payload, dict) else {}
    out = []
    for item in raw.get("links") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if url.startswith(("http://", "https://")):
            out.append({"label": str(item.get("label") or "Attachment"), "url": url})
    return out


def preview_facts(t: Tender, today: date | None = None) -> list[tuple[str, str]]:
    """The facts a list row shows under its meta lines: everything known, nothing
    repeated, and no "not stated" placeholders."""
    return [
        (label, value) for label, value, _ in tender_facts(t, today)
        if value and label not in _NOT_IN_PREVIEW and not value.startswith("not ")
        and value != "unknown"
    ]


if __name__ == "__main__":
    t = Tender(
        external_ref="GEM/2026/B/1", title="Mens Casual Shirt for Bhopal", source_url="u",
        organization="Odisha", deadline=date(2026, 9, 20), published_date=date(2026, 9, 5),
        raw_payload={"end": "20-09-2026 3:00 PM", "quantity": "4960",
                     "emd_amount": 37200.0, "contract_period": "3 Months",
                     "organisation_chain": "A||B", "bid_type": "Two Packet Bid",
                     "mse_relaxation": "Yes",
                     "links": [{"label": "Technical specification",
                                "url": "https://mkp.gem.gov.in/spec.pdf"},
                               {"label": "Bad", "url": "javascript:alert(1)"}],
                     "corrigendum": "--"},
    )
    got = dict(preview_facts(t, date(2026, 9, 16)))
    assert got["EMD (bid security)"] == "Rs 37,200", got
    assert got["Quantity"] == "4,960"
    assert got["Bids close"] == "20-09-2026 3:00 PM"
    assert got["Bidding window"] == "15 days"
    assert got["Organisation chain"] == "A > B"
    assert "Corrigendum" not in got and "Estimated value" not in got and "Buyer" not in got
    assert got["Bid type"] == "Two Packet Bid"
    # On the tender page, deliberately not in a row.
    everything = {label: value for label, value, _ in tender_facts(t, date(2026, 9, 16))}
    assert everything["MSE turnover relaxation"] == "Yes"
    assert "MSE turnover relaxation" not in got
    # The buyer names a state outright ("Odisha"), which outranks a district
    # in the title ("...for Bhopal").
    assert got["Location"] == "Odisha", got
    # The buyer's own office places it too, not just the title.
    t.organization, t.raw_payload["office"] = "Department of Health", "Collectorate Bhopal"
    assert dict(preview_facts(t))["Location"] == "Bhopal, Madhya Pradesh"
    # javascript: and data: URLs must never reach an href.
    assert [l["label"] for l in links(t)] == ["Technical specification"]
    assert money(1.5e7) == "Rs 1.50 crore" and money(2e5) == "Rs 2 lakh"
    print("ok")
