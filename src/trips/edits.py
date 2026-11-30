import datetime

from flask import abort
from sqlalchemy import text

from src import airframes
from src.carbon import calculate_carbon_footprint_for_trip
from src.consts import TripTypes
from src.operators import sync_trip_operators
from src.paths import fetch_path
from src.pg import pg_session
from src.sql.trips import (
    attach_ticket_query,
    change_visibility_query,
    update_trip_type_query,
)
from src.utils import get_user_id

from .trip import _strip_tags

STRIPPED_BULK_EDIT_FIELDS = frozenset([
    "operator", "line_name", "reg", "seat", "notes",
    "origin_station", "destination_station", "material_type",
])

ALLOWED_BULK_EDIT_FIELDS = frozenset(
    [
        "operator",
        "line_name",
        "reg",
        "seat",
        "notes",
        "visibility",
        "origin_station",
        "destination_station",
        "material_type",
        "material_type_advanced",
        "departure_delay",
        "arrival_delay",
    ]
)


def _airframe_variant_fixes(pg, trip_ids, fields):
    """Per-trip material_type_advanced for the flights among `trip_ids`.

    On a flight that column is the chosen drawing variant ('' = not specified; see
    src/airframes.py), so it must belong to the trip's aircraft type, as the edit
    page and MCP enforce. A variant sent with the bulk edit is kept only on trips
    whose (new or current) type has it; a bulk change of type without one drops a
    variant the new type lacks. Rail trips (trainsets) are left alone.
    """
    if "material_type_advanced" not in fields and "material_type" not in fields:
        return {}
    if not airframes.manifest():
        return {}  # drawings not installed: nothing to check against
    rows = pg.execute(
        text(
            "SELECT trip_id, trip_type, material_type, material_type_advanced FROM trips"
            " WHERE trip_id = ANY(:ids)"
        ),
        {"ids": [int(t) for t in trip_ids]},
    ).mappings()
    fixes = {}
    for r in rows:
        if r["trip_type"] not in airframes.AIR_TYPES:
            continue
        code = fields.get("material_type", r["material_type"])
        if "material_type_advanced" in fields:
            wanted = fields["material_type_advanced"] or ""
        else:
            wanted = r["material_type_advanced"] or ""
        keys = [v["key"] for v in airframes.variants(code)]
        # '' (NULL) = not specified; a chosen key, the default's included, is kept as is.
        fixes[r["trip_id"]] = wanted if wanted in keys else ""
    return fixes


def _own_all_trips(pg, user_id, trip_ids):
    """True if all trip_ids belong to user_id (PostgreSQL)."""
    count = pg.execute(
        "SELECT COUNT(*) FROM trips WHERE user_id = :user_id AND trip_id = ANY(:ids)",
        {"user_id": user_id, "ids": [int(t) for t in trip_ids]},
    ).scalar()
    return count == len(trip_ids)


def attach_ticket_to_trips(username, ticket_ids, trip_ids, replace=False):
    """The tickets added to each trip's, or, replacing, in place of them."""
    try:
        last_modified = datetime.datetime.now()
        user_id = get_user_id(username)
        with pg_session() as pg:
            # Ticket ownership
            owned = pg.execute(
                "SELECT count(*) FROM tickets WHERE username = :username AND uid = ANY(:ticket_ids)",
                {"username": username, "ticket_ids": ticket_ids},
            ).scalar()
            if owned != len(set(ticket_ids)):
                abort(401)
            # Trip ownership
            if not _own_all_trips(pg, user_id, trip_ids):
                abort(401)
            for trip_id in trip_ids:
                pg.execute(
                    attach_ticket_query(),
                    {
                        "trip_id": trip_id,
                        "ticket_ids": ticket_ids,
                        "replace": replace,
                        "last_modified": last_modified,
                    },
                )
        return True, None
    except Exception as e:
        return False, str(e)


def change_trips_visibility(username, visibility, trip_ids):
    try:
        last_modified = datetime.datetime.now()
        if visibility not in ("public", "friends", "private"):
            abort(401)
        user_id = get_user_id(username)
        with pg_session() as pg:
            if not _own_all_trips(pg, user_id, trip_ids):
                abort(401)
            for trip_id in trip_ids:
                pg.execute(
                    change_visibility_query(),
                    {
                        "trip_id": trip_id,
                        "visibility": visibility,
                        "last_modified": last_modified,
                    },
                )
        return True, None
    except Exception as e:
        return False, str(e)


def update_trip_type(trip_id, new_type: TripTypes):
    with pg_session() as pg:
        pg.execute(
            update_trip_type_query(), {"trip_id": trip_id, "trip_type": new_type.value}
        )
        # The trip type selects which pool of operators the name resolves against.
        sync_trip_operators(trip_id, pg_session_=pg)


def bulk_edit_trips(
    username, trip_ids, fields: dict, notes_append: bool = False, time_offset_minutes: int = 0
):
    safe_fields = {
        k: (_strip_tags(v) if k in STRIPPED_BULK_EDIT_FIELDS else v)
        for k, v in fields.items()
        if k in ALLOWED_BULK_EDIT_FIELDS
    }
    if not safe_fields and not time_offset_minutes:
        return False, "No valid fields to update"

    last_modified = datetime.datetime.now()
    user_id = get_user_id(username)

    try:
        with pg_session() as pg:
            if not _own_all_trips(pg, user_id, trip_ids):
                abort(401)

            airframe_fixes = _airframe_variant_fixes(pg, trip_ids, safe_fields)

            for trip_id in trip_ids:
                pg_set_parts = ["last_modified = :last_modified"]
                pg_params = {"trip_id": int(trip_id), "last_modified": last_modified}
                trip_fields = dict(safe_fields)
                if int(trip_id) in airframe_fixes:
                    trip_fields["material_type_advanced"] = airframe_fixes[int(trip_id)]
                if trip_fields:
                    for col, val in trip_fields.items():
                        if col == "notes" and notes_append:
                            pg_set_parts.append(
                                "notes = CASE WHEN (notes IS NULL OR notes = '') THEN :notes ELSE notes || chr(10) || :notes END"
                            )
                            pg_params["notes"] = val
                        else:
                            pg_set_parts.append(f"{col} = :{col}")
                            pg_params[col] = val if val != "" else None
                pg.execute(
                    text(f"UPDATE trips SET {', '.join(pg_set_parts)} WHERE trip_id = :trip_id"),
                    pg_params,
                )

                if time_offset_minutes:
                    offset_secs = time_offset_minutes * 60
                    pg.execute(
                        text("""UPDATE trips SET
                            start_datetime = start_datetime + :offset * interval '1 second',
                            end_datetime = end_datetime + :offset * interval '1 second',
                            utc_start_datetime = CASE WHEN utc_start_datetime IS NOT NULL
                                THEN utc_start_datetime + :offset * interval '1 second' ELSE NULL END,
                            utc_end_datetime = CASE WHEN utc_end_datetime IS NOT NULL
                                THEN utc_end_datetime + :offset * interval '1 second' ELSE NULL END
                        WHERE trip_id = :trip_id"""),
                        {"offset": offset_secs, "trip_id": int(trip_id)},
                    )

            if "operator" in safe_fields:
                sync_trip_operators(trip_ids, pg_session_=pg)

        return True, None
    except Exception as e:
        return False, str(e)


def bulk_change_type(username, trip_ids, new_type: TripTypes):
    last_modified = datetime.datetime.now()
    user_id = get_user_id(username)
    try:
        with pg_session() as pg:
            if not _own_all_trips(pg, user_id, trip_ids):
                abort(401)
            for trip_id in trip_ids:
                pg.execute(
                    text("UPDATE trips SET trip_type = :t, last_modified = :lm WHERE trip_id = :id"),
                    {"t": new_type.value, "lm": last_modified, "id": int(trip_id)},
                )
            # The trip type selects which pool of operators names resolve against.
            sync_trip_operators(trip_ids, pg_session_=pg)
        return True, None
    except Exception as e:
        return False, str(e)


def bulk_set_power_type(username, trip_ids, power_type: str):
    """Recalculate carbon (and, for explicit power types, the countries elec/nonelec
    split) for each trip based on the new power_type, and persist power_type.

    'auto' needs OSM electrification data to split correctly, which isn't available
    without a re-route, so for 'auto' the stored countries are kept (mirrors the
    single-trip edit in update_trip_values_from_form_data)."""
    from py.utils import getCountriesFromPath

    last_modified = datetime.datetime.now()
    user_id = get_user_id(username)
    try:
        with pg_session() as pg:
            trips = {
                row["trip_id"]: dict(row._mapping)
                for row in pg.execute(
                    "SELECT trip_id, trip_type AS type, trip_length, countries, start_datetime"
                    " FROM trips WHERE user_id = :user_id AND trip_id = ANY(:ids)",
                    {"user_id": user_id, "ids": [int(t) for t in trip_ids]},
                ).fetchall()
            }
            if len(trips) != len(trip_ids):
                abort(401)

            for trip_id in trip_ids:
                trip = trips[int(trip_id)]
                path = fetch_path(pg, int(trip_id))
                if not path:
                    continue
                path_dicts = [{"lat": p[0], "lng": p[1]} for p in path]

                if power_type == "auto":
                    # Keep the stored split (OSM-derived where present); only carbon
                    # and power_type change. Recomputing here would lose OSM data.
                    new_countries = trip["countries"]
                else:
                    new_countries = getCountriesFromPath(
                        path_dicts, trip["type"], powerType=power_type
                    )
                trip_for_carbon = {
                    "type": trip["type"],
                    "trip_length": trip["trip_length"],
                    "countries": new_countries,
                    "start_datetime": trip["start_datetime"],
                    "power_type": power_type,
                }
                carbon = calculate_carbon_footprint_for_trip(trip_for_carbon, path)
                pg.execute(
                    text(
                        "UPDATE trips SET countries = :c, carbon = :carbon,"
                        " power_type = :pt, last_modified = :lm WHERE trip_id = :id"
                    ),
                    {
                        "c": new_countries,
                        "carbon": carbon,
                        "pt": power_type,
                        "lm": last_modified,
                        "id": int(trip_id),
                    },
                )
        return True, None
    except Exception as e:
        return False, str(e)


def delete_ticket_from_db(username, ticket_id):
    try:
        with pg_session() as pg:
            # Ticket ownership
            if (
                pg.execute(
                    "SELECT 1 FROM tickets WHERE username = :username AND uid = :ticket_id",
                    {"username": username, "ticket_id": ticket_id},
                ).fetchone()
                is None
            ):
                abort(401)

            # Detach the ticket from all of the user's trips
            pg.execute(
                "UPDATE trips SET ticket_ids = array_remove(ticket_ids, CAST(:ticket_id AS integer))"
                " WHERE user_id = :user_id AND ticket_ids @> ARRAY[CAST(:ticket_id AS integer)]",
                {"user_id": get_user_id(username), "ticket_id": ticket_id},
            )

            pg.execute(
                "DELETE FROM tickets WHERE username = :username AND uid = :ticket_id",
                {"username": username, "ticket_id": ticket_id},
            )
        return True, None
    except Exception as e:
        return False, str(e)
