"""Census batch geocoder, and matching an address to its street block."""
import csv
import io
import re
from dataclasses import dataclass

import httpx

from shared import address, config

URL = "https://geocoding.geo.census.gov/geocoder/geographies/addressbatch"
BATCH = 1000


class GeocoderDown(Exception):
    """Temporary failure. Never treat it as 'no match': a wrong key could slip past an opt-out."""


@dataclass(frozen=True)
class Match:
    address: address.Address
    lat: float
    lng: float
    tlid: int | None
    county_fips: str


@dataclass(frozen=True)
class Resolved:
    typed: address.Address
    match: Match | None

    @property
    def best(self) -> address.Address:
        return self.match.address if self.match else self.typed

    @property
    def key(self) -> str:
        return self.best.key

    @property
    def keys(self) -> list[str]:
        """Every spelling that must be checked against, or added to, the blocklist."""
        return sorted({self.key, self.typed.key})

    @property
    def fuzzy(self) -> bool:
        return self.match is None or self.match.address.street != self.typed.street


def _same_house(typed: address.Address, found: address.Address) -> bool:
    """The geocoder may answer '1 E Edenton St' with '1 W Edenton St'. That is someone else's home."""
    a, b = address.directions(typed.street), address.directions(found.street)
    return found.number == typed.number and not (a and b and a != b)


def _parse_rows(text: str) -> dict[int, Match]:
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 10 or row[2] != "Match":
            continue
        found = address.from_matched(row[4])
        lng, _, lat = row[5].partition(",")
        if found and lat:
            tlid = int(row[6]) if row[6].isdigit() else None
            out[int(row[0])] = Match(found, float(lat), float(lng), tlid, row[8].zfill(2) + row[9].zfill(3))
    return out


def _client() -> httpx.Client:
    return httpx.Client(timeout=60, headers={"User-Agent": config.USER_AGENT})


def geocode(addresses: list[address.Address]) -> list[Resolved]:
    with _client() as client:
        return _geocode(addresses, client)


def _geocode(addresses: list[address.Address], client: httpx.Client) -> list[Resolved]:
    results = []
    for start in range(0, len(addresses), BATCH):
        chunk = addresses[start:start + BATCH]
        buf = io.StringIO()
        writer = csv.writer(buf)
        for i, a in enumerate(chunk):
            writer.writerow([i, a.line, a.city, a.state, a.zip])
        try:
            resp = client.post(URL, data={"benchmark": "Public_AR_Current", "vintage": "Current_Current"},
                               files={"addressFile": ("addresses.csv", buf.getvalue(), "text/csv")})
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise GeocoderDown(f"Census geocoder: {type(e).__name__}") from e
        # Every input row is echoed back; anything else is an error page with status 200.
        if len(re.findall(r'^"?\d+"?,', resp.text, re.M)) < len(chunk):
            raise GeocoderDown("Census geocoder: unexpected response")
        matches = _parse_rows(resp.text)
        for i, a in enumerate(chunk):
            m = matches.get(i)
            results.append(Resolved(a, m if m and _same_house(a, m.address) else None))
    return results


def find_block(conn, r: Resolved) -> dict | None:
    """The geocoder's TIGER line id if we have it, else county + street name + house number."""
    if r.match and r.match.tlid:
        row = conn.execute("SELECT id, county_fips FROM street_blocks WHERE tlid = %s", (r.match.tlid,)).fetchone()
        if row:
            return row
    a = r.best
    in_range = """name_norm = %(name)s AND %(num)s BETWEEN LEAST(addr_from, addr_to) AND GREATEST(addr_from, addr_to)"""
    if r.match:
        found = conn.execute(
            f"""SELECT id, county_fips FROM street_blocks WHERE county_fips = %(county)s AND {in_range}
                ORDER BY geom_line <-> ST_MakePoint(%(lng)s, %(lat)s)::geography LIMIT 1""",
            {"county": r.match.county_fips, "name": a.street, "num": a.number_int,
             "lng": r.match.lng, "lat": r.match.lat}).fetchone()
        # New homes are often outside the numbers on file: the nearest block of the same street is still the right pin.
        return found or conn.execute(
            """SELECT id, county_fips FROM street_blocks WHERE county_fips = %(county)s AND name_norm = %(name)s
                 AND ST_DWithin(geom_line, ST_MakePoint(%(lng)s, %(lat)s)::geography, 300)
               ORDER BY geom_line <-> ST_MakePoint(%(lng)s, %(lat)s)::geography LIMIT 1""",
            {"county": r.match.county_fips, "name": a.street, "lng": r.match.lng, "lat": r.match.lat}).fetchone()
    rows = conn.execute(
        f"""SELECT id, county_fips FROM street_blocks
            WHERE county_fips IN (SELECT unnest(county_fips) FROM regions WHERE is_active AND state = %(state)s)
              AND {in_range} AND upper(regexp_replace(city, '[^A-Za-z0-9]+', ' ', 'g')) = %(city)s LIMIT 2""",
        {"state": a.state, "name": a.street, "num": a.number_int, "city": a.city}).fetchall()
    return rows[0] if len(rows) == 1 else None  # two candidates: don't guess


def default_state(conn) -> str | None:
    rows = conn.execute("SELECT DISTINCT state FROM regions WHERE is_active").fetchall()
    return rows[0]["state"] if len(rows) == 1 else None
