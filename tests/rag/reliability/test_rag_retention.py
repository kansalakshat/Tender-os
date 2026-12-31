"""BUG-006 (review, 30 Dec 2026): the retention purge deletes tender rows but leaves
what the AI kept about them (index, synopsis, Tender Record, cached answers).

app/ai/forget.forget_tenders() exists and is tested (tests/rag/integration), but
app/retention.py is the lead's file and changes what retention does, so it is not
wired here. The proposal and a ready patch went to the lead separately
(branch amul/purge-forget, not in this stack).
The test below is a strict xfail: it fails today on purpose, and turns into an
error ("XPASS strict") the day the wiring lands, so whoever wires it removes the
mark and the test guards it from then on.
"""
from datetime import date, timedelta

import pytest

from app.ai import store as st

pytestmark = pytest.mark.reliability

GONE = date.today() - timedelta(days=5)
SOON = date.today() + timedelta(days=20)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Two tenders in a throwaway SQLite (never Neon) and AI files for both in tmp."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app import r2
    from app.models import Base, Source, Tender

    monkeypatch.setattr(r2, "configured", lambda: False)
    monkeypatch.setenv("AI_DIR", str(tmp_path / "ai"))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False)
    db = sf()
    src = Source(name="GeM", base_url="https://bidplus.gem.gov.in")
    db.add(src)
    db.flush()
    db.add_all([Tender(id=1, source_id=src.id, external_ref="open", source_url="u", title="Open", deadline=SOON,
                       status="open"),
                Tender(id=2, source_id=src.id, external_ref="gone", source_url="u", title="Gone", deadline=GONE,
                       status="open")])
    db.commit()
    db.close()
    blobs = st.default_blobs()
    for tid in (1, 2):
        for k in (st.key(tid), f"ai/synopsis/v1/{tid}.json", f"ai/record/v1/{tid}.json",
                  f"ai/answers/{tid}/abc.json"):
            blobs.put(k, b"{}")
    return sf, blobs


def kept(blobs, tid):
    return [k for k in (st.key(tid), f"ai/synopsis/v1/{tid}.json", f"ai/record/v1/{tid}.json",
                        f"ai/answers/{tid}/abc.json") if blobs.get(k) is not None]


@pytest.mark.xfail(strict=True, reason="BUG-006: forget_tenders is not wired into app/retention.py yet; "
                                       "awaiting the lead (branch amul/purge-forget)")
def test_a_purged_tender_leaves_nothing_in_the_ai_store(world):
    from app.retention import purge_expired
    sf, blobs = world
    assert purge_expired(days=0, session_factory=sf) == 1
    assert kept(blobs, 2) == []


def test_a_dry_run_or_a_kept_tender_loses_nothing(world):
    from app.retention import purge_expired
    sf, blobs = world
    assert purge_expired(days=0, dry_run=True, session_factory=sf) == 1
    assert len(kept(blobs, 2)) == 4
    purge_expired(days=0, session_factory=sf)
    assert len(kept(blobs, 1)) == 4                               # the open tender is untouched
