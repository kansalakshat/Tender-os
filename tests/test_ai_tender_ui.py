"""The tender page's AI: the AI Synopsis button beside Download, the synopsis in the
AI Analysis tab (POST /ai/tenders/<id>/synopsis?view=part), its printable page with
"Save as PDF / Print", and Ask AI (button + side panel).

With AI_FEATURES off the page has none of it. These tests cover the server side;
static/js/ai.js was clicked through in a real browser (Chrome) against a local SQLite
copy with a fake model, not as part of this suite (playwright is not a dependency)."""
import re

import pytest

from app.ai import synopsis as sy
from app.models import Tender
from tests.test_ai_api import as_, env, syn_env, with_doc  # noqa: F401 -- fixtures
from tests.test_ai_pipeline import cfg  # noqa: F401 -- fixture
from tests.test_ai_synopsis import gem  # noqa: F401 -- fixture

PAGE = "/t/{}"
PART = "/ai/tenders/{}/synopsis?view=part"
AI_MARKS = ("AI Synopsis", "aiSynopsis", "data-ai-synopsis", "askPanel", "Ask AI", "js/ai.js", "css/ai.css")


def actions(html):
    """The row of buttons under the figures, in order."""
    row = html.split('class="tactions txacts"', 1)[1].split("</div>", 1)[0]
    return re.findall(r"<(?:a|button)\b[^>]*>(?:<svg.*?</svg>)?([^<]+)", row)


# ---- off: the page as it was ------------------------------------------------------------

@pytest.mark.parametrize("value", ["off", "", "0", "no"])
def test_off_the_page_has_no_ai_at_all(env, monkeypatch, value):
    c, users, gen = env
    monkeypatch.setenv("AI_FEATURES", value)
    for who in (None, users["a"]):
        if who:
            as_(c, who)
        r = c.get(PAGE.format(7))
        assert r.status_code == 200
        assert not [m for m in AI_MARKS if m in r.text]
    assert gen.calls == 0


def test_off_the_ai_analysis_tab_is_unchanged(env, monkeypatch):
    c, _, _ = env
    monkeypatch.setenv("AI_FEATURES", "off")
    html = c.get(PAGE.format(7)).text
    tab = html.split("id=ai data-panel=ai", 1)[1].split("id=pastBids", 1)[0]
    assert "Eligibility Check" in tab and "Match Score" in tab and "Download Report" in tab


# ---- on: the buttons and the panel ---------------------------------------------------------

def test_on_ai_synopsis_sits_right_after_download(env, session_factory):
    c, users, _ = env
    with_doc(session_factory)
    html = as_(c, users["a"]).get(PAGE.format(7)).text
    row = [a.strip() for a in actions(html)]
    assert row[0] == "Download" and row[1] == "AI Synopsis"
    assert 'href="#aiSynopsis" data-tab-jump=ai data-ai-synopsis' in html


def test_on_signed_out_ai_synopsis_is_the_second_button_after_sign_in(env, session_factory):
    c, _, _ = env
    with_doc(session_factory)
    row = [a.strip() for a in actions(c.get(PAGE.format(7)).text)]
    assert row[:2] == ["Sign in to download", "AI Synopsis"]


@pytest.mark.parametrize("signed_in", [True, False])
def test_on_the_page_carries_what_the_script_needs(env, signed_in):
    c, users, _ = env
    if signed_in:
        as_(c, users["a"])
    html = c.get(PAGE.format(7)).text
    flag = f'data-signed-in="{"true" if signed_in else "false"}"'
    syn = html.split("id=aiSynopsis", 1)[1].split(">", 1)[0]
    panel = html.split("id=askPanel", 1)[1].split(">", 1)[0]
    for part in (syn, panel):
        assert 'data-tender="7"' in part and flag in part and 'data-login="/login?next=%2Ft%2F7"' in part
    assert " hidden" in panel                                     # closed until Ask AI
    assert "data-ask-open aria-controls=askPanel aria-expanded=false" in html
    assert '<a class="hbtn ghost sm" href="/tenders/7/synopsis"' in html and "data-syn-download hidden" in html
    assert html.index("id=aiSynopsis") > html.index("id=ai data-panel=ai")   # inside the AI Analysis tab
    assert html.index("id=aiSynopsis") < html.index("Eligibility Check", html.index("id=ai data-panel=ai"))


def test_on_nothing_inline_for_the_csp(env):
    c, users, _ = env
    html = as_(c, users["a"]).get(PAGE.format(7)).text
    start = html.index("id=aiSynopsis")
    ai_parts = html[start - 400:html.index("</section>", start)] + html[html.index("data-ask-open") - 60:]
    assert " style=" not in ai_parts and not re.search(r"\son[a-z]+=", ai_parts)
    assert re.search(r'<script defer src="/static/js/ai\.js\?v=[0-9a-f]+"></script>', html)
    assert re.search(r'<link rel=stylesheet href="/static/css/ai\.css\?v=[0-9a-f]+">', html)


def test_on_the_page_costs_nothing_until_a_button_is_pressed(syn_env, session_factory):
    c, users, gen = syn_env
    with_doc(session_factory)
    for _ in range(3):
        assert as_(c, users["a"]).get(PAGE.format(7)).status_code == 200
    assert gen.calls == 0


def test_the_question_box_allows_what_the_server_allows():
    from pathlib import Path
    from app.ai.guard import MAX_QUESTION
    html = (Path(__file__).resolve().parents[1] / "templates" / "tender.html").read_text(encoding="utf-8")
    assert f"maxlength={MAX_QUESTION}" in html


# ---- the synopsis in the AI Analysis tab ------------------------------------------------------

def test_part_needs_a_verified_sign_in_and_costs_nothing_then(syn_env):
    c, users, gen = syn_env
    r = c.post(PART.format(7))
    assert r.status_code == 401 and r.json()["detail"].startswith("Please sign in")
    assert as_(c, users["unverified"]).post(PART.format(7)).status_code == 403
    assert gen.calls == 0


@pytest.mark.parametrize("tid", [9, 12345])
def test_part_for_hidden_or_missing_tenders_is_404(syn_env, tid):
    c, users, _ = syn_env
    assert as_(c, users["a"]).post(PART.format(tid)).status_code == 404


def test_part_is_a_fragment_of_the_same_synopsis_and_is_kept(syn_env, session_factory):
    c, users, gen = syn_env
    with_doc(session_factory)
    as_(c, users["a"])
    r = c.post(PART.format(7))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["X-Synopsis-Kept"] == "1" and gen.calls == 1
    assert "<html" not in r.text and "<!DOCTYPE" not in r.text and "<script" not in r.text
    assert "TENDER SYNOPSIS" in r.text and "1. Tender at a glance" in r.text and "GEM/2026/B/8293735" in r.text
    assert " style=" not in r.text
    again = c.post(PART.format(7))                                 # from the store: no second AI call
    assert again.text == r.text and gen.calls == 1
    json_again = c.post("/ai/tenders/7/synopsis")                  # the JSON answer is unchanged
    assert json_again.status_code == 200 and json_again.json()["ref"] == "GEM/2026/B/8293735"
    page = c.get("/tenders/7/synopsis")                            # Download Synopsis opens it
    assert page.status_code == 200 and r.text.strip() in page.text


def test_part_not_kept_says_so(syn_env, session_factory, monkeypatch):
    """The AI failed: the rules' synopsis still shows, but it is not kept, so there
    is no printable page yet; the header tells the script to hide Download."""
    c, users, gen = syn_env
    with_doc(session_factory)
    gen.reply = "not json at all"
    r = as_(c, users["a"]).post(PART.format(7))
    assert r.status_code == 200 and r.headers["X-Synopsis-Kept"] == "0"
    assert "TENDER SYNOPSIS" in r.text
    assert c.get("/tenders/7/synopsis").status_code == 404


def test_part_escapes_what_the_ai_and_the_tender_say(syn_env, session_factory):
    from tests.test_ai_synopsis import AI
    c, users, gen = syn_env
    with_doc(session_factory)
    gen.reply = dict(AI, work_name='<img src=x onerror="alert(1)"> Guards')
    s = session_factory()
    s.get(Tender, 7).organization = "<script>alert(2)</script>"
    s.commit()
    r = as_(c, users["a"]).post(PART.format(7))
    assert r.status_code == 200 and gen.calls == 1
    assert "<img src=x" not in r.text and "<script>alert" not in r.text
    assert "&lt;img src=x" in r.text


def test_part_with_ai_off_is_404_and_costs_nothing(syn_env, monkeypatch):
    c, users, gen = syn_env
    monkeypatch.setenv("AI_FEATURES", "off")
    assert as_(c, users["a"]).post(PART.format(7)).status_code == 404
    assert gen.calls == 0


def test_part_limits_still_apply(syn_env, session_factory, monkeypatch):
    c, users, _ = syn_env
    monkeypatch.setenv("AI_PER_MINUTE", "1")
    as_(c, users["a"])
    assert c.post(PART.format(7)).status_code == 200
    r = c.post(PART.format(7))
    assert r.status_code == 429 and r.headers["Retry-After"] == "60" and "wait a minute" in r.json()["detail"]


def test_part_cross_site_post_refused(syn_env):
    c, users, gen = syn_env
    r = as_(c, users["a"]).post(PART.format(7), headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and gen.calls == 0


# ---- the printable page -------------------------------------------------------------------------

def test_printable_page_has_save_as_pdf_and_its_script(syn_env, session_factory):
    c, users, _ = syn_env
    with_doc(session_factory)
    as_(c, users["a"]).post("/ai/tenders/7/synopsis")
    page = c.get("/tenders/7/synopsis").text
    assert "Save as PDF / Print" in page and "data-print" in page
    assert re.search(r'<script src="/static/js/synprint\.js\?v=[0-9a-f]+"></script>', page)
    assert " style=" not in page and not re.search(r"\son[a-z]+=", page)


def test_a_downloaded_copy_has_no_button_or_script(gem, cfg):
    from tests.test_ai_synopsis import make
    html = sy.render(make())
    assert "Save as PDF" not in html and "<script" not in html and "<style>" in html


def test_page_and_part_show_the_same_synopsis(gem, cfg):
    from tests.test_ai_synopsis import NOW, make
    syn = make()
    assert sy.render_part(syn, now=NOW).strip() in sy.render(syn, now=NOW, stylesheet="/s.css")
