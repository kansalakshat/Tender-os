"""Gemini over REST (httpx is already a dependency; no SDK).

Embeddings: models/{model}:batchEmbedContents, up to 100 texts a call, with the task
type that matches (RETRIEVAL_DOCUMENT for chunks, RETRIEVAL_QUERY for questions).
Answers: models/{model}:generateContent with the system prompt as systemInstruction.
The key goes in the x-goog-api-key header, never in a URL, so it cannot end up in a log.

FakeEmbedder and FakeGenerator stand in for tests and for trying the pipeline
offline (`python -m app.ai ask ... --fake`). FakeEmbedder is a real, if crude,
embedding: hashed word counts, so texts that share words are close.
"""
from __future__ import annotations

import hashlib
import json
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
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code != 200:
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message", "") if isinstance(err, dict) else ""
        raise GeminiError(f"Gemini HTTP {resp.status_code}: {str(msg)[:200]}")
    if not isinstance(data, dict):
        raise GeminiError("Gemini sent something that is not JSON")
    return data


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
            try:
                got = [e.get("values") for e in data.get("embeddings") or []]
                if len(got) != len(texts[i:i + BATCH]) or not all(got):
                    raise GeminiError("Gemini returned the wrong number of embeddings")
                out.extend(normalise([float(x) for x in v]) for v in got)
            except (AttributeError, TypeError, ValueError):
                raise GeminiError("Gemini returned embeddings in a shape we do not know") from None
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
    client: httpx.Client | None = None

    thinking: str = "LOW"
    timeout: float = 20.0       # per model: a busy one must not hold the user for long

    def __post_init__(self):
        if self.client is None:
            self.client = httpx.Client(timeout=httpx.Timeout(self.timeout, connect=10.0))

    def generate(self, model: str, system: str, prompt: str, max_tokens: int,
                 json_schema: dict | None = None) -> Generated:
        """Text, or with `json_schema` a JSON object that follows it (Gemini's
        structured output). A model that refuses the schema (HTTP 400 naming it) is
        asked once more for plain JSON; the caller checks the shape either way."""
        # On Gemini 3 maxOutputTokens caps thinking and answer together, and the
        # default thinking level can use all of it: thinking is kept LOW.
        config = {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingLevel": self.thinking}}
        if json_schema is not None:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = json_schema
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": config}
        url = f"{BASE}/{model}:generateContent"
        try:
            data = _post(self.client, url, self.key, body)
        except GeminiError as exc:
            if json_schema is None or "HTTP 400" not in str(exc) or "schema" not in str(exc).lower():
                raise
            config.pop("responseJsonSchema")
            data = _post(self.client, url, self.key, body)
        try:
            cands = data.get("candidates") or []
            first = cands[0] if cands else {}
            parts = (first.get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts
                           if isinstance(p, dict) and not p.get("thought")).strip()
            reason = first.get("finishReason") if cands else data.get("promptFeedback")
            use = data.get("usageMetadata") or {}
            tokens = (int(use.get("promptTokenCount") or 0),
                      int(use.get("candidatesTokenCount") or 0) + int(use.get("thoughtsTokenCount") or 0))
        except (AttributeError, TypeError, ValueError, IndexError):
            raise GeminiError("Gemini answered in a shape we do not know") from None
        if not text:
            raise GeminiError(f"Gemini gave no answer ({reason})")
        if reason == "MAX_TOKENS":
            if json_schema is not None:
                raise GeminiError("Gemini's JSON was cut short (MAX_TOKENS)")
            text += "\n\n(The answer was cut short. Please ask a narrower question.)"
        return Generated(text, model, *tokens)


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

    def generate(self, model: str, system: str, prompt: str, max_tokens: int,
                 json_schema: dict | None = None) -> Generated:
        self.prompts.append((model, system, prompt))
        if json_schema is not None:          # the synopsis: one row and one bullet, citing [1]
            text = json.dumps({"work_name": "Fake work [1]", "scope": ["Fake scope point [1]"]})
            return Generated(text, model, len(prompt) // 4, len(text) // 4)
        cites = re.findall(r"^\[(\d+)\] \(([^)]*)\)", prompt, re.M)
        text = ("Fake answer from: " + ", ".join(f"{c} [{n}]" for n, c in cites)
                if cites else "Fake answer.")
        return Generated(text, model, len(prompt) // 4, len(text) // 4)
