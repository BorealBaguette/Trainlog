{{ base }}
SELECT
    COALESCE(o.short_name, t.raw_name) AS name,
    COUNT(*) AS trips,
    COUNT(*) OVER () AS operator_count,
    l.logo_url AS logo,
    l.dark_logo_url AS dark_logo
FROM base_filter b
JOIN trip_operators t ON t.user_id = :user_id AND t.trip_id = b.trip_id
LEFT JOIN operators o ON o.operator_id = t.operator_id
LEFT JOIN LATERAL (
    SELECT logo_url, dark_logo_url FROM operator_logos
    WHERE operator_id = t.operator_id AND logo_url IS NOT NULL
    ORDER BY effective_date DESC NULLS LAST, uid DESC
    LIMIT 1
) l ON true
GROUP BY t.operator_id, COALESCE(o.short_name, t.raw_name), l.logo_url, l.dark_logo_url
ORDER BY trips DESC
LIMIT 5
