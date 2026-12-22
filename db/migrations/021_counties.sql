-- States, areas and counties switch on and off separately; searches and scrapes run county by county.
-- regions.county_fips now holds only the counties that are on and have their streets loaded.
CREATE TABLE counties (
    fips             TEXT PRIMARY KEY,
    state            CHAR(2)     NOT NULL,
    name             TEXT        NOT NULL,
    area             TEXT        NOT NULL,                 -- the group it belongs to; becomes a region when switched on
    tz               TEXT        NOT NULL,
    region_id        INT REFERENCES regions(id),
    is_on            BOOLEAN     NOT NULL DEFAULT FALSE,
    blocks_loaded_at TIMESTAMPTZ,
    block_count      INT         NOT NULL DEFAULT 0,
    load_error       TEXT
);
CREATE INDEX counties_state_idx ON counties (state, area);

ALTER TABLE source_registry ADD COLUMN county_fips TEXT REFERENCES counties(fips);  -- NULL: covers its whole region
ALTER TABLE job_runs        ADD COLUMN county_fips TEXT REFERENCES counties(fips);
INSERT INTO settings VALUES ('discovery_queries_per_county_season', '8') ON CONFLICT DO NOTHING;

-- As before, and a county that is switched off takes its places off the map.
CREATE OR REPLACE VIEW visible_listings AS
SELECT l.id, l.place_id, l.event_id, l.kind, l.status, l.confidence, l.title, l.description, l.nightly_hours,
       l.has_music_show, l.candy_flag, l.starts_at, l.rain_date, l.show_status, l.viewing_notes, l.parking_notes,
       l.last_checked_at, l.created_at, l.updated_at, e.season, e.year, p.region_id, p.kind AS place_kind, p.block_id, p.venue_name,
       p.address_raw, p.city, p.county, p.geom_exact, r.tz
FROM listings l
JOIN places p  ON p.id = l.place_id
JOIN regions r ON r.id = p.region_id AND r.is_active
JOIN live_events e ON e.id = l.event_id AND e.region_id = p.region_id
WHERE l.status IN ('unverified', 'verified', 'claimed')
  AND (p.county IS NULL OR p.county = ANY(r.county_fips))
  AND NOT EXISTS (SELECT 1 FROM opt_outs o
                  WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL);
