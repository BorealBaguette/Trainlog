import json
import logging
import os
import re
import smtplib
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from email.mime.text import MIMEText
from functools import wraps
from glob import glob
from inspect import getcallargs

import pytz
import requests
from flask import abort, redirect, request, session, url_for
from timezonefinder import TimezoneFinder

from py.utils import get_flag_emoji, getCountryFromCoordinates, load_config
from src.consts import Env
from src.pg import pg_session
from src.sql.trips import get_current_trip_query
from src.users import Friendship, User, authDb

# TimezoneFinder loads its boundary data on construction, which is expensive. It is
# thread-safe for read-only lookups, so build it once and reuse it everywhere.
_timezone_finder = TimezoneFinder()

logger = logging.getLogger(__name__)

owner = load_config()["owner"]["username"]


def getNameFromPath(path):
    return re.search(r"[A-Za-z0-9_\-.]+(?=\.[A-Za-z0-9]+$)", path).group(0)


def readLang():
    languages = {}
    for lang_path in glob("lang/*.json"):
        with open(lang_path, "r", encoding="utf-8") as lang:
            languages[getNameFromPath(lang_path)] = json.loads(lang.read())
    return languages


class _LiveLang(dict):
    """readLang() that picks up edited translation files without a restart.

    The admin editor only writes the JSON file, and each gunicorn worker keeps
    its own copy in memory, so nothing but a restart would show an edit. Instead
    every read checks — at most once a second — whether any lang file changed
    and reloads it in place, so the object other modules imported stays valid.
    """

    _INTERVAL = 1.0

    def __init__(self):
        super().__init__()
        self._stamp = None
        self._checked = 0.0
        self._refresh()

    def _refresh(self):
        now = time.monotonic()
        if now - self._checked < self._INTERVAL:
            return
        self._checked = now
        stamp = max(os.stat(path).st_mtime_ns for path in glob("lang/*.json"))
        if stamp == self._stamp:
            return
        try:
            fresh = readLang()
        except (OSError, ValueError):
            # An editor save caught half-written: keep what is loaded and look
            # again on the next read rather than fail the request.
            return
        self._stamp = stamp
        super().update(fresh)

    def __getitem__(self, key):
        self._refresh()
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._refresh()
        return super().get(key, default)

    def __contains__(self, key):
        self._refresh()
        return super().__contains__(key)

    def __iter__(self):
        self._refresh()
        return super().__iter__()

    def keys(self):
        self._refresh()
        return super().keys()

    def items(self):
        self._refresh()
        return super().items()


lang = _LiveLang()


@contextmanager
def managed_cursor(connection):
    cursor = connection.cursor()
    try:
        yield cursor
    finally:
        cursor.close()


def owner_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get(owner):
            abort(401)
        return f(*args, **kwargs)

    return decorated_function


def is_feature_admin_or_owner():
    userinfo = session.get("userinfo", {})
    return bool(userinfo.get("is_owner") or userinfo.get("is_feature_admin"))


def feature_admin_or_owner_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not is_feature_admin_or_owner():
            abort(401)
        return f(*args, **kwargs)

    return decorated_function


def posted_trip_data():
    """The trip the app posts to the routing pages, parsed: it ends up in a <script>,
    so it must be data (rendered with |tojson), never markup or code."""
    raw = request.form.get("trip_data")
    if raw is None:
        return request.get_json(silent=True)
    try:
        return json.loads(raw)
    except ValueError:
        abort(400)


def getUser():
    return session.get("logged_in") if session.get("logged_in") else "public"


# Test
def get_user_id(username: str | None = None) -> int | None:
    """
    Get the specified user's id, or the logged-in user's id if username is not specified.

    :param username: the username of the user to query, :code:`None` to query the currently logged-in user.
    :return: the user's id, or :code:`None` if the user is not logged-in or if the specified user does not exist.
    """
    if username is None:
        return (
            session.get("logged_in_user_id")
            if session.get("logged_in_user_id")
            else None
        )
    else:
        user = User.query.filter_by(username=username).first()
        return user.uid if user is not None else None


def get_username(user_id: int | None = None) -> str | None:
    """
    Get the specified user' s ussername, or the logged-in user's username if user_id is not specified.

    :param user_id: the id of the user to query, :code:`None` to query the currently logged-in user.
    :return: the user's username, or :code:`None` if the user is not logged-in or if the specified user does not exist.
    """
    if user_id is None:
        return session.get("logged_in") if session.get("logged_in") else None
    else:
        user = User.query.filter_by(uid=user_id).first()
        return user.username if user is not None else None


def has_current_trip(user_id: int | None = None) -> bool:
    """
    Whether the specified user has a current trip, or whether the currently logged in user has a current trip when user_id is not specified.
    """
    if not user_id:
        return False

    with pg_session() as pg:
        trip = pg.execute(get_current_trip_query(), {"user_id": user_id}).fetchone()
    return trip is not None


def _parse_precise_datetime(value):
    """Parse 'YYYY-MM-DDTHH:MM' from the form, tolerating a trailing ':SS' (e.g. GPX
    imports that include seconds). Seconds are always dropped — the DB stores
    minute-resolution times, and the seconds field is reserved as a marker
    (00 = precise, 01 = date-only)."""
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).replace(second=0, microsecond=0)
        except ValueError:
            continue
    raise ValueError(f"Unrecognised datetime: {value!r}")


def processDates(new_trip, new_path):
    man_duration = utc_start_datetime = utc_end_datetime = None
    if new_trip["precision"] == "preciseDates":
        start_datetime = _parse_precise_datetime(new_trip["newTripStart"])
        end_datetime = _parse_precise_datetime(new_trip["newTripEnd"])
        utc_start_datetime = getUtcDatetime(dateTime=start_datetime, **new_path[0])
        utc_end_datetime = getUtcDatetime(dateTime=end_datetime, **new_path[-1])

    elif new_trip["precision"] == "onlyDate":
        start_datetime = datetime.strptime(
            new_trip["onlyDate"] + "T00:00:01", "%Y-%m-%dT%H:%M:%S"
        )
        end_datetime = datetime.strptime(
            new_trip["onlyDate"] + "T00:00:01", "%Y-%m-%dT%H:%M:%S"
        )
        if new_trip.get("onlyDateDuration") != "":
            man_duration = new_trip.get("onlyDateDuration")

    else:
        if new_trip.get("onlyDateDuration") != "":
            man_duration = new_trip.get("onlyDateDuration")
        # Default to "future" when unknownType is absent (e.g. app/import payloads
        # that send precision=unknown without selecting past/future).
        if new_trip.get("unknownType") == "past":
            start_datetime = end_datetime = -1
        else:
            start_datetime = end_datetime = 1
    return (
        man_duration,
        start_datetime,
        end_datetime,
        utc_start_datetime,
        utc_end_datetime,
    )


# The two Xinjiang zones follow Beijing time (UTC+8) in practice, not the IANA
# +06:00. getUtcDatetime/getLocalDatetime (and the ICS feed, via get_zone_timezone)
# must agree on this, so the decision lives here as the single source of truth.
XINJIANG_OVERRIDE_ZONES = ("Asia/Urumqi", "Asia/Kashgar")


def get_zone_timezone(timezone_str):
    """The tzinfo the app interprets a zone name as.

    Honours the Xinjiang override (Asia/Urumqi, Asia/Kashgar → fixed UTC+8, since
    the region follows Beijing time, not the IANA +06:00); any other zone uses its
    real IANA definition.
    """
    if timezone_str in XINJIANG_OVERRIDE_ZONES:
        return pytz.FixedOffset(480)  # 480 minutes = 8 hours
    return pytz.timezone(timezone_str)


def getUtcDatetime(lat, lng, dateTime):
    timezone_str = _timezone_finder.timezone_at(lat=lat, lng=lng)
    localized_datetime = get_zone_timezone(timezone_str).localize(dateTime)
    utc_datetime = localized_datetime.astimezone(pytz.utc).replace(tzinfo=None)
    return utc_datetime


def getLocalDatetime(lat, lng, dateTime):
    timezone_str = _timezone_finder.timezone_at(lat=lat, lng=lng)
    local_datetime = dateTime.astimezone(get_zone_timezone(timezone_str)).replace(
        tzinfo=None
    )
    return local_datetime


def sendEmail(address, subject, message):
    config = load_config()

    try:
        server = smtplib.SMTP(
            config["smtp"]["server"], config["smtp"]["port"], timeout=10
        )

        server.starttls()  # Secure the connection
        server.login(config["smtp"]["user"], config["smtp"]["password"])

        msg = MIMEText(message, "html")
        msg["From"] = config["smtp"]["user"]
        msg["To"] = address
        msg["Subject"] = subject
        server.sendmail(msg["From"], msg["To"], msg.as_string())

        server.quit()

    except Exception as e:
        print("Error:", e)


def sendEmailToUser(user_id, subject, message):
    try:
        user = User.query.filter_by(uid=user_id).first()
        if not user:
            print(f"User with ID {user_id} not found.")
            return False

        sendEmail(user.email, subject, message)
        return True

    except Exception as e:
        print("Error sending email to user:", e)
        return False


def sendOwnerEmail(subject, message):
    address = load_config()["owner"]["email"]
    if "127.0.0.1" in request.url or "localhost" in request.url:
        print(f"Email to: {address}\nSubject: {subject}\nMessage: {message}")
    else:
        sendEmail(address, subject, message)


def listOperatorsLogos(tripType=None):
    """
    Return list of available logos for operators from the database.
    If a tripType is provided, it will filter logos based on that type.
    """
    logo_types = {
        "operator": "Operator",
        "accommodation": "Accommodation",
        "car": "Car",
        "poi": "Point of Interest",
    }

    # Default to fetching all logo types if no tripType is specified
    selected_types = logo_types.keys() if tripType is None else [tripType]

    logoURLs = {}
    with pg_session() as pg:
        for logo_type in selected_types:
            # Fetch logos based on operator_type field
            rows = pg.execute(
                """
                SELECT o.short_name, l.logo_url
                FROM operators o
                JOIN operator_logos l ON o.operator_id = l.operator_id
                WHERE o.operator_type = :logo_type
            """,
                {"logo_type": logo_type},
            ).fetchall()

            for row in rows:
                logoURLs[row["short_name"]] = row["logo_url"]

    return logoURLs


def post_to_discord(
    webhook_type,
    title,
    description,
    url=None,
    fields=None,
    color=0x5865F2,
    footer_text=None,
):
    try:
        webhook_url = load_config()["discord"][webhook_type]
        embed_data = {
            "embeds": [
                {
                    "title": title,
                    "description": description[
                        :4096
                    ],  # Discord's max description length
                    "color": color,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ]
        }

        # Add URL if provided (makes title clickable)
        if url:
            embed_data["embeds"][0]["url"] = url

        # Add fields if provided
        if fields:
            embed_data["embeds"][0]["fields"] = fields

        # Add footer if provided
        if footer_text:
            embed_data["embeds"][0]["footer"] = {"text": footer_text}

        response = requests.post(
            webhook_url,
            data=json.dumps(embed_data),
            headers={"Content-Type": "application/json"},
            timeout=5,
        )

        return response.status_code == 204

    except Exception as e:
        print(f"Discord webhook failed: {e}")
        return False


def public_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        inspection = getcallargs(f, *args, **kwargs)
        username = inspection["username"]
        user = User.query.filter_by(username=username).first()

        friends = (
            authDb.session.query(User.uid, User.username)
            .join(Friendship, User.uid == Friendship.friend_id)
            .filter(Friendship.user_id == user.uid, Friendship.accepted != None)  # noqa: E711
            .all()
        )
        friendsList = [username for (uid, username) in friends]
        if user is None:
            abort(404)
        elif (
            not user.is_public()
            and not session.get(owner)
            and username != getUser()
            and getUser() not in friendsList
        ):
            abort(401)
        else:
            return f(*args, **kwargs)

    return decorated_function


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("logged_in") or not session.get("logged_in_user_id"):
            return redirect(url_for("login", next=request.path))

        inspection = getcallargs(f, *args, **kwargs)
        username = inspection["username"]
        user = User.query.filter_by(username=username).first()
        if user is None:
            abort(404)
        elif not (session.get(username) or session.get(owner)):
            abort(401)

        user.last_login = datetime.now(UTC)
        authDb.session.commit()
        return f(*args, **kwargs)

    return decorated_function


# Each admin area is its own flag on User; nobody holds them all but the owner.
ADMIN_SCOPES = {
    "operators_admin": {
        "label": "Operators",
        "icon": "fa-building",
        "color": "#B8860B",
    },
    "vehicles_admin": {"label": "Vehicles", "icon": "fa-train", "color": "#D35400"},
    "ships_admin": {"label": "Ships", "icon": "fa-ship", "color": "#1F5FA8"},
    "stations_admin": {
        "label": "Stations",
        "icon": "fa-location-dot",
        "color": "#C2185B",
    },
    "countries_admin": {"label": "Coverage", "icon": "fa-flag", "color": "#5D8A1F"},
}


def admin_required(scope):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = User.query.filter_by(username=session.get("logged_in")).first()
            if not ((user and getattr(user, scope)) or session.get(owner)):
                abort(401)
            return f(*args, **kwargs)

        return decorated_function

    return decorator


def translator_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = User.query.filter_by(username=session.get("logged_in")).first()
        if not ((user and user.translator) or session.get(owner)):
            abort(401)
        return f(*args, **kwargs)

    return decorated_function


def check_and_increment_fr24_usage(username, limit=5):
    month_key = datetime.now(UTC).strftime("%Y-%m")

    is_premium = bool(User.query.filter_by(username=username).first().premium)

    with pg_session() as pg:
        row = pg.execute(
            """
            SELECT fr24_calls FROM fr24_usage
            WHERE username = :username AND month_year = :month_year
            """,
            {"username": username, "month_year": month_key},
        ).fetchone()

        if row:
            fr24_calls = row[0]
        else:
            fr24_calls = 0
            pg.execute(
                """
                INSERT INTO fr24_usage (username, month_year, fr24_calls)
                VALUES (:username, :month_year, 0)
                ON CONFLICT DO NOTHING
                """,
                {"username": username, "month_year": month_key},
            )

        # Increment usage
        pg.execute(
            """
            UPDATE fr24_usage
            SET fr24_calls = fr24_calls + 1
            WHERE username = :username AND month_year = :month_year
            """,
            {"username": username, "month_year": month_key},
        )

    # Only apply limit if user is not premium
    if not is_premium and fr24_calls >= limit:
        return False

    return True


def fr24_usage(username):
    if User.query.filter_by(username=username).first().premium:
        return "premium"

    month_key = datetime.now(UTC).strftime("%Y-%m")

    with pg_session() as pg:
        row = pg.execute(
            """
            SELECT fr24_calls
            FROM fr24_usage
            WHERE username = :username AND month_year = :month_year
            """,
            {"username": username, "month_year": month_key},
        ).fetchone() or (0,)
    return row[0]


def check_and_increment_ai_usage(username, count=1, limit=10):
    month_key = datetime.utcnow().strftime("%Y-%m")
    is_premium = bool(User.query.filter_by(username=username).first().premium)

    with pg_session() as pg:
        row = pg.execute(
            """
            SELECT ai_calls FROM ai_usage
            WHERE username = :username AND month_year = :month_year
            """,
            {"username": username, "month_year": month_key},
        ).fetchone()
        if row:
            ai_calls = row[0]
        else:
            ai_calls = 0
            pg.execute(
                """
                INSERT INTO ai_usage (username, month_year, ai_calls)
                VALUES (:username, :month_year, 0)
                ON CONFLICT DO NOTHING
                """,
                {"username": username, "month_year": month_key},
            )

        # Check limit before incrementing (for non-premium)
        if not is_premium and ai_calls + count > limit:
            return False

        # Increment usage
        pg.execute(
            """
            UPDATE ai_usage
            SET ai_calls = ai_calls + :count
            WHERE username = :username AND month_year = :month_year
            """,
            {"count": count, "username": username, "month_year": month_key},
        )

    return True


def ai_usage(username):
    if User.query.filter_by(username=username).first().premium:
        return "premium"
    month_key = datetime.utcnow().strftime("%Y-%m")
    with pg_session() as pg:
        row = pg.execute(
            """
            SELECT ai_calls
            FROM ai_usage
            WHERE username = :username AND month_year = :month_year
            """,
            {"username": username, "month_year": month_key},
        ).fetchone() or (0,)
    return row[0]


def get_default_trip_visibility(x):
    match x:
        case "accommodation":
            return "private"
        case "aerialway":
            return "public"
        case "bus":
            return "public"
        case "car":
            return "private"
        case "cycle":
            return "private"
        case "scooter":
            return "private"
        case "ferry":
            return "public"
        case "funicular":
            return "public"
        case "helicopter":
            return "public"
        case "metro":
            return "public"
        case "poi":
            return "private"
        case "rail":
            return "public"
        case "restaurant":
            return "private"
        case "ski":
            return "private"
        case "train":
            return "public"
        case "tram":
            return "public"
        case "walk":
            return "private"
        case _:
            return "public"


def current_user_is_friend_with(target_username):
    current_user = getUser()
    if current_user != "public":
        current_user_id = User.query.filter_by(username=current_user).first().uid
        target_user_id = (
            authDb.session.query(User.uid, User.username)
            .filter(User.username == target_username)
            .first()
            .uid
        )
        return (
            current_user_id == target_user_id
            or (
                authDb.session.query(User.uid, User.username)
                .join(Friendship, User.uid == Friendship.friend_id)
                .filter(
                    Friendship.user_id == target_user_id,
                    Friendship.friend_id == current_user_id,
                    # .isnot(None), not `is not None`: the latter is a Python
                    # identity test on the Column, which SQLAlchemy renders as a
                    # constant true — every pending request counted as a friendship.
                    Friendship.accepted.isnot(None),
                )
                .first()
            )
            is not None
        )
    else:
        return 0


def external_url(*args, **kwargs):
    """url_for(_external=True) but forced to https outside local dev.

    Behind a reverse proxy Flask only sees the internal http request, so
    _external URLs come out as http://. We don't terminate TLS, the proxy does,
    so the public URL is https everywhere except local.
    """
    url = url_for(*args, _external=True, **kwargs)
    if os.environ.get("ENVIRONMENT") != Env.LOCAL.value and url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    return url


def parse_date(date: str):
    try:
        return datetime.strptime(date, "%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    try:
        return datetime.strptime(date, "%Y-%m-%d %H:%M:%S.%f")
    except Exception:
        pass
    try:
        return datetime.strptime(date, "%Y/%m/%d %H:%M:%S")
    except Exception:
        pass
    try:
        return datetime.strptime(date, "%d/%m/%Y %H:%M")
    except Exception:
        pass
    try:
        return datetime.strptime(date, "%Y-%m-%d")
    except Exception:
        logger.error(f"Date format not recognized: {date} ({type(date)})")
        raise


def flag_stations(trip_id, patched):
    """Give a patched station name without a flag its country's, from where the trip
    starts or ends: pages split the flag off a name's first two characters."""
    missing = [
        column
        for column in ("origin_station", "destination_station")
        if patched.get(column)
        and not re.match(r"[\U0001F1E6-\U0001F1FF]{2}", str(patched[column]))
    ]
    if not missing:
        return
    if patched.get("path"):
        path = json.loads(patched["path"])
        ends = [(path[0]["lat"], path[0]["lng"]), (path[-1]["lat"], path[-1]["lng"])]
    else:
        with pg_session() as pg:
            row = pg.execute(
                """SELECT ST_Y(s) AS s_lat, ST_X(s) AS s_lng, ST_Y(e) AS e_lat, ST_X(e) AS e_lng
                   FROM paths, LATERAL (SELECT ST_StartPoint(ST_GeometryN(geom, 1)) AS s,
                       ST_EndPoint(ST_GeometryN(geom, ST_NumGeometries(geom))) AS e) ends
                   WHERE trip_id = :trip_id""",
                {"trip_id": trip_id},
            ).fetchone()
        ends = [(row["s_lat"], row["s_lng"]), (row["e_lat"], row["e_lng"])]
    for column in missing:
        lat, lng = ends[0 if column == "origin_station" else 1]
        code = getCountryFromCoordinates(lat, lng)["countryCode"]
        patched[column] = f"{get_flag_emoji(code)} {str(patched[column]).strip()}"
