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

The first `make job NAME=season_scheduler` loads street blocks for the launch regions from the Census.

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
| `POST /reports` | | JSON: `reason`, and `show_id`, `block_id` or `address` |
| `GET /admin` | Google, `admin_users` | Every review queue, regions and spend |

"Google" means a Google ID token in `Authorization: Bearer <token>`.

## How the privacy rules are enforced

- `/regions`, `/pins` and `/shows` run as the Postgres role `hm_public`, which can read only the public views.
  Postgres refuses the query if one ever touches a table. `tests/test_api.py` checks this and the responses.
- A database trigger rejects a `public_show` listing on a house, which would otherwise publish its address.
- An opt-out blocks the address as typed and as the geocoder spells it. If the geocoder is down, the typed
  spelling is blocked at once and the season scheduler adds the other one.
- Changing `shared/address.py` changes the keys opt-outs match on. Migrate `opt_outs` and `places` with it.

## Railway

Every service builds the `Dockerfile` from this repo and gets the same variables (see `.env.example`).

| Service | Start command | Cron (UTC) |
| --- | --- | --- |
| `api` | image default; pre-deploy `python -m shared.migrate`; health check `/health`; one replica | |
| `season-scheduler` | `python -m jobs.season_scheduler` | `15 9 * * *` |
| `discovery` | `python -m jobs.discovery` | `45 10 * * *` |
| `scrape` | `python -m jobs.scrape` | `20 */6 * * *` |
| `show-status` | `python -m jobs.show_status` | `5 */2 * * *` |

Jobs check the season windows themselves and exit in seconds when nothing is due. Keep `api` at one replica: its
rate limits are counted in memory.
