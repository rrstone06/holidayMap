-- Shows that run for many nights: starts_at is the opening night, runs_until the last one (NULL = one night only).
ALTER TABLE listings ADD COLUMN runs_until DATE;

CREATE OR REPLACE VIEW public_shows AS
SELECT
    v.id, v.region_id, v.season, v.year, v.title, v.venue_name, v.address_raw AS address,
    v.city, v.county,
    ST_Y(v.geom_exact::geometry) AS lat,
    ST_X(v.geom_exact::geometry) AS lng,
    v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes,
    v.last_checked_at, v.tz, l.runs_until, v.nightly_hours
FROM visible_listings v JOIN listings l ON l.id = v.id
WHERE v.kind = 'public_show' AND v.place_kind = 'venue';

-- Pages read so far dropped nightly shows. Forget them so the next scrape reads them again.
DELETE FROM fetched_docs;
