"""The shared hooks the lead laid for the docs and bids workers (CONTRACT.md):
both routers mounted, the past-bids slot wired, migrations chained to 0017."""
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import app, get_db
from app.models import Source, Tender

ROOT = Path(__file__).resolve().parent.parent


def test_past_bids_slot_answers_and_404s_unknown_tenders(session_factory):
    with session_factory() as db:
        src = Source(name="GeM", base_url="https://bidplus.gem.gov.in", license="p")
        db.add(src); db.flush()
        t = Tender(source_id=src.id, external_ref="GEM/1", title="Steel almirah",
                   source_url="https://bidplus.gem.gov.in/x")
        db.add(t); db.commit()
        tid = t.id

    def _db():
        with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _db
    try:
        client = TestClient(app)
        assert client.get(f"/t/{tid}/past-bids").status_code == 200
        assert client.get("/t/999999/past-bids").status_code == 404
    finally:
        app.dependency_overrides.clear()

    tpl = (ROOT / "templates" / "tender.html").read_text(encoding="utf-8")
    assert 'id=pastBids data-src="/t/{{ t.id }}/past-bids"' in tpl
    assert "getElementById('pastBids')" in (ROOT / "static" / "js" / "tender.js").read_text(
        encoding="utf-8")


def test_migrations_chain_to_0017():
    versions = ROOT / "migrations" / "versions"
    assert 'down_revision = "0015"' in (versions / "0016_company_documents.py").read_text()
    assert 'down_revision = "0016"' in (versions / "0017_bid_results.py").read_text()
