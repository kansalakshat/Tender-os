"""Base for portals read off one public page in a browser: the GePNIC portals and the
company and state sites in otherlists.py.

A subclass says how to read its page (`read`); this class does the rest the same way for
all of them: open Chromium, hand the rows to BaseConnector.run(), and turn a row into a
TenderRecord. Every row is a dict of display text plus:

    id            the portal's own tender id, when the page shows one
    title, reference_no
    closing       closing date and time as the page prints it (kept for the tender page)
    deadline      the closing date as YYYY-MM-DD, or None
    organization, department   when the page names the buyer
    url           a lasting link to the tender, when there is one

portal_watch.py visits these pages often and passes what it saw through `prefetched`.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Iterator

from ..compliance import user_agent
from ..schemas import TenderRecord
from .base import BaseConnector


def need(rows: list[dict], where: str) -> list[dict]:
    """These lists are never empty while the portal works, so none means the page
    changed or did not load: an error, not "nothing today"."""
    if not rows:
        raise RuntimeError(f"{where}: no tenders on the page; has it changed?")
    return rows


def iso(text: str, *formats: str) -> str | None:
    """The date in `text` as YYYY-MM-DD, trying each format; None if none fits."""
    text = " ".join(text.split())
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


class ListPageConnector(BaseConnector):
    license = "public-published"
    requires_browser = True
    paths = ("/",)
    # The buyer, on a company's own portal. None where the page does not say.
    buyer: str | None = None
    # Rows portal_watch.py already read. Set, run() stores these and opens no page.
    prefetched: list[dict] | None = None

    @classmethod
    def read(cls, page) -> list[dict]:
        """The rows on the page, read in an open Playwright page."""
        raise NotImplementedError

    @staticmethod
    def row_key(raw: dict) -> str:
        """The portal's id if it shows one. Else both texts: one reference number often
        covers a dozen works. Never the dates, or an extension would be a new tender."""
        if raw.get("id"):
            return str(raw["id"])
        key = f"{raw['title']}|{raw.get('reference_no', '')}".lower()
        return "latest-" + hashlib.sha1(key.encode()).hexdigest()[:16]

    def fetch_batch(self, since: datetime | None) -> Iterator[dict]:
        """`since` is ignored: these pages print no publication date."""
        if self.prefetched is not None:
            yield from self.prefetched
            return
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_context(user_agent=user_agent()).new_page()
                rows = self.read(page)
            finally:
                browser.close()
        yield from rows

    def normalize(self, raw: dict) -> TenderRecord:
        return TenderRecord(
            external_ref=self.row_key(raw),
            title=raw["title"],
            organization=raw.get("organization") or self.buyer,
            department=raw.get("department") or self.buyer,
            deadline=date.fromisoformat(raw["deadline"]) if raw.get("deadline") else None,
            source_url=raw.get("url") or self.base_url + self.paths[0],
            raw_payload=raw,
        )
