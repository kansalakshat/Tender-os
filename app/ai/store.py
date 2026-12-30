"""Where the AI keeps things: never the database (Neon's compute is scarce).

Blobs are plain bytes under a key: R2 when it is configured, else a local folder
(AI_DIR, default .ai-cache/) for development, else the temp folder when that one
cannot be written (Vercel's code folder is read-only). Tests use MemoryBlobs.

On top of them: a tender's index (one JSON file, key ai/index/v1/<id>.json, vectors
packed as base64 float32, about 4 KB a chunk at 768 numbers) and the answer cache
(app/ai/cache.py).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
import threading
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from .. import r2
from .chunk import Chunk

log = logging.getLogger("ai")

VERSION = 2              # 2: chunks carry a label (a spreadsheet's sheet)
PDF_STATUSES = ("ok", "none", "failed", "empty")


# ---- blobs ------------------------------------------------------------------------------

class R2Blobs:
    def get(self, key: str) -> bytes | None:
        try:
            return r2.get(key)
        except r2.R2Error:                       # missing, or R2 down: read as missing
            return None

    def put(self, key: str, data: bytes) -> None:
        r2.put(key, data, "application/json")

    def delete(self, key: str) -> None:
        r2.delete(key)


# Windows will not replace or read a file while another thread is replacing it
# ("Access is denied"), where Linux just does it. Writes to one file wait for each
# other inside this process, and a busy file is tried again for a moment.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_LOCK = threading.Lock()
_BUSY_TRIES = 20


def _lock(path: str) -> threading.Lock:
    with _LOCKS_LOCK:
        return _LOCKS.setdefault(path, threading.Lock())


def _patient(fn):
    for n in range(_BUSY_TRIES):
        try:
            return fn()
        except PermissionError:
            if n == _BUSY_TRIES - 1:
                raise
            time.sleep(0.005 * (n + 1))


@dataclass
class FileBlobs:
    root: Path

    def _path(self, key: str) -> Path:
        # Checked on the text of the path, not with resolve(): on Windows resolve()
        # of a file being replaced can come back in another form and fail the check.
        root = os.path.abspath(self.root)
        p = os.path.normpath(os.path.join(root, key))
        if p == root or os.path.commonpath([root, p]) != root:
            raise ValueError(f"bad key {key!r}")
        return Path(p)

    def get(self, key: str) -> bytes | None:
        p = self._path(key)
        with _lock(str(p)):
            return _patient(lambda: p.read_bytes() if p.is_file() else None)

    def put(self, key: str, data: bytes) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        # A temp file of its own per write: two requests saving the same key at once
        # (one fixed ".tmp" name) made one of them fail with FileNotFoundError.
        fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=p.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            with _lock(str(p)):
                _patient(lambda: os.replace(tmp, p))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def delete(self, key: str) -> None:
        p = self._path(key)
        with _lock(str(p)):
            _patient(lambda: p.unlink(missing_ok=True))

    def delete_prefix(self, prefix: str) -> int:
        """Every file under the folder `prefix` ("ai/answers/501/"); how many went."""
        folder = self._path(prefix.rstrip("/"))
        gone = 0
        for f in sorted(folder.rglob("*")) if folder.is_dir() else []:
            if f.is_file():
                with _lock(str(f)):
                    _patient(lambda: f.unlink(missing_ok=True))
                gone += 1
        return gone


@dataclass
class MemoryBlobs:
    data: dict = field(default_factory=dict)

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    def put(self, key: str, data: bytes) -> None:
        self.data[key] = data

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        doomed = [k for k in self.data if k.startswith(prefix)]
        for k in doomed:
            del self.data[k]
        return len(doomed)


def _writable(root: Path) -> bool:
    try:
        root.mkdir(parents=True, exist_ok=True)
        return os.access(root, os.W_OK)
    except OSError:
        return False


def default_blobs():
    if r2.configured():
        return R2Blobs()
    root = Path(os.getenv("AI_DIR", ".ai-cache"))
    if not _writable(root):
        root = Path(tempfile.gettempdir()) / "tenderleo-ai"
        root.mkdir(parents=True, exist_ok=True)
    return FileBlobs(root)


# ---- a tender's index -----------------------------------------------------------------------

@dataclass
class Index:
    tender_id: int
    source_hash: str
    fingerprint: str       # Settings.fingerprint it was built with
    model: str
    chunks: list[Chunk]
    vectors: list[list[float]]
    built_at: str = ""
    # ok: the bid PDF was read; none: no PDF to read; failed: the download failed
    # (tried again after AI_PDF_RETRY_HOURS); empty: a PDF with no text (scanned).
    pdf_status: str = "ok"
    # What happened to each document (app/ai/documents.gather's status): name, origin,
    # ok / skipped / failed and why. Names only: never a partner's address.
    files: list = field(default_factory=list)
    # How many retries in a row still left a document that failed and is worth trying
    # again (pipeline.due); 0 once everything was read.
    retries: int = 0

    def to_json(self) -> bytes:
        return json.dumps({
            "v": VERSION, "tender_id": self.tender_id, "source_hash": self.source_hash,
            "fingerprint": self.fingerprint, "model": self.model, "built_at": self.built_at,
            "pdf_status": self.pdf_status, "files": self.files, "retries": self.retries,
            "chunks": [{"id": c.id, "source": c.source, "page": c.page, "text": c.text, "label": c.label,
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
                chunks.append(Chunk(c["id"], c["source"], c["page"], c["text"], c.get("label", "")))
                a = array("f")
                a.frombytes(base64.b64decode(c["vec"]))
                vectors.append(list(a))
            status = d.get("pdf_status", "ok")
            return cls(d["tender_id"], d["source_hash"], d["fingerprint"], d["model"],
                       chunks, vectors, d.get("built_at", ""),
                       status if status in PDF_STATUSES else "ok",
                       d.get("files", []) if isinstance(d.get("files", []), list) else [],
                       d.get("retries", 0) if isinstance(d.get("retries", 0), int) else 0)
        except (ValueError, KeyError, TypeError):
            return None


def key(tender_id: int) -> str:
    return f"ai/index/v{VERSION}/{int(tender_id)}.json"


@dataclass
class IndexStore:
    blobs: object

    def load(self, tender_id: int) -> Index | None:
        raw = self.blobs.get(key(tender_id))
        return Index.from_json(raw) if raw else None

    def save(self, index: Index) -> None:
        self.blobs.put(key(index.tender_id), index.to_json())

    def delete(self, tender_id: int) -> None:
        self.blobs.delete(key(tender_id))


class R2Store(IndexStore):
    def __init__(self):
        super().__init__(R2Blobs())


class FileStore(IndexStore):
    def __init__(self, root: Path):
        super().__init__(FileBlobs(Path(root)))
        self.root = Path(root)


class MemoryStore:
    def __init__(self):
        self.data: dict = {}

    def load(self, tender_id: int) -> Index | None:
        raw = self.data.get(tender_id)
        return Index.from_json(raw) if raw else None

    def save(self, index: Index) -> None:
        self.data[index.tender_id] = index.to_json()

    def delete(self, tender_id: int) -> None:
        self.data.pop(tender_id, None)


def default_store():
    return IndexStore(default_blobs())
