from pathlib import Path
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import app
from app.auth import (
    SESSION_COOKIE,
    hash_password,
    make_session,
    read_session,
    verify_password,
)
from app.db import get_db
from app.models import Source, Tender, User

SOON = date.today() + timedelta(days=30)
PROFILE = {
    "name": "Acme Electricals",
    "sectors": ["electrical_power"],
    "keywords": ["transformer"],
    "min_lead_days": 7,
}
CREDS = {"email": "ops@acme.invalid", "password": "correct horse battery"}


@pytest.fixture
def client(session_factory):
    with session_factory() as db:
        src = Source(name="MP eProcurement", base_url="https://mptenders.gov.in")
        db.add(src)
        db.flush()
        db.add(
            Tender(
                source_id=src.id, external_ref="a",
                title="Supply of 11 kv transformer at Mandsaur",
                organization="MPPKVVCL", deadline=SOON, status="open",
                source_url="https://mptenders.gov.in/a",
            )
        )
        db.commit()
    app.dependency_overrides[get_db] = lambda: session_factory()
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---- password hashing ----

def test_password_round_trip_and_rejection():
    stored = hash_password("correct horse battery")
    assert verify_password("correct horse battery", stored)
    assert not verify_password("Correct horse battery", stored)


def test_hash_is_salted_and_stores_no_plaintext():
    a, b = hash_password("same pw here"), hash_password("same pw here")
    assert a != b                      # distinct salts
    assert "same pw here" not in a


def test_garbage_hash_is_rejected_not_crashed():
    for junk in ("", "nonsense", "scrypt$bad", "md5$1$2$3$4$5"):
        assert verify_password("x", junk) is False


# ---- session cookie ----

SEVEN = User(id=7, email="seven@acme.invalid", password_hash="scrypt$x")


def test_session_round_trip():
    assert read_session(make_session(SEVEN))[0] == 7


def test_tampered_or_missing_session_is_rejected():
    token = make_session(SEVEN)
    assert read_session(token[:-3] + "aaa") is None      # broken signature
    assert read_session(token.replace("session.7:", "session.9:")) is None  # swapped id
    assert read_session(None) is None
    assert read_session("nonsense") is None


def test_expired_session_is_rejected(monkeypatch):
    import app.auth as auth

    token = make_session(SEVEN)
    monkeypatch.setattr(auth, "SESSION_DAYS", -1)
    assert read_session(auth.make_session(SEVEN)) is None
    assert read_session(token)[0] == 7      # the unexpired one still works


def test_a_cookie_does_not_follow_its_id_to_another_account(client, session_factory):
    """The reported bug: a cookie issued against one database signed a stranger
    into the other, because both give out id 1 and share SESSION_SECRET. A
    fresh database here holds a different person at the same id."""
    client.post("/auth/signup", json=CREDS)
    cookie = client.cookies[SESSION_COOKIE]
    with session_factory() as db:
        me = db.query(User).one()
        # Same row id, someone else's account -- a reseed, restore, or other DB.
        me.email, me.password_hash = "stranger@x.invalid", hash_password("their own pw")
        db.commit()
    client.cookies.set(SESSION_COOKIE, cookie)
    assert client.get("/me").json()["user"] is None


def test_changing_the_password_ends_old_sessions(client, session_factory):
    client.post("/auth/signup", json=CREDS)
    with session_factory() as db:
        db.query(User).one().password_hash = hash_password("a brand new password")
        db.commit()
    assert client.get("/me").json()["user"] is None


def test_oversized_password_is_refused_before_hashing(client):
    r = client.post("/auth/signup", json={**CREDS, "password": "x" * 100_000})
    assert r.status_code == 400
    r = client.post("/auth/login", json={**CREDS, "password": "x" * 100_000})
    assert r.status_code == 401


# ---- endpoints ----

def test_signup_logs_you_in(client):
    r = client.post("/auth/signup", json=CREDS)
    assert r.status_code == 201
    assert SESSION_COOKIE in r.cookies
    assert client.get("/me").json()["user"]["email"] == "ops@acme.invalid"


def test_short_password_is_refused(client):
    r = client.post("/auth/signup", json={**CREDS, "password": "short"})
    assert r.status_code == 400
    assert "10 characters" in r.json()["detail"]


def test_duplicate_email_is_refused_case_insensitively(client):
    client.post("/auth/signup", json=CREDS)
    r = client.post("/auth/signup", json={**CREDS, "email": "OPS@Acme.invalid"})
    assert r.status_code == 400
    assert "already registered" in r.json()["detail"]


def test_login_logout_cycle(client):
    client.post("/auth/signup", json=CREDS)
    client.post("/auth/logout")
    assert client.get("/me").json()["user"] is None
    assert client.post("/auth/login", json=CREDS).status_code == 200
    assert client.get("/me").json()["user"]["email"] == "ops@acme.invalid"


def test_wrong_password_gives_nothing_away(client):
    client.post("/auth/signup", json=CREDS)
    bad_pw = client.post("/auth/login", json={**CREDS, "password": "wrong pw here"})
    no_user = client.post(
        "/auth/login", json={"email": "nobody@acme.invalid", "password": "wrong pw here"}
    )
    assert bad_pw.status_code == no_user.status_code == 401
    # Identical wording, or the response tells an attacker which emails exist.
    assert bad_pw.json()["detail"] == no_user.json()["detail"]


# ---- profiles belong to accounts ----

def test_saving_while_signed_in_overwrites_instead_of_piling_up(client):
    client.post("/auth/signup", json=CREDS)
    first = client.post("/companies", json=PROFILE).json()
    second = client.post("/companies", json={**PROFILE, "name": "Acme Renamed"}).json()
    assert first["id"] == second["id"]
    assert client.get("/me").json()["company"]["name"] == "Acme Renamed"


def test_me_returns_the_strict_answers_so_the_form_can_prefill_them(client):
    client.post("/auth/signup", json=CREDS)
    client.post("/companies", json={**PROFILE, "strict": ["sectors"]})
    assert client.get("/me").json()["company"]["strict"] == ["sectors"]


def test_another_account_cannot_read_my_profile(client):
    client.post("/auth/signup", json=CREDS)
    mine = client.post("/companies", json=PROFILE).json()["id"]
    client.post("/auth/logout")
    client.post("/auth/signup", json={"email": "rival@x.invalid", "password": "another long pw"})
    # 404 not 403: confirming the id exists would itself leak something.
    assert client.get(f"/companies/{mine}").status_code == 404
    assert client.get(f"/companies/{mine}/matches").status_code == 404
    assert client.put(f"/companies/{mine}", json=PROFILE).status_code == 404


def test_signed_out_visitor_cannot_save_a_profile(client):
    """Profiles used to be creatable without an account and readable by anyone
    who guessed the id. Ids are sequential, so walking /companies/1,2,3 handed
    out company names and contact email addresses."""
    refused = client.post("/companies", json=PROFILE)
    assert refused.status_code == 401
    assert "match" in refused.json()["detail"]


def test_signed_out_preview_works_and_stores_nothing(client, session_factory):
    """The no-account path is POST /match, which scores without persisting."""
    from app.models import Company

    scored = client.post("/match", json=PROFILE)
    assert scored.status_code == 200
    assert scored.json(), "expected at least one match"
    with session_factory() as db:
        assert db.query(Company).count() == 0


def test_profiles_are_not_enumerable_by_id(client):
    """Walking the id space must reveal nothing, whether or not a row exists."""
    client.post("/auth/signup", json=CREDS)
    mine = client.post("/companies", json=PROFILE).json()["id"]
    client.post("/auth/logout")
    for probe in (mine, mine + 1, mine + 2, 1, 2, 3):
        assert client.get(f"/companies/{probe}").status_code == 404
        assert client.get(f"/c/{probe}").status_code == 404


def test_request_body_cannot_claim_ownership(client):
    """user_id is not a CompanyIn field, so it must be ignored, not honoured."""
    client.post("/auth/signup", json=CREDS)
    victim = client.get("/me").json()["user"]["id"]
    client.post("/auth/logout")
    client.post("/auth/signup", json={"email": "other@acme.invalid",
                                      "password": "another long pw"})
    created = client.post("/companies", json={**PROFILE, "user_id": victim})
    assert created.status_code == 201
    # It belongs to the caller, not to the id smuggled in the body.
    assert client.get("/me").json()["company"]["id"] == created.json()["id"]
    client.post("/auth/logout")
    client.post("/auth/login", json=CREDS)
    assert client.get(f"/companies/{created.json()['id']}").status_code == 404


# ---- the questions are asked once, at signup ----

def test_signup_page_makes_the_account_and_leaves_the_questionnaire_for_later(client):
    """/signup asks only for the account (email and password) and opens it
    straight away; the questions about the company are on /profile."""
    html = client.get("/signup").text
    assert "name=email" in html and "name=password" in html and "minlength=10" in html
    assert "type=checkbox name=sectors" not in html
    js = (Path(__file__).parent.parent / "static" / "js" / "signup.js").read_text(encoding="utf-8")
    assert "fetch('/auth/signup'" in js and "location.assign(safeNext() || '/browse')" in js
    # ?next= is followed only when it is a path on this site
    assert "/^\\/(?![\\/\\\\])/.test(want)" in js
    # the questions wait on /profile, all of them, for whenever the visitor wants
    client.post("/auth/signup", json=CREDS)
    r = client.get("/profile")
    assert "Finish your profile" in r.text and "type=checkbox name=sectors" in r.text
    # Contact email is not typed twice: profile.js fills in the sign-in address
    pjs = (Path(__file__).parent.parent / "static" / "js" / "profile.js").read_text(encoding="utf-8")
    assert "f.contact_email.value = d.user.email;" in pjs


def test_returning_user_lands_on_matches_not_the_form(client):
    """/matches is the stable address for "my answers, scored".

    It used to be "/", but that made the home page unreachable to anyone with
    an account, so the redirect moved to its own route.
    """
    client.post("/auth/signup", json=CREDS)
    company_id = client.post("/companies", json=PROFILE).json()["id"]
    client.post("/auth/logout")
    client.post("/auth/login", json=CREDS)

    landing = client.get("/matches", follow_redirects=False)
    assert landing.status_code == 303
    # "Matches" in the menu is the signed-in home; the full list is one click on
    assert landing.headers["location"] == "/"
    assert f'href="/c/{company_id}"' in client.get("/").text
    # And the questionnaire is nowhere on the page they actually land on.
    assert "type=checkbox name=sectors" not in client.get("/matches").text


def test_account_without_answers_is_sent_to_finish_them(client):
    """If the profile save failed during signup, ask for it -- do not show an
    empty matches page."""
    client.post("/auth/signup", json=CREDS)
    landing = client.get("/matches", follow_redirects=False)
    assert landing.status_code == 303
    assert landing.headers["location"] == "/profile"


def test_a_new_account_opens_on_the_tenders_and_answers_later(client):
    """A new account (email or Google) has no answers yet. / must not show it
    the signed-out pitch, nor force the questions on it: it opens on the
    tenders, and /profile asks the questions whenever the visitor goes there."""
    client.post("/auth/signup", json=CREDS)
    landing = client.get("/", follow_redirects=False)
    assert landing.status_code == 303
    assert landing.headers["location"] == "/browse"
    assert client.get("/browse").status_code == 200
    assert "Finish your profile" in client.get("/profile").text


def test_signed_in_visitors_are_sent_on_from_the_sign_in_pages(client):
    """Signed in, /login and /signup have nothing to offer: on to ?next= when
    it is a path on this site, else to the tenders. Never off the site."""
    client.post("/auth/signup", json=CREDS)
    for path in ("/login", "/signup"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/browse", path
        r = client.get(path + "?next=/browse?closing=7", follow_redirects=False)
        assert r.headers["location"] == "/browse?closing=7", path
        for bad in ("//evil.example", "https://evil.example", "/\\evil.example"):
            r = client.get(path, params={"next": bad}, follow_redirects=False)
            assert r.headers["location"] == "/browse", (path, bad)


def test_home_is_reachable_and_personal_once_you_have_an_account(client):
    """Having a profile used to redirect straight past the home page. It now
    stays reachable, and it is built from that profile's own matches."""
    client.post("/auth/signup", json=CREDS)
    client.post("/companies", json=PROFILE)
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 200
    assert f"{PROFILE['name']}</h1>" in home.text
    assert "Today's top matches" in home.text
    assert "Bids in progress" in home.text and "Sharpen your matches" in home.text
    # the signed-out pitch is gone
    assert "checked for your company." not in home.text


def test_home_is_still_the_generic_pitch_when_signed_out(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "checked for your company." in home.text
    assert "Signed in as" not in home.text


def test_matches_requires_signing_in(client):
    r = client.get("/matches", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_signed_out_visitor_can_still_preview_without_an_account(client):
    html = client.get("/profile").text
    assert "type=checkbox name=sectors" in html
    assert "without an account" in html


def test_edit_page_is_reachable_and_prefills_from_me(client):
    client.post("/auth/signup", json=CREDS)
    client.post("/companies", json=PROFILE)
    html = client.get("/profile").text
    assert "Edit your answers" in html
    from tests.conftest import page_scripts
    assert any("fetch('/me')" in js for js in page_scripts(html))
