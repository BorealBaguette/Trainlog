{{ base }}
SELECT
    COUNT(*) AS trips,
    COALESCE(SUM(trip_length), 0) AS meters,
    COALESCE(SUM(duration), 0) AS seconds,
    COALESCE(SUM(carbon), 0) AS co2,
    COALESCE(SUM(carbon) FILTER (WHERE trip_type IN ('air', 'helicopter')), 0) AS air_co2,
    COUNT(DISTINCT local_datetime::date) AS travel_days,
    COUNT(*) FILTER (WHERE trip_type IN ('train', 'tram', 'metro', 'funicular', 'rail')) AS rail_trips,
    COUNT(*) FILTER (
        WHERE trip_type IN ('train', 'tram', 'metro', 'funicular', 'rail')
        AND COALESCE(material_type_advanced, '') <> ''
    ) AS trainset_trips,
    COUNT(*) FILTER (
        WHERE trip_type NOT IN ('air', 'helicopter')
        AND end_datetime::date > start_datetime::date
        AND duration >= 4 * 3600
    ) AS nights,
    COUNT(arrival_delay) AS delay_known,
    -- Journeys that run to a timetable. Few people log a delay of 0, so one with no
    -- delay logged counts as on time.
    COUNT(*) FILTER (WHERE trip_type IN (
        'train', 'tram', 'metro', 'funicular', 'rail', 'bus', 'ferry', 'air', 'helicopter', 'aerialway'
    )) AS scheduled,
    COUNT(*) FILTER (
        WHERE trip_type IN ('train', 'tram', 'metro', 'funicular', 'rail', 'bus', 'ferry', 'air', 'helicopter', 'aerialway')
        AND COALESCE(arrival_delay, 0) <= 5 * 60
    ) AS on_time,
    COALESCE(SUM(arrival_delay) FILTER (WHERE arrival_delay > 0), 0) AS delay_seconds,
    -- How many times a border was crossed. A flight's countries are its two ends, so
    -- an international flight is one crossing and a domestic one none.
    COALESCE(SUM(GREATEST((
        SELECT COUNT(*) FROM jsonb_object_keys(NULLIF(countries, '')::jsonb) AS k WHERE k <> 'UN'
    ) - 1, 0)), 0) AS borders,
    (SELECT COALESCE(SUM(trip_length), 0) FROM all_trips) AS lifetime_meters
FROM base_filter
