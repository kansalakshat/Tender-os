"""Reading any tender document into pages: PDF, Word, Excel and zip, no new library."""
import io
import zipfile

import pytest

from app.ai import reader as rd
from tests.pdfmaker import make_pages_pdf as make_pdf


def docx(paragraphs, page_break_after=None):
    body = []
    for i, p in enumerate(paragraphs):
        body.append(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>")
        if page_break_after is not None and i == page_break_after:
            body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
    xml = ('<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f'<w:body>{"".join(body)}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def xlsx(rows, sheet="BoQ"):
    strings = sorted({c for r in rows for c in r if isinstance(c, str)})
    sst = "".join(f"<si><t>{s}</t></si>" for s in strings)
    cells = []
    for i, r in enumerate(rows, 1):
        cs = []
        for j, c in enumerate(r):
            ref = f"{'ABCDEFGH'[j]}{i}"
            cs.append(f'<c r="{ref}" t="s"><v>{strings.index(c)}</v></c>' if isinstance(c, str)
                      else f'<c r="{ref}"><v>{c}</v></c>')
        cells.append(f'<row r="{i}">{"".join(cs)}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{sst}</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{''.join(cells)}</sheetData></worksheet>")
    return buf.getvalue()


def zipped(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_pdf_pages_keep_their_numbers():
    parts = rd.read(make_pdf(["NOTICE INVITING TENDER for guards", "PENALTY CLAUSE Rs 500 per day"]), "nit.pdf")
    assert len(parts) == 1 and parts[0].kind == "pdf" and parts[0].name == "nit.pdf"
    assert "PENALTY CLAUSE" in parts[0].pages[1] and parts[0].scanned == []


def test_a_page_without_text_is_marked_scanned():
    parts = rd.read(make_pdf(["Some words on page one of the notice.", ""]), "scan.pdf")
    assert parts[0].scanned == [2]


def test_word_paragraphs_and_page_breaks():
    p = rd.read(docx(["SCOPE OF WORK", "Guards for 24 hours.", "PENALTY", "Rs 500 per day."], page_break_after=1),
                "scope.docx")[0]
    assert p.kind == "docx" and len(p.pages) == 2
    assert p.pages[0] == "SCOPE OF WORK\nGuards for 24 hours." and p.pages[1] == "PENALTY\nRs 500 per day."


def test_excel_sheets_become_pages_with_their_rows():
    p = rd.read(xlsx([["Item", "Qty", "Rate"], ["Security guard", 3, 794.5]]), "BOQ_671888.xlsx")[0]
    assert p.kind == "xlsx" and p.labels == ["Sheet BoQ"]
    assert p.pages[0] == "Item | Qty | Rate\nSecurity guard | 3 | 794.5"


def test_a_zip_is_read_file_by_file():
    data = zipped({"NIT.pdf": make_pdf(["Notice inviting tender for the works"]),
                   "docs/Scope.docx": docx(["SCOPE OF WORK", "Clean the site daily."]),
                   "readme.txt": "Read the NIT first.", "photo.jpg": b"\xff\xd8\xff junk"})
    parts = rd.read(data, "work_982792.zip")
    assert [p.name for p in parts] == ["work_982792.zip/NIT.pdf", "work_982792.zip/docs/Scope.docx",
                                       "work_982792.zip/readme.txt"]
    assert "Clean the site daily." in parts[1].pages[0]


def test_zip_limits_hold():
    many = zipped({f"f{i}.txt": "words " * 5 for i in range(rd.ZIP_MAX_FILES + 5)})
    assert len(rd.read(many, "a.zip")) == rd.ZIP_MAX_FILES
    nested = zipped({"inner.zip": zipped({"x.txt": "deep"})})
    assert rd.read(nested, "outer.zip") == []                     # no zip inside a zip
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.txt", "0" * (rd.ZIP_MAX_BYTES + 1))
    assert rd.read(bomb.getvalue(), "bomb.zip") == []


@pytest.mark.parametrize("data,name", [
    (b"", "empty.pdf"), (b"%PDF-1.4 broken", "bad.pdf"), (b"PK\x03\x04 not a zip", "bad.docx"),
    (b"\xff\xd8\xff\xe0 jpeg", "photo.jpg"), (b"<html>login</html>", "page.html"), (b"\x00\x01\x02", "x.bin"),
])
def test_unreadable_files_give_nothing_and_never_raise(data, name):
    assert rd.read(data, name) == []


def test_the_kind_comes_from_the_bytes_not_the_name():
    assert rd.read(make_pdf(["A notice that is really a PDF document."]), "download.aspx")[0].kind == "pdf"
    assert rd.sniff(docx(["x"])) == "docx" and rd.sniff(xlsx([["x"]])) == "xlsx"
    assert rd.sniff(zipped({"a.txt": "x"})) == "zip" and rd.sniff(b"%PDF-1.7") == "pdf"


def test_page_limit():
    p = rd.read(make_pdf([f"Page number {i} of the long document." for i in range(1, 9)]), "long.pdf", max_pages=3)[0]
    assert len(p.pages) == 3 and p.truncated


def test_old_excel_is_read_when_xlrd_is_there_and_skipped_when_not(monkeypatch):
    import builtins
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600
    assert rd.sniff(ole) == "xls"

    class Book:
        def sheets(self):
            class Sheet:
                name = "BoQ1"
                nrows = 2

                def row_values(self, i):
                    return [["Sl", "Item", "Qty"], [1.0, "Earthwork", 25.5]][i]
            return [Sheet()]

    class Xlrd:
        @staticmethod
        def open_workbook(file_contents, on_demand):
            return Book()
    monkeypatch.setitem(__import__("sys").modules, "xlrd", Xlrd)
    p = rd.read(ole, "BOQ_982792.xls")[0]
    assert p.kind == "xls" and p.labels == ["Sheet BoQ1"] and p.pages[0] == "Sl | Item | Qty\n1 | Earthwork | 25.5"
    real_import = builtins.__import__

    def no_xlrd(name, *a, **k):
        if name == "xlrd":
            raise ImportError("no xlrd")
        return real_import(name, *a, **k)
    monkeypatch.delitem(__import__("sys").modules, "xlrd")
    monkeypatch.setattr(builtins, "__import__", no_xlrd)
    assert rd.read(ole, "BOQ_982792.xls") == []
