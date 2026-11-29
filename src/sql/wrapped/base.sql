-- Journeys only: stays, points of interest and restaurants are places, not trips.
WITH all_trips AS (
    SELECT
        trips.*,
        COALESCE(utc_start_datetime, start_datetime) AS filtered_datetime,
        COALESCE(start_datetime, utc_start_datetime) AS local_datetime,
        -- Durations over 10 days are typos, not journeys.
        CASE WHEN d.raw BETWEEN 0 AND 10 * 24 * 3600 THEN d.raw ELSE 0 END AS duration
    FROM trips,
    LATERAL (
        SELECT COALESCE(
            -- The stored times are the timetable's; the delays make it the real ride.
            EXTRACT(EPOCH FROM (utc_end_datetime - utc_start_datetime))
                + COALESCE(arrival_delay, 0) - COALESCE(departure_delay, 0),
            manual_trip_duration,
            estimated_trip_duration,
            0
        ) AS raw
    ) d
    WHERE user_id = :user_id
    AND NOT is_project
    AND trip_type NOT IN ('accommodation', 'poi', 'restaurant')
    AND COALESCE(utc_start_datetime, start_datetime) < NOW()
),
base_filter AS (
    SELECT * FROM all_trips
    WHERE filtered_datetime >= make_date(:year, 1, 1)
    AND filtered_datetime < make_date(:year + 1, 1, 1)
    -- :until cuts a past year at the same moment as today, to compare like with like
    AND filtered_datetime < COALESCE(CAST(:until AS timestamp), 'infinity')
)
