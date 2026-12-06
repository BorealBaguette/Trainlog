"""A flight's schedule before it flies (OAG), and its timeline after (FR24).

Before: a flight logged in advance is prefilled from OAG's schedule, by flight number or by
route, with the airports, the scheduled (ticket) times, terminals and the planned aircraft.
OAG is asked only for flights from yesterday on, when the user clicks the search the form
offers once it says enough (a flight number, or both airports, and the day), within a per-user and a site-wide monthly
quota (config.yaml OAG.user_monthly / OAG.monthly_cap). Its answers are kept only to answer
the very same question again for a few minutes (the form asks again as it is filled in):
its terms forbid a database standing in for its data.

After: FR24's flight events say when the aircraft really left the gate, took off, landed
and reached the gate, and at which gates. They go into flight_timelines beside the trip,
whose own start and end stay the schedule. The one thing written back onto the trip is
its arrival delay, and only when it reached the gate after its scheduled arrival: an early
or on-time flight has no delay, being late is the unusual thing a delay records.
"""

import json
import logging
from datetime import UTC, datetime, timedelta

import requests

from src.pg import pg_session
from src.users import User
from src.utils import getLocalDatetime, load_config

logger = logging.getLogger(__name__)

OAG_URL = "https://api.oag.com/flight-instances/"
FR24_BASE = "https://fr24api.flightradar24.com"
TIMEOUT = 20
# A route search reads OAG's pages (10 results a page on the free tier, codeshares
# included), one lookup each: with no time, the day's first page only (the user is then
# asked for a time); with one, the flights within ROUTE_WINDOW of it, up to two pages.
ROUTE_PAGES_DAY = 1
# A flight number with n legs comes back as n(n+1)/2 records (each leg, and each run of
# legs from one stop to a later one): 4 legs fill a page, 3 pages reach 6.
NUMBER_PAGES = 3
ROUTE_PAGES_WINDOW = 2
ROUTE_WINDOW = timedelta(hours=2)
# IATA service types (SSIM Appendix C) that carry passengers: scheduled J/S/U/Q, additional
# G/B/R, charter C/O/L. Left out: cargo and mail (F, V: the trucks airlines run under flight
# numbers, "aircraft" RFS; M, A, H), positioning, test, training, technical and the like.
PASSENGER_SERVICES = set("JSUQGBRCOL")
# The same question asked again within this long is answered from the last answer.
MEMO_TTL = timedelta(minutes=15)
_memo = {}
# A live-tracked flight lands some minutes before it reaches its gate: its events are asked
# for this long after it lands.
EVENTS_DELAY = timedelta(minutes=30)


class QuotaExceeded(Exception):
    """The user's or the site's OAG lookups for the month are used up."""


# --------------------------------------------------------------------------------------
# OAG: the schedule
# --------------------------------------------------------------------------------------


def _oag_config():
    config = load_config().get("OAG") or {}
    return {
        "key": config.get("key"),
        "user_monthly": int(config.get("user_monthly", 10)),
        "premium_monthly": int(config.get("premium_monthly", 50)),
        "monthly_cap": int(config.get("monthly_cap", 900)),
    }


def oag_enabled():
    return bool(_oag_config()["key"])


def oag_usage(username):
    """(lookups charged this month, the user's monthly limit): searches that found flights."""
    config = _oag_config()
    user = User.query.filter_by(username=username).first()
    limit = config["premium_monthly"] if user and user.premium else config["user_monthly"]
    with pg_session() as pg:
        used = pg.execute(
            "SELECT lookups FROM oag_usage WHERE username = :u AND month_year = :m",
            {"u": username, "m": datetime.now(UTC).strftime("%Y-%m")},
        ).scalar()
    return used or 0, limit


def _take_call(username):
    """Count one OAG request against the site's month, or raise QuotaExceeded when the
    site's cap or the user's monthly lookups are reached. Counted before the request: a
    failed one has cost us too. The user is charged apart (_charge), for what was found."""
    config = _oag_config()
    used, limit = oag_usage(username)
    month = datetime.now(UTC).strftime("%Y-%m")
    with pg_session() as pg:
        total = pg.execute(
            "SELECT COALESCE(SUM(calls), 0) FROM oag_usage WHERE month_year = :m", {"m": month}
        ).scalar()
        if used >= limit or total >= config["monthly_cap"]:
            raise QuotaExceeded()
        pg.execute(
            """
            INSERT INTO oag_usage (username, month_year, calls) VALUES (:u, :m, 1)
            ON CONFLICT (username, month_year) DO UPDATE SET calls = oag_usage.calls + 1
            """,
            {"u": username, "m": month},
        )


def _charge(username, result):
    """One of the user's monthly lookups for a search that found flights: a typo, an empty
    day, a repeated question (answered from _memoized) cost them nothing."""
    if not result.get("flights"):
        return result
    with pg_session() as pg:
        pg.execute(
            """
            INSERT INTO oag_usage (username, month_year, lookups) VALUES (:u, :m, 1)
            ON CONFLICT (username, month_year) DO UPDATE SET lookups = oag_usage.lookups + 1
            """,
            {"u": username, "m": datetime.now(UTC).strftime("%Y-%m")},
        )
    return result


def _oag_get(username, url, params=None):
    _take_call(username)
    resp = requests.get(
        url,
        params=params,
        headers={"Subscription-Key": _oag_config()["key"], "Cache-Control": "no-cache"},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _flight_code(code, number, suffix=""):
    return f"{code}{number}{suffix or ''}"


def _end(node):
    """One end of an OAG flight in our terms. OAG may leave a side out (a date or time with
    no UTC, seen in production): that one is None, never a KeyError for the whole search."""
    def when(side):
        day = ((node or {}).get("date") or {}).get(side)
        hour = ((node or {}).get("time") or {}).get(side)
        return f"{day}T{hour}" if day and hour else None

    when_local, when_utc = when("local"), when("utc")
    airport = (node or {}).get("airport") or {}
    return {
        "iata": airport.get("iata"),
        "icao": airport.get("icao"),
        "terminal": node.get("terminal") or None,
        "local": when_local,
        "utc": when_utc,
    }


def _stops(f):
    return (f.get("segmentInfo") or {}).get("numberOfStops") or 0


def _operating_number(f):
    """The number of the flight operating an OAG record (its own, or the one its codeshare
    points at)."""
    operating = (f.get("codeshare") or {}).get("operatingFlight")
    if operating:
        return _flight_code(operating["code"], operating["serviceNumber"], operating.get("suffix"))
    return _flight_code(f["carrier"]["iata"], f["flightNumber"], f.get("serviceSuffix"))


def _operating(flights):
    """OAG's flights as the operating flights they are, each once, with its other numbers.
    A marketing (codeshare) record points at the flight operating it; one asked for by its
    codeshare number comes back as the operating flight, with that number among its others.

    A flight number that stops on the way (WN578 BDL→BWI→CMH→LAS→BLI) comes back as each
    leg and as each run of legs from one stop to a later one (BWI→BLI, with 2 stops). Only
    the legs have a status, and a leg is what is flown take-off to landing: a run is left
    out where its first leg is there (same number, leaving at the same time), kept where it
    is not (a route search BWI→BLI finds only the run)."""
    legs_at = {
        (_operating_number(f), _end(f.get("departure"))["utc"])
        for f in flights if not _stops(f)
    }
    out = {}
    for f in flights:
        if _stops(f) and (_operating_number(f), _end(f.get("departure"))["utc"]) in legs_at:
            continue
        if f.get("flightType") not in (None, "Scheduled"):
            continue
        service = (f.get("serviceType") or {}).get("iata")
        if service and service not in PASSENGER_SERVICES:
            continue
        share = f.get("codeshare") or {}
        own = _flight_code(f["carrier"]["iata"], f["flightNumber"], f.get("serviceSuffix"))
        operating = share.get("operatingFlight")
        flight = _operating_number(f)
        dep, arr = _end(f.get("departure")), _end(f.get("arrival"))
        if not dep["local"]:   # no departure time to fill a trip with
            continue
        key = (flight, dep["utc"] or dep["local"], arr["iata"] or arr["icao"])
        entry = out.setdefault(key, {
            "flight": flight,
            "operator": operating["code"] if operating else f["carrier"]["iata"],
            "operator_icao": None,
            "codeshares": [],
            "departure": dep,
            "arrival": arr,
            "aircraft": (f.get("aircraftType") or {}).get("icao"),
            "stops": _stops(f),
        })
        if not operating:   # the operating record knows its airline's ICAO code
            entry["operator_icao"] = f["carrier"].get("icao")
        status = _status(f)
        if status and (not operating or not entry.get("status")):
            entry["status"] = status
        numbers = [own] if operating else [
            _flight_code(m["code"], m["serviceNumber"], m.get("suffix"))
            for m in share.get("marketingFlights") or []
        ]
        for number in numbers:
            if number != flight and number not in entry["codeshares"]:
                entry["codeshares"].append(number)
    return sorted(out.values(), key=lambda e: e["departure"]["utc"] or e["departure"]["local"])


def _check_date(date):
    """The day asked for. OAG keeps flights that have flown too (a year back at least), with
    what really happened (Content=Status, asked for days up to today)."""
    return datetime.strptime(date, "%Y-%m-%d").date()


def _status_params(day):
    return {"Content": "Status"} if day <= datetime.now(UTC).date() + timedelta(days=1) else {}


def _status_time(node, key):
    """('YYYY-MM-DDTHH:MM' UTC, same local) of an OAG status time, or (None, None)."""
    t = (node or {}).get(key) or {}
    utc, local = t.get("utc"), t.get("local")
    if not utc:
        return None, None
    utc = datetime.fromisoformat(utc).astimezone(UTC).strftime("%Y-%m-%dT%H:%M")
    return utc, (local or "")[:16] or None


def _status(f):
    """What OAG says really happened to a flight (its last status), or None: the actual
    gate and runway times (UTC, and local), the gates, the aircraft and registration."""
    details = f.get("statusDetails") or []
    if not details:
        return None
    st = details[-1]
    dep, arr = st.get("departure") or {}, st.get("arrival") or {}
    out, out_local = _status_time(dep.get("actualTime"), "outGate")
    off, off_local = _status_time(dep.get("actualTime"), "offGround")
    on, on_local = _status_time(arr.get("actualTime"), "onGround")
    in_, in_local = _status_time(arr.get("actualTime"), "inGate")
    if not (out or off or on or in_):
        return None
    equipment = st.get("equipment") or {}
    return {
        "state": st.get("state"),
        "out": out, "off": off, "on": on, "in": in_, "out_local": out_local, "in_local": in_local,
        "off_local": off_local, "on_local": on_local,
        "dep_gate": dep.get("gate") or None, "arr_gate": arr.get("gate") or None,
        "landed_icao": (arr.get("airport") or {}).get("icao"),
        "aircraft": (equipment.get("actualAircraftType") or {}).get("icao"),
        "reg": equipment.get("aircraftRegistrationNumber") or None,
    }


def _memoized(key, ask):
    """`ask()`'s answer, or the one it gave for `key` within MEMO_TTL. Keys carry the
    username: an answer is never shown to another user (OAG's terms forbid caching for
    third parties), only spares one user paying twice for the same question."""
    now = datetime.now(UTC)
    for old in [k for k, (until, _) in _memo.items() if until < now]:
        _memo.pop(old, None)
    if key in _memo:
        return _memo[key][1]
    result = ask()
    _memo[key] = (now + MEMO_TTL, result)
    return result


def _oag_pages(username, params, max_pages):
    """OAG's records for a question, up to `max_pages` pages, and whether there were more."""
    flights, url, pages = [], OAG_URL, 0
    while url and pages < max_pages:
        data = _oag_get(username, url, params)
        flights += data.get("data") or []
        url = (data.get("paging") or {}).get("next") or None
        params = None   # the next page's URL carries them
        pages += 1
    return flights, bool(url)


def lookup_flight(username, number, date):
    """The flights a flight number (operating or codeshare, IATA) has on a day."""
    number = number.replace(" ", "").upper()
    carrier, digits = number[:2], number[2:].lstrip("0")
    if not digits.isdigit():
        raise ValueError("number")

    day = _check_date(date)

    def ask():
        flights, more = _oag_pages(username, {
            "version": "v2", "CodeType": "IATA", "CarrierCode": carrier,
            "FlightNumber": digits, "DepartureDateTime": date, **_status_params(day),
        }, NUMBER_PAGES)
        return {"flights": _operating(flights), "more": more}

    return _memoized((username, "number", carrier, digits, date), lambda: _charge(username, ask()))


def lookup_route(username, dep, arr, date, time=None):
    """The flights from one airport (IATA) to another on a day, around `time` (HH:MM,
    local at the departure airport; only its hour counts) when given. `more` says there
    were more than the pages read: the user should give a time, or a closer one."""
    day = _check_date(date)
    dep, arr = dep.upper(), arr.upper()
    when, max_pages = date, ROUTE_PAGES_DAY
    if time:
        at = datetime.combine(day, datetime.strptime(time, "%H:%M").time().replace(minute=0))
        when = f"{(at - ROUTE_WINDOW):%Y-%m-%dT%H:%M}/{(at + ROUTE_WINDOW):%Y-%m-%dT%H:%M}"
        max_pages = ROUTE_PAGES_WINDOW

    def ask():
        flights, more = _oag_pages(username, {
            "version": "v2", "CodeType": "IATA", "DepartureAirport": dep,
            "ArrivalAirport": arr, "DepartureDateTime": when, **_status_params(day),
        }, max_pages)
        return {"flights": _operating(flights), "more": more}

    return _memoized((username, "route", dep, arr, when), lambda: _charge(username, ask()))


# --------------------------------------------------------------------------------------
# FR24: flights that have flown (or are flying), in the same shape as OAG's
# --------------------------------------------------------------------------------------

# How far back FR24's flight summaries reach on the site's plan.
FR24_DAYS_BACK = 30
# A route search reads at most this many flights (FR24 charges credits per flight).
FR24_ROUTE_LIMIT = 50


def _fr24_utc(value):
    """FR24's '...Z' time as naive UTC, or None."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)


def _airports(icaos):
    """{ICAO: (IATA, lat, lng)} of the airports known."""
    icaos = sorted({i for i in icaos if i})
    if not icaos:
        return {}
    with pg_session() as pg:
        rows = pg.execute(
            "SELECT ident, iata, latitude, longitude FROM airports WHERE ident = ANY(:ids)",
            {"ids": icaos},
        ).fetchall()
    return {r[0]: (r[1] or None, r[2], r[3]) for r in rows}


def _airport_by_iata(iata):
    with pg_session() as pg:
        row = pg.execute(
            "SELECT latitude, longitude FROM airports WHERE iata = :iata ORDER BY ident LIMIT 1",
            {"iata": iata},
        ).fetchone()
    return (row[0], row[1]) if row else None


def fr24_search(number=None, reg=None, dep=None, arr=None, date=None, time=None):
    """The flights FR24 saw on a day (local at their departure airport), by flight number,
    registration or route (IATA), in lookup_flight's shape plus reg, fr24_id, in_flight and
    duration; times are FR24's take-off and landing, not a schedule. A route search covers
    the departure airport's day, or two hours either side of `time`'s hour."""
    day = datetime.strptime(date, "%Y-%m-%d").date()
    today = datetime.now(UTC).date()
    if not today - timedelta(days=FR24_DAYS_BACK + 1) <= day <= today + timedelta(days=1):
        raise ValueError("range")
    noon = datetime.combine(day, datetime.min.time()).replace(hour=12)
    start, end = noon - timedelta(days=1), noon + timedelta(days=1, hours=2)
    params = {}
    if number:
        params["flights"] = number.replace(" ", "").upper()
    elif reg:
        params["registrations"] = reg.replace(" ", "").upper()
    elif dep and arr:
        dep, arr = dep.upper(), arr.upper()
        point = _airport_by_iata(dep)
        if not point:
            raise ValueError("query")
        offset = getLocalDatetime(point[0], point[1], noon.replace(tzinfo=UTC)) - noon
        if time:
            at = datetime.combine(day, datetime.strptime(time, "%H:%M").time().replace(minute=0))
            start, end = at - ROUTE_WINDOW - offset, at + ROUTE_WINDOW - offset
        else:
            start = datetime.combine(day, datetime.min.time()) - offset
            end = start + timedelta(days=1)
        params["routes"] = f"{dep}-{arr}"
        params["limit"] = FR24_ROUTE_LIMIT
    else:
        raise ValueError("query")
    params["flight_datetime_from"] = f"{start:%Y-%m-%dT%H:%M:%S}"
    params["flight_datetime_to"] = f"{end:%Y-%m-%dT%H:%M:%S}"
    resp = requests.get(
        f"{FR24_BASE}/api/flight-summary/light",
        headers={"Accept": "application/json", "Accept-Version": "v1",
                 "Authorization": f"Bearer {load_config()['FR24']['token_auth']}"},
        params=params,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    found = resp.json().get("data") or []

    legs = []
    for f in found:
        dest = f.get("dest_icao_actual") or f.get("destination_icao_actual") or f.get("dest_icao")
        ended = f.get("flight_ended")
        off = _fr24_utc(f.get("datetime_takeoff") or f.get("first_seen"))
        # Still flying: no arrival yet (last_seen is just where it is now)
        on = _fr24_utc(f.get("datetime_landed") or (f.get("last_seen") if ended is not False else None))
        if f.get("orig_icao") and off:
            legs.append((f, dest, off, on))
    places = _airports([f.get("orig_icao") for f, *_ in legs] + [d for _, d, *_ in legs])

    def end(icao, utc):
        iata, lat, lng = places.get(icao, (None, None, None))
        local = getLocalDatetime(lat, lng, utc.replace(tzinfo=UTC)) if utc and lat is not None else None
        return {"iata": iata, "icao": icao, "terminal": None,
                "local": local and f"{local:%Y-%m-%dT%H:%M}", "utc": utc and f"{utc:%Y-%m-%dT%H:%M}"}

    flights = []
    for f, dest, off, on in legs:
        departure = end(f["orig_icao"], off)
        if not departure["local"] or departure["local"][:10] != date:
            continue
        flights.append({
            "flight": f.get("flight") or f.get("callsign"),
            "operator": None,
            "operator_icao": f.get("operating_as") or f.get("painted_as"),
            "codeshares": [],
            "departure": departure,
            "arrival": end(dest, on),
            "aircraft": f.get("type"),
            "reg": f.get("reg"),
            "fr24_id": f.get("fr24_id"),
            "in_flight": ended is False,
            "duration": int((on - off).total_seconds()) if on else None,
        })
    flights.sort(key=lambda e: e["departure"]["utc"])
    return {"flights": flights, "more": len(found) >= params.get("limit", 10**9)}


# --------------------------------------------------------------------------------------
# The timeline
# --------------------------------------------------------------------------------------


def _naive_utc(iso):
    if not iso:
        return None
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)


def save_schedule(pg, trip_id, schedule):
    """Record that a new trip's times came from OAG's schedule (`schedule` as the client
    got it from lookup_*, the user having confirmed it), or from an FR24 import."""
    pg.execute(
        """
        INSERT INTO flight_timelines (trip_id, schedule_source, flight, codeshares,
                                      dep_terminal, arr_terminal)
        VALUES (:trip_id, :source, :flight, CAST(:codeshares AS jsonb), :dep_terminal, :arr_terminal)
        ON CONFLICT (trip_id) DO UPDATE
        SET schedule_source = EXCLUDED.schedule_source, flight = EXCLUDED.flight,
            codeshares = EXCLUDED.codeshares, dep_terminal = EXCLUDED.dep_terminal,
            arr_terminal = EXCLUDED.arr_terminal, updated = now()
        """,
        {
            "trip_id": trip_id,
            "source": schedule.get("source", "oag"),
            "flight": (schedule.get("flight") or None) and str(schedule["flight"])[:12],
            "codeshares": json.dumps([str(c)[:12] for c in schedule.get("codeshares") or []][:30]),
            "dep_terminal": (schedule.get("dep_terminal") or None) and str(schedule["dep_terminal"])[:10],
            "arr_terminal": (schedule.get("arr_terminal") or None) and str(schedule["arr_terminal"])[:10],
        },
    )


def fetch_fr24_events(fr24_id):
    """FR24's events for a flight: {actual_out, actual_off, actual_on, actual_in (naive
    UTC), dep_gate, arr_gate, landed_icao}, each None where FR24 has none (gate events exist
    at many airports, not all). None when FR24 could not be asked."""
    config = load_config()
    try:
        resp = requests.get(
            f"{FR24_BASE}/api/historic/flight-events/full",
            headers={
                "Accept": "application/json",
                "Accept-Version": "v1",
                "Authorization": f"Bearer {config['FR24']['token_auth']}",
            },
            params={"flight_ids": fr24_id, "event_types": "gate_departure,takeoff,landed,gate_arrival"},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("FR24 events failed for %s: %s", fr24_id, exc)
        return None
    flight = next((f for f in resp.json().get("data") or [] if f.get("fr24_id") == fr24_id), None)
    events = {e.get("type"): e for e in (flight or {}).get("events") or []}

    def at(kind):
        return _naive_utc((events.get(kind) or {}).get("timestamp"))

    def detail(kind, field):
        return ((events.get(kind) or {}).get("details") or {}).get(field) or None

    return {
        "actual_out": at("gate_departure"),
        "actual_off": at("takeoff"),
        "actual_on": at("landed"),
        "actual_in": at("gate_arrival"),
        "dep_gate": detail("gate_departure", "gate_ident"),
        "arr_gate": detail("gate_arrival", "gate_ident"),
        "landed_icao": detail("landed", "landed_icao"),
        "dest_icao": (flight or {}).get("dest_icao"),
    }


def store_events(pg, trip_id, fr24_id, events):
    """Write FR24's events into the trip's timeline and, when it reached its gate after its
    scheduled arrival, its arrival delay (unless one is set already)."""
    diverted = (
        events["landed_icao"]
        if events.get("landed_icao") and events.get("dest_icao") and events["landed_icao"] != events["dest_icao"]
        else None
    )
    pg.execute(
        """
        INSERT INTO flight_timelines (trip_id, fr24_id, actual_out, actual_off, actual_on,
                                      actual_in, dep_gate, arr_gate, diverted_to)
        VALUES (:trip_id, :fr24_id, :actual_out, :actual_off, :actual_on, :actual_in,
                :dep_gate, :arr_gate, :diverted)
        ON CONFLICT (trip_id) DO UPDATE
        SET fr24_id = COALESCE(EXCLUDED.fr24_id, flight_timelines.fr24_id),
            actual_out = COALESCE(EXCLUDED.actual_out, flight_timelines.actual_out),
            actual_off = COALESCE(EXCLUDED.actual_off, flight_timelines.actual_off),
            actual_on = COALESCE(EXCLUDED.actual_on, flight_timelines.actual_on),
            actual_in = COALESCE(EXCLUDED.actual_in, flight_timelines.actual_in),
            dep_gate = COALESCE(EXCLUDED.dep_gate, flight_timelines.dep_gate),
            arr_gate = COALESCE(EXCLUDED.arr_gate, flight_timelines.arr_gate),
            diverted_to = COALESCE(EXCLUDED.diverted_to, flight_timelines.diverted_to),
            events_due = NULL, updated = now()
        """,
        {"trip_id": trip_id, "fr24_id": fr24_id, "diverted": diverted,
         **{k: events.get(k) for k in ("actual_out", "actual_off", "actual_on", "actual_in", "dep_gate", "arr_gate")}},
    )
    fill_delays(pg, trip_id)


def fill_delays(pg, trip_id):
    """The trip's delays from its timeline, against its schedule: the departure's from
    leaving the gate before it, or more than its owner's late_departure_minutes after it
    (if set: pushing back a few minutes late is a normal operation), the arrival's from reaching the gate (or
    landing, when the gate time isn't known) after it, or more than the owner's
    early_arrival_minutes before it (if set). Never over a delay the trip has already (the user's own),
    nor on a date-only trip (it has no time), nor against times an FR24 import filled in
    (they are what happened, not a schedule)."""
    guard = """
          f.schedule_source IN ('oag', 'user')
          AND EXTRACT(SECOND FROM t.start_datetime) <> 1
          -- A time at FR24's runway time was put there by an earlier import (they used to
          -- fill the trip's times from the runway): no schedule, nothing to be late against.
          -- Times from OAG are the schedule, whatever the runway says.
          AND (f.schedule_source = 'oag' OR {runway} IS NULL
               OR abs(EXTRACT(EPOCH FROM ({scheduled} - {runway}))) > 120)
    """
    owner = pg.execute("SELECT user_id FROM trips WHERE trip_id = :t", {"t": trip_id}).scalar()
    user = User.query.filter_by(uid=owner).first() if owner else None
    late_departure = user.late_departure_minutes if user else 15
    early_arrival = user.early_arrival_minutes if user else None
    pg.execute(
        """
        UPDATE trips t
        SET departure_delay = CAST(EXTRACT(EPOCH FROM (f.actual_out - t.utc_start_datetime)) AS integer)
        FROM flight_timelines f
        WHERE t.trip_id = :trip_id AND f.trip_id = t.trip_id
          AND t.departure_delay IS NULL AND t.utc_start_datetime IS NOT NULL
          AND (f.actual_out < t.utc_start_datetime
        """ + ("" if late_departure is None else
               "OR f.actual_out > t.utc_start_datetime + :late_departure") + """
          ) AND
        """ + guard.format(runway="f.actual_off", scheduled="t.utc_start_datetime"),
        {"trip_id": trip_id, "late_departure": timedelta(minutes=late_departure or 0)},
    )
    pg.execute(
        """
        UPDATE trips t
        SET arrival_delay = CAST(EXTRACT(EPOCH FROM (COALESCE(f.actual_in, f.actual_on) - t.utc_end_datetime)) AS integer)
        FROM flight_timelines f
        WHERE t.trip_id = :trip_id AND f.trip_id = t.trip_id
          AND t.arrival_delay IS NULL AND t.utc_end_datetime IS NOT NULL
          AND (COALESCE(f.actual_in, f.actual_on) > t.utc_end_datetime
        """ + ("" if early_arrival is None else
               "OR COALESCE(f.actual_in, f.actual_on) < t.utc_end_datetime - :early_arrival") + """
          ) AND
        """ + guard.format(runway="f.actual_on", scheduled="t.utc_end_datetime"),
        {"trip_id": trip_id, "early_arrival": timedelta(minutes=early_arrival or 0)},
    )


def store_oag_actual(pg, trip_id, actual, dest_icao=None):
    """A flown flight prefilled from OAG with its status: what really happened, as FR24's
    events would say it (they fill in what OAG lacks if FR24 is asked after). `actual` came
    from the client: only well-formed times are kept."""
    def when(key):
        value = (actual or {}).get(key)
        try:
            return datetime.strptime(str(value)[:16], "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:00")
        except ValueError:
            return None

    def text(key, size):
        value = (actual or {}).get(key)
        return str(value)[:size] if value else None

    events = {
        "actual_out": when("out"), "actual_off": when("off"), "actual_on": when("on"),
        "actual_in": when("in"), "dep_gate": text("dep_gate", 10), "arr_gate": text("arr_gate", 10),
        "landed_icao": text("landed_icao", 8), "dest_icao": dest_icao or text("dest_icao", 8),
    }
    if any(events[k] for k in ("actual_out", "actual_off", "actual_on", "actual_in")):
        store_events(pg, trip_id, None, events)


def record_fr24_import(trip_id, fr24_id, times_from_fr24=False):
    """After a trip is saved from an FR24 import: its timeline, from FR24's events."""
    if not fr24_id:
        return
    events = fetch_fr24_events(fr24_id)
    with pg_session() as pg:
        if times_from_fr24:
            save_schedule(pg, trip_id, {"source": "fr24"})
        if events:
            store_events(pg, trip_id, fr24_id, events)


def schedule_events(pg, trip_id, fr24_id):
    """A live-tracked flight just landed: ask for its events once it has reached its gate."""
    pg.execute(
        """
        INSERT INTO flight_timelines (trip_id, fr24_id, events_due)
        VALUES (:trip_id, :fr24_id, now() + :delay)
        ON CONFLICT (trip_id) DO UPDATE
        SET fr24_id = EXCLUDED.fr24_id, events_due = EXCLUDED.events_due, updated = now()
        """,
        {"trip_id": trip_id, "fr24_id": fr24_id, "delay": EVENTS_DELAY},
    )


def fetch_due_events(trip_ids):
    """Fetch the events of those of `trip_ids` whose time has come (schedule_events). The
    claim clears events_due first, so one viewer asks FR24 once, however many look."""
    if not trip_ids:
        return
    with pg_session() as pg:
        due = pg.execute(
            """
            UPDATE flight_timelines SET events_due = NULL
            WHERE trip_id = ANY(CAST(:ids AS integer[])) AND events_due <= now()
            RETURNING trip_id, fr24_id
            """,
            {"ids": [int(t) for t in trip_ids]},
        ).fetchall()
    for row in due:
        events = fetch_fr24_events(row["fr24_id"])
        if events:
            with pg_session() as pg:
                store_events(pg, row["trip_id"], row["fr24_id"], events)


def timelines(pg, trip_ids):
    """{trip_id: timeline} for the pages that show it (trip page, trips list, edit page):
    its terminals, gates and diversion, and its times as local wall-clock times at their
    airport ('YYYY-MM-DDTHH:MM': out and off at the departure's, on and in at the
    arrival's, by the trip's own UTC offsets at each end), each None when unknown."""
    rows = pg.execute(
        """
        SELECT f.trip_id, f.dep_terminal, f.arr_terminal, f.dep_gate, f.arr_gate, f.diverted_to,
               f.actual_out + (t.start_datetime - t.utc_start_datetime) AS out_local,
               f.actual_off + (t.start_datetime - t.utc_start_datetime) AS off_local,
               f.actual_on + (t.end_datetime - t.utc_end_datetime) AS on_local,
               f.actual_in + (t.end_datetime - t.utc_end_datetime) AS in_local,
               EXTRACT(EPOCH FROM f.actual_on - f.actual_off)::int AS airborne
        FROM flight_timelines f JOIN trips t ON t.trip_id = f.trip_id
        WHERE f.trip_id = ANY(CAST(:ids AS integer[]))
        """,
        {"ids": [int(t) for t in trip_ids]},
    ).fetchall()
    out = {}
    for r in rows:
        d = dict(r._mapping)
        for k in ("out", "off", "on", "in"):
            v = d.pop(k + "_local")
            d[k] = v.strftime("%Y-%m-%dT%H:%M") if v else None
        if not d["airborne"] or d["airborne"] <= 0:
            d["airborne"] = None    # seconds from take-off to landing
        if any(d[k] for k in ("out", "off", "on", "in", "dep_terminal", "arr_terminal",
                              "dep_gate", "arr_gate", "diverted_to")):
            out[d.pop("trip_id")] = d
    return out


_CSV_TEXT = {"flight": 12, "dep_terminal": 10, "arr_terminal": 10, "dep_gate": 10,
             "arr_gate": 10, "fr24_id": 20, "diverted_to": 4}
_CSV_TIMES = ("actual_out", "actual_off", "actual_on", "actual_in")


def export_timelines(pg, trip_ids):
    """{trip_id: JSON text} of the trips' timelines, for the trips CSV (times naive UTC)."""
    rows = pg.execute(
        f"""
        SELECT trip_id, schedule_source, codeshares, {', '.join(_CSV_TEXT)}, {', '.join(_CSV_TIMES)}
        FROM flight_timelines WHERE trip_id = ANY(CAST(:ids AS integer[]))
        """,
        {"ids": [int(t) for t in trip_ids]},
    ).fetchall()
    out = {}
    for r in rows:
        d = dict(r._mapping)
        trip_id = d.pop("trip_id")
        for k in _CSV_TIMES:
            d[k] = d[k] and d[k].isoformat(timespec="seconds")
        out[trip_id] = json.dumps({k: v for k, v in d.items() if v not in (None, [])})
    return out


def parse_csv_timeline(text):
    """A timeline from the trips CSV (export_timelines), checked, ready for
    save_csv_timeline. Raises ValueError when it is not one."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("flight_timeline is not an object")
    values = {k: (data.get(k) or None) and str(data[k])[:size] for k, size in _CSV_TEXT.items()}
    for k in _CSV_TIMES:
        values[k] = data.get(k) and datetime.fromisoformat(data[k])
    source = data.get("schedule_source")
    values["schedule_source"] = source if source in ("oag", "user", "fr24") else "user"
    values["codeshares"] = json.dumps([str(c)[:12] for c in data.get("codeshares") or []][:30])
    return values


def save_csv_timeline(pg, trip_id, values):
    pg.execute(
        f"""
        INSERT INTO flight_timelines (trip_id, schedule_source, codeshares, {', '.join(_CSV_TEXT)},
                                      {', '.join(_CSV_TIMES)})
        VALUES (:trip_id, :schedule_source, CAST(:codeshares AS jsonb),
                {', '.join(':' + k for k in (*_CSV_TEXT, *_CSV_TIMES))})
        """,
        {"trip_id": trip_id, **values},
    )


def _local_to_utc(pg, trip_id, times):
    """The user's local times ('HH:MM', at the departure airport for out/off, the arrival
    airport for on/in) as naive UTC datetimes, on the day nearest the trip's own departure
    or arrival (a gate time is never twelve hours from it), by the trip's own offsets."""
    trip = pg.execute(
        "SELECT start_datetime, utc_start_datetime, end_datetime, utc_end_datetime "
        "FROM trips WHERE trip_id = :t", {"t": trip_id},
    ).fetchone()
    if not trip or not trip[1] or not trip[3]:
        return None
    ends = {"out": (trip[0], trip[1]), "off": (trip[0], trip[1]),
            "on": (trip[2], trip[3]), "in": (trip[2], trip[3])}
    result = {}
    for key, (local, utc) in ends.items():
        value = (times.get(key) or "").strip()
        if not value:
            result[key] = None
            continue
        at = datetime.strptime(value[:5], "%H:%M").time()
        candidate = datetime.combine(local.date(), at)
        if candidate - local > timedelta(hours=12):
            candidate -= timedelta(days=1)
        elif local - candidate > timedelta(hours=12):
            candidate += timedelta(days=1)
        result[key] = candidate - (local - utc)
    return result


def save_user_timeline(pg, trip_id, data):
    """The timeline as the user edited it on the trip's edit page: terminals, gates, and the
    gate and runway times (local 'HH:MM', see _local_to_utc). What they emptied is cleared.
    Then the delays it shows, where the trip has none (fill_delays): saved after the
    trip's own, so a delay the user typed there stays theirs."""
    times = _local_to_utc(pg, trip_id, data)
    if times is None:
        return

    def text(key, size):
        value = (data.get(key) or "").strip()
        return value[:size] or None

    values = {"trip_id": trip_id, "dep_terminal": text("dep_terminal", 10),
              "arr_terminal": text("arr_terminal", 10), "dep_gate": text("dep_gate", 10),
              "arr_gate": text("arr_gate", 10), **times}
    if not any(v for k, v in values.items() if k != "trip_id"):
        # Nothing given: clear what there was, but never start an empty timeline
        pg.execute(
            "UPDATE flight_timelines SET dep_terminal = NULL, arr_terminal = NULL, dep_gate = NULL, "
            "arr_gate = NULL, actual_out = NULL, actual_off = NULL, actual_on = NULL, "
            "actual_in = NULL, updated = now() WHERE trip_id = :trip_id", values,
        )
        return
    pg.execute(
        """
        INSERT INTO flight_timelines (trip_id, dep_terminal, arr_terminal, dep_gate, arr_gate,
                                      actual_out, actual_off, actual_on, actual_in)
        VALUES (:trip_id, :dep_terminal, :arr_terminal, :dep_gate, :arr_gate,
                :out, :off, :on, :in)
        ON CONFLICT (trip_id) DO UPDATE
        SET dep_terminal = EXCLUDED.dep_terminal, arr_terminal = EXCLUDED.arr_terminal,
            dep_gate = EXCLUDED.dep_gate, arr_gate = EXCLUDED.arr_gate,
            actual_out = EXCLUDED.actual_out, actual_off = EXCLUDED.actual_off,
            actual_on = EXCLUDED.actual_on, actual_in = EXCLUDED.actual_in, updated = now()
        """,
        values,
    )
    # The trip's times were just set from OAG's schedule there ("find actual times")
    if data.get("schedule_source") == "oag":
        pg.execute("UPDATE flight_timelines SET schedule_source = 'oag' WHERE trip_id = :t", {"t": trip_id})
    fill_delays(pg, trip_id)
