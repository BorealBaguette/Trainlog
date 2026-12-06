"""The 1°×1° squares of the world a user's trips went through, for the world squares map."""

from src.pg import pg_session
from src.sql.percents import upsert_percent_query
from src.utils import get_user_id


TOTAL_SQUARES = 180 * 360  # entire world grid

PAST_TRIPS = """
    user_id = :user_id
    AND NOT is_project
    AND (
          COALESCE(utc_start_datetime, start_datetime) IS NULL
          OR NOW() > COALESCE(utc_start_datetime, start_datetime)
        )
"""


def _square_polygon(lat, lon):
    return {
        "type": "Polygon",
        "coordinates": [[[lon, lat], [lon + 1, lat], [lon + 1, lat + 1], [lon, lat + 1], [lon, lat]]],
    }


# One row per trip and square its path vertices fall in, oldest trips first so a
# square keeps the year it was first reached. Snapping to square centres merges each
# run of vertices inside one square; the origin sits just under .5 so a vertex on a
# whole degree lands in the square FLOOR gives it, and the ends are taken unsnapped
# because a path inside a single square snaps to nothing.
SQUARES_QUERY = f"""
    WITH t AS (
        SELECT trip_id, trip_type, COALESCE(visibility, 'private') = 'public' AS shared,
               EXTRACT(YEAR FROM COALESCE(start_datetime, utc_start_datetime))::int AS year,
               ROW_NUMBER() OVER (
                   ORDER BY COALESCE(utc_start_datetime, start_datetime) NULLS LAST, trip_id
               ) AS ord
        FROM trips
        WHERE {PAST_TRIPS}
    )
    SELECT t.ord, t.trip_type AS type, t.year, t.shared,
           FLOOR(ST_Y(s.point))::int AS lat, FLOOR(ST_X(s.point))::int AS lon,
           BOOL_OR(s.stopped) AS stopped
    FROM t
    JOIN paths p USING (trip_id)
    CROSS JOIN LATERAL (
        SELECT (ST_DumpPoints(ST_SnapToGrid(
                   CASE
                       WHEN t.trip_type IN ('air', 'helicopter') AND ST_NPoints(p.geom) > 2
                       THEN ST_Segmentize(p.geom::geography, 50000)::geometry
                       ELSE p.geom
                   END,
                   0.4999999, 0.4999999, 1, 1
               ))).geom AS point, FALSE AS stopped
        UNION ALL SELECT COALESCE(ST_StartPoint(p.geom), p.geom), TRUE
        UNION ALL SELECT COALESCE(ST_EndPoint(p.geom), p.geom), TRUE
    ) s
    GROUP BY t.ord, t.trip_type, t.year, t.shared, 5, 6
    ORDER BY t.ord
"""


def _fingerprint(pg, user_id):
    """What changes whenever the user's squares might."""
    row = pg.execute(
        f"""
        SELECT COUNT(*) AS trips, GREATEST(MAX(last_modified), MAX(geom_updated)) AS changed
        FROM trips JOIN paths USING (trip_id)
        WHERE {PAST_TRIPS}
        """,
        {"user_id": user_id},
    ).fetchone()
    return {"trips": row["trips"], "changed": row["changed"]}


def _store(pg, user_id, username, fingerprint, rows):
    """Save the squares to show others, as (lat + 90) * 360 + lon + 180, which are those of the
    public trips, and the score, which counts them all."""
    reached = {True: set(), False: set()}
    scored = set()
    for row in rows:
        on_ground = row["stopped"] or row["type"] not in ("air", "helicopter")
        square = (min(row["lat"], 89) + 90) * 360 + (row["lon"] + 180) % 360
        if on_ground:
            scored.add(square)
        if row["shared"]:
            reached[on_ground].add(square)
    squares = {"ground": sorted(reached[True]), "air": sorted(reached[False] - reached[True])}
    pg.execute(
        """
        INSERT INTO visited_squares (user_id, trips, changed, ground, air)
        VALUES (:user_id, :trips, :changed, :ground, :air)
        ON CONFLICT (user_id) DO UPDATE
        SET trips = EXCLUDED.trips, changed = EXCLUDED.changed, ground = EXCLUDED.ground, air = EXCLUDED.air
        """,
        {"user_id": user_id, **fingerprint, **squares},
    )
    pg.execute(
        upsert_percent_query(),
        {
            "username": username,
            "cc": "world_squares",
            "percent": round(len(scored) / TOTAL_SQUARES * 100, 2),
        },
    )
    return squares


def stored_squares(user_id, username):
    """{"ground": squares, "air": those only flown over} of the user's public trips, worked out
    again only if their trips have changed since."""
    with pg_session() as pg:
        fingerprint = _fingerprint(pg, user_id)
        stored = pg.execute(
            "SELECT trips, changed, ground, air FROM visited_squares WHERE user_id = :user_id",
            {"user_id": user_id},
        ).fetchone()
        if stored and {"trips": stored["trips"], "changed": stored["changed"]} == fingerprint:
            return {"ground": stored["ground"], "air": stored["air"]}
        rows = pg.execute(SQUARES_QUERY, {"user_id": user_id}).fetchall()
        return _store(pg, user_id, username, fingerprint, rows)


def flown_percents(users):
    """{username: what the squares only flown over would add to their score}, of those known."""
    names = {user.uid: user.username for user in users}
    with pg_session() as pg:
        rows = pg.execute(
            "SELECT user_id, cardinality(air) AS air FROM visited_squares WHERE user_id = ANY(:user_ids)",
            {"user_ids": list(names)},
        ).fetchall()
    return {names[row["user_id"]]: row["air"] / TOTAL_SQUARES * 100 for row in rows}


def generate_visited_squares_geojson(username):
    visited_squares = {}
    first_year = {}
    first_land_year = {}

    user_id = get_user_id(username)
    with pg_session() as pg:
        fingerprint = _fingerprint(pg, user_id)
        rows = pg.execute(SQUARES_QUERY, {"user_id": user_id}).fetchall()
        _store(pg, user_id, username, fingerprint, rows)

        for row in rows:
            square = (row["lat"], row["lon"])
            if row["stopped"]:
                visited_squares[square] = "stopped"
            elif row["type"] in ("air", "helicopter"):
                visited_squares.setdefault(square, "air")
            elif visited_squares.get(square) != "stopped":
                visited_squares[square] = "passed"
            first_year.setdefault(square, row["year"])
            if row["type"] not in ("air", "helicopter"):
                first_land_year.setdefault(square, row["year"])

        air_count = sum(1 for status in visited_squares.values() if status == "air")
        land_percentage = ((len(visited_squares) - air_count) / TOTAL_SQUARES) * 100
        air_percentage = (air_count / TOTAL_SQUARES) * 100

    visited_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": _square_polygon(lat, lon),
                "properties": {
                    "status": status,
                    "year": first_year[(lat, lon)],
                    # The year without air trips, for when they're hidden
                    "land_year": first_land_year.get((lat, lon)),
                },
            }
            for (lat, lon), status in visited_squares.items()
        ],
    }

    return visited_geojson, land_percentage, air_percentage
