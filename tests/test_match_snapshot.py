"""A new serverless instance starts its match candidates from the R2 snapshot,
then takes only what changed since from the database."""
from datetime import timedelta

import httpx

from app import matching, r2
from app.models import Source, Tender, today_ist, utcnow
from app.schemas import CompanyIn


def test_snapshot_round_trip_skips_the_full_load(session_factory, monkeypatch):
    for k, v in (("R2_ACCOUNT_ID", "acct"), ("R2_ACCESS_KEY_ID", "AKID"),
                 ("R2_SECRET_ACCESS_KEY", "sekret"), ("R2_BUCKET", "bkt"), ("VERCEL", "1")):
        monkeypatch.setenv(k, v)
    stored: dict[str, bytes] = {}

    def bucket(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            stored[req.url.path] = req.content
            return httpx.Response(200)
        if req.url.path in stored:
            return httpx.Response(200, content=stored[req.url.path])
        return httpx.Response(404)

    monkeypatch.setattr(r2, "_transport", httpx.MockTransport(bucket))
    monkeypatch.setattr(matching, "_SEEDED", {})
    monkeypatch.setattr(matching, "_SEEDED_TITLES", frozenset())
    soon = today_ist() + timedelta(days=20)
    profile = CompanyIn(name="Acme", sectors=["it_services"], min_lead_days=0)
    with session_factory() as db:
        src = Source(name="CPPP", base_url="https://eprocure.gov.in")
        db.add(src)
        db.flush()
        db.add_all([Tender(source_id=src.id, external_ref=str(i), source_url="u", title=t,
                           deadline=soon, published_date=today_ist())
                    for i, t in enumerate(("CCTV cameras for the depot", "Laptop supply",
                                           "Supply of cement"))])
        db.commit()

        # No snapshot yet: loaded from the database, as before.
        first = matching.match_digest(db, profile)
        assert matching.save_snapshot(db) == 3
        assert first.total == 2

        # A fresh instance: from the snapshot alone, no full load, no regex.
        matching._CANDIDATES.clear()
        matching._DIGESTS.clear()
        monkeypatch.setattr(matching, "_load_all", lambda *a: (_ for _ in ()).throw(
            AssertionError("full load from the database")))
        real_terms = matching._sector_terms
        monkeypatch.setattr(matching, "_sector_terms", lambda *a: (_ for _ in ()).throw(
            AssertionError("regex ran on a snapshot title")))
        assert matching.match_digest(db, profile) == first

        # Saved after the snapshot: reaches the instance through the delta.
        monkeypatch.setattr(matching, "_sector_terms", real_terms)
        db.add(Tender(source_id=src.id, external_ref="new", source_url="u",
                      title="Network switches", deadline=soon, last_updated_at=utcnow()))
        db.commit()
        matching._CANDIDATES.clear()
        matching._DIGESTS.clear()
        assert matching.match_digest(db, profile).total == 3
