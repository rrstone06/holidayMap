# Holiday Map

A yearly map of decorated houses (Christmas, Halloween) and public July 4th fireworks shows.
House locations are shown only as one pin per block; homeowners can opt out permanently.

- Spec: [`docs/WORK_ORDER_001.md`](docs/WORK_ORDER_001.md)
- Launch regions: Triangle, Triad, Charlotte (NC)

## Run it locally

Needs Python 3.12 and Docker.

```sh
cp .env.example .env     # add keys as you get them; the API starts without them
make dev                 # PostGIS container, migrations, API on http://localhost:8000
make test                # each test uses its own throwaway database
make job NAME=scrape     # season_scheduler | discovery | scrape | show_status
```

The first `make job NAME=season_scheduler` loads street blocks for the launch counties from the Census. Every US county is in
`db/counties.csv`, grouped into areas; the admin page switches states, areas and counties on and off, and `jobs/discovery.py`
and `jobs/scrape.py` work county by county.

## Layout

| Path | What it holds |
| --- | --- |
| `db/` | `schema.sql`, numbered `migrations/`, `seed.sql`, `smoke_test.sql` |
| `api/` | `public.py` (read-only map data), `submit.py` (nominations, opt-outs, claims, reports), `admin.py` |
| `jobs/` | One module per cron job |
| `shared/` | Addresses, geocoding, listings and opt-outs, page fetching, Claude and Brave clients, spend caps |

## API

| Endpoint | Sign-in | Notes |
| --- | --- | --- |
| `GET /regions` | | Regions with something to show, with a bounding box |
| `GET /pins?season=&bbox=west,south,east,north` | | One pin per block, 5,000 at most (`truncated` says if there were more) |
| `GET /shows?season=` | | Public shows with venue address |
| `POST /nominations` | Google | Form: `season`, `address`, `notes`, `photo` |
| `POST /opt-out` | Google | JSON: `address`. Takes effect immediately |
| `POST /opt-out/link` | | JSON: `address`, `email`. Sends a one-time link, valid 48 hours |
| `POST /claims` | Google | Form: `address`, `photo` |
| `POST /reports` | Optional | JSON: `reason`, and `show_id`, `block_id` or `address`. A signed-in privacy report hides the listing at once; other reports need three |
| `GET /`, `/privacy`, `/terms`, `/opt-out` | | Web pages; `/opt-out` works with Google or an emailed link |
| `GET /attractions?season=` | | Ticketed venues; featured ones first and labelled |
| `POST /stats` | | Adds one to a daily total; keeps nothing about the visitor |
| `GET /nominate` | Google | The nomination form for visitors |
| `GET /town` | Google, a town's own email domain | A town claims and edits its public shows |
| `GET /admin/sponsors` | Google, `admin_users` | Attractions, sponsorships, towns, sponsor reports |
| `GET /admin` | Google, `admin_users` | Every review queue, regions and spend |

"Google" means a Google ID token in `Authorization: Bearer <token>`. Pages served here sign in through `/auth/callback`,
which must be registered with Google for every `PUBLIC_URL`.

## How the privacy rules are enforced

- `/regions`, `/pins`, `/shows` and `/attractions` run as the Postgres role `hm_public`, which can read only the public views.
  Postgres refuses the query if one ever touches a table. `tests/test_api.py` checks this and the responses.
- A database trigger rejects a `public_show` listing on a house, which would otherwise publish its address.
- An opt-out blocks the address as typed and as the geocoder spells it. If the geocoder is down, the typed
  spelling is blocked at once and the season scheduler adds the other one.
- Upholding a privacy report on the admin page writes a permanent `admin` opt-out for the address.
- Photos are re-encoded without EXIF or GPS and kept in a private bucket. Admins see them through links that last 5 minutes.
- Photos and reports are deleted 30 days after their season (`shared/retention.py`). Keep it and the privacy page in step.
- Changing `shared/address.py` changes the keys opt-outs match on. Migrate `opt_outs` and `places` with it.

## Railway

Every service builds the `Dockerfile` from this repo and gets the same variables (see `.env.example`).

| Service | Start command | Cron (UTC) |
| --- | --- | --- |
| `api` | image default; pre-deploy `python -m shared.migrate && python -m shared.preflight`; health check `/health`; one replica | |
| `season-scheduler` | `python -m jobs.season_scheduler` | `15 9 * * *` |
| `discovery` | `python -m jobs.discovery` | `45 10 * * *` |
| `scrape` | `python -m jobs.scrape` | `20 */6 * * *` |
| `show-status` | `python -m jobs.show_status` | `5 */2 * * *` |

`shared.preflight` logs whether the photo bucket, Resend domain and Google settings work. It never blocks a deploy.
Photos use the Railway bucket `photos`, referenced as `${{photos.ENDPOINT}}` and so on.

Jobs check the season windows themselves, by each region's own time zone, and exit in seconds when nothing is due. Keep `api` at one replica: its
rate limits are counted in memory.
