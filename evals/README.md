# Answer key for the AI document pipeline

Every AI step (document reader, Tender Record, synopsis, chat, filters) is checked
against this key before it merges. A wrong fact fails the run; a missing one only
lowers the found share.

```
python -m evals.scorer evals/answer_key.csv records.json             # values and pages
python -m evals.scorer evals/answer_key.csv records.json --no-pages  # values only (a baseline)
python -m evals.scorer evals/answer_key.csv records.json --min-found 0.9
```

`records.json` is what the pipeline produced:

```json
{"GEM/2026/B/8293735": {"emd_rs": {"value": 50000, "page": 2}, "experience_years": {"value": null}}}
```

## The Tender Record (step 4)

`app/ai/record.py` reads the rules first (`app/ai/gemfacts.py`, GeM's bid form, free),
then asks the AI once for the fields still empty. An AI fact is kept only when the
words it quotes are in the source it names, every number of its value is in that
quote, the quote is about the field, and its figure stands right by its label.

```
python -m evals.rules_records <folder of the bid PDFs> records.json         # rules only, free
python -m evals.rules_records <folder of the bid PDFs> records.json --ai    # + the AI (a test key)
python -m evals.scorer evals/answer_key.csv records.json
python -m evals.adversary <folder of the bid PDFs> 25                       # a lying model, no key
```

On 30 Dec 2026, over the 16 bids in the key:

- Rules: 327 of 332 facts correct, 0 wrong, 0 invented, 0 on a wrong page (found 98%).
  The old reader (app/bidpdf.py) got 139 correct and 6 wrong. The 5 missing are
  buyer-written conditions (salary as the first claim, biometric attendance, "NIT
  prevails", a pre-bid venue): the AI's part has to find those.
- The AI's checks, with a model that lies 4 ways (`evals.adversary`, 100 runs): 0
  wrong, 0 invented, 0 on a wrong page. The same checks keep 259 of the key's 260
  true facts that have a word-for-word quote; the one dropped has a quote cut short
  in the key.
- With the real model (`--ai`): not run yet, no test key.

## answer_key.csv

One row per fact, checked by a person against the document.

| column | meaning |
| --- | --- |
| tender | the bid or tender number |
| field | one of `scorer.FIELDS` |
| expected | the value in any spelling (`25 Lakh`, `30-11-2026 14:00`, `Yes, complete`); `not stated` when the document says nothing; `not required` when it says the thing is not needed; empty for a note |
| page | the page of the document that states it, empty when there is none |
| quote_in_document | the words in the document, so the next person can find them |
| note | the file name, and anything worth knowing |
| checked_by | who or what checked the row; empty rows are counted as unchecked |

The documents themselves are not in the repository: GeM bid PDFs carry officers'
names and emails (rule #7). Keep them outside it and name them in `note`.

## Adding a tender

1. Pick one that is different from those already here: another portal, a scanned
   NIT, goods instead of services, a bid whose terms are in an attachment.
2. Read the document and write a row per field it states, with the page and the
   words. Write `not stated` rows too: they catch a reader that invents.
3. Fill `checked_by` only after checking every row against the PDF, with your name
   or the check that was run.

## How the rows were checked (30 Dec 2026)

Written from the text pypdfium2 reads, then checked a second way: each row's value
was looked for on its page in poppler's text (`pdftotext -layout`), a different
reader, and page 1 of GeM-Bidding-10188671 was compared by eye with its image.
Those rows carry `auto-check: poppler page text, 30-12-2026`.

Thirteen more GeM bids were added the same way, and their values were also compared
with a team-made summary of the same tenders (GeM_Tender_Summary_Final.pdf): 114
values compared, one differed. The summary gives GeM-Bidding-10078401 a payment term
of 30 days; that bid's PDF has no payment line on any page, so the key keeps "not
stated". A summary is a third opinion, never the answer. These rows carry
`auto-check: poppler page text + team summary, 30-12-2026`. A "not stated" row is
written only when its label appears nowhere in the document.

On 30 Dec 2026 three rows were corrected, found by `evals.adversary`: GEM/2026/B/8199765
(MSE and startup relaxation) and GEM/2026/B/8198371 (MSE relaxation) said "not stated",
but the bids say "Yes | Complete". On these goods bids the label ends "for Years Of
Experience" (no "and Turnover"), and poppler splits it across lines, so the first check
did not see it. Their notes say so.

The check found one mistake in the first draft: GeM-Bidding-10188671's payment terms
were "not stated", but its Buyer Added Terms (page 11) has a payment clause. What
it taught, for every later step:

- The buyer's own terms sit in "Buyer Added Bid Specific Terms", before GeM's
  Disclaimer. They hold payment, office, attendance and NIT clauses a synopsis needs.
- A bid can say its NIT attachment prevails over the bid PDF (GeM-Bidding-10204351,
  page 10). Then the attachment's facts win.
- The same section prints the buyer's bank account and IFSC for the EMD. They must
  never reach Gemini or a page (rule #7 today removes only emails and phone numbers).

## Baseline (30 Dec 2026)

Today's rule reader (`app/bidpdf.py`, no AI) on the 16 GeM bids in the key, values
only: 139/332 correct, 6 wrong, 187 missing. All six wrong facts are the turnover,
read as Rs 3 from "For the last 3 Financial Years".
