{{ base }}
SELECT trip_type, COUNT(*) AS trips, COALESCE(SUM(trip_length), 0) AS meters
FROM base_filter
GROUP BY trip_type
ORDER BY meters DESC, trips DESC
