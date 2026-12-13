from datetime import UTC, datetime

import sqlalchemy
from flask import g, session
from flask_sqlalchemy import SQLAlchemy

authDb = SQLAlchemy()


class User(authDb.Model):
    uid = authDb.Column(authDb.Integer, primary_key=True)
    username = authDb.Column(authDb.String(100), unique=True, nullable=False)
    email = authDb.Column(authDb.String(100), unique=True, nullable=False)
    pass_hash = authDb.Column(authDb.String(100), nullable=False)
    lang = authDb.Column(authDb.String(2), nullable=False, default="en")
    share_level = authDb.Column(authDb.Integer, nullable=False, default=0)
    leaderboard = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Show the map of their squares on the leaderboard without a public profile, which
    # shares it anyway (shares_squares)
    leaderboard_squares = authDb.Column(authDb.Boolean, nullable=False, default=False)
    creation_date = authDb.Column(
        authDb.DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )
    last_login = authDb.Column(
        authDb.DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )
    operators_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    vehicles_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    ships_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    stations_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    countries_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    alpha = authDb.Column(authDb.Boolean, nullable=False, default=False)
    translator = authDb.Column(authDb.Boolean, nullable=False, default=False)
    user_currency = authDb.Column(authDb.String(3), nullable=False, default="EUR")
    friend_search = authDb.Column(authDb.Boolean, nullable=False, default=True)
    colorblind = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # "auto" (follow the OS), "light" or "dark" — see src/theme.py.
    theme = authDb.Column(authDb.String(10), nullable=False, default="light")
    # Leaflet's raster tiles inverted in the dark theme
    dark_leaflet = authDb.Column(authDb.Boolean, nullable=False, default=False)
    reset_token = authDb.Column(authDb.String(100), default="")
    # Per-user secret token for the GPSLogger GPX ingest endpoint
    # (/api/gps/<token>/upload). Scoped to GPS ingest only; regenerable.
    gps_token = authDb.Column(authDb.String(100), default="")
    # Per-user secret token for the MCP server (/mcp?api_key=<token>), letting an
    # external AI manage this user's trips. Regenerable; revokes on regenerate.
    mcp_token = authDb.Column(authDb.String(100), default="")
    # Per-user secret token for the calendar feed (/u/<username>/trips.ics), letting
    # access to that user's trip feed. Scoped to ICS export only; regenerable.
    ics_token = authDb.Column(authDb.String(100), default="")
    # Opt-in for the public ICS calendar feed (/u/<username>/trips.ics). Off by
    # default: the token feed is the main feature, and the public feed broadcasts
    # the user's public trips, so it must be switched on explicitly.
    ics_public_feed = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Master switch for the whole calendar feature. Off by default: the private
    # feed broadcasts all of a user's private/friends trips, so it must not be on
    # without explicit opt-in. Users enable it on the Integrations tab.
    ics_feed_enabled = authDb.Column(authDb.Boolean, nullable=False, default=False)
    default_landing = authDb.Column(authDb.String(20), nullable=False, default="map")
    appear_on_global = authDb.Column(authDb.Boolean, nullable=False, default=False)
    tileserver = authDb.Column(authDb.String(50), nullable=False, default="default")
    globe = authDb.Column(authDb.Boolean, nullable=False, default=False)
    premium = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Which BMC membership tier ("trainlogger", "first_class", "rail_baron") is
    # currently active, if any. Drives which Discord role sync_discord_tier grants
    # — kept in sync with `premium` by apply_membership_status (src/api/bmc.py).
    premium_tier = authDb.Column(authDb.String(20), nullable=True)
    # BMC's stable per-supporter id, pinned the first time a webhook is matched
    # to this user (by email, claim link, or manual assign). Checked before email
    # on later events, so a subsequent cancellation still finds this account even
    # if the user has since changed their Trainlog login email away from the
    # address BMC has on file for them.
    bmc_supporter_id = authDb.Column(authDb.String(30), nullable=True, index=True)
    # Set when a membership.cancelled/.paused webhook arrives for a currently
    # premium user. Policy: honor already-paid-for access — don't revoke
    # immediately, just record the paid-through date here so it's visible on
    # /admin for manual revocation once it's actually passed. Cleared by a new
    # grant event (re-subscription) or a manual revoke via /toggle_role.
    premium_cancel_at = authDb.Column(authDb.DateTime, nullable=True)
    feature_admin = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Premium-only: render flight tracks as a 3D altitude profile on trip pages.
    flight_3d = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Premium-only: while a flight is in the air, draw its flown-so-far track from FR24
    # instead of a geodesic. Off by default even for premium, because broadcasting a
    # real-time position is a materially different disclosure from a historical log.
    live_tracking = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Premium-only: record the aircraft FR24 sees (type and registration) over
    # what was logged. Opt-in, since it rewrites the user's own logging.
    live_tracking_details = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Routing: start with "pass exactly through every point" on.
    exact_waypoints = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Language of the map background's labels: "" follows the site language, "native" is
    # as written locally, "local" the same + Latin below a non-Latin name, "int" in Latin
    # letters only, anything else is a site language code.
    map_lang = authDb.Column(authDb.String(10), nullable=False, default="")
    # How stations are named in searches (src/quai.py): "" in the user's language, "local" as
    # written where they are (北京南), "int" in Latin letters (Beijingnan); and whether always
    # in the script of the user's language, transliterated where OSM has no name in it.
    station_names = authDb.Column(authDb.String(10), nullable=False, default="int")
    # Station search by quai (src/quai.py) rather than Photon: in beta, so opted into.
    new_station_search = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # A rail trip's station search: every rail mode's stations at once, not only on asking
    # (src/quai.py, other_modes).
    all_rail_stations = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Routing: timetable stops the page put on their track (or direction's stop position) are
    # passed exactly, not just near; a wrongly mapped track then sends the route astray.
    exact_tracks = authDb.Column(authDb.Boolean, nullable=False, default=False)
    station_script = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Flights' delays saved from their actual times (src/flight_timeline.py, fill_delays):
    # a departure counts as late past late_departure_minutes, an arrival as early past
    # early_arrival_minutes (None: never).
    late_departure_minutes = authDb.Column(authDb.Integer, nullable=True, default=15)
    early_arrival_minutes = authDb.Column(authDb.Integer, nullable=True)
    # Discord user id, set via the /discord/connect OAuth flow. Used to grant/revoke
    # the premium role automatically when membership status changes.
    discord_id = authDb.Column(authDb.String(30), nullable=True)
    # Discord's @username at the time of linking (display only — not re-synced,
    # so it can go stale if they rename on Discord; discord_id is the real key).
    discord_username = authDb.Column(authDb.String(50), nullable=True)
    # Post this user's public trips to the Trainlog Discord channel as they depart (see
    # src/trip_announcer.py). Off by default: it broadcasts where someone is,
    # which is a different disclosure from a trip sitting on their profile.
    discord_autopost = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # Whether the Trainlog server is one of the places trips are posted to, like
    # each of the user's own webhooks. Independent of discord_autopost, which
    # only decides whether posting happens by itself at departure.
    discord_main_enabled = authDb.Column(authDb.Boolean, nullable=False, default=True)
    # Show the linked Discord account's picture instead of an initial wherever this
    # user appears to others (friends, shared tags, friend search — see
    # user_avatars in app.py). Off by default: nothing is shown unless asked.
    discord_avatar = authDb.Column(authDb.Boolean, nullable=False, default=False)
    # The Discord picture's address and when it was last asked for: every worker
    # reads it here instead of asking Discord, which rate-limits those lookups.
    discord_avatar_url = authDb.Column(authDb.String(200), nullable=True)
    discord_avatar_checked = authDb.Column(authDb.DateTime, nullable=True)
    # Email change requested but not yet confirmed. `email` itself only updates
    # once the user clicks the link sent to `pending_email` (see
    # /u/<username>/change_email), so a user can't take over an inbox they don't
    # control — this also gates BMC webhook matching, which is keyed on `email`.
    pending_email = authDb.Column(authDb.String(100), nullable=True)
    email_verify_token = authDb.Column(authDb.String(100), nullable=True)
    # What a plain shared link to this user's trips shows (src/share_view.py). Off by
    # default: a price only leaves the account when its owner says so.
    share_price = authDb.Column(authDb.Boolean, nullable=False, default=False)
    share_carbon = authDb.Column(authDb.Boolean, nullable=False, default=False)

    def toDict(self):
        return {
            "uid": self.uid,
            "username": self.username,
            "email": self.email,
            "lang": self.lang,
            "leaderboard": self.leaderboard,
            "leaderboard_squares": self.leaderboard_squares,
            "operators_admin": self.operators_admin,
            "vehicles_admin": self.vehicles_admin,
            "ships_admin": self.ships_admin,
            "stations_admin": self.stations_admin,
            "countries_admin": self.countries_admin,
            "alpha": self.alpha,
            "translator": self.translator,
            "creation_date": self.creation_date,
            "last_login": self.last_login,
            "reset_token": self.reset_token,
            "gps_token": self.gps_token,
            "mcp_token": self.mcp_token,
            "ics_token": self.ics_token,
            "ics_public_feed": self.ics_public_feed,
            "ics_feed_enabled": self.ics_feed_enabled,
            "share_level": self.share_level,
            "user_currency": self.user_currency,
            "colorblind": self.colorblind,
            "theme": self.theme,
            "dark_leaflet": self.dark_leaflet,
            "tileserver": self.tileserver,
            "globe": self.globe,
            "premium": self.premium,
            "feature_admin": self.feature_admin,
            "flight_3d": self.flight_3d,
            "live_tracking": self.live_tracking,
            "live_tracking_details": self.live_tracking_details,
            "exact_waypoints": self.exact_waypoints,
            "map_lang": self.map_lang,
            "station_names": self.station_names,
            "new_station_search": self.new_station_search,
            "station_script": self.station_script,
            "all_rail_stations": self.all_rail_stations,
            "exact_tracks": self.exact_tracks,
            "discord_id": self.discord_id,
            "discord_username": self.discord_username,
            "discord_autopost": self.discord_autopost,
            "discord_avatar": self.discord_avatar,
            "pending_email": self.pending_email,
            "share_price": self.share_price,
            "share_carbon": self.share_carbon,
        }

    def is_public(self):
        return self.share_level >= 2

    def shares_squares(self):
        return bool(self.leaderboard and (self.is_public() or self.leaderboard_squares))

    def is_public_trips(self):
        return self.share_level >= 1


class PendingBmcEvent(authDb.Model):
    """A BMC membership webhook that couldn't be matched to a Trainlog user at
    the time it arrived (no User.email matches the supporter's BMC email). Kept
    so it can be replayed if a user later confirms a matching email change (see
    /u/<username>/change_email), clicks the claim link emailed to them (see
    /api/bmc/claim/<token>), or the owner manually assigns it (/api/bmc/assign)."""

    __tablename__ = "pending_bmc_event"
    id = authDb.Column(authDb.Integer, primary_key=True)
    supporter_email = authDb.Column(authDb.String(100), nullable=False, index=True)
    # BMC's stable per-supporter id, carried through so it can be pinned onto
    # the User once this event is applied (see User.bmc_supporter_id).
    supporter_id = authDb.Column(authDb.String(30), nullable=True)
    grant = authDb.Column(authDb.Boolean, nullable=False)
    tier = authDb.Column(authDb.String(20), nullable=True)
    event_type = authDb.Column(authDb.String(50), nullable=False)
    # Shared across every pending row for the same supporter_email, so one
    # emailed link claims all of them at once. Set the first time we email a
    # given address; reused (not regenerated) for later events from that email.
    claim_token = authDb.Column(authDb.String(64), nullable=True, index=True)
    created_at = authDb.Column(
        authDb.DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )


class Friendship(authDb.Model):
    __tablename__ = "friendship"
    id = authDb.Column(authDb.Integer, primary_key=True)
    user_id = authDb.Column(
        authDb.Integer, authDb.ForeignKey("user.uid"), nullable=False
    )
    friend_id = authDb.Column(
        authDb.Integer, authDb.ForeignKey("user.uid"), nullable=False
    )
    created_at = authDb.Column(
        authDb.DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )
    accepted = authDb.Column(authDb.DateTime, default=None)

    # Relationships
    user = authDb.relationship("User", foreign_keys=[user_id], backref="user_friends")
    friend = authDb.relationship(
        "User", foreign_keys=[friend_id], backref="friend_users"
    )


def valid_station_names(value):
    """Whether `value` is a way of naming stations: "", "local", "int" or a language."""
    from src.utils import lang

    return value in ("", "local", "int") or value in lang


def station_names_context():
    """Template variables: the languages stations can be named in, and how the logged-in user
    has them named (the settings, and new.html's ?stationnames testing panel)."""
    from src.utils import lang

    station_names, station_script = station_name_settings()
    return {
        "station_name_langs": [
            {"code": code, "name": lang[code][code]} for code in sorted(lang)
        ],
        "station_names_setting": station_names,
        "station_script_setting": station_script,
    }


def ensure_station_name_columns(db_session):
    """The station search settings' columns, on an auth.db made before them."""
    existing = {
        row[1] for row in db_session.execute(sqlalchemy.text("PRAGMA table_info(user)"))
    }
    for column, definition in (
        ("station_names", "VARCHAR(10) NOT NULL DEFAULT 'int'"),
        ("station_script", "BOOLEAN NOT NULL DEFAULT 0"),
        ("all_rail_stations", "BOOLEAN NOT NULL DEFAULT 0"),
        ("new_station_search", "BOOLEAN NOT NULL DEFAULT 0"),
        ("exact_tracks", "BOOLEAN NOT NULL DEFAULT 0"),
        ("late_departure_minutes", "INTEGER DEFAULT 15"),
        ("early_arrival_minutes", "INTEGER"),
    ):
        if column not in existing:
            db_session.execute(
                sqlalchemy.text(f"ALTER TABLE user ADD COLUMN {column} {definition}")
            )
            db_session.commit()


def new_station_search():
    """Whether the logged-in user searches stations with quai (in beta) rather than Photon."""
    user = (
        User.query.filter_by(username=session.get("logged_in")).first()
        if session.get("logged_in")
        else None
    )
    return bool(user and user.new_station_search)


def all_rail_stations():
    """Whether the logged-in user's rail station searches look in every rail mode."""
    user = (
        User.query.filter_by(username=session.get("logged_in")).first()
        if session.get("logged_in")
        else None
    )
    return bool(user and user.all_rail_stations)


def station_name_settings():
    """The logged-in user's (station_names, station_script), read once per request; ("int",
    False) for a visitor."""
    if "station_name_settings" not in g:
        user = (
            User.query.filter_by(username=session.get("logged_in")).first()
            if session.get("logged_in")
            else None
        )
        g.station_name_settings = (
            (user.station_names, user.station_script) if user else ("int", False)
        )
    return g.station_name_settings


def exact_waypoints_context():
    """Template variables: whether the logged-in user starts routing with every point exact,
    and whether stops put on their track are passed exactly."""
    user = User.query.filter_by(username=session.get("logged_in")).first()
    return {
        "exact_waypoints_default": bool(user and user.exact_waypoints),
        "exact_tracks": bool(user and user.exact_tracks),
    }


def map_lang_context():
    """Template variable: the language map backgrounds label places in, for the
    logged-in user's map_lang or else the session's language."""
    session_lang = (session.get("userinfo") or {}).get("lang") or "en"
    if getattr(g, "suppress_context_queries", False) or not session.get("logged_in"):
        return {"mapLang": session_lang}
    user = User.query.filter_by(username=session.get("logged_in")).first()
    return {"mapLang": (user and user.map_lang) or session_lang}
