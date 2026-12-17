"""Keep reading the tender list of every portal read off one page, all day.

A GePNIC portal's home page shows only its 10 newest tenders (app/connectors/gepnic.py),
and a busy one replaces all ten within hours, so one visit a day misses nearly everything.
The other one-page portals (app/connectors/otherlists.py) are watched the same way.
This visits each portal again and again, soon if the last visit found something and later
each time it did not, and stores what it saw once an hour.

Stored hourly rather than as seen because Neon's free plan bills the time its database is
awake: a write every few minutes would keep it awake all day. What is waiting to be stored
is kept in .cache/, so a restart loses nothing.

Started by mac/start.sh and windows/start.ps1.

    DATABASE_URL=... python portal_watch.py           # until stopped
    DATABASE_URL=... python portal_watch.py --once    # visit each once, store, exit
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

SHORTEST = 5 * 60           # seconds between visits to a portal that keeps changing
LONGEST = 60 * 60           # and to one where nothing is new
STORE_EVERY = 60 * 60       # seconds between writes to the database
ROBOTS_EVERY = 24 * 3600

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, ".cache", "portal_watch.json")
log = logging.getLogger("portal-watch")


def next_wait(wait: float, found: int) -> float:
    """Seconds until a portal's next visit: the shortest after anything new, else double."""
    return SHORTEST if found else min(LONGEST, wait * 2)


def still_open(deadline: str | None) -> bool:
    """False once the closing date (YYYY-MM-DD) has passed, so the memory of it can go."""
    from app.models import today_ist
    return not deadline or deadline >= today_ist().isoformat()


class Portal:
    """One portal: what it has shown, and which of that is still to be stored."""

    def __init__(self, connector_cls, saved: dict):
        self.cls = connector_cls
        self.name = connector_cls.source_name
        self.seen: dict[str, list] = saved.get("seen", {})        # ref -> [deadline, closing]
        self.waiting: dict[str, dict] = saved.get("waiting", {})  # ref -> row
        self.wait, self.due, self.robots_at = SHORTEST, 0.0, 0.0

    def add(self, rows: list[dict]) -> int:
        """Keep the rows that are new, or whose closing date moved. Returns how many."""
        found = 0
        for row in rows:
            if not still_open(row.get("deadline")):
                continue
            ref = self.cls.row_key(row)
            now = [row.get("deadline"), row.get("closing")]
            if self.seen.get(ref) != now:
                self.seen[ref] = now
                self.waiting[ref] = row
                found += 1
        return found

    def permitted(self) -> bool:
        """The approval file and robots.txt (rules #1 and #2), before any page is opened."""
        if time.time() - self.robots_at < ROBOTS_EVERY:
            return True
        connector = self.cls()
        try:
            connector._approval()
            if not connector.check_robots_allowed(connector.paths):
                log.warning("%s: not read: %s", self.name, connector.robots_reason)
                return False
        finally:
            connector.close()
        self.robots_at = time.time()
        return True

    def visit(self, page) -> None:
        found = 0
        try:
            if self.permitted():
                found = self.add(self.cls.read(page))
                if found:
                    log.info("%s: %d new, %d waiting", self.name, found, len(self.waiting))
        except Exception as exc:                           # one portal must not stop the rest
            log.warning("%s: %s", self.name, (str(exc) or repr(exc)).splitlines()[0][:200])
        self.wait = next_wait(self.wait, found)
        self.due = time.time() + self.wait

    def store(self) -> None:
        """Write what is waiting through the connector's own run(): the same checks,
        duplicate handling and run log as every other source."""
        self.seen = {r: v for r, v in self.seen.items() if still_open(v[0])}
        if not self.waiting:
            return
        connector = self.cls()
        connector.prefetched = list(self.waiting.values())
        try:
            summary = connector.run()
        finally:
            connector.close()
        log.info("%s", summary)
        if summary.status == "ok":                         # else kept for the next hour
            self.waiting.clear()


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(portals: list[Portal]) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({p.name: {"seen": p.seen, "waiting": p.waiting} for p in portals}, f)
    os.replace(tmp, STATE_FILE)


def watch(once: bool = False) -> None:
    from playwright.sync_api import sync_playwright

    from app import activity
    from app.compliance import user_agent
    from app.connectors import REGISTRY
    from app.connectors.listpage import ListPageConnector

    saved = load_state()
    portals = [Portal(c, saved.get(n, {})) for n, c in REGISTRY.items()
               if issubclass(c, ListPageConnector)]
    stored_at = time.time()
    with sync_playwright() as p:
        while True:
            due = [x for x in portals if x.due <= time.time()]
            if due:
                # A new browser each round: Chromium's memory climbs with every page.
                browser = p.chromium.launch(headless=True)
                try:
                    context = browser.new_context(user_agent=user_agent())
                    for portal in due:
                        activity.beat("fetching", f"one-page portals: {portal.name}")
                        page = context.new_page()
                        try:
                            portal.visit(page)
                        finally:
                            page.close()
                except Exception:
                    log.exception("the browser failed; starting another next round")
                finally:
                    browser.close()
                save_state(portals)
            if once or time.time() - stored_at >= STORE_EVERY:
                for portal in portals:
                    try:
                        portal.store()
                    except Exception:                      # kept, and tried again in an hour
                        log.exception("%s: not stored", portal.name)
                stored_at = time.time()
                save_state(portals)
            if once:
                return
            time.sleep(15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="visit each portal once, store, exit")
    args = parser.parse_args()
    if not os.environ.get("DATABASE_URL"):
        # app/db.py would quietly fall back to localhost.
        print("DATABASE_URL is unset -- refusing to run.", file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    watch(once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
