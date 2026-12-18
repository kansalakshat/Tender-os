"""Private tenders: a company asks for access once, the Tenderleo team approves
it, and from then on the company posts tenders that go live by themselves after
the automatic checks pass. See app/private_tenders.py.

Written before the code, as the specification of what must hold.
"""
import re
from datetime import date, timedelta
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import private_tenders as pt, r2
from app.api import app
from app.auth import SESSION_COOKIE, make_session
from app.db import get_db
from app.models import (BuyerAccessRequest, Company, PrivateTender,
                        Source, Tender, User, today_ist)
from tests.conftest import page_scripts
from tests.pdfmaker import make_pdf

ADMIN = "boss@example.com"
PDF = make_pdf(["A paper"])
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


@pytest.fixture
def env(session_factory, monkeypatch):
    store = {}
    monkeypatch.setattr(r2, "configured", lambda: True)
    monkeypatch.setattr(r2, "put", lambda k, d, ct: store.__setitem__(k, d))
    monkeypatch.setattr(r2, "get", lambda k: store[k])
    monkeypatch.setattr(r2, "delete", lambda k: store.pop(k, None))
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN)
    db = session_factory()
    users = {n: User(email=f"{n}@example.com", email_verified=True)
             for n in ("a", "b", "nocompany")}
    users["boss"] = User(email=ADMIN, email_verified=True)
    users["fakeboss"] = User(email="fake@example.com", email_verified=True)
    db.add_all(users.values())
    db.flush()
    db.add_all([Company(user_id=users["a"].id, name="Shree Logistics Pvt Ltd"),
                Company(user_id=users["b"].id, name="B Co")])
    db.commit()
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app), users, store, session_factory
    app.dependency_overrides.clear()


def as_(client, user):
    client.cookies.clear()
    if user:
        client.cookies.set(SESSION_COOKIE, make_session(user))
    return client


def upload(client, doc_type, data=PDF, ct="application/pdf", name="paper.pdf"):
    r = client.post("/profile/documents", content=data, headers={
        "Content-Type": ct, "X-Doc-Type": doc_type, "X-Filename": quote(name)})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def papers(client):
    """Uploads every required paper as the signed-in user; {kind: document id}."""
    return {kind: upload(client, spec["doc_type"])
            for kind, spec in pt.PAPERS.items() if spec["required"]}


def request_body(client, **over):
    body = {"gstin": "23ABCDE1234F1Z5", "contact_name": "Rakesh Sharma",
            "contact_role": "Admin Manager", "phone": "+91 98260 41234",
            "work_kinds": ["Manpower"], "yearly": "6 to 20",
            "papers": papers(client), "agree": True}
    body.update(over)
    return body


def ask_access(client, user):
    as_(client, user)
    r = client.post("/private/access", json=request_body(client))
    assert r.status_code == 200, r.text
    return r


def req_of(sf, user):
    s = sf()
    co = s.query(Company).filter_by(user_id=user.id).one()
    return s.query(BuyerAccessRequest).filter_by(company_id=co.id).one_or_none()


def decide(client, rid, action, reason="", note=""):
    return client.post(f"/admin/private/{rid}", data={
        "action": action, "reason": reason, "note": note}, follow_redirects=False)


def approved(client, users, sf):
    ask_access(client, users["a"])
    rid = req_of(sf, users["a"]).id
    as_(client, users["boss"])
    assert decide(client, rid, "approve").status_code == 303
    return as_(client, users["a"])


# The three Create tender pages, filled as a good tender. Old names from the
# one-page form still work as overrides: deadline (the date bids close),
# questions_until, budget_max (the tender value).
PAGE1 = ("reference_no", "tender_type", "category", "form_of_contract", "covers",
         "allow_resubmission", "allow_withdrawal", "instruments", "invited", "cover1_docs",
         "cover2_docs", "cover3_docs")
PAGE3 = ("clar_end", "sub_start", "sub_end", "opening_at", "tia_name", "tia_role",
         "contact_email", "opener2_name", "opener2_email", "go", "agree")


def at(day, hhmm="17:00"):
    """A datetime-local value in India's time."""
    return f"{day.isoformat()}T{hhmm}"


def form(**over):
    d = today_ist()
    deadline = over.pop("deadline", (d + timedelta(days=12)).isoformat())
    questions = over.pop("questions_until", (d + timedelta(days=6)).isoformat())
    over.pop("start_date", None)
    if "budget_max" in over:
        over["tender_value"] = over.pop("budget_max")
    f = {"reference_no": "SLPL/ADM/2026/014", "tender_type": "Open", "category": "Services",
         "form_of_contract": "Service Contract", "covers": "2",
         "allow_resubmission": "yes", "allow_withdrawal": "yes",
         "instruments": ["Demand Draft", "NEFT / RTGS"], "invited": "",
         "cover1_docs": "Tender fee and EMD proof\nGST registration\nPSARA licence",
         "tender_fee": "1000", "fee_exemption": "yes", "emd_type": "Fixed", "emd": "20000",
         "emd_exemption": "yes", "emd_payable_to": "Shree Logistics Pvt Ltd, Indore",
         "emd_bank": "HDFC Bank, A/c 50200012345678, IFSC HDFC0001234",
         "title": "Security guards and housekeeping staff for our Indore warehouse, 1 year",
         "work": "Manpower",
         "scope": "6 unarmed guards in 3 shifts and 4 housekeeping staff, 7 days a week. "
                  "Uniforms and PF/ESI by the agency.",
         "prequal": "GST, PAN, PSARA licence, EPF and ESI registration",
         "tender_value": "2200000", "hide_value": "no", "bid_validity_days": "90",
         "period_days": "365", "state": "Madhya Pradesh", "district": "Indore",
         "pincode": "452015", "site_address": "Plot 4, Sector C, Sanwer Road, Indore 452015",
         "prebid": "", "contract_type": "Tender",
         "boq_item_1": "Unarmed security guard, 8 hour shift", "boq_qty_1": "6",
         "boq_unit_1": "Persons per month",
         "boq_item_2": "Housekeeping staff, 8 hour shift", "boq_qty_2": "4",
         "boq_unit_2": "Persons per month",
         "clar_end": at(date.fromisoformat(questions)) if questions else "",
         "sub_start": "", "sub_end": at(date.fromisoformat(deadline)) if re.fullmatch(
             r"\d{4}-\d\d-\d\d", deadline) else deadline,
         "opening_at": at(date.fromisoformat(deadline) + timedelta(days=1), "11:00")
         if re.fullmatch(r"\d{4}-\d\d-\d\d", deadline) else "",
         "tia_name": "Rakesh Sharma", "tia_role": "Admin Manager",
         "contact_email": "tenders@shreelogistics.in",
         "opener2_name": "Neha Verma", "opener2_email": "neha@shreelogistics.in", "go": "save"}
    if not questions and f["sub_end"]:
        f["clar_end"] = at(date.fromisoformat(deadline) - timedelta(days=1))
    f.update(over)
    return f


def _part(f, which):
    if which == 1:
        return {k: f[k] for k in PAGE1 if k in f}
    if which == 3:
        return {k: f[k] for k in PAGE3 if k in f}
    return {k: v for k, v in f.items() if k not in PAGE1 and k not in PAGE3}


def nit_pdf(client, pid):
    r = client.post(f"/private/{pid}/doc", content=PDF, headers={
        "Content-Type": "application/pdf", "X-Doc-Kind": "nit", "X-Filename": "NIT.pdf"})
    assert r.status_code == 201, r.text
    return r


def save(client, pid=None, **over):
    """Fills the three pages (and uploads an NIT once). Returns the first answer
    that is not "saved, go to the next page", or page 3's answer."""
    f = form(**over)
    r = client.post(f"/private/{pid}/step/1" if pid else "/private/step/1", data=_part(f, 1),
                    follow_redirects=False)
    m = re.fullmatch(r"/private/(\d+)/step/2", r.headers.get("location", ""))
    if not m:
        return r
    pid = int(m.group(1))
    r = client.post(f"/private/{pid}/step/2", data=_part(f, 2), follow_redirects=False)
    if r.headers.get("location") != f"/private/{pid}/step/3":
        return r
    if not client.get(f"/private/{pid}/doc/0").status_code == 200:
        nit_pdf(client, pid)
    return client.post(f"/private/{pid}/step/3", data=_part(f, 3), follow_redirects=False)


def saved_id(r):
    assert r.status_code == 303, r.text[:2000]
    m = re.match(r"/private/(\d+)/step/3$", r.headers["location"])
    assert m, r.headers["location"]
    return int(m.group(1))


def last_code():
    """The 4-digit code in the newest email (tests write mail to the outbox)."""
    from app import mailer
    text = mailer.OUTBOX.read_text(encoding="utf-8")
    return re.findall(r"code is (\d{4})", text)[-1]


def ask_code(client, pid):
    """Send for review: emails a code and shows the code form. Returns its token."""
    r = client.post(f"/private/{pid}/submit", data={"agree": "yes"}, follow_redirects=False)
    assert r.status_code == 200 and "Enter the 4-digit code" in r.text, r.text[:300]
    return re.search(r'name=token value="([^"]+)"', r.text).group(1)


def confirm(client, pid, token, code):
    return client.post(f"/private/{pid}/submit", data={"agree": "yes", "token": token,
                                                       "code": code}, follow_redirects=False)


def submit_with_code(client, pid):
    token = ask_code(client, pid)
    r = confirm(client, pid, token, last_code())
    assert r.status_code == 303 and r.headers["location"] == f"/private/{pid}", r.text[:300]


def post_and_submit(client, **over):
    pid = saved_id(save(client, **over))
    submit_with_code(client, pid)
    return pid


# ---- the database ---------------------------------------------------------------

def test_migration_0020_builds_exactly_the_model_tables(session_factory):
    """The migration and the models must agree, column for column, and downgrade
    must remove only what it added."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    from app.models import Base

    spec = importlib.util.spec_from_file_location(
        "m0020", Path(__file__).parent.parent / "migrations/versions/0020_private_tenders.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0020" and mod.down_revision == "0019"

    spec = importlib.util.spec_from_file_location(
        "m0021", Path(__file__).parent.parent /
        "migrations/versions/0021_govt_style_private_tenders.py")
    nxt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nxt)
    assert nxt.revision == "0021" and nxt.down_revision == "0020"

    new = {"buyer_access_requests", "private_tenders"}
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[t for n, t in Base.metadata.tables.items()
                                             if n not in new])
    with engine.begin() as conn:
        mod.op = nxt.op = Operations(MigrationContext.configure(conn))
        mod.upgrade()
        nxt.upgrade()
    insp = inspect(engine)
    for name in new:
        got = {c["name"] for c in insp.get_columns(name)}
        want = {c.name for c in Base.metadata.tables[name].columns}
        assert got == want, (name, got ^ want)
        null = {c["name"]: c["nullable"] for c in insp.get_columns(name)}
        assert null == {c.name: c.nullable for c in Base.metadata.tables[name].columns}, name
    assert any(u["column_names"] == ["tender_no"]
               for u in insp.get_unique_constraints("private_tenders"))
    with engine.begin() as conn:
        mod.op = nxt.op = Operations(MigrationContext.configure(conn))
        nxt.downgrade()
        assert "tender_no" not in {c["name"] for c in inspect(conn).get_columns("private_tenders")}
        mod.downgrade()
    left = set(inspect(engine).get_table_names())
    assert not (left & new) and "tenders" in left and "companies" in left


# ---- who gets where ---------------------------------------------------------------

def test_entry_sends_each_kind_of_visitor_to_the_right_page(env):
    c, u, store, sf = env
    r = as_(c, None).get("/private/post", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    r = as_(c, u["nocompany"]).get("/private/post", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/profile"
    r = as_(c, u["a"]).get("/private/post", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/private/access"


def test_unverified_company_cannot_open_or_use_the_post_form(env):
    c, u, store, sf = env
    as_(c, u["a"])
    r = c.get("/private/new", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/private/access"
    r = save(c)
    assert r.status_code == 303 and r.headers["location"] == "/private/access"
    assert sf().query(PrivateTender).count() == 0


def test_more_menu_opens_post_a_private_tender(env):
    c, *_ = env
    html = as_(c, None).get("/about").text
    item = re.search(r'<a class=moreitem href="/private/post">.*?</a>', html, re.S)
    assert item and "Post a private tender" in item.group(0) and "Soon" not in item.group(0)


# ---- asking for access -------------------------------------------------------------

def test_access_page_lists_every_paper(env):
    c, u, *_ = env
    html = as_(c, u["a"]).get("/private/access").text
    for spec in pt.PAPERS.values():
        assert spec["label"] in html
    assert "First, get your company verified" in html and "Send request" in html
    assert 'style="' not in html            # the CSP drops inline styles
    page_scripts(html)                      # every script is a file under /static


def test_access_needs_every_required_paper(env):
    c, u, store, sf = env
    as_(c, u["a"])
    body = request_body(c)
    body["papers"].pop("authorisation")
    r = c.post("/private/access", json=body)
    assert r.status_code == 422 and "Authorisation letter" in r.json()["detail"]
    assert req_of(sf, u["a"]) is None


def test_access_request_is_saved_with_automatic_checks(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    req = req_of(sf, u["a"])
    assert req.status == "pending" and req.gstin == "23ABCDE1234F1Z5"
    assert req.phone == "9826041234" and req.work_kinds == ["Manpower"]
    assert set(req.papers) >= {k for k, s in pt.PAPERS.items() if s["required"]}
    labels = [x["label"] for x in req.checks]
    assert any("GSTIN" in x for x in labels) and all(set(x) >= {"label", "ok", "detail"}
                                                     for x in req.checks)
    html = c.get("/private/access").text
    assert "Your request is with our team" in html


@pytest.mark.parametrize("over", [
    {"gstin": "23ABCDE1234"}, {"phone": "12345"}, {"agree": False},
    {"work_kinds": []}, {"work_kinds": ["Rockets"]}, {"yearly": "a lot"},
    {"contact_name": ""}, {"unknown_field": 1},
])
def test_access_request_validation(env, over):
    c, u, store, sf = env
    as_(c, u["a"])
    r = c.post("/private/access", json=request_body(c, **over))
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert req_of(sf, u["a"]) is None


def test_papers_must_be_your_own_and_the_right_kind(env):
    c, u, store, sf = env
    as_(c, u["b"])
    b_doc = upload(c, "gst")
    as_(c, u["a"])
    r = c.post("/private/access", json=request_body(c, papers={**papers(c), "gst": b_doc}))
    assert r.status_code == 422
    wrong = papers(c)
    wrong["gst"] = wrong["pan"]             # a PAN card sent as the GST paper
    r = c.post("/private/access", json=request_body(c, papers=wrong))
    assert r.status_code == 422
    assert req_of(sf, u["a"]) is None


def test_cannot_send_again_while_waiting(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    r = c.post("/private/access", json=request_body(c))
    assert r.status_code == 409


def test_access_signed_out_and_without_storage(env, monkeypatch):
    c, u, *_ = env
    r = as_(c, None).post("/private/access", json={})
    assert r.status_code == 401
    monkeypatch.setattr(r2, "configured", lambda: False)
    html = as_(c, u["a"]).get("/private/access").text
    assert "coming soon" in html.lower()
    assert c.post("/private/access", json={}).status_code == 503


# ---- the Tenderleo team ------------------------------------------------------------------

def test_team_page_is_404_for_everyone_else(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    rid = req_of(sf, u["a"]).id
    for who in (None, u["a"], u["fakeboss"]):
        as_(c, who)
        assert c.get("/admin/private").status_code == 404
        assert decide(c, rid, "approve").status_code == 404
        assert c.get(f"/admin/private/paper/{rid}/gst").status_code == 404
    assert req_of(sf, u["a"]).status == "pending"
    html = as_(c, u["boss"]).get(f"/admin/private?id={rid}").text
    assert "Shree Logistics Pvt Ltd" in html and "Approve" in html
    assert 'style="' not in html


def test_unverified_admin_email_is_not_the_team(env):
    c, u, store, sf = env
    s = sf()
    s.get(User, u["boss"].id).email_verified = False
    s.commit()
    assert as_(c, u["boss"]).get("/admin/private").status_code == 404


def test_team_opens_only_papers_of_a_request(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    rid = req_of(sf, u["a"]).id
    as_(c, u["boss"])
    r = c.get(f"/admin/private/paper/{rid}/gst")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in r.headers["content-disposition"]
    assert c.get(f"/admin/private/paper/{rid}/udyam").status_code == 404   # not sent
    assert c.get(f"/admin/private/paper/{rid}/nope").status_code == 404
    assert c.get(f"/admin/private/paper/{rid + 99}/gst").status_code == 404


def test_ask_for_a_change_needs_a_reason_and_the_user_sees_it(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    rid = req_of(sf, u["a"]).id
    as_(c, u["boss"])
    assert decide(c, rid, "change").status_code == 422
    assert decide(c, rid, "change", reason="Authorisation letter is not signed.").status_code == 303
    req = req_of(sf, u["a"])
    assert req.status == "changes" and req.decided_by == ADMIN
    html = as_(c, u["a"]).get("/private/access").text
    assert "Authorisation letter is not signed." in html and "Send request" in html
    r = c.post("/private/access", json=request_body(c))
    assert r.status_code == 200 and req_of(sf, u["a"]).status == "pending"


def test_approve_lets_the_company_post_any_time(env):
    c, u, store, sf = env
    approved(c, u, sf)
    req = req_of(sf, u["a"])
    assert req.status == "approved" and req.decided_at is not None
    r = c.get("/private/post", follow_redirects=False)
    assert r.headers["location"] == "/private/new"
    html = c.get("/private/new").text
    assert "Verified buyer" in html and 'style="' not in html
    page_scripts(html)


def test_decisions_email_the_user(env):
    c, u, store, sf = env
    from app import mailer
    approved(c, u, sf)
    text = mailer.OUTBOX.read_text()
    assert "a@example.com" in text and "approved" in text.lower()


def test_reject_shows_the_reason_and_blocks_a_new_request_for_30_days(env):
    c, u, store, sf = env
    ask_access(c, u["a"])
    rid = req_of(sf, u["a"]).id
    as_(c, u["boss"])
    assert decide(c, rid, "reject").status_code == 422
    assert decide(c, rid, "reject", reason="The GSTIN is cancelled.").status_code == 303
    html = as_(c, u["a"]).get("/private/access").text
    assert "The GSTIN is cancelled." in html
    assert c.post("/private/access", json=request_body(c)).status_code == 409


def test_wrong_order_decisions_are_refused(env):
    c, u, store, sf = env
    approved(c, u, sf)
    rid = req_of(sf, u["a"]).id
    as_(c, u["boss"])
    assert decide(c, rid, "approve").status_code == 409        # already approved
    assert decide(c, rid, "nonsense").status_code == 422
    assert decide(c, rid, "revoke", reason="Fake tenders reported.").status_code == 303
    r = as_(c, u["a"]).get("/private/new", follow_redirects=False)
    assert r.headers["location"] == "/private/access"


# ---- posting -------------------------------------------------------------------------

def test_form_errors_keep_what_was_typed(env):
    c, u, store, sf = env
    approved(c, u, sf)
    r = save(c, title="Too short", scope="Also short")
    assert r.status_code == 422
    assert "Too short" in r.text and "Also short" in r.text
    p = sf().query(PrivateTender).one()          # page 1 was saved, page 2 was not
    assert p.title is None and p.status == "draft"
    r = save(c, pid=p.id, sub_end="yesterday", contact_email="nope")
    assert r.status_code == 422 and "nope" in r.text
    assert sf().get(PrivateTender, p.id).submission_end is None
    assert sf().query(Tender).count() == 0


@pytest.mark.parametrize("over", [
    {"title": ""}, {"work": "Rockets"}, {"scope": "short"}, {"state": "Atlantis"},
    {"district": "Pune"}, {"deadline": ""}, {"emd": "-5"}, {"contact_email": "x"},
    {"period_days": "abc"}, {"reference_no": ""}, {"pincode": "012345"},
])
def test_form_validation(env, over):
    c, u, store, sf = env
    approved(c, u, sf)
    assert save(c, **over).status_code == 422
    assert all(p.status == "draft" for p in sf().query(PrivateTender))
    assert sf().query(Tender).count() == 0


def test_review_page_shows_everything_before_sending(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    html = "".join(c.get(f"/private/{pid}/step/{n}").text for n in (1, 2, 3))
    for text in ("SLPL/ADM/2026/014", "Security guards and housekeeping staff", "Indore",
                 "Madhya Pradesh", "tenders@shreelogistics.in", "neha@shreelogistics.in",
                 "Unarmed security guard", "NIT.pdf", "Publish"):
        assert text in html, text
    assert sf().get(PrivateTender, pid).status == "draft"
    r = c.post(f"/private/{pid}/submit", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/private/{pid}/step/3?need=agree"
    assert "tick the box" in c.get(r.headers["location"]).text
    assert sf().get(PrivateTender, pid).status == "draft"


def test_a_good_tender_goes_live_by_itself(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = post_and_submit(c)
    s = sf()
    p = s.get(PrivateTender, pid)
    assert p.status == "live" and p.live_at is not None and all(x["ok"] for x in p.checks)
    t = s.get(Tender, p.tender_id)
    src = s.get(Source, t.source_id)
    assert src.name == pt.PRIVATE_SOURCE
    assert t.status == "open" and t.organization == "Shree Logistics Pvt Ltd"
    assert t.deadline == today_ist() + timedelta(days=12)
    assert "|Madhya Pradesh|" in t.states
    assert t.raw_payload["emd_amount"] == 20000
    assert float(t.estimated_value) == 2200000
    html = c.get(f"/private/{pid}").text
    assert "Your tender is live" in html and f"/t/{t.id}" in html


def test_live_tender_page_shows_private_and_hides_contact_from_strangers(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = post_and_submit(c)
    tid = sf().get(PrivateTender, pid).tender_id
    as_(c, u["b"])
    html = c.get(f"/t/{tid}").text
    assert "Verified buyer" in html and "Private" in html
    assert "tenders@shreelogistics.in" in html
    signed_out = as_(c, None).get(f"/t/{tid}").text
    assert "tenders@shreelogistics.in" not in signed_out and "Sign in" in signed_out
    for leak in ("9826041234", "Sanwer Road"):          # phone and site address
        assert leak not in signed_out and leak not in html
    api = c.get(f"/tenders/{tid}").text
    for leak in ("tenders@shreelogistics.in", "9826041234", "Sanwer Road"):
        assert leak not in api


@pytest.mark.parametrize("over, words", [
    ({"scope": "Guards needed for our warehouse. Call 98260 41234 for the site visit please."},
     "phone"),
    ({"scope": "Guards needed for our warehouse. Write to boss@shreelogistics.in for details."},
     "email"),
    ({"deadline": (today_ist() + timedelta(days=3)).isoformat(),
      "questions_until": ""}, "7 days"),
    ({"boq_item_2": "Call 98260 41234 for the site visit"}, "phone"),
    ({"emd": "900000"}, "EMD"),
])
def test_a_failed_check_holds_the_tender_for_the_team(env, over, words):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = post_and_submit(c, **over)
    s = sf()
    p = s.get(PrivateTender, pid)
    assert p.status == "held" and p.tender_id is None
    assert words.lower() in p.hold_reason.lower()
    assert s.query(Tender).count() == 0
    html = c.get(f"/private/{pid}").text
    assert "needs a person" in html.lower()
    # fixing it and sending again takes it live
    assert saved_id(save(c, pid=pid)) == pid
    submit_with_code(c, pid)
    assert sf().get(PrivateTender, pid).status == "live"


def test_same_title_twice_is_held(env):
    c, u, store, sf = env
    approved(c, u, sf)
    post_and_submit(c)
    pid = post_and_submit(c)
    p = sf().get(PrivateTender, pid)
    assert p.status == "held" and "already" in p.hold_reason.lower()


def test_monthly_limit(env, monkeypatch):
    c, u, store, sf = env
    monkeypatch.setattr(pt, "MONTHLY_LIMIT", 2)
    approved(c, u, sf)
    post_and_submit(c, title="Security guards for our Indore warehouse number one, 1 year")
    post_and_submit(c, title="Security guards for our Indore warehouse number two, 1 year")
    pid = post_and_submit(c, title="Security guards for our Indore warehouse number three, 1 yr")
    p = sf().get(PrivateTender, pid)
    assert p.status == "held" and "month" in p.hold_reason.lower()


def test_team_can_publish_or_reject_a_held_tender_and_take_one_down(env):
    c, u, store, sf = env
    approved(c, u, sf)
    held = post_and_submit(c, emd="900000")
    live = post_and_submit(c, title="Housekeeping staff for our Bhopal office, one year contract")
    as_(c, u["boss"])
    assert "EMD" in c.get("/admin/private?tab=held").text
    r = c.post(f"/admin/private/tender/{held}", data={"action": "publish"}, follow_redirects=False)
    assert r.status_code == 303 and sf().get(PrivateTender, held).status == "live"
    assert c.post(f"/admin/private/tender/{live}", data={"action": "remove"}).status_code == 422
    r = c.post(f"/admin/private/tender/{live}", data={"action": "remove", "reason": "Reported"},
               follow_redirects=False)
    s = sf()
    p = s.get(PrivateTender, live)
    assert r.status_code == 303 and p.status == "removed"
    assert s.get(Tender, p.tender_id).status == "cancelled"
    as_(c, u["a"])
    assert c.post(f"/admin/private/tender/{held}", data={"action": "remove", "reason": "x"}
                  ).status_code == 404


def test_unreviewed_tenders_never_reach_the_public(env):
    c, u, store, sf = env
    approved(c, u, sf)
    saved_id(save(c, title="A draft that nobody should see on the public site yet"))
    post_and_submit(c, title="A held one that nobody should see either, at all", emd="900000")
    assert sf().query(Tender).count() == 0
    assert "nobody should see" not in as_(c, None).get("/tenders?q=nobody").text


def test_only_the_owner_sees_or_changes_a_private_tender(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    as_(c, u["b"])
    assert c.get(f"/private/{pid}").status_code == 404
    assert c.get(f"/private/{pid}/review").status_code == 404
    assert c.get(f"/private/{pid}/edit").status_code == 404
    assert c.post(f"/private/{pid}/submit", data={"agree": "yes"}).status_code == 404
    for n in (1, 2, 3):
        assert c.get(f"/private/{pid}/step/{n}").status_code == 404
        assert c.post(f"/private/{pid}/step/{n}", data=form()).status_code == 404
    assert c.post(f"/private/{pid}/doc", content=PDF, headers={"X-Doc-Kind": "nit"}
                  ).status_code == 404
    assert c.get(f"/private/{pid}/doc/0").status_code == 404
    assert c.get(f"/private/{pid}/boq.csv").status_code == 404
    assert sf().get(PrivateTender, pid).company_id != sf().query(Company).filter_by(
        name="B Co").one().id


def test_a_live_tender_cannot_be_edited_or_sent_again(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = post_and_submit(c)
    assert c.get(f"/private/{pid}/edit").status_code == 409
    assert c.post(f"/private/{pid}/submit", data={"agree": "yes"}).status_code == 409
    assert sf().query(Tender).count() == 1


def test_my_list_shows_each_tender_with_its_state(env):
    c, u, store, sf = env
    approved(c, u, sf)
    post_and_submit(c)
    saved_id(save(c, title="Cleaning staff for our Dewas plant, six month contract"))
    html = c.get("/private").text
    assert "Live" in html and "Draft" in html and "Cleaning staff" in html


# ---- safe to deploy before the migration -------------------------------------------

def test_before_migration_0020_pages_say_coming_soon_and_the_site_works(env, monkeypatch):
    """Vercel does not run migrations: with the new tables missing, these pages
    answer 503 and nothing else on the site changes."""
    c, u, store, sf = env
    s = sf()
    s.add(Source(name="GeM", base_url="https://gem.gov.in"))
    s.flush()
    src = s.query(Source).one()
    s.add(Tender(source_id=src.id, external_ref="GEM/1", title="Supply of chairs",
                 source_url="https://gem.gov.in/x", deadline=today_ist() + timedelta(days=5)))
    s.commit()
    tid = s.query(Tender).one().id
    PrivateTender.__table__.drop(s.get_bind())
    BuyerAccessRequest.__table__.drop(s.get_bind())
    monkeypatch.setattr(pt, "_READY", False)
    as_(c, u["a"])
    for path in ("/private/post", "/private/access", "/private/new", "/private"):
        r = c.get(path, follow_redirects=False, headers={"accept": "text/html"})
        assert r.status_code == 503 and "opens soon" in r.text, path
    assert as_(c, u["boss"]).get("/admin/private").status_code == 503
    for path in ("/about", "/browse", f"/t/{tid}", "/"):
        assert c.get(path).status_code == 200, path
    assert "/private/post" in c.get("/about").text


def test_new_code_on_a_database_before_migration_0021_says_opens_soon(env, monkeypatch):
    """Vercel deploys code before anyone runs migrations. With the tables of
    0020 but not 0021's columns, the private pages must answer 503, not crash,
    and a private tender's page must still open."""
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    submit_with_code(c, pid)
    s = sf()
    tid = s.get(PrivateTender, pid).tender_id
    s.close()
    from sqlalchemy import text
    with sf().get_bind().begin() as conn:       # private_tenders as 0020 left it
        conn.execute(text("ALTER TABLE private_tenders RENAME COLUMN tender_no TO old_no"))
    monkeypatch.setattr(pt, "_READY", False)
    as_(c, u["a"])
    for path in ("/private", "/private/new", f"/private/{pid}", f"/private/{pid}/step/1",
                 "/private/access"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 503 and "opens soon" in r.text, path
    assert as_(c, u["boss"]).get("/admin/private").status_code == 503
    for who in (None, u["b"]):
        r = as_(c, who).get(f"/t/{tid}")
        assert r.status_code == 200 and "Basic details" not in r.text


def test_authorisation_letter_format_downloads(env):
    c, u, *_ = env
    r = as_(c, u["a"]).get("/private/letter.txt")
    assert r.status_code == 200 and "Shree Logistics Pvt Ltd" in r.text
    assert "attachment" in r.headers["content-disposition"]
    assert as_(c, None).get("/private/letter.txt").status_code == 200


def test_ordinary_numbers_in_the_scope_are_not_taken_for_phones(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = post_and_submit(c, scope="Area 40,000 sq ft, 6 guards in 3 shifts, budget code "
                                    "2026-27/118, GeM bid 5123456 and 120 days of work.")
    assert sf().get(PrivateTender, pid).status == "live"


# ---- the 4-digit email code before a tender is sent -----------------------------------

def test_send_for_review_emails_a_code_and_nothing_goes_live_yet(env):
    c, u, store, sf = env
    from app import mailer
    approved(c, u, sf)
    pid = saved_id(save(c))
    token = ask_code(c, pid)
    text = mailer.OUTBOX.read_text(encoding="utf-8")
    msg = text[text.rindex("--- to:"):]
    assert "a@example.com" in msg and re.search(r"code is \d{4}\b", msg)
    assert sf().get(PrivateTender, pid).status == "draft"
    assert sf().query(Tender).count() == 0
    html = c.get(f"/private/{pid}/step/3").text
    assert "Publish" in html
    r = confirm(c, pid, token, last_code())
    assert r.status_code == 303 and sf().get(PrivateTender, pid).status == "live"


def test_wrong_code_does_not_send(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    token = ask_code(c, pid)
    good = last_code()
    bad = "0000" if good != "0000" else "1111"
    r = confirm(c, pid, token, bad)
    assert r.status_code == 422 and "not right" in r.text
    assert sf().get(PrivateTender, pid).status == "draft"
    for junk in ("", "12", "abcd", "12345"):
        assert confirm(c, pid, token, junk).status_code == 422
    assert sf().get(PrivateTender, pid).status == "draft"


def test_code_is_only_for_this_tender_and_this_person(env):
    c, u, store, sf = env
    approved(c, u, sf)
    one = saved_id(save(c))
    two = saved_id(save(c, title="Housekeeping staff for our Bhopal office, one year contract"))
    token = ask_code(c, one)
    code = last_code()
    assert confirm(c, two, token, code).status_code == 422       # other tender
    assert sf().get(PrivateTender, two).status == "draft"
    assert confirm(c, one, token + "x", code).status_code == 422  # tampered token
    assert confirm(c, one, token, code).status_code == 303


def test_an_expired_code_asks_for_a_new_one(env, monkeypatch):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    monkeypatch.setattr(pt, "CODE_SECONDS", -1)
    token = ask_code(c, pid)
    r = confirm(c, pid, token, last_code())
    assert r.status_code == 422 and "expired" in r.text.lower()
    assert sf().get(PrivateTender, pid).status == "draft"


def test_five_wrong_tries_lock_the_code(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    token = ask_code(c, pid)
    good = last_code()
    bad = "0000" if good != "0000" else "1111"
    for _ in range(pt.CODE_TRIES):
        assert confirm(c, pid, token, bad).status_code == 422
    r = confirm(c, pid, token, good)
    assert r.status_code == 429
    assert sf().get(PrivateTender, pid).status == "draft"


def test_new_code_can_be_asked_for_but_not_without_limit(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    for _ in range(pt.CODES_PER_HOUR):
        ask_code(c, pid)
    r = c.post(f"/private/{pid}/submit", data={"agree": "yes"})
    assert r.status_code == 429


def test_code_page_hides_most_of_the_email_and_has_no_inline_style(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    r = c.post(f"/private/{pid}/submit", data={"agree": "yes"})
    assert "a@example.com" not in r.text and "a***@example.com" in r.text
    assert 'style="' not in r.text
    page_scripts(r.text)


def test_mail_failure_says_so_and_nothing_is_sent(env, monkeypatch):
    c, u, store, sf = env
    from app import mailer
    approved(c, u, sf)
    pid = saved_id(save(c))
    def down(*a, **k):
        raise OSError("smtp down")
    monkeypatch.setattr(mailer, "send", down)
    r = c.post(f"/private/{pid}/submit", data={"agree": "yes"})
    assert r.status_code == 502 and "smtp" not in r.text.lower()
    assert sf().get(PrivateTender, pid).status == "draft"
