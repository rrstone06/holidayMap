-- Pages gave one run different opening hours, so it was listed more than once at the same venue.
-- Keep the verified copy, else one with a real start time, else the oldest.
UPDATE listings SET status = 'hidden' WHERE id IN (
    SELECT id FROM (
        SELECT l.id, row_number() OVER (
                   PARTITION BY l.place_id, l.event_id, (l.starts_at AT TIME ZONE r.tz)::date, l.runs_until
                   ORDER BY l.status = 'verified' DESC, l.status = 'unverified' DESC,
                            (l.starts_at AT TIME ZONE r.tz)::time = '00:00', l.id) AS copy
        FROM listings l JOIN places p ON p.id = l.place_id JOIN regions r ON r.id = p.region_id
        WHERE l.kind = 'public_show' AND l.runs_until IS NOT NULL AND l.status IN ('review', 'unverified', 'verified')
          AND NOT EXISTS (SELECT 1 FROM opt_outs o WHERE o.address_norm = p.address_norm AND o.confirmed_at IS NOT NULL)
    ) c WHERE copy > 1);
