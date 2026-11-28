{{ base }}
-- A flight would win every distance and speed record, so those are ground-only.
, ground AS (
    SELECT * FROM base_filter WHERE trip_type NOT IN ('air', 'helicopter')
)
(SELECT 'longest' AS kind, origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM ground WHERE trip_length > 0 ORDER BY trip_length DESC LIMIT 1)
UNION ALL
(SELECT 'longest_ride', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM ground WHERE duration > 0 ORDER BY duration DESC LIMIT 1)
UNION ALL
(SELECT 'fastest', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM ground WHERE duration >= 600 AND trip_length * 3.6 / duration < 600
 ORDER BY trip_length / duration DESC LIMIT 1)
UNION ALL
(SELECT 'shortest', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM ground WHERE trip_length > 0 ORDER BY trip_length LIMIT 1)
UNION ALL
(SELECT 'most_delayed', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM base_filter WHERE arrival_delay > 0 ORDER BY arrival_delay DESC LIMIT 1)
UNION ALL
(SELECT 'first', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM base_filter ORDER BY filtered_datetime LIMIT 1)
UNION ALL
(SELECT 'last', origin_station, destination_station, trip_length, duration, arrival_delay, local_datetime
 FROM base_filter ORDER BY filtered_datetime DESC LIMIT 1)
