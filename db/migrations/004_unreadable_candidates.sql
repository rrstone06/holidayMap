-- Discovery sets robots_allowed only once a page has loaded, so a candidate without it could not be read.
UPDATE source_registry SET fail_count = 1
WHERE status = 'candidate' AND discovered_by = 'search' AND robots_allowed IS NULL AND fail_count = 0;
