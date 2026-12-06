"""Someone's own rail coverage on a map: the coverage leaderboard's, with only their percentages."""

from glob import glob
from pathlib import Path

from flask import Blueprint, render_template, request, session

from src.pg import pg_session
from src.users import User
from src.utils import getUser, lang, login_required, public_required

coverage_blueprint = Blueprint("coverage", __name__)

NETWORKS = "country_percent/countries/processed/*.geojson"


# The trips a coverage is worked out from: the same as in src/sql/trips/get_trips_country.sql
TRAVELLED = """
    SELECT DISTINCT upper(country) AS cc
    FROM trips, jsonb_object_keys(countries::jsonb) AS country
    WHERE user_id = :user_id
      AND trip_type IN ('train', 'tram', 'metro', 'rail')
      AND countries IS NOT NULL
      AND NOT (COALESCE(utc_start_datetime, start_datetime) IS NULL AND is_project)
      AND (COALESCE(utc_start_datetime, start_datetime) IS NULL
           OR NOW() > COALESCE(utc_start_datetime, start_datetime))
"""


def _coverage_codes():
    """Every place with a coverage file, and the countries made of such regions."""
    codes = {Path(path).stem for path in glob(NETWORKS)}
    return codes | {code.split("-")[0] for code in codes}


def _places(user, own):
    """[{cc, percent, rank, todo}] of the countries started, with all their regions. A percentage
    is None until the place's own page has been opened, which works it out: `todo` are the
    countries travelled in without that, only told to the user themselves. The rank is the
    leaderboard's, None for those who are not on it."""
    others = [u.username for u in User.query.filter_by(leaderboard=True)] if user.leaderboard else []
    with pg_session() as pg:
        rows = pg.execute(
            """
            SELECT upper(p.cc) AS cc, p.percent,
                   (SELECT COUNT(DISTINCT o.percent) + 1 FROM percents o
                    WHERE o.cc = p.cc AND o.percent > p.percent AND o.username = ANY(:others)) AS rank
            FROM percents p
            WHERE p.username = :username AND p.cc != 'world_squares'
            """,
            {"username": user.username, "others": others},
        ).fetchall()
        travelled = {row["cc"] for row in pg.execute(TRAVELLED, {"user_id": user.uid}).fetchall()} if own else set()
    known = {row["cc"]: row for row in rows}
    started = travelled | {code.split("-")[0] for code, row in known.items() if row["percent"] > 0}
    return [
        {
            "cc": code,
            "percent": known[code]["percent"] if code in known else None,
            "rank": known[code]["rank"] if user.leaderboard and code in known and known[code]["percent"] > 0 else None,
            "todo": code in travelled and code not in known,
        }
        for code in sorted(_coverage_codes())
        if code.split("-")[0] in started
    ]


def _page(username):
    strings = lang[session["userinfo"]["lang"]]
    own = username == getUser()
    places = _places(User.query.filter_by(username=username).first(), own)
    countries = [place for place in places if "-" not in place["cc"]]
    return render_template(
        "coverage.html",
        title=strings["leaderboardTrainCountries"],
        username=username,
        nav="bootstrap/navigation.html" if own else "bootstrap/public_nav.html",
        page_url=request.path,
        places=places,
        started=sum(1 for c in countries if c["percent"]),
        complete=sum(1 for c in countries if (c["percent"] or 0) >= 100),
        todo=sum(1 for c in countries if c["todo"]),
        country_total=sum(1 for code in _coverage_codes() if "-" not in code),
        **strings,
        **session["userinfo"],
    )


@coverage_blueprint.route("/u/<username>/coverage")
@login_required
def own_coverage(username):
    return _page(username)


@coverage_blueprint.route("/public/<username>/coverage")
@public_required
def public_coverage(username):
    return _page(username)
