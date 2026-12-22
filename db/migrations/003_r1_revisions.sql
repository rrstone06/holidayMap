-- 003: Work Order 001-R1 (R6 to R11).

-- ---------- R6: photos live in a private bucket; photo_url holds the object key ----------
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM uploads) THEN
        RAISE EXCEPTION 'uploads still holds photos: move them to the bucket before dropping it';
    END IF;
END $$;
DROP TABLE uploads;

-- ---------- R7: season dates follow each region's own clock ----------
ALTER TABLE regions RENAME COLUMN timezone TO tz;

CREATE FUNCTION local_today(tz TEXT) RETURNS DATE AS $$
    SELECT (now() AT TIME ZONE tz)::date;
$$ LANGUAGE sql STABLE;

-- One row per event and region it is live in.
CREATE OR REPLACE VIEW live_events AS
SELECT e.*, r.id AS region_id
FROM events e JOIN regions r ON local_today(r.tz) BETWEEN e.starts_on AND e.ends_on;

CREATE OR REPLACE VIEW visible_listings AS
SELECT l.*, e.season, e.year, p.region_id, p.kind AS place_kind, p.block_id, p.venue_name,
       p.address_raw, p.city, p.county, p.geom_exact, r.tz
FROM listings l
JOIN places p  ON p.id = l.place_id
JOIN regions r ON r.id = p.region_id AND r.is_active
JOIN live_events e ON e.id = l.event_id AND e.region_id = p.region_id
WHERE l.status IN ('unverified', 'verified', 'claimed')
  AND NOT EXISTS (SELECT 1 FROM opt_outs o
                  WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL);

CREATE OR REPLACE VIEW public_shows AS
SELECT
    v.id, v.region_id, v.season, v.year, v.title, v.venue_name, v.address_raw AS address,
    v.city, v.county,
    ST_Y(v.geom_exact::geometry) AS lat,
    ST_X(v.geom_exact::geometry) AS lng,
    v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes,
    v.last_checked_at, v.tz
FROM visible_listings v
WHERE v.kind = 'public_show' AND v.place_kind = 'venue';

-- ---------- R8: every discovered source waits for an admin ----------
-- 'true' brings back auto-approval at source_auto_activate_confidence.
INSERT INTO settings VALUES ('source_auto_approve', 'false') ON CONFLICT DO NOTHING;

-- ---------- R9: a venue can hold several shows in a season ----------
ALTER TABLE listings DROP CONSTRAINT listings_place_id_event_id_key;
CREATE UNIQUE INDEX listings_house_key ON listings (place_id, event_id) WHERE kind = 'house_display';
CREATE UNIQUE INDEX listings_show_key  ON listings (place_id, event_id, starts_at) WHERE kind = 'public_show';

-- ---------- R10: only a signed-in privacy report hides at once ----------
ALTER TABLE reports ADD COLUMN reporter_google_sub TEXT;

CREATE OR REPLACE FUNCTION reports_auto_hide() RETURNS TRIGGER AS $$
BEGIN
    IF (NEW.reason = 'privacy' AND NEW.reporter_google_sub IS NOT NULL)
       OR (SELECT count(*) FROM reports WHERE listing_id = NEW.listing_id AND review = 'pending')
          >= (SELECT value::int FROM settings WHERE key = 'auto_hide_report_count') THEN
        UPDATE listings SET status = 'hidden' WHERE id = NEW.listing_id AND status <> 'hidden';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ---------- R11: an upheld privacy report blocks the address for good ----------
-- For an admin row, email is the admin who upheld the report.
ALTER TABLE opt_outs
    ADD COLUMN source TEXT NOT NULL DEFAULT 'homeowner' CHECK (source IN ('homeowner', 'admin')),
    DROP CONSTRAINT opt_outs_check,
    ADD CONSTRAINT opt_outs_verified CHECK (source = 'admin' OR google_sub IS NOT NULL OR token_hash IS NOT NULL);
