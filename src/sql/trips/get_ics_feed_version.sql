-- Cheap version token for the ICS feed cache: count + max last_modified.
-- Every add/edit sets last_modified = now() so the max moves; count catches
-- deletion of a non-latest row. Filter mirrors get_ics_feed.sql; visibility is
-- NULL for the owner feed or a specific value for the public feed.
SELECT COUNT(*)::text || ':' || COALESCE(MAX(last_modified)::text, '')
FROM trips
WHERE user_id = :user_id
  AND NOT COALESCE(is_project, FALSE)
  AND (utc_start_datetime IS NOT NULL OR start_datetime > '1971-01-01')
  {%- if visibility %}
  AND visibility = :visibility
  {%- endif %}
