"""The accuracy check: real tender PDFs, questions, and the answers they must give.

A cases file is JSON lines (# comments and blank lines are skipped):

    {"pdf": "GeM-Bidding-10047305.pdf", "question": "What is the EMD?",
     "expect": ["30,525"], "pages": [3]}

`expect` are strings the answer must contain (case and commas ignored, so 30,525 and
30525 match); `pages` (optional) are the PDF pages at least one citation must point
to. PDFs are found next to the cases file. Run it after every prompt, chunking or
model change, and before switching provider:

    python -m app.ai eval evals/cases.jsonl
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..models import Tender
from .config import Settings, settings as current_settings
from .errors import RagError
from .pipeline import ask, index_tender
from .store import MemoryStore


@dataclass
class Case:
    pdf: Path
    question: str
    expect: list[str]
    pages: list[int] = field(default_factory=list)


@dataclass
class Result:
    case: Case
    text: str
    missing: list[str]
    page_ok: bool
    model: str = ""
    error: str = ""

    @property
    def passed(self) -> bool:
        return not self.error and not self.missing and self.page_ok


@dataclass
class Report:
    results: list[Result]

    @property
    def score(self) -> float:
        return sum(r.passed for r in self.results) / len(self.results) if self.results else 0.0

    def summary(self) -> str:
        lines = []
        for r in self.results:
            mark = "PASS" if r.passed else "FAIL"
            why = r.error or (f"missing {r.missing}" if r.missing else "") or \
                ("" if r.page_ok else f"no citation on page {r.case.pages}")
            lines.append(f"{mark}  {r.case.pdf.name}: {r.case.question}" + (f"  ({why})" if why else ""))
        n = sum(r.passed for r in self.results)
        lines.append(f"{n}/{len(self.results)} passed ({self.score:.0%})")
        return "\n".join(lines)


def load(path) -> list[Case]:
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"no such file {path}")
    cases = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            d = json.loads(line)
            expect = d["expect"]
            if isinstance(expect, str):
                expect = [expect]
            cases.append(Case(path.parent / d["pdf"], str(d["question"]), [str(e) for e in expect],
                              [int(p) for p in d.get("pages", [])]))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"line {n}: {exc.__class__.__name__} {exc}") from None
    return cases


def _norm(s: str) -> str:
    return " ".join(s.lower().replace(",", "").split())


def run(cases: list[Case], *, embedder, generator, cfg: Settings | None = None) -> Report:
    cfg = cfg or current_settings()
    store, ids, results = MemoryStore(), {}, []
    for case in cases:
        try:
            if case.pdf not in ids:
                ids[case.pdf] = len(ids) + 1
                t = Tender(id=ids[case.pdf], title=case.pdf.stem, external_ref=case.pdf.stem,
                           source_url="", raw_payload={})
                index_tender(t, embedder=embedder, store=store, cfg=cfg, pdf=case.pdf.read_bytes())
            t = Tender(id=ids[case.pdf], title=case.pdf.stem, external_ref=case.pdf.stem,
                       source_url="", raw_payload={})
            a = ask(t, case.question, store=store, cfg=cfg, embedder=embedder, generator=generator)
        except (RagError, OSError) as exc:
            results.append(Result(case, "", list(case.expect), False, error=str(exc) or exc.__class__.__name__))
            continue
        text = _norm(a.text)
        missing = [e for e in case.expect if _norm(e) not in text]
        cited_pages = {a.sources[n - 1].page for n in a.cited}
        page_ok = not case.pages or bool(cited_pages & set(case.pages))
        results.append(Result(case, a.text, missing, page_ok, a.model))
    return Report(results)
