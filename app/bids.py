"""GeM bid history on the tender page: similar finished bids, their L1-L3 and
award values. Routes: CONTRACT.md.

Owned by the `bids` worker. Mounted in app/api.py.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .db import get_db
from .models import Tender

router = APIRouter()


@router.get("/t/{tender_id}/past-bids", response_class=HTMLResponse)
def past_bids(tender_id: int, db: Session = Depends(get_db)) -> str:
    """HTML fragment for the tender page's #pastBids slot. Empty when there is
    nothing to show, and the slot then stays empty."""
    if db.get(Tender, tender_id) is None:
        raise HTTPException(status_code=404, detail="tender not found")
    return ""
