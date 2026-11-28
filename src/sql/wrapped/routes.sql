{{ base }}
-- Both directions of a route count as one.
SELECT
    LEAST(origin_station, destination_station) AS a,
    GREATEST(origin_station, destination_station) AS b,
    COUNT(*) AS trips
FROM base_filter
WHERE origin_station <> destination_station
GROUP BY 1, 2
HAVING COUNT(*) > 1
ORDER BY trips DESC
LIMIT 3
