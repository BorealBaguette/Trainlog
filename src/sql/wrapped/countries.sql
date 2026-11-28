{{ base }}
, per_country AS (
    SELECT
        key AS code,
        trip_id,
        filtered_datetime >= make_date(:year, 1, 1) AS in_year,
        -- A flight still counts as a visit, but its distance is only split between its two ends.
        CASE
            WHEN trip_type IN ('air', 'helicopter') THEN 0
            WHEN jsonb_typeof(value) = 'number' THEN value::numeric
            ELSE COALESCE((value->>'elec')::numeric, 0) + COALESCE((value->>'nonelec')::numeric, 0)
        END AS meters
    FROM all_trips, LATERAL jsonb_each(NULLIF(countries, '')::jsonb)
    WHERE key <> 'UN'
    AND filtered_datetime < make_date(:year + 1, 1, 1)
),
-- Where a journey began or ended, from the flag every station name starts with
-- (regional indicator letters, U+1F1E6 to U+1F1FF). A country that is in a trip's
-- path but never at either end was only passed through.
stops AS (
    SELECT DISTINCT chr(ascii(substr(station, 1, 1)) - 127397) || chr(ascii(substr(station, 2, 1)) - 127397) AS code
    FROM base_filter, LATERAL (VALUES (origin_station), (destination_station)) AS v (station)
    WHERE ascii(substr(station, 1, 1)) BETWEEN 127462 AND 127487
)
SELECT
    code,
    COUNT(DISTINCT trip_id) FILTER (WHERE in_year) AS trips,
    COALESCE(SUM(meters) FILTER (WHERE in_year), 0) AS meters,
    bool_and(in_year) AS is_new,
    code IN (SELECT code FROM stops) AS stopped
FROM per_country
GROUP BY code
HAVING bool_or(in_year)
ORDER BY meters DESC, trips DESC
