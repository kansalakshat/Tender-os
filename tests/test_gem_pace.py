"""GeM closes connections instead of answering 429. Every GeM request here shares
one pace, a drop pauses all of them, and nothing already read is lost to it."""
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from app import enrich, gem_pace
from app.connectors.gem import GeMConnector
from app.models import ConnectorRun, Source, Tender


def test_requests_are_spaced_and_a_drop_pauses_everyone(private_gem_pace):
    clock = private_gem_pace
    start = clock[0]
    gem_pace.wait(); gem_pace.wait()
    assert clock[0] - start == pytest.approx(gem_pace.GAP)

    gem_pace.dropped()
    gem_pace.dropped()                    # in flight when the pause began: not a second strike
    assert gem_pace.delay() == pytest.approx(30)
    gem_pace.wait(); gem_pace.dropped()
    assert gem_pace.delay() == pytest.approx(60), "still dropping: wait longer"
    gem_pace.wait(); gem_pace.answered(); gem_pace.dropped()
    assert gem_pace.delay() == pytest.approx(60), "one answer is one step down, not a reset"


def test_it_stops_asking_when_gem_keeps_refusing_then_recovers(private_gem_pace):
    clock = private_gem_pace
    start = clock[0]
    with pytest.raises(gem_pace.GeMRefusing):
        for _ in range(100):
            gem_pace.wait(); gem_pace.dropped()
    assert 3600 < clock[0] - start < 3 * 3600
    clock[0] += gem_pace.MAX_PAUSE + gem_pace.FORGET_AFTER + 1
    gem_pace.wait()


def _card(n):
    return {"doc_href": f"/showbidDocument/{n}",
            "text": f"BID NO: GEM/2026/B/{n}\nItems: Chairs\nStart Date: 18-12-2026 1:00 AM\n"
                    "End Date: 28-12-2099 1:00 PM"}


def _crawler(session_factory, monkeypatch, next_page):
    with session_factory() as db:
        db.add(Source(name="GeM", base_url="https://bidplus.gem.gov.in"))
        db.commit()
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        SimpleNamespace(sync_playwright=lambda: nullcontext(None)))
    c = GeMConnector(session_factory=session_factory)
    monkeypatch.setattr(c, "_approval", lambda: None)
    monkeypatch.setattr(c, "robots_allowed_cached", lambda *a: True)
    at = {"page": 0}
    page = SimpleNamespace(evaluate=lambda _: [_card(at["page"])])

    def _open(p, n):
        at["page"] = n
        return SimpleNamespace(close=lambda: None), page

    monkeypatch.setattr(c, "_open", _open)
    monkeypatch.setattr(c, "_shown", lambda pg: "")
    monkeypatch.setattr(c, "_next_page", lambda pg, n, before: next_page(at, n))
    return c


def test_bids_already_read_are_saved_when_gem_ends_the_crawl(session_factory, monkeypatch):
    def next_page(at, n):
        if n == 3:
            raise gem_pace.GeMRefusing("stopped asking")
        at["page"] = n + 1
        return True

    summary = _crawler(session_factory, monkeypatch, next_page).run()
    with session_factory() as db:
        assert db.query(Tender).count() == 3, "pages 1-3 were read before GeM refused"
        assert db.query(ConnectorRun).one().status == "error"
    assert summary.new == 3


def test_a_dropped_page_is_tried_again_then_read_in_a_new_browser(session_factory, monkeypatch):
    tries = []

    def next_page(at, n):
        tries.append(n)
        if n == 2:
            raise RuntimeError("page 3 never loaded")
        if n == 4:
            return False
        at["page"] = n + 1
        return True

    summary = _crawler(session_factory, monkeypatch, next_page).run()
    assert tries == [1, 2, 2, 2, 3, 4]
    with session_factory() as db:
        assert {t.external_ref for t in db.query(Tender)} == {f"GEM/2026/B/{n}" for n in (1, 2, 3, 4)}
    assert summary.status == "ok"


def test_the_document_pass_pauses_and_stops_instead_of_hammering(session_factory, monkeypatch,
                                                                 private_gem_pace):
    with session_factory() as db:
        src = Source(name="GeM", base_url="https://bidplus.gem.gov.in")
        db.add(src)
        db.flush()
        for n in range(40):
            db.add(Tender(source_id=src.id, external_ref=f"G{n}", title="t", source_url="u",
                          document_url=f"https://bidplus.gem.gov.in/showbidDocument/{n}"))
        db.commit()
    asked = []

    def drop(request):
        asked.append(private_gem_pace[0])
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    real = httpx.Client
    monkeypatch.setattr(enrich, "SessionLocal", session_factory)
    monkeypatch.setattr(enrich.httpx, "Client",
                        lambda **kw: real(transport=httpx.MockTransport(drop)))
    assert enrich.enrich_pending(limit=40, session_factory=session_factory) == 0
    assert len(asked) == gem_pace.MAX_STRIKES, "gave up, rather than trying all 40"
    gaps = [b - a for a, b in zip(asked, asked[1:])]
    assert gaps[0] >= 30 and gaps == sorted(gaps), "each wait at least as long as the last"


def test_answers_and_drops_are_counted(private_gem_pace):
    for _ in range(3):
        gem_pace.wait(); gem_pace.answered()
    gem_pace.wait(); gem_pace.dropped()
    assert [(ok, bad) for _, ok, bad in gem_pace.report()] == [(3, 1)]


def test_a_crawl_stops_once_every_page_is_older_than_its_window(session_factory, monkeypatch):
    """Those rows were fetched and thrown away. One old page alone must not stop it."""
    from datetime import datetime

    old = {2, *range(5, 100)}             # page 2 is a stray; the window really ends after 4
    tries = []

    def next_page(at, n):
        tries.append(n)
        at["page"] = n + 1
        return True

    c = _crawler(session_factory, monkeypatch, next_page)
    real = _card

    def card(n):
        made = real(n)
        if n in old:
            made["text"] = made["text"].replace("18-12-2026", "01-12-2026")
        return made

    monkeypatch.setitem(globals(), "_card", card)
    summary = c.run(since=datetime(2026, 12, 16))
    assert summary.status == "ok" and summary.new == 3, "pages 1, 3 and 4"
    assert tries[-1] == 8, "pages 5-9 were old: five in a row, stop on 9"


def test_a_drop_slows_later_requests_until_answers_earn_it_back(private_gem_pace):
    clock = private_gem_pace

    def gap():
        gem_pace.wait()
        before = clock[0]
        gem_pace.answered()
        gem_pace.wait()
        gem_pace.answered()
        return clock[0] - before

    assert gap() == pytest.approx(3), "no drops: full speed"
    gem_pace.wait(); gem_pace.dropped()
    assert gap() == pytest.approx(6)
    for _ in range(6):
        gem_pace.wait(); gem_pace.dropped()
    assert gap() == pytest.approx(24), "never slower than this"
    for _ in range(20 * 9):
        gem_pace.wait(); gem_pace.answered()
    assert gap() == pytest.approx(3), "and all the way back"

    gem_pace.wait(); gem_pace.dropped()
    clock[0] += gem_pace.FORGET_GAP_AFTER + gem_pace.MAX_PAUSE + 1
    gem_pace.wait()
    assert gap() == pytest.approx(3), "a new day starts at full speed"


def test_bids_are_saved_before_the_browser_is_replaced(session_factory, monkeypatch):
    """Opening a new browser can wait on GeM for an hour, then be refused."""
    def next_page(at, n):
        at["page"] = n + 1
        return True

    c = _crawler(session_factory, monkeypatch, next_page)
    monkeypatch.setattr(c, "recycle_every", 3)
    first_open = c._open

    def _open(p, n):
        if n > 1:
            raise gem_pace.GeMRefusing("stopped asking")
        return first_open(p, n)

    monkeypatch.setattr(c, "_open", _open)
    c.run()
    with session_factory() as db:
        assert db.query(Tender).count() == 3


def test_a_page_that_arrives_late_is_read_not_asked_for_again(private_gem_pace):
    c = object.__new__(GeMConnector)
    first, second = "Showing 1 - 10 records of 20 records", "Showing 11 - 20 records of 20 records"
    asked = []

    class Page:
        shown = first

        def query_selector(self, _):
            return SimpleNamespace(inner_text=lambda: self.shown)

        def evaluate(self, js):
            asked.append(js)

        def wait_for_function(self, *a, **kw):
            raise TimeoutError("slow")

    page = Page()
    with pytest.raises(RuntimeError, match="page 2 never loaded"):
        c._next_page(page, 1, first)
    page.shown = second                   # it came during the pause, and it is the last page
    assert c._next_page(page, 1, first) is True
    assert asked == ["loadBids(2)"]
    assert c._next_page(page, 2, second) is False
