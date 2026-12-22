-- 002: columns, tables and rules the backend needs on top of schema.sql.

-- ---------- Regions ----------
ALTER TABLE regions
    ADD COLUMN timezone          TEXT NOT NULL DEFAULT 'America/New_York',  -- show times on pages are local
    ADD COLUMN load_requested_at TIMESTAMPTZ,   -- set by the admin page; the scheduler resumes interrupted loads
    ADD COLUMN blocks_loaded_at  TIMESTAMPTZ,
    ADD COLUMN load_error        TEXT;

-- ---------- Job runs: spend per season; sub-cent precision for small Claude calls ----------
DROP VIEW monthly_spend;
ALTER TABLE job_runs
    ADD COLUMN event_id INT REFERENCES events(id),
    ALTER COLUMN llm_cost_usd TYPE NUMERIC(12,6);
CREATE INDEX job_runs_started_idx ON job_runs (started_at);
CREATE VIEW monthly_spend AS
SELECT date_trunc('month', started_at) AS month,
       SUM(search_queries) AS search_queries,
       SUM(llm_cost_usd)   AS claude_usd
FROM job_runs GROUP BY 1;

INSERT INTO settings VALUES ('source_auto_activate_confidence', '0.85') ON CONFLICT DO NOTHING;

-- ---------- Sources ----------
ALTER TABLE source_registry
    ADD COLUMN title            TEXT,
    ADD COLUMN label_confidence REAL;

ALTER TABLE listing_sources
    ADD COLUMN content_hash TEXT,          -- page text at the last show-day check
    ADD COLUMN status_seen  show_status,   -- what that page said
    ADD CONSTRAINT listing_sources_listing_url_key UNIQUE (listing_id, url);

-- Pages already extracted for an event, so an unchanged page never costs a second Claude call.
CREATE TABLE fetched_docs (
    url          TEXT        NOT NULL,
    event_id     INT         NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    content_hash TEXT        NOT NULL,
    extracted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (url, event_id)
);

-- ---------- Opt-outs ----------
-- The address as typed and the geocoder's spelling are both blocked; canonical_norm ties the rows together.
-- NULL means the geocoder was down: the season scheduler retries it.
ALTER TABLE opt_outs ADD COLUMN canonical_norm TEXT;
CREATE INDEX opt_outs_canonical_idx ON opt_outs (canonical_norm);

-- Emailed links wait here, so an unconfirmed request can never overwrite or fake an opt-out.
CREATE TABLE opt_out_links (
    token_hash  TEXT PRIMARY KEY,
    address_raw TEXT        NOT NULL,
    email       TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ
);
CREATE INDEX opt_out_links_email_idx ON opt_out_links (lower(email), created_at);

-- ---------- Photos (nominations and claims; admin eyes only) ----------
CREATE TABLE uploads (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    jpeg       BYTEA       NOT NULL,       -- re-encoded, so no EXIF or GPS
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Kind guard ----------
-- A public_show on a house would publish the home's address through public_shows.
CREATE FUNCTION listings_kind_guard() RETURNS TRIGGER AS $$
DECLARE
    v_kind   place_kind;
    v_season season_type;
BEGIN
    SELECT kind   INTO v_kind   FROM places WHERE id = NEW.place_id;
    SELECT season INTO v_season FROM events WHERE id = NEW.event_id;
    IF (NEW.kind = 'house_display') <> (v_kind = 'house') THEN
        RAISE EXCEPTION '% listing not allowed on a %', NEW.kind, v_kind USING ERRCODE = 'check_violation';
    END IF;
    IF v_season = 'july4' AND NEW.kind <> 'public_show' THEN
        RAISE EXCEPTION 'July 4th lists public shows only' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER listings_kind_guard_trg
BEFORE INSERT OR UPDATE OF kind, place_id, event_id ON listings
FOR EACH ROW EXECUTE FUNCTION listings_kind_guard();

CREATE FUNCTION places_kind_fixed() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.kind <> OLD.kind AND EXISTS (SELECT 1 FROM listings WHERE place_id = NEW.id) THEN
        RAISE EXCEPTION 'place % has listings; its kind cannot change', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER places_kind_fixed_trg
BEFORE UPDATE OF kind ON places
FOR EACH ROW EXECUTE FUNCTION places_kind_fixed();

-- Same columns as schema.sql, plus the venue check (belt and braces with the trigger).
CREATE OR REPLACE VIEW public_shows AS
SELECT
    v.id, v.region_id, v.season, v.year, v.title, v.venue_name, v.address_raw AS address,
    v.city, v.county,
    ST_Y(v.geom_exact::geometry) AS lat,
    ST_X(v.geom_exact::geometry) AS lng,
    v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes,
    v.last_checked_at
FROM visible_listings v
WHERE v.kind = 'public_show' AND v.place_kind = 'venue';

-- ---------- Region names for GET /regions, built only from the two public views ----------
CREATE VIEW public_regions AS
SELECT r.id, r.name, r.state,
       array_agg(DISTINCT x.season::text)  AS seasons,
       SUM(x.displays)::int AS display_count,
       SUM(x.shows)::int    AS show_count,
       MIN(x.lng) AS min_lng, MIN(x.lat) AS min_lat, MAX(x.lng) AS max_lng, MAX(x.lat) AS max_lat
FROM (SELECT region_id, season, lat, lng, display_count AS displays, 0 AS shows FROM public_block_pins
      UNION ALL
      SELECT region_id, season, lat, lng, 0, 1 FROM public_shows) x
JOIN regions r ON r.id = x.region_id
GROUP BY r.id;

-- ---------- Public API role ----------
-- Public endpoints run under this role, so Postgres itself refuses them any table.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hm_public') THEN
        CREATE ROLE hm_public NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO hm_public;
GRANT SELECT ON public_block_pins, public_shows, public_regions TO hm_public;
GRANT hm_public TO CURRENT_USER;
