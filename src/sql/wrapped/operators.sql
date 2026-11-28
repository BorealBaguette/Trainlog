{{ base }}
SELECT
    COALESCE(o.short_name, t.raw_name) AS name,
    COUNT(*) AS trips,
    COUNT(*) OVER () AS operator_count,
    (
        SELECT l.logo_url FROM operator_logos l
        WHERE l.operator_id = t.operator_id AND l.logo_url IS NOT NULL
        ORDER BY l.effective_date DESC NULLS LAST, l.uid DESC
        LIMIT 1
    ) AS logo
FROM base_filter b
JOIN trip_operators t ON t.user_id = :user_id AND t.trip_id = b.trip_id
LEFT JOIN operators o ON o.operator_id = t.operator_id
GROUP BY t.operator_id, COALESCE(o.short_name, t.raw_name)
ORDER BY trips DESC
LIMIT 5
