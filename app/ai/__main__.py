"""Try the RAG pipeline from a shell.

    python -m app.ai index 1234              # build tender 1234's index
    python -m app.ai ask 1234 "What is the EMD?"
    python -m app.ai ask 1234 "Who can bid?" --show-sources
    python -m app.ai ask 1234 "EMD?" --fake  # no key, no cost: fake embeddings and answer
    python -m app.ai pdf NIT.pdf "What is the EMD?"   # any PDF on disk, no database at all
    python -m app.ai eval evals/cases.jsonl     # the accuracy check (app/ai/evaluate.py)
    python -m app.ai synopsis NIT.pdf --out s.html   # a synopsis of any PDF, in Tenderleo's format

Reads the tender from DATABASE_URL (use sqlite:///dev.db locally, never production
for experiments: Neon's compute is limited). Uses GEMINI_API_KEY unless --fake.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from sqlalchemy.exc import SQLAlchemyError

from ..db import SessionLocal
from ..models import Tender
from .config import settings
from .pipeline import RagError, _clients, ask, index_tender


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.ai")
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("index", help="build a tender's index")
    pi.add_argument("tender_id", type=int)
    pa = sub.add_parser("ask", help="ask a question about a tender")
    pa.add_argument("tender_id", type=int)
    pa.add_argument("question")
    pa.add_argument("--show-sources", action="store_true")
    pp = sub.add_parser("pdf", help="ask about a PDF file on disk, without the database")
    pp.add_argument("file")
    pp.add_argument("question")
    pp.add_argument("--show-sources", action="store_true")
    pp.add_argument("--fake", action="store_true", help="offline: fake embeddings and answers")
    ps = sub.add_parser("synopsis", help="a synopsis of a PDF on disk, written as an HTML page")
    ps.add_argument("file")
    ps.add_argument("--out", default="synopsis.html")
    ps.add_argument("--portal", default="GeM")
    ps.add_argument("--fake", action="store_true", help="offline: a fake AI answer")
    pe = sub.add_parser("eval", help="the accuracy check over a cases file")
    pe.add_argument("cases")
    pe.add_argument("--fake", action="store_true", help="offline: fake embeddings and answers")
    pe.add_argument("--min", type=float, default=0.0, help="fail (exit 3) below this score, 0 to 1")
    for sp in (pi, pa):
        sp.add_argument("--fake", action="store_true", help="offline: fake embeddings and answers")
        sp.add_argument("--no-pdf", action="store_true", help="details only, skip the bid PDF")
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):      # a Windows console without UTF-8 must not crash
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)      # one line per request is noise
    if args.cmd == "pdf":
        return _pdf(args)
    if args.cmd == "eval":
        return _eval(args)
    if args.cmd == "synopsis":
        return _synopsis(args)

    db = SessionLocal()
    try:
        try:
            tender = db.get(Tender, args.tender_id)
        except SQLAlchemyError as exc:
            print(f"Could not read the database: {exc.__class__.__name__}. "
                  "Check DATABASE_URL (use sqlite:///dev.db locally).", file=sys.stderr)
            return 1
        if tender is None:
            print(f"No tender {args.tender_id}.", file=sys.stderr)
            return 1
        cfg = settings()
        try:
            embedder, generator = _clients(cfg, args.fake)
            if args.cmd == "index" or args.no_pdf:
                idx = index_tender(tender, embedder=embedder, cfg=cfg, fetch_pdf=not args.no_pdf)
                pages = len({c.page for c in idx.chunks if c.page})
                print(f"Tender {tender.id}: {len(idx.chunks)} chunks, {pages} PDF pages, model {idx.model}")
                if args.cmd == "index":
                    return 0
            ans = ask(tender, args.question, cfg=cfg, embedder=embedder, generator=generator)
        except RagError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(ans.text)
        if ans.references:
            print("\nSources: " + "; ".join(ans.references))
        print(f"\n[{ans.model} · prompt {ans.prompt_version} · {ans.tokens_in}+{ans.tokens_out} tokens"
              f" · {sum(ans.timings.values())} ms]")
        if args.show_sources:
            for n, c in enumerate(ans.sources, 1):
                print(f"\n[{n}] {c.cite}\n{c.text[:400]}")
        return 0
    finally:
        db.close()


def _pdf(args) -> int:
    """A tender made of nothing but the file: for trying the pipeline on a real NIT."""
    from pathlib import Path
    from .store import MemoryStore

    path = Path(args.file)
    if not path.is_file():
        print(f"No file {path}.", file=sys.stderr)
        return 1
    tender = Tender(id=0, title=path.stem, external_ref=path.stem, source_url="", raw_payload={})
    cfg = settings()
    try:
        embedder, generator = _clients(cfg, args.fake)
        store = MemoryStore()
        idx = index_tender(tender, embedder=embedder, store=store, cfg=cfg, pdf=path.read_bytes())
        print(f"{path.name}: {len(idx.chunks)} chunks from "
              f"{len({c.page for c in idx.chunks if c.page})} pages")
        ans = ask(tender, args.question, cfg=cfg, store=store, embedder=embedder, generator=generator)
    except RagError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(ans.text)
    if ans.references:
        print("\nSources: " + "; ".join(ans.references))
    print(f"\n[{ans.model} · prompt {ans.prompt_version} · {ans.tokens_in}+{ans.tokens_out} tokens"
          f" · {sum(ans.timings.values())} ms]")
    if args.show_sources:
        for n, c in enumerate(ans.sources, 1):
            print(f"\n[{n}] {c.cite}\n{c.text[:400]}")
    return 0


def _synopsis(args) -> int:
    """A synopsis of a PDF on disk: rules only without GEMINI_API_KEY, one AI call with it."""
    from pathlib import Path
    from . import synopsis
    from .gemini import FakeGenerator
    from .store import MemoryBlobs

    path = Path(args.file)
    if not path.is_file():
        print(f"No file {path}.", file=sys.stderr)
        return 1
    tender = Tender(id=0, title=path.stem, external_ref=path.stem, source_url="", raw_payload={})
    cfg = settings()
    if args.fake:
        os.environ.setdefault("GEMINI_API_KEY", "fake")
        cfg = settings()
    try:
        syn = synopsis.make(tender, source_name=args.portal, cfg=cfg, pdf=path.read_bytes(),
                            blobs=MemoryBlobs(), generator=FakeGenerator() if args.fake else None)
    except RagError as exc:
        print(exc, file=sys.stderr)
        return 2
    Path(args.out).write_text(synopsis.render(syn), encoding="utf-8")
    how = f"AI ({syn['model']})" if syn["ai"] else ("rules only" + ("" if cfg.enabled else ", no GEMINI_API_KEY")
                                                   + (f" because {syn['ai_error']}" if syn.get("ai_error") else ""))
    print(f"{path.name} -> {args.out}: {syn['ref']}, {how}, document {syn['documents']}")
    return 0


def _eval(args) -> int:
    from . import evaluate

    try:
        cases = evaluate.load(args.cases)
        embedder, generator = _clients(settings(), args.fake)
    except (ValueError, RagError) as exc:
        print(exc, file=sys.stderr)
        return 2
    report = evaluate.run(cases, embedder=embedder, generator=generator)
    print(report.summary())
    return 3 if report.score < args.min else 0


if __name__ == "__main__":
    raise SystemExit(main())
