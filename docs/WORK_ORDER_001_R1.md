# Holiday Map — Work Order 001-R1: Revisions

Dec 22, 2026 · @Brant

## Summary

Revision 1 adds the public pages and domain setup Google needs before the app can leave Testing mode. It extends [Work Order 001](https://github.com/rrstone06/holidayMap/blob/main/docs/WORK_ORDER_001.md) and changes none of its 14 tasks. Live domain: `https://map.odaycontracting.com` (Railway custom domain on the `api` service, DNS on Cloudflare).

## Revision tasks

- [x] **R1. Privacy policy page**

  `GET /privacy`, plain HTML served by the API. Covers: what is collected (scraped public posts and articles, nominations, Google email for sign-in, hashed reporter fingerprint); that houses show only as one pin per block, never an address; how to opt out (link to the opt-out flow) and that opt-outs are permanent across all seasons; how long data is kept; contact email brantoday2@gmail.com. Done when the page loads at `https://map.odaycontracting.com/privacy` with no sign-in.
- [x] **R2. Terms page**

  `GET /terms`: the map is informational, listings may be wrong, respect private property and do not trespass, no warranty, July 4th shows are as published by their organizers. Done when it loads at `/terms`.
- [x] **R3. Home page**

  `GET /` returns a simple landing page (what Holiday Map is, links to privacy, terms and opt-out) until the PWA from the frontend work order replaces it. Done when it loads at the domain root.
- [ ] **R4. Auth callback path**

  Google sign-in must redirect to `/auth/callback`, built from `PUBLIC_URL`. Registered redirect URIs: `http://localhost:8000/auth/callback`, `https://api-production-829bbd5b.up.railway.app/auth/callback`, `https://map.odaycontracting.com/auth/callback`. Done when sign-in works on the custom domain.
- [ ] **R5. Google publish checklist (owner: Brant)**

  After R1 to R3 are live: in Google Auth Platform → Branding set app name `Holiday Map`, home page `https://map.odaycontracting.com`, privacy `/privacy`, terms `/terms`, authorized domain `odaycontracting.com`; then Audience → Publish app. No logo, to avoid a verification review.

## Decisions from the developer questions

These settle the developer questions doc. Items marked default keep Claude Code’s proposed default; R6 to R11 change the build.

| # | Question | Decision |
| --- | --- | --- |
| 1 | `GET /regions` view | Default: add `public_regions` (name, state, counts only) |
| 2 | Reporting a house | Default: pick the block, type the address if the block has several displays |
| 3 | Photo storage | R6 |
| 4 | July 4th nominations | Default: no, Christmas and Halloween only |
| 5 | Season clock | R7 |
| 6 | Source auto-approval | R8 |
| 7 | Several shows per venue | R9 |
| 8 | Pin label outside city limits | Default: county name |
| Risk | Anyone can opt out any address | Accepted; a claim restores it |
| Risk | Anonymous privacy report hides a listing | R10 |
| Risk | Privacy report lasts one season | R11 |
| Risk | Single-display blocks | Accepted; short blocks stay |

- [x] **R6. Photos in a Railway bucket**

  Nomination and claim photos go to a private Railway storage bucket, not Postgres. Strip EXIF (including GPS) on upload, cap at 5 MB, store only the object key in `photo_url`, serve to admins through short-lived signed URLs. Done when an uploaded photo has no GPS data and has no public URL.
- [x] **R7. Region time zones**

  Migration adds `regions.tz` (IANA, default `America/New_York`; all three launch regions use it). `live_events` and the season scheduler compare dates in each region’s zone; show times are stored as `timestamptz` and shown in the region’s zone. Done when a test region in `America/Los_Angeles` stays live 3 hours after an Eastern one ends.
- [x] **R8. Manual source approval, season 1**

  Every discovered source lands as `candidate`; none auto-activates. Add `settings.source_auto_approve = 'false'`; the 0.85 rule from the questions doc applies only when it is set to true. Done when a discovery run creates only candidates.
- [x] **R9. Several shows per venue**

  Migration replaces `UNIQUE (place_id, event_id)` on `listings` with two partial unique indexes: one on `(place_id, event_id)` where `kind = 'house_display'`, one on `(place_id, event_id, starts_at)` where `kind = 'public_show'`. Done when a park can hold a July 3 and a July 4 show in the same season.
- [x] **R10. Signed-in privacy reports**

  A privacy report hides a listing immediately only when the reporter signed in with Google (store `reporter_google_sub`). An anonymous privacy report counts toward the 3-report threshold like any other reason. Done when an anonymous privacy report alone leaves the listing visible.
- [x] **R11. Upheld privacy report blocks permanently**

  Migration adds `opt_outs.source` (`homeowner` or `admin`) and allows an admin row with no Google id or token. Upholding a privacy report on the admin page writes an `admin` opt-out for the address. Done when an upheld report blocks the address in the next season’s scrape.
