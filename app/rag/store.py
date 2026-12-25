"""Where a tender's index lives: one JSON file, never the database.

R2 when it is configured (key rag/v1/tenders/<id>.json), else a local folder
(RAG_DIR, default .rag/) for development; MemoryStore for tests. Vectors are packed
as base64 float32, about 4 KB a chunk at 768 numbers.
"""
from __future__ import annotations

import base64
import json
import os
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from .. import r2
from .chunk import Chunk

VERSION = 1


@dataclass
class Index:
    tender_id: int
    source_hash: str
    fingerprint: str       # Settings.fingerprint it was built with
    model: str
    chunks: list[Chunk]
    vectors: list[list[float]]
    built_at: str = ""

    def to_json(self) -> bytes:
        return json.dumps({
            "v": VERSION, "tender_id": self.tender_id, "source_hash": self.source_hash,
            "fingerprint": self.fingerprint, "model": self.model, "built_at": self.built_at,
            "chunks": [{"id": c.id, "source": c.source, "page": c.page, "text": c.text,
                        "vec": base64.b64encode(array("f", v).tobytes()).decode()}
                       for c, v in zip(self.chunks, self.vectors)],
        }, ensure_ascii=False).encode()

    @classmethod
    def from_json(cls, data: bytes) -> "Index | None":
        try:
            d = json.loads(data)
            if d.get("v") != VERSION:
                return None
            chunks, vectors = [], []
            for c in d["chunks"]:
                chunks.append(Chunk(c["id"], c["source"], c["page"], c["text"]))
                a = array("f")
                a.frombytes(base64.b64decode(c["vec"]))
                vectors.append(list(a))
            return cls(d["tender_id"], d["source_hash"], d["fingerprint"], d["model"],
                       chunks, vectors, d.get("built_at", ""))
        except (ValueError, KeyError, TypeError):
            return None


def key(tender_id: int) -> str:
    return f"rag/v{VERSION}/tenders/{int(tender_id)}.json"


class R2Store:
    def load(self, tender_id: int) -> Index | None:
        try:
            return Index.from_json(r2.get(key(tender_id)))
        except r2.R2Error:
            return None

    def save(self, index: Index) -> None:
        r2.put(key(index.tender_id), index.to_json(), "application/json")


@dataclass
class FileStore:
    root: Path

    def _path(self, tender_id: int) -> Path:
        return self.root / key(tender_id)

    def load(self, tender_id: int) -> Index | None:
        p = self._path(tender_id)
        return Index.from_json(p.read_bytes()) if p.exists() else None

    def save(self, index: Index) -> None:
        p = self._path(index.tender_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(index.to_json())
        tmp.replace(p)


@dataclass
class MemoryStore:
    data: dict = field(default_factory=dict)

    def load(self, tender_id: int) -> Index | None:
        raw = self.data.get(tender_id)
        return Index.from_json(raw) if raw else None

    def save(self, index: Index) -> None:
        self.data[index.tender_id] = index.to_json()


def default_store():
    return R2Store() if r2.configured() else FileStore(Path(os.getenv("RAG_DIR", ".rag")))
