from app.extract import extract
from tests.pdfmaker import make_pdf

PDF = "application/pdf"


def run(doc_type, *lines):
    return extract(doc_type, PDF, make_pdf(list(lines)))


def test_gst_pan_udyam_iso():
    assert run("gst", "GSTIN: 27AAPFU0939F1ZV") == {"gstin": "27AAPFU0939F1ZV"}
    assert run("pan", "Permanent Account Number ABCDE1234F") == {"pan": "ABCDE1234F"}
    u = run("udyam", "Udyam Registration Number: UDYAM-MH-12-0012345",
            "Type of Enterprise: Small")
    assert u == {"udyam_number": "UDYAM-MH-12-0012345", "enterprise_type": "small"}
    i = run("iso", "Certified to ISO 9001:2015", "Certificate No: QMS/2024/0042")
    assert i == {"standard": "ISO 9001:2015", "certificate_no": "QMS/2024/0042"}


def test_turnover_and_work_order():
    assert run("turnover", "Turnover for FY 2023-24 was Rs. 2.5 Crore") == {
        "financial_year": "2023-24", "amount": 2.5e7}
    w = run("work_order", "Employer: PWD Division Bhopal",
            "Name of work: Road repair", "Value Rs. 12,50,000",
            "Completed on 15/03/2023")
    assert w["value"] == 1250000 and w["completed_on"] == "2023-03-15"
    assert w["buyer"] == "PWD Division Bhopal"


def test_unreadable_images_and_other_give_nothing():
    assert extract("gst", "image/png", b"\x89PNG\r\n\x1a\n") == {}
    assert extract("gst", PDF, b"not a pdf") == {}
    assert extract("other", PDF, make_pdf(["anything"])) == {}
