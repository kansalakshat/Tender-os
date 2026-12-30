"""What the AI keeps about a tender, removed when the tender is deleted.

The index (cleaned text and vectors), the synopsis and the Tender Record are one
key each and are deleted. The cached answers sit under ai/answers/<id>/ with hashed names: a local
or memory store deletes the folder; R2 cannot list keys here, so there they run
out by AI_CACHE_DAYS (and an R2 lifecycle rule on ai/answers/ can do the same).
None of it is reachable once the tender row is gone: every AI route looks the
tender up first.

Best effort: a store that is down is logged, never raised, so a purge of the
database is not stopped by R2.
"""
from __future__ import annotations

import logging

from . import store as st

log = logging.getLogger("ai")


def forget_tenders(tender_ids, *, blobs=None) -> dict:
    """{"index": n, "synopsis": n, "record": n, "answers": n or None} removed for these
    tenders. answers is None where the store cannot delete by folder (R2)."""
    from .record import _key as record_key
    from .synopsis import _key as synopsis_key

    blobs = blobs if blobs is not None else st.default_blobs()
    done = {"index": 0, "synopsis": 0, "record": 0, "answers": 0 if hasattr(blobs, "delete_prefix") else None}
    for tid in tender_ids:
        tid = int(tid)
        for what, k in (("index", st.key(tid)), ("synopsis", synopsis_key(tid)), ("record", record_key(tid))):
            try:
                blobs.delete(k)
                done[what] += 1
            except Exception as exc:              # noqa: BLE001 -- log and go on
                log.warning("ai forget %s %s: %s", what, tid, exc.__class__.__name__)
        if done["answers"] is not None:
            try:
                done["answers"] += blobs.delete_prefix(f"ai/answers/{tid}/")
            except Exception as exc:              # noqa: BLE001
                log.warning("ai forget answers %s: %s", tid, exc.__class__.__name__)
    return done
