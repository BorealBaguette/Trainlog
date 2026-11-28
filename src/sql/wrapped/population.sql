-- One row of features per traveller for the year: every traveller when :user_id is NULL,
-- else just that one. Feeds the persona ranking and the community slide.
WITH trips_y AS (
    SELECT
        user_id,
        trip_type,
        trip_length,
        countries,
        origin_station,
        destination_station,
        COALESCE(material_type_advanced, '') <> '' AS has_trainset,
        EXTRACT(HOUR FROM COALESCE(start_datetime, utc_start_datetime)) AS hour
    FROM trips
    WHERE NOT is_project
    AND trip_type NOT IN ('accommodation', 'poi', 'restaurant')
    AND COALESCE(utc_start_datetime, start_datetime) >= make_date(:year, 1, 1)
    AND COALESCE(utc_start_datetime, start_datetime) < LEAST(make_date(:year + 1, 1, 1), NOW())
    AND (CAST(:user_id AS integer) IS NULL OR user_id = :user_id)
),
per_user AS (
    SELECT
        user_id,
        COUNT(*) AS trips,
        COALESCE(SUM(trip_length), 0) / 1000 AS km,
        COALESCE(SUM(trip_length) FILTER (WHERE trip_type IN ('air', 'helicopter')), 0) / 1000 AS air_km,
        COUNT(*) FILTER (WHERE trip_type IN ('train', 'tram', 'metro', 'funicular', 'rail')) AS rail_trips,
        COUNT(*) FILTER (WHERE trip_type IN ('train', 'tram', 'metro', 'funicular', 'rail') AND has_trainset) AS trainset_trips,
        COUNT(*) FILTER (WHERE trip_type IN ('tram', 'metro')) AS urban_trips,
        COUNT(*) FILTER (WHERE hour >= 21 OR hour < 5) AS night_trips,
        COUNT(*) FILTER (WHERE hour >= 5 AND hour < 9) AS early_trips
    FROM trips_y
    GROUP BY user_id
),
visited AS (
    SELECT user_id, COUNT(DISTINCT key) AS countries
    FROM trips_y, LATERAL jsonb_object_keys(NULLIF(countries, '')::jsonb) AS key
    WHERE key <> 'UN'
    GROUP BY user_id
),
stations AS (
    SELECT user_id, COUNT(DISTINCT station) AS stations
    FROM trips_y, LATERAL (VALUES (origin_station), (destination_station)) AS v (station)
    GROUP BY user_id
),
routes AS (
    SELECT user_id, MAX(n) AS top_route
    FROM (
        SELECT user_id, COUNT(*) AS n
        FROM trips_y
        WHERE origin_station <> destination_station
        GROUP BY user_id, LEAST(origin_station, destination_station), GREATEST(origin_station, destination_station)
    ) r
    GROUP BY user_id
)
SELECT
    p.*,
    COALESCE(v.countries, 0) AS countries,
    COALESCE(s.stations, 0) AS stations,
    COALESCE(r.top_route, 0) AS top_route
FROM per_user p
LEFT JOIN visited v USING (user_id)
LEFT JOIN stations s USING (user_id)
LEFT JOIN routes r USING (user_id)
