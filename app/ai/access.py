"""Who may ask the AI about which tender (the RBAC check, done before any cost).

Public tenders: anyone signed in, as on the tender page. Tenderleo private tenders:
only while live. A taken-down one (removed, or never live: draft, held, rejected)
answers "not found", the same as a tender that does not exist, so nothing about it
leaks. Its documents never go to Gemini.
"""
from __future__ import annotations

from sqlalchemy import select

from ..models import PrivateTender, Source

PRIVATE_SOURCE = "Tenderleo private"     # app.web.PRIVATE_SOURCE; not imported, to keep app.ai light


def denied(db, tender) -> str | None:
    """None when the AI may answer about `tender`, else the reason ("not found")."""
    if tender is None:
        return "not found"
    statuses = db.execute(select(PrivateTender.status)
                          .where(PrivateTender.tender_id == tender.id)).scalars().all()
    if statuses:
        return None if "live" in statuses else "not found"
    source = db.get(Source, tender.source_id) if tender.source_id is not None else None
    if source is not None and source.name == PRIVATE_SOURCE:
        return "not found"
    return None
