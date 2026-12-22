-- Holiday Map — Postgres 16 + PostGIS schema (Railway)
-- Seasons: Christmas, Halloween, July 4th (public shows only). Runs every year, nationwide-capable.
-- Privacy model: house locations are public only as ONE PIN PER BLOCK (midpoint between intersections).
-- Exact address/point stored server-side only. Public API reads public_block_pins + public_shows views.
-- Regions (metros) are switched on one at a time and only show once they pass a minimum pin count.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------- Enums ----------
CREATE TYPE season_type     AS ENUM ('christmas', 'halloween', 'july4');
CREATE TYPE place_kind      AS ENUM ('house', 'venue');
CREATE TYPE listing_kind    AS ENUM ('house_display', 'public_show');
CREATE TYPE listing_status  AS ENUM ('review', 'unverified', 'verified', 'claimed', 'hidden');
CREATE TYPE show_status     AS ENUM ('scheduled', 'delayed', 'rain_date', 'canceled', 'completed');
CREATE TYPE source_type     AS ENUM ('news', 'town_site', 'event_calendar', 'official_social', 'nomination');
CREATE TYPE feed_format     AS ENUM ('rss', 'html_page', 'ical', 'json_api');
CREATE TYPE registry_status AS ENUM ('candidate', 'active', 'broken', 'blocked');
CREATE TYPE review_status   AS ENUM ('pending', 'approved', 'rejected');
CREATE TYPE report_reason   AS ENUM ('not_decorated', 'wrong_location', 'privacy', 'show_canceled', 'other');

-- ---------- Regions (metros, switched on one at a time) ----------
CREATE TABLE regions (
    id              SERIAL PRIMARY KEY,
    name            TEXT        NOT NULL,                 -- e.g. 'Raleigh-Durham'
    state           CHAR(2)     NOT NULL,
    county_fips     TEXT[]      NOT NULL,                 -- counties covered, e.g. {'37183','37063'}
    is_active       BOOLEAN     NOT NULL DEFAULT FALSE,   -- scrapers + discovery run only for active regions
    min_pins        INT         NOT NULL DEFAULT 25,      -- region hidden on the map below this many visible listings
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (name, state)
);

-- ---------- Season windows + yearly events ----------
CREATE TABLE season_windows (
    season          season_type PRIMARY KEY,
    start_month     SMALLINT NOT NULL, start_day SMALLINT NOT NULL,
    end_month       SMALLINT NOT NULL, end_day   SMALLINT NOT NULL,
    discovery_lead_days SMALLINT NOT NULL DEFAULT 30      -- discovery cron starts this many days before start
);
INSERT INTO season_windows VALUES
    ('halloween', 10,  1, 11,  1, 30),
    ('christmas', 11, 20,  1,  6, 30),
    ('july4',      6, 25,  7,  6, 45);

CREATE TABLE events (
    id          SERIAL PRIMARY KEY,
    season      season_type NOT NULL,
    year        SMALLINT    NOT NULL,
    starts_on   DATE        NOT NULL,
    ends_on     DATE        NOT NULL,
    UNIQUE (season, year),
    CHECK (ends_on >= starts_on)
);

-- Season scheduler: call yearly (or daily; it is idempotent). Creates that year's events.
CREATE OR REPLACE FUNCTION ensure_events(p_year SMALLINT) RETURNS VOID AS $$
    INSERT INTO events (season, year, starts_on, ends_on)
    SELECT w.season, p_year,
           make_date(p_year, w.start_month, w.start_day),
           make_date(p_year + CASE WHEN w.end_month < w.start_month THEN 1 ELSE 0 END, w.end_month, w.end_day)
    FROM season_windows w
    ON CONFLICT (season, year) DO NOTHING;
$$ LANGUAGE sql;

-- An event is live when today falls in its window.
CREATE VIEW live_events AS
SELECT * FROM events WHERE current_date BETWEEN starts_on AND ends_on;

-- ---------- Street blocks (one public pin per block, at its midpoint) ----------
-- Source: Census TIGER/Line ADDRFEAT edges, loaded per county as regions are activated.
CREATE TABLE street_blocks (
    id              BIGSERIAL PRIMARY KEY,
    tlid            BIGINT      UNIQUE,                   -- TIGER line id
    county_fips     TEXT        NOT NULL,
    name_norm       TEXT        NOT NULL,                 -- e.g. 'GLENWOOD AVE'
    display_name    TEXT        NOT NULL,                 -- e.g. 'Glenwood Ave'
    city            TEXT        NOT NULL,
    addr_from       INT,
    addr_to         INT,
    geom_line       GEOGRAPHY(LINESTRING, 4326) NOT NULL,
    geom_pin        GEOGRAPHY(POINT, 4326)
        GENERATED ALWAYS AS (ST_LineInterpolatePoint(geom_line::geometry, 0.5)::geography) STORED
);
CREATE INDEX street_blocks_geom_idx   ON street_blocks USING GIST (geom_line);
CREATE INDEX street_blocks_lookup_idx ON street_blocks (county_fips, name_norm, city, addr_from, addr_to);

-- ---------- Places (persist across seasons and years) ----------
CREATE TABLE places (
    id              BIGSERIAL PRIMARY KEY,
    region_id       INT         NOT NULL REFERENCES regions(id),
    kind            place_kind  NOT NULL,
    address_raw     TEXT        NOT NULL,
    address_norm    TEXT        NOT NULL UNIQUE,          -- normalized key; blocklist matches on this
    block_id        BIGINT REFERENCES street_blocks(id),  -- required for houses
    venue_name      TEXT,                                 -- venues only
    city            TEXT,
    county          TEXT,
    geom_exact      GEOGRAPHY(POINT, 4326),               -- houses: PRIVATE, never exposed; venues: public
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (kind <> 'house' OR block_id IS NOT NULL)
);
CREATE INDEX places_block_idx  ON places (block_id);
CREATE INDEX places_region_idx ON places (region_id);

-- ---------- Opt-out blocklist (all seasons, all years, permanent) ----------
CREATE TABLE opt_outs (
    address_norm    TEXT PRIMARY KEY,
    email           TEXT        NOT NULL,
    google_sub      TEXT,                                 -- set when verified by Google sign-in
    token_hash      TEXT,                                 -- set when verified by emailed link (fallback)
    confirmed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (google_sub IS NOT NULL OR token_hash IS NOT NULL)
);

-- ---------- Listings (a place's appearance in one event) ----------
CREATE TABLE listings (
    id              BIGSERIAL PRIMARY KEY,
    place_id        BIGINT       NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    event_id        INT          NOT NULL REFERENCES events(id),
    kind            listing_kind NOT NULL,
    status          listing_status NOT NULL DEFAULT 'review',
    confidence      REAL CHECK (confidence BETWEEN 0 AND 1),  -- best extraction confidence across sources
    title           TEXT,
    description     TEXT,
    -- house displays
    nightly_hours   TEXT,
    has_music_show  BOOLEAN DEFAULT FALSE,
    candy_flag      BOOLEAN DEFAULT FALSE,
    -- public shows
    starts_at       TIMESTAMPTZ,
    rain_date       DATE,
    show_status     show_status,
    viewing_notes   TEXT,
    parking_notes   TEXT,
    -- freshness
    last_checked_at TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (place_id, event_id),
    CHECK (kind <> 'public_show' OR starts_at IS NOT NULL)
);
CREATE INDEX listings_event_idx ON listings (event_id, status);

-- Auto-publish threshold: confidence >= 0.8 publishes as 'unverified'; below stays in 'review'.
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO settings VALUES
    ('auto_publish_confidence', '0.8'),
    ('auto_hide_report_count',  '3'),
    -- Early-test spend caps; jobs check these before calling out and stop for the month when hit.
    ('brave_monthly_query_cap', '1000'),   -- about the monthly free credit at $5 per 1,000 queries
    ('claude_monthly_usd_cap',  '10'),
    ('claude_run_token_cap',    '200000'), -- per job run
    ('discovery_queries_per_region_season', '25');

-- Guard: block opted-out addresses; apply auto-publish on insert.
CREATE OR REPLACE FUNCTION listings_guard() RETURNS TRIGGER AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM opt_outs o JOIN places p ON p.address_norm = o.address_norm
        WHERE p.id = NEW.place_id AND o.confirmed_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'place % is opted out', NEW.place_id;
    END IF;
    IF TG_OP = 'INSERT' AND NEW.status = 'review' AND NEW.confidence IS NOT NULL
       AND NEW.confidence >= (SELECT value::real FROM settings WHERE key = 'auto_publish_confidence') THEN
        NEW.status := 'unverified';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER listings_guard_trg
BEFORE INSERT OR UPDATE ON listings
FOR EACH ROW EXECUTE FUNCTION listings_guard();

-- ---------- Source registry (feeds found by discovery or added by hand) ----------
CREATE TABLE source_registry (
    id              BIGSERIAL PRIMARY KEY,
    region_id       INT         NOT NULL REFERENCES regions(id),
    source          source_type NOT NULL,
    format          feed_format NOT NULL,
    url             TEXT        NOT NULL UNIQUE,
    seasons         season_type[] NOT NULL DEFAULT '{christmas,halloween,july4}',
    status          registry_status NOT NULL DEFAULT 'candidate',
    discovered_by   TEXT        NOT NULL DEFAULT 'manual',  -- 'search' | 'manual'
    discovery_query TEXT,                                  -- search query that found it
    robots_allowed  BOOLEAN,
    last_fetch_at   TIMESTAMPTZ,
    last_ok_at      TIMESTAMPTZ,
    fail_count      INT         NOT NULL DEFAULT 0,        -- set 'broken' after 5 consecutive failures
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX source_registry_region_idx ON source_registry (region_id, status);

-- ---------- Listing sources (provenance per listing) ----------
CREATE TABLE listing_sources (
    id              BIGSERIAL PRIMARY KEY,
    listing_id      BIGINT      NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    registry_id     BIGINT REFERENCES source_registry(id),   -- NULL for nominations
    source          source_type NOT NULL,
    url             TEXT,
    excerpt         TEXT,                                     -- short snippet only, never full articles
    llm_confidence  REAL CHECK (llm_confidence BETWEEN 0 AND 1),
    extracted_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX listing_sources_listing_idx ON listing_sources (listing_id);

-- ---------- Nominations ----------
CREATE TABLE nominations (
    id              BIGSERIAL PRIMARY KEY,
    event_id        INT         NOT NULL REFERENCES events(id),
    address_raw     TEXT        NOT NULL,
    notes           TEXT,
    photo_url       TEXT,
    submitter_email TEXT,
    submitter_google_sub TEXT,
    review          review_status NOT NULL DEFAULT 'pending',
    listing_id      BIGINT REFERENCES listings(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Viewer reports (auto-hide at threshold) ----------
CREATE TABLE reports (
    id              BIGSERIAL PRIMARY KEY,
    listing_id      BIGINT      NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    reason          report_reason NOT NULL,
    notes           TEXT,
    reporter_hash   TEXT        NOT NULL,                 -- hash of IP + user agent, one report per listing
    review          review_status NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (listing_id, reporter_hash)
);

CREATE OR REPLACE FUNCTION reports_auto_hide() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.reason = 'privacy'
       OR (SELECT count(*) FROM reports WHERE listing_id = NEW.listing_id AND review = 'pending')
          >= (SELECT value::int FROM settings WHERE key = 'auto_hide_report_count') THEN
        UPDATE listings SET status = 'hidden' WHERE id = NEW.listing_id AND status <> 'hidden';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER reports_auto_hide_trg
AFTER INSERT ON reports
FOR EACH ROW EXECUTE FUNCTION reports_auto_hide();

-- ---------- Claims ----------
CREATE TABLE claims (
    id              BIGSERIAL PRIMARY KEY,
    place_id        BIGINT      NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    email           TEXT        NOT NULL,
    google_sub      TEXT        NOT NULL,
    photo_url       TEXT,
    review          review_status NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at     TIMESTAMPTZ
);

-- ---------- Admins (Google OAuth allowlist) ----------
CREATE TABLE admin_users (
    email           TEXT PRIMARY KEY,
    google_sub      TEXT UNIQUE,
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Job run log (scrapers, discovery, status checker) ----------
CREATE TABLE job_runs (
    id              BIGSERIAL PRIMARY KEY,
    job             TEXT        NOT NULL,                 -- 'scrape' | 'discovery' | 'show_status' | 'season_scheduler'
    region_id       INT REFERENCES regions(id),
    registry_id     BIGINT REFERENCES source_registry(id),
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    items_found     INT DEFAULT 0,
    items_new       INT DEFAULT 0,
    items_blocked   INT DEFAULT 0,                        -- hit the opt-out guard
    llm_tokens      INT DEFAULT 0,                        -- Claude usage
    llm_cost_usd    NUMERIC(10,4) DEFAULT 0,              -- Claude spend, checked against claude_monthly_usd_cap
    search_queries  INT DEFAULT 0,                        -- Brave queries, checked against brave_monthly_query_cap
    error           TEXT
);

-- ---------- Public read surface (the only things the API should query) ----------
CREATE VIEW visible_listings AS
SELECT l.*, e.season, e.year, p.region_id, p.kind AS place_kind, p.block_id, p.venue_name,
       p.address_raw, p.city, p.county, p.geom_exact
FROM listings l
JOIN live_events e ON e.id = l.event_id
JOIN places p  ON p.id = l.place_id
JOIN regions r ON r.id = p.region_id AND r.is_active
WHERE l.status IN ('unverified', 'verified', 'claimed')
  AND NOT EXISTS (SELECT 1 FROM opt_outs o
                  WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL);

-- Regions that have enough data to show this season.
CREATE VIEW ready_regions AS
SELECT v.region_id, v.event_id
FROM visible_listings v
JOIN regions r ON r.id = v.region_id
GROUP BY v.region_id, v.event_id, r.min_pins
HAVING count(*) >= r.min_pins;

-- Houses: one row per block. No addresses, no per-house coordinates.
CREATE VIEW public_block_pins AS
SELECT
    s.id                                   AS block_id,
    v.region_id,
    v.season,
    v.year,
    s.display_name                         AS street,
    s.city,
    ST_Y(s.geom_pin::geometry)             AS lat,
    ST_X(s.geom_pin::geometry)             AS lng,
    COUNT(*)                               AS display_count,
    COUNT(*) FILTER (WHERE v.status IN ('verified','claimed')) AS verified_count,
    BOOL_OR(v.has_music_show)              AS any_music_show,
    BOOL_OR(v.candy_flag)                  AS any_candy,
    MAX(v.last_checked_at)                 AS last_checked_at
FROM visible_listings v
JOIN ready_regions rr ON rr.region_id = v.region_id AND rr.event_id = v.event_id
JOIN street_blocks s  ON s.id = v.block_id
WHERE v.kind = 'house_display'
GROUP BY s.id, v.region_id, v.season, v.year;

-- Public shows: exact venue location is fine. Not gated by min_pins (shows are sparse by nature).
CREATE VIEW public_shows AS
SELECT
    v.id, v.region_id, v.season, v.year, v.title, v.venue_name, v.address_raw AS address,
    v.city, v.county,
    ST_Y(v.geom_exact::geometry) AS lat,
    ST_X(v.geom_exact::geometry) AS lng,
    v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes,
    v.last_checked_at
FROM visible_listings v
WHERE v.kind = 'public_show';

-- Monthly spend so far (jobs read this before each external call).
CREATE OR REPLACE VIEW monthly_spend AS
SELECT date_trunc('month', started_at) AS month,
       SUM(search_queries) AS search_queries,
       SUM(llm_cost_usd)   AS claude_usd
FROM job_runs GROUP BY 1;
