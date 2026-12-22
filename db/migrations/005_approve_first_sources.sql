-- One-time bulk approval, asked for by the admin on Dec 22, 2026: every source found so far that loaded.
-- Later finds still wait for an admin (R8). Left out: two sites about Thomasville, Georgia.
UPDATE source_registry SET status = 'active'
WHERE status = 'candidate' AND discovered_by = 'search' AND robots_allowed AND fail_count = 0
  AND created_at < '2026-12-22 19:00:00+00'
  AND url !~ '^https?://(www\.)?(thomasville\.org|timesenterprise\.com)/';
