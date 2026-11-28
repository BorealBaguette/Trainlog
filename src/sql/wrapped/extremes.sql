{{ base }}
, bounds AS (
    SELECT b.origin_station, b.destination_station, ST_YMax(p.geom) AS north, ST_YMin(p.geom) AS south
    FROM base_filter b
    JOIN paths p ON p.trip_id = b.trip_id
)
(SELECT 'north' AS kind, origin_station, destination_station, north AS lat FROM bounds ORDER BY north DESC LIMIT 1)
UNION ALL
(SELECT 'south', origin_station, destination_station, south FROM bounds ORDER BY south LIMIT 1)
