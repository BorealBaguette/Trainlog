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
)
SELECT
    code,
    COUNT(DISTINCT trip_id) FILTER (WHERE in_year) AS trips,
    COALESCE(SUM(meters) FILTER (WHERE in_year), 0) AS meters,
    bool_and(in_year) AS is_new
FROM per_country
GROUP BY code
HAVING bool_or(in_year)
ORDER BY meters DESC, trips DESC
