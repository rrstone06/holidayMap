"""Places, listings and opt-outs: every write that touches an address goes through here."""
import psycopg

from shared.geocode import GeocoderDown, Resolved, default_state, find_block, geocode
from shared import address

EXCERPT_CHARS = 280


class OptedOut(Exception):
    pass


class NotListable(Exception):
    """No block, no active region, or a house/venue mix-up."""


def is_opted_out(conn, keys: list[str]) -> bool:
    return conn.execute("""SELECT 1 FROM opt_outs WHERE confirmed_at IS NOT NULL
                           AND (address_norm = ANY(%(k)s) OR canonical_norm = ANY(%(k)s))""", {"k": keys}).fetchone() is not None


def upsert_place(conn, kind: str, raw: str, r: Resolved, venue_name: str | None = None) -> int:
    block = find_block(conn, r)
    if kind == "house" and not block:
        raise NotListable("no street block matches this address")
    county = r.match.county_fips if r.match else (block or {}).get("county_fips")
    region = conn.execute("SELECT id FROM regions WHERE is_active AND %s = ANY(county_fips) ORDER BY id LIMIT 1",
                          (county,)).fetchone()
    if not region:
        raise NotListable("outside every active region")
    point = (r.match.lng, r.match.lat) if r.match else (None, None)
    conn.execute(
        """INSERT INTO places (region_id, kind, address_raw, address_norm, block_id, venue_name, city, county, geom_exact)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, ST_MakePoint(%s, %s)::geography)
           ON CONFLICT (address_norm) DO NOTHING""",
        (region["id"], kind, raw, r.key, block and block["id"], venue_name, r.best.city.title(), county, *point))
    place = conn.execute("SELECT id, kind FROM places WHERE address_norm = %s", (r.key,)).fetchone()
    if place["kind"] != kind:
        raise NotListable(f"already known as a {place['kind']}")
    return place["id"]


def upsert_venue_without_match(conn, raw: str, r: Resolved, venue_name: str, region_id: int) -> int:
    """A venue the geocoder doesn't know. It has no point until an admin gives it an address, unless the same
    venue is already on the map under its address."""
    known = conn.execute("""SELECT id FROM places WHERE kind = 'venue' AND geom_exact IS NOT NULL AND region_id = %s
                            AND lower(venue_name) = lower(%s) AND lower(city) = lower(%s) ORDER BY id LIMIT 1""",
                         (region_id, venue_name, r.best.city)).fetchone()
    if known:
        return known["id"]
    conn.execute("""INSERT INTO places (region_id, kind, address_raw, address_norm, venue_name, city)
                    VALUES (%s, 'venue', %s, %s, %s, %s) ON CONFLICT (address_norm) DO NOTHING""",
                 (region_id, raw, r.key, venue_name, r.best.city.title()))
    place = conn.execute("SELECT id, kind, located_at_id FROM places WHERE address_norm = %s", (r.key,)).fetchone()
    if place["kind"] != "venue":
        raise NotListable("already known as a house")
    return place["located_at_id"] or place["id"]


def set_point(conn, place_id: int, region_id: int, lat: float, lng: float) -> bool:
    """For a venue only. False when no street of its region is within 3 km."""
    return conn.execute("""UPDATE places SET geom_exact = ST_MakePoint(%(lng)s, %(lat)s)::geography
                           WHERE id = %(place)s AND kind = 'venue' AND EXISTS (
                               SELECT 1 FROM street_blocks b JOIN regions r ON b.county_fips = ANY(r.county_fips)
                               WHERE r.id = %(region)s
                                 AND ST_DWithin(b.geom_line, ST_MakePoint(%(lng)s, %(lat)s)::geography, 3000))""",
                        {"lat": lat, "lng": lng, "place": place_id, "region": region_id}).rowcount == 1


def add_block(conn, a: address.Address, ends: list[tuple[float, float]]) -> None:
    """A street too new for the Census, from the two ends of its block. Its pin is the middle, like any other block, so
    ends as close together as one lot are refused: the pin would mark a house. Its numbers are the address's hundred,
    so the next home on the block needs nothing."""
    (lat1, lng1), (lat2, lng2) = ends
    line = {"lat1": lat1, "lng1": lng1, "lat2": lat2, "lng2": lng2}
    near = conn.execute("""WITH l AS (SELECT ST_SetSRID(ST_MakeLine(
                               ST_MakePoint(%(lng1)s, %(lat1)s), ST_MakePoint(%(lng2)s, %(lat2)s)), 4326)::geography AS g)
                           SELECT b.county_fips, ST_Length(l.g) AS meters FROM l, street_blocks b
                           JOIN regions r ON r.is_active AND r.state = %(state)s AND b.county_fips = ANY(r.county_fips)
                           WHERE ST_DWithin(b.geom_line, l.g, 3000) ORDER BY b.geom_line <-> l.g LIMIT 1""",
                        {**line, "state": a.state}).fetchone()
    if not near:
        raise ValueError("Those points aren't in a county that is switched on.")
    if not 60 <= near["meters"] <= 1500:
        raise ValueError("Give the two ends of the block, from one corner to the next.")
    low = a.number_int // 100 * 100
    conn.execute("""INSERT INTO street_blocks (county_fips, name_norm, display_name, city, addr_from, addr_to, geom_line)
                    VALUES (%(county)s, %(name)s, %(show)s, %(city)s, %(low)s, %(high)s,
                            ST_SetSRID(ST_MakeLine(ST_MakePoint(%(lng1)s, %(lat1)s),
                                                   ST_MakePoint(%(lng2)s, %(lat2)s)), 4326)::geography)""",
                 {**line, "county": near["county_fips"], "name": a.street, "show": a.street.title(), "city": a.city.title(),
                  "low": low, "high": low + 99})


def move_show(conn, listing_id: int, r: Resolved) -> bool:
    """Moves a show to the address found for its venue. A copy of a show already there is hidden instead: True."""
    show = conn.execute("""SELECT l.place_id, l.event_id, l.starts_at, p.venue_name FROM listings l
                           JOIN places p ON p.id = l.place_id WHERE l.id = %s""", (listing_id,)).fetchone()
    raw = f"{r.best.line.title()}, {r.best.city.title()}, {r.best.state}"
    place = upsert_place(conn, "venue", raw, r, show["venue_name"])
    if place == show["place_id"]:
        return False
    conn.execute("UPDATE places SET located_at_id = %s WHERE id = %s", (place, show["place_id"]))
    if conn.execute("SELECT 1 FROM listings WHERE place_id = %s AND event_id = %s AND starts_at = %s",
                    (place, show["event_id"], show["starts_at"])).fetchone():
        conn.execute("UPDATE listings SET status = 'hidden' WHERE id = %s", (listing_id,))
        return True
    conn.execute("UPDATE listings SET place_id = %s WHERE id = %s", (place, listing_id))
    return hide_duplicates(conn, listing_id)


def hide_duplicates(conn, listing_id: int) -> bool:
    """Pages describe one show in different words. Keeps the copy already on the map and returns True if that isn't this one."""
    copies = conn.execute("""SELECT o.id, q.geom_exact IS NOT NULL AND o.status <> 'review' AS on_map
                             FROM listings l JOIN places p ON p.id = l.place_id JOIN regions r ON r.id = p.region_id
                             JOIN listings o ON o.event_id = l.event_id AND o.id <> l.id AND o.kind = 'public_show'
                                            AND o.status IN ('review', 'unverified', 'verified')
                             JOIN places q ON q.id = o.place_id AND (q.id = p.id OR (q.region_id = p.region_id
                                  AND lower(q.venue_name) = lower(p.venue_name) AND lower(q.city) = lower(p.city)))
                             WHERE l.id = %s AND (o.starts_at = l.starts_at OR (o.runs_until = l.runs_until
                                   AND (o.starts_at AT TIME ZONE r.tz)::date = (l.starts_at AT TIME ZONE r.tz)::date))
                               AND NOT EXISTS (SELECT 1 FROM opt_outs x WHERE x.address_norm = q.address_norm
                                               AND x.confirmed_at IS NOT NULL)""", (listing_id,)).fetchall()
    mapped = any(c["on_map"] for c in copies)
    conn.execute("UPDATE listings SET status = 'hidden' WHERE id = ANY(%s)",
                 ([listing_id] if mapped else [c["id"] for c in copies],))
    return mapped


def settled(conn, place_id: int, event_id: int, day, until) -> int | None:
    """The attraction or town-managed show that already covers these dates here. Pages can't change or repeat it."""
    row = conn.execute("""SELECT l.id FROM listings l JOIN places p ON p.id = l.place_id JOIN regions r ON r.id = p.region_id
                          LEFT JOIN towns t ON t.id = l.town_id AND t.status = 'approved'
                          WHERE l.place_id = %(place)s AND l.event_id = %(event)s
                            AND ((l.kind = 'attraction' AND (l.starts_at AT TIME ZONE r.tz)::date <= %(last)s
                                  AND COALESCE(l.runs_until, (l.starts_at AT TIME ZONE r.tz)::date) >= %(day)s)
                              OR (t.id IS NOT NULL AND %(day)s IN ((l.starts_at AT TIME ZONE r.tz)::date,
                                                                  (l.source_starts_at AT TIME ZONE r.tz)::date)))
                          ORDER BY l.id LIMIT 1""",
                       {"place": place_id, "event": event_id, "day": day, "last": until or day}).fetchone()
    return row and row["id"]


def hide_shows_under(conn, attraction_id: int) -> None:
    """The scraped copies of an attraction."""
    conn.execute("""UPDATE listings o SET status = 'hidden' FROM listings l JOIN places p ON p.id = l.place_id
                    JOIN regions r ON r.id = p.region_id
                    WHERE l.id = %s AND o.place_id = l.place_id AND o.event_id = l.event_id AND o.kind = 'public_show'
                      AND o.town_id IS NULL AND o.status IN ('review', 'unverified', 'verified')
                      AND (o.starts_at AT TIME ZONE r.tz)::date <= COALESCE(l.runs_until, (l.starts_at AT TIME ZONE r.tz)::date)
                      AND COALESCE(o.runs_until, (o.starts_at AT TIME ZONE r.tz)::date)
                          >= (l.starts_at AT TIME ZONE r.tz)::date""",
                 (attraction_id,))


# A house has one listing per season; a venue has one per start time.
CONFLICT = {"house_display": "(place_id, event_id) WHERE kind = 'house_display'",
            "public_show": "(place_id, event_id, starts_at) WHERE kind = 'public_show'"}
FIELDS = ("title", "description", "nightly_hours", "has_music_show", "candy_flag", "starts_at", "runs_until", "rain_date",
          "show_status", "viewing_notes", "parking_notes")


def upsert_listing(conn, place_id: int, event_id: int, kind: str, confidence: float | None, fields: dict,
                   status: str = "review") -> tuple[int, bool]:
    """Returns (listing id, created). A re-scrape fills gaps and may publish a listing still in review,
    but never brings back a hidden one."""
    values = {f: fields.get(f) for f in FIELDS}
    fill = ", ".join(f"{f} = COALESCE(listings.{f}, EXCLUDED.{f})" for f in FIELDS)
    try:
        with conn.transaction():
            row = conn.execute(
                f"""INSERT INTO listings (place_id, event_id, kind, status, confidence, last_checked_at, {", ".join(FIELDS)})
                    VALUES (%(place)s, %(event)s, %(kind)s, %(status)s, %(conf)s, now(),
                            {", ".join(f"%({f})s" for f in FIELDS)})
                    ON CONFLICT {CONFLICT[kind]} DO UPDATE SET {fill}, last_checked_at = now(),
                        confidence = GREATEST(listings.confidence, EXCLUDED.confidence),
                        status = CASE WHEN listings.status = 'review' AND NOT listings.private_doubt
                                      THEN EXCLUDED.status ELSE listings.status END
                    RETURNING id, xmax = 0 AS created""",
                {"place": place_id, "event": event_id, "kind": kind, "status": status, "conf": confidence, **values},
            ).fetchone()
    except psycopg.errors.RaiseException as e:  # listings_guard
        raise OptedOut(str(e).splitlines()[0]) from e
    except psycopg.errors.CheckViolation as e:  # kind guard, starts_at check
        raise NotListable(str(e).splitlines()[0]) from e
    return row["id"], row["created"]


def doubt_venue(conn, key: str) -> None:
    """A page calls this venue a home. Its address leaves the map until an admin decides, and their decision then holds."""
    conn.execute("""UPDATE listings SET private_doubt = TRUE,
                           status = CASE WHEN status = 'unverified' THEN 'review' ELSE status END
                    WHERE kind = 'public_show' AND NOT private_doubt
                      AND place_id = (SELECT id FROM places WHERE address_norm = %s AND kind = 'venue')""", (key,))


def add_source(conn, listing_id: int, source: str, url: str | None, excerpt: str | None,
               confidence: float | None, registry_id: int | None = None) -> None:
    conn.execute("""INSERT INTO listing_sources (listing_id, registry_id, source, url, excerpt, llm_confidence)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (listing_id, url) DO UPDATE SET excerpt = EXCLUDED.excerpt,
                        llm_confidence = EXCLUDED.llm_confidence, extracted_at = now()""",
                 (listing_id, registry_id, source, url, (excerpt or "")[:EXCERPT_CHARS] or None, confidence))


def resolve_typed(conn, raw: str) -> Resolved:
    """An address typed by a person. Raises ValueError when incomplete, GeocoderDown when Census is unreachable."""
    return geocode([parse_typed(conn, raw)])[0]


def parse_typed(conn, raw: str) -> address.Address:
    parsed = address.parse(raw, state=default_state(conn))
    if not parsed:
        raise ValueError("Enter a full street address with a city or ZIP code.")
    return parsed


# ---------- Opt-outs ----------

def _block(conn, keys: list[str], canonical: str | None, email: str, google_sub=None, token_hash=None,
           source: str = "homeowner") -> None:
    """Hide first, then block: once the row exists, listings_guard rejects every update, hiding included."""
    conn.execute("""UPDATE listings l SET status = 'hidden' FROM places p
                    WHERE p.id = l.place_id AND p.address_norm = ANY(%s) AND l.status <> 'hidden'
                      AND NOT EXISTS (SELECT 1 FROM opt_outs o
                                      WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL)""", (keys,))
    for key in keys:
        conn.execute(
            """INSERT INTO opt_outs (address_norm, canonical_norm, email, google_sub, token_hash, source, confirmed_at)
               VALUES (%s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (address_norm) DO UPDATE SET
                   confirmed_at   = COALESCE(opt_outs.confirmed_at, now()),
                   canonical_norm = COALESCE(EXCLUDED.canonical_norm, opt_outs.canonical_norm)""",
            (key, canonical, email, google_sub, token_hash, source))


def opt_out(conn, raw: str, email: str, google_sub: str | None = None, token_hash: str | None = None) -> None:
    """Blocks right away even if the geocoder is down; retry_opt_outs then adds the canonical spelling."""
    typed = parse_typed(conn, raw)
    try:
        r = geocode([typed])[0]
        keys, canonical = r.keys, r.key
    except GeocoderDown:
        keys, canonical = [typed.key], None
    with conn.transaction():
        _block(conn, keys, canonical, email, google_sub, token_hash)


def retry_opt_outs(conn) -> int:
    rows = conn.execute("SELECT * FROM opt_outs WHERE canonical_norm IS NULL AND confirmed_at IS NOT NULL").fetchall()
    done = 0
    for row in rows:
        # Keys end in the state code, with no comma for usaddress to go on, so parse it back explicitly.
        parsed = address.parse(row["address_norm"])
        if parsed:
            r = geocode([parsed])[0]
            with conn.transaction():
                _block(conn, sorted({row["address_norm"], *r.keys}), r.key, row["email"], row["google_sub"],
                       row["token_hash"], row["source"])
            done += 1
    return done


def admin_opt_out(conn, place_id: int, admin_email: str) -> None:
    """An upheld privacy report blocks the address for good."""
    key = conn.execute("SELECT address_norm FROM places WHERE id = %s", (place_id,)).fetchone()["address_norm"]
    with conn.transaction():
        _block(conn, [key], key, admin_email, source="admin")


def lift_opt_out(conn, place_id: int) -> None:
    """Only an approved homeowner claim calls this."""
    conn.execute("""DELETE FROM opt_outs o USING places p
                    WHERE p.id = %s AND (o.address_norm = p.address_norm OR o.canonical_norm = p.address_norm)""",
                 (place_id,))


def current_event(conn, season: str) -> dict | None:
    """The live event for a season, else the next one. A season counts until it has ended in every active region."""
    return conn.execute("""SELECT * FROM events WHERE season = %s
                           AND ends_on >= (SELECT COALESCE(MIN(local_today(tz)), current_date) FROM regions WHERE is_active)
                           ORDER BY starts_on LIMIT 1""", (season,)).fetchone()
