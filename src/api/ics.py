"""src/api/ics.py — live ICS calendar feed (token + public) and its settings routes.

A calendar feed is a broadcast, so the *token* feed is the main feature: it
includes every timed trip of the user (public, friends and private) because
possession of the tokenised URL *is* the credential. A secondary *public* feed
shows only ``visibility = 'public'`` trips and 404s when the user has public
trips off, so an unauthenticated probe cannot learn whether an account exists.

Both feeds are generated on demand from Postgres, with the built feed cached per
(user, visibility) keyed on a cheap version token, so an unchanged re-poll returns
the cached body (or a 304) without re-running ``build_ics``. Change propagation
relies on stable per-trip UIDs plus ``Cache-Control``/``ETag`` headers.

A master ``ics_feed_enabled`` switch cuts both feeds entirely (every URL 404s);
it defaults off, so users must opt in explicitly — the private feed broadcasts
every timed trip, so it must never be enabled without an explicit opt-in.
"""

import hashlib
import secrets

from flask import Blueprint, Response, abort, redirect, request, url_for

from src.ics_feed import (
    _ALL_DESCRIPTION_FIELDS,
    PUBLIC_SHARE_FIELDS,
    build_ics,
)
from src.pg import pg_session
from src.share_view import owner_defaults
from src.sql.trips import get_ics_feed_query, get_ics_feed_version_query
from src.users import User, authDb
from src.utils import external_url, lang, login_required

ics_blueprint = Blueprint("ics", __name__, url_prefix="")

_feed_cache: dict[
    tuple[int, str | None, frozenset, str, str, str], tuple[str, str]
] = {}
# Bound the number of cached bodies: the DB version query still runs each poll, so
# the cache only avoids re-running build_ics for unchanged feeds. Cap it so a
# long-lived process doesn't accumulate a body for every (user, visibility) ever
# requested. dicts preserve insertion order, so the oldest-inserted are evicted.
_feed_cache_max = 256


def _digest_equal(a: str, b: str) -> bool:
    """Constant-time string compare; encodes to bytes so non-ASCII is safe.

    ``secrets.compare_digest`` raises ``TypeError`` for non-ASCII ``str``, which
    would turn a malformed token like ``?token=é`` into a 500. Encoding both
    sides to UTF-8 bytes just won't match, so it yields a clean 404 instead.
    """
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _ensure_ics_token(user) -> str:
    """Mint the user's ICS feed token lazily, exactly like gps_token/mcp_token."""
    if not user.ics_token:
        user.ics_token = secrets.token_urlsafe(32)
        authDb.session.commit()
    return user.ics_token


def _feed_response(ics_string):
    """A text/calendar response with cache headers that force revalidation.

    The body is served from the version-keyed cache (rebuilt only when the
    feed's trips change), and the ETag is a hash of that served body. When the
    client sends it back in If-None-Match and nothing changed, we answer 304 to
    skip the re-download.
    ``set_etag`` quotes the value, which compliant clients echo back quoted, so
    ``request.if_none_match`` can match it. Both branches carry the ETag and
    ``Cache-Control: no-cache`` so the response is always revalidatable.
    """
    etag = hashlib.sha256(ics_string.encode("utf-8")).hexdigest()
    if request.if_none_match.contains(etag):
        response = Response(status=304)
        response.set_etag(etag)
        response.headers["Cache-Control"] = "no-cache"
        return response

    response = Response(ics_string, mimetype="text/calendar")
    response.set_etag(etag)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _feed_args(user_id, visibility=None):
    """Template + SQL params for the feed's trip queries."""
    template_params = {"visibility": visibility}
    sql_params = {"user_id": user_id}
    if visibility:
        sql_params["visibility"] = visibility
    return template_params, sql_params


def _load_trips(user_id, visibility=None):
    """The feed's trips for a user, optionally filtered by visibility."""
    template_params, sql_params = _feed_args(user_id, visibility)
    with pg_session() as pg:
        return pg.execute(get_ics_feed_query(**template_params), sql_params).fetchall()


def _feed_version(user_id, visibility=None):
    """Current version token (count + max last_modified).

    Always a non-empty string (``COUNT || ':' || ...`` yields at least ``'0:'``),
    so it is never None.
    """
    template_params, sql_params = _feed_args(user_id, visibility)
    with pg_session() as pg:
        return pg.execute(
            get_ics_feed_version_query(**template_params), sql_params
        ).scalar()


def _clear_user_feed_cache(user_id):
    """Drop this user's cached feed strings, so the next poll rebuilds them.

    Note: this only clears the cache in *this* worker process; in a multi-worker
    deploy other workers keep their copy until their own entries age out. That is
    an acceptable best-effort for a debug/admin action, not a global invalidation.
    """
    for key in list(_feed_cache):
        if key[0] == user_id:
            del _feed_cache[key]


def _cached_feed(
    user_id, visibility, calendar_name, base_url, fields, lang_code="", texts=None
):
    """The feed string for a user, rebuilt only when the version token changes.

    ``fields`` is the set of description attribute kinds the feed's audience may
    see (the public link's fields for the public feed, all fields for the
    owner's token feed) and is part of the cache key, so a change to the owner's
    share settings is never served stale even though it does not bump the trips
    version token. ``calendar_name``, ``base_url`` and ``lang_code`` are also
    part of the key so a username rename, a base-url change, or a change of the
    owner's language never serves a stale body. ``texts`` (the language dict)
    labels the description attributes and is only used at build time.
    """
    key = (
        user_id,
        visibility,
        fields if fields is not None else _ALL_DESCRIPTION_FIELDS,
        calendar_name,
        base_url,
        lang_code,
    )
    version = _feed_version(user_id, visibility)
    cached = _feed_cache.get(key)
    if cached is not None and cached[0] == version:
        return cached[1]
    trips = _load_trips(user_id, visibility)
    ics_string = build_ics(trips, calendar_name, base_url, fields, texts)
    _feed_cache[key] = (version, ics_string)
    # Evict oldest-inserted entries first until back under the cap. dicts keep
    # insertion order, so the front of the dict is the oldest.
    while len(_feed_cache) > _feed_cache_max:
        _feed_cache.pop(next(iter(_feed_cache)))
    return ics_string


@ics_blueprint.route("/u/<username>/trips.ics")
def feed(username):
    """The user's calendar feed.

    A matching ``?token=`` query param authenticates the owner and serves the
    private feed (every timed trip, any visibility). Without it, an opted-in
    public feed is served — only public trips, and 404 when disabled so an
    unauthenticated probe cannot distinguish "no public feed" from "no account".
    """
    user = User.query.filter_by(username=username).first()
    if user is None or not user.ics_feed_enabled:
        abort(404)

    token = request.args.get("token")
    if token:
        # ANY non-empty token must match the owner's: a stale or malformed token
        # 404s rather than silently downgrading to the public feed, so an old
        # (rotated) feed URL never broadcasts public trips under a different URL.
        if not user.ics_token or not _digest_equal(token, user.ics_token):
            abort(404)
        # The owner's own calendar: no attribute is withheld, and the
        # description labels render in the owner's Trainlog language.
        visibility = None
        fields = None
        lang_code = user.lang or "en"
        texts = lang.get(lang_code, lang["en"])
    else:
        # is_public() (share_level >= 2) is stricter than the public trip pages'
        # is_public_trips() (share_level >= 1): a level-1 "restricted" account's
        # profile can't be listed (only individual trip URLs are public), whereas
        # a calendar feed is a broadcast listing, so it requires a fully public
        # profile. This mirrors the gate on set_public_feed / the settings toggle,
        # so a user demoted from a public profile stops broadcasting public trips.
        if not user.ics_public_feed or not user.is_public():
            abort(404)
        # The public feed emits only PUBLIC_SHARE_FIELDS — operator, reg and
        # ticket names — and adds price only when the owner's share_price
        # setting is on (owner_defaults), exactly as /getPublicTrips honours it.
        # Notes, seat and material type are never broadcast on a shared feed.
        visibility = "public"
        fields = PUBLIC_SHARE_FIELDS
        if owner_defaults([user]).get("price"):
            fields = fields | {"price"}
        # The public feed stays English: it is anonymous, so it has no one
        # language to follow.
        lang_code = ""
        texts = None

    ics_string = _cached_feed(
        user.uid,
        visibility,
        f"{user.username}'s Trips",
        external_url("landing"),
        fields,
        lang_code,
        texts,
    )
    return _feed_response(ics_string)


@ics_blueprint.route("/u/<username>/ics_token/regenerate", methods=["POST"])
@login_required
def regenerate_token(username):
    """Rotate the ICS feed token, invalidating the previous feed URL."""
    user = User.query.filter_by(username=username).first()
    user.ics_token = secrets.token_urlsafe(32)
    authDb.session.commit()
    return redirect(url_for("user_settings", username=username))


@ics_blueprint.route("/u/<username>/ics_cache_clear", methods=["POST"])
@login_required
def clear_cache(username):
    """Drop this user's cached feed, so the next poll rebuilds it fresh."""
    user = User.query.filter_by(username=username).first()
    _clear_user_feed_cache(user.uid)
    return redirect(url_for("user_settings", username=username))


@ics_blueprint.route("/u/<username>/ics_public_feed", methods=["POST"])
@login_required
def set_public_feed(username):
    """Save the public-feed opt-in on its own, independent of the main settings
    form (the checkbox lives in the Integrations tab)."""
    user = User.query.filter_by(username=username).first()
    # Only a public profile (share_level >= 2) can broadcast a public feed; ignore
    # the opt-in for private/restricted accounts so a crafted POST can't enable it.
    if user.is_public():
        user.ics_public_feed = "ics_public_feed" in request.form
        authDb.session.commit()
    return redirect(url_for("user_settings", username=username))


@ics_blueprint.route("/u/<username>/ics_enabled", methods=["POST"])
@login_required
def set_enabled(username):
    """Master switch for the whole calendar feature: turn every feed URL on/off."""
    user = User.query.filter_by(username=username).first()
    user.ics_feed_enabled = "ics_feed_enabled" in request.form
    authDb.session.commit()
    return redirect(url_for("user_settings", username=username))
