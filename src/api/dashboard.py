import logging
import time
from datetime import date, datetime

from flask import Blueprint, jsonify, request

from src.api.motis import trip_runs
from src.currency import get_available_currencies, get_exchange_rate
from src.pg import pg_session
from src.sql import wrapped as wrapped_sql
from src.trips.utils import get_current_trip_id
from src.users import Friendship, User
from src.utils import get_user_id, login_required

logger = logging.getLogger(__name__)

dashboard_blueprint = Blueprint("user_dashboard", __name__)

# Simple in-process cache: {key: (timestamp, data)}
_cache = {}
_CACHE_TTL = 300  # 5 minutes


def _cache_get(key):
    entry = _cache.get(key)
    if entry and time.time() - entry[0] < _CACHE_TTL:
        return entry[1]
    return None


def _cache_set(key, data):
    _cache[key] = (time.time(), data)


def to_utc_str(dt):
    # utc_*_datetime may be timezone-aware or naive; normalise to strings
    # that JS can parse as UTC by ensuring a trailing "Z".
    if not dt:
        return None
    s = dt.isoformat()
    if not s.endswith("Z") and "+" not in s and s[-6] not in ("+", "-"):
        s += "Z"
    return s


@dashboard_blueprint.route("/u/<username>/dashboard_totals")
@login_required
def dashboard_totals(username):
    """All-time hero bar stats: trips, km, countries, duration."""
    user_id = get_user_id(username)
    with pg_session() as pg:
        row = pg.execute(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE COALESCE(utc_start_datetime, start_datetime) < NOW()
                    AND NOT is_project
                ) AS total_trips,
                COALESCE(SUM(trip_length) FILTER (
                    WHERE COALESCE(utc_start_datetime, start_datetime) < NOW()
                    AND NOT is_project
                ), 0) / 1000 AS total_km,
                COALESCE(SUM(
                    CASE WHEN COALESCE(utc_start_datetime, start_datetime) < NOW()
                              AND NOT is_project
                    THEN COALESCE(
                        EXTRACT(EPOCH FROM (utc_end_datetime - utc_start_datetime)),
                        manual_trip_duration,
                        estimated_trip_duration,
                        0
                    )
                    ELSE 0 END
                ), 0) AS total_duration_sec
            FROM trips
            WHERE user_id = :uid
            """,
            {"uid": user_id},
        ).fetchone()

        countries_row = pg.execute(
            """
            SELECT COUNT(DISTINCT country_code) AS country_count
            FROM (
                SELECT key AS country_code
                FROM trips,
                LATERAL jsonb_each(countries::jsonb)
                WHERE user_id = :uid
                  AND COALESCE(utc_start_datetime, start_datetime) < NOW()
                  AND NOT is_project
                  AND countries IS NOT NULL
                  AND key != 'UN'
                  AND length(key) = 2
            ) cc
            """,
            {"uid": user_id},
        ).fetchone()

    return jsonify(
        {
            "total_trips": int(row.total_trips or 0),
            "total_km": int(row.total_km or 0),
            "total_duration_sec": int(row.total_duration_sec or 0),
            "country_count": int(countries_row.country_count or 0),
        }
    )


# Recent and upcoming trips on the dashboard: both panels show the same number
# and fold the same number more behind "show more".
DASHBOARD_TRIPS_SHOWN = 5
DASHBOARD_TRIPS_MORE = 3
DASHBOARD_TRIPS_FETCHED = DASHBOARD_TRIPS_SHOWN + DASHBOARD_TRIPS_MORE


@dashboard_blueprint.route("/u/<username>/dashboard_trips")
@login_required
def dashboard_trips(username):
    """Next 8 upcoming and last 8 recent trips, split cleanly at NOW().

    Each panel shows DASHBOARD_TRIPS_SHOWN and folds the rest behind "show
    more" (templates/dashboard.html)."""
    user_id = get_user_id(username)

    def row_to_dict(r):
        return {
            "trip_id": r.trip_id,
            "origin": r.origin_station,
            "destination": r.destination_station,
            "start": r.start_datetime.isoformat() if r.start_datetime else None,
            "utc_start": to_utc_str(r.utc_start_datetime),
            "end": r.end_datetime.isoformat() if r.end_datetime else None,
            "utc_end": to_utc_str(r.utc_end_datetime),
            "operator": r.operator,
            "trip_length": r.trip_length,
            "type": r.trip_type,
        }

    with pg_session() as pg:
        upcoming_rows = pg.execute(
            """
            SELECT trip_id, origin_station, destination_station,
                   start_datetime, end_datetime,
                   utc_start_datetime, utc_end_datetime,
                   operator, trip_length, trip_type
            FROM trips
            WHERE user_id = :uid
              AND is_project = false
              AND COALESCE(utc_start_datetime, start_datetime) > NOW()
            ORDER BY COALESCE(utc_start_datetime, start_datetime) ASC
            LIMIT :limit
            """,
            {"uid": user_id, "limit": DASHBOARD_TRIPS_FETCHED},
        ).fetchall()

        recent_rows = pg.execute(
            """
            SELECT trip_id, origin_station, destination_station,
                   start_datetime, end_datetime,
                   utc_start_datetime, utc_end_datetime,
                   operator, trip_length, trip_type
            FROM trips
            WHERE user_id = :uid
              AND is_project = false
              AND COALESCE(utc_start_datetime, start_datetime) <= NOW()
            ORDER BY COALESCE(utc_start_datetime, start_datetime) DESC
            LIMIT :limit
            """,
            {"uid": user_id, "limit": DASHBOARD_TRIPS_FETCHED},
        ).fetchall()

    return jsonify(
        {
            "upcoming": [row_to_dict(r) for r in upcoming_rows],
            "recent": [row_to_dict(r) for r in recent_rows],
            "shown": DASHBOARD_TRIPS_SHOWN,
        }
    )


@dashboard_blueprint.route("/u/<username>/dashboard_current_trip")
@login_required
def dashboard_current_trip(username):
    """The user's trip in progress, or null."""
    trip_id = get_current_trip_id(username)
    if trip_id is None:
        return jsonify(None)
    with pg_session() as pg:
        r = pg.execute(
            """
            SELECT origin_station, destination_station, operator, line_name,
                   trip_type, start_datetime, end_datetime,
                   utc_start_datetime, utc_end_datetime,
                   departure_delay, arrival_delay, waypoints
            FROM trips
            WHERE trip_id = :trip_id
            """,
            {"trip_id": trip_id},
        ).fetchone()
    return jsonify(
        {
            "origin_station": r.origin_station,
            "destination_station": r.destination_station,
            "operator": r.operator,
            "line_name": r.line_name,
            "type": r.trip_type,
            "start_datetime": to_utc_str(r.start_datetime),
            "end_datetime": to_utc_str(r.end_datetime),
            "utc_start_datetime": to_utc_str(r.utc_start_datetime),
            "utc_end_datetime": to_utc_str(r.utc_end_datetime),
            "departure_delay": r.departure_delay,
            "arrival_delay": r.arrival_delay,
            "waypoints": r.waypoints,
            # Every stop names its Transitous run: its live delays can be loaded
            # (/current/live).
            "live_refresh": bool(trip_runs(r.waypoints)),
        }
    )


@dashboard_blueprint.route("/u/<username>/dashboard_friends")
@login_required
def dashboard_friends(username):
    """Friends' last 5 trips and friends currently traveling."""
    user = User.query.filter_by(username=username).first_or_404()

    # Get accepted friends from SQLite (authDb)
    friends = (
        User.query.join(
            Friendship,
            ((Friendship.user_id == user.uid) & (Friendship.friend_id == User.uid))
            | ((Friendship.friend_id == user.uid) & (Friendship.user_id == User.uid)),
        )
        .filter(Friendship.accepted != None)  # noqa: E711
        .all()
    )

    if not friends:
        return jsonify(
            {"recent": [], "upcoming": [], "current": [], "has_friends": False}
        )

    friend_ids = [f.uid for f in friends]
    friend_usernames = {f.uid: f.username for f in friends}

    def trip_dict(r):
        return {
            "trip_id": r.trip_id,
            "username": friend_usernames.get(r.user_id, "?"),
            "origin": r.origin_station,
            "destination": r.destination_station,
            "start": r.start_datetime.isoformat() if r.start_datetime else None,
            "operator": r.operator,
            "km": int((r.trip_length or 0) / 1000),
            "type": r.trip_type,
        }

    with pg_session() as pg:
        recent_rows = pg.execute(
            """
            SELECT trip_id, user_id, origin_station, destination_station,
                   start_datetime, operator, trip_length, trip_type
            FROM trips
            WHERE user_id = ANY(:ids)
              AND is_project = false
              AND visibility IN ('public', 'friends')
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            ORDER BY COALESCE(utc_start_datetime, start_datetime) DESC
            LIMIT 5
            """,
            {"ids": friend_ids},
        ).fetchall()

        upcoming_rows = pg.execute(
            """
            SELECT trip_id, user_id, origin_station, destination_station,
                   start_datetime, operator, trip_length, trip_type
            FROM trips
            WHERE user_id = ANY(:ids)
              AND is_project = false
              AND visibility IN ('public', 'friends')
              AND COALESCE(utc_start_datetime, start_datetime) > NOW()
            ORDER BY COALESCE(utc_start_datetime, start_datetime) ASC
            LIMIT 5
            """,
            {"ids": friend_ids},
        ).fetchall()

        current_rows = pg.execute(
            """
            SELECT trip_id, user_id, origin_station, destination_station,
                   start_datetime, operator, trip_length, trip_type
            FROM trips
            WHERE user_id = ANY(:ids)
              AND is_project = false
              AND visibility IN ('public', 'friends')
              AND COALESCE(utc_start_datetime, start_datetime)
                  + COALESCE(departure_delay, 0) * interval '1 second' <= NOW()
              AND COALESCE(utc_end_datetime, end_datetime)
                  + COALESCE(arrival_delay, 0) * interval '1 second' >= NOW()
            """,
            {"ids": friend_ids},
        ).fetchall()

    return jsonify(
        {
            "recent": [trip_dict(r) for r in recent_rows],
            "upcoming": [trip_dict(r) for r in upcoming_rows],
            "current": [trip_dict(r) for r in current_rows],
            "has_friends": True,
        }
    )


@dashboard_blueprint.route("/u/<username>/dashboard_leaderboard")
@login_required
def dashboard_leaderboard(username):
    """Per-type rank among all users by km (regardless of leaderboard opt-in)."""
    user_id = get_user_id(username)
    try:
        year = int(request.args.get("year", 0)) or None
    except (ValueError, TypeError):
        year = None

    year_filter = (
        "AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr"
        if year
        else ""
    )
    p = {"uid": user_id, "yr": year} if year else {"uid": user_id}

    with pg_session() as pg:
        rows = pg.execute(
            f"""
            WITH all_totals AS (
                SELECT user_id, trip_type,
                       COUNT(*) AS trips,
                       COALESCE(SUM(trip_length), 0) AS total_length
                FROM trips
                WHERE COALESCE(utc_start_datetime, start_datetime) < NOW()
                  AND NOT is_project
                  {year_filter}
                GROUP BY user_id, trip_type
                UNION ALL
                SELECT user_id, 'all' AS trip_type,
                       COUNT(*) AS trips,
                       COALESCE(SUM(trip_length), 0) AS total_length
                FROM trips
                WHERE COALESCE(utc_start_datetime, start_datetime) < NOW()
                  AND NOT is_project
                  {year_filter}
                GROUP BY user_id
            ),
            ranked AS (
                SELECT user_id, trip_type, trips, total_length,
                       RANK() OVER (PARTITION BY trip_type ORDER BY total_length DESC) AS km_rank,
                       RANK() OVER (PARTITION BY trip_type ORDER BY trips DESC) AS trips_rank,
                       COUNT(*) OVER (PARTITION BY trip_type) AS total_users
                FROM all_totals
            )
            SELECT trip_type, trips, total_length, km_rank, trips_rank, total_users
            FROM ranked
            WHERE user_id = :uid
            ORDER BY trip_type
            """,
            p,
        ).fetchall()

    by_type = {
        r.trip_type: {
            "km_rank": int(r.km_rank),
            "trips_rank": int(r.trips_rank),
            "total": int(r.total_users),
            "trips": int(r.trips),
            "km": int((r.total_length or 0) / 1000),
        }
        for r in rows
    }
    return jsonify(by_type)


@dashboard_blueprint.route("/u/<username>/dashboard_years")
@login_required
def dashboard_years(username):
    """List of years the user has trip data for."""
    user_id = get_user_id(username)
    with pg_session() as pg:
        rows = pg.execute(
            """
            SELECT DISTINCT EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime))::int AS year
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            ORDER BY year DESC
            """,
            {"uid": user_id},
        ).fetchall()
    return jsonify({"years": [r.year for r in rows]})


def _asked_currency(value):
    """A ?currency= code the money can be converted to, or None."""
    code = (value or "").strip().upper()
    if not code:
        return None
    supported = {"EUR"} | {c["currency"] for c in get_available_currencies()}
    return code if code in supported else None


@dashboard_blueprint.route("/u/<username>/dashboard_year")
@login_required
def dashboard_year(username):
    """Highlights & records data for a given year (or all-time), cached 5 min."""
    current_year = datetime.now().year
    try:
        selected_year = int(request.args.get("year", current_year))
    except (ValueError, TypeError):
        selected_year = current_year

    user_obj = User.query.filter_by(username=username).first()
    user_currency = user_obj.user_currency if user_obj else "EUR"
    # The app can ask for its own currency setting instead of the account's.
    asked_currency = _asked_currency(request.args.get("currency"))
    if asked_currency:
        user_currency = asked_currency

    cache_key = f"dashboard_year:{username}:{selected_year}:{user_currency}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    is_current_year = selected_year == current_year
    # For current year: cut off at today (YTD). For past years: include full year.
    if is_current_year:
        cutoff = datetime.now()
        prev_cutoff = datetime(
            current_year - 1,
            datetime.now().month,
            datetime.now().day,
            datetime.now().hour,
            datetime.now().minute,
        )
    else:
        cutoff = datetime(selected_year, 12, 31, 23, 59, 59)
        prev_cutoff = datetime(selected_year - 1, 12, 31, 23, 59, 59)

    user_id = get_user_id(username)
    # The year's totals, counted the way Wrapped counts them.
    with pg_session() as pg:
        params = {"user_id": user_id, "year": selected_year, "until": None}
        totals = pg.execute(wrapped_sql.totals(), params).fetchone()
        months = [r for r in pg.execute(wrapped_sql.calendar(), params).fetchall() if r.unit == "month"]
    busiest = max(months, key=lambda r: r.trips, default=None)

    def pct_change(new_val, old_val):
        if not old_val:
            return None
        return round((new_val - old_val) / old_val * 100)

    _SPEED_EXPR = """
        COALESCE(
            EXTRACT(EPOCH FROM (utc_end_datetime - utc_start_datetime)),
            manual_trip_duration,
            estimated_trip_duration
        )
    """

    p = {
        "uid": user_id,
        "yr": selected_year,
        "cutoff": cutoff,
        "prev_cutoff": prev_cutoff,
    }

    with pg_session() as pg:
        # ── This year card ────────────────────────────────────────────────────
        ytd_row = pg.execute(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
                    AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
                    AND NOT is_project
                ) AS this_ytd_trips,
                COALESCE(SUM(trip_length) FILTER (
                    WHERE EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
                    AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
                    AND NOT is_project
                ), 0) / 1000 AS this_ytd_km,
                COUNT(*) FILTER (
                    WHERE EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr - 1
                    AND COALESCE(utc_start_datetime, start_datetime) <= :prev_cutoff
                    AND NOT is_project
                ) AS prev_ytd_trips,
                COALESCE(SUM(trip_length) FILTER (
                    WHERE EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr - 1
                    AND COALESCE(utc_start_datetime, start_datetime) <= :prev_cutoff
                    AND NOT is_project
                ), 0) / 1000 AS prev_ytd_km
            FROM trips WHERE user_id = :uid
            """,
            p,
        ).fetchone()

        # ── Top operators ─────────────────────────────────────────────────────
        # Read from the pre-resolved trip_operators rather than re-splitting the
        # comma-separated text, so SBB/CFF/FFS count as one operator. Grouping is by
        # operator_id, with unresolved spellings falling back to their own text; the
        # display name and logo are resolved afterwards, for the three rows that
        # survive the LIMIT rather than for every trip.
        top_ops_alltime = pg.execute(
            """
            WITH per_member AS (
                SELECT COALESCE(-o.group_id, tv.operator_id) AS grouping_id,
                       tv.operator_id,
                       CASE WHEN tv.operator_id IS NULL THEN tv.raw_name END AS unresolved_name,
                       COUNT(*) AS trips
                FROM trip_operators tv
                JOIN trips t ON t.trip_id = tv.trip_id
                LEFT JOIN operators o ON o.operator_id = tv.operator_id
                WHERE tv.user_id = :uid
                  AND COALESCE(t.utc_start_datetime, t.start_datetime) < NOW()
                  AND NOT t.is_project
                GROUP BY 1, 2, 3
            ),
            totals AS (
                SELECT grouping_id, unresolved_name, SUM(trips) AS trips
                FROM per_member
                GROUP BY grouping_id, unresolved_name
                ORDER BY trips DESC
                LIMIT 3
            ),
            display AS (
                -- Grouped operators are named after the member this user logs most,
                -- so the row reads in their own flavour (CFF rather than SBB).
                SELECT DISTINCT ON (grouping_id) grouping_id, operator_id
                FROM per_member
                WHERE operator_id IS NOT NULL
                ORDER BY grouping_id, trips DESC, operator_id
            )
            SELECT COALESCE(o.short_name, totals.unresolved_name) AS operator,
                   totals.trips,
                   (SELECT l.logo_url FROM operator_logos l
                    WHERE l.operator_id = d.operator_id
                    ORDER BY l.effective_date DESC NULLS LAST, l.uid DESC
                    LIMIT 1) AS logo
            FROM totals
            LEFT JOIN display d ON d.grouping_id = totals.grouping_id
            LEFT JOIN operators o ON o.operator_id = d.operator_id
            ORDER BY totals.trips DESC
            """,
            p,
        ).fetchall()

        top_ops_ytd = pg.execute(
            """
            WITH per_member AS (
                SELECT COALESCE(-o.group_id, tv.operator_id) AS grouping_id,
                       tv.operator_id,
                       CASE WHEN tv.operator_id IS NULL THEN tv.raw_name END AS unresolved_name,
                       COUNT(*) AS trips
                FROM trip_operators tv
                JOIN trips t ON t.trip_id = tv.trip_id
                LEFT JOIN operators o ON o.operator_id = tv.operator_id
                WHERE tv.user_id = :uid
                  AND EXTRACT(YEAR FROM COALESCE(t.utc_start_datetime, t.start_datetime)) = :yr
                  AND COALESCE(t.utc_start_datetime, t.start_datetime) <= :cutoff
                  AND NOT t.is_project
                GROUP BY 1, 2, 3
            ),
            totals AS (
                SELECT grouping_id, unresolved_name, SUM(trips) AS trips
                FROM per_member
                GROUP BY grouping_id, unresolved_name
                ORDER BY trips DESC
                LIMIT 3
            ),
            display AS (
                -- Grouped operators are named after the member this user logs most,
                -- so the row reads in their own flavour (CFF rather than SBB).
                SELECT DISTINCT ON (grouping_id) grouping_id, operator_id
                FROM per_member
                WHERE operator_id IS NOT NULL
                ORDER BY grouping_id, trips DESC, operator_id
            )
            SELECT COALESCE(o.short_name, totals.unresolved_name) AS operator,
                   totals.trips,
                   (SELECT l.logo_url FROM operator_logos l
                    WHERE l.operator_id = d.operator_id
                    ORDER BY l.effective_date DESC NULLS LAST, l.uid DESC
                    LIMIT 1) AS logo
            FROM totals
            LEFT JOIN display d ON d.grouping_id = totals.grouping_id
            LEFT JOIN operators o ON o.operator_id = d.operator_id
            ORDER BY totals.trips DESC
            """,
            p,
        ).fetchall()

        # ── Top routes ────────────────────────────────────────────────────────
        top_routes_alltime = pg.execute(
            """
            SELECT origin_station || ' → ' || destination_station AS name, COUNT(*) AS count
            FROM trips
            WHERE user_id = :uid
              AND origin_station IS NOT NULL AND origin_station != ''
              AND destination_station IS NOT NULL AND destination_station != ''
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
              AND NOT is_project
            GROUP BY origin_station, destination_station ORDER BY count DESC LIMIT 3
            """,
            p,
        ).fetchall()

        top_routes_ytd = pg.execute(
            """
            SELECT origin_station || ' → ' || destination_station AS name, COUNT(*) AS count
            FROM trips
            WHERE user_id = :uid
              AND origin_station IS NOT NULL AND origin_station != ''
              AND destination_station IS NOT NULL AND destination_station != ''
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
              AND NOT is_project
            GROUP BY origin_station, destination_station ORDER BY count DESC LIMIT 3
            """,
            p,
        ).fetchall()

        # ── Top countries ─────────────────────────────────────────────────────
        # Ordered as on the countries leaderboard: by km on the ground, with
        # km flown only breaking ties. A flight puts half its distance on each
        # end country, so a country only flown to would otherwise outrank ones
        # travelled through. `km` is still the total of both.
        _country_km = """
            CASE WHEN jsonb_typeof(value) = 'number' THEN value::numeric
                 ELSE (value->>'elec')::numeric + COALESCE((value->>'nonelec')::numeric, 0)
            END
        """
        _countries_base = f"""
            SELECT key AS country_code,
                   COALESCE(SUM({_country_km}), 0) / 1000 AS km,
                   COALESCE(SUM({_country_km})
                       FILTER (WHERE trip_type NOT IN ('air', 'helicopter')), 0) AS ground_km,
                   COALESCE(SUM({_country_km})
                       FILTER (WHERE trip_type IN ('air', 'helicopter')), 0) AS flight_km
            FROM trips, LATERAL jsonb_each(countries::jsonb)
            WHERE user_id = :uid AND NOT is_project
              AND countries IS NOT NULL
              AND key != 'UN' AND length(key) = 2
        """
        _countries_order = " GROUP BY key ORDER BY ground_km DESC, flight_km DESC"
        top_countries_alltime = pg.execute(
            _countries_base
            + " AND COALESCE(utc_start_datetime, start_datetime) < NOW()"
            + _countries_order,
            p,
        ).fetchall()

        top_countries_ytd = pg.execute(
            _countries_base
            + " AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr"
            " AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff"
            + _countries_order,
            p,
        ).fetchall()

        # ── Longest trip ──────────────────────────────────────────────────────
        longest_alltime = pg.execute(
            """
            SELECT origin_station, destination_station, trip_length
            FROM trips
            WHERE user_id = :uid AND NOT is_project AND trip_length > 0
              AND trip_type NOT IN ('accommodation', 'poi', 'restaurant')
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            ORDER BY trip_length DESC LIMIT 1
            """,
            p,
        ).fetchone()

        longest_ytd = pg.execute(
            """
            SELECT origin_station, destination_station, trip_length
            FROM trips
            WHERE user_id = :uid AND NOT is_project AND trip_length > 0
              AND trip_type NOT IN ('accommodation', 'poi', 'restaurant')
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
            ORDER BY trip_length DESC LIMIT 1
            """,
            p,
        ).fetchone()

        # ── Fastest trip ──────────────────────────────────────────────────────
        _fastest_base = f"""
            SELECT origin_station, destination_station, trip_length,
                   ({_SPEED_EXPR}) AS duration_sec
            FROM trips
            WHERE user_id = :uid AND NOT is_project AND trip_length > 0
              AND ({_SPEED_EXPR}) > 0
        """
        fastest_alltime = pg.execute(
            _fastest_base + f" AND COALESCE(utc_start_datetime, start_datetime) < NOW()"
            f" ORDER BY trip_length / ({_SPEED_EXPR}) DESC LIMIT 1",
            p,
        ).fetchone()

        fastest_ytd = pg.execute(
            _fastest_base
            + f" AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr"
            f" AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff"
            f" ORDER BY trip_length / ({_SPEED_EXPR}) DESC LIMIT 1",
            p,
        ).fetchone()

        # ── Streak ────────────────────────────────────────────────────────────
        _streak_cte = """
            WITH trip_spans AS (
                SELECT DATE(COALESCE(utc_start_datetime, start_datetime)) AS start_date,
                       DATE(COALESCE(utc_end_datetime, end_datetime,
                                     utc_start_datetime, start_datetime)) AS end_date
                FROM trips
                WHERE user_id = :uid AND NOT is_project
                  {date_filter}
            ),
            travel_days AS (
                -- Expand each trip to every calendar day it spans so multi-day
                -- rides (e.g. overnight/long-distance trains) don't break streaks.
                SELECT DISTINCT gs::date AS travel_date
                FROM trip_spans,
                     LATERAL generate_series(
                         start_date,
                         GREATEST(end_date, start_date),
                         INTERVAL '1 day'
                     ) AS gs
            ),
            with_gaps AS (
                SELECT travel_date,
                       travel_date - (ROW_NUMBER() OVER (ORDER BY travel_date))::int AS grp
                FROM travel_days
            ),
            streaks AS (
                SELECT MIN(travel_date) AS streak_start,
                       MAX(travel_date) AS streak_end,
                       COUNT(*) AS streak_length
                FROM with_gaps GROUP BY grp
            )
            SELECT streak_start, streak_end, streak_length
            FROM streaks ORDER BY streak_length DESC LIMIT 1
        """
        streak_alltime = pg.execute(
            _streak_cte.format(
                date_filter="AND COALESCE(utc_start_datetime, start_datetime) < NOW()"
            ),
            p,
        ).fetchone()

        streak_ytd = pg.execute(
            _streak_cte.format(
                date_filter="AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr"
                " AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff"
            ),
            p,
        ).fetchone()

        # ── Percentile (selected year, across all users) ──────────────────────
        percentile_row = pg.execute(
            """
            WITH user_totals AS (
                SELECT user_id,
                       COALESCE(SUM(trip_length), 0) AS total_km,
                       COUNT(*) AS total_trips
                FROM trips
                WHERE EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
                  AND NOT is_project
                  AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
                GROUP BY user_id
            ),
            ranked AS (
                SELECT user_id,
                       PERCENT_RANK() OVER (ORDER BY total_km)   * 100 AS km_percentile,
                       PERCENT_RANK() OVER (ORDER BY total_trips) * 100 AS trips_percentile,
                       COUNT(*) OVER () AS total_users
                FROM user_totals
            )
            SELECT km_percentile, trips_percentile, total_users
            FROM ranked WHERE user_id = :uid
            """,
            p,
        ).fetchone()

        # ── Per-mode stats ────────────────────────────────────────────────────
        _dur_expr = (
            "COALESCE(EXTRACT(EPOCH FROM (utc_end_datetime - utc_start_datetime)),"
            " manual_trip_duration, estimated_trip_duration, 0)"
        )
        mode_alltime_rows = pg.execute(
            f"""
            SELECT trip_type,
                   COUNT(*) AS trips,
                   COALESCE(SUM(trip_length), 0) / 1000 AS km,
                   COALESCE(SUM({_dur_expr}), 0) AS duration_sec
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            GROUP BY trip_type ORDER BY km DESC
            """,
            p,
        ).fetchall()

        mode_ytd_rows = pg.execute(
            f"""
            SELECT trip_type,
                   COUNT(*) AS trips,
                   COALESCE(SUM(trip_length), 0) / 1000 AS km,
                   COALESCE(SUM({_dur_expr}), 0) AS duration_sec
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
            GROUP BY trip_type ORDER BY km DESC
            """,
            p,
        ).fetchall()

        # ── CO2 ───────────────────────────────────────────────────────────────
        co2_alltime_rows = pg.execute(
            """
            SELECT trip_type, COALESCE(SUM(carbon), 0) AS kg
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND carbon IS NOT NULL
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            GROUP BY trip_type
            """,
            p,
        ).fetchall()

        co2_ytd_rows = pg.execute(
            """
            SELECT trip_type, COALESCE(SUM(carbon), 0) AS kg
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND carbon IS NOT NULL
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
            GROUP BY trip_type
            """,
            p,
        ).fetchall()

        # ── Money – individual prices per currency × type ─────────────────────
        money_ind_alltime_rows = pg.execute(
            """
            SELECT trip_type, currency, COALESCE(SUM(price), 0) AS total
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND price IS NOT NULL AND price > 0
              AND currency IS NOT NULL
              AND COALESCE(utc_start_datetime, start_datetime) < NOW()
            GROUP BY trip_type, currency
            """,
            p,
        ).fetchall()

        money_ind_ytd_rows = pg.execute(
            """
            SELECT trip_type, currency, COALESCE(SUM(price), 0) AS total
            FROM trips
            WHERE user_id = :uid AND NOT is_project
              AND price IS NOT NULL AND price > 0
              AND currency IS NOT NULL
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
            GROUP BY trip_type, currency
            """,
            p,
        ).fetchall()

        # Ticket usage by trip_type — all time (denominator for proportional split)
        ticket_by_type_total_rows = pg.execute(
            """
            SELECT tid AS ticket_id, trip_type, COUNT(*) AS cnt
            FROM trips, unnest(ticket_ids) AS tid
            WHERE user_id = :uid AND NOT is_project
            GROUP BY tid, trip_type
            """,
            p,
        ).fetchall()

        # Ticket usage by trip_type — selected year
        ticket_by_type_ytd_rows = pg.execute(
            """
            SELECT tid AS ticket_id, trip_type, COUNT(*) AS cnt
            FROM trips, unnest(ticket_ids) AS tid
            WHERE user_id = :uid AND NOT is_project
              AND EXTRACT(YEAR FROM COALESCE(utc_start_datetime, start_datetime)) = :yr
              AND COALESCE(utc_start_datetime, start_datetime) <= :cutoff
            GROUP BY tid, trip_type
            """,
            p,
        ).fetchall()

    # ── Resolve user currency (fetched before cache check above) ─────────────
    today = date.today()

    def _to_user_currency(amount, currency):
        if not amount or not currency:
            return 0.0
        try:
            converted = get_exchange_rate(float(amount), currency, user_currency, today)
            return float(converted) if converted is not None else 0.0
        except Exception:
            return 0.0

    # ── Ticket shares from SQLite, split by trip_type ─────────────────────────
    # Build lookup: {ticket_id: {trip_type: cnt}} for total and ytd
    def _group_ticket_rows(rows):
        d = {}
        for r in rows:
            d.setdefault(r.ticket_id, {})[r.trip_type] = r.cnt
        return d

    ticket_total_by_type = _group_ticket_rows(ticket_by_type_total_rows)
    ticket_ytd_by_type = _group_ticket_rows(ticket_by_type_ytd_rows)

    # {trip_type: amount} for alltime and ytd ticket shares
    ticket_shares_alltime_by_type = {}
    ticket_shares_ytd_by_type = {}

    all_ticket_ids = list(ticket_total_by_type.keys())
    if all_ticket_ids:
        with pg_session() as pg:
            ticket_rows = pg.execute(
                "SELECT uid, price, currency FROM tickets WHERE uid = ANY(:ids)",
                {"ids": [int(t) for t in all_ticket_ids]},
            ).fetchall()
        for row in ticket_rows:
            tid, tprice, tcurrency = row["uid"], row["price"], row["currency"]
            type_counts_total = ticket_total_by_type.get(tid, {})
            type_counts_ytd = ticket_ytd_by_type.get(tid, {})
            total_trips = sum(type_counts_total.values()) or 1
            converted_price = _to_user_currency(tprice, tcurrency)
            per_trip = converted_price / total_trips
            for ttype, cnt in type_counts_total.items():
                ticket_shares_alltime_by_type[ttype] = (
                    ticket_shares_alltime_by_type.get(ttype, 0.0) + per_trip * cnt
                )
            for ttype, cnt in type_counts_ytd.items():
                ticket_shares_ytd_by_type[ttype] = (
                    ticket_shares_ytd_by_type.get(ttype, 0.0) + per_trip * cnt
                )

    # ── Build money totals ────────────────────────────────────────────────────
    def _build_money(rows, ticket_by_type):
        by_type = {}
        for r in rows:
            converted = _to_user_currency(r.total, r.currency)
            by_type[r.trip_type] = by_type.get(r.trip_type, 0.0) + converted
        # Merge ticket shares into by_type
        for ttype, share in ticket_by_type.items():
            by_type[ttype] = by_type.get(ttype, 0.0) + share
        grand_total = sum(by_type.values())
        return {
            "total": round(grand_total, 2),
            "by_type": {k: round(v, 2) for k, v in by_type.items()},
            "currency": user_currency,
        }

    # ── Build CO2 totals ──────────────────────────────────────────────────────
    def _build_co2(rows):
        by_type = {}
        total = 0.0
        for r in rows:
            by_type[r.trip_type] = round(float(r.kg), 1)
            total += float(r.kg)
        return {"total": round(total, 1), "by_type": by_type}

    trips_change = pct_change(
        int(ytd_row.this_ytd_trips or 0), int(ytd_row.prev_ytd_trips or 0)
    )
    km_change = pct_change(int(ytd_row.this_ytd_km or 0), int(ytd_row.prev_ytd_km or 0))

    def _longest(row):
        if not row:
            return None
        return {
            "origin": row.origin_station,
            "destination": row.destination_station,
            "km": int(row.trip_length / 1000),
        }

    def _fastest(row):
        if not row:
            return None
        speed = round((row.trip_length / 1000.0) / (row.duration_sec / 3600.0))
        return {
            "origin": row.origin_station,
            "destination": row.destination_station,
            "speed": speed,
        }

    def _streak(row):
        if not row or row.streak_length <= 1:
            return None
        return {
            "days": int(row.streak_length),
            "start": row.streak_start.isoformat(),
            "end": row.streak_end.isoformat(),
        }

    def _countries(rows):
        return [{"code": r.country_code, "km": int(r.km)} for r in rows]

    result = {
        "year": selected_year,
        "total_trips": totals.trips,
        "total_km": int(totals.meters / 1000),
        "total_duration": int(totals.seconds),
        "trips_change": trips_change,
        "km_change": km_change,
        "busiest_month": {"month": busiest.k, "trips": busiest.trips} if busiest else None,
        "duration_hours": round(totals.seconds / 3600),
        # Highlights
        "top_operators_alltime": [
            {"name": r.operator, "trips": r.trips, "logo": r.logo}
            for r in top_ops_alltime
        ],
        "top_operators_ytd": [
            {"name": r.operator, "trips": r.trips, "logo": r.logo} for r in top_ops_ytd
        ],
        "top_routes_alltime": [
            {"name": r.name, "count": r.count} for r in top_routes_alltime
        ],
        "top_routes_ytd": [{"name": r.name, "count": r.count} for r in top_routes_ytd],
        "top_countries_alltime": _countries(top_countries_alltime),
        "top_countries_ytd": _countries(top_countries_ytd),
        # Records
        "longest_trip_alltime": _longest(longest_alltime),
        "longest_trip_ytd": _longest(longest_ytd),
        "fastest_trip_alltime": _fastest(fastest_alltime),
        "fastest_trip_ytd": _fastest(fastest_ytd),
        "streak_alltime": _streak(streak_alltime),
        "streak_ytd": _streak(streak_ytd),
        "percentile": {
            "km": round(float(percentile_row.km_percentile), 2),
            "trips": round(float(percentile_row.trips_percentile), 2),
            "total_users": int(percentile_row.total_users),
        }
        if percentile_row and percentile_row.total_users > 1
        else None,
        # Money
        "money_alltime": _build_money(
            money_ind_alltime_rows, ticket_shares_alltime_by_type
        ),
        "money_ytd": _build_money(money_ind_ytd_rows, ticket_shares_ytd_by_type),
        # CO2
        "co2_alltime": _build_co2(co2_alltime_rows),
        "co2_ytd": _build_co2(co2_ytd_rows),
        # Per-mode breakdown
        "mode_alltime": [
            {
                "type": r.trip_type,
                "trips": int(r.trips),
                "km": round(float(r.km), 1),
                "sec": int(r.duration_sec),
            }
            for r in mode_alltime_rows
        ],
        "mode_ytd": [
            {
                "type": r.trip_type,
                "trips": int(r.trips),
                "km": round(float(r.km), 1),
                "sec": int(r.duration_sec),
            }
            for r in mode_ytd_rows
        ],
    }

    _cache_set(cache_key, result)
    return jsonify(result)
