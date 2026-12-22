# Holiday Map — Work Order 001: Backend & Data Layer

Dec 20, 2026 · @Brant

## Summary and scope

Work Order 001 delivers the backend for Holiday Map: a Postgres + PostGIS database on Railway, yearly automated ingest (source discovery, scrapers, nominations), and a read-only public API that serves one pin per block. It is built nationwide from day one and launches metro by metro. The frontend (PWA map) is Work Order 002.

- Repo: [rrstone06/holidayMap](https://github.com/rrstone06/holidayMap)
- Hosting: Railway (Postgres, API service, cron jobs)
- Coverage: any US metro; launch regions are the Triangle, the Triad and Charlotte (NC counties, seeded in db/seed.sql)
- Seasons: Christmas, Halloween, July 4th (public shows only), every year without manual setup

## Decisions locked

| Decision | Rule |
| --- | --- |
| Pin placement | Houses: one pin per block (the street segment between two intersections), at the block’s midpoint. The pin shows the street name and a display count. Short blocks and cul-de-sacs keep their own pin. No house numbers in any public output. |
| Venues (public shows) | Exact pin and address; these are public places. |
| Address storage | Full address and exact point stored server-side only, for dedupe and opt-out matching. |
| Opt-out | Google sign-in, or an emailed one-time link for homeowners without Google. A confirmed opt-out blocks the normalized address in every season and year, permanently. No phone numbers collected. |
| Re-listing | A homeowner claim (Google sign-in + photo), approved on the admin page, lifts the block. |
| Coverage | Nationwide-capable. Regions (metros) are switched on one at a time; a region shows on the map only after it has 25 visible listings in the current season. |
| Automation | A season scheduler creates each year’s events; source discovery runs 30 days before each season (45 for July 4th); scrapers and the show-day checker run on cron. No manual setup each year. |
| Moderation | Listings at 0.8 confidence or higher publish automatically as unverified. Lower ones wait for review. Any privacy report, or 3 open reports of any kind, hides a listing until reviewed. |
| July 4th | Permitted public shows only. No private or backyard fireworks. |
| Sources | Local news RSS and pages, town and parks-and-rec pages, event calendars, official town social accounts, and nominations. Only feeds and pages that robots.txt allows; short excerpts plus a link, never full articles. No Facebook, Instagram, Nextdoor or Reddit. |
| Stack | Python 3.12 + FastAPI. AI: Claude API. Search: Brave Search API. Email: Resend (same account as home-inventory, sending from no-reply@odaycontracting.com). Auth: Google OAuth for submitters, opt-outs, claims and the admin page. |
| Client | PWA first. Native store apps only after a season shows demand. |

## Data model

The schema is `db/schema.sql` (Postgres 16 + PostGIS, 47 statements). It applies cleanly to a local Postgres 16 + PostGIS 3 database, and a smoke test passed: yearly events, auto-publish, block midpoint pin, opt-out block, privacy-report hide and the region minimum.

| Table / view | Holds | Public? |
| --- | --- | --- |
| `regions` | Metro, state, county FIPS codes, active flag, minimum pin count | No |
| `season_windows` | Start and end dates and discovery lead time per season | No |
| `events` | One row per season per year, created by `ensure_events(year)` | No |
| `street_blocks` | TIGER/Line block segment, house-number range, midpoint pin | Via view |
| `places` | House or venue, region, normalized address, exact point | No |
| `listings` | A place in one event, status, confidence, house or show fields | Via view |
| `settings` | Auto-publish confidence (0.8) and auto-hide report count (3) | No |
| `source_registry` | Feed URL, region, format, seasons, status, health, how it was found | No |
| `listing_sources` | Provenance per listing: registry feed, URL, short excerpt, confidence | No |
| `nominations` | User submissions, review state | No |
| `reports` | Viewer reports, reason, one per listing per viewer | No |
| `opt_outs` | Normalized address, verified email, Google id or link token hash | No |
| `claims` | Homeowner re-list requests, review state | No |
| `admin_users` | Google OAuth allowlist for the admin page | No |
| `job_runs` | Per-run counts, blocked hits, Claude tokens, errors | No |
| `public_block_pins` | One row per block per live season, in ready regions only | Yes |
| `public_shows` | Public shows with venue, exact point, times, status | Yes |

Rules enforced in the database:

- A trigger rejects any listing for an address with a confirmed opt-out.
- New listings at or above the auto-publish confidence go live as `unverified`; the rest stay in `review`.
- A privacy report, or 3 open reports, sets the listing to `hidden`.
- Public views show only live seasons, active regions, and regions past their minimum pin count, and never a house address or per-house coordinate.

## Tasks

Fourteen tasks in build order; each closes when its acceptance check passes.

Google sign-in and Resend email (tasks 10, 11, 12 and 14) passed with stand-ins; try each once for real when the keys are set.

- [x] **1. Repo scaffold**

  Folders `db/`, `api/`, `jobs/`, `shared/`; Python 3.12, FastAPI, `.env.example`, README. Done when `make dev` starts the API against a local PostGIS container.
- [x] **2. Railway setup**

  Project with PostGIS Postgres, `api` service, and one cron service per job; `db/schema.sql` applied on deploy. Done when the API’s `/health` returns 200 on Railway and all 47 statements are applied.
- [x] **3. Region activation**

  Admin action that adds a region, loads TIGER/Line ADDRFEAT for its counties into `street_blocks`, and sets it active. Done when activating Wake County loads its blocks and the region appears in `regions` as active.
- [x] **4. Season scheduler**

  Daily cron calls `ensure_events` for this year and next, and starts or stops the other jobs by season window. Done when a fresh database ends up with this year’s three events and no duplicates after repeated runs.
- [ ] **5. Source discovery**

  Runs per active region, 30 days before each season (45 for July 4th). Queries a web search API (for example “Christmas lights map \[city\] \[year\]”, “\[town\] fireworks \[year\]”), checks robots.txt, and has Claude label each result into `source_registry` as a `candidate` with format and season. Admin approves candidates, or high-confidence ones go `active` on their own. Done when one run for the Triangle yields at least 10 usable feeds.

  *Status, Dec 22, 2026: Built and tested with stand-ins. Waiting on Brave and Claude keys for a real Triangle run.*
- [x] **6. Address normalization and block pins**

  Normalize addresses (usaddress), geocode (Census Geocoder, batched), and match each address to its `street_blocks` row by county, street name and house number. Done when 20 test addresses in mixed formats dedupe to the right `places` and `street_blocks` rows.
- [ ] **7. Claude extraction**

  Claude API (Haiku-class model, structured JSON output) turns an article or page into addresses or venues, city, season, description and confidence, and logs tokens to `job_runs`. Done when the auto-publish threshold sends low-confidence items to review and the per-season token total is visible.

  *Status, Dec 22, 2026: Built; the review threshold and token totals pass with a stand-in for Claude. Waiting on a key to check real extraction.*
- [x] **8. Scrapers**

  Fetch every `active` registry feed for live seasons, store short excerpts in `listing_sources`, and mark a feed `broken` after 5 consecutive failures. Done when two back-to-back runs create zero duplicate listings.
- [ ] **9. Show-day status checker**

  On a show’s date, re-check its source pages every 2 hours and update `show_status` and `last_checked_at`. Done when a page changed to “canceled” shows as canceled in `public_shows` within one cycle.

  *Status, Dec 22, 2026: Built; passes with a stand-in for Claude. Waiting on a key to check a real page.*
- [x] **10. Nominations**

  `POST /nominations` (Google sign-in, address, notes, optional photo). Done when an approved nomination becomes a listing on the right block pin.
- [x] **11. Opt-out**

  Google sign-in, or an emailed one-time link (token stored hashed), then `POST /opt-out` writes the blocklist row and hides all listings at that address right away. Done when a scraper re-run after opt-out creates zero listings and `items_blocked` goes up.
- [x] **12. Claims and reports**

  `POST /claims` (Google sign-in + photo) and `POST /reports` (one per viewer per listing). Done when an approved claim relists a house and a privacy report hides it immediately.
- [x] **13. Public API**

  `GET /regions`, `GET /pins?season=&bbox=`, `GET /shows?season=`, rate-limited, reading only the public views. Done when an automated test confirms no house endpoint returns `address_raw` or a per-house coordinate.
- [x] **14. Admin page**

  A web admin page behind Google OAuth, limited to `admin_users`. Queues: source candidates, low-confidence listings, nominations, claims and reports; plus region activation and the Claude budget per season. Done when every queue can be cleared from the page without database access.

## Out of scope and open questions

Out of scope: the PWA map frontend (Work Order 002), native store apps, user accounts beyond Google sign-in, and anything outside the US.

Early-test caps, stored in the `settings` table; each job stops for the month when one is hit:

| Cap | Value |
| --- | --- |
| Brave Search queries | 1,000 a month |
| Claude spend | $10 a month |
| Claude tokens per job run | 200,000 |
| Discovery queries per region per season | 25 |

- [x] Confirm odaycontracting.com is still verified in Resend, or add a subdomain such as mail.odaycontracting.com for Holiday Map.
