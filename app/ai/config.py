"""RAG settings, all from the environment so they change without a code change.

The chunk size and overlap are the numbers to tune (Rudransh's call); the rest are
model names and limits. Read once per call through settings(), so tests can set
environment variables with monkeypatch.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.getenv(name, default))
    except ValueError:
        return default
    return max(lo, min(hi, v))


@dataclass(frozen=True)
class Settings:
    api_key: str            # GEMINI_API_KEY; empty = AI is off
    embed_model: str        # RAG_EMBED_MODEL
    embed_dim: int          # RAG_EMBED_DIM: 768 keeps a tender's index small
    chunk_words: int        # RAG_CHUNK_WORDS
    chunk_overlap: int      # RAG_CHUNK_OVERLAP: words repeated from the previous chunk
    top_k: int              # RAG_TOP_K: chunks sent to the model with each question
    max_pages: int          # RAG_MAX_PAGES: of the bid PDF
    fast_model: str         # GEMINI_FAST_MODEL: short, simple questions
    smart_model: str        # GEMINI_SMART_MODEL: eligibility, comparisons, long questions
    max_answer_tokens: int  # RAG_MAX_ANSWER_TOKENS: thinking AND answer together on Gemini 3
    thinking: str           # RAG_THINKING: MINIMAL, LOW, MEDIUM or HIGH
    timeout: int            # RAG_TIMEOUT: seconds to wait for one model before falling back
    retry_hours: int = 6    # AI_PDF_RETRY_HOURS: a bid PDF that failed to download is tried again after this

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    @property
    def fingerprint(self) -> str:
        """Changes when an index built with these settings would be different."""
        from .chunk import CHUNKER_VERSION

        return (f"{self.embed_model}:{self.embed_dim}:{self.chunk_words}:{self.chunk_overlap}"
                f":{self.max_pages}:c{CHUNKER_VERSION}")


# US dollars per 1M tokens (input, output), for the cost in the log. Only prices we
# were told; a model not listed logs cost_usd null. AI_PRICES='{"model": [in, out]}'
# adds or overrides one without a code change.
PRICES = {"gemini-3.1-flash-lite": (0.25, 1.50)}


def price(model: str) -> tuple[float, float] | None:
    import json
    table = dict(PRICES)
    try:
        extra = json.loads(os.getenv("AI_PRICES", "") or "{}")
        for name, pair in extra.items() if isinstance(extra, dict) else ():
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                table[str(name)] = (float(pair[0]), float(pair[1]))
    except (ValueError, TypeError):
        pass
    return table.get(model)


def cost_usd(model: str, tokens_in: int, tokens_out: int) -> float | None:
    """What one model call cost, or None when the model's price is not known."""
    p = price(model)
    return None if p is None else round(tokens_in / 1e6 * p[0] + tokens_out / 1e6 * p[1], 6)


def settings() -> Settings:
    words = _int("RAG_CHUNK_WORDS", 350, 50, 2000)
    return Settings(
        api_key=(os.getenv("GEMINI_API_KEY") or "").strip(),
        embed_model=os.getenv("RAG_EMBED_MODEL", "gemini-embedding-001").strip(),
        embed_dim=_int("RAG_EMBED_DIM", 768, 64, 3072),
        chunk_words=words,
        chunk_overlap=_int("RAG_CHUNK_OVERLAP", 60, 0, words // 2),
        top_k=_int("RAG_TOP_K", 5, 1, 20),
        max_pages=_int("RAG_MAX_PAGES", 40, 1, 400),
        fast_model=os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite").strip(),
        smart_model=os.getenv("GEMINI_SMART_MODEL", "gemini-3.8-flash").strip(),
        max_answer_tokens=_int("RAG_MAX_ANSWER_TOKENS", 4096, 256, 16384),
        thinking=(os.getenv("RAG_THINKING", "LOW").strip().upper()
                  if os.getenv("RAG_THINKING", "LOW").strip().upper() in
                  ("MINIMAL", "LOW", "MEDIUM", "HIGH") else "LOW"),
        timeout=_int("RAG_TIMEOUT", 20, 5, 120),
        retry_hours=_int("AI_PDF_RETRY_HOURS", 6, 1, 24 * 7),
    )
