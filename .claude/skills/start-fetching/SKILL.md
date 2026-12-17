---
name: start-fetching
description: Start the day's tender fetching and enrichment on this laptop (Mac or Windows) and open the admin dashboard to watch it live. Use when the user says "start fetching", "start fetch", "begin fetching", "fetch tenders", or similar.
---

# Start today's fetching

Do these yourself, in order, from the project folder. Keep messages short.

0. **Bring the code up to date before anything runs**, so the start script and
   everything it starts is the new code:
   - `git fetch origin main`, then `git status`.
   - If `main` is behind: `git pull --no-rebase --autostash origin main`. Local
     edits (another session's work in progress) are stashed and put back; local
     commits are merged, not pushed.
   - On a conflict, resolve it keeping both sides' intent, run the tests
     (`python -m pytest -q tests`), and do not commit the merge until they pass.
     If it cannot be resolved safely, stop and tell the user which files clash.
   - Never `reset --hard`, never discard local edits, never push from here.

0b. **Database the new code expects.** With `DATABASE_URL` from
   `.env.production`, compare `alembic current` with `alembic heads`. If
   production is behind, a new migration came with the code: tell the user its
   name in one line and run `alembic upgrade head` only after they say yes. The
   production database is shared with the live site.

1. Run the start script for this machine:
   - **macOS:** `bash mac/start.sh`
   - **Windows:** `powershell -ExecutionPolicy Bypass -File windows\start.ps1`

   It:
   - installs any packages and the GeM browser the code now needs,
   - stops yesterday's server and deep crawl, and starts a new server on
     http://127.0.0.1:8000 with the **Daily run** already going: purge, CPPP,
     GeM's newest 500 pages and their bid documents, the state
     portals, older unread documents, dedup. data.gov.in is switched off in the
     database and is skipped,
   - starts `portal_watch.py`, which re-reads the 52 one-page portals all day and
     writes what is new once an hour (log: `portal_watch.log`),
   - at the same time starts `gem_deep.py`: one GeM crawler over pages
     501-end (newest-first), then a pass over every unread bid document. Every
     GeM request on this machine shares one pace (`app/gem_pace.py`): one per 3
     seconds, slower after GeM drops a connection,
   - writes to the production database from this laptop's own connection,
   - opens the sign-in page in the browser.

   If `.venv` or `.env.production` is missing, setup was never done: follow the
   `do-setup` skill first, then run this again. On Windows, keep the PC plugged
   in and set to not sleep; on the Mac the script keeps it awake.

2. Tell the user in two lines: sign in with the admin account, and the admin
   page opens with the run's log updating live in the job panel. Google sign-in
   and email sign-in both work on the local address.

3. Watch, and report progress when asked:
   - `server.log`: each source's result, e.g. `[GeM] ok: fetched=4997 new=4129`,
     then `read N of M new bid document(s)`, `enriched`, `linked`.
   - `gem_deep_1.log`: `committed 2000 records so far, 1166
     new` lines; `gem_deep.log`: when the crawler finishes and how many
     documents were read.
   - `GeM dropped a request (N of 12)` means GeM is limiting us: everything waits,
     then tries again, and stops by itself at 12. Do not restart it to hurry it.
     `.venv\Scripts\python.exe -m app.gem_pace` shows answers and drops by hour.
   - Expect hours, not minutes: 500 pages are at least 25 minutes and 1,000
     documents at least 50, longer when the deep crawl runs alongside. Unread
     documents are retried by the next pass.

4. If a script prints an error, or the panel shows `error`, read the last lines
   of `server.log` (or the `gem_deep*.log` files), fix the cause, and run the
   start script again. A run in progress is replaced by a fresh one, which is
   safe: every step picks up where the database says it left off.

To stop fetching early:
- macOS: `kill $(cat .cache/server.pid) $(cat .cache/gem_deep.pid) $(cat .cache/portal_watch.pid)`
- Windows: `taskkill /T /F /PID <id>` for each id in `.cache\server.pid`,
  `.cache\gem_deep.pid` and `.cache\portal_watch.pid`
