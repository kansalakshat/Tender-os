"""Bidding on private tenders (PR 2): the bid page, fee and EMD, cover
documents, the BOQ sheet and CSV, freezing with an email code, the receipt,
resubmission and withdrawal, My bids, and clarification questions.
See app/private_bids.py.
"""
import csv
import importlib.util
import io
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

from app import private_bids as pb, r2
from app.documents import MAX_BYTES
from app.models import (Base, Company, PrivateBid, PrivateQuestion, PrivateTender, User,
                        WishlistItem, utcnow)
from tests.conftest import page_scripts
from tests.test_private_nit import PNG, live
from tests.test_private_tenders import (JPEG, PDF, approved, as_, env, last_code,  # noqa: F401
                                        save, saved_id)

GOOD = {"agree": "yes", "bidder_name": "Vikram Rathore", "bidder_role": "Director",
        "fee_mode": "paid", "fee_instrument": "Demand Draft", "fee_ref": "DD 004512",
        "fee_bank": "SBI Indore", "emd_mode": "paid", "emd_instrument": "NEFT / RTGS",
        "emd_ref": "UTR SBIN226001234", "emd_bank": "SBI Indore",
        "rate_1": "18500", "rate_2": "16250.50"}


def good(**over):
    d = dict(GOOD)
    d["fee_date"] = d["emd_date"] = (utcnow() + timedelta(hours=5, minutes=30)).date().isoformat()
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


@pytest.fixture
def t(env):
    """A live tender by company a (Shree Logistics); b is signed in to bid."""
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c)
    as_(c, u["b"])
    return pid


def third(sf, name="c"):
    s = sf()
    user = User(email=f"{name}@example.com", email_verified=True)
    s.add(user)
    s.flush()
    s.add(Company(user_id=user.id, name=f"{name.upper()} Security Services"))
    s.commit()
    return s.get(User, user.id)


def upload(c, pid, slot, data=PDF, ct="application/pdf", name="doc.pdf"):
    return c.post(f"/private/{pid}/bid/doc", content=data, headers={
        "Content-Type": ct, "X-Slot": slot, "X-Filename": name})


def all_docs(c, pid):
    for slot, name in (("1:0", "Fee proof.pdf"), ("1:1", "GST.pdf"), ("1:2", "PSARA.pdf")):
        assert upload(c, pid, slot, name=name).status_code == 201


def freeze(c, pid, **over):
    """Saves a complete bid and freezes it with the emailed code."""
    all_docs(c, pid)
    r = c.post(f"/private/{pid}/bid", data=good(go="freeze", **over), follow_redirects=False)
    assert r.status_code == 200 and "Enter the 4-digit code" in r.text, r.text[:3000]
    token = re.search(r'name=token value="([^"]+)"', r.text).group(1)
    r = c.post(f"/private/{pid}/bid/freeze", data={"token": token, "code": last_code()},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/private/{pid}/bid/receipt", r.text
    return r


def bid_of(sf, pid, user):
    s = sf()
    co = s.query(Company).filter_by(user_id=user.id).one()
    return s.query(PrivateBid).filter_by(tender_id=pid, company_id=co.id).one_or_none()


def set_tender(sf, pid, **cols):
    s = sf()
    p = s.get(PrivateTender, pid)
    for k, v in cols.items():
        if k in ("basic", "dates", "fee"):
            nit = dict(p.nit)
            nit[k] = {**nit[k], **v}
            p.nit = nit
        else:
            setattr(p, k, v)
    s.commit()


# ---- the database --------------------------------------------------------------------

def test_migration_0022_matches_the_models():
    spec = importlib.util.spec_from_file_location(
        "m0022", Path(__file__).parent.parent / "migrations/versions/0022_private_bids.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0022" and mod.down_revision == "0021"
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    new = {"private_bids", "private_questions"}
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[x for n, x in Base.metadata.tables.items()
                                             if n not in new])
    with engine.begin() as conn:
        mod.op = Operations(MigrationContext.configure(conn))
        mod.upgrade()
    insp = inspect(engine)
    for name in new:
        got = {c["name"]: c["nullable"] for c in insp.get_columns(name)}
        want = {c.name: c.nullable for c in Base.metadata.tables[name].columns}
        assert set(got) == set(want), (name, set(got) ^ set(want))
        assert all(got[k] == want[k] for k in want if k not in ("id", "created_at", "updated_at",
                                                                 "asked_at")), name
    uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("private_bids")}
    assert {("tender_id", "company_id"), ("tender_id", "bid_no")} <= uniques
    with engine.begin() as conn:
        mod.op = Operations(MigrationContext.configure(conn))
        mod.downgrade()
    assert not new & set(inspect(engine).get_table_names())


def test_before_migration_0022_bidding_says_opens_soon_and_the_site_works(env, monkeypatch):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c)
    tid = sf().get(PrivateTender, pid).tender_id
    s = sf()
    PrivateQuestion.__table__.drop(s.get_bind())
    PrivateBid.__table__.drop(s.get_bind())
    s.close()
    monkeypatch.setattr(pb, "_BIDS_READY", False)
    as_(c, u["b"])
    for path in (f"/private/{pid}/bid", "/private/bids"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 503 and "opens soon" in r.text, path
    r = c.get(f"/t/{tid}")
    assert r.status_code == 200 and "Basic details" in r.text and "/bid\"" not in r.text
    assert as_(c, u["a"]).get(f"/private/{pid}").status_code == 200


# ---- who can bid ------------------------------------------------------------------------

def test_tender_page_leads_into_bidding(env, t):
    c, u, store, sf = env
    tid = sf().get(PrivateTender, t).tender_id
    html = c.get(f"/t/{tid}").text
    assert f'href="/private/{t}/bid"' in html and "Ready to fill this tender" in html
    assert "Bids are made online on Tenderleo" in html
    assert "You posted this tender" in as_(c, u["a"]).get(f"/t/{tid}").text
    html = as_(c, None).get(f"/t/{tid}").text
    assert f"/login?next=/private/{t}/bid" in html


def test_bid_page_rules(env, t):
    c, u, store, sf = env
    r = c.get(f"/private/{t}/bid")
    assert r.status_code == 200
    for text in ("Agree to the terms", "Bidder details", "Tender fee", "EMD", "Cover documents",
                 "BOQ: your rates", "Freeze bid", "Seek clarification", "TDLEO_000001",
                 "₹1,000", "₹20,000", "Unarmed security guard", "PSARA licence"):
        assert text in r.text, text
    assert 'style="' not in r.text
    page_scripts(r.text)
    assert as_(c, None).get(f"/private/{t}/bid", follow_redirects=False).status_code == 303
    assert as_(c, u["a"]).get(f"/private/{t}/bid").status_code == 403
    assert as_(c, u["nocompany"]).get(f"/private/{t}/bid", follow_redirects=False) \
        .headers["location"] == "/profile"
    as_(c, u["b"])
    assert c.get("/private/999/bid").status_code == 404
    draft = as_(c, u["a"]) and saved_id(save(c, title="Cleaning staff for our Dewas plant, six month contract"))
    assert as_(c, u["b"]).get(f"/private/{draft}/bid").status_code == 404


def test_limited_tender_takes_bids_from_invited_companies_only(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c, tender_type="Limited", invited="c@example.com\nsomeone@else.in")
    assert as_(c, u["b"]).get(f"/private/{pid}/bid").status_code == 403
    assert as_(c, u["b"]).post(f"/private/{pid}/bid", data=good()).status_code == 403
    assert as_(c, third(sf)).get(f"/private/{pid}/bid").status_code == 200
    tid = sf().get(PrivateTender, pid).tender_id
    assert "Only the companies the buyer invited" in as_(c, u["b"]).get(f"/t/{tid}").text


def test_bids_are_taken_only_between_start_and_end(env, t):
    c, u, store, sf = env
    set_tender(sf, t, dates={"sub_start": (utcnow() + timedelta(days=1)).isoformat()})
    assert c.post(f"/private/{t}/bid", data=good()).status_code == 409
    assert "Bids open on" in c.get(f"/private/{t}/bid").text
    set_tender(sf, t, dates={"sub_start": None}, submission_end=utcnow() - timedelta(minutes=1))
    assert c.post(f"/private/{t}/bid", data=good()).status_code == 409
    assert upload(c, t, "1:0").status_code == 409
    html = c.get(f"/private/{t}/bid").text
    assert "Bids closed on" in html and 'name=go value=freeze' not in html


# ---- saving a bid ------------------------------------------------------------------------

def test_saving_keeps_a_draft_and_tracks_the_tender(env, t):
    c, u, store, sf = env
    r = c.post(f"/private/{t}/bid", data=good(), follow_redirects=False)
    assert r.status_code == 303
    b = bid_of(sf, t, u["b"])
    assert b.status == "draft" and b.bid_no is None and b.sealed is None
    assert b.draft["rates"] == ["18500.00", "16250.50"]
    assert b.draft["fee"]["instrument"] == "Demand Draft" and b.draft["bidder"]["role"] == "Director"
    s = sf()
    tid = s.get(PrivateTender, t).tender_id
    assert s.query(WishlistItem).filter_by(user_id=u["b"].id, tender_id=tid).one().participating
    html = c.get(f"/private/{t}/bid").text
    assert 'value="DD 004512"' in html and "₹1,76,002" in html     # 6x18500 + 4x16250.50
    assert "3 cover documents (step 5)" in html


@pytest.mark.parametrize("over, field", [
    ({"rate_1": "abc"}, "rate_1"), ({"rate_1": "0"}, "rate_1"), ({"rate_2": "10.555"}, "rate_2"),
    ({"rate_1": "99999999999"}, "rate_1"),
    ({"fee_instrument": "Bitcoin"}, "fee_instrument"),
    ({"fee_date": "2099-01-01"}, "fee_date"),
    ({"emd_mode": "exempt"}, "emd_mode"),           # becomes allowed below, not here
    ({"fee_ref": "<b>"}, "fee_ref"),
    ({"bidder_name": "x" * 90}, "bidder_name"),
])
def test_bid_validation(env, t, over, field):
    c, u, store, sf = env
    set_tender(sf, t, fee={"emd_exemption": False})
    r = c.post(f"/private/{t}/bid", data=good(**over))
    assert r.status_code == 422 and f'id="e-{field}"' in r.text, field
    assert bid_of(sf, t, u["b"]) is None


def test_freezing_needs_every_step(env, t):
    c, u, store, sf = env
    r = c.post(f"/private/{t}/bid", data=good(go="freeze", rate_2="", agree=None))
    assert r.status_code == 422 and "Still to do" in r.text
    for gap in ("agree to the terms", "3 cover documents", "a rate for every BOQ row"):
        assert gap in r.text, gap
    assert bid_of(sf, t, u["b"]).status == "draft"


def test_exemption_needs_the_certificate(env, t):
    c, u, store, sf = env
    all_docs(c, t)
    r = c.post(f"/private/{t}/bid", data=good(go="freeze", emd_mode="exempt"))
    assert r.status_code == 422 and "exemption certificate for the EMD" in r.text
    assert upload(c, t, "exempt", name="Udyam.pdf").status_code == 201
    r = c.post(f"/private/{t}/bid", data=good(go="freeze", emd_mode="exempt"))
    assert r.status_code == 200 and "Enter the 4-digit code" in r.text
    set_tender(sf, t, fee={"emd_exemption": False, "fee_exemption": False})
    assert upload(c, t, "exempt").status_code == 422


def test_a_tender_with_no_fee_or_emd_skips_those_steps(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c, tender_fee="0", emd="0", emd_bank="")
    as_(c, u["b"])
    html = c.get(f"/private/{pid}/bid").text
    assert "This tender has no tender fee." in html and "This tender has no emd." in html
    all_docs(c, pid)
    r = c.post(f"/private/{pid}/bid", data={"agree": "yes", "bidder_name": "Vikram",
                                           "bidder_role": "Director", "rate_1": "1",
                                           "rate_2": "2", "go": "freeze"})
    assert r.status_code == 200 and "Enter the 4-digit code" in r.text


# ---- documents ------------------------------------------------------------------------------

def test_cover_document_rules(env, t):
    c, u, store, sf = env
    assert upload(c, t, "9:9").status_code == 422
    assert upload(c, t, "1:0", b"MZ" + b"0" * 64).status_code == 415
    assert upload(c, t, "1:0", b"").status_code == 422
    assert upload(c, t, "1:0", b"%PDF-" + b"0" * MAX_BYTES).status_code == 413
    assert upload(c, t, "1:1", JPEG, "image/jpeg", "gst.jpg").status_code == 201
    first = upload(c, t, "1:0", name="DD scan.pdf").json()
    upload(c, t, "1:0", PNG, "image/png", "DD scan 2.png")             # replaces it
    docs = bid_of(sf, t, u["b"]).draft["docs"]
    assert sorted(d["name"] for d in docs) == ["DD scan 2.png", "gst.jpg"]
    assert {k for k in store if k.startswith("bids/")} == {d["key"] for d in docs}
    assert first["slot"] == "1:0"
    r = c.get(f"/private/{t}/bid/doc/1:1")
    assert r.status_code == 200 and r.content == JPEG and r.headers["x-content-type-options"] == "nosniff"
    r = c.post(f"/private/{t}/bid/doc/remove", data={"slot": "1:1"}, follow_redirects=False)
    assert r.status_code == 303 and len(bid_of(sf, t, u["b"]).draft["docs"]) == 1
    assert c.post(f"/private/{t}/bid/doc/remove", data={"slot": "1:1"}).status_code == 404


def test_nobody_else_sees_a_bidders_files(env, t):
    c, u, store, sf = env
    upload(c, t, "1:0")
    for who in (u["a"], third(sf)):                     # the buyer, another bidder
        assert as_(c, who).get(f"/private/{t}/bid/doc/1:0").status_code in (403, 404)
    assert as_(c, None).get(f"/private/{t}/bid/doc/1:0").status_code == 404


def test_uploads_need_storage(env, t, monkeypatch):
    c, u, store, sf = env
    monkeypatch.setattr(r2, "configured", lambda: False)
    assert upload(c, t, "1:0").status_code == 503
    assert "Upload is coming soon" in c.get(f"/private/{t}/bid").text


# ---- the BOQ CSV ------------------------------------------------------------------------------

def filled_csv(c, pid, rates=("18500", "16250.50"), edit=None):
    rows = list(csv.reader(io.StringIO(c.get(f"/private/{pid}/boq.csv").text)))
    for i, r in enumerate(rates):
        rows[3 + i][4] = r
    if edit:
        edit(rows)
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue().encode()


def test_a_filled_boq_csv_sets_the_rates(env, t):
    c, u, store, sf = env
    r = c.post(f"/private/{t}/bid/boq", content=filled_csv(c, t, ("18,500", "₹16250.50")))
    assert r.status_code == 200 and r.json()["total"] == "₹1,76,002"
    assert bid_of(sf, t, u["b"]).draft["rates"] == ["18500.00", "16250.50"]
    bom = b"\xef\xbb\xbf" + filled_csv(c, t, ("1", "2"))           # Excel adds a BOM
    assert c.post(f"/private/{t}/bid/boq", content=bom).status_code == 200


@pytest.mark.parametrize("edit, says", [
    (lambda rows: rows[3].__setitem__(2, "60"), "Row 1 was changed"),
    (lambda rows: rows[4].__setitem__(1, "Housekeeping"), "Row 2 was changed"),
    (lambda rows: rows.append(["3", "Extra", "1", "Lot", "5", ""]), "Do not add or remove rows"),
    (lambda rows: rows[3].__setitem__(4, ""), "Row 1 has no rate"),
    (lambda rows: rows[4].__setitem__(4, "-5"), "Row 2:"),
    (lambda rows: rows[0].__setitem__(0, "BOQ for TDLEO_000099"), "another tender"),
    (lambda rows: rows.__setitem__(2, ["No", "header"]), "not the BOQ file"),
])
def test_a_changed_boq_csv_is_refused(env, t, edit, says):
    c, u, store, sf = env
    r = c.post(f"/private/{t}/bid/boq", content=filled_csv(c, t, edit=edit))
    assert r.status_code == 422 and says in r.json()["detail"], r.json()
    assert bid_of(sf, t, u["b"]) is None


def test_a_boq_csv_that_is_not_text_or_too_big_is_refused(env, t):
    c, u, store, sf = env
    assert c.post(f"/private/{t}/bid/boq", content=b"\xff\xfe\x00bad").status_code == 422
    assert c.post(f"/private/{t}/bid/boq", content=b"a" * 200_001).status_code == 413


# ---- freezing, the receipt and the Bid ID -------------------------------------------------------

def test_freezing_seals_the_bid_and_gives_a_receipt(env, t):
    c, u, store, sf = env
    from app import mailer
    freeze(c, t)
    b = bid_of(sf, t, u["b"])
    assert b.status == "submitted" and b.bid_no == 1 and b.submitted_at
    s = b.sealed
    assert s["bid_id"] == "BID_TDLEO_000001_0001" and s["total"] == "176002.00"
    assert [r["amount"] for r in s["boq"]] == ["111000.00", "65002.00"]
    assert re.fullmatch(r"[0-9a-f]{64}", s["digest"]) and len(s["docs"]) == 3
    html = c.get(f"/private/{t}/bid/receipt").text
    for text in ("BID_TDLEO_000001_0001", "TDLEO_000001", "SLPL/ADM/2026/014", "B Co",
                 "Vikram Rathore, Director", "PSARA.pdf", s["digest"], "DD 004512"):
        assert text in html, text
    assert "18500" not in html and "1,76,002" not in html               # no prices on it
    mail = mailer.OUTBOX.read_text(encoding="utf-8")
    assert "Bid received: BID_TDLEO_000001_0001" in mail and s["digest"] in mail
    assert "BID_TDLEO_000001_0001" in c.get(f"/private/{t}/bid").text
    assert as_(c, u["a"]).get(f"/private/{t}/bid/receipt").status_code == 404


def test_bid_numbers_count_up_per_tender(env, t):
    c, u, store, sf = env
    freeze(c, t)
    as_(c, third(sf))
    freeze(c, t)
    assert bid_of(sf, t, u["b"]).bid_no == 1
    s = sf()
    nos = sorted(b.sealed["bid_id"] for b in s.query(PrivateBid).filter_by(tender_id=t))
    assert nos == ["BID_TDLEO_000001_0001", "BID_TDLEO_000001_0002"]


def test_a_wrong_or_old_code_does_not_freeze(env, t):
    c, u, store, sf = env
    all_docs(c, t)
    r = c.post(f"/private/{t}/bid", data=good(go="freeze"))
    token = re.search(r'name=token value="([^"]+)"', r.text).group(1)
    wrong = "0000" if last_code() != "0000" else "1111"
    r = c.post(f"/private/{t}/bid/freeze", data={"token": token, "code": wrong})
    assert r.status_code == 422 and "not right" in r.text
    r = c.post(f"/private/{t}/bid/freeze", data={"token": token + "x", "code": last_code()})
    assert r.status_code == 422
    assert bid_of(sf, t, u["b"]).status == "draft"
    # another person's token cannot freeze this bid
    other = third(sf)
    as_(c, other)
    all_docs(c, t)
    c.post(f"/private/{t}/bid", data=good())
    r = c.post(f"/private/{t}/bid/freeze", data={"token": token, "code": last_code()})
    assert r.status_code == 422 and bid_of(sf, t, other).status == "draft"


def test_a_code_after_bids_close_does_not_freeze(env, t):
    c, u, store, sf = env
    all_docs(c, t)
    r = c.post(f"/private/{t}/bid", data=good(go="freeze"))
    token = re.search(r'name=token value="([^"]+)"', r.text).group(1)
    set_tender(sf, t, submission_end=utcnow() - timedelta(seconds=1))
    r = c.post(f"/private/{t}/bid/freeze", data={"token": token, "code": last_code()})
    assert r.status_code == 409 and "Bids closed" in r.text
    assert bid_of(sf, t, u["b"]).status == "draft"


def test_resubmission_replaces_the_sealed_bid_and_keeps_its_id(env, t):
    c, u, store, sf = env
    freeze(c, t)
    old = bid_of(sf, t, u["b"]).sealed
    freeze(c, t, rate_1="17999")
    b = bid_of(sf, t, u["b"])
    assert b.bid_no == 1 and b.sealed["boq"][0]["rate"] == "17999.00"
    assert b.sealed["digest"] != old["digest"]
    assert {k for k in store if k.startswith("bids/")} == {d["key"] for d in b.sealed["docs"]}


def test_without_resubmission_a_frozen_bid_cannot_change(env, t):
    c, u, store, sf = env
    set_tender(sf, t, basic={"allow_resubmission": False})
    freeze(c, t)
    assert c.post(f"/private/{t}/bid", data=good(rate_1="1")).status_code == 409
    assert upload(c, t, "1:0").status_code == 409
    html = c.get(f"/private/{t}/bid").text
    assert "does not allow resubmission" in html and "Withdraw bid" in html


def test_withdrawal_up_to_twice(env, t):
    c, u, store, sf = env
    from app import mailer
    freeze(c, t)
    r = c.post(f"/private/{t}/bid/withdraw", data={})
    assert r.status_code == 422 and "Tick the box" in r.text
    for n in (1, 2):
        r = c.post(f"/private/{t}/bid/withdraw", data={"confirm": "yes"}, follow_redirects=False)
        assert r.status_code == 303
        b = bid_of(sf, t, u["b"])
        assert b.status == "withdrawn" and b.sealed is None and b.withdrawals == n
        assert "Bid withdrawn: BID_TDLEO_000001_0001" in mailer.OUTBOX.read_text(encoding="utf-8")
        assert c.get(f"/private/{t}/bid/receipt").status_code == 404
        freeze(c, t)
        assert bid_of(sf, t, u["b"]).bid_no == 1
    assert "Withdraw bid" not in c.get(f"/private/{t}/bid").text
    assert c.post(f"/private/{t}/bid/withdraw", data={"confirm": "yes"}).status_code == 409


def test_withdrawal_rules(env, t):
    c, u, store, sf = env
    assert c.post(f"/private/{t}/bid/withdraw", data={"confirm": "yes"}).status_code == 409
    freeze(c, t)
    set_tender(sf, t, basic={"allow_withdrawal": False})
    assert c.post(f"/private/{t}/bid/withdraw", data={"confirm": "yes"}).status_code == 409
    set_tender(sf, t, basic={"allow_withdrawal": True},
               submission_end=utcnow() - timedelta(seconds=1))
    assert c.post(f"/private/{t}/bid/withdraw", data={"confirm": "yes"}).status_code == 409
    assert bid_of(sf, t, u["b"]).status == "submitted"


# ---- My bids and the buyer's side ------------------------------------------------------------

def test_my_bids_lists_every_bid(env, t):
    c, u, store, sf = env
    assert "No bids yet" in c.get("/private/bids").text
    freeze(c, t)
    html = c.get("/private/bids").text
    assert "BID_TDLEO_000001_0001" in html and "Submitted" in html and "Receipt" in html
    assert "BID_TDLEO" not in as_(c, u["a"]).get("/private/bids").text
    assert as_(c, None).get("/private/bids", follow_redirects=False).status_code == 303


def test_the_buyer_sees_how_many_bids_only_after_close_and_nothing_inside(env, t):
    c, u, store, sf = env
    freeze(c, t)
    html = as_(c, u["a"]).get(f"/private/{t}").text
    assert "Bids are sealed" in html and "received" not in html
    set_tender(sf, t, submission_end=utcnow() - timedelta(seconds=1))
    html = c.get(f"/private/{t}").text
    assert "1 bid received." in html
    for secret in ("B Co", "18500", "1,76,002", "PSARA.pdf", "Vikram", "DD 004512"):
        assert secret not in html, secret
    tid = sf().get(PrivateTender, t).tender_id
    for page in (c.get(f"/t/{tid}").text, as_(c, None).get(f"/t/{tid}").text,
                 c.get(f"/tenders/{tid}").text):
        assert "18500" not in page and "Vikram" not in page


# ---- clarifications ------------------------------------------------------------------------------

def ask(c, pid, q="Is the uniform cost part of the rate, or paid separately by you?"):
    return c.post(f"/private/{pid}/questions", data={"question": q}, follow_redirects=False)


def test_ask_and_answer(env, t):
    c, u, store, sf = env
    from app import mailer
    assert ask(c, t).status_code == 303
    assert "New question on TDLEO_000001" in mailer.OUTBOX.read_text(encoding="utf-8")
    assert "Waiting for the buyer" in c.get(f"/private/{t}/bid").text
    q = sf().query(PrivateQuestion).one()
    tid = sf().get(PrivateTender, t).tender_id
    assert "uniform cost" not in c.get(f"/t/{tid}").text          # not public until answered
    as_(c, u["a"])
    html = c.get(f"/private/{t}").text
    assert "uniform cost" in html and "Publish answer" in html and "B Co" not in html
    r = c.post(f"/private/{t}/questions/{q.id}/answer",
               data={"answer": "Uniforms are part of the rate."}, follow_redirects=False)
    assert r.status_code == 303
    assert "The buyer answered on TDLEO_000001" in mailer.OUTBOX.read_text(encoding="utf-8")
    for who in (None, third(sf)):
        html = as_(c, who).get(f"/t/{tid}").text
        assert "Clarifications" in html and "Uniforms are part of the rate." in html
        assert "B Co" not in html
    assert "Uniforms are part of the rate." in as_(c, u["b"]).get(f"/private/{t}/bid").text


def test_question_rules(env, t):
    c, u, store, sf = env
    assert ask(c, t, "short").status_code == 422
    r = ask(c, t, "Please call me on 98260 41234 about the site visit.")
    assert r.status_code == 422 and "leave out phone numbers" in r.text
    for i in range(5):
        assert ask(c, t, f"Question number {i} about the guard shifts?").status_code == 303
    assert ask(c, t).status_code == 409
    other = third(sf)
    set_tender(sf, t, dates={"clar_end": (utcnow() - timedelta(minutes=1)).isoformat()})
    assert ask(as_(c, other), t).status_code == 409
    assert "Send question" not in c.get(f"/private/{t}/bid").text
    assert ask(as_(c, u["a"]), t).status_code == 403                   # the buyer itself


def test_only_the_buyer_answers_and_only_while_bids_are_open(env, t):
    c, u, store, sf = env
    ask(c, t)
    q = sf().query(PrivateQuestion).one()
    url = f"/private/{t}/questions/{q.id}/answer"
    assert c.post(url, data={"answer": "Yes"}).status_code == 404       # the asker
    assert as_(c, third(sf)).post(url, data={"answer": "Yes"}).status_code == 404
    as_(c, u["a"])
    assert c.post(url, data={"answer": ""}).status_code == 422
    set_tender(sf, t, submission_end=utcnow() - timedelta(seconds=1))
    assert c.post(url, data={"answer": "Too late"}).status_code == 409
    assert sf().get(PrivateQuestion, q.id).answer is None


def test_bid_pages_need_no_inline_styles(env, t):
    c, u, store, sf = env
    freeze(c, t)
    for path in (f"/private/{t}/bid", f"/private/{t}/bid/receipt", "/private/bids"):
        r = c.get(path)
        assert r.status_code == 200 and 'style="' not in r.text and "<style" not in r.text, path
        page_scripts(r.text)


def test_inr_and_bid_codes():
    assert pb.inr(1922078) == "₹19,22,078" and pb.inr("1250.5") == "₹1,250.50"
    assert pb.inr(999) == "₹999" and pb.inr(None) == ""
    p, b = PrivateTender(tender_no=118), PrivateBid(bid_no=7)
    assert pb.bid_code(p, b) == "BID_TDLEO_000118_0007"
    assert pb.bid_code(p, PrivateBid()) == ""
