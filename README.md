# Tenderleo — Indian public tender aggregator

Tenderleo collects public tender notices from official Indian government
portals, normalises them into one schema, stores them in Postgres, and serves
them as a website and a REST API: search and browse, a page per tender with the
facts read out of its bid document, company-profile matching, a personal
dashboard of tenders being tracked or bid on, and an operator dashboard.

Live site: [tender-0s.vercel.app](https://tender-0s.vercel.app)

---

## Contents

1. [How it works, in one picture](#how-it-works-in-one-picture)
2. [Where each part runs](#where-each-part-runs)
3. [The data pipeline in depth](#the-data-pipeline-in-depth)
4. [Living on Neon's free plan](#living-on-neons-free-plan)
5. [The website](#the-website)
6. [Running it day to day](#running-it-day-to-day)
7. [Compliance rules](#compliance-rules)
8. [Sources](#sources)
9. [Local setup and commands](#local-setup-and-commands)
10. [Adding a new source](#adding-a-new-source)
11. [Deploying](#deploying)
12. [Layout](#layout)
13. [Things that broke, and why](#things-that-broke-and-why)

---

## How it works, in one picture

```
  Government portals                    Fetching laptop (Mac or Windows)
  ------------------                    --------------------------------
  CPPP  eprocure.gov.in    --browser->  Daily run      (server + job thread)
  52 one-page portals      --Chromium-> portal_watch.py (all day, stores hourly)
                                        Daily run: purge -> every source -> documents -> dedup
  GeM   bidplus.gem.gov.in --Chromium-> gem_deep.py    (1 crawler, pages 501..end,
        bid PDFs           --HTTP-->                    then a document pass)
                                        Admin dashboard on 127.0.0.1:8000
                                                 |
                                                 | writes (batched, fingerprinted)
                                                 v
                                     Neon Postgres (free plan, us-east-1)
                                                 ^
                       reads (edge-cached)       |      states daily,
  Visitors --> Vercel (iad1) --> FastAPI app ----+----  purge twice daily
                                                        (GitHub Actions)
```

Everything is one Python codebase (`app/`). The same FastAPI app serves the live
site on Vercel and the operator dashboard on the fetching laptop; what differs
is where it runs and therefore what it can reach.

## Where each part runs

| Part | Runs on | Why there |
|---|---|---|
| Website + JSON API | Vercel serverless (`api/index.py`, region `iad1`) | Free, no server to keep up. Pinned next to the database, see [Function region](#function-region). |
| Database | Neon Postgres, free plan, `us-east-1` | Hosted Postgres with scale-to-zero. Its 5 GB/month of network transfer is the tightest limit in the system, see [Living on Neon's free plan](#living-on-neons-free-plan). |
| GeM crawl and all bid-document reading | The fetching laptop (Mac, or this Windows PC) | `bidplus.gem.gov.in` refuses GitHub-runner addresses at the socket, and Vercel has no browser. A home connection is answered. Short probes on 2026-11-03 suggest the rule is location: cloud addresses in India answered (Oracle Mumbai and Hyderabad, AWS Mumbai, GCP Mumbai), and those tried elsewhere did not. No long crawl has been run from a cloud host. |
| State and company portals (GePNIC and `otherlists.py`) | The laptop: `portal_watch.py` all day, and once in the Daily run | JavaScript sites since December 2026, read in a browser, which Vercel and `daily-ingest` do not have; most also refused GitHub's runners. |
| CPPP crawl | The laptop's Daily run | CPPP became a JavaScript site by November 2026, so it needs a browser, which Vercel and the `daily-ingest` job do not have. |
| Opening a CPPP tender for a visitor | A Kernel cloud browser, driven from Vercel | See [Opening a CPPP tender](#opening-a-cppp-tender). |
| Purge of closed tenders | GitHub Actions `purge.yml` (00:15 and 12:15 UTC), Vercel Cron `/cron/purge`, and the first step of every Daily run | Cheap, so it runs from several places. |
| Uptime and Neon alarms | GitHub Actions `keep-warm.yml` (every 5 min), `neon-usage.yml` (10:00 IST) | `neon-usage` emails the owner if the database refuses connections or a free-plan limit is mostly spent. |

---

## The data pipeline in depth

### 1. Connectors: one class per portal

Every source is a subclass of `BaseConnector` (`app/connectors/base.py`) that
implements two methods:

- `fetch_batch(since)` yields raw rows from the portal's listing, and
- `normalize(raw)` turns one into a `TenderRecord` (`app/schemas.py`), the one
  shape every source is converted to.

Everything else — permission checks, politeness, writing to the database — is in
`BaseConnector.run()`, which no connector overrides. A run goes:

1. **Allowlist.** The portal's host must be in `config/approved_sources.yaml`
   with its licence, permitted paths and who verified it, or the run refuses.
2. **Switched on?** `sources.enabled` must be true. `tenders sources disable
   <name>` turns a source off for every runner at once (data.gov.in is off).
3. **robots.txt.** Checked before the first request, cached, re-checked weekly.
   A "no" refuses the run and marks the source inactive.
4. **Fetch politely.** One request per `rate_limit_seconds` per connector (3 s
   for GeM), exponential backoff on 429/5xx, an honest User-Agent with
   a contact address. GeM closes connections instead of answering 429, so
   everything on the machine that asks GeM shares one pace: `app/gem_pace.py`.
5. **Skip what the purge would delete.** With `RETENTION_DAYS` set, a row whose
   deadline is already past the purge cutoff is never written.
6. **Write in batches** (next section), commit every 200 rows so a failure keeps
   what it already had.
7. **Record the run** in `connector_runs` (fetched / new / updated / errors).
8. **Report activity**: a heartbeat file for the admin page, see
   [The admin dashboard](#the-admin-dashboard).

### 2. Writing rows: fingerprints and batches

Most of any crawl is listings the database already holds, unchanged. Two
measured costs shaped how they are written:

- **Transfer.** Loading a whole stored row to compare it was the bulk of Neon's
  monthly transfer.
- **Latency.** Neon is ~310 ms away from the fetching laptop in India. One query
  per row capped a crawl at 2–3 rows a second no matter how fast the portal was.

So `_upsert_many()` works on batches of 50 rows (`UPSERT_BATCH`):

1. **Fingerprint each listing.** A SHA-1 of the normalised values, stored in the
   row's `raw_payload["_listing_fp"]`. Fields that change on every fetch without
   the tender changing are left out (`FP_VOLATILE`): CPPP's detail link carries a
   fresh session token every time, and a row's `serial` shifts as new tenders are
   published above it. Before they were excluded, every known CPPP row looked
   changed on every crawl.
2. **One query** returns `(external_ref, id, fingerprint)` for the whole batch.
   Unchanged rows stop here, costing a few bytes each.
3. **New rows**: one multi-row `INSERT … RETURNING id` for the batch. The ids are
   kept in `created_ids` so their documents can be read next.
4. **Changed rows**: one `SELECT` loads all of them; each is then merged:
   - `raw_payload` is **merged, never replaced** — enrichment writes the EMD,
     links and bid type into it, and a re-crawl must not wipe them;
   - a listing that stops publishing a value never erases one already read;
   - on an enriched row, the document's longer title and full organisation
     beat the listing card's truncated ones;
   - `last_updated_at` moves only on a real change.

A crawl of 121 listings went from **241 statements to 6**.

### 3. GeM, specifically

GeM (`app/connectors/gem.py`) is the largest source (~47,000 live bids) and the
only one read with a browser. Its listing renders client-side from an in-page
POST that carries its own CSRF token, so the connector drives headless Chromium
(Playwright) and lets the page make its own requests — nothing is replayed or
forged.

- **Newest first.** The listing's default order is *Bid End Date: Oldest First*,
  which scatters new bids over all ~4,700 pages. The connector selects the page's
  own *Bid Start Date: Latest First* sort, so new bids are on the first pages.
- **Jump, don't click.** `loadBids(n)` — the function GeM's own pager calls —
  opens any page directly, so a crawler can start at page 2,701.
- **The browser is rebuilt every 75 pages**, because Chromium's memory climbs
  with every page turn on this listing.
- **Stalls are retried** (3 attempts), and 429/503 responses trigger back-off.
- **Two card formats.** The first page (server-rendered) says `BID NO:`, pages the
  script draws say `Bid No.:`; the parser accepts both.

The Daily run reads GeM's newest **500 pages** (~5,000 bids, ~35 minutes),
enough for GeM's ~3,100 new bids a day. Long-running bids sit deeper and are
covered by the deep crawl.

### 4. The Daily run

`run_prod_worker.run_once()` — started by the admin dashboard's **Daily run**
job (and by `start fetching`) or by `python run_prod_worker.py --once`:

| Step | What happens |
|---|---|
| Purge | Closed tenders deleted first, so nothing later spends work on rows about to go. |
| Every source, in turn | CPPP, data.gov.in (switched off), GeM, then the 52 one-page portals, each with a 48-hour `since` window (CPPP ignores it and reads its whole 14-day list). After each source, the documents of the rows it just created are read with `ENRICH_WORKERS` threads (default 6), sharded by id. |
| Older documents | Up to `ENRICH_LIMIT` (4,000) more unread documents, soonest deadline first, 6 workers. |
| Dedup | Cross-source duplicate linking (below). |

Measured on 10 Oct 2026: GeM 4,997 bids read, **4,129 new**, in 35 minutes;
their documents read at ~300 a minute while GeM's server was fast.

### 5. The deep GeM crawl

`gem_deep.py` runs alongside the Daily run. It splits GeM pages 501–end across
`SHARDS` crawlers (one since 18 Dec 2026), then reads every unread bid document.
All of it shares GeM's one pace with the Daily run. On its first run, with three
crawlers, pages past ~2,700 were almost
entirely bids never seen before: **~16,000 new** in about 1.5 hours.

### 6. Reading bid documents (enrichment)

A listing card is a stub: on GeM, 81% of titles arrive truncated
("Some Item, Other It...") and neither the value nor the EMD appears.
`app/enrich.py` downloads each bid PDF and `app/bidpdf.py` reads out the full
item list, the buying organisation, the estimated value, the EMD, the document
links and the bid type.

- **Which rows**: ids only are selected (has a document URL, not a duplicate,
  deadline today or later, no `_enriched` marker), ordered soonest deadline
  first.
- **Parallel**: threads wait on downloads, sharded by `id % workers` so no two
  read the same row; PDF parsing runs in a process pool (CPU count − 1).
- **Failures are cheap**: a timeout or a database hiccup skips that tender,
  which stays unread, so the next pass retries it. GeM's document server is
  sometimes very slow at night (35 minutes of timeouts on 10 Oct); the run
  simply carries on.

### 7. Deduplication

The same tender is often published on more than one portal (GeM and CPPP
especially). Both rows are kept — each is a faithful record of its source — and
`app/dedup.py` links the duplicate to its twin with `duplicate_of`. Every list,
search and match query filters on `duplicate_of IS NULL`, so a linked row
disappears from the product but stays auditable.

- **Match rule**: canonicalised titles ≥ 0.88 similar, organisations ≥ 0.80,
  values within 2% (an unknown value never blocks), deadlines within 3 days.
  Titles that are nothing but procurement boilerplate match nothing.
- **Who survives**: the row whose document can actually be downloaded (usually
  GeM's, since CPPP's detail page is CAPTCHA-gated).
- **Scope and cost**: open tenders in a 120-day window, compared within
  deadline buckets. A local cache (`DEDUP_CACHE`, `.cache/dedup.json`) keeps the
  compared columns between runs, so only rows changed since the last run are
  downloaded.
- **No long transactions**: the read's transaction ends before comparing,
  which can take half an hour on ~45,000 rows. Neon closes connections left
  idle inside a transaction.

Hard-deduping at ingest was rejected deliberately: a wrong merge is
unrecoverable, a wrong link is one `UPDATE`.

**One buyer, many spellings** (`app/names.py`). Portals spell a buyer their own
way: "NTPC Limited" and "Ntpc Ltd", "... (CPWD)" and "... cpwd". `name_key()`
ignores case, punctuation, "M/s", a leading "The" and the common abbreviations
(Ltd, Pvt, Co, Corpn, Govt, Deptt, ...). The stored names are never rewritten:
the buyer strip, `/buyers`, `/buyer?name=`, "more from this buyer", the home
buyer cards, the questionnaire's buyer list and profile matching all group by
the key. On the 18 Dec 2026 corpus, 2,552 names were 2,477 buyers.

**GeM bid results** (`app/connectors/gem_results.py`, `tenders fetch-results`).
`/all-bids` with its own "Bid/RA Status" view and "Bid/RA Awarded" box lists
awarded bids, newest first; each row carries the id of its public result page,
`/bidding/bid/getBidResultView/<id>`, which is read for L1-L3 sellers and
prices into `bid_results`. Every request shares GeM's pace (`app/gem_pace.py`).
Only results not already held are read; rows older than 6 months are deleted.

### 8. Retention

`RETENTION_DAYS` controls deletion (`app/retention.py`). Production runs with
`0`: a tender is deleted the day after its deadline, by `tenders purge --days 0`
from `purge.yml`, Vercel Cron and the Daily run. Unset means archive mode —
nothing is deleted and nothing is skipped at ingest. There is no backup;
deletion is final by request.

---

## Living on Neon's free plan

The free plan allows **5 GB of network transfer a month**. In September 2026 it
ran out — backlog jobs pulled whole rows from production — and every
database-backed page returned 500 until the month turned over. The project
stays on the free plan, so transfer is a design constraint:

| Measure | Where |
|---|---|
| Never select whole `tenders` rows where a few columns do (`raw_payload` is the bulk) | everywhere; `CLAUDE.md` |
| Listing fingerprints: unchanged rows cost a few bytes | `BaseConnector._upsert_many` |
| Enrichment selects ids only before downloading anything | `enrich.needs_enrichment` |
| Dedup downloads only rows changed since its last run | `DEDUP_CACHE` |
| Anonymous pages cached at Vercel's edge (`s-maxage=300, stale-while-revalidate=600`) | `app/api.py` |
| Shared page data computed once per few minutes for every visitor | `db.shared()` |
| A per-address read throttle, and `robots.txt`, keep crawlers of *our* site in check | `app/security.py` |
| Status heartbeats are local files, not database writes | `app/activity.py` |
| Serverless uses no connection pool; the laptop pools | `db._pool_options` |
| A daily usage check that emails on trouble | `neon_usage.py`, `neon-usage.yml` |

Check usage any time: GitHub → Actions → **neon-usage** → Run workflow. On
10 Oct 2026 it read 0.44 of 5 GB transfer, 12 of 100 CU-hours, 0.184 of 0.5 GB
storage. Never run the old backlog scripts (`gem_catchup.cmd`,
`gem_enrich.cmd`) against production.

---

## The website

Server-rendered Jinja2 pages (`templates/`, autoescaped) over FastAPI
(`app/web.py`), with a little JavaScript per page (`static/js/`). The design is
light and calm on purpose: most users are 50–60.

| Page | What it does |
|---|---|
| `/` | Home: corpus figures and a strip of buyer logos. |
| `/browse` | Search and filter the whole corpus (text, sector, state and city, buyer, source, open only; sortable); a search can be saved. Rows come from `GET /tenders`. |
| `/t/{id}` | One tender: every fact held (`app/facts.py`), typical eligibility checks (`app/eligibility.py`), and links to its documents. |
| `/t/{id}/cppp`, `/t/{id}/cppp/captcha` | Opens a CPPP tender on our site: the visitor types CPPP's own CAPTCHA (`app/cppp_relay.py`). No CAPTCHA is solved by software. See [Opening a CPPP tender](#opening-a-cppp-tender). |
| `/buyers`, `/buyer` | Buying organisations and their tenders. |
| `/profile`, `/matches` | A company's questionnaire and its ranked matches (below). |
| `/dashboard` | Tracked tenders (wishlist), tenders being bid on ("Ready to fill"), saved searches. |
| `/login`, `/signup` | Email + password, or Google sign-in. |
| `/admin` | Operator dashboard, admins only (404 for everyone else). |

**State and city** are not published by most listings, so `app/geo.py` places a
tender by the states and districts named in its buyer, department and title;
the display and the filter read the same texts.

**Matching.** `tenders.category` is never published and the value is missing on
most listings, so sector comes from the title (`app/matching.py`,
`SECTOR_PATTERNS`, tuned on real titles: "BUS" in a power tender is a busbar,
"irrigation" on MP's portal means a pump feeder). Score = sector overlap,
keyword hits, district, comfortable time to prepare. Hard filters drop closed
tenders, ones closing before the company could prepare, and — only when the
value is known — ones beyond its capacity. An unknown value never disqualifies.

**Accounts and security**:
- Passwords: `hashlib.scrypt` with per-password salts.
- Sessions: HMAC-signed, expiring cookies, invalidated on logout via a session
  epoch.
- Google OAuth sign-in; email verification links over SMTP (or `outbox.log` with
  no mail server).
- Login, signup and verification are rate-limited with counters in Postgres
  (`rate_limits`), so the limit holds across Vercel instances.
- Security headers and a CSP on every response; `Secure` cookies and HSTS when
  `PUBLIC_BASE_URL` is https.

### Opening a CPPP tender

CPPP has no link to a single tender, and it keeps its CAPTCHA in the live page, so
the browser has to stay alive while the visitor types. Vercel cannot hold one, so
`app/cppp_relay.py` uses a [Kernel](https://www.kernel.sh) cloud browser through its
REST API, with no browser software on Vercel:

1. The visitor clicks **Open tender details**. Nothing starts before this click,
   because each start runs a browser and uses credit.
2. The cloud browser opens the 14-day list, finds the row and clicks it, as a visitor
   would. The list is sorted by closing date, so it starts from the nearer end.
3. Our page shows the CAPTCHA image. Kernel holds the browser on standby meanwhile.
4. The visitor types it. The browser enters exactly that, and our own template shows
   the details with the tender document link. Values are autoescaped, and only
   http(s) addresses become links.

Limits and what happens at them:

- **Coverage**: tenders closing within 14 days, with an ID of 5 or more characters.
  Others show a plain link to CPPP, as does every tender while `KERNEL_API_KEY` is
  unset.
- **Credit**: `CPPP_LOOKUPS_PER_DAY` (60 across the site) and 30 requests an hour per
  address, so a busy day or a bot cannot spend Kernel's free $5 a month.
- **Wait**: 38 s measured once for a tender near the start of the list.
- **Being told to slow down**: on 2026-11-03, after many test loads, CPPP answered
  429 and sent the page to its home screen, so lookups timed out. Stop and wait. Do
  not retry around it (compliance rule 3).
- **Window width**: below about 1280 px CPPP does not draw the CAPTCHA image.

Not yet confirmed: the first full lookup on the live site reached CPPP's tender page,
then failed on a reading bug fixed in `4ae22ca`. No lookup has shown the finished
details page since. Kernel's terms of service have not been read, and credit used
per lookup has not been measured.

---

## Running it day to day

### Start fetching

On the fetching laptop, say **"start fetching"** to Claude Code (the
`start-fetching` skill). It:

1. **Updates the code first.** Fetches from GitHub and merges with any local
   work (local edits are stashed and put back, conflicts resolved and tested,
   nothing pushed). The script then runs entirely on the new code.
2. **Checks the database matches the code.** Compares `alembic current` with
   `alembic heads` on production; a pending migration is named and only applied
   after the owner says yes.
3. **Runs the start script**: `bash mac/start.sh` on the Mac,
   `powershell -ExecutionPolicy Bypass -File windows\start.ps1` on Windows.
   It installs any new packages and the matching Playwright browser, stops
   yesterday's server and deep crawl, then starts:
   - the server on http://127.0.0.1:8000 with the **Daily run** already going,
   - `gem_deep.py` alongside it,
   - `portal_watch.py`, re-reading the 52 one-page portals all day,
   - and opens the admin sign-in page.

   On the Mac it keeps the machine awake; on Windows keep it plugged in and set
   not to sleep.

Logs: `server.log` (Daily run, one line per source result),
`gem_deep.log` and `gem_deep_1.log` (deep crawl, `committed N records so far,
M new`). `python -m app.gem_pace` prints GeM's answers and drops by the hour. First-time Mac setup is the `do-setup` skill (`mac/setup.sh`).

### The admin dashboard

`/admin` on the laptop (sign in with an address in `ADMIN_EMAILS`):

- **Top line** — what the machine is doing right now: **Fetching** (one line
  per crawler, e.g. `GeM: 4,200 read, 3,900 new`), **Reading documents**,
  **Finding duplicates**, or **Idle**. Every crawler, document reader and dedup
  pass writes a heartbeat file under `.cache/activity/` every few seconds; the
  page lists those under 150 s old. This is how crawls in *other* processes
  (`gem_deep.py`, the CLI) appear, which the in-memory job log never could.
- **Live ticker** — rows held, open now, change since the page opened, rows per
  minute; polled every 10 s from `/admin/live`.
- **Fetch now / job panel** — start one connector or the Daily run in this
  process and follow its log (`app/adminjobs.py`). Jobs run only on the laptop:
  on Vercel a background thread is frozen the moment a request is answered, so
  the deployed dashboard shows numbers and no controls.
- **Collection and documents progress**, a 7-day intake chart, failing sources.

### Scheduled jobs

| Job | When | Does |
|---|---|---|
| `daily-ingest.yml` | 03:00 UTC | `run_prod_worker.py --once` without GeM (its hosts refuse GitHub runners) or any source that needs a browser |
| `purge.yml` | 00:15, 12:15 UTC | `tenders purge --days 0 --yes` |
| `keep-warm.yml` | every 5 min | hits `/healthz` so the first visitor does not wait for a cold start |
| `neon-usage.yml` | 10:00 IST | emails if Neon refuses connections or a limit is mostly spent |
| Vercel Cron `/cron/ingest` | 01:00 UTC | incremental state portals within a 240 s budget (browser sources, GeM and CPPP, are skipped) |
| Vercel Cron `/cron/purge` | 02:00 UTC | the purge, behind `CRON_SECRET` (503 if unset) |

---

## Compliance rules

Enforced in code and covered by tests (`tests/test_robots.py` is the executable
version of this section).

| # | Rule | Where it lives |
|---|------|----------------|
| 1 | Only approved hosts | `config/approved_sources.yaml`: a connector whose host is not listed refuses to run. Each entry records licence, permitted paths, verification date and who verified it. `compliance.BLOCKED_HOSTS` can still ban a host outright (currently empty). |
| 2 | robots.txt before the first request, cached, re-checked weekly | `BaseConnector.robots_allowed_cached`; `run()` refuses on a "no". |
| 3 | No CAPTCHA solving, fingerprint spoofing, stealth browsers or proxy rotation in any connector | 429/5xx are handled by backing off, never by evading. CAPTCHA-gated pages are off-limits; the one CAPTCHA a visitor meets (CPPP's) is typed by that visitor, one tender at a time. |
| 4 | Respect rate limits | `rate_limit_seconds` per connector (2 s default), exponential backoff on errors. GeM: one request per 3 s for the whole machine, slower after each dropped connection (`app/gem_pace.py`). CPPP makes one list request a run. |
| 5 | Identify honestly | `compliance.user_agent()` sends a descriptive UA with a contact address and refuses to run while `CONTACT_EMAIL` is unset or the placeholder. |
| 6 | Track provenance and licence per source | `sources` table, public at `GET /sources`. |
| 7 | No personal data | `compliance.scrub_personal` strips emails, phone numbers and officer names from every `raw_payload`. |

**GeM** was added on 2026-09-16 under an operator authorisation recorded in the
allowlist: `robots.txt` permits `/all-bids` and `/showbidDocument/<id>` (checked
with `RobotFileParser`), neither page has a CAPTCHA, and the listing is read by
letting the page issue its own requests.

---

## Sources

| Source | Connector | How it is read | Notes |
|---|---|---|---|
| **GeM** — bidplus.gem.gov.in | `gem.py` | Headless Chromium on `/all-bids`, bid PDFs over plain HTTP | ~47k live bids, the bulk of the corpus. Only from a home connection. |
| **CPPP** — eprocure.gov.in | `cppp.py` | The "Closing within 14 days" tab of `/cppp/#/tendersClosingToday`, central tenders only, read in a browser | The old listing returns 404 since the rebuild. The page's data service uses encrypted requests and a token, so it is not called directly: the connector reads the table a visitor sees. The tab receives its whole list in one response, so turning pages asks CPPP for nothing further. Keeps only tenders still open and ignores `since`, because a tender first appears when it comes within 14 days of closing. An empty table raises an error rather than logging `ok` with 0 tenders. Active Tenders and Tender Search are CAPTCHA-gated and off-limits to crawling. Ceiling: a tender closing more than 14 days out appears later. |
| **45 GePNIC portals** — 28 states and territories, Defence, PMGSY, central PSUs (`etenders.gov.in`), and the portals of Coal India, IndianOil, NTPC, BHEL, BEL, BEML, Mazagon Dock, GRSE, HSL, Goa Shipyard and MIDHANI | `gepnic.py` (one class, `STATE_INSTANCES` table) | The home page's **Latest Tenders** table, read in a browser | Every GePNIC portal was rebuilt by December 2026; the old `FrontEndListTendersbyDate` answers "session expired" and had been logging `ok` with 0 rows. Every other list (Active, by Closing Date, by Organisation, by Location) asks for a CAPTCHA, so only the newest 10 are open: `portal_watch.py` re-reads them all day to catch each one as it appears. No tender id, buyer or published date on that table; the key is a hash of title and reference number. |
| **ISRO, NTPC Tender Portal, RVNL, Andhra Pradesh, Telangana, Cochin Shipyard, IREDA** | `otherlists.py` (one class each, on `listpage.py`) | One public page each, in a browser | ISRO and NTPC list every open tender (95 and ~50); AP and Telangana show their newest 15 and 5. Bids also on GeM are skipped. |
| **Tender Detail** — tenderdetail.com | `tenderdetail.py` | Plain HTTP: its search (`/AdvanceSearch/Indian`, POST) for "Bids Are invited for", one closing date at a time, then each new bid's notice page | A private aggregator, read with its owner's written permission (December 2026): stored and shown on Tenderleo only, so its tenders have no "View on portal" link and the CSV leaves their portal page blank. GeM bids only, for now. Every list on the site stops at 10,000 rows (200 pages), so the search is split by closing date (~4,000 a day) to reach all ~52,000. Unlike GeM it answers non-Indian addresses. A bid the GeM connector already holds is stored but linked to it by bid number (`duplicate_of`), so one copy shows. A bid already held is not re-read. |
| **data.gov.in** | `data_gov_in.py` | Official API, pinned OCDS datasets only (`config/data_gov_in_resources.yaml`) | **Switched off** (`sources.enabled = false`) by the owner on 2026-10-10. |

Checked and not added (reasons in `config/approved_sources.yaml`): IREPS (robots.txt),
Karnataka (CAPTCHA), Engineers India and ESIC (copyright policies), AIIMS (linking policy), HMT, SAIL and GAIL.

---

## Local setup and commands

Requires Python 3.11+ and Postgres 14+ (or a Neon branch).

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows;  source .venv/bin/activate on macOS/Linux
pip install -e ".[dev]"
python -m playwright install chromium      # only needed to crawl GeM

cp .env.example .env          # then edit it
alembic upgrade head
```

`.env` needs at minimum `DATABASE_URL` and `CONTACT_EMAIL` (a real, monitored
address — connectors refuse to run with the placeholder). The fetching laptop
also keeps `.env.production` holding the production `DATABASE_URL`; both files
are gitignored.

```bash
tenders check-robots                 # robots.txt for every source, writes nothing
tenders run GeM --since-hours 12     # one connector
tenders run GeM --start-page 2701 --max-pages 1000   # a slice of GeM
tenders sources list                 # on/off and rows held per source
tenders sources disable data.gov.in
tenders dedup
tenders purge --days 0 --dry-run

python run_prod_worker.py --once     # one Daily run
python gem_deep.py                   # the deep GeM crawl
python portal_watch.py --once        # read the one-page portals once, store
uvicorn app.api:app --reload         # the site on http://127.0.0.1:8000
pytest -q                            # 439 tests, no network needed
```

Useful settings: `ENRICH_WORKERS` (6), `ENRICH_LIMIT` (4000), `SKIP_CONNECTORS`,
`ENRICH_SKIP_SOURCES`, `DEDUP_CACHE`, `CPPP_MAX_PAGES`, `RETENTION_DAYS`,
`AUTOSTART_JOB` (start a dashboard job with the server), `ADMIN_EMAILS`,
`KERNEL_API_KEY` (opens CPPP tenders for visitors; without it they get a plain link).

---

## Adding a new source

Steps 1–4 are done by a human, before any code is written.

1. **Read `https://<domain>/robots.txt` yourself.** If it disallows the paths the
   connector needs, stop.
2. **Read the site's terms of use / disclaimer.**
3. **Confirm there is no CAPTCHA, login or anti-bot gate** in front of the data.
   If only part of the site is gated, scope the connector to the un-gated part
   and write that scope in its docstring (`cppp.py` is the worked example).
4. **Identify the licence.**
5. Add the domain to `config/approved_sources.yaml` with licence, paths,
   verification date and verifier.
6. Subclass `BaseConnector`: set `source_name`, `base_url`, `license`,
   `rate_limit_seconds`, `paths`; implement `fetch_batch` and `normalize`. Do not
   override `run()`.
7. Register it in `app/connectors/__init__.py` (a GePNIC portal is one row in
   `STATE_INSTANCES`; a one-page site is a class in `otherlists.py`).
8. Add tests against a captured real page (`tests/fixtures/`).
9. `tenders check-robots <name>`, then `tenders run <name> --since-hours 1`, and
   read the summary before scheduling it.

---

## Deploying

The repo is Vercel-ready (`vercel.json`, `api/index.py`, `requirements.txt`).
Pushing to `main` deploys.

1. **Hosted Postgres** (Neon). The URL must start `postgresql+psycopg://`.
2. **Migrations from a shell, not from Vercel**:
   `DATABASE_URL=<hosted-url> alembic upgrade head`. Run them *before* pushing
   code whose models need them, or the live site fails on those tables.
3. **Environment variables** in Vercel: `DATABASE_URL`, `SESSION_SECRET`,
   `CONTACT_EMAIL`, `PUBLIC_BASE_URL`, `CRON_SECRET`, `ADMIN_EMAILS`,
   `RETENTION_DAYS`, `KERNEL_API_KEY`, and the `SMTP_*` / `GOOGLE_*` keys (see
   `.env.example`). A changed variable takes effect only after a redeploy.
4. **Google OAuth callback**: `https://<domain>/auth/google/callback`, exactly.

### Function region

`vercel.json` pins functions to `iad1`, next to the database in `us-east-1`,
not next to users. A page runs several queries, so paying the ocean crossing
once per request beats paying it once per query. If the database moves, move
this with it.

### What cannot run on Vercel

Long jobs and any browser. A serverless instance is frozen once it answers,
so crawls run on the fetching laptop, and a visitor's CPPP lookup uses a Kernel
cloud browser. `Dockerfile` and `deploy/oracle-setup.sh`
package one Daily run as a container for any always-on host that GeM answers
(not GitHub runners), if the laptop is ever to be retired; keep the base image
tag and the `playwright` pin in step.

---

## Layout

```
app/
  connectors/
    base.py          BaseConnector: allowlist, robots, rate limit, batched fingerprinted upsert
    cppp.py          eprocure.gov.in
    gem.py           bidplus.gem.gov.in (Playwright)
    listpage.py      base for portals read off one page in a browser
    gepnic.py        GePNIC home page + 45 portal instances
    otherlists.py    ISRO, NTPC, RVNL, AP, Telangana, Cochin Shipyard, IREDA
    tenderdetail.py  tenderdetail.com (owner's permission, HTTP)
    data_gov_in.py   api.data.gov.in (switched off)
  enrich.py          bid-document reading;  bidpdf.py  GeM PDF parsing
  dedup.py           cross-source duplicate linking
  retention.py       purge of closed tenders
  scheduler.py       run_connector (+ an APScheduler loop for always-on hosts)
  adminjobs.py       dashboard jobs, incl. the Daily run
  activity.py        "fetching / reading / dedup" heartbeats for the admin page
  admin.py           operator numbers and ADMIN_EMAILS
  api.py, web.py     FastAPI app, JSON API, page routes
  facts.py, eligibility.py, geo.py, matching.py   what pages say about a tender
  auth.py, oauth.py, security.py, mailer.py       accounts, sessions, rate limits, mail
  cppp_relay.py      opens a CPPP tender: Kernel browser, visitor-typed CAPTCHA
  gem_pace.py        one shared pace for every GeM request on this machine
  compliance.py      allowlist checks, honest UA, personal-data scrubbing
  models.py, schemas.py, db.py, cli.py
run_prod_worker.py   one Daily run (purge, every source, documents, dedup)
gem_deep.py          GeM pages 501..end, then documents
portal_watch.py      the one-page portals, re-read all day, stored hourly
mac/                 setup.sh, start.sh  (the Mac fetching laptop)
windows/start.ps1    the Windows twin of mac/start.sh
neon_usage.py        the daily Neon limits check
templates/, static/  pages, CSS, per-page JS, icons, buyer logos
config/              approved_sources.yaml, data_gov_in_resources.yaml
migrations/          alembic (production at 0014)
tests/               439 tests, no network
.claude/skills/      do-setup, start-fetching
```

---

## Things that broke, and why

Kept because each one explains a line of code that would otherwise look
arbitrary.

| When | Symptom | Cause | Fix |
|---|---|---|---|
| Sep 2026 | Whole site 500 for days | Backlog jobs pulled whole rows from production; Neon's 5 GB transfer ran out | Purge first, fingerprints, edge cache, read throttle, dedup cache, `neon-usage` alarm |
| 8 Oct 2026 | Site 500 on every path (`FUNCTION_INVOCATION_FAILED`) | `selectolax` 1.0 removed `selectolax.parser`; the requirement had no upper bound | `selectolax>=0.3.21,<1.0` |
| 9 Oct 2026 | A deploy failed on `httptools` | Vercel built while `httptools` 0.9.0 was mid-upload to PyPI | Redeploy once the release finished |
| 10 Oct 2026 | GeM added ~0 rows | GeM's default sort became end-date-oldest, and script-drawn cards say `Bid No.:` | Select the page's latest-first sort; accept both labels |
| 10 Oct 2026 | CPPP crawl stalled 35 s every 5 pages | CPPP's detail-link token changes each fetch, so no fingerprint ever matched | `FP_VOLATILE` |
| 10 Oct 2026 | Crawl capped at ~3 rows/s | One Neon round trip (~310 ms) per row | Batches of 50, one query each way |
| 10 Oct 2026 | Dedup failed after 30 min: `IdleInTransactionSessionTimeout` | The read's transaction stayed open while comparing | End the transaction before comparing |
| 3 Nov 2026 | CPPP logged `ok` with 0 tenders | CPPP became a JavaScript site and the old listing returned 404 | Read the 14-day tab in a browser; an empty table now raises an error |
| 3 Nov 2026 | "CAPTCHA was wrong" after a correct CAPTCHA | CPPP's older search form comes back after a right answer that finds nothing, and only about 8% of its tenders are in that form | Replaced by the Kernel browser route |
| 3 Nov 2026 | Lookup missed tenders on the 14-day list | Clicking the tab before Closing Today had drawn read that table instead | Wait for Closing Today first, then for the 14-day heading |
| 3 Nov 2026 | Tender page "came back empty" | Read before CPPP filled it in, and from `.card-Header` only, which holds three of its five blocks | Wait for values; read blocks in page order |
