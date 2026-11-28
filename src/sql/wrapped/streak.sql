{{ base }}
, travel_days AS (
    SELECT DISTINCT local_datetime::date AS travel_day FROM base_filter
),
runs AS (
    SELECT travel_day, travel_day - (ROW_NUMBER() OVER (ORDER BY travel_day))::int AS run FROM travel_days
)
SELECT MIN(travel_day) AS streak_start, MAX(travel_day) AS streak_end, COUNT(*) AS days
FROM runs
GROUP BY run
ORDER BY days DESC, streak_start DESC
LIMIT 1
