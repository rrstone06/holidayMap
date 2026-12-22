"""Load Census TIGER/Line ADDRFEAT blocks for a region's counties into street_blocks."""
import io
import logging
import re
import tempfile
import zipfile

import httpx
import shapefile
from shapely.geometry import LineString, Point, shape
from shapely.strtree import STRtree

from shared import config, db
from shared.address import norm_street

log = logging.getLogger("tiger")
COUNTY_NAMES = "https://www2.census.gov/geo/docs/reference/codes2020/national_county2020.txt"
ROUTE = re.compile(r"\b(Hwy|Rte|Rd [0-9]|I-|US |State )", re.I)


def base_url() -> str:
    year = config.get("TIGER_YEAR", "2025")
    return f"https://www2.census.gov/geo/tiger/TIGER{year}", year


def _download(client: httpx.Client, url: str) -> bytes:
    resp = client.get(url)
    resp.raise_for_status()
    return resp.content


def read_shapefile(data: bytes):
    """Yields (record dict, shape)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z, tempfile.TemporaryDirectory() as tmp:
        base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
        for ext in (".shp", ".dbf", ".shx"):
            z.extract(base + ext, tmp)
        with shapefile.Reader(f"{tmp}/{base}", encoding="utf-8", encodingErrors="replace") as reader:
            for sr in reader.iterShapeRecords():
                yield sr.record.as_dict(), sr.shape


class Cities:
    """City for a point: the Census place it falls in, else the county name."""

    def __init__(self, place_zip: bytes, county_name: str):
        rows = [(rec["NAME"], shape(shp.__geo_interface__)) for rec, shp in read_shapefile(place_zip)]
        self.names = [r[0] for r in rows]
        self.tree = STRtree([r[1] for r in rows])
        self.county_name = county_name

    def at(self, point: Point) -> str:
        hits = self.tree.query(point, predicate="within")
        return self.names[hits[0]] if len(hits) else self.county_name


def blocks(addrfeat_zip: bytes, cities: Cities) -> dict[int, dict]:
    """One row per TIGER line. Lines listed more than once (alternate names, split ranges) are merged."""
    out: dict[int, dict] = {}
    for rec, shp in read_shapefile(addrfeat_zip):
        name = (rec["FULLNAME"] or "").strip()
        points = shp.points[: shp.parts[1]] if len(shp.parts) > 1 else shp.points
        if not name or len(points) < 2:
            continue
        numbers = [int(m.group()) for f in ("LFROMHN", "LTOHN", "RFROMHN", "RTOHN")
                   if (m := re.fullmatch(r"\d{1,8}", str(rec[f] or "").strip()))]
        row = out.get(rec["TLID"])
        if row is None:
            line = LineString([p[:2] for p in points])
            out[rec["TLID"]] = {"name": name, "numbers": numbers, "wkt": line.wkt,
                                "city": cities.at(line.interpolate(0.5, normalized=True))}
        else:
            row["numbers"] += numbers
            if ROUTE.search(row["name"]) and not ROUTE.search(name):
                row["name"] = name  # 'Glenwood Ave' beats 'US Hwy 70'
    return out


def load_county(conn, client: httpx.Client, fips: str, place_zip: bytes, county_name: str) -> int:
    root, year = base_url()
    data = _download(client, f"{root}/ADDRFEAT/tl_{year}_{fips}_addrfeat.zip")
    rows = blocks(data, Cities(place_zip, county_name))
    with conn.transaction():
        conn.execute("""CREATE TEMP TABLE tiger_in (tlid BIGINT, name_norm TEXT, display_name TEXT, city TEXT,
                            addr_from INT, addr_to INT, wkt TEXT) ON COMMIT DROP""")
        with conn.cursor().copy("COPY tiger_in FROM STDIN") as copy:
            for tlid, r in rows.items():
                nums = r["numbers"]
                copy.write_row((tlid, norm_street(r["name"]), r["name"], r["city"],
                                min(nums, default=None), max(nums, default=None), r["wkt"]))
        conn.execute("""
            INSERT INTO street_blocks (tlid, county_fips, name_norm, display_name, city, addr_from, addr_to, geom_line)
            SELECT tlid, %s, name_norm, display_name, city, addr_from, addr_to, ST_GeogFromText(wkt) FROM tiger_in
            ON CONFLICT (tlid) DO UPDATE SET name_norm = EXCLUDED.name_norm, display_name = EXCLUDED.display_name,
                city = EXCLUDED.city, addr_from = EXCLUDED.addr_from, addr_to = EXCLUDED.addr_to,
                geom_line = EXCLUDED.geom_line""", (fips,))
    log.info("county %s: %s blocks", fips, len(rows))
    return len(rows)


def county_names(client: httpx.Client) -> dict[str, str]:
    lines = _download(client, COUNTY_NAMES).decode("utf-8", "replace").splitlines()
    return {f[1] + f[2]: f[4] for line in lines[1:] if len(f := line.split("|")) > 4}


def load_region(conn, region_id: int, client: httpx.Client | None = None) -> int:
    """Loads every county, then switches the region on. Safe to repeat."""
    with db.advisory_lock(conn, f"region_load:{region_id}") as got:
        if not got:
            return 0
        region = conn.execute("SELECT * FROM regions WHERE id = %s", (region_id,)).fetchone()
        client = client or httpx.Client(timeout=300, follow_redirects=True,
                                        headers={"User-Agent": config.USER_AGENT})
        try:
            root, year = base_url()
            names = county_names(client)
            places: dict[str, bytes] = {}
            total = 0
            for fips in region["county_fips"]:
                if fips not in names:
                    raise ValueError(f"unknown county FIPS {fips}")
                state = fips[:2]
                if state not in places:
                    places[state] = _download(client, f"{root}/PLACE/tl_{year}_{state}_place.zip")
                total += load_county(conn, client, fips, places[state], names[fips])
        except Exception as e:
            conn.execute("UPDATE regions SET load_error = %s WHERE id = %s",
                         (f"{type(e).__name__}: {e}"[:500], region_id))
            raise
        conn.execute("""UPDATE regions SET is_active = TRUE, blocks_loaded_at = now(), load_requested_at = NULL,
                            load_error = NULL WHERE id = %s""", (region_id,))
        return total
