"""The rules' records (app/ai/gemfacts.py) for a folder of GeM bid PDFs, in the
scorer's field names, so step 4's rules can be checked against the answer key:

    python -m evals.rules_records <folder of bid PDFs> records.json         # rules only, free
    python -m evals.rules_records <folder of bid PDFs> records.json --ai    # the whole Tender Record
    python -m evals.scorer evals/answer_key.csv records.json

The PDFs stay outside the repository (they carry officers' names, rule #7). Without
--ai nothing here calls a model or the network: it is the free part of the Tender
Record. --ai needs a test GEMINI_API_KEY and costs a few cents for the 16 bids.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from app.ai import gemfacts
from app.ai.record import rule_facts
from app.ai.pdf import read_pages

# One mapping, in the app: the Tender Record uses it too.
to_scorer = rule_facts


def records(folder: Path, generator=None, cfg=None) -> dict:
    """{bid number: facts} for every bid PDF in `folder`. With a generator, the whole
    Tender Record (rules, then one AI call over the bid PDF); without, the rules alone."""
    from app.ai import record as rec
    from app.ai.chunk import DOCUMENT, Doc
    from app.ai.store import MemoryBlobs
    from app.models import Tender

    out = {}
    for i, pdf in enumerate(sorted(Path(folder).glob("*.pdf")), 1):
        pages = read_pages(pdf.read_bytes(), 400)
        facts = gemfacts.read_pages(pages)
        bid = facts.get("bid_no")
        if bid is None:
            continue
        if generator is None:
            out[bid.value] = to_scorer(facts)
            continue
        t = Tender(id=i, title="", external_ref=bid.value, source_url="", raw_payload={})
        r = rec.build(t, cfg=cfg, generator=generator, blobs=MemoryBlobs(), docs=[Doc(DOCUMENT, pages)])
        out[bid.value] = rec.scorer_view(r)
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ai = "--ai" in argv
    argv = [a for a in argv if a != "--ai"]
    if len(argv) != 2:
        print(__doc__)
        return 2
    generator, cfg = None, None
    if ai:
        from app.ai.config import settings
        from app.ai.gemini import GeminiGenerator
        cfg = settings()
        if not cfg.enabled:
            print("--ai needs GEMINI_API_KEY (a test key) set in this shell")
            return 2
        generator = GeminiGenerator(cfg.api_key, thinking=cfg.thinking, timeout=max(cfg.timeout, 90))
    recs = records(Path(argv[0]), generator, cfg)
    Path(argv[1]).write_text(json.dumps(recs, indent=1, ensure_ascii=False, default=str))
    print(f"{len(recs)} bids -> {argv[1]}" + (" (rules + AI)" if ai else " (rules only)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
