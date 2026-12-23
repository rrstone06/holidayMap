"""States, areas and counties: what is switched on, and loading their streets. db/counties.csv lists every county."""
import csv
import logging
from pathlib import Path

import httpx

from shared import config, tiger
from shared.runs import job_run

log = logging.getLogger("areas")
COUNTIES = Path(__file__).resolve().parent.parent / "db" / "counties.csv"


def seed(conn) -> None:
    """Once: every US county, tied to the regions that already exist."""
    if conn.execute("SELECT 1 FROM counties LIMIT 1").fetchone():
        return
    with COUNTIES.open() as f, conn.cursor() as cur, cur.copy("COPY counties (fips, state, name, area, tz) FROM STDIN") as copy:
        for row in list(csv.reader(f))[1:]:
            copy.write_row(row)
    conn.execute("""UPDATE counties c SET region_id = r.id, area = r.name, tz = r.tz, is_on = r.is_active,
                                          blocks_loaded_at = r.blocks_loaded_at,
                                          block_count = (SELECT count(*) FROM street_blocks b WHERE b.county_fips = c.fips)
                    FROM regions r WHERE c.fips = ANY(r.county_fips)""")


def switch(conn, fips: list[str], on: bool) -> None:
    """Counties whose streets are loaded join their region at once; the others when load_pending gets to them."""
    with conn.transaction():
        conn.execute("SELECT 1 FROM counties WHERE fips = ANY(%s) ORDER BY fips FOR UPDATE", (fips,))
        if on:
            conn.execute("""INSERT INTO regions (name, state, county_fips, tz)
                            SELECT DISTINCT ON (area, state) area, state, '{}'::text[], tz FROM counties WHERE fips = ANY(%s)
                            ON CONFLICT (name, state) DO NOTHING""", (fips,))
        conn.execute("""UPDATE counties c SET is_on = %s, load_error = NULL,
                            region_id = COALESCE(c.region_id,
                                                 (SELECT id FROM regions r WHERE r.name = c.area AND r.state = c.state))
                        WHERE fips = ANY(%s)""", (on, fips))
        _sync(conn)


def _sync(conn) -> None:
    conn.execute("""UPDATE regions r SET county_fips = x.fips, is_active = x.fips <> '{}',
                                         blocks_loaded_at = COALESCE(r.blocks_loaded_at, CASE WHEN x.fips <> '{}' THEN now() END)
                    FROM (SELECT region_id, COALESCE(array_agg(fips ORDER BY fips)
                                 FILTER (WHERE is_on AND blocks_loaded_at IS NOT NULL), '{}') AS fips
                          FROM counties WHERE region_id IS NOT NULL GROUP BY region_id) x
                    WHERE x.region_id = r.id AND (r.county_fips <> x.fips OR r.is_active <> (x.fips <> '{}'))""")


def load_pending(conn, client: httpx.Client | None = None) -> None:
    """One county at a time, so each appears as soon as it is ready and a stopped run loses at most one."""
    client = client or httpx.Client(timeout=300, follow_redirects=True, headers={"User-Agent": config.USER_AGENT})
    places: dict[str, bytes] = {}
    tried: list[str] = []
    while True:
        county = conn.execute("""SELECT * FROM counties WHERE is_on AND blocks_loaded_at IS NULL AND NOT fips = ANY(%s)
                                 ORDER BY load_error IS NOT NULL, state, area, fips LIMIT 1""", (tried,)).fetchone()
        if not county:
            return
        tried.append(county["fips"])
        try:
            with job_run(conn, "county_load", region_id=county["region_id"], county=county["fips"]) as r:
                if county["state"] not in places:
                    places = {county["state"]: tiger.places_file(client, county["fips"][:2])}
                n = tiger.load_county(conn, client, county["fips"], places[county["state"]], county["name"])
                r.add(items_new=n)
            with conn.transaction():
                conn.execute("UPDATE counties SET blocks_loaded_at = now(), block_count = %s, load_error = NULL WHERE fips = %s",
                             (n, county["fips"]))
                _sync(conn)
        except Exception as e:
            log.exception("%s, %s failed to load", county["name"], county["state"])
            conn.execute("UPDATE counties SET load_error = %s WHERE fips = %s",
                         (f"{type(e).__name__}: {e}"[:300], county["fips"]))
