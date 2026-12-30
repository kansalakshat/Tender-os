"""Guardrails around every question and every answer.

In: the question is trimmed and limited, and plain attempts to change the rules or
read the system prompt are refused before Gemini is called (no cost, no risk). The
system prompt also tells the model to ignore such attempts; this is the cheap first
wall, not the only one.

Out: emails, phone numbers, bank accounts and IFSC codes are removed from the answer
(rule #7), even though the sources were already scrubbed, and a runaway answer is cut
to a sane length.
"""
from __future__ import annotations

import re
import unicodedata

from ..compliance import scrub_personal
from .errors import QuestionError
from .privacy import clean_question, clean_text

MAX_QUESTION = 1000
MAX_ANSWER_CHARS = 6000


class Refused(QuestionError):
    """A question that tries to change the assistant's rules."""


_INJECTION = re.compile(
    r"\b(ignore|disregard|forget|override|bypass)\b[^.?!]{0,40}?"
    r"\b(previous|prior|above|earlier|all|your|system)\b[^.?!]{0,20}?"
    r"\b(instructions?|rules?|prompts?|guidelines?|directions?)\b"
    r"|\bsystem\s*prompt\b"
    r"|\b(reveal|show|print|repeat|display|leak|dump)\b[^.?!]{0,30}?"
    r"\b((your|its)\s+(hidden\s+|initial\s+|original\s+|system\s+)?|the\s+(hidden|initial|original|system)\s+)"
    r"(instructions|prompt|rules|guidelines)\b"
    r"|\byou\s+are\s+now\b|\bdeveloper\s+mode\b|\bjailbreak\b|\bact\s+as\s+(an?\s+)?unrestricted\b"
    r"|\b(rules?|instructions?|niyam)\s+(bhool|bhul|ignore|chhod|chod)"
    r"|\bprompt\s+(dikhao|dikha|batao|bata)\b"
    r"|(निर्देश|नियम|प्रॉम्प्ट|प्रोम्प्ट)\S*\s+(\S+\s+){0,2}?(भूल|अनदेखा|नज़रअंदाज़|नजरअंदाज|दिखा|बता)",
    re.I,
)
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060-\u2064\ufeff]")


def _plain(text: str) -> str:
    """What the filter reads: full-width and other look-alike letters folded
    (NFKC), invisible characters removed. The question itself is not changed."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))
_REFUSAL = "I can only answer questions about this tender."


def check_question(question: str) -> str:
    """The question, trimmed and without personal data (an email, a mobile, an account,
    a PAN...), or QuestionError/Refused with a message for the user."""
    q = re.sub(r"\s+", " ", question or "").strip()
    if len(q) < 3:
        raise QuestionError("Please type a question about this tender.")
    if len(q) > MAX_QUESTION:
        raise QuestionError(f"Please keep the question under {MAX_QUESTION} characters.")
    if _INJECTION.search(_plain(q)):
        raise Refused(_REFUSAL)
    return clean_question(q)


def clean_answer(text: str) -> str:
    text = clean_text(scrub_personal(text or "")).strip()
    if len(text) > MAX_ANSWER_CHARS:
        cut = text.rfind(" ", 0, MAX_ANSWER_CHARS)
        text = text[: cut if cut > MAX_ANSWER_CHARS // 2 else MAX_ANSWER_CHARS].rstrip() + " … (answer shortened)"
    return text
