{{ base }}
-- Both directions of a route count as one; its trip types come most used first.
, per_type AS (
    SELECT
        LEAST(origin_station, destination_station) AS a,
        GREATEST(origin_station, destination_station) AS b,
        trip_type,
        COUNT(*) AS trips,
        COUNT(*) FILTER (WHERE origin_station < destination_station) AS forward
    FROM base_filter
    WHERE origin_station <> destination_station
    GROUP BY 1, 2, 3
)
SELECT a, b, SUM(trips) AS trips, SUM(forward) AS forward, array_agg(trip_type ORDER BY trips DESC, trip_type) AS types
FROM per_type
GROUP BY a, b
HAVING SUM(trips) > 1
ORDER BY trips DESC
LIMIT 3
