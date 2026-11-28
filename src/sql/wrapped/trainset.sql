{{ base }}
SELECT material_type_advanced AS value, COUNT(*) AS trips, COUNT(*) OVER () AS sets
FROM base_filter
WHERE COALESCE(material_type_advanced, '') <> ''
GROUP BY material_type_advanced
ORDER BY trips DESC
LIMIT 1
