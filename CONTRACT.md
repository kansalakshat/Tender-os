# CONTRACT: company documents (`docs`) and GeM bid history (`bids`)

Read-only for workers. A change goes through the lead (see CLAUDE.md, Team rules).
The lead already committed on `main`: both tables in `app/models.py`, migrations
`0016` and `0017`, the routers `app/documents.py` and `app/bids.py` mounted in
`app/api.py`, the `#pastBids` slot in `templates/tender.html` with its loader in
`static/js/tender.js`, and the `tenders fetch-results` command in `app/cli.py`.

Workers never edit `app/models.py` or `migrations/`. A needed column or index is
a contract change request: the lead writes migration `0020+` (0018 is taken by the 2026-12-07 performance commit; 0019 is claimed by branch perf/remaining).

## Fixed decisions (from the owner, 2026-12-07)

- No AI anywhere. Document extraction is text + regex. No new dependencies.
- Uploaded files are kept privately in Cloudflare R2. Neon holds only facts.
- Bid history is stored only in `bid_results`, only for the last 6 months, and is
  shown only as a panel on the tender page. No seller pages and no results search.
- Production database: Neon free (5 GB transfer/month, ~0.5 GB storage). Never
  connect to it while developing. Tests use SQLite (`tests/conftest.py`).
  Select only the columns you need; never load `tenders.raw_payload` for many rows.
- "Nothing hides a tender" (app/eligibility.py) still holds: eligibility flags,
  it never filters.

## Table `company_documents` (migration 0016, model `CompanyDocument`)

| column | type | notes |
|---|---|---|
| id | int PK | |
| company_id | int FK companies.id, ON DELETE CASCADE, not null | indexed with created_at |
| doc_type | text not null | one of `gst udyam pan iso turnover work_order other` |
| filename | text not null | original name, display only, max 200 chars, path stripped |
| storage_key | text not null unique | `docs/{company_id}/{secrets.token_hex(16)}`; never built from user input |
| content_type | text not null | `application/pdf`, `image/jpeg` or `image/png` |
| size_bytes | int not null | 1 .. 4_000_000 |
| fields | JSON not null default `{}` | keys per doc_type below |
| confirmed | bool not null default false | true once the user saved the fields |
| issued_on | date null | |
| expires_on | date null | |
| created_at | datetime (naive UTC) | `models.utcnow` |

`fields` keys (all optional; money is a JSON number in rupees, dates ISO `YYYY-MM-DD`):

| doc_type | keys |
|---|---|
| gst | `gstin` (str, 15 chars) |
| udyam | `udyam_number` (str, `UDYAM-XX-00-0000000`), `enterprise_type` (`micro`/`small`/`medium`) |
| pan | `pan` (str, 10 chars) |
| iso | `standard` (str, e.g. `ISO 9001:2015`), `certificate_no` (str) |
| turnover | `financial_year` (str, `2023-24`), `amount` (number) |
| work_order | `buyer` (str), `work` (str), `value` (number), `completed_on` (date) |
| other | `label` (str) |

### Derived company fields

When a document is confirmed or deleted, recompute from the company's
**confirmed** documents and write onto `Company`, only when the documents give a
value. A value the documents don't give stays as the user typed it.
- `annual_turnover` = mean `amount` of the latest 3 `turnover` financial years.
- `largest_similar_work` = max `value` over `work_order` documents.
- `registrations` gains `"mse"` when a `udyam` document's `enterprise_type` is
  `micro` or `small`. It is never removed automatically.

## Endpoints, `docs` worker (`app/documents.py`)

Auth: `app.auth.current_user`. Company: `web._profile_of(db, user)`. A document
belongs to the user when `doc.company.user_id == user.id`, otherwise **404** (not
403, same as private profiles). Signed-out HTML request: 303 to
`/login?next=/profile/documents`. Signed-out JSON/API request: 401
`{"detail": "sign in required"}`. Signed in with no profile: 409
`{"detail": "create your profile first"}`. CSRF is already handled app-wide
(SameSite=Lax + Sec-Fetch-Site check in app/api.py). Errors are always
`{"detail": "<plain sentence>"}`, with no stack traces or R2 error text.

| method + path | request | success | errors |
|---|---|---|---|
| GET `/profile/documents` | | 200 HTML page: list, upload form, per-type checklist of what is still missing | 303 signed out |
| POST `/profile/documents` | raw body = file bytes (no multipart; `python-multipart` is not installed). Headers: `Content-Type`, `X-Doc-Type`, `X-Filename` (percent-encoded UTF-8) | 201 `DocOut` (fields pre-filled by extraction, `confirmed: false`) | 400 bad doc type/name, 413 over 4,000,000 bytes, 415 type not allowed or magic bytes don't match, 429 over 20 uploads/hour/user (`security.enforce`), 502 storage failed (no row written) |
| POST `/profile/documents/{id}` | JSON `{"fields": {...}, "issued_on": date\|null, "expires_on": date\|null}` validated per doc_type with pydantic | 200 `DocOut` with `confirmed: true`; derived company fields recomputed | 404, 422 |
| GET `/profile/documents/{id}/file` | | 200 file bytes from R2, `Content-Type` as stored, `Content-Disposition: attachment; filename*=UTF-8''...`, `X-Content-Type-Options: nosniff`, `Cache-Control: private, no-store` | 404 |
| POST `/profile/documents/{id}/delete` | | 303 to `/profile/documents`. Deletes the R2 object first, then the row, then recomputes derived fields | 404, 502 R2 delete failed (row kept) |

`DocOut` = `{"id": int, "doc_type": str, "filename": str, "size_bytes": int,
"fields": {...}, "confirmed": bool, "issued_on": str|null, "expires_on": str|null,
"created_at": str}`.

Magic bytes: PDF `%PDF-`, JPEG `FF D8 FF`, PNG `89 50 4E 47 0D 0A 1A 0A`.
4 MB limit: Vercel rejects request bodies over 4.5 MB.

### R2 (`app/r2.py`, `docs` worker)

`put(key, data, content_type)`, `get(key) -> bytes`, `delete(key)`. S3 API at
`https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com/{R2_BUCKET}/{key}`, AWS SigV4
(region `auto`, service `s3`), signed with `hashlib`/`hmac` and sent with
`httpx` (timeout 20 s). Env: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`,
`R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, server-side only. Raises `R2Error` on any
failure. Tests use `httpx.MockTransport` and never touch the network.

### Eligibility (`docs` worker)

`app/bidpdf.py` adds to GeM bid parsing, into `raw_payload`:
- `min_turnover` (number, rupees): "Minimum Average Annual Turnover of the bidder"
- `min_experience_years` (number): "Years of Past Experience Required"
- `required_documents` (list of str): "Document required from seller", split on commas

`app/eligibility.py`:
`verdict(tender, company, documents) -> ("eligible"|"check"|"not_eligible", list[Item], list[str])`,
where the last list is the missing document labels. `not_eligible` only when a
figure printed in the tender (`from_tender=True`) is definitely failed by the
company's figure FROM CONFIRMED DOCUMENTS (annual_turnover counts only when a
confirmed turnover document exists; years_in_business is typed only, so a shortfall
there is `check`, never `not_eligible`; amended 2026-12-07). When anything is unknown: `check`. A required-document label
that maps to no doc_type is shown as "also asked for" and never counts as missing.
An MSE/startup company on a bid with `mse_relaxation`/`startup_relaxation` = yes
is never failed on turnover (`check` instead). The /matches badge must give the
same verdict as the tender page, so it also selects every raw key `checklist`
reads (`emd_amount`). The tender page shows the
verdict and the missing documents in its eligibility tab. `/matches` may show the
verdict badge, but it must read only the three keys above with SQL JSON
extraction, never whole `raw_payload`s.

## Table `bid_results` (migration 0017, model `BidResult`)

| column | type | notes |
|---|---|---|
| id | int PK | |
| bid_number | text not null unique | as GeM prints it, e.g. `GEM/2026/B/1234567`; upsert key |
| item | text not null | item/category title |
| buyer | text null | ministry / organisation |
| department | text null | |
| quantity | int null | |
| bid_end_date | date null | indexed; purge key |
| awarded_on | date null | |
| award_value | numeric null | final contract value, rupees |
| bidders | JSON not null default `[]` | `[{"rank": "L1", "seller": str, "price": number\|null}]`, cheapest first, max 10. Business names and prices only: no people's names beyond the firm name as printed, no phone, email or address |
| result_url | text not null | public GeM page it was read from |
| fetched_at | datetime (naive UTC) | |

## `bids` worker

- `tenders fetch-results [--months 6] [--max-pages N] [--dry-run]`, in
  `app/connectors/gem_results.py::cmd_fetch_results(args) -> int` (exit code).
  Reads results through `BaseConnector` rules: robots.txt checked first and
  fails closed, the connector's rate limit, `compliance.user_agent()`. Upserts by
  `bid_number` in batches (`INSERT ... ON CONFLICT DO NOTHING/UPDATE`, never a
  read before every write). At the end, deletes rows with
  `bid_end_date < today_ist() - months`. GeM answers only Indian addresses: run
  it on the home PC.
- GET `/t/{tender_id}/past-bids` (public, no auth): 200 `text/html` fragment
  rendered from `templates/_past_bids.html` (autoescaped), or `""` when there is
  nothing similar. 404 when the tender doesn't exist. At most 5 results, best
  match first (ranked in SQL), then newest, each showing item, buyer, end date, award value, and L1-L3 seller and
  price. Matching: item words and buyer against the tender's title and
  organization. Select only the columns shown; never load `tenders.raw_payload`.
  An index the query needs is a contract request (the lead writes 0018).
