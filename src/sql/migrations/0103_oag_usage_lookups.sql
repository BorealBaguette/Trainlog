-- OAG usage: what the user is charged apart from what OAG is asked. `calls` stays the
-- requests made (OAG's cost, against the site's monthly cap); `lookups` is the user's
-- monthly allowance: one per search that found flights (src/flight_timeline.py).
ALTER TABLE oag_usage ADD COLUMN IF NOT EXISTS lookups INTEGER NOT NULL DEFAULT 0;
UPDATE oag_usage SET lookups = calls WHERE lookups = 0;
