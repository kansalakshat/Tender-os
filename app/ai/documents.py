"""All of a tender's documents, fetched when a user asks about the tender.

Where they come from (the "doors"), in this order:
  1. the GeM partner's files (raw_payload["files"], paths on PARTNER_FILES_URL): the
     bid document first (connectors.partner.bid_document_path), then every attachment;
  2. the tender's own document_url (GeM's showbidDocument, data.gov.in links);
  3. the attachments the bid points to: raw_payload["links"] (app/bidpdf.extract_links,
     stored by enrich), or, when there are none, the links inside the bid PDF just read.

Every request follows the project's rules: the host and the path must be in
config/approved_sources.yaml (path_problem: checked on the address as the server
reads it, before anything is asked), its robots.txt must allow the path (unreachable means
no), GeM's shared pace applies, Tenderleo's honest user agent is sent (no
CONTACT_EMAIL, no request), redirects are not followed, and a file stops at FILE_MAX.
GeM's general terms (the same PDF for every bid) are skipped.

Nothing is stored here: the caller reads, cleans (app/ai/privacy.py) and keeps only
text. The status list says what happened to each file, by name: the partner's
address is a secret and never appears in it.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .. import gem_pace
from ..bidpdf import extract_links
from ..compliance import assert_not_blocked, user_agent
from ..connectors.base import load_approved_sources
from ..connectors.partner import bid_document_path
from .chunk import DOCUMENT, Doc
from .reader import read

log = logging.getLogger("ai")

FILE_MAX = 8 * 1024 * 1024
MAX_FILES = 8
_robots: dict[str, RobotFileParser | bool] = {}       # host -> parser, True (no robots.txt) or False (unreachable)


@dataclass
class Candidate:
    url: str
    name: str
    origin: str                            # partner, document, link


@dataclass
class Gathered:
    docs: list[Doc] = field(default_factory=list)
    status: list[dict] = field(default_factory=list)


def approved_paths() -> dict[str, list[str]]:
    """host -> the path prefixes config/approved_sources.yaml approves for it. For a host
    named by a setting (env:PARTNER_FILES_URL) the paths sit under that address's own path."""
    out: dict[str, list[str]] = {}
    for host, entry in load_approved_sources().items():
        base = ""
        if str(entry.get("domain", "")).startswith("env:"):
            base = urlsplit(os.environ.get(entry["domain"][4:], "")).path.rstrip("/")
        out[host] = [base + str(p) for p in entry.get("paths") or []]
    return out


def _under(path: str, prefix: str) -> bool:
    """"/contract/slafds" covers itself and what is below it, not "/contract/slafdsX";
    a prefix ending in "/" ("/showbidDocument/") covers what starts with it."""
    if prefix in ("", "/"):
        return True
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def path_problem(url: str) -> str | None:
    """None when `url` is on an approved host AND under one of its approved paths, as
    the server would read it; else why not. Checked before robots.txt or any request
    (BUG-002, 30 Dec 2026: a path the host's entry does not list was fetched)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "not a valid address"
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http"):
        return f"scheme {parts.scheme or '(none)'} is not allowed"
    if parts.username or parts.password or "@" in parts.netloc:
        return "an address with credentials in it is not fetched"
    if port not in (None, 443 if parts.scheme == "https" else 80):
        return f"port {port} is not allowed"
    paths = approved_paths().get(host)
    if paths is None:
        return f"host {host} is not approved (config/approved_sources.yaml)"
    raw = parts.path or "/"
    path = unquote(raw)
    segments = path.split("/")[1:]
    if ("\\" in path or "//" in path or any(seg in (".", "..") for seg in segments)
            or re.search(r"%2f|%5c", raw, re.I)):
        return "the path is not plain (.., //, an encoded slash)"
    if not any(_under(path, p) for p in paths):
        return f"path {path[:60]} is not approved for {host} (config/approved_sources.yaml)"
    return None


def _filename(url: str) -> str:
    q = parse_qs(urlsplit(url).query).get("FileName")
    name = q[0] if q else unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return re.sub(r"[^\w.() -]+", "_", name)[:80] or "file"


def candidates(tender) -> list[Candidate]:
    raw = tender.raw_payload if isinstance(tender.raw_payload, dict) else {}
    out: list[Candidate] = []
    base = os.environ.get("PARTNER_FILES_URL", "").rstrip("/")
    files = raw.get("files") if isinstance(raw.get("files"), list) else []
    main = bid_document_path(raw) if files else None
    if base:
        for path in files:
            if not isinstance(path, str) or not path.startswith("/tenderdocuments/") or ".." in path or "@" in path:
                continue
            url = base + path
            out.append(Candidate(url, DOCUMENT if path == main else f"Attachment: {_filename(url)}", "partner"))
    url = tender.document_url
    if isinstance(url, str) and url.startswith(("https://", "http://")) and not any(c.name == DOCUMENT for c in out):
        out.append(Candidate(url, DOCUMENT, "document"))
    out.extend(_links(raw.get("links")))
    return out


def _links(links) -> list[Candidate]:
    out = []
    for link in links if isinstance(links, list) else []:
        url = link.get("url") if isinstance(link, dict) else None
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            label = str(link.get("label") or _filename(url))[:60]
            out.append(Candidate(url, f"Attachment: {label}", "link"))
    return out


def _why_not(url: str, ua: str, client: httpx.Client) -> str | None:
    """None when the url may be fetched, else the reason it may not."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        assert_not_blocked(url)
    except Exception as exc:                # noqa: BLE001 -- compliance raises its own kinds
        return f"blocked: {exc}"
    if "admin.gem.gov.in" == host and "/gtc/" in parts.path:
        return "GeM's general terms, the same for every bid"
    problem = path_problem(url)
    if problem:
        return problem
    rp = _robots.get(host)
    if rp is None:
        try:
            resp = client.get(f"{parts.scheme}://{parts.netloc}/robots.txt", headers={"User-Agent": ua})
        except httpx.HTTPError:
            resp = None
        if resp is not None and resp.status_code == 200:
            rp = RobotFileParser()
            rp.parse(resp.text.splitlines())
        elif resp is not None and resp.status_code in (404, 410):
            rp = True                       # no robots.txt: nothing is disallowed
        else:
            rp = False                      # unreachable or an error: fail closed
        _robots[host] = rp
    if rp is False:
        return "robots.txt could not be read, so the file is not fetched"
    if rp is not True and not rp.can_fetch(ua, url):
        return "robots.txt disallows this path"
    return None


# GeM hosts that share GeM's one pace: its buyer documents are GeM too, and a burst
# there must not add to what bidplus already allows us.
_GEM_HOSTS = {"fulfilment.gem.gov.in"}


def _paced(url: str) -> bool:
    return gem_pace.covers(url) or (urlsplit(url).hostname or "").lower() in _GEM_HOSTS


def _fetch(url: str, ua: str, client: httpx.Client) -> tuple[bytes | None, str]:
    gem = _paced(url)
    body = bytearray()
    try:
        if gem:
            gem_pace.wait()
        with client.stream("GET", url, headers={"User-Agent": ua}, follow_redirects=False) as resp:
            if gem:
                gem_pace.answered()
            if 300 <= resp.status_code < 400:
                return None, "the server answered with a redirect, which is not followed"
            if resp.status_code != 200:
                return None, f"HTTP {resp.status_code}"
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > FILE_MAX:
                    return None, f"too large (over {FILE_MAX // (1024 * 1024)} MB)"
    except httpx.HTTPError as exc:
        if gem:
            gem_pace.dropped()
        return None, f"not answered: {exc.__class__.__name__}"
    except Exception as exc:                # noqa: BLE001 -- gem_pace.GeMRefusing: GeM said stop
        return None, f"not fetched: {exc}"
    return bytes(body), ""


_TRANSIENT_HTTP = {408, 425, 429}


def transient(reason: str) -> bool:
    """Whether a failed download is worth trying again later (BUG-004): no answer, GeM
    asking us to slow down, a busy or broken server. A missing file, a refusal, a
    redirect, a file too large or a PDF that cannot be read will fail the same way."""
    reason = reason or ""
    if reason.startswith(("not answered:", "not fetched:")):
        return True
    m = re.fullmatch(r"HTTP (\d{3})", reason)
    return bool(m) and (int(m.group(1)) in _TRANSIENT_HTTP or int(m.group(1)) >= 500)


def gather(tender, *, client: httpx.Client | None = None, max_files: int = MAX_FILES) -> Gathered:
    got = Gathered()
    queue = candidates(tender)
    if not queue:
        return got
    try:
        ua = user_agent()
    except RuntimeError as exc:             # rule #5: no honest identity, no request
        got.status = [{"name": c.name, "origin": c.origin, "status": "failed", "reason": str(exc), "retry": False}
                      for c in queue]
        return got
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(30, connect=10))
    seen_urls, seen_hashes, fetched = set(), {}, 0
    follow_inner_links = not (isinstance(tender.raw_payload, dict) and tender.raw_payload.get("links"))
    try:
        i = 0
        while i < len(queue):
            c = queue[i]
            i += 1
            if c.url in seen_urls:
                continue
            seen_urls.add(c.url)
            entry = {"name": c.name, "origin": c.origin}
            got.status.append(entry)
            reason = _why_not(c.url, ua, client)
            if reason:
                entry.update(status="skipped", reason=reason)
                continue
            if fetched >= max_files:
                entry.update(status="skipped", reason=f"more than {max_files} files")
                continue
            fetched += 1
            data, reason = _fetch(c.url, ua, client)
            if data is None:
                entry.update(status="failed", reason=reason, retry=transient(reason))
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest in seen_hashes:
                entry.update(status="skipped", reason=f"the same file as {seen_hashes[digest]}")
                continue
            seen_hashes[digest] = c.name
            parts = read(data, _filename(c.url))
            if not parts:
                entry.update(status="skipped" if not data.startswith(b"%PDF") else "failed",
                             reason="not a document (a web page or an image)" if not data.startswith(b"%PDF")
                             else "the PDF could not be read")
                if entry["status"] == "failed":
                    entry["retry"] = False
                continue
            for p in parts:
                name = c.name if len(parts) == 1 and "/" not in p.name else f"{c.name}: {p.name.split('/', 1)[-1]}"
                got.docs.append(Doc(name, p.pages, p.labels))
            entry.update(status="ok", pages=sum(len(p.pages) for p in parts),
                         scanned=sum(len(p.scanned) for p in parts))
            if follow_inner_links and c.name == DOCUMENT and data.startswith(b"%PDF"):
                follow_inner_links = False
                try:
                    queue.extend(_links(extract_links(data)))
                except Exception as exc:    # noqa: BLE001 -- links are a bonus
                    log.warning("ai documents %s: links unreadable: %s", tender.id, exc.__class__.__name__)
    finally:
        if own:
            client.close()
    return got
