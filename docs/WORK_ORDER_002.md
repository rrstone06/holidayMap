# Holiday Map — Work Order 002: Backend to Launch

Dec 22, 2026 · @Brant

## Summary

Work Order 002 takes Holiday Map from a mostly built backend to a public launch. The first live season is July 4th, 2027 (public shows only, a low-risk soft launch), followed by the full launch for Halloween on Oct 1, 2027, then Christmas from Nov 20. It covers the rest of the backend, the PWA map, operations, Google publishing and launch checks.

- Repo: [rrstone06/holidayMap](https://github.com/rrstone06/holidayMap), working branch `claude/dreamy-goldberg-ap2lti`
- Live domain: `https://map.odaycontracting.com`
- Launch regions: Triangle, Triad, Charlotte

## Current state

The backend branch has 11 of 14 Work Order 001 tasks done; the three left all need live API calls, and none of the R1 to R11 revisions has started.

| Work | Status |
| --- | --- |
| 001 tasks 1–4, 6, 8, 10–14 (scaffold, Railway, regions, scheduler, block pins, scrapers, nominations, opt-out, claims and reports, public API, admin page) | Done |
| 001 task 5: source discovery | Open, needs a live Triangle run |
| 001 task 7: Claude extraction | Open, needs live Claude calls |
| 001 task 9: show-day status checker | Open, needs a live show page |
| 001-R1 R1–R11 (public pages, callback, photos, time zones, source approval, multi-show venues, report rules) | Not started |
| Railway services: api, discovery, scrape, show-status, season-scheduler, postgis | Deployed from the working branch |
| Domain and certificate | Live |
| Google OAuth | Testing mode; not yet published |

## Milestones

| Milestone | Dates (proposed) |
| --- | --- |
| Finish backend (A) | Jan 4 – Jan 31, 2027 |
| Build the PWA (B) | Feb 1 – Mar 31, 2027 |
| Ops and dry run (C, D2, D3) | Apr 1 – Apr 30, 2027 |
| July 4th discovery starts | May 11, 2027 |
| Source review (D4) | May 11 – May 31, 2027 |
| Closed beta (D5) | Jun 7 – Jun 21, 2027 |
| **July 4th soft launch (D6)** | **Jun 25 – Jul 6, 2027** |
| Halloween launch (D8) | Oct 1 – Nov 1, 2027 |
| Christmas season (D8) | Nov 20, 2027 – Jan 6, 2028 |

Proposed plan, Jan 2027 to Jan 2028\
Finish backend (A)\
Build the PWA (B)\
Ops and dry run (C, D2, D3)\
July 4th discovery starts\
Source review (D4)\
Closed beta (D5)\
July 4th soft launch (D6)\
Halloween launch (D8)\
Christmas season (D8)

The hard dates are the season windows; July 4th discovery starts 45 days before the window opens, so backend, PWA and ops work must finish by the end of April. Everything before May is a proposed pace and can slide inside that limit.

## Tasks

Twenty-five tasks in four groups. Owner is Code unless marked Brant.

### A. Finish the backend

- [ ] **A1. Close 001 tasks 5, 7 and 9** with live keys. Done when a Triangle discovery run yields 10 or more candidate feeds, extraction logs Claude spend to `job_runs`, and a canceled show page flips `show_status` within one cycle.
- [ ] **A2. Revisions R1–R11** from Work Order 001-R1. Done when every R task’s check passes.
- [ ] **A3. Merge to `main`** and point every Railway service at `main`. Done when a push to `main` deploys and the working branch is deleted.
- [ ] **A4. Staging environment.** A Railway `staging` environment with its own database, deploying from a `staging` branch. Done when a change can be tested there without touching production.

### B. Frontend PWA

- [ ] **B1. Map page.** Full-screen map (MapLibre GL with free OpenStreetMap tiles), season switcher, block pins with display counts, show pins with time and status. Reads only `/pins`, `/shows`, `/regions`. Done when it loads in under 3 seconds on a phone over 4G.
- [ ] **B2. Pin detail.** Tap a block: street name, display count, music or candy flags, last checked. Tap a show: time, rain date, status, viewing and parking notes. Done when no house address or house coordinate appears anywhere in the page or its network calls.
- [ ] **B3. Near me and directions.** Browser location (asked, never required) to center the map; a Directions button opens the phone’s maps app to the block midpoint or venue. Done on iPhone Safari and Android Chrome.
- [ ] **B4. Route builder.** Pick up to 10 pins, get them ordered into a driving loop, open in Google or Apple Maps. Done when a 10-stop route opens with stops in order.
- [ ] **B5. Nominate, report, opt out, claim.** Mobile forms for each flow, Google sign-in where the backend needs it. Done when each flow works end to end on a phone.
- [ ] **B6. Install and offline.** Web app manifest, icons, service worker that caches the shell and last-loaded pins. Done when it installs to the home screen and shows cached pins with no signal.
- [ ] **B7. Accessibility.** Pins reachable by keyboard, a list view of nearby pins for screen readers, 4.5:1 contrast. Done when an automated accessibility check reports no serious issues.

### C. Operations

- [ ] **C1. Daily database backups** on the `postgis` service, kept 7 days. Done when a restore to staging succeeds once.
- [ ] **C2. Uptime and error alerts.** Railway monitor on `/health`, job failures emailed to Brant. Done when a forced failure sends an email.
- [ ] **C3. Rate limits and abuse.** Per-IP limits on submit, report and opt-out endpoints; CAPTCHA (Cloudflare Turnstile) on anonymous forms. Done when 50 rapid reports from one IP are refused.
- [ ] **C4. Remove the temporary Railway domain** from the Google client and Branding once everything runs on `map.odaycontracting.com` (Brant).
- [ ] **C5. Resend deliverability.** Confirm the domain is Verified in Resend, add any missing SPF or return-path records in Cloudflare (Brant). Done when an opt-out email lands in a Gmail inbox, not spam.
- [ ] **C6. Cost watch.** Admin page shows month-to-date Railway, Claude and Brave spend against caps. Done when the numbers match each provider’s dashboard.

### D. Launch

- [ ] **D1. Google publish** (Brant): app name Holiday Map, terms link, then Audience → Publish. Done when a non-test Google account can sign in.
- [ ] **D2. Privacy test pass.** Automated test plus a manual check that no public response or page leaks a house address. Done when both pass on production.
- [ ] **D3. Season dry run on staging.** Fake the clock through a full season: scheduler creates events, discovery runs, scrapes publish, a show is canceled, the season ends and pins disappear. Done when every step happens on its own.
- [ ] **D4. Source review for July 4th** (Brant): approve or reject every discovered source on the admin page in May.
- [ ] **D5. Closed beta.** 10 to 20 friends use the map and report problems for 2 weeks before July 4th. Done when no open bug blocks a core flow.
- [ ] **D6. July 4th soft launch.** Shows only, all three regions. Done when the map serves the season with no privacy issue.
- [ ] **D7. Retro and fixes** before Halloween: what discovery found, false listings, opt-outs, costs. Raise spend caps only if the numbers justify it.
- [ ] **D8. Halloween and Christmas launch.** House displays go live Oct 1 and Nov 20. Done when both seasons run without manual setup.

## Owners and open questions

Code builds A, B, C1–C3, C6, D2 and D3; Brant owns C4, C5, D1, D4, D5 and the launch calls.

- [ ] Does the frontend live in the same repo and Railway service as the API (one domain, simplest), or a separate static service? Recommended: same repo, served by the API at `/`.
- [ ] Is a July 4th shows-only soft launch the right first season, or wait for Halloween?
- [ ] Who are the 10 to 20 closed-beta testers, and do they get added as Google test users before publishing?
- [ ] What spend caps apply once real traffic starts (current: Brave 1,000 queries and Claude $10 a month)?
