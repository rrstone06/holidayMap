-- The scraper looks up a venue's address once, and later pages that name the venue find the place it moved to.
ALTER TABLE places ADD COLUMN address_searched_at TIMESTAMPTZ,
                   ADD COLUMN located_at_id BIGINT REFERENCES places(id);
