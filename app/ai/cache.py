"""The answer cache: the same question about the same tender is answered once.

The key is the prompt version (and models), the tender, the hash of what its index
was built from, and the question in lower case with spaces squeezed. A corrigendum
changes the hash, a prompt edit changes the version, so a stale answer is never
served and nothing needs to be deleted. Entries live in the blobs (R2 in
production), never the database. A broken or unreadable entry is a miss.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass

from .chunk import Chunk
from .prompt import PROMPT_VERSION

log = logging.getLogger("ai")


def normalize(question: str) -> str:
    return re.sub(r"\s+", " ", question or "").strip().lower()


def key_parts(tender_id: int, source_hash: str, question: str, version: str = PROMPT_VERSION) -> list:
    return [version, int(tender_id), source_hash, normalize(question)]


@dataclass
class AnswerCache:
    blobs: object

    def key(self, tender_id: int, source_hash: str, question: str, version: str = PROMPT_VERSION) -> str:
        raw = json.dumps(key_parts(tender_id, source_hash, question, version), ensure_ascii=False)
        return f"ai/answers/{int(tender_id)}/{hashlib.sha256(raw.encode()).hexdigest()[:40]}.json"

    def get(self, tender_id, source_hash, question, version=PROMPT_VERSION) -> dict | None:
        try:
            raw = self.blobs.get(self.key(tender_id, source_hash, question, version))
            if not raw:
                return None
            d = json.loads(raw)
            d["sources"] = [Chunk(s["id"], s["source"], s["page"], s["text"], s.get("label", ""))
                            for s in d["sources"]]
            if not isinstance(d["text"], str) or not all(isinstance(n, int) for n in d["cited"]):
                return None
            return d
        except Exception as exc:                 # noqa: BLE001 -- any bad entry is a miss
            log.warning("ai cache %s unreadable: %s", tender_id, exc.__class__.__name__)
            return None

    def put(self, tender_id, source_hash, question, answer, version=PROMPT_VERSION) -> None:
        data = {"text": answer.text, "model": answer.model, "cited": answer.cited,
                "fallback_from": answer.fallback_from, "prompt_version": answer.prompt_version,
                "sources": [{"id": c.id, "source": c.source, "page": c.page, "text": c.text, "label": c.label}
                            for c in answer.sources]}
        try:
            self.blobs.put(self.key(tender_id, source_hash, question, version),
                           json.dumps(data, ensure_ascii=False).encode())
        except Exception as exc:                 # noqa: BLE001 -- the answer still goes out
            log.warning("ai cache %s not saved: %s", tender_id, exc.__class__.__name__)
