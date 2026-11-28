{{ base }}
, spans AS (
    SELECT
        trip_id,
        start_datetime AS local_start,
        COALESCE(end_datetime, start_datetime + INTERVAL '1 second' * GREATEST(duration, 3600)) AS local_end
    FROM base_filter
    WHERE start_datetime IS NOT NULL
),
trip_hours AS (
    SELECT trip_id, generate_series(
        date_trunc('hour', local_start), date_trunc('hour', local_end), INTERVAL '1 hour'
    ) AS hour_slot
    FROM spans
),
-- Each trip counts once, split across the parts of the day it spans.
trip_category_hours AS (
    SELECT
        trip_id,
        CASE
            WHEN EXTRACT(HOUR FROM hour_slot) BETWEEN 5 AND 11 THEN 'morning'
            WHEN EXTRACT(HOUR FROM hour_slot) BETWEEN 12 AND 17 THEN 'afternoon'
            WHEN EXTRACT(HOUR FROM hour_slot) BETWEEN 18 AND 21 THEN 'evening'
            ELSE 'night'
        END AS time_category,
        COUNT(*) AS hours
    FROM trip_hours
    GROUP BY 1, 2
)
SELECT time_category, ROUND(SUM(c.hours::float / t.total))::int AS trips
FROM trip_category_hours c
JOIN (SELECT trip_id, SUM(hours) AS total FROM trip_category_hours GROUP BY trip_id) t USING (trip_id)
GROUP BY time_category
