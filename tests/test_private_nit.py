"""Private tenders, govt style (PR1): the three Create tender pages, tender
documents and the BOQ, the Tender ID (TDLEO_000001 upward) and the notice on
the tender page. See app/private_nit.py.

Written as the specification of what must hold; the helpers come from
tests/test_private_tenders.py so both files fill the pages the same way.
"""
import csv
import io
import re
from datetime import datetime, timedelta

import pytest

from app import private_nit as nit, r2
from app.documents import MAX_BYTES
from app.models import PrivateTender, Tender, today_ist
from tests.conftest import page_scripts
from tests.test_private_tenders import (JPEG, PDF, approved, as_, at, env, form,  # noqa: F401
                                        save, saved_id, submit_with_code, _part)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def live(c, **over):
    pid = saved_id(save(c, **over))
    submit_with_code(c, pid)
    return pid


def page1(c, pid=None, **over):
    f = form(**over)
    return c.post(f"/private/{pid}/step/1" if pid else "/private/step/1", data=_part(f, 1),
                  follow_redirects=False)


def draft_id(c, **over):
    r = page1(c, **over)
    assert r.status_code == 303, r.text[:2000]
    return int(re.fullmatch(r"/private/(\d+)/step/2", r.headers["location"]).group(1))


def upload(c, pid, data=PDF, kind="nit", ct="application/pdf", name="NIT.pdf"):
    return c.post(f"/private/{pid}/doc", content=data, headers={
        "Content-Type": ct, "X-Doc-Kind": kind, "X-Filename": name})


# ---- Tender ID ---------------------------------------------------------------------

def test_tender_ids_start_at_tdleo_000001_and_go_up_in_order(env):
    c, u, store, sf = env
    approved(c, u, sf)
    one = live(c)
    draft = saved_id(save(c, title="Cleaning staff for our Dewas plant, six month contract"))
    two = live(c, title="Housekeeping staff for our Bhopal office, one year contract")
    s = sf()
    p1, p2, d = s.get(PrivateTender, one), s.get(PrivateTender, two), s.get(PrivateTender, draft)
    assert (p1.tender_no, p2.tender_no, d.tender_no) == (1, 2, None)
    assert s.get(Tender, p1.tender_id).external_ref == "TDLEO_000001"
    assert s.get(Tender, p2.tender_id).external_ref == "TDLEO_000002"
    assert nit.tender_code(118) == "TDLEO_000118" and nit.tender_code(None) == ""
    html = c.get(f"/t/{p1.tender_id}").text
    assert "TDLEO_000001" in html
    assert "TDLEO_000001" in c.get("/private").text
    assert "TDLEO_000002" in c.get(f"/private/{two}").text


def test_a_held_tender_gets_its_id_only_when_the_team_publishes_it(env):
    c, u, store, sf = env
    approved(c, u, sf)
    held = live(c, emd="900000")
    assert sf().get(PrivateTender, held).tender_no is None
    live(c, title="Housekeeping staff for our Bhopal office, one year contract")
    as_(c, u["boss"])
    c.post(f"/admin/private/tender/{held}", data={"action": "publish"})
    p = sf().get(PrivateTender, held)
    assert p.status == "live" and p.tender_no == 2
    assert sf().get(Tender, p.tender_id).external_ref == "TDLEO_000002"


def test_a_number_is_never_given_twice_even_after_a_take_down(env):
    c, u, store, sf = env
    approved(c, u, sf)
    first = live(c)
    as_(c, u["boss"])
    c.post(f"/admin/private/tender/{first}", data={"action": "remove", "reason": "Reported"})
    as_(c, u["a"])
    nxt = live(c, title="Housekeeping staff for our Bhopal office, one year contract")
    assert sf().get(PrivateTender, nxt).tender_no == 2


# ---- page 1: basic details and covers ----------------------------------------------

def test_page1_saves_a_draft_and_goes_to_page2(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c, covers="3", cover2_docs="Technical bid\nWork orders of similar work")
    p = sf().get(PrivateTender, pid)
    assert p.status == "draft" and p.reference_no == "SLPL/ADM/2026/014" and p.title is None
    b = p.nit["basic"]
    assert b["tender_type"] == "Open" and b["covers"] == 3 and b["payment_mode"] == "Offline"
    assert b["instruments"] == ["Demand Draft", "NEFT / RTGS"] and b["invited"] == []
    assert [(x["cover"], x["type"]) for x in p.nit["cover_docs"]] == [
        (1, "Fee"), (2, "PQ / Technical"), (3, "Finance")]
    assert p.nit["cover_docs"][2]["docs"] == ["BOQ (price sheet)"]
    assert "Draft, not named yet" in c.get("/private").text
    html = c.get(f"/private/{pid}/step/1").text
    assert "Work orders of similar work" in html and "SLPL/ADM/2026/014" in html


def test_one_cover_holds_the_boq_too(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c, covers="1")
    docs = sf().get(PrivateTender, pid).nit["cover_docs"]
    assert len(docs) == 1 and docs[0]["docs"][-1] == "BOQ (price sheet)"


@pytest.mark.parametrize("over, field", [
    ({"tender_type": "Limited", "invited": ""}, "invited"),
    ({"tender_type": "Single", "invited": "a@x.com\nb@y.com"}, "invited"),
    ({"tender_type": "Limited", "invited": "not an email"}, "invited"),
    ({"tender_type": "Global"}, "tender_type"),
    ({"covers": "5"}, "covers"),
    ({"covers": "3", "cover2_docs": ""}, "cover2_docs"),
    ({"cover1_docs": ""}, "cover1_docs"),
    ({"instruments": []}, "instruments"),
    ({"instruments": ["Bitcoin"]}, "instruments"),
    ({"allow_withdrawal": "maybe"}, "allow_withdrawal"),
    ({"reference_no": "<script>"}, "reference_no"),
])
def test_page1_validation(env, over, field):
    c, u, store, sf = env
    approved(c, u, sf)
    r = page1(c, **over)
    assert r.status_code == 422 and f'id="e-{field}"' in r.text, field
    assert sf().query(PrivateTender).count() == 0


def test_invited_companies_are_kept_but_open_tenders_drop_them(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c, tender_type="Limited", invited="one@agency.in\ntwo@agency.in\none@agency.in")
    assert sf().get(PrivateTender, pid).nit["basic"]["invited"] == ["one@agency.in", "two@agency.in"]
    page1(c, pid=pid, tender_type="Open", invited="one@agency.in")
    assert sf().get(PrivateTender, pid).nit["basic"]["invited"] == []


# ---- page 2: fee, EMD, work item, BOQ ------------------------------------------------

def test_page2_saves_the_work_item_and_the_boq(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c, boq_item_5="Supervisor", boq_qty_5="1", boq_unit_5="Persons per month"))
    p = sf().get(PrivateTender, pid)
    assert p.title.startswith("Security guards") and p.state == "Madhya Pradesh"
    assert p.must_have.startswith("GST") and int(p.budget_max) == 2200000 and int(p.emd) == 20000
    assert p.nit["boq"] == [
        {"item": "Unarmed security guard, 8 hour shift", "qty": "6", "unit": "Persons per month"},
        {"item": "Housekeeping staff, 8 hour shift", "qty": "4", "unit": "Persons per month"},
        {"item": "Supervisor", "qty": "1", "unit": "Persons per month"}]
    assert p.nit["work"]["pincode"] == "452015" and p.nit["work"]["bid_validity_days"] == 90
    assert p.nit["fee"]["emd_bank"].startswith("HDFC")


def test_emd_as_a_percentage_is_worked_out_from_the_value(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c, emd_type="Percentage", emd_percent="2", emd=""))
    assert int(sf().get(PrivateTender, pid).emd) == 44000
    r = save(c, pid=pid, emd_type="Percentage", emd_percent="2", tender_value="")
    assert r.status_code == 422 and 'id="e-tender_value"' in r.text


@pytest.mark.parametrize("over, field", [
    ({"emd_bank": ""}, "emd_bank"),
    ({"emd_type": "Percentage", "emd_percent": "50"}, "emd_percent"),
    ({"bid_validity_days": "10"}, "bid_validity_days"),
    ({"boq_unit_1": "Furlongs"}, "boq_unit_1"),
    ({"boq_item_1": "ab"}, "boq_item_1"),
    ({"boq_qty_1": "0"}, "boq_qty_1"),
    ({"tender_fee": "abc"}, "tender_fee"),
])
def test_page2_validation(env, over, field):
    c, u, store, sf = env
    approved(c, u, sf)
    r = save(c, **over)
    assert r.status_code == 422 and f'id="e-{field}"' in r.text, field
    assert sf().query(PrivateTender).one().title is None


def test_a_tender_needs_at_least_one_boq_item(env):
    c, u, store, sf = env
    approved(c, u, sf)
    r = save(c, boq_item_1="", boq_qty_1="", boq_unit_1="", boq_item_2="", boq_qty_2="",
             boq_unit_2="")
    assert r.status_code == 422 and "at least one item" in r.text


def test_typed_boq_rows_are_drawn_again_after_an_error(env):
    c, u, store, sf = env
    approved(c, u, sf)
    r = save(c, title="", boq_item_14="Extra guard on festival days", boq_qty_14="2",
             boq_unit_14="Persons")
    assert r.status_code == 422
    assert 'name="boq_item_15"' in r.text and "Extra guard on festival days" in r.text
    assert 'name="boq_item_51"' not in r.text


# ---- page 3: dates, documents, openers ------------------------------------------------

def test_dates_are_typed_in_india_time_and_kept_in_utc(env):
    c, u, store, sf = env
    approved(c, u, sf)
    day = today_ist() + timedelta(days=12)
    pid = saved_id(save(c))
    p = sf().get(PrivateTender, pid)
    assert p.submission_end == datetime(day.year, day.month, day.day, 11, 30)  # 17:00 IST
    assert p.deadline == day
    assert p.opening_at == p.submission_end + timedelta(days=1) - timedelta(hours=6)
    assert f'value="{at(day)}"' in c.get(f"/private/{pid}/step/3").text


@pytest.mark.parametrize("over, field", [
    ({"clar_end": at(today_ist() + timedelta(days=13))}, "clar_end"),
    ({"opening_at": at(today_ist() + timedelta(days=11))}, "opening_at"),
    ({"opening_at": at(today_ist() + timedelta(days=50))}, "opening_at"),
    ({"sub_start": at(today_ist() + timedelta(days=13))}, "sub_start"),
    ({"sub_end": at(today_ist() - timedelta(days=1))}, "sub_end"),
    ({"sub_end": at(today_ist() + timedelta(days=400))}, "sub_end"),
    ({"opener2_email": "a@example.com"}, "opener2_email"),
    ({"opener2_email": "x"}, "opener2_email"),
    ({"tia_role": ""}, "tia_role"),
    ({"clar_end": "2026-13-45T99:00"}, "clar_end"),
])
def test_page3_validation(env, over, field):
    c, u, store, sf = env
    approved(c, u, sf)
    r = save(c, **over)
    assert r.status_code == 422 and f'id="e-{field}"' in r.text, field
    assert sf().query(PrivateTender).one().submission_end is None


def test_publish_needs_the_nit_and_every_page(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c)
    r = c.post(f"/private/{pid}/step/3", data=_part(form(go="publish", agree="yes"), 3),
               follow_redirects=False)
    assert r.status_code == 422 and "Still to do" in r.text and "page 2" in r.text
    assert "NIT" in r.text
    assert sf().get(PrivateTender, pid).status == "draft"


def test_publish_sends_the_email_code_then_goes_live(env):
    c, u, store, sf = env
    from tests.test_private_tenders import confirm, last_code
    approved(c, u, sf)
    pid = saved_id(save(c))
    r = c.post(f"/private/{pid}/step/3", data=_part(form(go="publish", agree="yes"), 3),
               follow_redirects=False)
    assert r.status_code == 200 and "Enter the 4-digit code" in r.text
    token = re.search(r'name=token value="([^"]+)"', r.text).group(1)
    assert confirm(c, pid, token, last_code()).status_code == 303
    assert sf().get(PrivateTender, pid).tender_no == 1


def test_publish_without_the_tick_comes_back_and_says_so(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    r = c.post(f"/private/{pid}/step/3", data=_part(form(go="publish"), 3),
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("need=agree")


# ---- tender documents ----------------------------------------------------------------

def test_nit_upload_rules(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c)
    assert upload(c, pid, JPEG, ct="image/jpeg").status_code == 415          # NIT is a PDF
    assert upload(c, pid, b"MZ" + b"0" * 64, kind="other").status_code == 415
    assert upload(c, pid, b"", kind="other").status_code == 422
    assert upload(c, pid, kind="poster").status_code == 422
    assert upload(c, pid, b"%PDF-" + b"0" * MAX_BYTES).status_code == 413
    assert upload(c, pid, PNG, kind="other", ct="image/png", name="site plan.png"
                  ).status_code == 201
    first = upload(c, pid)
    assert first.status_code == 201 and first.json()["name"] == "NIT.pdf"
    upload(c, pid, name="NIT v2.pdf")                       # a new NIT replaces the old
    docs = sf().get(PrivateTender, pid).docs
    assert [d["name"] for d in docs] == ["site plan.png", "NIT v2.pdf"]
    private_files = {k for k in store if k.startswith("private/")}
    assert private_files == {d["key"] for d in docs}         # the old NIT file is gone
    for _ in range(nit.MAX_DOCS - 2):
        assert upload(c, pid, kind="tender").status_code == 201
    assert upload(c, pid, kind="tender").status_code == 409


def test_removing_a_document_deletes_the_file(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c)
    upload(c, pid)
    key = sf().get(PrivateTender, pid).docs[0]["key"]
    r = c.post(f"/private/{pid}/doc/0/delete", follow_redirects=False)
    assert r.status_code == 303 and key not in store and sf().get(PrivateTender, pid).docs == []
    assert c.post(f"/private/{pid}/doc/0/delete").status_code == 404


def test_uploads_need_storage_and_a_signed_in_owner(env, monkeypatch):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = draft_id(c)
    assert as_(c, None).post(f"/private/{pid}/doc", content=PDF,
                             headers={"X-Doc-Kind": "nit"}).status_code == 401
    as_(c, u["a"])
    monkeypatch.setattr(r2, "configured", lambda: False)
    assert upload(c, pid).status_code == 503
    assert "coming soon" in c.get(f"/private/{pid}/step/3").text


def test_documents_and_boq_are_private_until_live_then_public(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = saved_id(save(c))
    assert c.get(f"/private/{pid}/doc/0").status_code == 200          # the owner
    for who in (None, u["b"]):
        as_(c, who)
        assert c.get(f"/private/{pid}/doc/0").status_code == 404
        assert c.get(f"/private/{pid}/boq.csv").status_code == 404
    as_(c, u["a"])
    submit_with_code(c, pid)
    as_(c, None)
    r = c.get(f"/private/{pid}/doc/0")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in r.headers["content-disposition"]
    assert c.get(f"/private/{pid}/doc/9").status_code == 404
    r = c.get(f"/private/{pid}/boq.csv")
    assert r.status_code == 200 and "BOQ_TDLEO_000001.csv" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[2][:4] == ["Sl", "Item", "Quantity", "Unit"]
    assert rows[3][:4] == ["1", "Unarmed security guard, 8 hour shift", "6", "Persons per month"]
    assert len(rows) == 5


def test_boq_csv_cannot_carry_a_spreadsheet_formula(env):
    p = PrivateTender(nit={"boq": [{"item": "=HYPERLINK(\"http://x\")", "qty": "1",
                                    "unit": "Lot"}]}, tender_no=7, reference_no="R")
    rows = list(csv.reader(io.StringIO(nit.boq_csv(p))))
    assert rows[3][1].startswith("'=")


# ---- the tender page -------------------------------------------------------------------

def test_tender_page_shows_the_notice_like_a_govt_portal(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c, prebid="20 Dec 2026, 11 AM, at our Indore office")
    tid = sf().get(PrivateTender, pid).tender_id
    html = as_(c, u["b"]).get(f"/t/{tid}").text
    for text in ("TDLEO_000001", "Basic details", "SLPL/ADM/2026/014", "Service Contract",
                 "Covers information", "PSARA licence", "Tender fee and EMD", "₹20,000", "₹22,00,000",
                 "HDFC0001234", "Work item details", "452015", "Critical dates",
                 "Bid Submission End", "5:00 PM", "Download BOQ (CSV)", "NIT.pdf",
                 "Tender Inviting Authority", "Admin Manager", "tenders@shreelogistics.in",
                 "20 Dec 2026, 11 AM", "Ready to fill this tender"):
        assert text in html, text
    assert 'style="' not in html
    page_scripts(html)


def test_tender_page_and_api_never_show_the_private_parts(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c, tender_type="Limited", invited="secret.invitee@agency.in")
    tid = sf().get(PrivateTender, pid).tender_id
    signed_in = as_(c, u["b"]).get(f"/t/{tid}").text
    signed_out = as_(c, None).get(f"/t/{tid}").text
    api = c.get(f"/tenders/{tid}").text
    for page in (signed_in, signed_out, api):
        for leak in ("Neha Verma", "neha@shreelogistics.in", "secret.invitee@agency.in",
                     "Sanwer Road", "a@example.com"):
            assert leak not in page, leak
    for page in (signed_out, api):
        assert "HDFC0001234" not in page and "tenders@shreelogistics.in" not in page
    assert "only the companies the buyer invited" in signed_out
    assert "Sign in to see" in signed_out


def test_a_hidden_value_is_not_published_anywhere(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c, hide_value="yes")
    s = sf()
    t = s.get(Tender, s.get(PrivateTender, pid).tender_id)
    assert t.estimated_value is None and "budget_range" not in t.raw_payload
    for page in (as_(c, u["b"]).get(f"/t/{t.id}").text, c.get(f"/tenders/{t.id}").text):
        assert "22,00,000" not in page and "2200000" not in page and "22 lakh" not in page.lower()


def test_raw_payload_carries_the_public_notice_fields_only(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c)
    s = sf()
    raw = s.get(Tender, s.get(PrivateTender, pid).tender_id).raw_payload
    assert raw["tender_id"] == "TDLEO_000001" and raw["reference_no"] == "SLPL/ADM/2026/014"
    assert raw["covers"] == 2 and raw["contract_period"] == "365 days"
    assert raw["bid_submission_end"].endswith("5:00 PM") and raw["bid_opening"].endswith("11:00 AM")
    assert not {"emd_bank", "openers", "invited", "site_address", "contact_email"} & set(raw)


# ---- the pages themselves ---------------------------------------------------------------

def test_create_pages_have_no_inline_style_and_load_only_static_scripts(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pages = [c.get("/private/new")]
    pid = saved_id(save(c))
    pages += [c.get(f"/private/{pid}/step/{n}") for n in (1, 2, 3)]
    for r in pages:
        assert r.status_code == 200
        assert 'style="' not in r.text and " onclick" not in r.text and "<style" not in r.text
        scripts = page_scripts(r.text)
        assert any("pvboqrows" in js for js in scripts)
    assert c.get(f"/private/{pid}/step/4").status_code == 404
    assert c.get(f"/private/{pid}/review", follow_redirects=False).headers["location"] \
        == f"/private/{pid}/step/3"
    assert c.get(f"/private/{pid}/edit", follow_redirects=False).headers["location"] \
        == f"/private/{pid}/step/1"


def test_steps_link_to_saved_pages_only(env):
    c, u, store, sf = env
    approved(c, u, sf)
    html = c.get("/private/new").text
    assert "/step/2" not in html
    pid = draft_id(c)
    html = c.get(f"/private/{pid}/step/2").text
    assert f'href="/private/{pid}/step/1"' in html and f'href="/private/{pid}/step/3"' in html
    assert 'aria-current=step' in html


def test_a_live_tender_cannot_be_changed_or_given_documents(env):
    c, u, store, sf = env
    approved(c, u, sf)
    pid = live(c)
    for n in (1, 2, 3):
        assert c.get(f"/private/{pid}/step/{n}").status_code == 409
        assert c.post(f"/private/{pid}/step/{n}", data=form()).status_code == 409
    assert upload(c, pid).status_code == 409
    assert c.post(f"/private/{pid}/doc/0/delete").status_code == 409


def test_saving_is_rate_limited(env, monkeypatch):
    c, u, store, sf = env
    approved(c, u, sf)
    from app import security
    calls = []
    real = security.enforce

    def spy(db, key, *a, **k):
        calls.append(key)
        return real(db, key, *a, **k)
    monkeypatch.setattr(security, "enforce", spy)
    pid = draft_id(c)
    upload(c, pid)
    assert any(k.startswith("pvtsave:") for k in calls) and any(k.startswith("pvtdoc:") for k in calls)


def test_the_first_private_tender_shows_as_private_even_with_a_warm_cache(env):
    """The sources list is cached for 5 minutes. The private source is made when
    the first private tender goes live, so a warm cache did not have it and the
    page said "unknown" and "View on portal"."""
    c, u, store, sf = env
    as_(c, None).get("/browse")
    from app.facts import sources
    sources(sf())                                   # warm, without the private source
    approved(c, u, sf)
    pid = live(c)
    tid = sf().get(PrivateTender, pid).tender_id
    html = as_(c, u["b"]).get(f"/t/{tid}").text
    assert "Verified buyer" in html and "Basic details" in html and "View on portal" not in html
    assert "T05:30" not in html and "11:00 AM" in html
