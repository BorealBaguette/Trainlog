"""Live tracking of in-progress flights.

A flight logged before it happens has no real route: it is saved as a 2-point LINESTRING
and drawn as a geodesic. While it is airborne FR24 serves the flown-so-far track, so we
fetch it and draw the flown portion for real, leaving only the remainder estimated. Once
it has landed the track is promoted into `paths`, exactly as a manual FR24 import would.

Each trip moves through one life cycle, kept in live_flight_tracks:

    pending / unresolved -> live -> landed (promoted, row deleted)
                                 -> ended  (lost for good; the trip keeps its logged route)

Cost control is the whole design problem here, since a map view must not map 1:1 onto a paid
API call. It is handled by making the refresh floor *per trip and globally shared* rather than
per viewer: however many people are looking at a flight, it is refreshed at most once every
LIVE_POLL_INTERVAL, and that refresh is charged to the traveller. A viewer therefore cannot
burn credits by reloading. See _claim_due_trips for how this is enforced.
"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, jsonify, session
from geopy.distance import geodesic

from py.utils import getDistanceFromPath, interpolate_track_if_gaps
from src.paths import coords_to_ewkt, geom_geojson_to_coords
from src.flight_timeline import schedule_events
from src.pg import pg_session
from src.terrain import point_heights
from src.users import User
from src.utils import check_and_increment_fr24_usage, current_user_is_friend_with, load_config
from src.utils import owner as site_owner

logger = logging.getLogger(__name__)

live_tracks_blueprint = Blueprint("live_tracks", __name__)

# Refresh floor. Enforced in Postgres, not in memory: SimpleCache is per-gunicorn-worker,
# so an in-process guard would let every worker poll independently.
LIVE_POLL_INTERVAL = timedelta(minutes=5)

# Polling window, expressed relative to the trip's own times rather than as a poll count so
# that a long-haul leg is never cut off mid-flight. The grace period is generous because
# delays are normal and the real cost bound is the hard ceiling below, which exists to
# catch a trip whose arrival was mistyped days into the future.
ARRIVAL_GRACE = timedelta(hours=6)
MAX_FLIGHT_WINDOW = timedelta(hours=20)

FR24_BASE = "https://fr24api.flightradar24.com"
FR24_TIMEOUT = 25

# FR24 reports 0 ft for an aircraft on the ground.
GROUND_ALT_M = 50

# Coverage often ends before the runway: radar contact is lost low on the approach, and the
# trail simply stops. An aircraft that went silent this low and this close to its
# destination has landed there.
SIGNAL_LOST = timedelta(minutes=15)
APPROACH_KM = 30
APPROACH_ALT_M = 2000
# Silent this long near its destination, FR24's summary is asked whether the flight is over
# (cheaper than a track, and it knows when it landed) rather than waiting out SIGNAL_LOST.
SUMMARY_AFTER = timedelta(minutes=3)

# Silent this long, far from its destination and well past its arrival: FR24 will not hear
# from it again. Long enough to ride out an oceanic coverage gap.
SIGNAL_GONE = timedelta(minutes=60)
GIVE_UP_AFTER = timedelta(hours=3)


def _fr24_headers():
    config = load_config()
    return {
        "Accept": "application/json",
        "Accept-Version": "v1",
        "Authorization": f"Bearer {config['FR24']['token_auth']}",
    }


def _fr24_epoch(ts):
    """Normalise an FR24 timestamp (ISO 8601 or epoch number) to epoch seconds."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return int(ts)
    try:
        return int(datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _as_utc(value):
    """trips.utc_* columns are naive UTC timestamps, so give them a tzinfo before any
    comparison against an aware 'now'."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _flight_number(trip):
    """The flight number as FR24 writes it: "AF 0012" is "AF12"."""
    number = re.sub(r"\s+", "", trip.get("line_name") or "").upper()
    return re.sub(r"^([A-Z0-9]{2}[A-Z]?)0+(?=\d)", r"\1", number)


def _flight_key(trip):
    """What a resolved FR24 instance belongs to: any change means it is another flight.

    Not trips.last_modified, which any edit (a note typed mid-flight) changes, throwing
    away the resolved aircraft and paying to find it again. The registration only counts
    when it is what the flight is resolved by: otherwise filling it in from FR24 would
    itself look like a change of flight.
    """
    identity = _flight_number(trip) or (trip.get("reg") or "").strip().upper()
    return f"{identity}|{trip['scheduled_dep'].isoformat()}"


# --------------------------------------------------------------------------------------
# Eligibility
# --------------------------------------------------------------------------------------

# Mirrors the delay-adjusted in-progress window used by get_current_trip.sql, narrowed to
# flights that do not already have a real route. COALESCE on route_source because the column
# was added later (0037) and older rows may be NULL rather than 'router'.
_ELIGIBLE_SQL = """
    SELECT t.trip_id,
           t.user_id,
           t.line_name,
           t.reg,
           t.utc_start_datetime AS scheduled_dep,
           ST_Y(ST_StartPoint(p.geom)) AS orig_lat,
           ST_X(ST_StartPoint(p.geom)) AS orig_lng,
           ST_Y(ST_EndPoint(p.geom)) AS dest_lat,
           ST_X(ST_EndPoint(p.geom)) AS dest_lng,
           t.utc_end_datetime + COALESCE(t.arrival_delay, 0) * interval '1 second' AS arr
    FROM trips t
    LEFT JOIN paths p ON p.trip_id = t.trip_id
    WHERE t.trip_id = ANY(:ids)
      AND t.trip_type = 'air'
      AND COALESCE(t.route_source, 'router') <> 'fr24'
      AND t.utc_start_datetime IS NOT NULL
      AND t.utc_end_datetime IS NOT NULL
      AND NOW() >= t.utc_start_datetime + COALESCE(t.departure_delay, 0) * interval '1 second'
      AND NOW() <= LEAST(
            t.utc_end_datetime   + COALESCE(t.arrival_delay, 0)   * interval '1 second'
                                 + :grace,
            t.utc_start_datetime + COALESCE(t.departure_delay, 0) * interval '1 second'
                                 + :max_window)
"""


def eligible_trips(pg, trip_ids):
    """Return (trips, owners) for the subset of trip_ids that are in-progress flights whose
    owner has opted into live tracking.

    The premium/opt-in check cannot be a SQL join: trips live in Postgres while User lives
    in the separate SQLite auth DB. So it is done in two steps, the same way
    get_current_trips_data already filters on appear_on_global.
    """
    if not trip_ids:
        return [], {}
    rows = pg.execute(
        _ELIGIBLE_SQL,
        {
            "ids": [int(t) for t in trip_ids],
            "grace": ARRIVAL_GRACE,
            "max_window": MAX_FLIGHT_WINDOW,
        },
    ).fetchall()
    rows = [dict(r._mapping) for r in rows]
    if not rows:
        return [], {}

    owners = {
        u.uid: u
        for u in User.query.filter(
            User.uid.in_({r["user_id"] for r in rows}), User.premium, User.live_tracking
        ).all()
    }
    trips = []
    for row in rows:
        owner = owners.get(row["user_id"])
        if owner:
            row["username"] = owner.username
            row["fill_details"] = owner.live_tracking_details
            trips.append(row)
    return trips, owners


# --------------------------------------------------------------------------------------
# FR24 calls
# --------------------------------------------------------------------------------------


def _resolve_fr24_id(trip):
    """Find the currently-airborne FR24 flight instance for this trip.

    FR24 ids are per-flight-*instance* and only exist once the flight is live, so this
    cannot be stored at save time and has to be resolved here — once per trip, then cached
    on the live row.

    A flight number can in principle have two instances airborne at once (yesterday's
    delayed long-haul overlapping today's), so when several come back we take the one whose
    ETA is closest to the trip's scheduled arrival.
    """
    flight_number = _flight_number(trip)
    registration = (trip.get("reg") or "").strip().upper()
    if not flight_number and not registration:
        return None  # nothing to resolve against -> caller marks 'unresolved'

    params = (
        {"flights": flight_number} if flight_number else {"registrations": registration}
    )
    if not check_and_increment_fr24_usage(username=trip["username"]):
        return None
    try:
        resp = requests.get(
            f"{FR24_BASE}/api/live/flight-positions/full",
            headers=_fr24_headers(),
            params=params,
            timeout=FR24_TIMEOUT,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("FR24 resolve failed for trip %s: %s", trip["trip_id"], exc)
        return None

    matches = resp.json().get("data", [])
    if not matches:
        return None

    arr = _as_utc(trip["arr"]).timestamp()

    def eta_distance(match):
        eta = _fr24_epoch(match.get("eta"))
        return float("inf") if eta is None else abs(eta - arr)

    return min(matches, key=eta_distance)


def _fetch_summary(fr24_id, username):
    """FR24's summary of a flight instance (flight_ended, datetime_landed...), or None."""
    if not check_and_increment_fr24_usage(username=username):
        return None
    try:
        resp = requests.get(
            f"{FR24_BASE}/api/flight-summary/light",
            headers=_fr24_headers(),
            params={"flight_ids": fr24_id},
            timeout=FR24_TIMEOUT,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("FR24 summary failed for %s: %s", fr24_id, exc)
        return None
    return next((f for f in resp.json().get("data", []) if f.get("fr24_id") == fr24_id), None)


def _fetch_track(fr24_id, username):
    """Fetch the flown-so-far track. Returns (coords, altitude, timestamps) or None.

    Each poll returns the whole trail so far, so the stored track is overwritten rather
    than appended to.
    """
    if not check_and_increment_fr24_usage(username=username):
        return None
    try:
        resp = requests.get(
            f"{FR24_BASE}/api/flight-tracks",
            headers=_fr24_headers(),
            params={"flight_id": fr24_id},
            timeout=FR24_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        logger.warning("FR24 track fetch failed for %s: %s", fr24_id, exc)
        return None

    if not data or "tracks" not in data[0]:
        return None

    # Same shape as the existing import: feet -> metres, timestamp -> epoch seconds, then
    # interpolated so the three arrays stay aligned with the geom vertices.
    enriched = [
        [t["lat"], t["lon"], round((t.get("alt") or 0) * 0.3048, 1), _fr24_epoch(t.get("timestamp"))]
        for t in data[0]["tracks"]
        if "lat" in t and "lon" in t
    ]
    if len(enriched) < 2:
        return None
    # FR24 does not always send them in order (a flight across midnight UTC comes back
    # from midnight on, then the evening before): by time, or the line runs back and forth
    enriched.sort(key=lambda p: p[3] if p[3] is not None else float("-inf"))
    enriched = interpolate_track_if_gaps(enriched, 50)

    coords = [[p[0], p[1]] for p in enriched]
    altitude = [p[2] for p in enriched]
    timestamps = [p[3] for p in enriched]
    return coords, altitude, timestamps


# --------------------------------------------------------------------------------------
# Flight state
# --------------------------------------------------------------------------------------


def _touched_down(altitude):
    """Seen back on the ground after having been up. Two ground points, not one, so a
    single bad 0 ft sample mid-flight cannot end it. (The trail starts on the ground too,
    hence the evidence it went up.)"""
    return (
        len(altitude) > 10
        and max(altitude) > GROUND_ALT_M
        and all(a <= GROUND_ALT_M for a in altitude[-2:])
    )


def _near_destination(trip, fix, alt):
    if trip.get("dest_lat") is None or trip.get("dest_lng") is None:
        return False
    return (
        alt <= APPROACH_ALT_M
        and geodesic(fix, (trip["dest_lat"], trip["dest_lng"])).km <= APPROACH_KM
    )


def _flight_state(trip, coords, altitude, timestamps):
    """'live', 'landed' or 'ended', from the observed trail.

    Never from the clock alone. Landing triggers promotion, which overwrites the trip's
    stored path, so a false positive truncates a real journey: treating "past scheduled
    arrival" as landed did exactly that to any delayed flight, freezing its route at
    wherever the aircraft happened to be.
    """
    if _touched_down(altitude):
        return "landed"
    now = datetime.now(timezone.utc)
    last_seen = timestamps[-1]
    silence = now - datetime.fromtimestamp(last_seen, timezone.utc) if last_seen else timedelta(0)
    if silence >= SIGNAL_LOST and _near_destination(trip, coords[-1], altitude[-1]):
        return "landed"
    # Given up for good (no longer polled): only well past even a late arrival, the delay
    # not always being logged, and a long-haul's coverage gaps lasting an hour.
    if silence >= SIGNAL_GONE and now > _as_utc(trip["arr"]) + GIVE_UP_AFTER:
        return "ended"
    return "live"


def _estimated_arrival(last_fixes, last_times, dest):
    """When an aircraft lost on its approach reached `dest`: the rest of the way at the
    speed between its last two fixes (approach speed when those are missing)."""
    (a, b), (ta, tb) = last_fixes, last_times
    if not tb:
        return None
    moved = geodesic(a, b).meters
    speed = moved / (tb - ta) if ta and tb > ta and moved > 0 else 70
    return round(tb + geodesic(b, dest).meters / max(speed, 40))


# --------------------------------------------------------------------------------------
# Refresh + promotion
# --------------------------------------------------------------------------------------


def _claim_due_trips(pg, trips):
    """Claim the trips that are due a refresh, and return them.

    The claim IS the mutex, and it is what stops a crowd of viewers from each buying an
    FR24 call. Setting last_polled inside a single conditional UPDATE is atomic, so when
    N requests race on the same cold trip exactly one UPDATE matches the WHERE and the
    losers get nothing back and serve the stored row instead.

    last_polled is stamped up front rather than after a successful fetch, so a flight that
    is failing to fetch backs off for the full interval instead of being retried on every
    view.
    """
    if not trips:
        return []
    by_id = {t["trip_id"]: t for t in trips}
    # New rows, plus a fresh start for any row resolved for another flight: a corrected
    # flight number or departure makes the old aircraft worthless.
    pg.execute(
        """
        INSERT INTO live_flight_tracks (trip_id, last_polled, status, flight_key)
        SELECT id, to_timestamp(0), 'pending', key
        FROM unnest(CAST(:ids AS integer[]), CAST(:keys AS text[])) AS k(id, key)
        ON CONFLICT (trip_id) DO UPDATE
        SET fr24_id = NULL, geom = NULL, altitude = NULL, timestamps = NULL, status = 'pending',
            last_polled = to_timestamp(0), flight_key = EXCLUDED.flight_key
        WHERE live_flight_tracks.flight_key IS DISTINCT FROM EXCLUDED.flight_key
        """,
        {"ids": list(by_id), "keys": [_flight_key(t) for t in by_id.values()]},
    )
    rows = pg.execute(
        """
        UPDATE live_flight_tracks
        SET last_polled = NOW(), poll_count = poll_count + 1
        WHERE trip_id = ANY(CAST(:ids AS integer[]))
          AND status <> 'ended'
          -- One interval for every trip, including the ones FR24 currently has no record
          -- of. Being unresolved is the NORMAL state just after scheduled departure —
          -- FR24's live endpoint only knows airborne aircraft, and a trip becomes eligible
          -- while it is still at the gate — so treating that first miss as evidence of a
          -- bad flight number and backing off meant the aircraft took off during the
          -- back-off and the entire climb went unseen.
          AND NOW() - last_polled >= :interval
        RETURNING trip_id, fr24_id
        """,
        {"ids": list(by_id), "interval": LIVE_POLL_INTERVAL},
    ).fetchall()
    return [{**by_id[row["trip_id"]], "fr24_id": row["fr24_id"]} for row in rows]


def _fetch_update(trip):
    """Do the network work for one claimed trip. Runs with no database session open.

    That matters: these are HTTP calls with a 25s timeout each, and holding a connection
    (or a lock) across them would pin it for the whole round trip. It also lets
    check_and_increment_fr24_usage open its own session, which it needs to.
    """
    update = {"fr24_id": trip.get("fr24_id")}
    if not update["fr24_id"]:
        match = _resolve_fr24_id(trip)
        if not match:
            return {"status": "unresolved"}
        update = {
            "fr24_id": match["fr24_id"],
            "aircraft_type": match.get("type"),
            "aircraft_reg": match.get("reg"),
        }

    track = _fetch_track(update["fr24_id"], trip["username"])
    if track is None:
        return {**update, "status": "pending"}

    coords, altitude, timestamps = track
    status = _flight_state(trip, coords, altitude, timestamps)
    landed_at = None
    if (status == "live" and timestamps[-1]
            and datetime.now(timezone.utc).timestamp() - timestamps[-1] >= SUMMARY_AFTER.total_seconds()
            and _near_destination(trip, coords[-1], altitude[-1])):
        summary = _fetch_summary(update["fr24_id"], trip["username"])
        if summary and summary.get("flight_ended"):
            status = "landed"
            landed_at = _fr24_epoch(summary.get("datetime_landed"))
    # A trail never seen in the air (FR24 only heard it taxiing) shows nothing of the
    # flight: the trip keeps the route it was logged with.
    if status == "landed" and max(altitude) <= GROUND_ALT_M:
        status = "ended"
    if status == "landed" and altitude[-1] > GROUND_ALT_M:
        # Lost on the approach: finish the line at the airport it was landing at, when FR24
        # says it landed, else reached at the speed it was last flying.
        dest = [trip["dest_lat"], trip["dest_lng"]]
        timestamps.append(landed_at or _estimated_arrival(coords[-2:], timestamps[-2:], dest))
        coords.append(dest)
        altitude.append(0)
    return {**update, "status": status, "coords": coords, "altitude": altitude, "timestamps": timestamps}


def _promote_to_paths(pg, trip, update):
    """Write the finished track into `paths` and drop the live row.

    After this the trip is indistinguishable from a normal FR24 import, so the user never
    has to run the import by hand for a flight they logged in advance.
    """
    coords = update["coords"]
    pg.execute(
        "DELETE FROM live_flight_tracks WHERE trip_id = :trip_id",
        {"trip_id": trip["trip_id"]},
    )
    pg.execute(
        """
        INSERT INTO paths (trip_id, geom, altitude, timestamps)
        VALUES (:trip_id, ST_GeomFromEWKT(:geom), CAST(:altitude AS jsonb),
                CAST(:timestamps AS jsonb))
        ON CONFLICT (trip_id) DO UPDATE
        SET geom = EXCLUDED.geom,
            altitude = EXCLUDED.altitude,
            timestamps = EXCLUDED.timestamps
        """,
        {
            "trip_id": trip["trip_id"],
            "geom": coords_to_ewkt(coords),
            "altitude": json.dumps(update["altitude"]),
            "timestamps": json.dumps(update["timestamps"]),
        },
    )
    # last_modified too: map clients cache paths in IndexedDB keyed on it, and without the
    # bump they would keep drawing the straight line. getDistanceFromPath returns
    # cumulative metres per vertex; the total is the last one.
    pg.execute(
        """
        UPDATE trips SET route_source = 'fr24', trip_length = :length, last_modified = :now
        WHERE trip_id = :trip_id
        """,
        {"trip_id": trip["trip_id"], "length": getDistanceFromPath(coords)[-1], "now": datetime.now()},
    )
    # Its gates and real times once it has reached its gate (FR24's events, asked later)
    schedule_events(pg, trip["trip_id"], update["fr24_id"])
    logger.info("Promoted live track for trip %s into paths", trip["trip_id"])


def _store_aircraft(pg, trip, update):
    """Cache the resolved instance and, for owners who asked for it, record the aircraft
    FR24 sees flying it: it is known as soon as the flight is, and cannot change after."""
    pg.execute(
        "UPDATE live_flight_tracks SET fr24_id = :fr24_id WHERE trip_id = :trip_id",
        {"trip_id": trip["trip_id"], "fr24_id": update["fr24_id"]},
    )
    if not trip["fill_details"]:
        return
    details = {
        column: update[key]
        for column, key in (("material_type", "aircraft_type"), ("reg", "aircraft_reg"))
        if update.get(key)
    }
    if not details:
        return
    sets = ", ".join(f"{column} = :{column}" for column in details)
    pg.execute(
        f"UPDATE trips SET {sets}, last_modified = :now WHERE trip_id = :trip_id",
        {"trip_id": trip["trip_id"], "now": datetime.now(), **details},
    )


def _store_update(pg, trip, update):
    """Persist one refresh result."""
    status = update["status"]
    if status == "unresolved":
        pg.execute(
            "UPDATE live_flight_tracks SET status = 'unresolved' WHERE trip_id = :trip_id",
            {"trip_id": trip["trip_id"]},
        )
        return

    _store_aircraft(pg, trip, update)
    if status == "pending":
        return
    if status == "landed":
        _promote_to_paths(pg, trip, update)
        return
    if status == "ended":
        pg.execute(
            """
            UPDATE live_flight_tracks SET status = 'ended', geom = NULL, altitude = NULL,
                                          timestamps = NULL
            WHERE trip_id = :trip_id
            """,
            {"trip_id": trip["trip_id"]},
        )
        return

    pg.execute(
        """
        UPDATE live_flight_tracks
        SET geom = ST_GeomFromEWKT(:geom),
            altitude = CAST(:altitude AS jsonb),
            timestamps = CAST(:timestamps AS jsonb),
            status = 'live'
        WHERE trip_id = :trip_id
        """,
        {
            "trip_id": trip["trip_id"],
            "geom": coords_to_ewkt(update["coords"]),
            "altitude": json.dumps(update["altitude"]),
            "timestamps": json.dumps(update["timestamps"]),
        },
    )


def _load_payloads(pg, trip_ids):
    """Read back whatever is currently stored for these trips, in client shape."""
    rows = pg.execute(
        """
        SELECT trip_id, altitude, timestamps, ST_AsGeoJSON(geom) AS geojson,
               EXTRACT(EPOCH FROM last_polled) AS updated
        FROM live_flight_tracks
        WHERE trip_id = ANY(CAST(:ids AS integer[])) AND status = 'live' AND geom IS NOT NULL
        """,
        {"ids": [int(t) for t in trip_ids]},
    ).fetchall()
    payloads = {}
    for row in rows:
        coords = geom_geojson_to_coords(row["geojson"])
        if not coords or len(coords) < 2:
            continue
        payloads[row["trip_id"]] = {
            "trip_id": row["trip_id"],
            "path": coords,
            "altitude": row["altitude"],
            "timestamps": row["timestamps"],
            # When this fix was actually taken. A stored row can be up to one refresh
            # interval old, so the client must not assume "now" — and it cannot derive
            # this from timestamps, which the altitude gate may have stripped.
            "updated": int(row["updated"]) if row["updated"] else None,
        }
    return payloads


def get_live_tracks(trip_ids):
    """Return {trip_id: {path, altitude, timestamps}} for whichever of trip_ids are
    in-progress, opted-in flights. Shared by the endpoint and by the /live_map server-side
    enrichment, so both surfaces get identical geometry and identical cost behaviour.

    Split into three phases so that no database session is ever held across an HTTP call:
    claim (short transaction), fetch (no session), store (short transaction).
    """
    with pg_session() as pg:
        trips, owners = eligible_trips(pg, trip_ids)
        if not trips:
            return {}
        claimed = _claim_due_trips(pg, trips)

    updates = []
    for trip in claimed:
        try:
            updates.append((trip, _fetch_update(trip)))
        except Exception:
            # A live overlay is decoration: never let it break the map it sits on.
            logger.exception("Live track refresh failed for trip %s", trip["trip_id"])

    # One session per store: a failed statement aborts its whole transaction in Postgres,
    # so sharing one would let a single bad trip take down every other trip's write and
    # the final read as well.
    for trip, update in updates:
        try:
            with pg_session() as pg:
                _store_update(pg, trip, update)
        except Exception:
            logger.exception("Storing live track failed for trip %s", trip["trip_id"])

    with pg_session() as pg:
        payloads = _load_payloads(pg, [t["trip_id"] for t in trips])

    # The 3D altitude profile is separately opt-in per owner (see the show_3d gate on the
    # trip page): live tracking must not become a side door that exposes altitude for an
    # owner who only asked for their route to be drawn.
    by_id = {t["trip_id"]: t for t in trips}
    for trip_id, payload in payloads.items():
        trip = by_id[trip_id]
        if not owners[trip["user_id"]].flight_3d:
            payload["altitude"] = None
            payload["timestamps"] = None
            continue
        # The ground under its two airports, for heights above them in the 3D view (FR24's
        # altitude is above the sea)
        ends = [(trip["orig_lat"], trip["orig_lng"]), (trip["dest_lat"], trip["dest_lng"])]
        if all(lat is not None and lng is not None for lat, lng in ends):
            payload["elevations"] = point_heights(ends)
    return payloads


@live_tracks_blueprint.route("/live_tracks/<trip_ids>")
def live_tracks(trip_ids):
    """Live overlay for the given trips.

    Deliberately separate from getTripsPaths: that response is cached client-side in
    IndexedDB keyed on lastLocal, so a track served through it would freeze at whatever
    point a viewer first loaded and never update.
    """
    try:
        ids = [int(t) for t in trip_ids.split(",") if t.strip()]
    except ValueError:
        return jsonify({"error": "invalid trip ids"}), 400
    if not ids or len(ids) > 200:
        return jsonify({"error": "expected between 1 and 200 trip ids"}), 400
    return jsonify(get_live_tracks(_viewable_ids(ids)))


def _viewable_ids(ids):
    """The trips of `ids` this viewer may see, by the trip page's rules
    (processPublicTrips): the owner (and the site owner) sees everything; others only the
    trips of users who share theirs, never a private one, a friends one to friends only.
    The endpoint takes any id, so it must not show the track of a trip whose page is shut."""
    with pg_session() as pg:
        rows = pg.execute(
            "SELECT trip_id, user_id, visibility FROM trips WHERE trip_id = ANY(:ids)",
            {"ids": ids},
        ).fetchall()
    if not rows:
        return []
    users = {u.uid: u for u in User.query.filter(User.uid.in_({r["user_id"] for r in rows})).all()}
    friends, out = {}, []
    for row in rows:
        user = users.get(row["user_id"])
        if not user:
            continue
        if not (session.get(user.username) or session.get(site_owner)):
            if not user.is_public_trips() or row["visibility"] == "private":
                continue
            if row["visibility"] == "friends":
                if user.username not in friends:
                    friends[user.username] = current_user_is_friend_with(user.username)
                if not friends[user.username]:
                    continue
        out.append(row["trip_id"])
    return out
