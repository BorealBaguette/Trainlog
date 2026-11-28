{{ base }}
, visits AS (
    SELECT origin_station AS station, filtered_datetime FROM all_trips
    UNION ALL
    SELECT destination_station, filtered_datetime FROM all_trips
),
seen AS (
    SELECT station, MIN(filtered_datetime) AS first_seen
    FROM visits
    WHERE filtered_datetime < make_date(:year + 1, 1, 1)
    GROUP BY station
    HAVING MAX(filtered_datetime) >= make_date(:year, 1, 1)
)
SELECT
    COUNT(*) AS stations,
    COUNT(*) FILTER (WHERE first_seen >= make_date(:year, 1, 1)) AS new_stations
FROM seen
