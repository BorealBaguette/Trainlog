SELECT COALESCE(start_datetime, utc_start_datetime)::date AS day, COUNT(*) AS trips
FROM trips
WHERE NOT is_project
AND trip_type NOT IN ('accommodation', 'poi', 'restaurant')
AND COALESCE(utc_start_datetime, start_datetime) >= make_date(:year, 1, 1)
AND COALESCE(utc_start_datetime, start_datetime) < LEAST(make_date(:year + 1, 1, 1), NOW())
GROUP BY 1
ORDER BY trips DESC
LIMIT 1
