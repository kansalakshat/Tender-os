"""One shared pace for everything this machine asks of GeM.

GeM limits by connection, and it does not answer 429: it closes the connection
with no reply. On 18 Dec 2026 several browsers and six document workers, each
keeping its own pace, had 375 of 510 documents dropped and went straight on to
the next one, which kept the limit on.

So every GeM request, from any thread or process here, first takes a turn from
wait(). A drop pauses all of them, twice as long each time, and leaves twice the
gap between requests afterwards, until enough answers in a row earn it back.
This slows down to what GeM accepts; it does not disguise us or switch addresses (rule #3).

State is a small SQLite file because its write lock works across processes on
Windows and macOS alike. It also keeps two weeks of answers and drops, to set
the pace below from what GeM really accepts:

    python -m app.gem_pace
"""
from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

HOST = "bidplus.gem.gov.in"
PATH = os.path.join(tempfile.gettempdir(), "tender_gem_pace.db")
# Seconds between requests, all crawlers and document workers together. GAP is
# the fastest, and where every day starts; each drop doubles it up to MAX_GAP.
GAP = 3.0
MAX_GAP = 24.0
# Answers in a row that take a quarter off a slowed gap.
EARN_BACK = 20
# Without a drop for this long, back to GAP: yesterday's limit is not today's.
FORGET_GAP_AFTER = 12 * 3600
FIRST_PAUSE = 30
MAX_PAUSE = 900
# Drops, less one per answer, before giving up: about two hours of refusals.
MAX_STRIKES = 12
# A quiet hour clears the count.
FORGET_AFTER = 3600

_sleep = time.sleep
_now = time.time


class GeMRefusing(RuntimeError):
    """GeM kept dropping us through every pause. Stop; try again another time."""


def covers(url: str | None) -> bool:
    return (urlsplit(url or "").hostname or "").lower() == HOST


@contextmanager
def _gate():
    """(connection, next_at, paused_until, strikes), under a lock held by one
    thread of one process at a time."""
    con = sqlite3.connect(PATH, timeout=30, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("CREATE TABLE IF NOT EXISTS gate (id INTEGER PRIMARY KEY,"
                    " next_at REAL, paused_until REAL, strikes INTEGER)")
        con.execute("INSERT OR IGNORE INTO gate VALUES (1, 0, 0, 0)")
        con.execute("CREATE TABLE IF NOT EXISTS asked (at REAL, ok INTEGER)")
        con.execute("CREATE TABLE IF NOT EXISTS speed (id INTEGER PRIMARY KEY,"
                    " gap REAL, streak INTEGER)")
        con.execute("INSERT OR IGNORE INTO speed VALUES (1, ?, 0)", (GAP,))
        yield (con, *con.execute("SELECT next_at, paused_until, strikes FROM gate").fetchone())
        con.execute("COMMIT")
    finally:
        con.close()             # an unfinished transaction is rolled back


def wait() -> None:
    """Block until it is this caller's turn to send GeM one request."""
    while True:
        with _gate() as (con, next_at, paused_until, strikes):
            now = _now()
            if strikes and now - paused_until > FORGET_AFTER:
                con.execute("UPDATE gate SET strikes = 0")
            elif strikes >= MAX_STRIKES and now < paused_until:
                raise GeMRefusing("GeM keeps dropping our connections; stopped asking")
            if now - paused_until > FORGET_GAP_AFTER:
                con.execute("UPDATE speed SET gap = ?, streak = 0", (GAP,))
            if now >= next_at:
                con.execute("UPDATE gate SET next_at = ? + (SELECT gap FROM speed)", (now,))
                return
        _sleep(next_at - now)


def dropped() -> None:
    """GeM closed a connection or never answered: pause everyone."""
    with _gate() as (con, _, paused_until, strikes):
        now = _now()
        _record(con, now, 0)
        if now < paused_until:
            return              # sent before the pause began; already counted
        strikes += 1
        pause = min(MAX_PAUSE, FIRST_PAUSE * 2 ** (strikes - 1))
        con.execute("UPDATE gate SET next_at = ?, paused_until = ?, strikes = ?",
                    (now + pause, now + pause, strikes))
        con.execute("UPDATE speed SET gap = MIN(?, gap * 2), streak = 0", (MAX_GAP,))
    log.warning("GeM dropped a request (%d of %d); every GeM request here waits %ds",
                strikes, MAX_STRIKES, pause)


def answered() -> None:
    """One step back down, not to zero: a limit that lets a few through and then
    drops again should still find the pauses growing."""
    with _gate() as (con, _, _, strikes):
        _record(con, _now(), 1)
        con.execute("UPDATE speed SET streak = streak + 1")
        con.execute("UPDATE speed SET gap = MAX(?, gap * 0.75), streak = 0 WHERE streak >= ?",
                    (GAP, EARN_BACK))
        if strikes:
            con.execute("UPDATE gate SET strikes = ?", (strikes - 1,))


def _record(con, now: float, ok: int) -> None:
    con.execute("DELETE FROM asked WHERE at < ?", (now - 14 * 86400,))
    con.execute("INSERT INTO asked VALUES (?, ?)", (now, ok))


def report() -> list[tuple[str, int, int]]:
    """(hour, answered, dropped), oldest first, in this machine's local time."""
    with _gate() as (con, *_):
        return con.execute(
            "SELECT strftime('%Y-%m-%d %H:00', at, 'unixepoch', 'localtime') AS hour,"
            " SUM(ok), SUM(1 - ok) FROM asked GROUP BY hour ORDER BY hour").fetchall()


def delay() -> float:
    """Seconds until the next turn."""
    with _gate() as (_, next_at, _, _):
        return max(0.0, next_at - _now())


if __name__ == "__main__":
    for hour, ok, bad in report():
        print(f"{hour}  answered {ok:5}  dropped {bad:4}")
