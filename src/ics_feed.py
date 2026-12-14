"""Generate an ICS calendar feed from trip rows.

Pure logic — no Flask, no DB access. ``build_ics`` turns a list of trip rows (as
returned by ``get_ics_feed.sql``) into a ``text/calendar`` string that calendar
clients can subscribe to. The feed is a full snapshot of the trips passed in, so
a client that re-polls reconciles added/edited/deleted events automatically:
stable per-trip UIDs plus ``SEQUENCE``/``LAST-MODIFIED`` derived from the trip's
``last_modified`` let clients update an existing event in place instead of
duplicating it.
"""

from datetime import UTC, datetime, timedelta, tzinfo
from functools import lru_cache
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event, Timezone
from icalendar.parser import Parameters

from src.trip_announcer import TYPE_EMOJI
from src.utils import XINJIANG_OVERRIDE_ZONES, _timezone_finder, get_zone_timezone

# Trips logged without a real datetime get the sentinel -1/1 (which the SQL feed
# query already excludes); the emoji map covers all real types, with a fallback.
DEFAULT_EMOJI = "🚆"


class _NamedFixedOffset(tzinfo):
    """A fixed-offset tzinfo carrying a TZID, so icalendar can emit a matching
    VTIMEZONE.

    The app's Xinjiang override (get_zone_timezone in src/utils.py) treats
    Asia/Urumqi and Asia/Kashgar as fixed UTC+8 rather than the IANA +06:00, so
    the feed must do the same or the emitted instant drifts 2h from the stored
    UTC. pytz's FixedOffset can't serve icalendar (it has no TZID), so this thin
    wrapper adds the zone name while reusing the app's offset via get_zone_timezone.
    """

    def __init__(self, tzid, offset):
        self.tzid = tzid
        self._offset = offset

    def utcoffset(self, dt):
        return self._offset

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        return self.tzid

    @property
    def zone(self):
        return self.tzid


class _AppleStructuredLocation:
    """Apple's X-APPLE-STRUCTURED-LOCATION value: a raw ``geo:lat,lng`` URI.

    icalendar would RFC-5545-escape the comma in the geo URI, which Apple's
    parser rejects, so emit the value verbatim via ``to_ical()``.
    """

    def __init__(self, lat, lng, title):
        self.params = Parameters(
            {
                "VALUE": "URI",
                "X-APPLE-RADIUS": "400",
                "X-TITLE": title,
            }
        )
        self._value = f"geo:{lat:g},{lng:g}"

    def to_ical(self):
        return self._value


@lru_cache(maxsize=512)
def _timezone_for(lat, lng):
    """IANA timezone for a coordinate, memoised (most trips share a few stations).

    Capped at 512 entries so a large feed can't grow the cache without bound;
    evicted keys just re-query ``_timezone_finder`` on next use.
    """
    lat = float(lat)
    lng = float(lng)
    return _timezone_finder.timezone_at(lat=lat, lng=lng)


@lru_cache(maxsize=8)
def _tzinfo_for(zone):
    """The tzinfo the feed uses for an IANA zone name.

    Honours the app's Xinjiang override (get_zone_timezone → fixed +08:00) so the
    emitted instant matches the stored UTC; every other zone uses its real IANA
    definition via ZoneInfo.
    """
    if zone in XINJIANG_OVERRIDE_ZONES:
        return _NamedFixedOffset(zone, get_zone_timezone(zone).utcoffset(None))
    return ZoneInfo(zone)


def _trip_value(row, key):
    try:
        return row[key]
    except (KeyError, TypeError):
        try:
            return getattr(row, key)
        except AttributeError:
            return None


def _as_utc(dt):
    """Mark a stored UTC instant as timezone-aware (UTC); ``None`` stays ``None``."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=UTC)


def _start_date(trip):
    """The trip's usable start as (dtstart, dtend), all-day aware or precise.

    Date-only trips (local ``start_datetime`` at 00:00:01, the app's canonical
    marker) return ``date`` values spanning that one date. Precise trips return
    naive local ``datetime`` values (the caller attaches the per-endpoint
    timezone), falling back to the stored UTC side as a timezone-aware UTC
    datetime when a local one is missing.
    """
    utc_start = _trip_value(trip, "utc_start_datetime")
    utc_end = _trip_value(trip, "utc_end_datetime")
    local_start = _trip_value(trip, "start_datetime")
    local_end = _trip_value(trip, "end_datetime")

    # Date-only trips are stored with the local start at 00:00:01 and a NULL utc
    # column — render as an all-day event spanning that one date.
    if isinstance(local_start, datetime) and local_start.second == 1:
        d = local_start.date()
        return d, d + timedelta(days=1)

    # Precise trip (a utc instant, or a real local datetime). Prefer the local
    # endpoint, but fall back to the UTC side when a local one is missing so a
    # precise trip with UTC but a null local start is still rendered.
    if utc_start is not None or isinstance(local_start, datetime):
        start = local_start if isinstance(local_start, datetime) else _as_utc(utc_start)
        end = local_end if isinstance(local_end, datetime) else _as_utc(utc_end)
        return start, end

    return None, None


def _trip_timezones(trip):
    """(origin tz, destination tz) from the route's start/end (``route_start_lat/lng``,
    ``route_end_lat/lng``). ``(None, None)`` without path geometry.
    """
    s_lat, s_lng = (
        _trip_value(trip, "route_start_lat"),
        _trip_value(trip, "route_start_lng"),
    )
    if s_lat is None or s_lng is None:
        return None, None
    origin = _timezone_for(float(s_lat), float(s_lng))
    e_lat, e_lng = (
        _trip_value(trip, "route_end_lat"),
        _trip_value(trip, "route_end_lng"),
    )
    dest = (
        _timezone_for(float(e_lat), float(e_lng))
        if e_lat is not None and e_lng is not None
        else origin
    )
    return origin, dest


def _attach_tz(dt, zone, utc_fallback, zones):
    """Attach a timezone to a naive endpoint datetime.

    Prefers the endpoint's IANA ``zone`` (recording it in ``zones`` so a matching
    VTIMEZONE is emitted); otherwise falls back to the stored UTC instant.
    Leaves the value naive only when neither is available.
    """
    if dt.tzinfo is not None:
        # Already aware — a UTC fallback from _start_date. Leave the instant as
        # UTC rather than re-labelling it with the endpoint's local zone.
        return dt
    if zone:
        zones.add(zone)
        return dt.replace(tzinfo=_tzinfo_for(zone))
    if utc_fallback is not None:
        return utc_fallback.replace(tzinfo=UTC)
    return dt


def _sequence(trip):
    """A monotonically increasing SEQUENCE derived from last_modified."""
    last_modified = _trip_value(trip, "last_modified")
    if isinstance(last_modified, datetime):
        # DB datetimes are naive and stored as UTC; pin the tz explicitly so
        # .timestamp() isn't read as server-local time (DST would skew SEQUENCE).
        if last_modified.tzinfo is None:
            last_modified = last_modified.replace(tzinfo=UTC)
        return max(0, int(last_modified.timestamp()))
    return 0


# The description attribute kinds, in display order. The owner's token feed
# emits all of them; the public feed only the ones a plain public share link
# shows (PUBLIC_SHARE_FIELDS).
_DESCRIPTION_ORDER = (
    "notes",
    "operator",
    "seat",
    "reg",
    "material_type",
    "price",
    "ticket_names",
)
_ALL_DESCRIPTION_FIELDS = frozenset(_DESCRIPTION_ORDER)

# The translation key used to label each description attribute, so the owner's
# token feed can render its labels in the user's language. All but ics_tickets
# are existing keys already translated in every lang file.
_LABEL_KEYS = {
    "notes": "notes",
    "operator": "operator",
    "seat": "seat",
    "reg": "reg",
    "material_type": "material_type",
    "price": "price",
    "ticket_names": "ics_tickets",
}

# What a plain public share link exposes per trip beyond the summary/location
# (operator and vehicle registration). Notes, seat and the raw material type
# are not shown on a shared link, so the public feed must not carry them; price
# is added only when the owner has share_price on. Ticket names are broadcast on
# the public feed too: the ticket line is part of what a user wants their
# calendar to show, and a feed is a broadcast the owner opted into.
PUBLIC_SHARE_FIELDS = frozenset({"operator", "reg", "ticket_names"})


def _label(texts, key, fallback):
    """The translated label for a description attribute; English fallback."""
    if texts:
        value = texts.get(key)
        if value:
            return value
    return fallback


def _description(trip, fields, texts=None):
    """A free-text description, each attribute as `Label: value`, omitting
    empty fields.

    ``fields`` is the set of attribute kinds the feed's audience may see: a
    plain public share link's fields for the public feed (PUBLIC_SHARE_FIELDS,
    plus "price" when the owner shares prices), or all fields for the owner's
    own token feed. ``texts`` is the language dict whose keys label the
    attributes (None → English).
    """
    parts = []
    for name in _DESCRIPTION_ORDER:
        if name not in fields:
            continue
        fallback = (
            "Ticket" if name == "ticket_names" else name.replace("_", " ").title()
        )
        label = _label(texts, _LABEL_KEYS[name], fallback)
        if name == "ticket_names":
            tickets = _trip_value(trip, "ticket_names") or []
            tickets = [str(t) for t in tickets if t]
            if tickets:
                parts.append(f"{label}: {', '.join(tickets)}")
            continue
        value = _trip_value(trip, name)
        if value is None or value == "":
            continue
        if name == "price":
            currency = _trip_value(trip, "currency")
            value = f"{value:g}{' ' + currency if currency else ''}"
        parts.append(f"{label}: {value}")
    return "\n".join(parts)


def _summary(trip):
    """`🚆 Berlin Hbf → Paris Est`, with operator/line when present."""
    emoji = TYPE_EMOJI.get(_trip_value(trip, "trip_type") or "", DEFAULT_EMOJI)
    origin = _trip_value(trip, "origin_station") or ""
    destination = _trip_value(trip, "destination_station") or ""
    route = (
        f"{origin} → {destination}"
        if origin and destination
        else (origin or destination)
    )
    header = " ".join(
        p for p in (_trip_value(trip, "operator"), _trip_value(trip, "line_name")) if p
    )
    return f"{emoji} {route}".strip() + (f" ({header})" if header else "")


def build_ics(trips, calendar_name, base_url, fields=None, texts=None) -> str:
    """Build a full-calendar ICS string from trip rows.

    Args:
        trips: iterable of trip rows with the get_ics_feed.sql columns.
        calendar_name: title shown by calendar clients (e.g. "<username>'s Trips").
        base_url: site origin (scheme + host) used to link each event's trip page.
        fields: the description attribute kinds the feed's audience may see
            (a frozenset of names from _DESCRIPTION_ORDER). None means every
            field is shown (the owner's own token feed).
        texts: the language dict whose keys label the description attributes
            (None → English labels). Station names and summaries are never
            translated, so this only affects the description.
    """
    if fields is None:
        fields = _ALL_DESCRIPTION_FIELDS

    cal = Calendar()
    cal.add("prodid", "-//trainlog.me//Trips//EN")
    cal.add("version", "2.0")
    cal.add("name", calendar_name)
    cal.add("x-wr-calname", calendar_name)
    cal.add("x-wr-caldesc", f"{calendar_name} — automatic Trainlog calendar feed")
    cal.add("url", base_url)
    # Suggested minimum poll interval (RFC 7986 / Google's X-PUBLISHED-TTL): a
    # hint to clients not to hammer the feed; trips rarely change more often.
    cal.add("X-PUBLISHED-TTL", "PT1H")
    # METHOD intentionally unset: this is a full snapshot, not an incremental
    # publish, so clients reconcile UIDs (and deletions) on each poll.

    now = datetime.now(UTC)
    zones: set[str] = set()
    events: list[Event] = []

    for trip in trips:
        dtstart, dtend = _start_date(trip)
        if dtstart is None:
            # No usable datetime (shouldn't happen given the SQL filter); skip
            # rather than emit a meaningless event.
            continue

        if isinstance(dtstart, datetime) and isinstance(dtend, datetime):
            origin_tz, dest_tz = _trip_timezones(trip)
            # Per-endpoint local time, each with its own TZID (RFC 5545
            # §3.8.2.2): both must be local, so DTEND gets the destination
            # timezone. DTEND > DTSTART then compares absolute instants, so
            # a westward flight (local arrival before local departure) is
            # not mistaken for an inverted event. If one endpoint lacks a
            # coordinate, that side alone falls back to its stored UTC instant.
            dtstart = _attach_tz(
                dtstart, origin_tz, _trip_value(trip, "utc_start_datetime"), zones
            )
            dtend = _attach_tz(
                dtend, dest_tz, _trip_value(trip, "utc_end_datetime"), zones
            )
        elif isinstance(dtstart, datetime):
            # Precise trip with only a start time: still attach a timezone so the
            # event isn't a floating time — the origin's zone if known, else the
            # stored UTC instant.
            origin_tz, _ = _trip_timezones(trip)
            dtstart = _attach_tz(
                dtstart, origin_tz, _trip_value(trip, "utc_start_datetime"), zones
            )

        event = Event()
        event.add("uid", f"trip-{_trip_value(trip, 'trip_id')}@trainlog.me")
        event.add("summary", _summary(trip))
        if dtend is not None:
            # DTEND must be later than DTSTART (RFC 5545 §3.8.2.2). With
            # timezone-aware values this is an absolute-instant comparison, so
            # backward flights are preserved and only genuinely inverted events
            # get swapped into a valid order.
            if (
                isinstance(dtstart, datetime)
                and isinstance(dtend, datetime)
                # Both must have the same awareness: comparing an aware UTC
                # fallback against a naive local datetime would raise a
                # TypeError, so only swap when they match.
                and (dtstart.tzinfo is None) == (dtend.tzinfo is None)
                and dtend < dtstart
            ):
                dtstart, dtend = dtend, dtstart
            event.add("dtend", dtend)
        event.add("dtstart", dtstart)
        event.add("dtstamp", now)
        event.add("last-modified", _last_modified(trip, now))
        event.add("sequence", _sequence(trip))
        event.add("location", _location(trip))

        geo = _geo(trip)
        if geo is not None:
            event.add("geo", geo)
            # Apple maps the event from this proprietary property, not GEO;
            # X-TITLE must match LOCATION for the map to render.
            event["X-APPLE-STRUCTURED-LOCATION"] = _AppleStructuredLocation(
                geo[0], geo[1], _location(trip)
            )

        # Every trip links to its page: people subscribe while logged into
        # Trainlog, so the URL resolves for them regardless of visibility.
        trip_id = _trip_value(trip, "trip_id")
        if trip_id is not None:
            # urljoin avoids a double slash when base_url ends in "/".
            event.add("url", urljoin(base_url, f"public/trip/{trip_id}"))

        description = _description(trip, fields, texts)
        if description:
            event.add("description", description)

        events.append(event)

    # Every TZID used on an event must have a matching VTIMEZONE component
    # (RFC 5545 §3.2.19); icalendar derives the STANDARD/DAYLIGHT rules from
    # the zone's tzdata. Add them before the events so Google/Outlook, which
    # require a TZID's definition to precede its first use, resolve them.
    for zone in sorted(zones):
        cal.add_component(Timezone.from_tzinfo(_tzinfo_for(zone)))
    for event in events:
        cal.add_component(event)

    return cal.to_ical().decode("utf-8")


def _last_modified(trip, fallback):
    last_modified = _trip_value(trip, "last_modified")
    if isinstance(last_modified, datetime):
        if last_modified.tzinfo is None:
            last_modified = last_modified.replace(tzinfo=UTC)
        return last_modified
    return fallback


def _location(trip):
    """The departure station, so calendar clients pin the event to the origin.

    Station names are stored with a leading country-flag emoji (e.g. ``🇩🇪 Berlin
    Hbf``); strip it so LOCATION is a clean, navigable name rather than emoji text.
    """
    return _strip_leading_flag(_trip_value(trip, "origin_station") or "")


def _strip_leading_flag(name):
    """Remove a leading country-flag emoji from a name.

    Regional indicators are the letters A..Z encoded as U+1F1E6..U+1F1FF; a
    country flag is two of them. Also drop any trailing variation selector.
    """
    stripped = name.strip()
    while stripped and 0x1F1E6 <= ord(stripped[0]) <= 0x1F1FF:
        stripped = stripped[1:]
    return stripped.lstrip("\ufe0f").strip()


def _geo(trip):
    """(lat, lng) of the departure point (the route start), or None."""
    lat, lng = (
        _trip_value(trip, "route_start_lat"),
        _trip_value(trip, "route_start_lng"),
    )
    if lat is not None and lng is not None:
        return (float(lat), float(lng))
    return None
