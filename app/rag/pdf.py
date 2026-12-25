"""The bid document of a tender, page by page.

Downloading follows enrich's rules (app/enrich.py): only approved hosts
(compliance.assert_not_blocked), GeM's shared pace, Tenderleo's user agent, and a
size limit. pdfium is used under bidpdf's lock: two threads inside it at once crash
the process (the daily fetch of 21 Dec 2026).
"""
from __future__ import annotations

import logging

import httpx

from .. import gem_pace
from ..bidpdf import _pdfium
from ..compliance import assert_not_blocked, user_agent

log = logging.getLogger(__name__)

PDF_MAX = 8 * 1024 * 1024


def read_pages(data: bytes, max_pages: int) -> list[str]:
    """Text of each of the first pages; [] for a file pdfium cannot open."""
    import pypdfium2 as pdfium

    with _pdfium:
        try:
            doc = pdfium.PdfDocument(data)
        except Exception as exc:          # noqa: BLE001 -- pdfium raises its own kinds
            log.warning("rag: unreadable pdf: %s", exc)
            return []
        try:
            out = []
            for i in range(min(len(doc), max_pages)):
                try:
                    page = doc[i]
                    text = page.get_textpage()
                    out.append(text.get_text_range())
                    text.close()
                    page.close()
                except Exception as exc:  # noqa: BLE001 -- one bad page, not the file
                    log.warning("rag: page %d unreadable: %s", i + 1, exc)
                    out.append("")
            return out
        finally:
            doc.close()


def fetch(url: str, client: httpx.Client | None = None) -> bytes | None:
    """The PDF at `url`, or None when it is not allowed, missing or not a PDF."""
    if not url:
        return None
    try:
        assert_not_blocked(url)
    except Exception as exc:              # noqa: BLE001 -- compliance raises ValueError/RuntimeError
        log.warning("rag: not fetching %s: %s", url, exc)
        return None
    own = client is None
    if own:
        try:
            ua = user_agent()            # rule #5: no honest identity, no request
        except RuntimeError as exc:
            log.warning("rag: not fetching %s: %s", url, exc)
            return None
        client = httpx.Client(headers={"User-Agent": ua}, timeout=30, follow_redirects=True)
    gem = gem_pace.covers(url)
    try:
        if gem:
            gem_pace.wait()
        resp = client.get(url)
        if gem:
            gem_pace.answered()
    except httpx.HTTPError as exc:
        log.warning("rag: %s: %s", url, exc)
        if gem:
            gem_pace.dropped()
        return None
    except Exception as exc:              # noqa: BLE001 -- gem_pace.GeMRefusing: GeM said stop
        log.warning("rag: not fetching %s: %s", url, exc)
        return None
    finally:
        if own:
            client.close()
    if resp.status_code != 200 or len(resp.content) > PDF_MAX or not resp.content.startswith(b"%PDF"):
        log.warning("rag: %s not usable (HTTP %s, %d bytes)", url, resp.status_code, len(resp.content))
        return None
    return resp.content
