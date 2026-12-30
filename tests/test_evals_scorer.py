"""The answer-key scorer (evals/scorer.py): how every AI step is judged.

A fact is correct, missing, wrong, or invented. Wrong and invented are the ones that
must never happen, so they fail the run; missing only lowers the found share."""
import csv
import json

import pytest

from evals import scorer as sc

KEY = [
    # tender, field, expected, page, quote, note, checked_by
    ("GEM/2026/B/1", "emd_rs", "50000", "2", "EMD Amount 50000", "", "amul"),
    ("GEM/2026/B/1", "turnover_rs", "25 Lakh", "1", "25 Lakh(s)", "", "amul"),
    ("GEM/2026/B/1", "bid_end", "30-11-2026 14:00", "1", "", "", "amul"),
    ("GEM/2026/B/1", "experience_years", "not stated", "", "", "", "amul"),
    ("GEM/2026/B/1", "mse_relaxation", "Yes, complete", "1", "", "", "amul"),
    ("GEM/2026/B/1", "epbg_percent", "3", "3", "", "", ""),
    ("GEM/2026/B/1", "local_office_state", "Madhya Pradesh", "5", "", "", "amul"),
    ("GEM/2026/B/1", "penalties", "", "", "", "in the NIT attachment", "amul"),
    ("GEM/2026/B/2", "emd_rs", "not required", "2", "Required No", "", "amul"),
]


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "answer_key.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(sc.COLUMNS)
        w.writerows(KEY)
    return sc.load_key(path)


def record(**facts):
    """{tender: {field: {"value", "page"}}} from field=(value, page) pairs."""
    out = {}
    for name, (value, page) in facts.items():
        tender, field = name.split("__")
        out.setdefault(tender.replace("_", "/"), {})[field] = {"value": value, "page": page}
    return out


PERFECT = {
    "GEM/2026/B/1": {
        "emd_rs": {"value": 50000, "page": 2}, "turnover_rs": {"value": "₹25,00,000", "page": 1},
        "bid_end": {"value": "2026-11-30T14:00:00", "page": 1}, "experience_years": {"value": None, "page": None},
        "mse_relaxation": {"value": "yes", "page": 1}, "epbg_percent": {"value": "3.00%", "page": 3},
        "local_office_state": {"value": "Office in Madhya Pradesh required", "page": 5},
    },
    "GEM/2026/B/2": {"emd_rs": {"value": "not required", "page": 2}},
}


# ---- reading the key ---------------------------------------------------------------------------

def test_load_key_skips_note_rows_and_counts_unchecked(key):
    assert set(key.facts) == {"GEM/2026/B/1", "GEM/2026/B/2"}
    assert "penalties" not in key.facts["GEM/2026/B/1"]            # a note, not scored
    assert key.unchecked == [("GEM/2026/B/1", "epbg_percent")]
    assert key.facts["GEM/2026/B/1"]["emd_rs"].page == 2


def test_load_key_refuses_unknown_fields_and_bad_rows(tmp_path):
    path = tmp_path / "k.csv"
    path.write_text(",".join(sc.COLUMNS) + "\nGEM/1,emd_amount,5,1,,,a\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2: unknown field 'emd_amount'"):
        sc.load_key(path)
    path.write_text(",".join(sc.COLUMNS) + "\nGEM/1,emd_rs,5,one,,,a\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2: page"):
        sc.load_key(path)
    path.write_text("tender,field\nGEM/1,emd_rs\n", encoding="utf-8")
    with pytest.raises(ValueError, match="columns"):
        sc.load_key(path)
    path.write_text(",".join(sc.COLUMNS) + "\nGEM/1,emd_rs,5,1,,,a\nGEM/1,emd_rs,6,1,,,a\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 3: emd_rs twice"):
        sc.load_key(path)


# ---- values in any spelling ---------------------------------------------------------------------

@pytest.mark.parametrize("field,a,b", [
    ("emd_rs", "50000", 50000), ("emd_rs", "Rs 50,000", "₹50000.00"), ("turnover_rs", "25 Lakh", 2500000),
    ("turnover_rs", "1.85 Crore", "₹1,85,00,000"), ("turnover_rs", "25 Lakh(s)", "25 lakhs"),
    ("bid_end", "30-11-2026 14:00", "2026-11-30T14:00:00"), ("bid_end", "30-11-2026 14:00", "30-11-2026 14:00:00"),
    ("published", "19-11-2026", "2026-11-19"), ("validity_days", "180", "180 Days"),
    ("epbg_percent", "3", "3.00%"), ("mse_purchase_preference", "L1 + 15%", "15"),
    ("mse_relaxation", "Yes, complete", "Yes"), ("reverse_auction", "No", False),
    ("contract_period", "2 Years 1 Day", "2 Year(s) 1 Day(s)"), ("emd_rs", "not required", "Not required"),
    ("experience_years", "not stated", None), ("experience_years", "not stated", ""),
    ("local_office_state", "Madhya Pradesh", "office in madhya pradesh"),
    ("mse_purchase_preference", "not required", "No"),              # "MSE Purchase Preference: No"
    ("emd_rs", "not required", "no"),
    ("estimated_value_rs", "409004.52", 409004),                    # paise do not matter
])
def test_same_value_in_different_spellings(field, a, b):
    assert sc.same(field, a, b)


@pytest.mark.parametrize("field,a,b", [
    ("emd_rs", "50000", 5000), ("turnover_rs", "25 Lakh", "25 Crore"), ("turnover_rs", "25 Lakh", 3),
    ("bid_end", "30-11-2026 14:00", "30-11-2026 15:00"), ("published", "19-11-2026", "11-19-2026"),
    ("mse_relaxation", "Yes, complete", "No"), ("emd_rs", "not required", 0), ("emd_rs", "50000", "not required"),
    ("local_office_state", "Madhya Pradesh", "Maharashtra"), ("epbg_percent", "3", "5"),
    ("local_office_state", "Madhya Pradesh", "Uttar Pradesh"),       # one shared word is not enough
    ("bid_end", "soon", "soon"),                                     # unreadable never matches
    ("experience_years", "1", True), ("reverse_auction", "No", "maybe"),
    ("mse_relaxation", "No", "not required"),                        # "no" is a value for yes/no fields
    ("estimated_value_rs", "409004.52", 409002),                    # rupees do
])
def test_different_values(field, a, b):
    assert not sc.same(field, a, b)


# ---- scoring ---------------------------------------------------------------------------------

def test_a_perfect_record_scores_everything_correct(key):
    r = sc.score(key, PERFECT)
    assert r.counts == {"correct": 8, "missing": 0, "wrong": 0, "invented": 0, "wrong_page": 0}
    assert r.found_share == 1.0 and r.passed()


def test_each_kind_of_mistake_is_named(key):
    bad = json.loads(json.dumps(PERFECT))
    t = bad["GEM/2026/B/1"]
    t["emd_rs"]["value"] = 5000                                    # wrong
    del t["turnover_rs"]                                           # missing
    t["experience_years"] = {"value": 3, "page": 1}                # invented: the bid says nothing
    t["epbg_percent"]["page"] = 4                                  # right value, wrong page
    r = sc.score(key, bad)
    assert r.counts == {"correct": 4, "missing": 1, "wrong": 1, "invented": 1, "wrong_page": 1}
    kinds = {(x.tender, x.field): x.verdict for x in r.results}
    assert kinds[("GEM/2026/B/1", "emd_rs")] == "wrong" and kinds[("GEM/2026/B/1", "turnover_rs")] == "missing"
    assert not r.passed()


@pytest.mark.parametrize("change", ["invented", "wrong_page"])
def test_invented_and_wrong_page_alone_fail_the_run(key, change):
    bad = json.loads(json.dumps(PERFECT))
    if change == "invented":
        bad["GEM/2026/B/1"]["experience_years"] = {"value": 3, "page": 1}
    else:
        bad["GEM/2026/B/1"]["emd_rs"]["page"] = 7
    r = sc.score(key, bad)
    assert r.counts["wrong"] == 0 and r.counts[change] == 1 and not r.passed()


def test_a_tender_missing_from_the_record_is_all_missing(key):
    r = sc.score(key, {"GEM/2026/B/1": PERFECT["GEM/2026/B/1"]})
    assert r.counts["missing"] == 1 and r.counts["wrong"] == 0


def test_found_share_and_the_pass_rule(key):
    partial = {"GEM/2026/B/1": {k: v for k, v in PERFECT["GEM/2026/B/1"].items() if k in ("emd_rs", "bid_end")}}
    r = sc.score(key, partial)
    # found share counts only facts the bid states (7 here): "not stated" ones are free
    assert r.counts["wrong"] == 0 and r.found_share == pytest.approx(2 / 7)
    assert r.passed(min_found=0.2) and not r.passed(min_found=0.9)


def test_a_page_counts_only_when_the_key_has_one(key):
    r = sc.score(key, json.loads(json.dumps(PERFECT).replace('"page": 2}}', '"page": 9}}')))
    # GEM/2026/B/2's emd_rs: right value, page 9 instead of 2
    assert r.counts["wrong_page"] == 1


def test_extra_fields_in_the_record_are_ignored(key):
    extra = json.loads(json.dumps(PERFECT))
    extra["GEM/2026/B/1"]["something_new"] = {"value": 1, "page": 1}
    assert sc.score(key, extra).counts["correct"] == 8


def test_summary_lists_the_problems_first(key):
    bad = json.loads(json.dumps(PERFECT))
    bad["GEM/2026/B/1"]["emd_rs"]["value"] = 5000
    text = sc.score(key, bad).summary()
    assert text.splitlines()[0].startswith("WRONG    GEM/2026/B/1 emd_rs: expected 50000")
    assert "7/8 correct" in text and "1 unchecked" in text


# ---- the command --------------------------------------------------------------------------------

def test_cli_exit_codes(tmp_path, capsys):
    keyfile = tmp_path / "k.csv"
    with open(keyfile, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(sc.COLUMNS)
        w.writerows(KEY)
    rec = tmp_path / "r.json"
    rec.write_text(json.dumps(PERFECT), encoding="utf-8")
    assert sc.main([str(keyfile), str(rec)]) == 0
    assert "8/8 correct" in capsys.readouterr().out
    rec.write_text(json.dumps({"GEM/2026/B/1": {"emd_rs": {"value": 1, "page": 2}}}), encoding="utf-8")
    assert sc.main([str(keyfile), str(rec)]) == 1                          # a wrong fact fails
    rec.write_text(json.dumps({}), encoding="utf-8")
    assert sc.main([str(keyfile), str(rec), "--min-found", "0.5"]) == 1    # too little found
    assert sc.main([str(keyfile), str(tmp_path / "none.json")]) == 2
    rec.write_text("not json", encoding="utf-8")
    assert sc.main([str(keyfile), str(rec)]) == 2


def test_the_repository_answer_key_loads():
    key = sc.load_key(sc.DEFAULT_KEY)
    assert len(key.facts) >= 3
    assert all(f in sc.FIELDS for t in key.facts.values() for f in t)


def test_no_pages_scores_values_only(key, tmp_path):
    no_pages = {t: {f: {"value": v["value"]} for f, v in facts.items()} for t, facts in PERFECT.items()}
    assert sc.score(key, no_pages).counts["wrong_page"] == 7
    assert sc.score(key, no_pages, pages=False).counts["correct"] == 8
    rec = tmp_path / "r.json"
    rec.write_text(json.dumps(no_pages), encoding="utf-8")
    keyfile = tmp_path / "k.csv"
    with open(keyfile, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(sc.COLUMNS)
        w.writerows(KEY)
    assert sc.main([str(keyfile), str(rec)]) == 1 and sc.main([str(keyfile), str(rec), "--no-pages"]) == 0


# ---- text spelling (30 Dec 2026: "on-line submission of bills") ---------------------------------------

@pytest.mark.parametrize("expected,got", [
    ("within 10 days of SDAC and online bill submission",
     "Payments within 10 days of issue of SDAC and on-line submission of bills"),
    ("Bill sent by e-mail", "bills are sent by email"),
])
def test_text_spelling_does_not_make_a_fact_wrong(expected, got):
    assert sc.same("payment_terms", expected, got)


@pytest.mark.parametrize("expected,got", [
    ("within 10 days of SDAC", "within 21 days of SDAC"),           # a different number
    ("salaries wages first claim", "salaries paid monthly"),         # a missing word
    ("biometric attendance", "manual attendance register"),
])
def test_text_with_a_different_word_or_number_is_still_wrong(expected, got):
    assert not sc.same("payment_terms", expected, got)


def test_plurals_and_hyphens_only():
    assert sc._words("on-line bills days class 2026s") == frozenset({"online", "bill", "day", "class", "2026s"})
