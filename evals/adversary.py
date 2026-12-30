"""A lying model against the Tender Record's checks, over real bid PDFs.

Every fact the model gives is false, made four ways: an invented value with a real
line as its quote; a real number from a real line; a real Yes/No from a real line;
one real word of a real line. It also claims other values for facts the rules found,
and a precedence clause that is not one. The record must keep none of it: on the
answer key, 0 wrong, 0 invented and 0 on a wrong page, whatever the seed.

    python -m evals.adversary <folder of the bid PDFs> [runs per way, default 10]

No network and no key: the model is this file. The PDFs stay outside the repository.
"""
from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path

LIES = {"money": "Rs 77,777", "int": "99", "percent": "33%", "datetime": "13-12-2099 10:00", "date": "13-12-2099",
        "yesno": "Yes", "period": "7 Years",
        "text": "bidder must be registered in Delhi with ISO 9001 and a bank guarantee"}
WAYS = ("invented value", "real number", "real yes/no", "one real word")


class Liar:
    def __init__(self, way: str, seed: int):
        self.way, self.rnd = way, random.Random(seed)

    def generate(self, model, system, prompt, max_tokens, json_schema=None):
        from app.ai.gemini import Generated
        from app.ai.record import FIELDS
        wanted = re.findall(r"^(\w+): ", prompt.split("WANTED")[1].split("SOURCES:")[0], re.M)
        sources = re.findall(r"^\[(\d+)\] \([^)]*page[^)]*\)\n(.*)$", prompt, re.M)
        facts = []
        for field in wanted + ["emd_rs", "bid_end", "reverse_auction", "experience_years", "turnover_rs"]:
            n, text = self.rnd.choice(sources)
            w = text.split()
            if self.way == "invented value":
                s0 = self.rnd.randint(0, max(0, len(w) - 15))
                quote, value = " ".join(w[s0:s0 + 15]), LIES[FIELDS[field]]
            else:
                pat = {"real number": r"\d[\d,.]*", "real yes/no": r"(Yes|No)", "one real word": r"[A-Za-z]{3,}"}[self.way]
                idx = [i for i, x in enumerate(w) if re.fullmatch(pat, x.strip(".,/:()"))] or [0]
                i = self.rnd.choice(idx)
                quote, value = " ".join(w[max(0, i - 8):i + 6]), w[i].strip(".,/:()")
            facts.append({"field": field, "value": value, "source": int(n), "quote": quote})
        n, text = self.rnd.choice(sources)
        answer = {"facts": facts, "precedence": {"source": int(n), "quote": " ".join(text.split()[:12])}}
        return Generated(json.dumps(answer), model, 1, 1)


def main(argv=None) -> int:
    import os
    from dataclasses import replace

    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    os.environ.setdefault("GEMINI_API_KEY", "")
    from app.ai.config import settings
    from evals import rules_records as rr, scorer as sc
    folder, runs = Path(argv[0]), int(argv[1]) if len(argv) > 1 else 10
    cfg = replace(settings(), api_key="adversary-no-network")      # AI "on", but the model is the Liar
    key = sc.load_key(Path(__file__).with_name("answer_key.csv"))
    worst = 0
    for way in WAYS:
        for seed in range(runs):
            c = sc.score(key, rr.records(folder, generator=Liar(way, seed), cfg=cfg)).counts
            bad = c["wrong"] + c["invented"] + c["wrong_page"]
            worst = max(worst, bad)
            if bad:
                print(f"{way}, seed {seed}: {c}")
    print(f"{len(WAYS) * runs} runs: worst wrong + invented + wrong page = {worst}")
    return 0 if worst == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
