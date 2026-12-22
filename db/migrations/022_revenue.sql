-- Work Order 002 E: paid attractions, sponsorships, verified towns, stats without cookies or IDs.
-- 'attraction' can't be used as a literal in the transaction that adds it, so everything here compares text.
ALTER TYPE listing_kind ADD VALUE IF NOT EXISTS 'attraction';

CREATE TABLE towns (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL,                       -- the city as listings spell it
    state        CHAR(2) NOT NULL,
    email_domain TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'blocked')),
    requested_by TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE listings
    ADD COLUMN ticket_url       TEXT CHECK (ticket_url ~ '^https?://'),
    ADD COLUMN website_url      TEXT CHECK (website_url ~ '^https?://'),
    ADD COLUMN price_range      TEXT,
    ADD COLUMN town_id          INT REFERENCES towns(id),  -- the town that claimed this show
    ADD COLUMN source_starts_at TIMESTAMPTZ;               -- the start pages give, once a town has changed it
CREATE UNIQUE INDEX listings_attraction_key ON listings (place_id, event_id) WHERE kind NOT IN ('house_display', 'public_show');

CREATE TABLE town_edits (
    id BIGSERIAL PRIMARY KEY, town_id INT NOT NULL REFERENCES towns(id), listing_id BIGINT REFERENCES listings(id) ON DELETE SET NULL,
    email TEXT NOT NULL, action TEXT NOT NULL, before JSONB, after JSONB, at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE sponsorships (
    id         SERIAL PRIMARY KEY,
    business   TEXT NOT NULL,
    contact    TEXT NOT NULL,
    region_id  INT  NOT NULL REFERENCES regions(id),
    season     season_type NOT NULL,
    product    TEXT NOT NULL CHECK (product IN ('featured_pin', 'season_sponsor', 'verified_town')),
    listing_id BIGINT REFERENCES listings(id),
    town_id    INT REFERENCES towns(id),
    starts_on  DATE NOT NULL,
    ends_on    DATE NOT NULL,                              -- the last day it shows
    amount_usd NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (amount_usd >= 0),
    status     TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'canceled')),
    link_url   TEXT CHECK (link_url ~ '^https?://'),
    logo       BYTEA,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (ends_on >= starts_on),
    CHECK ((product = 'featured_pin') = (listing_id IS NOT NULL)),
    CHECK ((product = 'verified_town') = (town_id IS NOT NULL))
);

-- Never a house, never two season sponsors at once in one region.
CREATE FUNCTION sponsorships_guard() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.listing_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM listings l JOIN places p ON p.id = l.place_id JOIN events e ON e.id = l.event_id
        WHERE l.id = NEW.listing_id AND p.kind = 'venue' AND l.kind <> 'house_display'
          AND p.region_id = NEW.region_id AND e.season = NEW.season) THEN
        RAISE EXCEPTION 'only a venue in this area and season can be sponsored' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.product = 'season_sponsor' AND NEW.status = 'active' THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('season_sponsor', 0));
        IF EXISTS (SELECT 1 FROM sponsorships s WHERE s.id <> NEW.id AND s.product = 'season_sponsor' AND s.status = 'active'
                   AND s.region_id = NEW.region_id AND s.season = NEW.season
                   AND s.starts_on <= NEW.ends_on AND s.ends_on >= NEW.starts_on) THEN
            RAISE EXCEPTION 'this area already has a sponsor for those days' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER sponsorships_guard_trg BEFORE INSERT OR UPDATE ON sponsorships
FOR EACH ROW EXECUTE FUNCTION sponsorships_guard();

CREATE VIEW live_sponsorships AS
SELECT s.* FROM sponsorships s JOIN regions r ON r.id = s.region_id AND r.is_active
WHERE s.status = 'active' AND local_today(r.tz) BETWEEN s.starts_on AND s.ends_on;

-- Venue listings with what E adds. Internal: the public views below pick from it.
CREATE VIEW venue_listings AS
SELECT v.id, v.region_id, v.season, v.year, v.kind::text AS kind, v.title, v.venue_name, v.address_raw AS address, v.city, v.county,
       ST_Y(v.geom_exact::geometry) AS lat, ST_X(v.geom_exact::geometry) AS lng,
       v.starts_at, v.rain_date, v.show_status, v.viewing_notes, v.parking_notes, v.last_checked_at, v.tz, l.runs_until,
       v.nightly_hours, COALESCE(t.status = 'approved', FALSE) AS official,
       EXISTS (SELECT 1 FROM live_sponsorships s WHERE s.region_id = v.region_id AND s.season = v.season
               AND (s.listing_id = v.id OR (s.town_id = l.town_id AND t.status = 'approved'))) AS featured,
       l.ticket_url, l.website_url, l.price_range
FROM visible_listings v JOIN listings l ON l.id = v.id LEFT JOIN towns t ON t.id = l.town_id
WHERE v.place_kind = 'venue';

CREATE OR REPLACE VIEW public_shows AS
SELECT id, region_id, season, year, title, venue_name, address, city, county, lat, lng, starts_at, rain_date, show_status,
       viewing_notes, parking_notes, last_checked_at, tz, runs_until, nightly_hours, official, featured
FROM venue_listings WHERE kind = 'public_show';

CREATE VIEW public_attractions AS
SELECT id, region_id, season, year, title, venue_name, address, city, county, lat, lng, starts_at, rain_date, show_status,
       viewing_notes, parking_notes, last_checked_at, tz, runs_until, nightly_hours, official, featured,
       ticket_url, website_url, price_range
FROM venue_listings
WHERE kind = 'attraction' AND season <> 'july4' AND local_today(tz) <= COALESCE(runs_until, (starts_at AT TIME ZONE tz)::date);

CREATE VIEW public_sponsors AS
SELECT id, region_id, season, business AS name, link_url AS link, logo FROM live_sponsorships WHERE product = 'season_sponsor';

CREATE OR REPLACE VIEW public_regions AS
SELECT r.id, r.name, r.state,
       array_agg(DISTINCT x.season::text)  AS seasons,
       SUM(x.displays)::int AS display_count,
       SUM(x.shows)::int    AS show_count,
       MIN(x.lng) AS min_lng, MIN(x.lat) AS min_lat, MAX(x.lng) AS max_lng, MAX(x.lat) AS max_lat
FROM (SELECT region_id, season, lat, lng, display_count AS displays, 0 AS shows FROM public_block_pins
      UNION ALL
      SELECT region_id, season, lat, lng, 0, 1 FROM public_shows
      UNION ALL
      SELECT region_id, season, lat, lng, 0, 1 FROM public_attractions) x
JOIN regions r ON r.id = x.region_id
GROUP BY r.id;
GRANT SELECT ON public_attractions, public_sponsors TO hm_public;

-- Daily totals only: no visitor, address or time of day. Blocks are counted per region, not one by one.
CREATE TABLE daily_stats (
    day        DATE NOT NULL,
    region_id  INT  NOT NULL REFERENCES regions(id),
    subject    TEXT NOT NULL CHECK (subject IN ('listing', 'block', 'sponsor')),
    subject_id BIGINT NOT NULL,                            -- 0 for blocks
    event      TEXT NOT NULL CHECK (event IN ('view', 'ticket', 'website', 'directions')),
    n          INT  NOT NULL DEFAULT 1,
    PRIMARY KEY (day, region_id, subject, subject_id, event)
);

-- Pages read before dates without a time were accepted: read them again.
DELETE FROM fetched_docs;
