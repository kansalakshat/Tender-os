"""The AI's HTTP API. For now one endpoint, the tender chatbot:

    POST /ai/tenders/{tender_id}/ask    {"question": "What is the EMD?"}
    200 {"answer", "sources": [{"n", "label", "page"}], "model", "cached",
         "documents", "prompt_version", "request_id"}

Every answer and refusal has an X-Request-ID header, the same id as its log line.

and the synopsis (app/ai/synopsis.py), made once per tender and kept:

    POST /ai/tenders/{tender_id}/synopsis     -> 200 the synopsis as JSON (made if need be)
    GET  /tenders/{tender_id}/synopsis        -> the printable page, once it has been made

Without GEMINI_API_KEY the synopsis is the rules' version (free), not a 503.

All of it is off until AI_FEATURES=on (404, as if not there). Then checks run
cheapest first, so a refused request costs nothing: signed in (401),
email verified (403), AI switched on (503), the per-minute limit (429), the tender
exists and may be shown (404), the question is fine (400). Only then the pipeline,
whose `on_spend` counts the daily limits (the person's and the whole site's) just
before the first paid call; a cached answer counts against neither.

Every failure is JSON {"detail": message} with a plain message; an unexpected error
is logged and answered 503, never a trace. Only public tender data goes to Gemini:
no company profile yet (that waits for Akshat's OK, since Gemini's paid tier keeps
requests).

The limits are environment variables: AI_PER_MINUTE (6), AI_DAILY_LIMIT (30 a person)
and AI_GLOBAL_DAILY (3000 for the site, the spending cap). Each check is one small
write to rate_limits, the table every other limit uses.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from fastapi.routing import APIRoute
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import security
from ..auth import current_user
from ..db import get_db
from ..models import Source, Tender
from . import synopsis as synopsis_mod
from .access import denied
from .cache import AnswerCache
from .config import settings
from .errors import LimitReached, RagError
from .gemini import GeminiEmbedder, GeminiGenerator
from .guard import check_question
from .pipeline import ask
from .store import default_blobs, default_store

log = logging.getLogger("ai")
_OFF = "Not found."
_OFF_PAGE = "<!DOCTYPE html><title>Not found</title><p>Not found.</p>"


def switched_on() -> bool:
    """AI_FEATURES=on turns these routes on. Off (the default) they answer 404 as if
    they were not there, before any sign-in check, database write or download: so
    merging this code changes nothing for users until the setting is switched on.
    GEMINI_API_KEY is a second, separate switch for the paid model."""
    return os.getenv("AI_FEATURES", "").strip().lower() in ("1", "on", "true", "yes")


class _SwitchFirst(APIRoute):
    """Every AI route answers 404 while AI_FEATURES is off, before FastAPI reads the
    body or checks the URL (a 422 would show the route is there; BUG-005), signs
    anyone in, opens the database or downloads anything."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        html = self.response_class is HTMLResponse

        async def switched(request: Request):
            if not switched_on():
                return HTMLResponse(_OFF_PAGE, status_code=404) if html else JSONResponse({"detail": _OFF}, 404)
            return await handler(request)
        return switched


router = APIRouter(route_class=_SwitchFirst)

MINUTE, DAY = 60, 24 * 3600
# A database integer: a bigger number in the URL is a 422, not a driver error (500).
TenderId = Annotated[int, Path(ge=1, le=2**31 - 1)]


class AskIn(BaseModel):
    question: str = Field(max_length=4000)


def _limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        return default


# Seams the tests replace: the Gemini clients, where indexes and answers are kept.
# One pair of clients per process and settings: each holds an httpx connection pool,
# and a new pair per request left two pools open after every question (a leak, and
# a fresh TLS handshake to Gemini every time). httpx.Client is safe across threads.
_CLIENTS: dict = {}
_CLIENTS_LOCK = threading.Lock()


def clients(cfg):
    key = (cfg.api_key, cfg.embed_model, cfg.embed_dim, cfg.thinking, cfg.timeout)
    with _CLIENTS_LOCK:
        pair = _CLIENTS.get(key)
        if pair is None:
            for old in _CLIENTS.values():          # settings changed (a new key): close the old pools
                for c in old:
                    c.client.close()
            _CLIENTS.clear()
            pair = _CLIENTS[key] = (GeminiEmbedder(cfg.api_key, cfg.embed_model, cfg.embed_dim),
                                    GeminiGenerator(cfg.api_key, thinking=cfg.thinking, timeout=cfg.timeout))
        return pair


def index_store():
    return default_store()


def answer_cache():
    return AnswerCache(default_blobs())


def synopsis_blobs():
    return default_blobs()


def _fail(status: int, detail: str, **headers) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers or None)


_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


def request_id(request: Request) -> str:
    """The caller's X-Request-ID when it is a plain token (Vercel and proxies send one),
    else a new one. Anything else (newlines, a long string) is not copied into logs."""
    got = (request.headers.get("x-request-id") or "").strip()
    return got if _REQUEST_ID.fullmatch(got) else uuid.uuid4().hex[:16]


@router.post("/ai/tenders/{tender_id}/ask")
def ask_tender(tender_id: TenderId, body: AskIn, request: Request, db: Session = Depends(get_db),
               user=Depends(current_user)):
    """Every answer and every refusal carries X-Request-ID, the id in its log line."""
    if not switched_on():
        return _fail(404, _OFF)
    rid = request_id(request)
    resp = _ask(tender_id, body, rid, db, user)
    if not isinstance(resp, JSONResponse):
        resp = JSONResponse(resp)
    resp.headers["X-Request-ID"] = rid
    return resp


def _ask(tender_id, body, rid, db, user):
    if user is None:
        return _fail(401, "Please sign in to ask the AI about a tender.")
    if not user.email_verified:
        return _fail(403, "Please verify your email first.")
    cfg = settings()
    if not cfg.enabled:
        return _fail(503, "The AI assistant is not switched on yet.")
    if not security.hit(db, f"ai:min:{user.id}", _limit("AI_PER_MINUTE", 6), MINUTE):
        return _fail(429, "Too many questions. Please wait a minute.", **{"Retry-After": "60"})
    tender = db.get(Tender, tender_id)
    if denied(db, tender):
        return _fail(404, "Tender not found.")
    try:
        question = check_question(body.question)
    except RagError as exc:
        return _fail(exc.status, str(exc))
    db.expunge(tender)          # the answer may take seconds; keep it off the session

    def on_spend():
        if not security.hit(db, f"ai:day:{user.id}", _limit("AI_DAILY_LIMIT", 30), DAY):
            raise LimitReached("You have used today's AI questions. Please try again tomorrow.")
        if not security.hit(db, "ai:day:all", _limit("AI_GLOBAL_DAILY", 3000), DAY):
            raise LimitReached("The AI assistant has answered all it can today. "
                               "Please try again tomorrow.")
        db.close()              # give the connection back while Gemini thinks

    try:
        embedder, generator = clients(cfg)
        answer = ask(tender, question, cfg=cfg, store=index_store(), cache=answer_cache(),
                     embedder=embedder, generator=generator, on_spend=on_spend, request_id=rid)
    except RagError as exc:
        return _fail(exc.status, str(exc))
    except Exception:            # noqa: BLE001 -- a bug must not show a trace or a 500 page
        log.exception("ai ask %s failed (request %s)", tender_id, rid)
        return _fail(503, "The AI assistant is busy. Please try again in a minute.")
    return {
        "answer": answer.text,
        "sources": [{"n": n, "label": answer.sources[n - 1].cite, "page": answer.sources[n - 1].page}
                    for n in answer.cited],
        "model": answer.model,
        "cached": answer.cached,
        "documents": answer.pdf_status,
        "prompt_version": answer.prompt_version,
        "request_id": rid,
    }


# ---- the synopsis -------------------------------------------------------------------------------

def _who(user):
    if user is None:
        return _fail(401, "Please sign in to see the AI synopsis.")
    if not user.email_verified:
        return _fail(403, "Please verify your email first.")
    return None


@router.post("/ai/tenders/{tender_id}/synopsis")
def make_synopsis(tender_id: TenderId, view: str | None = None, db: Session = Depends(get_db),
                  user=Depends(current_user)):
    """The synopsis as JSON; with ?view=part, as the HTML the tender page's AI Analysis
    tab shows, and X-Synopsis-Kept: 1 when it was kept (so its printable page,
    GET /tenders/<id>/synopsis, opens). Errors are JSON either way."""
    if not switched_on():
        return _fail(404, _OFF)
    refused = _who(user)
    if refused:
        return refused
    cfg = settings()
    if not security.hit(db, f"ai:min:{user.id}", _limit("AI_PER_MINUTE", 6), MINUTE):
        return _fail(429, "Too many requests. Please wait a minute.", **{"Retry-After": "60"})
    tender = db.get(Tender, tender_id)
    if denied(db, tender):
        return _fail(404, "Tender not found.")
    source = db.get(Source, tender.source_id) if tender.source_id is not None else None
    db.expunge(tender)

    def on_spend():
        if not security.hit(db, f"ai:syn:{user.id}", _limit("AI_SYNOPSIS_DAILY", 20), DAY):
            raise LimitReached("You have used today's AI synopses. Please try again tomorrow.")
        if not security.hit(db, "ai:day:all", _limit("AI_GLOBAL_DAILY", 3000), DAY):
            raise LimitReached("The AI assistant has done all it can today. Please try again tomorrow.")
        db.close()

    try:
        generator = clients(cfg)[1] if cfg.enabled else None
        blobs = synopsis_blobs()
        syn = synopsis_mod.make(tender, source_name=source.name if source else "Tenderleo", cfg=cfg,
                                generator=generator, blobs=blobs, on_spend=on_spend)
        if view != "part":
            return syn
        kept = synopsis_mod.cached(tender, blobs=blobs, cfg=cfg) is not None
        return HTMLResponse(synopsis_mod.render_part(syn), headers={"X-Synopsis-Kept": "1" if kept else "0"})
    except RagError as exc:
        return _fail(exc.status, str(exc))
    except Exception:            # noqa: BLE001 -- a bug must not show a trace or a 500 page
        log.exception("ai synopsis %s failed", tender_id)
        return _fail(503, "The synopsis could not be made right now. Please try again in a minute.")


@router.get("/tenders/{tender_id}/synopsis", response_class=HTMLResponse)
def synopsis_page(tender_id: TenderId, db: Session = Depends(get_db), user=Depends(current_user)):
    """The printable synopsis. Only shows one already made: a GET never spends."""
    if not switched_on():
        return HTMLResponse("<!DOCTYPE html><title>Not found</title><p>Not found.</p>", status_code=404)
    refused = _who(user)
    if refused:
        return HTMLResponse(refused.body.decode(), status_code=refused.status_code)
    tender = db.get(Tender, tender_id)
    syn = None if denied(db, tender) else synopsis_mod.cached(tender, blobs=synopsis_blobs())
    if syn is None:
        return HTMLResponse("<!DOCTYPE html><title>Synopsis</title><p>The synopsis of this tender has "
                            "not been made yet.</p>", status_code=404)
    from ..web import asset
    return HTMLResponse(synopsis_mod.render(syn, stylesheet=asset("css/synopsis.css"),
                                            script=asset("js/synprint.js")))


# ---- the tender page --------------------------------------------------------------------------------

def _tell_the_pages() -> None:
    """templates/tender.html draws its AI buttons (AI Synopsis, Ask AI) only when
    ai_on() is true, so with AI_FEATURES off the page is exactly as before. Read on
    every render, so switching the setting needs no restart."""
    from .. import web
    web._env.globals.setdefault("ai_on", switched_on)


_tell_the_pages()
