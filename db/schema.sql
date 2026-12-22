-- Lights Map — Postgres schema (Railway Postgres + PostGIS)
-- Seasons: Christmas, Halloween, July 4th (public shows only)
-- Privacy model: house locations are public only as ONE PIN PER BLOCK (midpoint between intersections).
-- Exact address/point stored server-side only. Public API reads public_block_pins + public_shows views.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------- Enums ----------
CREATE TYPE season_type     AS ENUM ('christmas', 'halloween', 'july4');
CREATE TYPE place_kind      AS ENUM ('house', 'venue');
CREATE TYPE listing_kind    AS ENUM ('house_display', 'public_show');
CREATE TYPE listing_status  AS ENUM ('unverified', 'verified', 'claimed', 'hidden');
CREATE TYPE show_status     AS ENUM ('scheduled', 'delayed', 'rain_date', 'canceled', 'completed');
CREATE TYPE source_type     AS ENUM ('news', 'town_site', 'event_calendar', 'official_social', 'nomination');
CREATE TYPE review_status   AS ENUM ('pending', 'approved', 'rejected');

-- ---------- Events (one row per season per year) ----------
CREATE TABLE events (
    id          SERIAL PRIMARY KEY,
    season      season_type NOT NULL,
    year        SMALLINT    NOT NULL,
    starts_on   DATE        NOT NULL,
    ends_on     DATE        NOT NULL,
    is_active   BOOLEAN     NOT NULL DEFAULT FALSE,
    UNIQUE (season, year),
    CHECK (ends_on >= starts_on)
);

-- ---------- Street blocks (one public pin per block, at its midpoint) ----------
-- Source: Census TIGER/Line ADDRFEAT edges (street segment between intersections + address ranges).
CREATE TABLE street_blocks (
    id              BIGSERIAL PRIMARY KEY,
    tlid            BIGINT      UNIQUE,                   -- TIGER line id
    name_norm       TEXT        NOT NULL,                 -- e.g. 'GLENWOOD AVE'
    display_name    TEXT        NOT NULL,                 -- e.g. 'Glenwood Ave'
    city            TEXT        NOT NULL,
    county          TEXT,
    addr_from       INT,                                  -- low house number on segment
    addr_to         INT,                                  -- high house number on segment
    geom_line       GEOGRAPHY(LINESTRING, 4326) NOT NULL,
    geom_pin        GEOGRAPHY(POINT, 4326)                -- midpoint of geom_line
        GENERATED ALWAYS AS (ST_LineInterpolatePoint(geom_line::geometry, 0.5)::geography) STORED
);
CREATE INDEX street_blocks_geom_idx ON street_blocks USING GIST (geom_line);
CREATE INDEX street_blocks_lookup_idx ON street_blocks (name_norm, city, addr_from, addr_to);

-- ---------- Places (persist across seasons) ----------
CREATE TABLE places (
    id              BIGSERIAL PRIMARY KEY,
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
CREATE INDEX places_block_idx ON places (block_id);

-- ---------- Opt-out blocklist (all seasons, permanent) ----------
CREATE TABLE opt_outs (
    address_norm    TEXT PRIMARY KEY,
    email           TEXT        NOT NULL,
    google_sub      TEXT,                                 -- set when verified by Google sign-in
    token_hash      TEXT,                                 -- set when verified by emailed link (fallback)
    confirmed_at    TIMESTAMPTZ,                          -- set on Google sign-in or link click
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (google_sub IS NOT NULL OR token_hash IS NOT NULL)
);

-- ---------- Listings (a place's appearance in one event) ----------
CREATE TABLE listings (
    id              BIGSERIAL PRIMARY KEY,
    place_id        BIGINT       NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    event_id        INT          NOT NULL REFERENCES events(id),
    kind            listing_kind NOT NULL,
    status          listing_status NOT NULL DEFAULT 'unverified',
    title           TEXT,
    description     TEXT,
    -- house displays
    nightly_hours   TEXT,                                 -- e.g. "5-11 PM"
    has_music_show  BOOLEAN DEFAULT FALSE,
    candy_flag      BOOLEAN DEFAULT FALSE,                -- Halloween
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

-- Block listings for opted-out addresses at the DB level (scraper can't re-add them).
CREATE OR REPLACE FUNCTION block_opted_out() RETURNS TRIGGER AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM opt_outs o JOIN places p ON p.address_norm = o.address_norm
        WHERE p.id = NEW.place_id AND o.confirmed_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'place % is opted out', NEW.place_id;
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER listings_block_opted_out
BEFORE INSERT OR UPDATE ON listings
FOR EACH ROW EXECUTE FUNCTION block_opted_out();

-- ---------- Sources (provenance for every listing) ----------
CREATE TABLE sources (
    id              BIGSERIAL PRIMARY KEY,
    listing_id      BIGINT      NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    source          source_type NOT NULL,
    url             TEXT,
    excerpt         TEXT,                                 -- short snippet only
    llm_confidence  REAL CHECK (llm_confidence BETWEEN 0 AND 1),
    extracted_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX sources_listing_idx ON sources (listing_id);

-- ---------- Nominations (user submissions) ----------
CREATE TABLE nominations (
    id              BIGSERIAL PRIMARY KEY,
    event_id        INT         NOT NULL REFERENCES events(id),
    address_raw     TEXT        NOT NULL,
    notes           TEXT,
    photo_url       TEXT,
    submitter_email TEXT,                                 -- from Google sign-in, optional
    submitter_google_sub TEXT,
    review          review_status NOT NULL DEFAULT 'pending',
    listing_id      BIGINT REFERENCES listings(id),       -- set once approved
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Claims (homeowner verifies / re-lists) ----------
CREATE TABLE claims (
    id              BIGSERIAL PRIMARY KEY,
    place_id        BIGINT      NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    email           TEXT        NOT NULL,                 -- verified via Google OAuth
    google_sub      TEXT        NOT NULL,
    photo_url       TEXT,
    review          review_status NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at     TIMESTAMPTZ
);

-- ---------- Admins (Google OAuth allowlist for the admin page) ----------
CREATE TABLE admin_users (
    email           TEXT PRIMARY KEY,
    google_sub      TEXT UNIQUE,                          -- filled on first sign-in
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Scraper run log ----------
CREATE TABLE scrape_runs (
    id              BIGSERIAL PRIMARY KEY,
    source          source_type NOT NULL,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    items_found     INT DEFAULT 0,
    items_new       INT DEFAULT 0,
    items_blocked   INT DEFAULT 0,                        -- hit the opt-out trigger
    error           TEXT
);

-- ---------- Public read surface (the only things the API should query) ----------
-- Visible = listing not hidden, event active, address not opted out.
CREATE VIEW visible_listings AS
SELECT l.*, e.season, e.year, p.kind AS place_kind, p.block_id, p.venue_name,
       p.address_raw, p.city, p.county, p.geom_exact
FROM listings l
JOIN events e ON e.id = l.event_id AND e.is_active
JOIN places p ON p.id = l.place_id
WHERE l.status <> 'hidden'
  AND NOT EXISTS (SELECT 1 FROM opt_outs o
                  WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL);

-- Houses: one row per block. No addresses, no per-house coordinates.
CREATE VIEW public_block_pins AS
SELECT
    s.id                                   AS block_id,
    v.season,
    v.year,
    s.display_name                         AS street,
    s.city,
    s.county,
    ST_Y(s.geom_pin::geometry)             AS lat,
    ST_X(s.geom_pin::geometry)             AS lng,
    COUNT(*)                               AS display_count,
    COUNT(*) FILTER (WHERE v.status IN ('verified','claimed')) AS verified_count,
    BOOL_OR(v.has_music_show)              AS any_music_show,
    BOOL_OR(v.candy_flag)                  AS any_candy,
    MAX(v.last_checked_at)                 AS last_checked_at
FROM visible_listings v
JOIN street_blocks s ON s.id = v.block_id
WHERE v.kind = 'house_display'
GROUP BY s.id, v.season, v.year;

-- Public shows: exact venue location is fine.
CREATE VIEW public_shows AS
SELECT
    v.id, v.season, v.year, v.title, v.venue_name, v.address_raw AS address,
    v.city, v.county,
    ST_Y(v.geom_exact::geometry) AS lat,
    ST_X(v.geom_exact::geometry) AS lng,
    v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes,
    v.last_checked_at
FROM visible_listings v
WHERE v.kind = 'public_show';
