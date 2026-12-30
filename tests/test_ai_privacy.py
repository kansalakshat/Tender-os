"""Rule #7 for document text: what is removed before anything is kept or sent to AI.

Every name, number and address here is made up; the layouts are GeM's."""
import pytest

from app.ai import privacy as pv

GEM_CONSIGNEES = """Bid Number: GEM/2026/B/8307111
/ Consignees/Reporting Officer and Quantity
1 Sunita Verma
452010,State Bank Foundation
Institute Chetana Indore Plot No 5
2 Mohan Lal Gupta 481776,Kendriya Vidyalaya Samnapur Nainpur, Dist. Mandla
3

Ravi Shankar

Tiwari

482001,Kendriya Vidyalaya No 1 Jabalpur
Beneficiary :
PRINCIPAL
KENDRIYA VIDYALAYA SAMNAPUR NAINPUR, PIN - 481776
(Mohan Lal Gupta)
/ Bid splitting not applied.
3 Year (s) experience of similar work is required for this service contract."""


def test_gem_officer_names_go_and_the_addresses_stay():
    out = pv.clean_page(GEM_CONSIGNEES, gem=True)
    for name in ("Sunita", "Verma", "Mohan Lal", "Gupta", "Ravi", "Tiwari", "PRINCIPAL"):
        assert name not in out, name
    for kept in ("452010,State Bank Foundation", "481776,Kendriya Vidyalaya Samnapur Nainpur",
                 "482001,Kendriya Vidyalaya No 1 Jabalpur", "Bid splitting not applied", "3 Year (s) experience"):
        assert kept in out, kept


def test_names_are_only_removed_in_gem_layouts():
    nit = "1 Sunita Verma\n452010,State Bank Foundation"
    assert "Sunita" in pv.clean_page(nit, gem=False)                 # a state NIT's lines are left alone


@pytest.mark.parametrize("text", [
    "write to ravi.k@example.gov.in for queries", "Mobile 9826041234.", "call +91 98260 41234 now",
    "Account No.\n12345678901", "Account No. 123456789012345 IFSC", "State Bank of India AC No: 34567890123",
    "A/C No. 1234567", "account number: 99887766554433",
])
def test_contacts_and_bank_accounts_are_removed(text):
    out = pv.clean_text(text)
    for bad in ("ravi.k@", "9826041234", "98260 41234", "12345678901", "123456789012345", "34567890123",
                "1234567", "99887766554433"):
        assert bad not in out, (text, out)


@pytest.mark.parametrize("code", ["SBIN0001234", "UBIN0592200", "HDFC0ABC123"])
def test_ifsc_codes_are_removed(code):
    assert code not in pv.clean_text(f"IFSC Code {code} Bank Name Union Bank")


@pytest.mark.parametrize("text", [
    "Estimated Bid Value in INR (Inclusive of all taxes) 166888921",
    "EMD Amount 50000", "Bid Number: GEM/2026/B/8293735", "Bid End Date/Time 30-11-2026 14:00:00",
    "Details of the premise:1793255978.pdf", "Excel Upload Required : BOQ80 - 1795421000.xlsx",
    "Pincode 482001", "ePBG Percentage(%) 3.00", "Minimum Average Annual Turnover 25 Lakh (s)",
    "L1+X% 15", "Tender ID 2026_UAD_553429_3", "Account Payee Demand Draft in favour of the buyer",
])
def test_tender_facts_survive(text):
    assert pv.clean_text(text) == text


def test_cleaning_twice_changes_nothing():
    once = pv.clean_page(GEM_CONSIGNEES + "\nmail a.b@example.com, Account No. 12345678901", gem=True)
    assert pv.clean_page(once, gem=True) == once


def test_clean_pages_keeps_page_count_and_order():
    pages = ["Bid Number: GEM/2026/B/1 page one", "", "mail x@y.in on page three"]
    out = pv.clean_pages(pages)
    assert len(out) == 3 and out[0] == pages[0] and out[1] == "" and "x@y.in" not in out[2]


def test_gem_is_detected_from_the_first_pages():
    assert pv.is_gem(["Bid Number: GEM/2026/B/8293735 Dated: 19-11-2026"])
    assert pv.is_gem(["", "बिड संख्या/Bid Number : GEM/2026/B/1"])
    assert not pv.is_gem(["Tender ID 2026_UAD_553429_3 Notice Inviting Tender"])
