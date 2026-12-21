"""Parsing a GeM bid document, and the glyph noise it arrives wrapped in."""
from app.bidpdf import _clean, _field, _money, parse_bid_pdf

# The extractor interleaves Devanagari with English, leaving marks between runs.
NOISY = (
    "/Bid Offer Validity From End Date 180 Days / / ! ! "
    "/Ministry/State Name Ministry Of Defence "
    "/Department Name Department Of Defence Research Development "
    "/Organisation Name Office Of Dg Ns M % % "
    "/Office Name % % / Contact details of Grievance redressal "
    "HOD Email id :gdmm.npol@gov.in Buyer Email id: muralikrishnan.npol@gov.in "
    "/Total Quantity 1 /Item Category Tribo-electric Nanogenerator TENG System"
)


def test_short_abbreviated_names_survive_noise_stripping():
    """Regression: 'Office Of Dg Ns M' was cut to 'Office'.

    Every token in that name is one or two characters, so a stripper that treats
    short trailing tokens as glyph noise eats the value itself.
    """
    assert _field(NOISY, "Organisation Name") == "Office Of Dg Ns M"


def test_letterless_trailing_noise_is_removed():
    assert _field("Total Quantity 5058 & & ' ' /Item Category", "Total Quantity") == "5058"
    assert (_field("State Name Ministry Of Power /Department Name Contracts", "State Name")
            == "Ministry Of Power")


def test_ten_digit_value_is_money_not_a_phone_number():
    assert _money(_field("Estimated Bid Value 1000000000 /Type of Bid", "Estimated Bid Value")) == 1e9
    assert _field("Office Name Stores 9876543210 /Type of Bid", "Office Name") is None


def test_contact_details_never_survive_extraction():
    """Rule #7: the document prints buyer emails; none may reach a field."""
    office = _field(NOISY, "Office Name")
    assert office is None or "@" not in office
    for value in parse_bid_pdf(b"").values():
        assert "@" not in str(value)


def test_item_list_stops_before_gem_search_dump_and_criteria():
    """Regression: 11k GeM titles ran on into "GeMARPTS - . / - . / / Searched
    Strings used in GeMARPTS ..." and the turnover/experience criteria."""
    flat = _clean(
        "/Item Category Water Tight hatch 9 GeMARPTS - . / - . / / Searched Strings "
        "used in GeMARPTS BOLTED HATCHEs GeMARPTS 0 0 / Searched Result generated in "
        "GeMARPTS Metal Pole / Relevant Categories selected for notification Bolt"
    )
    assert _field(flat, "Item Category") == "Water Tight hatch 9"
    flat = _clean(
        "/Item Category Guidewires V2 Q2 % % % % 3 3 1 1 /Minimum Average Annual "
        "Turnover of the bidder For 3 Years 1 Lakh s % % % % 3 3 1 1 /OEM Average "
        "Turnover Last 3 Years 6 Lakh s"
    )
    assert _field(flat, "Item Category") == "Guidewires V2 Q2"
    flat = _clean("/Item Category Safes V3 Q2 + + / / ./ ./ % % /Years of Past Experience 3")
    assert _field(flat, "Item Category") == "Safes V3 Q2"


def test_clean_drops_control_characters_and_bracket_runs():
    assert _clean("Damodar\x01Valley [ [ ( ( Corporation") == "Damodar Valley Corporation"


def test_money_takes_numbers_and_refuses_boilerplate():
    assert _money("9000000") == 9000000.0
    assert _money("1,80,000") == 180000.0
    # GeM repeats a disclaimer where a value is absent; that is not a number.
    assert _money("indicated above is being declared solely for the purpose of") is None
    assert _money(None) is None
    assert _money("") is None


def test_unreadable_pdf_returns_empty_rather_than_raising():
    """A bad document must not kill an enrichment run."""
    assert parse_bid_pdf(b"not a pdf at all") == {}
    assert parse_bid_pdf(b"") == {}


def test_clean_drops_hindi_words_with_leaked_ascii():
    # pdfium prints each Hindi word once, with some glyphs mapped to ASCII; the
    # letters and short numbers inside that Hindi must not survive as values.
    raw = ("Type of Bid Two Packet Bid\r\nतकनीक\x10 मूUयांकन के दौरान 'पWीकरण हेतु\r\n"
           "अनुमत समय /Time allowed\nContract Period 1 Year(s)\r\n"
           "टनओ% वर (3 वष2 का)\r\n/Minimum Average Annual Turnover")
    flat = _clean(raw)
    assert _field(flat, "Type of Bid") == "Two Packet Bid"
    assert _field(flat, "Contract Period") == "1 Year s"
    assert "Time allowed" in flat and "/Minimum Average" in flat


def test_eligibility_terms_from_gem_text():
    from app.bidpdf import eligibility_terms
    flat = _clean(
        "/Item Category Guidewires /Minimum Average Annual Turnover of the bidder "
        "For 3 Years 1 Lakh s % % /OEM Average Turnover Last 3 Years 6 Lakh s "
        "/Years of Past Experience Required 3 Years /Document required from seller "
        "Experience Criteria,Bidder Turnover,Certificate (Requested in ATC),OEM "
        "Authorization Certificate /Bid Details")
    assert eligibility_terms(flat) == {
        "min_turnover": 100000.0, "min_experience_years": 3.0,
        "required_documents": ["Experience Criteria", "Bidder Turnover",
                               "Certificate Requested in ATC",
                               "OEM Authorization Certificate"]}
    assert eligibility_terms("/Item Category Pens") == {}
    assert eligibility_terms(_clean("Minimum Average Annual Turnover of the bidder "
                                    "For 3 Years 2 Crore s")) == {"min_turnover": 2e7}



def test_emd_detail_says_required_no_and_the_value_disclaimer_is_not_a_value():
    from tests.pdfmaker import make_pdf
    disclaimer = ("Estimated Bid Value indicated above is being declared solely for the "
                  "purpose of 2026 1234")
    no_emd = parse_bid_pdf(make_pdf(["EMD Detail", "/Required No", "/ePBG Detail",
                                     "/Required Yes", disclaimer]))
    assert no_emd["emd_required"] is False
    assert "emd_amount" not in no_emd and "estimated_value" not in no_emd
    # ePBG's "No" is not the EMD's, and a stated amount is read as before.
    paid = parse_bid_pdf(make_pdf(["EMD Detail", "/Advisory Bank HDFC Bank", "EMD Amount 18000",
                                   "/ePBG Detail", "/Required No",
                                   "Estimated Bid Value 250000"]))
    assert paid["emd_amount"] == 18000 and "emd_required" not in paid
    assert paid["estimated_value"] == 250000


def test_pdfs_are_read_from_several_threads_without_crashing():
    """pdfium is not thread-safe: two threads in it at once killed the daily fetch
    with a segmentation fault (21 Dec 2026). In a child process, as a crash there
    would take the test run with it."""
    import subprocess
    import sys
    code = """
import sys, time
sys.path[:0] = [".", "tests"]
from concurrent.futures import ThreadPoolExecutor
from pdfmaker import make_pdf
from app.bidpdf import is_wrong_document, parse_bid_pdf
from app.extract import pdf_text
data = make_pdf(["GEM/2026/B/1 Bid Details"] + [f"line {i}" for i in range(60)])
end = time.time() + 3
def work(_):
    while time.time() < end:
        assert not is_wrong_document(data, "GEM/2026/B/1")
        assert "line 59" in pdf_text(data)
        parse_bid_pdf(data)
with ThreadPoolExecutor(4) as pool:
    list(pool.map(work, range(4)))
print("fine")
"""
    got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert got.returncode == 0 and "fine" in got.stdout, got.stderr[-600:]
