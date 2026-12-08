"""The sign-in and create-account page (auth.html): one page with two tabs,
Google then email and password, and an eye button that shows the password.
Signing in and up themselves are tested in test_auth.py; this is the page."""
from pathlib import Path

from fastapi.testclient import TestClient

from app import oauth
from app.api import app

client = TestClient(app)


def test_sign_in_has_everything_in_it(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    assert oauth.configured()
    html = client.get("/login").text
    box = html[html.index("<div class=apbox>"):html.index("</section>", html.index("<div class=apbox>"))]
    for part in ("Welcome back", 'href="/auth/google"', "<form id=f>",
                 'name=email type=email', 'name=password type=password',
                 "autocomplete=current-password", "data-pw"):
        assert part in box, part
    # Google comes before the email form, with the "or" line between them
    assert box.index("/auth/google") < box.index("class=author") < box.index("<form id=f>")
    # the eye button never submits the form, and says what it does
    assert 'class=pwshow type=button data-pw aria-label="Show password"' in box
    assert "<button class=authgo type=submit>Sign in</button>" in box
    # the two tabs are links, this one marked; and a button to make a new account
    assert '<a href="/login" aria-current=page>Sign in</a>' in box
    assert '<a href="/signup">Create account</a>' in box
    assert '<a class="btn ghost" href="/signup">Create new account</a>' in box
    assert '/static/js/login.js?v=' in html and "signup.js" not in html


def test_create_account_tab(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    html = client.get("/signup").text
    box = html[html.index("<div class=apbox>"):html.index("</section>", html.index("<div class=apbox>"))]
    assert '<a href="/signup" aria-current=page>Create account</a>' in box
    assert "Create your free account" in box
    assert "autocomplete=new-password" in box and "minlength=10" in box
    assert "<button class=authgo type=submit>Create free account</button>" in box
    assert "Create new account" not in box          # already on that tab
    assert '/static/js/signup.js?v=' in html and "login.js" not in html


def test_page_has_no_site_header_or_footer_and_no_inline_styles():
    """The left panel carries the logo home; the site header and footer are
    hidden on these two pages only. The CSP drops inline style attributes."""
    for path in ("/login", "/signup"):
        html = client.get(path).text
        assert html.startswith("<!doctype html><html lang=en class=authpage>"), path
        assert '<a class=apbrand href="/">' in html
        page = html[html.index("<div class=ap>"):]
        assert " style=" not in page
    css = (Path(__file__).parent.parent / "static" / "css" / "site.css").read_text(encoding="utf-8")
    assert ".authpage .top,.authpage .foot{display:none}" in css
    # only these two pages hide the site header and footer
    tpl = Path(__file__).parent.parent / "templates"
    assert [t.name for t in tpl.glob("*.html") if "class=authpage" in t.read_text(encoding="utf-8")] == ["auth.html"]


def test_signup_js_disables_only_its_own_button():
    js = (Path(__file__).parent.parent / "static" / "js" / "signup.js").read_text(encoding="utf-8")
    assert "querySelector('button[type=submit]')" in js
    assert "querySelector('button')" not in js


def test_only_the_sign_in_button_is_disabled_while_signing_in():
    """login.js disables its button during the request so a second click
    cannot send a second sign-in; that must be Sign in, not the eye."""
    js = (Path(__file__).parent.parent / "static" / "js" / "login.js").read_text(encoding="utf-8")
    assert "querySelector('button[type=submit]')" in js
    assert "querySelector('button')" not in js


def test_no_or_line_without_google(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    html = client.get("/login").text
    assert "/auth/google" not in html and "class=author" not in html
    assert "<form id=f>" in html
