-- A flight's timeline beside its trip: what the trip itself does not hold. The trip's own
-- start and end stay its scheduled (ticket) times; this keeps where the times came from and
-- what really happened, from FR24's flight events: leaving the gate, take-off, landing,
-- reaching the gate, and the gates themselves.
--
-- schedule_source says where the trip's start and end came from: 'oag' (prefilled from
-- OAG's schedule), 'user' (typed), 'fr24' (an FR24 import filled them in from what really
-- happened, so they are no schedule and nothing is late against them). Rows with 'oag'
-- are also how OAG-sourced data is found again (OAG's terms: deleted when we stop using it).
--
-- Times are naive UTC, like trips.utc_*.
CREATE TABLE IF NOT EXISTS flight_timelines (
    trip_id         INTEGER PRIMARY KEY REFERENCES trips(trip_id) ON DELETE CASCADE,
    schedule_source TEXT NOT NULL DEFAULT 'user',
    -- The operating flight (AF1680) and its other numbers (DL8324...), as the schedule has them
    flight          TEXT,
    codeshares      JSONB,
    dep_terminal    TEXT,
    arr_terminal    TEXT,
    dep_gate        TEXT,
    arr_gate        TEXT,
    fr24_id         TEXT,
    actual_out      TIMESTAMP,
    actual_off      TIMESTAMP,
    actual_on       TIMESTAMP,
    actual_in       TIMESTAMP,
    -- ICAO of the airport it landed at when that is not the one logged
    diverted_to     TEXT,
    -- A live-tracked flight lands before it reaches its gate: FR24's events are asked for
    -- once this has passed (and then cleared), the next time the trip is looked at
    events_due      TIMESTAMPTZ,
    updated         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- OAG lookups per user and month: a per-user limit, and the site's monthly cap (the sum).
CREATE TABLE IF NOT EXISTS oag_usage (
    username   TEXT NOT NULL,
    month_year TEXT NOT NULL,
    calls      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (username, month_year)
);
