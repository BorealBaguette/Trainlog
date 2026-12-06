"""Aircraft types page: every family (airliners.family), which of its models the user has
flown on, and the leaderboard of them."""

import re

from flask import Blueprint, render_template, session

from src import airframes
from src.pg import pg_session
from src.utils import get_user_id, lang, login_required

aircraft_blueprint = Blueprint("aircraft", __name__)

# Models go by name, not code: some have two codes (A330 and A333 are both the A330-300).
# A type named like its family ('Boeing 777') is the code for any of it, and no model. So is
# one that others are named after ('E175', of which there is a 'Long Wing' and a 'Short Wing').
# One that several families are named after ('Boeing 737', NG or MAX) does not even say the
# family: it is shown to those who flew it, and counts for nothing.
TYPES = """
    WITH types AS (
        SELECT iata AS code, concat_ws(' ', manufacturer, model) AS name,
               COALESCE(family, concat_ws(' ', manufacturer, model)) AS family,
               family IS NOT DISTINCT FROM concat_ws(' ', manufacturer, model)
               OR EXISTS (SELECT 1 FROM airliners b WHERE b.manufacturer = airliners.manufacturer
                          AND starts_with(b.model, airliners.model || ' (')) AS generic,
               family IS NULL AND EXISTS (
                   SELECT 1 FROM airliners b
                   WHERE starts_with(b.family, concat_ws(' ', airliners.manufacturer, airliners.model) || ' ')
               ) AS vague
        FROM airliners
    ), flown AS (
        SELECT t.user_id, upper(btrim(t.material_type)) AS code, t.trip_length,
               NULLIF(btrim(t.material_type_advanced), '') AS drawing, t.start_datetime::date AS day
        FROM trips t
        WHERE t.user_id = ANY(:user_ids)
          AND t.trip_type IN ('air', 'helicopter')
          AND NOT t.is_project
          AND (t.start_datetime IS NULL OR COALESCE(t.utc_start_datetime, t.start_datetime) <= NOW())
    )
"""


def _add(total, row):
    total["flights"] += row.flights
    total["km"] += round(row.km)
    total["first"] = min(filter(None, (total["first"], row.first)), default=None)
    total["last"] = max(filter(None, (total["last"], row.last)), default=None)


def _new(name):
    return {"name": name, "flights": 0, "km": 0, "first": None, "last": None}


def _sort_key(item):
    """By name, 'F50' before 'F100'. A short number after a dash is in hundreds: the 747-8
    comes after the 747-400, and the 787-10 after the 787-9."""
    name = re.sub(r"-(\d\d?)(?!\d)", r"-\g<1>00", item["name"].casefold())
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"(\d+)", name) if p]


def _drawings(code, flown, strings):
    """Every drawing variant of a model, with its flights: those that say so, as a flight
    without a variant only shows the default one."""
    return [
        {
            "up": airframes.url(code, d["key"]),
            "down": airframes.url(code, d["key"], "down"),
            "label": airframes.label(d, strings),
            "credit": d.get("credit") or "Norebbo",
            "flights": flown.get(d["key"], 0),
        }
        for d in airframes.variants(code)
    ]


def aircraft_families(user_id, strings):
    """Every family with its models, and what the user has flown of each. A model's `gallery`
    is all its drawing variants, `drawings` the ones flown or else the default."""
    with pg_session() as pg:
        rows = pg.execute(
            TYPES + """
            SELECT family, name, code, generic, vague, drawing, count(flown.code) AS flights,
                   COALESCE(sum(trip_length), 0) / 1000 AS km, min(day) AS first, max(day) AS last
            FROM types LEFT JOIN flown USING (code)
            GROUP BY family, name, code, generic, vague, drawing
            ORDER BY flights DESC, code
            """,
            {"user_ids": [user_id]},
        ).fetchall()

    families = {}
    for r in rows:
        family = families.setdefault(r.family, {**_new(r.family), "models": {}, "counted": not r.vague})
        _add(family, r)
        if r.generic:
            continue
        model = family["models"].setdefault(r.name, {**_new(r.name), "codes": [], "flown": {}})
        _add(model, r)
        if r.code not in model["codes"]:
            model["codes"].append(r.code)
        if r.drawing:
            model["flown"][r.drawing] = model["flown"].get(r.drawing, 0) + r.flights

    families = {name: f for name, f in families.items() if f["counted"] or f["flights"]}
    for family in families.values():
        family["models"] = sorted(family["models"].values(), key=_sort_key)
        for model in family["models"]:
            model["gallery"] = _drawings(model["codes"][0], model.pop("flown"), strings)
            model["drawings"] = [d for d in model["gallery"] if d["flights"]] or model["gallery"][:1]
        family["models_flown"] = sum(1 for m in family["models"] if m["flights"])
        pictured = max(family["models"], key=lambda m: (bool(m["drawings"]), m["flights"]))
        family["drawing"] = next(iter(pictured["drawings"]), None)
    return sorted(families.values(), key=_sort_key)


def by_manufacturer(families):
    """[{name, logo, families}], the manufacturers most flown by everyone first. The logo is
    that of the operator of the same name."""
    with pg_session() as pg:
        makers = pg.execute(
            """
            WITH used AS (
                SELECT upper(btrim(material_type)) AS code, count(*) AS n
                FROM trips WHERE trip_type IN ('air', 'helicopter') GROUP BY 1
            )
            SELECT m.manufacturer AS name,
                   (SELECT l.logo_url
                    FROM operator_aliases a JOIN operator_logos l ON l.operator_id = a.operator_id
                    WHERE a.normalized = operator_normalize(m.manufacturer) AND a.operator_type = 'operator'
                    ORDER BY l.effective_date DESC NULLS LAST, l.uid DESC LIMIT 1) AS logo
            FROM airliners m LEFT JOIN used ON used.code = m.iata
            WHERE m.manufacturer IS NOT NULL
            GROUP BY m.manufacturer
            ORDER BY COALESCE(sum(used.n), 0) DESC, m.manufacturer
            """
        ).fetchall()

    sections = {m.name: {"name": m.name, "logo": m.logo, "families": []} for m in makers}
    for family in families:
        maker = next((m for m in sections if family["name"].startswith(m + " ")), family["name"])
        family["short"] = family["name"].removeprefix(maker + " ")
        sections.setdefault(maker, {"name": maker, "logo": None, "families": []})["families"].append(family)
    return [s for s in sections.values() if s["families"]]


def _favourites(pg, user_ids, column, counted):
    """{user_id: their most flown model or family}, drawn as what they flew most of it."""
    rows = pg.execute(
        TYPES + f"""
        SELECT DISTINCT ON (user_id) user_id, {column} AS name, count(*) AS flights,
               COALESCE(mode() WITHIN GROUP (ORDER BY code) FILTER (WHERE NOT generic),
                        mode() WITHIN GROUP (ORDER BY code)) AS code,
               mode() WITHIN GROUP (ORDER BY drawing) AS drawing
        FROM flown JOIN types USING (code)
        WHERE {counted}
        GROUP BY user_id, {column} ORDER BY user_id, flights DESC, {column}
        """,
        {"user_ids": user_ids},
    ).fetchall()
    return {
        r.user_id: {
            "name": r.name,
            "flights": r.flights,
            "image": airframes.url(r.code, r.drawing),
            "credit": (airframes.resolve(r.code, r.drawing) or {}).get("credit") or "Norebbo",
        }
        for r in rows
    }


def aircraft_leaderboard(users):
    """[{username, models, families, favourites}] of those who have flown on any, most models first."""
    names = {user.uid: user.username for user in users}
    with pg_session() as pg:
        rows = pg.execute(
            TYPES + """
            SELECT user_id, count(DISTINCT name) FILTER (WHERE NOT generic AND NOT vague) AS models,
                   count(DISTINCT family) FILTER (WHERE NOT vague) AS families
            FROM flown JOIN types USING (code)
            GROUP BY user_id ORDER BY models DESC, families DESC, user_id
            """,
            {"user_ids": list(names)},
        ).fetchall()
        models = _favourites(pg, list(names), "name", "NOT generic AND NOT vague")
        families = _favourites(pg, list(names), "family", "NOT vague")
    return [
        {
            "username": names[r.user_id],
            "models": r.models,
            "families": r.families,
            "favourites": {"models": models.get(r.user_id), "families": families.get(r.user_id)},
        }
        for r in rows
    ]


@aircraft_blueprint.route("/u/<username>/aircraft")
@login_required
def aircraft_types(username):
    strings = lang[session["userinfo"]["lang"]]
    families = aircraft_families(get_user_id(username), strings)
    counted = [f for f in families if f["counted"]]
    return render_template(
        "aircraft_types.html",
        title=strings["aircraftTypesTitle"],
        username=username,
        sections=by_manufacturer(families),
        families_total=len(counted),
        flown_count=sum(1 for f in counted if f["flights"]),
        models_total=sum(len(f["models"]) for f in counted),
        models_flown=sum(f["models_flown"] for f in counted),
        nav="bootstrap/navigation.html",
        **strings,
        **session["userinfo"],
    )
