# Holiday Map — Work Order 001: Backend & Data Layer

Dec 20, 2026 · @Brant

## Summary and scope

Work Order 001 delivers the backend for Holiday Map: a Postgres + PostGIS database on Railway, an ingest pipeline (scrapers + nominations), and a read-only public API that serves one pin per street. The frontend (PWA map) is Work Order 002.

- Repo: [rrstone06/holidayMap](https://github.com/rrstone06/holidayMap) (empty as of today)
- Hosting: Railway (Postgres, API service, cron scrapers)
- Region at launch: Wake County, NC
- Seasons: Christmas, Halloween, July 4th (public shows only)

## Decisions locked

| Decision | Rule |
| --- | --- |
| Pin placement | Houses: one pin per block (the street segment between two intersections), at the block’s midpoint. The pin shows the street name and a display count. Short blocks and cul-de-sacs keep their own pin; they are not merged. No house numbers in any public output. |
| Venues (public shows) | Exact pin and address; these are public places. |
| Address storage | Full address and exact point stored server-side only, for dedupe and opt-out matching. |
| Opt-out | Sign in with Google to verify the email; homeowners without a Google account get an emailed one-time link instead. A confirmed opt-out blocks the normalized address in every season, permanently. No phone numbers collected. |
| Re-listing | A homeowner claim (email + photo), reviewed manually, lifts the block. |
| July 4th | Permitted public shows only. No private or backyard fireworks. |
| Scrape sources | Local news articles, town and parks-and-rec pages, event calendars, official town social accounts. No Facebook, Instagram, Nextdoor or Reddit scraping. Reddit closed new API access on Oct 31, 2026; instead, a manual seasonal thread on r/raleigh links to the nomination form. |
| Client | PWA first. Native store apps only after a season shows demand. Stack: Python 3.12 + FastAPI. AI: Claude API. Auth: Google OAuth for submitters, opt-outs, claims and the admin page. |

## Data model

The schema is `db/schema.sql` (Postgres 16 + PostGIS, 29 statements, syntax-checked). Places persist across seasons; each season gets its own listing row.

| Table / view | Holds | Public? |
| --- | --- | --- |
| `events` | One row per season per year, `is_active` flag | No |
| `street_blocks` | Street segment between intersections (TIGER/Line), house-number range, midpoint pin | Via view |
| `places` | House or venue, normalized address, exact point | No |
| `listings` | A place in one event: house fields (hours, music, candy) or show fields (start, rain date, status, viewing, parking) | Via view |
| `sources` | URL, short excerpt, LLM confidence per listing | No |
| `nominations` | User submissions, review state | No |
| `opt_outs` | Normalized address, Google-verified email and account id | No |
| `claims` | Homeowner re-list requests, review state | No |
| `scrape_runs` | Per-run counts, blocked hits, errors | No |
| `public_block_pins` | One row per block per season: street name, block midpoint, display count, verified count, flags | Yes |
| `public_shows` | Public shows with venue, exact point, times, status | Yes |

Privacy rules enforced in the database:

- A trigger on `listings` rejects any insert or update for a place whose address has a confirmed opt-out.
- Both public views exclude opted-out and hidden listings and inactive events.
- `public_block_pins` exposes no address and no per-house coordinate.

## Tasks

Eleven tasks in build order; each closes when its acceptance check passes.

- [ ] **1. Repo scaffold**

  Folders `db/`, `api/`, `scrapers/`, `shared/`; Python 3.12, FastAPI, `.env.example`, README. Done when `make dev` starts the API against a local PostGIS container.
- [ ] **2. Railway setup**

  Project with PostGIS Postgres, `api` service, `scrapers` cron service; `db/schema.sql` applied on deploy. Done when the API’s `/health` returns 200 on Railway and all 29 statements are applied.
- [ ] **3. Address normalization and street pins**

  Normalize addresses (usaddress), geocode (Census Geocoder, Nominatim fallback), and match each address to its block in `street_blocks` (Wake County TIGER/Line address-range edges) by street name and house number. Done when 20 test Raleigh addresses in mixed formats dedupe to the right `places` and `street_blocks` rows.
- [ ] **4. Claude extraction**

  Use the Claude API (a Haiku-class model, structured JSON output) to turn a post or article into address or street, city, season, description, confidence. Done when items under 0.6 confidence land in review and never publish on their own.
- [ ] **5. Scrapers**

  News RSS (WRAL, N&O, ABC11, Axios Raleigh), town and parks-and-rec calendars for the 12 Wake municipalities. Respect robots.txt, idempotent re-runs, one `scrape_runs` row per run. Done when two back-to-back runs create zero duplicate listings.
- [ ] **6. Show-day status checker**

  On a show’s date, re-check its source pages every 2 hours and update `show_status` and `last_checked_at`. Done when a page changed to “canceled” shows as canceled in `public_shows` within one cycle.
- [ ] **7. Nominations**

  `POST /nominations` (address, notes, optional photo, optional email), queued for review. Done when an approved nomination becomes an `unverified` listing on the right block pin.
- [ ] **8. Opt-out**

  The homeowner signs in with Google (or confirms an emailed one-time link, token stored hashed), enters the address, and `POST /opt-out` writes the blocklist row (email + Google account id) and hides all listings at that address right away. Done when a scraper re-run after opt-out creates zero listings and `items_blocked` goes up.
- [ ] **9. Claims**

  `POST /claims` (Google sign-in + photo), reviewed on the admin page; approval removes the opt-out and marks listings `claimed`. Done when a claimed house reappears on its block pin.
- [ ] **10. Public API**

  `GET /pins?season=&bbox=`, `GET /shows?season=`, rate-limited, reading only the two public views. Done when an automated test confirms no house endpoint returns `address_raw` or a per-house coordinate.
- [ ] **11. Admin page**

  A web admin page behind Google OAuth, limited to emails in `admin_users`. It approves or rejects nominations, claims and low-confidence extractions, and hides listings. Done when every review queue can be cleared from the page without database access.

## Out of scope and open questions

Out of scope: the PWA map frontend (Work Order 002), native store apps, accounts, and any area outside Wake County.

- [ ] Who posts the seasonal r/raleigh nomination thread, and does r/raleigh moderation allow it?
- [ ] Email provider for the opt-out fallback link (Resend or Postmark)?
- [ ] Claude API cost cap per season for extraction?
