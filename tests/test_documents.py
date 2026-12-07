from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import documents, r2
from app.api import app
from app.auth import SESSION_COOKIE, make_session
from app.db import get_db
from app.models import Base, Company, CompanyDocument, User
from tests.pdfmaker import make_pdf


@pytest.fixture
def env(session_factory, monkeypatch):
    store = {}
    monkeypatch.setattr(r2, "configured", lambda: True)
    monkeypatch.setattr(r2, "put", lambda k, d, ct: store.__setitem__(k, d))
    monkeypatch.setattr(r2, "get", lambda k: store[k])
    monkeypatch.setattr(r2, "delete", lambda k: store.pop(k, None))
    db = session_factory()
    a, b, c = (User(email=f"{n}@example.com", email_verified=True) for n in "abc")
    db.add_all([a, b, c])
    db.flush()
    db.add_all([Company(user_id=a.id, name="A Co"), Company(user_id=b.id, name="B Co")])
    db.commit()
    users = {"a": a, "b": b, "c": c}
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app), users, store, session_factory
    app.dependency_overrides.clear()


def as_(client, user):
    client.cookies.clear()
    if user:
        client.cookies.set(SESSION_COOKIE, make_session(user))
    return client


def up(client, data, doc_type="gst", ct="application/pdf", name="x.pdf"):
    return client.post("/profile/documents", content=data, headers={
        "Content-Type": ct, "X-Doc-Type": doc_type, "X-Filename": quote(name)})


GST = make_pdf(["GSTIN: 27AAPFU0939F1ZV"])


def test_upload_prefills_and_stores_privately(env):
    c, u, store, sf = env
    r = up(as_(c, u["a"]), GST, name="सर्टिफिकेट ../../evil.pdf")
    assert r.status_code == 201
    d = r.json()
    assert d["fields"] == {"gstin": "27AAPFU0939F1ZV"} and d["confirmed"] is False
    assert d["filename"] == "evil.pdf"
    row = sf().get(CompanyDocument, d["id"])
    assert row.storage_key.startswith(f"docs/{row.company_id}/") and "evil" not in row.storage_key
    assert store[row.storage_key] == GST


def test_upload_rejections(env):
    c, u, store, sf = env
    as_(c, u["a"])
    assert up(c, GST, doc_type="nope").status_code == 400
    assert up(c, GST, ct="text/html").status_code == 415
    assert up(c, b"GIF89a....", ct="application/pdf").status_code == 415
    assert up(c, b"%PDF-" + b"0" * 4_000_000).status_code == 413
    assert as_(c, None) and up(c, GST).status_code == 401
    assert up(as_(c, u["c"]), GST).status_code == 409
    assert store == {}


def test_storage_failure_writes_no_row(env, monkeypatch):
    c, u, store, sf = env
    def bad(*a):
        raise r2.R2Error("down")
    monkeypatch.setattr(r2, "put", bad)
    r = up(as_(c, u["a"]), GST)
    assert r.status_code == 502 and "down" not in r.text
    assert sf().query(CompanyDocument).count() == 0


def test_upload_rate_limit(env):
    c, u, *_ = env
    as_(c, u["a"])
    codes = [up(c, GST).status_code for _ in range(21)]
    assert codes[:20] == [201] * 20 and codes[20] == 429


def test_confirm_recomputes_company_and_validates(env):
    c, u, store, sf = env
    as_(c, u["a"])
    ids = [up(c, make_pdf(["x"]), doc_type=t).json()["id"]
           for t in ("turnover", "turnover", "work_order", "udyam")]
    ok = lambda i, f: c.post(f"/profile/documents/{i}", json={"fields": f})
    assert ok(ids[0], {"financial_year": "2023-24", "amount": 3000000}).status_code == 200
    assert ok(ids[1], {"financial_year": "2022-23", "amount": 1000000}).status_code == 200
    assert ok(ids[2], {"value": 500000}).json()["confirmed"] is True
    assert ok(ids[3], {"enterprise_type": "micro"}).status_code == 200
    co = sf().query(Company).filter_by(name="A Co").one()
    assert float(co.annual_turnover) == 2000000 and float(co.largest_similar_work) == 500000
    assert "mse" in co.registrations
    bad = ok(ids[0], {"financial_year": "FY24"})
    assert bad.status_code == 422 and isinstance(bad.json()["detail"], str)
    assert ok(ids[0], {"unknown": 1}).status_code == 422
    # delete the 2023-24 certificate: only 2022-23 is left
    assert c.post(f"/profile/documents/{ids[0]}/delete", follow_redirects=False).status_code == 303
    assert float(sf().query(Company).filter_by(name="A Co").one().annual_turnover) == 1000000


def test_other_users_get_404_and_download_headers(env):
    c, u, store, sf = env
    i = up(as_(c, u["a"]), GST, name="réport.pdf").json()["id"]
    r = c.get(f"/profile/documents/{i}/file")
    assert r.content == GST
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''r%C3%A9port.pdf"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"
    as_(c, u["b"])
    assert c.get(f"/profile/documents/{i}/file").status_code == 404
    assert c.post(f"/profile/documents/{i}", json={"fields": {}}).status_code == 404
    assert c.post(f"/profile/documents/{i}/delete").status_code == 404
    assert len(store) == 1


def test_delete_failure_keeps_row_and_page_redirects_signed_out(env, monkeypatch):
    c, u, store, sf = env
    i = up(as_(c, u["a"]), GST).json()["id"]
    monkeypatch.setattr(r2, "delete", lambda k: (_ for _ in ()).throw(r2.R2Error("x")))
    assert c.post(f"/profile/documents/{i}/delete").status_code == 502
    assert sf().get(CompanyDocument, i) is not None
    page = c.get("/profile/documents")
    assert page.status_code == 200 and "x.pdf" in page.text and "Not added yet" in page.text
    r = as_(c, None).get("/profile/documents", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/profile/documents"


def test_page_without_profile_redirects_to_profile(env):
    c, u, *_ = env
    r = as_(c, u["c"]).get("/profile/documents", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/profile"


def test_delete_clears_the_figure_it_gave(env):
    c, u, store, sf = env
    as_(c, u["a"])
    i = up(c, make_pdf(["x"]), doc_type="turnover").json()["id"]
    assert c.post(f"/profile/documents/{i}", json={"fields": {
        "financial_year": "2023-24", "amount": 500_000_000}}).status_code == 200
    assert float(sf().query(Company).filter_by(name="A Co").one().annual_turnover) == 5e8
    c.post(f"/profile/documents/{i}/delete", follow_redirects=False)
    assert sf().query(Company).filter_by(name="A Co").one().annual_turnover is None


def test_confirm_with_malformed_json_gets_a_sentence(env):
    c, u, *_ = env
    i = up(as_(c, u["a"]), GST).json()["id"]
    r = c.post(f"/profile/documents/{i}", content=b"not json",
               headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)


def test_unconfigured_hides_the_feature(env, monkeypatch):
    c, u, *_ = env
    monkeypatch.setattr(r2, "configured", lambda: False)
    assert as_(c, None).get("/profile/documents", follow_redirects=False).status_code == 303
    page = as_(c, u["a"]).get("/profile/documents")
    assert page.status_code == 200 and "coming soon" in page.text
    assert "docupload" not in page.text and "documents.js" not in page.text
    r = up(c, GST)
    assert r.status_code == 503 and r.json() == {"detail": "Document upload is coming soon."}
    assert "/profile/documents" not in c.get("/profile").text
    monkeypatch.setattr(r2, "configured", lambda: True)
    assert "/profile/documents" in c.get("/profile").text
    assert "docupload" in c.get("/profile/documents").text


def test_configured_needs_all_four_vars(monkeypatch):
    names = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    for n in names:
        monkeypatch.setenv(n, "x")
    assert r2.configured()
    monkeypatch.setenv("R2_BUCKET", " ")
    assert not r2.configured()
