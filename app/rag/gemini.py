"""Gemini over REST (httpx is already a dependency; no SDK).

Embeddings: models/{model}:batchEmbedContents, up to 100 texts a call, with the task
type that matches (RETRIEVAL_DOCUMENT for chunks, RETRIEVAL_QUERY for questions).
Answers: models/{model}:generateContent with the system prompt as systemInstruction.
The key goes in the x-goog-api-key header, never in a URL, so it cannot end up in a log.

FakeEmbedder and FakeGenerator stand in for tests and for trying the pipeline
offline (`python -m app.rag ask ... --fake`). FakeEmbedder is a real, if crude,
embedding: hashed word counts, so texts that share words are close.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field

import httpx

BASE = "https://generativelanguage.googleapis.com/v1beta/models"
BATCH = 100


class GeminiError(Exception):
    pass


def normalise(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _post(client: httpx.Client, url: str, key: str, body: dict) -> dict:
    try:
        resp = client.post(url, json=body, headers={"x-goog-api-key": key})
    except httpx.HTTPError as exc:
        raise GeminiError(f"Gemini did not answer: {exc.__class__.__name__}") from None
    if resp.status_code != 200:
        try:
            msg = resp.json().get("error", {}).get("message", "")
        except ValueError:
            msg = ""
        raise GeminiError(f"Gemini HTTP {resp.status_code}: {msg[:200]}")
    try:
        return resp.json()
    except ValueError:
        raise GeminiError("Gemini sent something that is not JSON") from None


@dataclass
class GeminiEmbedder:
    key: str
    model: str
    dim: int
    client: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=60))
    calls: int = 0

    def embed(self, texts: list[str], task: str) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            body = {"requests": [{
                "model": f"models/{self.model}",
                "content": {"parts": [{"text": t}]},
                "taskType": task,
                "outputDimensionality": self.dim,
            } for t in texts[i:i + BATCH]]}
            data = _post(self.client, f"{BASE}/{self.model}:batchEmbedContents", self.key, body)
            self.calls += 1
            got = [e.get("values") for e in data.get("embeddings", [])]
            if len(got) != len(texts[i:i + BATCH]) or not all(got):
                raise GeminiError("Gemini returned the wrong number of embeddings")
            out.extend(normalise([float(x) for x in v]) for v in got)
        return out


@dataclass
class Generated:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class GeminiGenerator:
    key: str
    client: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=90))

    def generate(self, model: str, system: str, prompt: str, max_tokens: int) -> Generated:
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens}}
        data = _post(self.client, f"{BASE}/{model}:generateContent", self.key, body)
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if not text:
            reason = cands[0].get("finishReason") if cands else data.get("promptFeedback")
            raise GeminiError(f"Gemini gave no answer ({reason})")
        use = data.get("usageMetadata") or {}
        return Generated(text, model, int(use.get("promptTokenCount") or 0),
                         int(use.get("candidatesTokenCount") or 0))


_WORD = re.compile(r"[a-z0-9]+")


@dataclass
class FakeEmbedder:
    dim: int = 256
    model: str = "fake-hash"
    calls: int = 0

    def embed(self, texts: list[str], task: str) -> list[list[float]]:
        self.calls += 1
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for w in _WORD.findall(t.lower()):
                h = int.from_bytes(hashlib.blake2b(w.encode(), digest_size=4).digest(), "big")
                v[h % self.dim] += 1.0
            out.append(normalise(v))
        return out


@dataclass
class FakeGenerator:
    """Answers with the cited sources it was given, so a test can see what it got."""
    prompts: list = field(default_factory=list)

    def generate(self, model: str, system: str, prompt: str, max_tokens: int) -> Generated:
        self.prompts.append((model, system, prompt))
        cites = re.findall(r"^\[(\d+)\] \(([^)]*)\)", prompt, re.M)
        text = "Fake answer from: " + ", ".join(c for _n, c in cites) if cites else "Fake answer."
        return Generated(text, model, len(prompt) // 4, len(text) // 4)
