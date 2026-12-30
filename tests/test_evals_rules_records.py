"""evals/rules_records.py: the rules' facts in the scorer's field names, so the
answer key judges them. Each mapping is checked, and a wrong value still fails."""
from app.ai.gemfacts import Fact
from evals import rules_records as rr, scorer as sc


def test_fields_keep_their_value_and_page():
    out = rr.to_scorer({"bid_end": Fact("30-11-2026 14:00", 1), "estimated_value": Fact(1952971, 2),
                        "local_presence": Fact("Madhya Pradesh", 4)})
    assert out == {"bid_end": {"value": "30-11-2026 14:00", "page": 1},
                   "estimated_value_rs": {"value": 1952971, "page": 2},
                   "local_office_state": {"value": "Madhya Pradesh", "page": 4}}


def test_not_required_emd_and_epbg():
    out = rr.to_scorer({"emd_required": Fact(False, 3), "epbg_required": Fact(False, 2)})
    assert out["emd_rs"] == {"value": "not required", "page": 3}
    assert out["epbg_percent"] == {"value": "not required", "page": 2}
    assert sc.normalize("emd_rs", out["emd_rs"]["value"]) == sc.NOT_REQUIRED


def test_an_amount_wins_over_the_required_flag():
    out = rr.to_scorer({"emd_required": Fact(True, 2), "emd_rs": Fact(50000, 2)})
    assert out["emd_rs"]["value"] == 50000


def test_mse_preference_and_relaxations():
    out = rr.to_scorer({"mse_preference": Fact(True, 3), "mse_margin": Fact(15, 3),
                        "mse_relaxation": Fact("Yes", 1), "mse_relaxation_full": Fact(True, 1),
                        "startup_relaxation": Fact("No", 2)})
    assert sc.same("mse_purchase_preference", "L1 + 15%", out["mse_purchase_preference"]["value"])
    assert out["mse_relaxation"]["value"] == "Yes, complete" and out["startup_relaxation"]["value"] == "No"
    assert rr.to_scorer({"mse_preference": Fact(False, 3)})["mse_purchase_preference"]["value"] == "not required"
    assert "mse_purchase_preference" not in rr.to_scorer({"mse_preference": Fact(True, 3)})   # no margin read


def test_a_field_not_found_is_left_out_so_the_scorer_says_not_stated():
    assert rr.to_scorer({}) == {}


def test_the_scorer_still_fails_a_wrong_rule_value():
    key = sc.Key({"GEM/2026/B/1": {"emd_rs": sc.Expected("50000", 2, "")}}, [])
    wrong = {"GEM/2026/B/1": rr.to_scorer({"emd_rs": Fact(5000, 2)})}
    report = sc.score(key, wrong)
    assert report.counts["wrong"] == 1 and not report.passed()
