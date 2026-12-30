"""GeM bid facts read by rules: free, exact, and with the page each came from.

The text below is how app.bidpdf._clean flattens real GeM bid PDFs (labels and
values from bids GEM/2026/B/8293735, 8307111 and 8307153; no contacts)."""
from app.ai import gemfacts as gf

P1 = ("/Bid Details / /Bid End Date/Time 30-11-2026 14:00:00 / /Bid Opening Date/Time 01-12-2026 14:00:00 "
      "/Bid Offer Validity From End Date 180 Days / /Ministry/State Name Ministry Of Education "
      "/Department Name Department Of School Education And Literacy /Organisation Name Kendriya Vidyalaya "
      "Sangathan /Office Name Kendriya Vidyalaya Sangathan R O Jabalpur / Contact details of Grievance "
      "redressal HOD /Item Category Security Manpower Service Version 2.0 - Office/Commercial/Institutions/ "
      "Residential; Unarmed Security Guard /Contract Period 1 Year s / /Minimum Average Annual Turnover of the "
      "bidder For the last 3 Financial Years 25 Lakh s / /%Years of Past Experience Required for same/similar "
      "service 3 Year s /Past Experience of Similar Services required Yes /Turnover eligibility criteria GeM "
      "verified turnover / / MSE Relaxation for Years Of Experience and Turnover Yes Complete /Bid Number : "
      "GEM/2026/B/8293735 /Dated: 19-11-2026 / Bid Document 1 / 14")
P2 = ("/ / Startup Relaxation for Years Of Experience and Turnover No /Document required from seller "
      "Experience Criteria,Bidder Turnover,Certificate Requested in ATC ,Additional Doc 1 Requested in ATC In "
      "case any bidder is seeking exemption from Experience / Turnover Criteria, the supporting documents "
      "/ Number of days for which Bid would be auto-extended 3 / Number of Auto Extension count 1 /Bid to RA "
      "enabled No /Type of Bid Two Packet Bid /Time allowed for Technical Clarifications during technical "
      "evaluation 2 Days / Estimated Bid Value in INR Inclusive of all taxes 1952971 Payment Timelines Payments "
      "shall be made to the Seller within 10 days of issue of service delivery acceptance certificate SDAC and "
      "on-line submission of bills /Evaluation Method Total value wise evaluation / Financial Document "
      "Indicating Price Breakup Required Yes /Arbitration Clause No /EMD Detail /Advisory Bank State Bank of "
      "India /EMD Amount 50000 2 / 14")
P3 = ("/ePBG Detail /Advisory Bank State Bank of India % /ePBG Percentage % 3.00 /Duration of ePBG required "
      "Months . 12 a . / /EMD EXEMPTION: The bidder seeking EMD exemption /MII Compliance /MII Compliance Yes "
      "/MSE Purchase Preference /MSE Purchase Preference Yes / L1+X% / Purchase Preference to MSE OEMs/ Service "
      "Provider available upto price within L1+X% 15 / / Percentage of Bid quantity")
P4 = ("Pre Bid Detail s /Pre-Bid Date and Time /Pre-Bid Venue 07-12-2026 12:00:00 SBFI Chetana Indore "
      "Facility Management Service /Name of states/ UT for geographical presence is required Madhya Pradesh "
      "/Addon s")
P10 = ("Buyer Added Bid Specific Terms and Conditions 1. Generic OPTION CLAUSE 25% : The buyer can increase "
       "or decrease the contract quantity")


def facts():
    return gf.read([P1, P2, P3, P4, "", "", "", "", "", P10])


def v(f, key):
    return f[key].value if key in f else None


def test_the_headline_facts_and_their_pages():
    f = facts()
    assert v(f, "bid_no") == "GEM/2026/B/8293735" and f["bid_no"].page == 1
    assert v(f, "published") == "19-11-2026"
    assert v(f, "bid_end") == "30-11-2026 14:00" and v(f, "bid_opening") == "01-12-2026 14:00"
    assert v(f, "validity_days") == 180
    assert v(f, "ministry") == "Ministry Of Education"
    assert v(f, "department") == "Department Of School Education And Literacy"
    assert v(f, "organisation") == "Kendriya Vidyalaya Sangathan"
    assert v(f, "office") == "Kendriya Vidyalaya Sangathan R O Jabalpur"
    assert v(f, "item_category").startswith("Security Manpower Service Version 2.0")
    assert v(f, "contract_period") == "1 Year"
    assert v(f, "estimated_value") == 1952971 and f["estimated_value"].page == 2


def test_eligibility_reads_the_figure_not_the_three_years():
    f = facts()
    assert v(f, "turnover_rs") == 25_00_000 and v(f, "turnover_text") == "Rs 25 Lakh"
    assert v(f, "experience_years") == 3
    assert v(f, "similar_experience") is True
    assert v(f, "turnover_check") == "GeM verified turnover"
    assert v(f, "mse_relaxation") == "Yes" and v(f, "startup_relaxation") == "No"
    assert v(f, "documents") == ["Experience Criteria", "Bidder Turnover", "Certificate (Requested in ATC)",
                                 "Additional Doc 1 (Requested in ATC)"]


def test_bid_system_money_and_preferences():
    f = facts()
    assert v(f, "bid_type") == "Two Packet Bid" and v(f, "reverse_auction") is False
    assert v(f, "evaluation_method") == "Total value wise evaluation"
    assert v(f, "clarification_days") == 2 and v(f, "auto_extension_days") == 3
    assert v(f, "price_breakup") is True
    assert v(f, "payment_terms").startswith("Payments shall be made to the Seller within 10 days")
    assert v(f, "emd_rs") == 50000 and v(f, "emd_required") is True and v(f, "emd_bank") == "State Bank of India"
    assert v(f, "epbg_percent") == 3.0 and v(f, "epbg_months") == 12 and f["epbg_percent"].page == 3
    assert v(f, "mii") is True and v(f, "mse_preference") is True and v(f, "mse_margin") == 15
    assert v(f, "prebid") == "07-12-2026 12:00"
    assert v(f, "local_presence") == "Madhya Pradesh"
    assert v(f, "option_clause_pct") == 25 and f["option_clause_pct"].page == 10


def test_emd_and_epbg_not_required():
    f = gf.read(["Bid Number : GEM/2026/B/8307153 /EMD Detail /Required No /ePBG Detail /Advisory Bank "
                 "State Bank of India 2 / 13", "/ePBG Detail 2 / 12 /Required No a ."])
    assert v(f, "emd_required") is False and "emd_rs" not in f
    assert v(f, "epbg_required") is False


def test_turnover_in_crore_and_lakh_with_decimals():
    for text, rs in (("25 Lakh s", 25_00_000), ("1.85 Crore", 1_85_00_000), ("185 Lakh (s)", 1_85_00_000),
                     ("12.5 Lakhs", 12_50_000)):
        f = gf.read([f"Bid Number : GEM/2026/B/1 /Minimum Average Annual Turnover of the bidder For the last 3 "
                     f"Financial Years {text} /"])
        assert v(f, "turnover_rs") == rs, text


def test_nothing_is_guessed():
    f = gf.read(["Bid Number : GEM/2026/B/1 /Minimum Average Annual Turnover of the bidder For the last 3 "
                 "Financial Years / /Years of Past Experience Required for same/similar service / /"])
    assert "turnover_rs" not in f and "experience_years" not in f
    # The old reader's mistake: the "3" of "last 3 Financial Years" is not a turnover.
    f = gf.read(["Bid Number : GEM/2026/B/1 /Minimum Average Annual Turnover of the bidder For the last 3 "
                 "Financial Years 3 / /"])
    assert "turnover_rs" not in f
    assert gf.read(["Notice Inviting Tender for guards at Indore"]) == {}


def test_contacts_never_become_a_fact():
    f = gf.read(["Bid Number : GEM/2026/B/1 /Office Name ravi.k@example.com 9826041234 /Item Category X"])
    assert "office" not in f


def test_read_pdf_pages_from_raw_text():
    # The raw text keeps the Hindi half of each label; read_pages cleans it the way bidpdf does.
    raw = "बोली संख्या/Bid Number : GEM/2026/B/8293735\nईएमडी राशि/EMD Amount 50000"
    f = gf.read_pages([raw])
    assert v(f, "bid_no") == "GEM/2026/B/8293735" and v(f, "emd_rs") == 50000


ITEMS = ("Scope Of Work For the Service:1795076721.pdf Security Manpower Service Version 2.0 - "
         "Office/Commercial/Institutions/ Residential; Unarmed Security Guard 3 /Technical Specifications / x "
         "/Additional Requirement Manpower Outsourcing Services - Minimum Wage - Unskilled; Not Required; Others "
         "2 /Technical Specifications / y /Additional Requirement Facility Management Service- Manpower Based "
         "Version 2 - Residential; Housekeeping; Skilled 8 4 / 13 /Technical Specifications")


def test_a_table_cell_before_the_item_is_not_part_of_it():
    f = gf.read(["Bid Number : GEM/2026/B/1 /Item Category Facility Management Service- Manpower based Version 2 - "
                 "Residential; Housekeeping; Skilled /Contract Period 2 Year s",
                 "Pre-Bid Venue 07-12-2026 12:00:00 SBFI Chetana Indore Facility Management Service- Manpower Based "
                 "Version 2 - Residential; Housekeeping; Skilled 8 /Technical Specifications"])
    assert v(f, "items") == [{"category": "Facility Management Service- Manpower Based",
                              "label": "Housekeeping, Skilled", "qty": 8}]


def test_items_and_quantities_from_the_specification_headings():
    f = gf.read(["Bid Number : GEM/2026/B/1 /MSE Relaxation for Years Of Experience and Turnover Yes Complete /",
                 ITEMS])
    assert v(f, "items") == [
        {"category": "Security Manpower Service", "label": "Unarmed Security Guard", "qty": 3},
        {"category": "Manpower Outsourcing Services", "label": "Unskilled staff", "qty": 2},
        {"category": "Facility Management Service- Manpower Based", "label": "Housekeeping, Skilled", "qty": 8}]
    assert f["items"].page == 2
    assert v(f, "mse_relaxation") == "Yes" and v(f, "mse_relaxation_full") is True


def test_gem_search_text_is_cut_from_the_item_category():
    f = gf.read(["Bid Number : GEM/2026/B/1 /Item Category Drum Complete fitted F/37kw Tugger Haulage , Gear Box "
                 "Complete GeMARPTS Searched Strings used in GeMARPTS gear /"])
    assert v(f, "item_category") == "Drum Complete fitted F/37kw Tugger Haulage , Gear Box Complete"


# ---- label variants found on the answer key (30 Dec 2026) ------------------------------------------
# Each text below is the flattened wording of one real bid, cut to the label.

def _one(*pages):
    head = "Bid Number : GEM/2026/B/8000001 /Dated: 19-11-2026 "
    return gf.read([head + pages[0], *pages[1:]])


def test_estimated_value_without_in_inr_and_with_paise():
    f = _one("/ Estimated Bid Value 409004.52 Payment Timelines Payments shall be made")       # GEM/2026/B/8199765
    assert f["estimated_value"].value == 409004.52
    f = _one("/ Estimated Bid Value 4000000 Payment Timelines Payments shall be made")         # GEM/2026/B/8060040
    assert f["estimated_value"].value == 4000000


def test_turnover_label_for_3_years():
    f = _one("/Minimum Average Annual Turnover of the bidder For 3 Years 20 Lakh s /OEM Average Turnover "
             "Last 3 Years 150 Lakh s / /%Years of Past Experience")                          # GEM/2026/B/8060040
    assert f["turnover_rs"].value == 2_000_000                     # the bidder's, not the OEM's 150 Lakh


def test_option_clause_in_the_buyers_own_words():
    f = _one("x", "/Buyer Added Bid Specific Terms and Conditions 1. Generic OPTION CLAUSE: The Purchaser reserves "
                  "the right to increase or decrease the quantity to be ordered up to 25 percent of bid quantity")
    assert f["option_clause_pct"].value == 25 and f["option_clause_pct"].page == 2


def test_option_clause_needs_its_own_number():
    f = _one("OPTION CLAUSE applies as per GTC /Bid to RA enabled No / 25 percent of bid quantity")
    assert "option_clause_pct" not in f


def test_emd_not_required_across_a_page_break():
    f = _one("/Mediation Clause No /Bid Details /EMD Detail 3 / 12", "/Required No /ePBG Detail /Advisory Bank "
             "State Bank of India % /ePBG Percentage % 5.00")                                  # GEM/2026/B/8199765
    assert f["emd_required"].value is False and f["emd_required"].page == 1
    assert "emd_rs" not in f and f["epbg_percent"].value == 5.0


def test_epbg_not_required_with_an_empty_cell():
    f = _one("/EMD Amount 16800 /ePBG Detail / /Required No a . /EMD EXEMPTION: The bidder")    # GEM/2026/B/8214737
    assert f["epbg_required"].value is False and f["emd_rs"].value == 16800


def test_a_required_emd_is_not_read_as_not_required():
    f = _one("/EMD Detail /Advisory Bank State Bank of India /EMD Amount 50000 /ePBG Detail /Required No")
    assert f["emd_required"].value is True and f["emd_rs"].value == 50000


def test_relaxations_on_a_goods_bid_without_and_turnover():
    # GEM/2026/B/8199765 page 2: goods bids end the label at "for Years Of Experience".
    f = _one("/ MSE Relaxation for Years Of Experience Yes | Complete / Startup Relaxation for Years Of "
             "Experience Yes | Complete Bid Details")
    assert f["mse_relaxation"].value == "Yes" and "mse_relaxation_full" in f
    assert f["startup_relaxation"].value == "Yes"
