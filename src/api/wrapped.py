import json
import logging
import math
import os
import pickle
import re
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime

from flask import Blueprint, abort, render_template, send_file, session, url_for
from markupsafe import Markup

from src.api.stats import get_distinct_stat_years
from src.api.trainset import public_trainset_info
from src.pg import pg_session
from src.sql import wrapped as wrapped_sql
from src.trip_types import TRIP_TYPES, icon_for
from src.users import User
from src.utils import get_user_id, lang, login_required
from src.wrapped_map import render_year_map

wrapped_blueprint = Blueprint("wrapped", __name__)

# Distance comparisons in km.
# `key` maps to a lang JSON key so names can be translated.
DISTANCE_COMPARISONS = [
    {"key": "distComp_english_channel",    "km": 34,     "icon": "fa-solid fa-person-swimming"},
    {"key": "distComp_marathon",           "km": 42.195, "icon": "fa-solid fa-person-running"},
    {"key": "distComp_iss_altitude",       "km": 400,    "icon": "fa-solid fa-satellite"},
    {"key": "distComp_proclaimers",        "km": 804.6,  "icon": "fa-solid fa-shoe-prints"},
    {"key": "distComp_mordor",             "km": 2863,   "icon": "fa-solid fa-ring"},
    {"key": "distComp_moon_circumference", "km": 10921,  "icon": "fa-solid fa-moon"},
    {"key": "distComp_longest_flight",     "km": 15349,  "icon": "fa-solid fa-plane"},
    {"key": "distComp_earth_circumference","km": 40075,  "icon": "fa-solid fa-earth-europe"},
    {"key": "distComp_earth_moon",         "km": 384400, "icon": "fa-solid fa-rocket"},
]

# Duration comparisons in hours
DURATION_COMPARISONS = [
    {"key": "durComp_longest_tennis",   "h": 11,    "icon": "fa-solid fa-baseball"},
    {"key": "durComp_lotr_marathon",    "h": 12,    "icon": "fa-solid fa-film"},
    {"key": "durComp_lindbergh_flight", "h": 33.5,  "icon": "fa-solid fa-plane-departure"},
    {"key": "durComp_orient_express",   "h": 68,    "icon": "fa-solid fa-train"},
    {"key": "durComp_apollo11",         "h": 195,   "icon": "fa-solid fa-user-astronaut"},
    {"key": "durComp_lunar_orbit",      "h": 655,   "icon": "fa-solid fa-meteor"},
    {"key": "durComp_80_days",          "h": 1920,  "icon": "fa-solid fa-hot-air-balloon"},
    {"key": "durComp_bear_hibernation", "h": 3600,  "icon": "fa-solid fa-paw"},
]

# Shown as the persona's badge; the name and blurb are lang keys
# wrapped_persona_<key> and wrapped_persona_<key>_desc.
PERSONA_ICONS = {
    "trainspotter": "fa-solid fa-binoculars",
    "border_hopper": "fa-solid fa-passport",
    "night_owl": "fa-solid fa-moon",
    "commuter": "fa-solid fa-repeat",
    "city_hopper": "fa-solid fa-city",
    "long_hauler": "fa-solid fa-route",
    "explorer": "fa-solid fa-compass",
    "early_bird": "fa-solid fa-mug-hot",
    "jet_setter": "fa-solid fa-plane-departure",
    "wanderer": "fa-solid fa-shapes",
}

# What each persona measures, from a traveller's population.sql row. A traveller gets
# the trait where they rank highest among everyone, so the personas spread across the
# community instead of piling onto whichever fixed threshold is easiest to reach.
PERSONA_TRAITS = {
    "trainspotter": lambda u: u["trainset_trips"] / u["rail_trips"] if u["rail_trips"] >= 3 else 0,
    "border_hopper": lambda u: u["countries"],
    "night_owl": lambda u: u["night_trips"] / u["trips"],
    "commuter": lambda u: u["top_route"] / u["trips"],
    "city_hopper": lambda u: u["urban_trips"] / u["trips"],
    "long_hauler": lambda u: (u["km"] - u["air_km"]) / u["trips"],
    "explorer": lambda u: u["stations"],
    "early_bird": lambda u: u["early_trips"] / u["trips"],
    "jet_setter": lambda u: u["air_km"] / u["km"] if u["km"] else 0,
}

# How each trait's value reads on the explanation page.
TRAIT_UNITS = {
    "trainspotter": "share", "border_hopper": "count", "night_owl": "share",
    "commuter": "share", "city_hopper": "share", "long_hauler": "km",
    "explorer": "count", "early_bird": "share", "jet_setter": "share",
    "wanderer": "share",
}

COMMUNITY_METRICS = ("km", "trips", "countries", "stations")

# Ranking every traveller is a scan of the whole year: kept on disk for all the
# workers, and once stale, refreshed in the background while the old one is served.
POPULATION_TTL = 6 * 3600
POPULATION_DIR = "databases/cache/wrapped"
_populations = {}
_refreshing = set()
_refreshing_lock = threading.Lock()
logger = logging.getLogger(__name__)

MAX_STRIP_UNITS = 14


def _comparisons(value, table, field):
    """The biggest yardstick the value beats, as a multiple, and the next one up as a share."""
    out = []
    beaten = [c for c in table if value >= c[field]]
    if beaten:
        ratio = value / beaten[-1][field]
        out.append({**beaten[-1], "n": round(ratio, 1) if ratio < 10 else round(ratio)})
    ahead = [c for c in table if value < c[field]]
    if ahead:
        out.append({**ahead[0], "key": ahead[0]["key"] + "_pct",
                    "n": max(1, round(value / ahead[0][field] * 100))})
    return out


def _flag_ratio(code):
    """Width over height of a country's flag, as drawn: Switzerland is square,
    Ireland twice as wide as tall. Boxing them all at 3:2 crops or squashes them."""
    try:
        with open(f"static/images/flags/{code.lower()}.svg") as f:
            head = f.read(1000)
        box = re.search(r'viewBox="([\d.\s-]+)"', head)
        if box:
            _, _, width, height = (float(v) for v in box.group(1).split())
        else:
            # A few files (nc.svg) are sized with attributes instead
            width, height = (float(re.search(rf'<svg[^>]*\s{a}="([\d.]+)"', head).group(1)) for a in ("width", "height"))
        return width / height
    except (OSError, AttributeError, ValueError):
        return 1.5


def _trip(row):
    return {
        "origin": row.origin_station,
        "destination": row.destination_station,
        "km": round(row.trip_length / 1000, 1),
        "m": row.trip_length or 0,
        "seconds": int(row.duration or 0),
        "delay_min": round((row.arrival_delay or 0) / 60),
        "date": row.local_datetime,
    }


def _features(row):
    return {k: float(v) if k != "user_id" else v for k, v in row._mapping.items()}


def _ranks(user, population):
    """Per profile, the share of travellers strictly behind this one.

    The All-Rounder's measure is the average of the nine others, ranked like them:
    being evenly strong everywhere is a profile too, not what is left over.
    """
    traits = population["traits"]
    ranks = {
        key: bisect_left(traits[key], trait(user)) / len(traits[key])
        for key, trait in PERSONA_TRAITS.items()
    }
    balance = sum(ranks.values()) / len(ranks)
    ranks["wanderer"] = bisect_left(population["balance"], balance) / len(population["balance"])
    return ranks, balance


def _persona(user, population):
    """The profile this traveller ranks highest on, and the share of travellers they beat there."""
    ranks, _ = _ranks(user, population)
    best = max(ranks, key=ranks.get)
    # Rounded down, with a decimal near the top: "better than 100%" would claim
    # first place for someone merely close to it.
    beaten = ranks[best] * 100
    return best, math.floor(beaten * 10) / 10 if beaten >= 99 else math.floor(beaten)


def _population_path(year):
    return os.path.join(POPULATION_DIR, f"population-{year}.pickle")


def _compute_population(pg, year):
    started = time.monotonic()
    users = [_features(r) for r in pg.execute(wrapped_sql.population(), {"year": year, "user_id": None}).fetchall()]
    traits = {key: sorted(trait(u) for u in users) for key, trait in PERSONA_TRAITS.items()}
    balance = sorted(
        sum(bisect_left(traits[k], t(u)) / len(users) for k, t in PERSONA_TRAITS.items()) / len(PERSONA_TRAITS)
        for u in users
    )
    personas = Counter(_persona(u, {"traits": traits, "balance": balance})[0] for u in users)
    busiest = pg.execute(wrapped_sql.busiest_day(), {"year": year}).fetchone()
    population = {
        "at": time.time(),
        "users": len(users),
        "trips": sum(u["trips"] for u in users),
        "km": sum(u["km"] for u in users),
        "traits": traits,
        "balance": balance,
        "metrics": {m: sorted(u[m] for u in users) for m in COMMUNITY_METRICS},
        "persona_shares": {key: personas[key] / max(len(users), 1) * 100 for key in PERSONA_ICONS},
        "busiest_day": {"day": busiest.day, "trips": busiest.trips} if busiest else None,
    }
    os.makedirs(POPULATION_DIR, exist_ok=True)
    partial = f"{_population_path(year)}.{os.getpid()}"
    with open(partial, "wb") as f:
        pickle.dump(population, f)
    os.replace(partial, _population_path(year))
    _populations[year] = population
    logger.info("Wrapped %s population: %d travellers ranked in %.1fs", year, len(users), time.monotonic() - started)
    return population


def _refresh_population(year):
    """Recompute in a thread; one at a time per year in this worker."""
    with _refreshing_lock:
        if year in _refreshing:
            return
        _refreshing.add(year)

    def run():
        try:
            with pg_session() as pg:
                _compute_population(pg, year)
        except Exception:
            logger.exception("Wrapped %s population refresh failed", year)
        finally:
            _refreshing.discard(year)

    threading.Thread(target=run, daemon=True).start()


def _population(pg, year):
    """The year's ranking, at once: from memory, else from disk, refreshed in the
    background when stale. Only a first ever request waits for the computation."""
    population = _populations.get(year)
    try:
        # Another worker's newer copy; the margin covers this worker's own write,
        # which lands just after the time it records.
        if population is None or os.path.getmtime(_population_path(year)) > population["at"] + 60:
            with open(_population_path(year), "rb") as f:
                population = _populations[year] = pickle.load(f)
    except (OSError, pickle.UnpicklingError, EOFError):
        pass
    if population is None:
        return _compute_population(pg, year)
    if time.time() - population["at"] > POPULATION_TTL:
        _refresh_population(year)
    return population


def _trait_stats(population, me):
    """Per profile: this traveller's value and rank, and the community's yardsticks.

    `beaten` is computed exactly as _persona does, so the page explains the real pick.
    """
    ranks, balance = _ranks(me, population) if me else ({}, None)
    stats = {}
    for key in PERSONA_ICONS:
        values = population["balance"] if key == "wanderer" else population["traits"][key]
        mine = balance if key == "wanderer" else PERSONA_TRAITS[key](me) if me else None
        stats[key] = {
            "unit": TRAIT_UNITS[key],
            "mine": mine,
            "beaten": ranks[key] * 100 if me else None,
            "median": values[len(values) // 2],
            "top10": values[min(len(values) - 1, int(len(values) * 0.9))],
            "record": values[-1],
        }
    return stats


def _persona_shares(population):
    return {key: _share(share) for key, share in population["persona_shares"].items()}


def _top_percent(values, value):
    top = (len(values) - bisect_right(values, value) + 1) / len(values) * 100
    return round(top, 1) if top < 1 else math.ceil(top)


def _share(percent):
    return round(percent, 1) if percent < 10 else round(percent)


def get_wrapped_data(username, year):
    user_id = get_user_id(username)
    params = {"user_id": user_id, "year": year, "until": None}

    with pg_session() as pg:
        def rows(query, **extra):
            return pg.execute(query(), {**params, **extra}).fetchall()

        t = rows(wrapped_sql.totals)[0]
        d = {"year": year, "username": username, "trips": t.trips}
        if not t.trips:
            return d

        km = t.meters / 1000
        d.update(
            km=round(km),
            hours=round(t.seconds / 3600),
            full_days=round(t.seconds / 86400, 1),
            year_percent=round(t.seconds / (365 * 86400) * 100, 1),
            travel_days=t.travel_days,
            avg_km=round(km / t.trips),
            co2=round(t.co2),
            co2_per_km=round(t.co2 * 1000 / km) if km else 0,
            air_co2_percent=round(t.air_co2 / t.co2 * 100) if t.co2 else 0,
            nights=t.nights,
            borders=t.borders,
            lifetime_percent=round(t.meters / t.lifetime_meters * 100) if t.lifetime_meters else 100,
            distance_comparisons=_comparisons(km, DISTANCE_COMPARISONS, "km"),
            # The one yardstick everybody gets, for the share card.
            earth=(
                {"key": "distComp_earth_circumference", "n": round(km / 40075, 1)}
                if km >= 40075
                else {"key": "distComp_earth_circumference_pct", "n": max(1, round(km / 40075 * 100))}
            ),
            duration_comparisons=_comparisons(t.seconds / 3600, DURATION_COMPARISONS, "h"),
        )

        # A year still under way is compared with the same part of the previous one.
        now = datetime.now()
        d["compare_ytd"] = year == now.year
        until = None
        if d["compare_ytd"]:
            try:
                until = now.replace(year=year - 1)
            except ValueError:  # 29 February
                until = now.replace(year=year - 1, day=28)
        prev = rows(wrapped_sql.totals, year=year - 1, until=until)[0]
        d["trips_change"] = round((t.trips - prev.trips) / prev.trips * 100) if prev.trips else None
        d["km_change"] = round((t.meters - prev.meters) / prev.meters * 100) if prev.meters else None

        d["delays"] = None
        if t.delay_known >= 5 and t.scheduled:
            d["delays"] = {
                "known": t.scheduled,
                "on_time_percent": round(t.on_time / t.scheduled * 100),
                "on_time": t.on_time,
                "minutes": round(t.delay_seconds / 60),
            }

        d["modes"] = [
            {
                "type": r.trip_type,
                "trips": r.trips,
                "km": round(r.meters / 1000),
                "m": r.meters,
                "icon": icon_for(r.trip_type),
                "colour": (TRIP_TYPES.get(r.trip_type) or {}).get("colour") or "#e94560",
            }
            for r in rows(wrapped_sql.modes)
        ]

        records = {r.kind: _trip(r) for r in rows(wrapped_sql.records)}
        fastest = records.get("fastest")
        if fastest:
            fastest["speed"] = round(fastest["km"] / (fastest["seconds"] / 3600))
        d["records"] = records

        months, weekdays = [0] * 12, [0] * 7
        for r in rows(wrapped_sql.calendar):
            (months if r.unit == "month" else weekdays)[r.k - 1] = r.trips
        d["months"] = months
        d["weekdays"] = weekdays
        d["busiest_month"] = months.index(max(months)) + 1
        d["favourite_weekday"] = weekdays.index(max(weekdays)) + 1

        tod = {r.time_category: r.trips for r in rows(wrapped_sql.time_of_day)}
        d["time_of_day"] = tod
        d["favourite_time"] = max(tod, key=tod.get) if tod else None

        streak = rows(wrapped_sql.streak)
        d["streak"] = streak[0] if streak and streak[0].days > 1 else None

        countries = rows(wrapped_sql.countries)
        d["country_count"] = len(countries)
        d["top_countries"] = [
            {
                "code": r.code,
                "m": r.meters,
                "air_only": not r.meters,
                "transit": not r.stopped,
                "new": r.is_new,
                "ratio": _flag_ratio(r.code),
            }
            for r in countries
        ]
        d["transit_count"] = sum(not r.stopped for r in countries)
        d["new_countries"] = [r.code for r in countries if r.is_new]

        s = rows(wrapped_sql.stations)[0]
        d["stations"] = s.stations
        d["new_stations"] = s.new_stations

        extremes = {r.kind: r for r in rows(wrapped_sql.extremes)}
        d["extremes"] = extremes if len(extremes) == 2 and extremes["north"].lat - extremes["south"].lat >= 0.5 else None

        operators = rows(wrapped_sql.operators)
        d["operator_count"] = operators[0].operator_count if operators else 0
        d["top_operators"] = [
            {
                "name": r.name,
                "trips": r.trips,
                # The page is dark whatever the theme: the admin-made dark logo when
                # there is one, else the browser lightens the original's dark ink.
                "logo": url_for("static", filename=r.dark_logo or r.logo) if r.logo else None,
                "lighten": bool(r.logo and not r.dark_logo),
            }
            for r in operators
        ]

        d["top_routes"] = [
            {"a": r.a, "b": r.b, "trips": r.trips, "forward": r.forward, "back": r.trips - r.forward, "types": [(ty, icon_for(ty)) for ty in r.types]}
            for r in rows(wrapped_sql.routes)
        ]
        d["top_routes_share"] = round(sum(r["trips"] for r in d["top_routes"]) / t.trips * 100)

        d["trainset"] = None
        if t.rail_trips:
            d["trainset"] = {
                "rail_trips": t.rail_trips,
                "percent": round(t.trainset_trips / t.rail_trips * 100),
                "logged": t.trainset_trips,
                "top": None,
            }
        top_set = rows(wrapped_sql.trainset)
        if top_set:
            info = public_trainset_info(pg, top_set[0].value, username)
            if info:
                d["trainset"] = d["trainset"] or {"rail_trips": 0, "percent": None}
                d["trainset"]["sets"] = top_set[0].sets
                d["trainset"]["top"] = {
                    "label": info["label"],
                    "trips": top_set[0].trips,
                    "units": info["units"][:MAX_STRIP_UNITS],
                }

        population = _population(pg, year)
        me = _features(rows(wrapped_sql.population)[0])
        d["persona"], d["persona_beaten"] = _persona(me, population)
        # What the profile measures, for this traveller: shown beside the rank so
        # "better than X%" says better at what.
        _, balance = _ranks(me, population)
        d["persona_value"] = balance if d["persona"] == "wanderer" else PERSONA_TRAITS[d["persona"]](me)
        d["persona_unit"] = TRAIT_UNITS[d["persona"]]
        d["persona_shares"] = _persona_shares(population)

        d["community"] = None
        if population["users"] > 1:
            metrics = population["metrics"]
            median = {m: metrics[m][len(metrics[m]) // 2] for m in ("km", "trips")}
            busiest = population["busiest_day"]
            d["community"] = {
                "travellers": population["users"],
                "trips": population["trips"],
                "km": round(population["km"]),
                "comparison": _comparisons(population["km"], DISTANCE_COMPARISONS, "km")[0],
                "top": {m: _top_percent(metrics[m], me[m]) for m in COMMUNITY_METRICS},
                "median_km": round(median["km"]),
                "median_trips": round(median["trips"]),
                "times_median": round(me["km"] / median["km"], 1) if median["km"] else None,
                "km_share": round(me["km"] / population["km"] * 100, 2) if population["km"] else 0,
                "busiest_day": {"date": busiest["day"], "trips": busiest["trips"]} if busiest else None,
            }

    user = User.query.filter_by(username=username).first()
    d["first_year"] = bool(user and user.creation_date and user.creation_date.year == year)
    d["persona_icon"] = PERSONA_ICONS[d["persona"]]
    d["persona_icons"] = PERSONA_ICONS
    return d


def _translations(userinfo):
    return {**lang["en"], **lang.get(userinfo.get("lang", "en"), {})}


@wrapped_blueprint.route("/u/<username>/wrapped")
@wrapped_blueprint.route("/u/<username>/wrapped/<int:year>")
@login_required
def wrapped(username, year=None):
    now = datetime.now()
    if year is None:
        # The new year's Wrapped opens on Nov 26; until then it is last year's.
        year = now.year if (now.month, now.day) >= (11, 26) else now.year - 1

    userinfo = session.get("userinfo", {})
    translations = _translations(userinfo)

    def fill(key, n=None, **values):
        """A translated phrase with {n} and other placeholders filled in the browser,
        which picks the plural form and formats the numbers for the locale."""
        return Markup('<span class="fill" data-forms="{}" data-values="{}"></span>').format(
            json.dumps(translations[key]), json.dumps({"n": n, **values}, default=str)
        )

    years = sorted(
        {int(y) for y in get_distinct_stat_years(username, "combined") if y and int(y) <= now.year},
        reverse=True,
    )

    return render_template(
        "wrapped.html",
        **{
            **translations,
            **userinfo,
            "title": f"{translations['about_explore_wrapped_h']} {year}",
            "data": get_wrapped_data(username, year),
            "available_years": years,
            "fill": fill,
            "t": translations,
        },
    )


@wrapped_blueprint.route("/u/<username>/wrapped/<int:year>/personas")
@login_required
def wrapped_personas(username, year):
    """Every travel profile, what puts a traveller in it, and where this one stands on each."""
    with pg_session() as pg:
        population = _population(pg, year)
        row = pg.execute(
            wrapped_sql.population(), {"user_id": get_user_id(username), "year": year}
        ).fetchone()
    me = _features(row) if row else None
    persona = stats = None
    order = list(PERSONA_ICONS)
    if population["users"]:
        stats = _trait_stats(population, me)
        if me:
            persona = _persona(me, population)[0]
            # Strongest first. The sort is stable, so ties keep the order _persona
            # breaks them in, and the first card is the profile it would pick.
            order = sorted(PERSONA_ICONS, key=lambda k: -stats[k]["beaten"])

    userinfo = session.get("userinfo", {})
    translations = _translations(userinfo)
    return render_template(
        "wrapped_personas.html",
        **{
            **translations,
            **userinfo,
            "title": translations["wrapped_personas_title"],
            "t": translations,
            "username": username,
            "year": year,
            "persona": persona,
            "order": order,
            "icons": PERSONA_ICONS,
            "stats": stats,
            "shares": _persona_shares(population) if population["users"] else None,
        },
    )


@wrapped_blueprint.route("/u/<username>/wrapped/<int:year>/map.png")
@login_required
def wrapped_map(username, year):
    with pg_session() as pg:
        rows = pg.execute(
            wrapped_sql.map_lines(), {"user_id": get_user_id(username), "year": year, "until": None}
        ).fetchall()
    path = render_year_map([(r.trip_type, json.loads(r.geojson)) for r in rows])
    if path is None:
        abort(404)
    return send_file(path, mimetype="image/png", max_age=24 * 3600)
