from decimal import Decimal
from types import SimpleNamespace as NS

from app.eligibility import checklist, needs_check


def tender(title, value=None):
    return NS(title=title, estimated_value=value)


def company(**kw):
    return NS(**{"registrations": [], "years_in_business": None,
                 "annual_turnover": None, "largest_similar_work": None, **kw})


def test_oem_clue_is_settled_by_the_companys_registration():
    t = tender("Comprehensive AMC of cell counter with OEM or authorised dealer")
    assert needs_check(t, company())
    assert not needs_check(t, company(registrations=["dealer"]))


def test_general_norms_alone_never_flag_a_row():
    """Value unpublished means norm items are always 'check'; flagging on them
    would flag every tender in the corpus."""
    assert not needs_check(tender("Painting of office building"),
                           company(years_in_business=1))


def test_published_value_is_held_to_the_80_and_30_percent_norms():
    t = tender("Construction of culvert", Decimal("1000000"))
    c = company(largest_similar_work=Decimal("800000"), annual_turnover=Decimal("200000"))
    items = {i.label: i for i in checklist(t, c)}
    assert items["Similar work, last 7 years"].ok          # 800k >= 80% of 1M
    assert not items["Average annual turnover"].ok         # 200k < 30% of 1M
    assert needs_check(t, c)


def test_title_false_positives_seen_in_the_corpus_are_not_clues():
    assert not needs_check(tender("SUPPLY OF GATE VALVE FOR BOILER STARTUP VENT"), company())
    assert not needs_check(tender("Manufacturing and Supply of Head Hardened Rails"), company())


def test_a_visitor_without_a_profile_still_gets_the_norms():
    labels = [i.label for i in checklist(tender("Painting"), None)]
    assert "Similar work, last 7 years" in labels and "Time in business" in labels


# ---- answers that only mean something after enrichment ----

def _tender(value=None, **raw):
    class T:
        title = "Supply of transformers"
        estimated_value = value
        raw_payload = raw
    return T()


def _company(**kw):
    class C:
        registrations = kw.pop("registrations", [])
        years_in_business = None
        annual_turnover = None
        largest_similar_work = None
        bid_capacity = kw.pop("bid_capacity", None)
        emd_budget = kw.pop("emd_budget", None)
    return C()


def _item(items, label):
    return next((i for i in items if i.label == label), None)


def test_emd_is_checked_against_the_budget():
    from decimal import Decimal
    from app.eligibility import checklist

    tender = _tender(raw_payload_emd=None, emd_amount=180000.0)
    tight = _item(checklist(tender, _company(emd_budget=Decimal("100000"))),
                  "Earnest money deposit")
    assert tight is not None and tight.ok is False
    assert "exceed" in tight.detail

    roomy = _item(checklist(tender, _company(emd_budget=Decimal("300000"))),
                  "Earnest money deposit")
    assert roomy.ok is True


def test_registered_mse_is_exempt_from_emd_regardless_of_budget():
    from app.eligibility import checklist

    item = _item(checklist(_tender(emd_amount=999999.0),
                           _company(registrations=["mse"])), "Earnest money deposit")
    assert item.ok is True
    assert "exempt" in item.detail.lower()


def test_bid_capacity_is_checked_against_the_tender_value():
    from decimal import Decimal
    from app.eligibility import checklist

    tender = _tender(value=Decimal("900000"))
    small = _item(checklist(tender, _company(bid_capacity=Decimal("500000"))),
                  "Fits your bid capacity")
    assert small.ok is False
    big = _item(checklist(tender, _company(bid_capacity=Decimal("2000000"))),
                "Fits your bid capacity")
    assert big.ok is True


def test_unanswered_questions_ask_rather_than_fail_silently():
    from decimal import Decimal
    from app.eligibility import checklist

    items = checklist(_tender(value=Decimal("900000"), emd_amount=1000.0), _company())
    assert "Add your EMD budget" in _item(items, "Earnest money deposit").detail
    assert "Add how much work" in _item(items, "Fits your bid capacity").detail


def test_nothing_appears_when_the_tender_has_no_enriched_data():
    """An un-enriched tender must not sprout empty checks."""
    from app.eligibility import checklist

    items = checklist(_tender(), _company())
    assert _item(items, "Earnest money deposit") is None
    assert _item(items, "Contract period") is None
    assert _item(items, "Fits your bid capacity") is None


def test_verdict_levels_and_missing_documents():
    from types import SimpleNamespace as N
    from app.eligibility import verdict
    raw = {"min_turnover": 1_000_000, "min_experience_years": 3,
           "required_documents": ["Bidder Turnover", "Experience Criteria",
                                  "OEM Authorization Certificate"]}
    t = N(title="Supply of pens", estimated_value=None, raw_payload=raw)
    rich = N(annual_turnover=5_000_000, years_in_business=6, registrations=[])
    docs = [N(doc_type="turnover", confirmed=True), N(doc_type="work_order", confirmed=False)]
    code, items, missing = verdict(t, rich, docs)
    assert code == "check" and missing == ["Experience Criteria"]
    assert not any(i.label == "Documents to have ready" for i in items)
    assert any("3 years" in i.detail and "3.0" not in i.detail for i in items)
    t2 = N(title="Supply of pens", estimated_value=None, raw_payload={"min_turnover": 1_000_000})
    assert verdict(t2, rich, [])[0] == "eligible"
    poor = N(annual_turnover=500_000, years_in_business=6, registrations=[])
    assert verdict(t2, poor, CONF)[0] == "not_eligible"
    assert verdict(t2, poor, [])[0] == "check"
    assert verdict(t2, None, [])[0] == "check"
    assert verdict(N(title="x", estimated_value=None, raw_payload={}), rich, [])[0] == "check"


def test_unmapped_documents_are_not_missing_and_mse_relaxation():
    from types import SimpleNamespace as N
    from app.eligibility import verdict
    raw = {"min_turnover": 1_000_000,
           "required_documents": ["Certificate (Requested in ATC)", "Additional Doc 1"]}
    t = N(title="Pens", estimated_value=None, raw_payload=raw)
    poor = N(annual_turnover=500_000, years_in_business=5, registrations=[])
    rich = N(annual_turnover=5_000_000, years_in_business=5, registrations=[])
    code, items, missing = verdict(t, rich, [])
    assert code == "eligible" and missing == []
    assert any(i.label == "Also asked for" and "Additional Doc 1" in i.detail for i in items)
    assert verdict(t, poor, CONF)[0] == "not_eligible"
    mse = N(annual_turnover=500_000, years_in_business=5, registrations=["mse"])
    assert verdict(t, mse, CONF)[0] == "not_eligible"
    t.raw_payload = {**raw, "mse_relaxation": "Yes"}
    code, items, _ = verdict(t, mse, CONF)
    assert code == "check" and any("relaxes turnover" in i.detail for i in items)
    assert verdict(t, poor, CONF)[0] == "not_eligible"


def test_badge_matches_page_verdict_with_emd(db):
    from types import SimpleNamespace as N
    from app.eligibility import badges, verdict
    from app.models import Source, Tender
    src = Source(name="GeM", base_url="https://x"); db.add(src); db.flush()
    raw = {"min_turnover": 1_000_000, "emd_amount": 50_000}
    db.add(Tender(id=1, source_id=src.id, external_ref="a", source_url="u", title="Pens",
                  status="open", raw_payload=raw)); db.commit()
    co = N(annual_turnover=5_000_000, years_in_business=5, registrations=[])
    page = verdict(N(title="Pens", estimated_value=None, raw_payload=raw), co, [])[0]
    assert page == "check" and badges(db, co, [1], []) == {1: "check"}


CONF = [__import__("types").SimpleNamespace(doc_type="turnover", confirmed=True)]


def test_doc_type_for_real_labels():
    from app.eligibility import _doc_type_for
    assert [_doc_type_for(x) for x in ("GST Certificate", "PAN Card", "ISO 9001 Certificate",
                                       "MSE Certificate", "Bidder Turnover")] == [
        "gst", "pan", "iso", "udyam", "turnover"]
    assert _doc_type_for("Company panel list") is None


def test_years_shortfall_is_only_check():
    from types import SimpleNamespace as N
    from app.eligibility import verdict
    t = N(title="Pens", estimated_value=None, raw_payload={"min_experience_years": 5})
    young = N(annual_turnover=None, years_in_business=1, registrations=[])
    assert verdict(t, young, CONF)[0] == "check"
