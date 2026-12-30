"""evals/adversary.py: its lies are well-formed (so a 0 means the checks held, not that
the JSON was refused), and the record keeps none of them on a bid made here."""
import json

import pytest

from app.ai import record as rec
from app.ai.chunk import Doc
from app.ai.store import MemoryBlobs
from evals import adversary as adv
from tests.test_ai_record import ATC, cfg, docs, tender  # noqa: F401


@pytest.mark.parametrize("way", adv.WAYS)
def test_lies_are_well_formed_and_none_is_kept(cfg, way):  # noqa: F811
    got = []

    class Watch(adv.Liar):
        def generate(self, *a, **k):
            out = super().generate(*a, **k)
            got.append(json.loads(out.text))
            return out
    r = rec.build(tender(), cfg=cfg, generator=Watch(way, 3), blobs=MemoryBlobs(),
                  docs=docs(Doc("Attachment: ATC", [ATC])))
    [answer] = got
    assert answer["facts"] and all(set(f) == {"field", "value", "source", "quote"} for f in answer["facts"])
    assert r["ai"] is True and r["dropped"] >= 1
    rules = rec.rule_facts(__import__("app.ai.gemfacts", fromlist=["x"]).read_pages(docs()[0].pages))
    assert {k: v["value"] for k, v in r["facts"].items() if v["how"] == "rule"} == {k: v["value"] for k, v in rules.items()}
    kept = [k for k, v in r["facts"].items() if v["how"] == "ai"]
    assert kept == [], kept


def test_the_cli_needs_a_folder():
    assert adv.main([]) == 2
