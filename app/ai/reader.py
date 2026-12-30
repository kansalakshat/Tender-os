"""Any tender document into pages of text: PDF, Word (.docx), Excel (.xlsx and, with
xlrd installed, .xls), zip, text.

No new library: Word and Excel files are zip archives of XML, read with the standard
library; PDFs go through pypdfium2 (app/ai/pdf.py, under bidpdf's lock). The kind
comes from the file's first bytes, not its name: portals serve PDFs as
"download.aspx". Nothing here raises: a file that cannot be read gives no part.

A PDF page with almost no text is listed in `scanned`: an image of a page, which
only OCR can read (done later, on request).
"""
from __future__ import annotations

import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

from .pdf import read_pages

log = logging.getLogger("ai")

MAX_PAGES = 60
ZIP_MAX_FILES = 30
ZIP_MAX_BYTES = 30 * 1024 * 1024          # unpacked, per file and in all
SCANNED_CHARS = 20                        # fewer letters than this on a PDF page: an image
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


@dataclass
class Part:
    name: str                             # file name, "bundle.zip/inner.pdf" inside a zip
    kind: str                             # pdf, docx, xlsx, text
    pages: list[str]
    labels: list[str] = field(default_factory=list)   # "Sheet BoQ" for Excel; empty = page numbers
    scanned: list[int] = field(default_factory=list)  # 1-based PDF pages that are images
    truncated: bool = False


def sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls"                      # an old Office file: GePNIC BoQs are .xls
    if data.startswith(b"PK\x03\x04"):
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return None
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return "zip"
    head = data[:2048]
    if not head or b"\x00" in head:
        return None
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if re.match(r"\s*<(!doctype|html|\?xml)", text, re.I):
        return None                       # a web page (often a login or an error), not a document
    return "text"


def _pdf(data: bytes, name: str, max_pages: int) -> Part | None:
    pages = read_pages(data, max_pages + 1)
    if not pages:
        return None
    truncated = len(pages) > max_pages
    pages = pages[:max_pages]
    scanned = [i for i, p in enumerate(pages, 1) if len(re.sub(r"\s", "", p)) < SCANNED_CHARS]
    return Part(name, "pdf", pages, scanned=scanned, truncated=truncated)


def _xml(z: zipfile.ZipFile, path: str):
    info = z.getinfo(path)
    if info.file_size > ZIP_MAX_BYTES:
        raise ValueError("too big")
    return ET.fromstring(z.read(path))


def _docx(data: bytes, name: str, max_pages: int) -> Part | None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = _xml(z, "word/document.xml")
    pages, lines = [], []
    for p in root.iter(_W + "p"):
        breaks = [b for b in p.iter(_W + "br") if b.get(_W + "type") == "page"]
        text = "".join(t.text or "" for t in p.iter(_W + "t")).strip()
        if text:
            lines.append(text)
        if breaks and lines:
            pages.append("\n".join(lines))
            lines = []
    if lines:
        pages.append("\n".join(lines))
    if not pages:
        return None
    return Part(name, "docx", pages[:max_pages], truncated=len(pages) > max_pages)


def _cell(v: str) -> str:
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else str(f)
    except ValueError:
        return v


def _xlsx(data: bytes, name: str, max_pages: int) -> Part | None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        strings = []
        if "xl/sharedStrings.xml" in names:
            strings = ["".join(t.text or "" for t in si.iter(_S + "t")) for si in _xml(z, "xl/sharedStrings.xml")]
        book = _xml(z, "xl/workbook.xml")
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            for r in _xml(z, "xl/_rels/workbook.xml.rels"):
                rels[r.get("Id")] = "xl/" + r.get("Target", "").lstrip("/").removeprefix("xl/")
        pages, labels = [], []
        for i, sheet in enumerate(book.iter(_S + "sheet"), 1):
            path = rels.get(sheet.get(_R + "id"), f"xl/worksheets/sheet{i}.xml")
            if path not in names:
                continue
            rows = []
            for row in _xml(z, path).iter(_S + "row"):
                cells = []
                for c in row.iter(_S + "c"):
                    v = c.find(_S + "v")
                    if c.get("t") == "s" and v is not None and v.text and v.text.isdigit() and int(v.text) < len(strings):
                        cells.append(strings[int(v.text)])
                    elif c.get("t") == "inlineStr":
                        cells.append("".join(t.text or "" for t in c.iter(_S + "t")))
                    elif v is not None and v.text is not None:
                        cells.append(_cell(v.text))
                cells = [x.strip() for x in cells if x and x.strip()]   # empty cells cost tokens
                if cells:
                    rows.append(" | ".join(cells))
            if rows:
                pages.append("\n".join(rows))
                labels.append(f"Sheet {sheet.get('name') or i}")
            if len(pages) >= max_pages:
                break
    if not pages:
        return None
    return Part(name, "xlsx", pages, labels=labels)


def _xls(data: bytes, name: str, max_pages: int) -> Part | None:
    """Old Excel (GePNIC's BoQ_*.xls) through xlrd when it is installed. It is not a
    project dependency: without it the file is skipped, and the log says why."""
    try:
        import xlrd
    except ImportError:
        log.warning("ai reader: %s skipped: reading .xls needs the xlrd package", name)
        return None
    book = xlrd.open_workbook(file_contents=data, on_demand=True)
    pages, labels = [], []
    for sheet in book.sheets()[:max_pages]:
        if sheet.name.strip().lower() == "macros":
            continue                      # GePNIC's BoQ macro sheet: code, not the bid
        rows = []
        for i in range(min(sheet.nrows, 2000)):
            cells = [c for c in (_cell(str(v)).strip() for v in sheet.row_values(i)) if c]
            if cells:
                rows.append(" | ".join(cells))
        if rows:
            pages.append("\n".join(rows))
            labels.append(f"Sheet {sheet.name}")
    return Part(name, "xls", pages, labels=labels) if pages else None


def _text(data: bytes, name: str, max_pages: int) -> Part | None:
    text = data.decode("utf-8", "replace").strip()
    return Part(name, "text", [text]) if text else None


_READERS = {"pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "xls": _xls, "text": _text}


def _one(data: bytes, name: str, max_pages: int, kind: str | None = None) -> Part | None:
    kind = kind or sniff(data)
    if kind not in _READERS:
        return None
    try:
        return _READERS[kind](data, name, max_pages)
    except Exception as exc:              # noqa: BLE001 -- a broken file is skipped, never fatal
        log.warning("ai reader: %s (%s) unreadable: %s", name, kind, exc.__class__.__name__)
        return None


def read(data: bytes, name: str, max_pages: int = MAX_PAGES) -> list[Part]:
    """The file's readable parts: one for a document, one per readable file in a zip."""
    kind = sniff(data or b"")
    if kind != "zip":
        part = _one(data or b"", name, max_pages, kind)
        return [part] if part else []
    parts, total = [], 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                if len(parts) >= ZIP_MAX_FILES:
                    break
                total += info.file_size
                if info.file_size > ZIP_MAX_BYTES or total > ZIP_MAX_BYTES:
                    log.warning("ai reader: %s too large unpacked, stopped", name)
                    break
                inner = z.read(info)
                if sniff(inner) == "zip":
                    continue                  # no zip inside a zip
                part = _one(inner, f"{name}/{info.filename}", max_pages)
                if part:
                    parts.append(part)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        log.warning("ai reader: %s bad zip: %s", name, exc.__class__.__name__)
        return []
    return parts
