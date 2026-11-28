{{ base }}
-- Lines only, lightly simplified: the renderer simplifies again for the zoom it draws at.
SELECT
    b.trip_type,
    ST_AsGeoJSON(ST_Multi(ST_Simplify(ST_CollectionExtract(ST_Collect(p.geom), 2), 0.0005)), 5) AS geojson
FROM base_filter b
JOIN paths p ON p.trip_id = b.trip_id
GROUP BY b.trip_type
