"""/admin/aircraft — read-only overview of every aircraft type the site knows about.

One row per ICAO code found in any of the sources, showing what the site does with it:

- name        the `airliners` table (seeded from base_data/airliners.csv)
- drawings    static/images/airframes/manifest.json (built in the private
              trainlog_norebbo repo; see src/airframes.py), aliases followed
- CO2         src/carbon.py's table (base_data/carbon/aircraft_emissions.json, written by
              base_data/carbon/export.py), aliases followed; without a figure a flight
              falls back to its class default (base_data/carbon/aircraft_classes.json),
              else to the generic per-distance factors
- trips       how many air/helicopter trips are logged with that exact code

Codes that are only typed by users (no name, drawing or CO2) are listed too when they
look like an ICAO code, so gaps worth filling show up. Nothing here is editable: the
sources are files, changed in git (or the private repo) and deployed.
"""
import json
import re

from flask import render_template, session

from src import airframes
from src.carbon import (
    AIRCRAFT_CATEGORY_CO2,
    AIRCRAFT_CLASS_OF,
    AIRCRAFT_CLASSES,
    EMISSION_FACTORS,
    FLIGHT_CATEGORIES,
)
from src.pg import pg_session
from src.utils import getUser, has_current_trip, lang

CARBON_JSON = "base_data/carbon/aircraft_emissions.json"
CODE_RE = re.compile(r"^[A-Z0-9]{2,4}$")


def _carbon_aliases():
    try:
        with open(CARBON_JSON, encoding="utf-8") as f:
            return json.load(f).get("aliases", {})
    except (OSError, ValueError):
        return {}


def _variant_label(v, strings):
    return " · ".join(
        strings.get(f"airframeTag_{t[1:]}", t[1:]) if t.startswith("@") else t
        for t in v.get("tags", [])
    )


def _class_default(code):
    c = AIRCRAFT_CLASSES.get(AIRCRAFT_CLASS_OF.get(code))
    return {"label": c["label"], "co2": c["co2"]} if c else None


def aircraft_rows(strings):
    with pg_session() as pg:
        names = {
            r["iata"]: " ".join(p for p in (r["manufacturer"], r["model"]) if p)
            for r in pg.execute("SELECT iata, manufacturer, model FROM airliners").mappings()
        }
        uses = {
            r["code"]: r["n"]
            for r in pg.execute(
                "SELECT upper(btrim(material_type)) AS code, count(*) AS n FROM trips"
                " WHERE trip_type IN ('air', 'helicopter') AND coalesce(btrim(material_type), '') <> ''"
                " GROUP BY 1"
            ).mappings()
        }

    manifest = airframes.manifest() or {}
    drawn_codes = manifest.get("codes", {})
    drawn_aliases = manifest.get("aliases", {})
    version = manifest.get("version", 0)
    co2_aliases = _carbon_aliases()

    codes = set(names) | set(drawn_codes) | set(drawn_aliases) | set(AIRCRAFT_CATEGORY_CO2)
    codes |= {c for c in uses if CODE_RE.match(c)}

    # Reverse aliases: which codes borrow this one's drawings / CO2 figure.
    drawn_for, co2_for = {}, {}
    for alias, target in drawn_aliases.items():
        drawn_for.setdefault(target, []).append(alias)
    for alias, target in co2_aliases.items():
        co2_for.setdefault(target, []).append(alias)

    rows = []
    for code in sorted(codes):
        drawn_as = drawn_aliases.get(code)
        variants = [
            {
                "key": v["key"],
                "label": _variant_label(v, strings),
                "default": i == 0,
                "credit": v.get("credit") or "Norebbo",
                "up": f"/static/images/airframes/{v['file']}_up.png?v={version}",
                "down": f"/static/images/airframes/{v['file']}_down.png?v={version}",
            }
            for i, v in enumerate(airframes.variants(code))
        ]
        co2 = AIRCRAFT_CATEGORY_CO2.get(code)
        rows.append({
            "code": code,
            "name": names.get(code),
            "trips": uses.get(code, 0),
            "drawn_as": drawn_as,
            "variants": variants,
            "co2": co2,
            "co2_class": None if co2 else _class_default(code),
            "co2_as": co2_aliases.get(code) if co2 else None,
            "drawn_for": sorted(drawn_for.get(code, [])),
            "co2_for": sorted(co2_for.get(code, [])),
        })
    return rows


def aircraft_page():
    strings = lang[session["userinfo"]["lang"]]
    rows = aircraft_rows(strings)
    air = EMISSION_FACTORS["air"]
    return render_template(
        "admin/aircraft.html",
        title="Aircraft",
        rows=rows,
        categories=list(FLIGHT_CATEGORIES),
        flight_categories=FLIGHT_CATEGORIES,
        default_factors={k: air[k]["base_co2_per_km"] for k in ("short", "medium", "long")},
        non_co2_factor=air["non_co2_factor"],
        counts={
            "total": len(rows),
            "named": sum(1 for r in rows if r["name"]),
            "drawn": sum(1 for r in rows if r["variants"]),
            "co2": sum(1 for r in rows if r["co2"]),
        },
        nav="bootstrap/navigation.html",
        username=getUser(),
        isCurrent=has_current_trip(),
        **session["userinfo"],
        **strings,
    )
