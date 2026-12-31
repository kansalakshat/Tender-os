"""The tender synopsis (Tenderleo's 2-4 page format): rules first, one AI call for
what only reading can give, cached per tender, rendered in the template's layout."""
import json
from datetime import datetime

import pytest

from app.ai import pipeline as pl_for_synopsis
from tests.test_ai_pipeline import fake_gather  # noqa: F401

from app.ai import gemini as gm, store as st, synopsis as sy
from app.ai.errors import LimitReached
from tests.test_ai_gemfacts import P1, P2, P3, P4, P10
from tests.test_ai_pipeline import cfg, tender  # noqa: F401

GEM_PAGES = [P1, P2, P3, P4, "Security Manpower Service Version 2.0 - Office/Commercial/Institutions/ Residential; "
             "Unarmed Security Guard 3 /Technical Specifications / Category of Profile Unarmed Security Guard "
             "Gender Male Duty Hours in a day 8 Age Limit Up to 50 years Minimum daily wage 794", "", "", "", "", P10 + " 2. PENALTY: Rs 500 per guard per day of absence. "
             "3. Biometric attendance with every monthly bill. 4. The PBG is to be submitted within 15 days of the contract."]
NOW = datetime(2026, 11, 25, 10, 0)          # after publishing, before the bid closes


@pytest.fixture
def gem(monkeypatch):
    monkeypatch.setattr(pl_for_synopsis, "read_pages", lambda data, n: GEM_PAGES[:n])
    return GEM_PAGES


class Gen:
    """Answers the synopsis call with `reply` (a dict, or a raw string). The Tender
    Record's own call (its schema) is answered apart, with `record` ({"facts": []}: no
    AI facts) and counted in `record_calls`, so `calls` is the synopsis' calls only."""

    def __init__(self, reply=None, fail=None, record=None):
        self.reply, self.fail, self.calls, self.prompts = reply, fail, 0, []
        self.record, self.record_calls, self.record_prompts = record or {"facts": []}, 0, []

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        from app.ai import record as rec
        if json_schema is rec.SCHEMA:
            self.record_calls += 1
            self.record_prompts.append((model, prompt))
            text = self.record if isinstance(self.record, str) else json.dumps(self.record)
            return gm.Generated(text, model, 400, 100)
        self.calls += 1
        self.prompts.append((model, system, prompt, json_schema))
        if self.fail:
            raise self.fail
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply or {})
        return gm.Generated(text, model, 900, 300)


AI = {
    "work_name": "Security guards for Kendriya Vidyalaya [1]",
    "buyer_short": "KV Samnapur Nainpur, Mandla [2]",
    "requirement_title": "Guard requirement",
    "extra_eligibility": [{"criterion": "Own asset", "requirement": "Biometric attendance machine [3]"}],
    "quantity": "3 guards [2]",
    "location": "Nainpur, Mandla [2]",
    "buyer_address": "Kendriya Vidyalaya Samnapur Nainpur, Dist. Mandla, PIN 481776, ravi@example.com [2]",
    "requirements": [{"item": "Guard profile", "requirement": "Unarmed, male, up to 50 years [2]"},
                     {"item": "Duty", "requirement": "8 hours a day, 30 days a month [2]"}],
    "rates": [{"item": "Minimum daily wage", "amount": "Rs 794 per guard per day [2]"}],
    "scope": ["Guards must be deployed from the first day of the contract [3]."],
    "penalties": [{"default": "Absence of a guard", "penalty": "Rs 500 per guard per day [3]"}],
    "evaluation": {"rows": [], "qualifying": ""},
    "suits": ["Small security agencies in Madhya Pradesh [2]"],
    "watch": ["Biometric attendance must go with every bill; call 9826041234 [3]"],
    "emd_rs": 999999,                 # rules know the EMD: the AI's figure must not win
}


def make(t=None, **kw):
    kw.setdefault("cfg", sy_cfg())
    kw.setdefault("blobs", st.MemoryBlobs())
    kw.setdefault("now", NOW)
    return sy.make(t or tender(document_url="https://bidplus.gem.gov.in/x.pdf"), source_name="GeM",
                   pdf=kw.pop("pdf", b"%PDF-x"), **kw)


def sy_cfg():
    from app.ai.config import settings
    return settings()


def rows(s, section):
    return {r["label"]: r for r in s[section]}


# ---- rules only: no key, no AI, no cost ---------------------------------------------------------

def test_without_a_key_the_rules_still_make_a_full_synopsis(gem, cfg):
    s = make()
    assert s["ai"] is False and s["ref"] == "GEM/2026/B/8293735" and s["portal"] == "GeM"
    assert [b["label"] for b in s["boxes"]] == ["Estimated bid value (incl. taxes, 1 Year)",
                                                 "EMD – only MSE service providers exempt",
                                                 "Bid end date", "Experience + turnover"]
    assert [b["value"] for b in s["boxes"]] == ["₹19.53 Lakh", "₹50,000", "30 Nov 2026, 14:00",
                                                 "MSE: fully relaxed"]
    glance = rows(s, "glance")
    assert "Kendriya Vidyalaya Sangathan R O Jabalpur" in glance["Buyer"]["value"]
    assert glance["EMD"]["value"].startswith("₹50,000") and glance["EMD"]["pages"] == [2]
    assert "3% of contract value" in glance["Performance security"]["value"]
    assert "12 months" in glance["Performance security"]["value"]
    assert "Two Packet Bid" in glance["Bid system"]["value"] and "reverse auction: no" in glance["Bid system"]["value"]
    assert glance["Tender fee"]["value"].startswith("None")
    elig = rows(s, "eligibility")
    assert elig["Turnover"]["value"].startswith("₹25 Lakh") and elig["Turnover"]["mse"] == "Relaxed"
    assert "3 years" in elig["Experience"]["value"] and elig["Experience"]["mse"] == "Relaxed"
    # GeM's 40/50/80% similar-work rule, worked out on the estimated value.
    assert "₹7.81 Lakh" in elig["Experience"]["value"] and "₹15.62 Lakh" in elig["Experience"]["value"]
    assert elig["Purchase preference"]["value"] == "L1 + 15%"
    assert "Madhya Pradesh" in elig["Other mandatory"]["value"]
    events = {d["event"]: d for d in s["dates"]}
    assert events["Bid submission end"]["when"] == "30-11-2026 14:00"
    assert events["Pre-bid meeting"]["when"] == "07-12-2026 12:00"
    assert s["notes"] and s["suits"]          # rule-made points, no AI needed


def test_the_heading_says_what_is_bought_even_without_ai(gem, cfg):
    s = make()
    assert s["title"] == ("Security Manpower Service – 3 Unarmed Security Guards – "
                          "Kendriya Vidyalaya Sangathan R O Jabalpur – 1 Year")
    assert rows(s, "glance")["Work / Service"]["value"] == "3 × Unarmed Security Guard"


def test_no_document_text_means_no_ai_call(cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = Gen(AI)
    s = make(tender(document_url=None), pdf=None, cfg=sy_cfg(), generator=g)
    assert g.calls == 0 and s["ai"] is False and s["documents"] == "none"
    assert rows(s, "glance")["EMD"]["value"].startswith("₹44,000")     # from the listing


# ---- the one AI call ---------------------------------------------------------------------------

def test_one_ai_call_fills_the_rest_with_pages(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = Gen(AI)
    s = make(cfg=sy_cfg(), generator=g)
    assert g.calls == 1 and s["ai"] is True
    model, system, prompt, schema = g.prompts[0]
    assert model == sy_cfg().smart_model and schema["type"] == "object"     # accuracy first
    assert "KNOWN FACTS" in prompt and "EMD: ₹50,000" in prompt          # the AI is told, not asked
    assert "If the bidder is a Micro" not in prompt                      # GeM boilerplate never sent
    req = {r["label"]: r for r in s["requirements"]}
    assert req["Guard profile"]["value"] == "Unarmed, male, up to 50 years" and req["Guard profile"]["pages"]
    assert s["penalties"][0]["value"] == "Rs 500 per guard per day"
    assert rows(s, "glance")["EMD"]["value"].startswith("₹50,000")       # rules win over the AI
    assert s["title"] == ("Security guards for Kendriya Vidyalaya – 3 guards – "
                          "KV Samnapur Nainpur, Mandla – 1 Year")
    assert s["requirement_title"] == "Guard requirement"
    extra = {r["label"]: r for r in s["eligibility"]}["Own asset"]
    assert extra["mse"] == "Mandatory for all" and extra["pages"]
    assert s["scope"][0]["text"] == "Guards must be deployed from the first day of the contract."
    assert s["scope"][0]["pages"]                                        # [n] became pages


def test_no_personal_data_from_the_ai(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = make(cfg=sy_cfg(), generator=Gen(AI))
    blob = json.dumps(s)
    assert "ravi@example.com" not in blob and "9826041234" not in blob


def test_ai_lists_and_texts_are_capped_to_keep_four_pages(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    big = dict(AI, scope=[f"Point {i} " + "word " * 200 for i in range(30)],
               requirements=[{"item": f"I{i}", "requirement": "x"} for i in range(40)])
    s = make(cfg=sy_cfg(), generator=Gen(big))
    assert len(s["scope"]) <= sy.CAPS["scope"] and len(s["requirements"]) <= sy.CAPS["requirements"]
    assert all(len(p["text"]) <= sy.MAX_TEXT + 1 for p in s["scope"])


@pytest.mark.parametrize("reply,fail", [
    ("not json at all", None), ('{"scope": "should be a list"}', None), ("[1, 2]", None),
    (None, gm.GeminiError("Gemini HTTP 503: overloaded")),
])
def test_a_bad_or_failed_ai_answer_still_gives_the_rules_synopsis(gem, cfg, monkeypatch, reply, fail):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    blobs = st.MemoryBlobs()
    s = make(cfg=sy_cfg(), generator=Gen(reply, fail), blobs=blobs)
    assert s["ai"] is False and s["ref"] == "GEM/2026/B/8293735" and s["boxes"]
    assert s["ai_error"]                       # the reason, for the log and the CLI
    assert sy._key(7) not in blobs.data           # not kept: the next try may get the AI part


def test_the_daily_limit_stops_before_the_ai_call(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = Gen(AI)

    def over():
        raise LimitReached("You have used today's AI synopses.")
    with pytest.raises(LimitReached):
        make(cfg=sy_cfg(), generator=g, on_spend=over)
    assert g.calls == 0


# ---- cached once per tender --------------------------------------------------------------------

def test_made_once_then_served_from_the_cache(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g, blobs, spent = Gen(AI), st.MemoryBlobs(), []
    first = make(cfg=sy_cfg(), generator=g, blobs=blobs, on_spend=lambda: spent.append(1))
    again = make(cfg=sy_cfg(), generator=g, blobs=blobs, on_spend=lambda: spent.append(1))
    assert g.calls == 1 and spent == [1] and again == first
    t = tender(document_url="https://bidplus.gem.gov.in/x.pdf", title="Corrigendum: guards")
    make(t, cfg=sy_cfg(), generator=g, blobs=blobs)
    assert g.calls == 2
    assert sy.cached(t, blobs=blobs, cfg=sy_cfg()) is not None
    assert sy.cached(tender(id=99), blobs=blobs, cfg=sy_cfg()) is None


# ---- dates and rendering -------------------------------------------------------------------------

def test_date_status_is_worked_out_when_shown():
    events = [{"event": "Published", "when": "19-11-2026"},
              {"event": "Pre-bid meeting", "when": "07-12-2026 12:00"},
              {"event": "Bid submission end", "when": "30-11-2026 14:00"}]
    assert [e["status"] for e in sy.date_status(events, datetime(2026, 11, 25, 10))] == \
        ["Done", "Upcoming", "Deadline"]
    assert [e["status"] for e in sy.date_status(events, datetime(2026, 12, 8))] == ["Done", "Over", "Closed"]


def test_render_follows_the_template(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = make(cfg=sy_cfg(), generator=Gen(dict(AI, work_name="<script>alert(1)</script>")))
    html = sy.render(s, now=NOW, stylesheet="/static/css/synopsis.css")
    for title in ("TENDER SYNOPSIS", "1. Tender at a glance", "2. Guard requirement",
                  "3. Key dates", "4. Rate / value details", "5. Eligibility and MSME check",
                  "6. Technical evaluation", "Not marks-based", "7. Scope and key conditions",
                  "8. Penalties", "Tenderleo notes – points to watch",
                  "Verify with the original bid document", "GEM/2026/B/8293735"):
        assert title in html, title
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert " style=" not in html                                 # the CSP drops inline styles
    assert 'href="/static/css/synopsis.css"' in html


def test_evaluation_says_l1_only_when_the_bid_says_so(gem, cfg):
    assert "lowest price" in make()["evaluation"]["none"]
    listing = make(tender(document_url=None), pdf=None)
    assert listing["evaluation"]["none"] == ""                   # unknown: not guessed


def test_render_standalone_inlines_the_css(gem, cfg):
    html = sy.render(make(), now=NOW)
    assert "<style>" in html and "@page" in html


def test_a_state_tender_pdf_gets_the_ai_part_and_the_listing_facts(cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    nit = ["NOTICE INVITING TENDER\nSecurity services at MPPGCL Deolond for two years. Rates per guard per month.",
           "PENALTY CLAUSE\nRs 1000 per day for every guard short at the site, up to 10% of the monthly bill."]
    monkeypatch.setattr(pl_for_synopsis, "read_pages", lambda data, n: nit[:n])
    g = Gen(dict(AI, penalties=[{"default": "Guard short", "penalty": "Rs 1000 per day, cap 10% [3]"}]))
    s = make(tender(external_ref="MPPGCL/2026/45"), cfg=sy_cfg(), generator=g)
    assert g.calls == 1 and s["ai"] is True and s["ref"] == "MPPGCL/2026/45"
    assert s["penalties"][0]["pages"] == [2]
    assert rows(s, "glance")["Tender fee"]["value"].startswith("Not stated")     # not GeM: no "None"
    assert s["evaluation"]["none"] == ""


def test_a_long_document_is_cut_to_the_budget_by_section_words(monkeypatch):
    from app.ai.chunk import Chunk
    filler = [Chunk(f"p{i}-0", "Bid document", i, "general words " * 100) for i in range(1, 40)]
    penalty = Chunk("p40-0", "Bid document", 40, "Section: PENALTY. penalty liquidated damages " * 20)
    chosen = sy._select([Chunk("d0", "Tender details", None, "Title: X")] + filler + [penalty], 1000)
    assert chosen[0].id == "d0" and penalty in chosen
    assert sum(len(c.text.split()) for c in chosen if c.page) <= 1000


def test_the_ai_never_overwrites_a_rule_fact(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = make(cfg=sy_cfg(), generator=Gen(dict(AI, tender_fee="Rs 5,000 non-refundable [2]",
                                               performance_terms="PBG to be submitted within 15 days of the contract [2]")))
    glance = rows(s, "glance")
    assert glance["Tender fee"]["value"].startswith("None")             # GeM: no tender fee, whatever the AI says
    assert glance["Performance security"]["value"].startswith("3% of contract value")
    assert "within 15 days" in glance["Performance security"]["value"]  # added to, not replaced


def test_the_listings_wrong_turnover_is_not_shown(cfg):
    t = tender(document_url=None, raw_payload={"min_turnover": 3.0, "emd_amount": 44000})
    s = make(t, pdf=None)
    assert rows(s, "eligibility")["Turnover"]["value"].startswith("Not stated")


def test_a_busy_smart_model_falls_back_to_the_fast_one(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    class Busy(Gen):
        def generate(self, model, system, prompt, max_tokens, json_schema=None):
            if model == sy_cfg().smart_model:
                self.calls += 1
                raise gm.GeminiError("Gemini HTTP 503: This model is currently experiencing high demand.")
            return super().generate(model, system, prompt, max_tokens, json_schema)
    g = Busy(AI)
    s = make(cfg=sy_cfg(), generator=g)
    assert s["ai"] is True and s["model"] == sy_cfg().fast_model and g.calls == 2


def test_the_synopsis_model_can_be_set(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_SYNOPSIS_MODEL", "gemini-x")
    g = Gen(AI)
    make(cfg=sy_cfg(), generator=g)
    assert g.prompts[0][0] == "gemini-x"


def test_a_number_not_in_the_bid_drops_that_line(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = make(cfg=sy_cfg(), generator=Gen(dict(AI, penalties=[
        {"default": "Absence of a guard", "penalty": "Rs 500 per guard per day [3]"},
        {"default": "Late reporting", "penalty": "Rs 750 per hour [3]"}],             # 750: invented
        watch=["Biometric attendance with every bill [3]", "Solvency of Rs 8,40,000 needed [3]"])))
    assert [p["value"] for p in s["penalties"]] == ["Rs 500 per guard per day"]
    assert not any("8,40,000" in n["text"] for n in s["notes"])


def test_each_row_takes_only_its_own_kind_of_fact(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    s = make(cfg=sy_cfg(), generator=Gen(dict(
        AI, performance_terms="Delivery in 15 days. Option clause up to 25% [2]",
        contract_terms="Payments within 10 days of the SDAC [2]",
        experience_detail="MSE and startups are relaxed from experience [1]")))
    glance, elig = rows(s, "glance"), rows(s, "eligibility")
    assert glance["Performance security"]["value"] == "3% of contract value · 12 months"
    assert "Payments" not in glance["Contract"]["value"]
    assert "relaxed" not in elig["Experience"]["value"]


def test_the_mse_column_agrees_with_the_box(cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    pages = ["Bid Number : GEM/2026/B/1 /MSE Relaxation for Years Of Experience and Turnover Yes Complete "
             "/Type of Bid Two Packet Bid /Evaluation Method Total value wise evaluation /",
             "Past experience of 3 years in similar supply to government buyers is required."]
    monkeypatch.setattr(pl_for_synopsis, "read_pages", lambda data, n: pages[:n])
    s = make(cfg=sy_cfg(), generator=Gen({"experience_detail": "3 years of similar supply to government [2]"}))
    exp = rows(s, "eligibility")["Experience"]
    assert exp["value"].startswith("3 years of similar supply") and exp["mse"] == "Relaxed"


def test_a_bad_request_does_not_fall_back(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = Gen(fail=gm.GeminiError("Gemini HTTP 400: API key not valid"))
    s = make(cfg=sy_cfg(), generator=g)
    assert s["ai"] is False and g.calls == 1


def test_not_required_stays_as_it_is(cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    pages = ["Bid Number : GEM/2026/B/1 /EMD Detail /Required No /ePBG Detail /Required No /",
             "Supply, installation, testing and commissioning are in the bid price. Security deposit 10%."]
    monkeypatch.setattr(pl_for_synopsis, "read_pages", lambda data, n: pages[:n])
    s = make(cfg=sy_cfg(), generator=Gen({"performance_terms": "Security deposit 10% [2]"}))
    assert rows(s, "glance")["Performance security"]["value"] == "Not required (ePBG: No)"


def test_a_goods_bid_without_ai_still_has_a_clear_heading(cfg, monkeypatch):
    pages = ["Bid Number : GEM/2026/B/8258246 /Ministry/State Name Pmo /Organisation Name Nuclear Power "
             "Corporation Of India Limited /Office Name Tamilnadu /Item Category DC EV Charging Station Q2 , AC EV "
             "Charging Station Q2 /Contract Period 1 Year s /"]
    monkeypatch.setattr(pl_for_synopsis, "read_pages", lambda data, n: pages[:n])
    s = make(tender(title="GeM-Bidding-10147717"))
    assert s["title"] == ("DC EV Charging Station Q2, AC EV Charging Station Q2 – "
                          "Nuclear Power Corporation Of India Limited – 1 Year")


def test_money_keeps_the_paise_the_document_prints():
    from app.ai.synopsis import inr
    assert inr(2967962.79) == "₹29,67,962.79"          # GeM-Bidding-10078170, not rounded to ...963
    assert inr(409004.52) == "₹4,09,004.52"
    assert inr(1952971) == inr(1952971.0) == "₹19,52,971"
    assert inr(999.5) == "₹999.50" and inr(100000) == "₹1,00,000"


# ---- the Tender Record feeds the synopsis (app/ai/record.py) -------------------------------------------

CORR = "CORRIGENDUM 1 dated 25-11-2026. The bid end date is extended. New Bid End Date/Time 07-12-2026 14:00:00."
ATC = ("Section: Buyer terms. Salaries and wages of the deployed staff shall be the first claim on the contractor "
       "and paid by the 7th of every month. Biometric attendance shall be marked by every guard at the school gate.")


@pytest.fixture
def with_docs(monkeypatch):
    """The synopsis reads these documents (the bid form first) instead of fetching."""
    from app.ai.chunk import DOCUMENT, Doc

    def use(*extra):
        docs = [Doc(DOCUMENT, GEM_PAGES)] + list(extra)
        monkeypatch.setattr(sy, "load_documents", lambda t, cfg, pdf, fetch: (list(docs), "ok", []))
    return use


def n_of(prompt, text):
    n = None
    for line in prompt.splitlines():
        if line.startswith("[") and "] (" in line:
            n = int(line[1:line.index("]")])
        elif text in line and n is not None:
            return n
    raise AssertionError(text)


class RecordGen(Gen):
    """The record's call answers with facts made from its prompt by `make_facts`."""

    def __init__(self, make_facts, **kw):
        super().__init__(AI, **kw)
        self.make_facts = make_facts

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        from app.ai import record as rec
        if json_schema is rec.SCHEMA:
            self.record = self.make_facts(prompt)
        return super().generate(model, system, prompt, max_tokens, json_schema)


def test_a_corrigendum_date_reaches_the_synopsis_with_its_page_and_a_note(cfg, monkeypatch, with_docs):
    from app.ai.chunk import Doc
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with_docs(Doc("Attachment: Corrigendum", [CORR]))
    quote = "New Bid End Date/Time 07-12-2026 14:00:00"
    g = RecordGen(lambda p: {"facts": [{"field": "bid_end", "value": "07-12-2026 14:00", "source": n_of(p, quote),
                                        "quote": quote}]})
    s = make(cfg=sy_cfg(), generator=g)
    events = {d["event"]: d for d in s["dates"]}
    assert events["Bid submission end"]["when"] == "07-12-2026 14:00" and events["Bid submission end"]["pages"] == [1]
    assert s["boxes"][2]["value"] == "7 Dec 2026, 14:00"
    first = s["notes"][0]
    assert "Bid end" in first["text"] and "Corrigendum" in first["text"] and "newer" in first["text"]
    assert g.record_calls == 1 and g.calls == 1


def test_a_fact_only_the_ai_found_fills_its_gap(cfg, monkeypatch, with_docs):
    from app.ai.chunk import Doc
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    pages = ["Bid Number : GEM/2026/B/1 /Type of Bid Two Packet Bid /Evaluation Method Total value wise evaluation /"]
    monkeypatch.setattr(sy, "load_documents", lambda t, cfg, pdf, fetch: (
        [Doc("Bid document", pages), Doc("Attachment: NIT", [
            "Section: Eligibility. Past experience of 4 years in similar security services is required of the bidder."])],
        "ok", []))
    quote = "Past experience of 4 years in similar security services"
    g = RecordGen(lambda p: {"facts": [{"field": "experience_years", "value": "4 years", "source": n_of(p, quote),
                                        "quote": quote}]})
    s = make(cfg=sy_cfg(), generator=g)
    exp = rows(s, "eligibility")["Experience"]
    assert "4 years" in exp["value"] and exp["pages"] == [1]


def test_an_ungrounded_record_fact_never_reaches_the_synopsis(cfg, monkeypatch, with_docs):
    from app.ai.chunk import Doc
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with_docs(Doc("Attachment: Corrigendum", [CORR]))
    g = RecordGen(lambda p: {"facts": [{"field": "bid_end", "value": "20-12-2026 10:00",
                                        "source": n_of(p, "New Bid End"), "quote": "New Bid End Date/Time 20-12-2026"}]})
    s = make(cfg=sy_cfg(), generator=g)
    events = {d["event"]: d for d in s["dates"]}
    assert events["Bid submission end"]["when"] == "30-11-2026 14:00"
    assert not any("20-12-2026" in n["text"] or "20 Dec" in n["text"] for n in s["notes"])


def test_the_buyers_conditions_become_a_note(cfg, monkeypatch, with_docs):
    from app.ai.chunk import Doc
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with_docs(Doc("Attachment: ATC", [ATC]))
    quote = "Biometric attendance shall be marked by every guard at the school gate"
    g = RecordGen(lambda p: {"facts": [{"field": "special_conditions", "value": "biometric attendance by every guard",
                                        "source": n_of(p, quote), "quote": quote}]})
    s = make(cfg=sy_cfg(), generator=g)
    note = next(n for n in s["notes"] if n["text"].startswith("Buyer's conditions"))
    assert "biometric attendance" in note["text"] and note["pages"] == [1]


def test_the_daily_limit_counts_the_two_calls_as_one_synopsis(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g, spent = Gen(AI), []
    make(cfg=sy_cfg(), generator=g, on_spend=lambda: spent.append(1))
    assert spent == [1] and g.record_calls == 1 and g.calls == 1


def test_a_limit_reached_stops_both_calls(gem, cfg, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = Gen(AI)

    def over():
        raise LimitReached("You have used today's AI synopses.")
    with pytest.raises(LimitReached):
        make(cfg=sy_cfg(), generator=g, on_spend=over)
    assert g.calls == 0 and g.record_calls == 0


def test_a_broken_record_does_not_stop_the_synopsis(gem, cfg, monkeypatch):
    from app.ai import record as rec
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    def broken(*a, **k):
        raise ValueError("bug in the record")
    monkeypatch.setattr(rec, "build", broken)
    s = make(cfg=sy_cfg(), generator=Gen(AI))
    assert s["ai"] is True and s["ref"] == "GEM/2026/B/8293735"


def test_without_a_key_the_record_adds_nothing_and_costs_nothing(gem, cfg):
    g = Gen(AI)
    s = make(generator=g)
    assert g.calls == 0 and g.record_calls == 0 and s["ai"] is False
    assert not any(n["text"].startswith(("Buyer's conditions", "Bid end:")) for n in s["notes"])


@pytest.mark.parametrize("field,value,want", [
    ("emd_rs", "Rs 50,000", 50000.0), ("turnover_rs", "25 Lakh", 2_500_000.0), ("emd_rs", "not required", False),
    ("experience_years", "3 years", 3), ("epbg_percent", "3.00%", 3), ("bid_end", "07-12-2026 14:00:00", "07-12-2026 14:00"),
    ("published", "Dated 19-11-2026", "19-11-2026"), ("reverse_auction", "No", False), ("reverse_auction", "Yes", True),
    ("mse_purchase_preference", "L1 + 15%", 15), ("payment_terms", "within 10 days", "within 10 days"),
    ("experience_years", "several", None),
])
def test_record_values_take_this_modules_types(field, value, want):
    assert sy._typed(field, value) == want
