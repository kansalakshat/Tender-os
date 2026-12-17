"""Tender lists on portals that are not GePNIC, each read off one public page.

Checked on 2026-12-18 (config/approved_sources.yaml): robots.txt allows the page, no
CAPTCHA or login stands in front of the list, and no terms page found forbids reading it.
Bids also published on GeM ("GEM/2026/B/...") are skipped: the GeM connector has them.
"""
from __future__ import annotations

import re
from datetime import date

from ..models import today_ist
from .listpage import ListPageConnector, iso, need

_TEXT = "e => (e?.textContent || '').replace(/\\s+/g, ' ').trim()"


def on_gem(ref: str) -> bool:
    return ref.upper().startswith("GEM/")


def split_division(text: str) -> tuple[str, str | None]:
    """'Supply of X in Division No:Nellore Municipal Corporation.' -> (title, office)."""
    m = re.match(r"(.*?)\s+in Division No\s*:\s*(.*?)\.?\s*$", text, re.S)
    return (m[1].strip(), m[2].strip() or None) if m else (text.strip(), None)


def next_date(month_day: str, today: date) -> str | None:
    """'January 7' -> the next such date on or after about a month ago; the page omits
    the year."""
    for year in (today.year, today.year + 1):
        d = iso(f"{month_day} {year}", "%B %d %Y")
        if d and (date.fromisoformat(d) - today).days > -45:
            return d
    return None


class ISROConnector(ListPageConnector):
    """ISRO's Public Tenders table: every open tender, all centres, 95 on 18 Dec 2026."""

    source_name = "ISRO eProcurement"
    base_url = "https://eproc.isro.gov.in"
    paths = ("/home.html",)
    buyer = "Indian Space Research Organisation"

    @classmethod
    def read(cls, page) -> list[dict]:
        page.goto(cls.base_url + cls.paths[0], wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector("#tenderListTable tbody tr td", timeout=45_000)
        cells = page.evaluate(f"""() => {{
          const t = jQuery('#tenderListTable').DataTable();
          t.page.len(-1).draw();                       // every row on the one page
          return [...document.querySelectorAll('#tenderListTable tbody tr')]
            .map(tr => [...tr.children].map({_TEXT}));
        }}""")
        return need([r for r in map(cls.parse, cells) if r], cls.source_name)

    @staticmethod
    def parse(cells: list[str]) -> dict | None:
        # Tender No, Centre, Description, Bid Closing, Bid Opening, Actions
        if len(cells) < 5 or not cells[0] or not cells[2]:
            return None
        return {"id": cells[0], "reference_no": cells[0], "department": cells[1],
                "title": cells[2], "closing": cells[3], "opening": cells[4],
                "deadline": iso(cells[3], "%d-%B-%Y %H:%M")}


class NTPCConnector(ListPageConnector):
    """NTPC's own tender portal, all live notices (the eprocurentpc GePNIC portal is
    separate and lists different ones)."""

    source_name = "NTPC Tender Portal"
    base_url = "https://ntpctender.ntpc.co.in"
    paths = ("/Index/Search",)
    buyer = "NTPC Limited"

    @classmethod
    def read(cls, page) -> list[dict]:
        page.goto(cls.base_url + cls.paths[0], wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector("#TenderLists tr[data-ref]", state="attached", timeout=45_000)
        # Every row is in the page; the ones past the first screen are only hidden.
        rows = page.evaluate("""() => [...document.querySelectorAll('#TenderLists tr[data-ref]')]
          .map(tr => ({ref: tr.dataset.ref, title: tr.dataset.title, source: tr.dataset.source,
                       close: tr.dataset.closeAt || tr.dataset.close || '',
                       href: tr.querySelector('a[href*="/NITDetails/"]')?.getAttribute('href') || ''}))""")
        return need([r for r in map(cls.parse, rows) if r], cls.source_name)

    @classmethod
    def parse(cls, r: dict) -> dict | None:
        nit = re.search(r"/NITDetails/NITs/(\d+)", r.get("href", ""))
        if not nit or not r.get("title") or on_gem(r.get("ref", "")):
            return None
        return {"id": nit[1], "reference_no": r["ref"], "title": " ".join(r["title"].split()),
                "department": r.get("source") or None, "closing": r["close"].replace("T", " "),
                "deadline": r["close"][:10] or None, "url": cls.base_url + nit[0]}


class RVNLConnector(ListPageConnector):
    """Rail Vikas Nigam's Active Tenders page."""

    source_name = "RVNL Tenders"
    base_url = "https://rvnl.org"
    paths = ("/active-tenders",)
    buyer = "Rail Vikas Nigam Limited"

    @classmethod
    def read(cls, page) -> list[dict]:
        page.goto(cls.base_url + cls.paths[0], wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector("table.dataTable tbody tr td", timeout=45_000)
        cells = page.evaluate(f"""() => {{
          jQuery('table.dataTable').DataTable().page.len(-1).draw();
          return [...document.querySelectorAll('table.dataTable tbody tr')]
            .map(tr => [...tr.children].map({_TEXT}));
        }}""")
        return need([r for r in map(cls.parse, cells) if r], cls.source_name)

    @staticmethod
    def parse(cells: list[str]) -> dict | None:
        # Tender ID, Tender No., Details, Opening of Sale, Closing of Sale, Updated, Download
        if len(cells) < 5 or not cells[0].isdigit() or not cells[2]:
            return None
        closing = re.search(r"\d{2}/\d{2}/\d{4}", cells[4])
        return {"id": cells[0], "reference_no": cells[1], "title": cells[2],
                "closing": closing[0] if closing else "",
                "deadline": iso(closing[0], "%d/%m/%Y") if closing else None}


class APConnector(ListPageConnector):
    """Andhra Pradesh eProcurement: the newest tenders on its sign-in page. The full
    search needs a CAPTCHA and is not read."""

    source_name = "AP eProcurement"
    base_url = "https://tender.apeprocurement.gov.in"
    paths = ("/login.html",)

    @classmethod
    def read(cls, page) -> list[dict]:
        page.goto(cls.base_url + cls.paths[0], wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector(".samer .coli-id", timeout=45_000)
        rows = page.evaluate(f"""() => [...document.querySelectorAll('.samer')].map(b => ({{
          id: ({_TEXT})(b.querySelector('.coli-id')), closing: ({_TEXT})(b.querySelector('.coli-date')),
          ref: ({_TEXT})(b.querySelector('.coli-tno')), text: ({_TEXT})(b.querySelector('.tDesc'))}}))""")
        return need([r for r in map(cls.parse, rows) if r], cls.source_name)

    @staticmethod
    def parse(r: dict) -> dict | None:
        if not r.get("id") or not r.get("text"):
            return None
        title, office = split_division(r["text"])
        return {"id": r["id"], "reference_no": r.get("ref", ""), "title": title,
                "organization": office, "closing": r.get("closing", ""),
                "deadline": iso(r.get("closing", ""), "%d/%m/%Y %I:%M %p", "%d/%m/%Y")}


class TelanganaConnector(ListPageConnector):
    """Telangana eProcurement: the newest tenders on its sign-in page. The full search
    needs a CAPTCHA and is not read."""

    source_name = "Telangana eProcurement"
    base_url = "https://tender.telangana.gov.in"
    paths = ("/login.html",)

    @classmethod
    def read(cls, page) -> list[dict]:
        page.goto(cls.base_url + cls.paths[0], wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector("#tab1default .update-nag a.tCurrent", state="attached",
                               timeout=45_000)
        rows = page.evaluate(f"""() => [...document.querySelectorAll('#tab1default .update-nag')]
          .map(b => ({{when: [...b.querySelectorAll('.update-split h4')].map({_TEXT}),
                      id: ({_TEXT})(b.querySelector('a.tCurrent')),
                      ref: ({_TEXT})(b.querySelector('a.tUpcomingNo')),
                      text: ({_TEXT})([...b.querySelectorAll('.update-text a')].pop())}}))""")
        return need([r for r in (cls.parse(x, today_ist()) for x in rows) if r], cls.source_name)

    @staticmethod
    def parse(r: dict, today: date) -> dict | None:
        if not r.get("id") or not r.get("text"):
            return None
        title, office = split_division(r["text"])
        month, day, time = (list(r.get("when") or []) + ["", "", ""])[:3]
        return {"id": r["id"], "reference_no": r.get("ref", ""), "title": title,
                "department": office, "closing": f"{day} {month} {time}".strip(),
                "deadline": next_date(f"{month} {day}", today)}


def _biggest_table(page, url: str) -> list[list]:
    """Cells of the page's biggest table, each as (text, first link)."""
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_selector("table tr td", timeout=45_000)
    return page.evaluate(f"""() => {{
      const t = [...document.querySelectorAll('table')].filter(t => !t.querySelector('table'))
        .sort((a, b) => b.rows.length - a.rows.length)[0];
      return [...t.rows].slice(1).map(r => [...r.cells].map(c =>
        [({_TEXT})(c), c.querySelector('a')?.getAttribute('href') || '']));
    }}""")


class CochinShipyardConnector(ListPageConnector):
    """Cochin Shipyard's tender list. Its website policy lets the material be
    reproduced free of charge without specific permission."""

    source_name = "Cochin Shipyard Tenders"
    base_url = "https://cochinshipyard.in"
    paths = ("/Tender",)
    buyer = "Cochin Shipyard Limited"

    @classmethod
    def read(cls, page) -> list[dict]:
        rows = _biggest_table(page, cls.base_url + cls.paths[0])
        return need([r for r in map(cls.parse, rows) if r], cls.source_name)

    @staticmethod
    def parse(cells: list) -> dict | None:
        # Enquiry No., Item Description, Last date for receipt, Tender opening date
        if len(cells) < 4 or not cells[1][0] or on_gem(cells[0][0]):
            return None
        return {"reference_no": cells[0][0], "title": cells[1][0], "closing": cells[2][0],
                "opening": cells[3][0],
                # "21-12-20263:30 pm": the page runs the time into the date.
                "deadline": iso(cells[2][0][:10], "%d-%m-%Y")}


class IREDAConnector(ListPageConnector):
    """IREDA's tender list, which keeps expired tenders too (run() skips those). Its
    copyright policy lets the material be reproduced without specific permission."""

    source_name = "IREDA Tenders"
    base_url = "https://www.ireda.in"
    paths = ("/IredaWebPortal/tenders",)
    buyer = "Indian Renewable Energy Development Agency Limited"

    @classmethod
    def read(cls, page) -> list[dict]:
        rows = _biggest_table(page, cls.base_url + cls.paths[0])
        return need([r for r in map(cls.parse, rows) if r], cls.source_name)

    @classmethod
    def parse(cls, cells: list) -> dict | None:
        # Sr., Tender Title, Tender Ref. No., Expiry Date, Tender Document, Corrigendum
        if len(cells) < 4 or not cells[1][0]:
            return None
        view = re.search(r"/tenders/view/(\w+)", cells[1][1] or "")
        closing = cells[3][0].replace("Hrs", "").strip()
        return {"id": view[1] if view else None, "reference_no": cells[2][0],
                "title": cells[1][0], "closing": cells[3][0],
                "deadline": iso(closing.split()[0] if closing else "", "%d/%m/%Y"),
                "url": cls.base_url + view[0].replace("/tenders/", "/IredaWebPortal/tenders/")
                if view else None}


OTHER_LISTS = (ISROConnector, NTPCConnector, RVNLConnector, APConnector, TelanganaConnector,
               CochinShipyardConnector, IREDAConnector)
