"""GeM bid history on the tender page: similar finished bids, their L1-L3 and
award values. Routes: CONTRACT.md.

Owned by the `bids` worker. Mounted in app/api.py.
"""
from __future__ import annotations

import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .db import get_db
from .facts import money
from .models import BidResult, Tender
from .web import render

router = APIRouter()

SHOWN = 5
POOL = 100          # newest matching rows ranked in Python; the DB does the filtering
MAX_WORDS = 6
WORD = re.compile(r"[a-z0-9]{4,}")
# Words in nearly every title: matching on them finds nothing similar.
STOP = {"supply", "item", "items", "with", "from", "that", "this", "and", "for", "the",
        "of", "work", "works", "services", "service", "annual", "contract", "hiring"}


def _words(text: str | None) -> list[str]:
    seen: dict[str, None] = {}
    for w in WORD.findall((text or "").lower()):
        if w not in STOP:
            seen[w] = None
    return list(seen)[:MAX_WORDS]


def similar(db: Session, title: str | None, organization: str | None) -> list:
    """Up to SHOWN finished bids whose item shares words with `title`, the
    closest first by shared words and same buyer, then shown newest first."""
    words = _words(title)
    if not words:
        return []
    item = func.lower(BidResult.item)
    rows = db.execute(
        select(BidResult.bid_number, BidResult.item, BidResult.buyer,
               BidResult.bid_end_date, BidResult.award_value, BidResult.bidders)
        .where(or_(*(item.contains(w, autoescape=True) for w in words)))
        .order_by(BidResult.bid_end_date.desc().nulls_last(), BidResult.id.desc())
        .limit(POOL)
    ).all()
    org = _words(organization)

    def score(r) -> tuple[int, int]:
        text = (r.item or "").lower()
        buyer = (r.buyer or "").lower()
        return (sum(w in text for w in words), sum(w in buyer for w in org))

    best = sorted(rows, key=score, reverse=True)[:SHOWN]
    # Stable sort keeps the DB's newest-first order for equal dates.
    return sorted(best, key=lambda r: r.bid_end_date or date.min,
                  reverse=True)


@router.get("/t/{tender_id}/past-bids", response_class=HTMLResponse)
def past_bids(tender_id: int, db: Session = Depends(get_db)) -> str:
    """HTML fragment for the tender page's #pastBids slot. Empty when there is
    nothing to show, and the slot then stays empty."""
    t = db.execute(select(Tender.title, Tender.organization).where(Tender.id == tender_id)).first()
    if t is None:
        raise HTTPException(status_code=404, detail="tender not found")
    results = similar(db, t.title, t.organization)
    if not results:
        return ""
    return render("_past_bids.html", results=results, money=money)
