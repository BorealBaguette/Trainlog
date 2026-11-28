{{ base }}
SELECT 'month' AS unit, EXTRACT(MONTH FROM local_datetime)::int AS k, COUNT(*) AS trips
FROM base_filter GROUP BY 2
UNION ALL
SELECT 'weekday', EXTRACT(ISODOW FROM local_datetime)::int, COUNT(*)
FROM base_filter GROUP BY 2
