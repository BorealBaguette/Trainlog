-- PostgreSQL. Trips that can appear on a calendar feed: only those with a real,
-- usable start datetime (precise or date-only), never project trips. The
-- visibility bind param is NULL for the owner's token feed (all visibilities) or
-- a specific value for the public feed. Ordered by start time so events are stable.
SELECT
    trip_id,
    trip_type,
    origin_station,
    destination_station,
    operator,
    line_name,
    start_datetime,
    end_datetime,
    utc_start_datetime,
    utc_end_datetime,
    notes,
    seat,
    reg,
    material_type,
    price,
    currency,
    visibility,
    is_project,
    created,
    last_modified,
    -- The trip's tickets, in the order they were attached (ticket_ids order), so
    -- the feed can show their names (e.g. a pass and its seat reservation).
    COALESCE(
        (SELECT array_agg(t.name ORDER BY array_position(trips.ticket_ids, t.uid))
         FROM tickets t
         WHERE t.uid = ANY(trips.ticket_ids)),
        ARRAY[]::text[]
    ) AS ticket_names,
    -- Route endpoints (true start/end) for the feed's timezone and calendar pin;
    -- always resolved since waypoints are intermediate stops, not the start.
    path_origin.lat AS route_start_lat,
    path_origin.lng AS route_start_lng,
    path_end.lat AS route_end_lat,
    path_end.lng AS route_end_lng
FROM trips
LEFT JOIN LATERAL (
    SELECT ST_Y(ST_StartPoint(geom)) AS lat, ST_X(ST_StartPoint(geom)) AS lng
    FROM paths
    WHERE paths.trip_id = trips.trip_id
    LIMIT 1
) path_origin ON TRUE
LEFT JOIN LATERAL (
    SELECT ST_Y(ST_EndPoint(geom)) AS lat, ST_X(ST_EndPoint(geom)) AS lng
    FROM paths
    WHERE paths.trip_id = trips.trip_id
    LIMIT 1
) path_end ON TRUE
WHERE user_id = :user_id
  AND NOT COALESCE(is_project, FALSE)
  -- Precise trips carry a UTC datetime; date-only trips carry only the local
  -- start_datetime (stored with the 00:00:01 marker). The sentinel -1/1
  -- "unknown" values land before 1971, so this excludes them.
  AND (utc_start_datetime IS NOT NULL OR start_datetime > '1971-01-01')
  {%- if visibility %}
  AND visibility = :visibility
  {%- endif %}
ORDER BY COALESCE(utc_start_datetime, start_datetime), trip_id
