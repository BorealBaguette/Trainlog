"""Minimal Discord bot REST helpers for automated premium tier role sync.

No gateway/event-loop process is used — Trainlog is a request/response Flask
app, and the only capability needed is granting/revoking guild roles, which
the Discord REST API supports directly via bot-token auth.
"""

import json
import logging
import os
import time

import requests

from py.utils import load_config
from src.consts import Env
from src.utils import ADMIN_SCOPES

# Role changes share the "bmc" logger (see logging.conf / src/api/bmc.py), part of
# the history at /admin/logs. Lookups and webhook posts are routine: their own
# logger, console only.
logger = logging.getLogger("bmc")
discord_logger = logging.getLogger("discord")

DISCORD_API = "https://discord.com/api/v10"

# BMC membership tier slug -> discord.<key> config entry holding that tier's role id.
TIER_ROLE_KEYS = {
    "trainlogger": "trainlogger_role_id",
    "first_class": "first_class_role_id",
    "rail_baron": "rail_baron_role_id",
}


def _role_sync_config():
    """Bot token and guild id, or (None, None) outside production: dev and local
    instances share the real Discord server, so they change its roles only when
    their config says discord.sync_roles: true."""
    config = load_config().get("discord", {})
    if os.environ.get("ENVIRONMENT") != Env.PROD.value and not config.get("sync_roles"):
        return None, None
    return config.get("bot_token"), config.get("guild_id")


def _set_role(discord_id: str, role_id: str, grant: bool) -> bool:
    bot_token, guild_id = _role_sync_config()
    if not (bot_token and guild_id):
        logger.info("Discord role sync off here; skipping %s", discord_id)
        return False

    url = f"{DISCORD_API}/guilds/{guild_id}/members/{discord_id}/roles/{role_id}"
    method = requests.put if grant else requests.delete
    try:
        response = method(
            url,
            headers={"Authorization": f"Bot {bot_token}"},
            timeout=10,
        )
        if response.status_code == 204:
            logger.info(
                "Discord role %s OK: discord_id=%s role_id=%s",
                "grant" if grant else "revoke", discord_id, role_id,
            )
            return True
        logger.warning(
            "Discord role %s failed for %s: %s %s",
            "grant" if grant else "revoke",
            discord_id,
            response.status_code,
            response.text,
        )
        return False
    except requests.RequestException as e:
        logger.warning("Discord API error while syncing role for %s: %s", discord_id, e)
        return False


def sync_discord_tier(user, tier: str | None) -> None:
    """Grant the Discord role for `tier` and revoke every other known tier role,
    so a user only ever holds one premium tier role at a time. tier=None revokes
    all of them (no active premium). No-ops if Discord isn't linked.

    Never raises — a Discord outage must not break the caller (a webhook handler
    or the manual admin toggle route).
    """
    if not user.discord_id:
        logger.info("Discord sync skipped for uid=%s: no linked discord_id", user.uid)
        return
    config = load_config().get("discord", {})
    target_key = TIER_ROLE_KEYS.get(tier)
    logger.info(
        "Discord sync: uid=%s discord_id=%s target_tier=%r (config key=%s)",
        user.uid, user.discord_id, tier, target_key,
    )
    for key in TIER_ROLE_KEYS.values():
        role_id = config.get(key)
        if not role_id:
            logger.warning("Discord sync: no role id configured for %s, skipping", key)
            continue
        _set_role(user.discord_id, role_id, grant=(key == target_key))


# Area role name -> Discord role id, per process.
_AREA_ROLES = {}


def _area_role_id(area):
    """The id of the Discord role named after `area`, created if the server has none
    yet: no permissions, no colour, mentionable."""
    name = f"{area['label']} admin"
    if name in _AREA_ROLES:
        return _AREA_ROLES[name]
    bot_token, guild_id = _role_sync_config()
    if not (bot_token and guild_id):
        return None
    url = f"{DISCORD_API}/guilds/{guild_id}/roles"
    headers = {"Authorization": f"Bot {bot_token}"}
    try:
        roles = requests.get(url, headers=headers, timeout=10)
        roles.raise_for_status()
        role = next((r for r in roles.json() if r["name"] == name), None)
        if role is None:
            role = requests.post(url, headers=headers, timeout=10, json={
                "name": name,
                "permissions": "0",
                "mentionable": True,
            })
            role.raise_for_status()
            role = role.json()
            logger.info("Discord role created: %s (%s)", name, role["id"])
    except requests.RequestException as e:
        logger.warning("Discord role lookup failed for %s: %s", name, e)
        return None
    _AREA_ROLES[name] = role["id"]
    return role["id"]


def sync_discord_areas(user, scopes, unlinking=False) -> None:
    """Make the Discord role of each admin area in `scopes` match the user's flag,
    so an area's admins can be @mentioned. Never raises, like sync_discord_tier."""
    if not user.discord_id:
        return
    for scope in scopes:
        area = ADMIN_SCOPES[scope]
        role_id = _area_role_id(area)
        if role_id and not _set_role(user.discord_id, role_id, grant=getattr(user, scope) and not unlinking):
            # The role may have been deleted in Discord: look it up again next time.
            _AREA_ROLES.pop(f"{area['label']} admin", None)


# Guild display names, cached so a tick that posts several trips does not ask
# Discord for the same member again. Keyed by discord_id -> (expires, name,
# avatar_url). Per-process, so every gunicorn worker keeps its own; the point is
# to avoid a burst of identical calls, not to be a shared cache.
_MEMBER_CACHE = {}
_MEMBER_TTL = 3600
# A failed lookup is remembered this long, so pages do not ask again on every load.
_FAILED_TTL = 300


def _lookup(url, bot_token):
    """GET a Discord API url; when rate limited, wait as long as Discord says, once."""
    headers = {"Authorization": f"Bot {bot_token}"}
    response = requests.get(url, headers=headers, timeout=10)
    if response.status_code == 429:
        try:
            wait = float(response.json().get("retry_after", 1))
        except ValueError:
            wait = 1
        time.sleep(min(wait, 5))
        response = requests.get(url, headers=headers, timeout=10)
    return response


def guild_display_name(discord_id: str):
    """(display name, avatar url) for a member of the Trainlog guild.

    What people know each other by in the server is the nickname they set
    there, which is often nothing like the account's username — so a post made
    on someone's behalf should carry the nickname, falling back to the account
    display name and then the username, the same order Discord itself shows.

    Returns (None, None) when the member cannot be looked up (bot not
    configured, member left the guild, Discord unreachable); the caller then
    posts under whatever name it already had. Never raises.
    """
    cached = _MEMBER_CACHE.get(discord_id)
    if cached and cached[0] > time.time():
        return cached[1], cached[2]

    config = load_config().get("discord", {})
    bot_token, guild_id = config.get("bot_token"), config.get("guild_id")
    if not (bot_token and guild_id):
        return None, None

    try:
        response = _lookup(f"{DISCORD_API}/guilds/{guild_id}/members/{discord_id}", bot_token)
        if response.status_code != 200:
            discord_logger.info(
                "Discord member lookup for %s: %s %s",
                discord_id, response.status_code, response.text,
            )
            _MEMBER_CACHE[discord_id] = (time.time() + _FAILED_TTL, None, None)
            return None, None
        member = response.json()
    except (requests.RequestException, ValueError) as e:
        discord_logger.warning("Discord API error while looking up member %s: %s", discord_id, e)
        _MEMBER_CACHE[discord_id] = (time.time() + _FAILED_TTL, None, None)
        return None, None

    user = member.get("user") or {}
    name = member.get("nick") or user.get("global_name") or user.get("username")

    # A per-guild avatar overrides the account one, and lives under a different
    # path. Either may be unset, in which case Discord's default is used.
    if member.get("avatar"):
        avatar = (
            f"https://cdn.discordapp.com/guilds/{guild_id}/users/{discord_id}"
            f"/avatars/{member['avatar']}.png"
        )
    elif user.get("avatar"):
        avatar = f"https://cdn.discordapp.com/avatars/{discord_id}/{user['avatar']}.png"
    else:
        avatar = None

    _MEMBER_CACHE[discord_id] = (time.time() + _MEMBER_TTL, name, avatar)
    return name, avatar


_USER_CACHE = {}


def discord_user_profile(discord_id: str):
    """(display name, avatar url) of a Discord account, wherever it is a member.

    Unlike guild_display_name this needs no shared server, so it works for posts
    on servers the bot is not in — at the cost of the account's global display
    name and avatar instead of a per-server nickname.

    Returns (None, None) when the lookup fails. Never raises.
    """
    cached = _USER_CACHE.get(discord_id)
    if cached and cached[0] > time.time():
        return cached[1], cached[2]

    bot_token = load_config().get("discord", {}).get("bot_token")
    if not bot_token:
        return None, None

    try:
        response = _lookup(f"{DISCORD_API}/users/{discord_id}", bot_token)
        if response.status_code != 200:
            discord_logger.info(
                "Discord user lookup for %s: %s %s",
                discord_id, response.status_code, response.text,
            )
            _USER_CACHE[discord_id] = (time.time() + _FAILED_TTL, None, None)
            return None, None
        user = response.json()
    except (requests.RequestException, ValueError) as e:
        discord_logger.warning("Discord API error while looking up user %s: %s", discord_id, e)
        _USER_CACHE[discord_id] = (time.time() + _FAILED_TTL, None, None)
        return None, None

    name = user.get("global_name") or user.get("username")
    avatar = (
        f"https://cdn.discordapp.com/avatars/{discord_id}/{user['avatar']}.png"
        if user.get("avatar")
        else None
    )
    _USER_CACHE[discord_id] = (time.time() + _MEMBER_TTL, name, avatar)
    return name, avatar


def post_webhook_message(
    webhook_url: str, content: str, username: str = None, file=None,
    avatar_url: str = None,
):
    """Post a plain-text message through a channel webhook.

    Webhooks are used rather than the bot token because they are bound to their
    channel and need no guild membership or channel permission — the same
    reason the BMC and feature-request notifications use them. ``username`` and
    ``avatar_url`` override the displayed author per message, so a trip can be
    posted under the name and face of whoever took it.

    Returns the message id on success, ``False`` when Discord answered with an
    error (nothing was posted, so retrying is safe), and ``None`` when we never
    got an answer — a timeout may well have posted it, and retrying on None
    risks posting twice.

    Never raises: a Discord outage must not take down whatever asked for the
    post (the trip announcer polls in a loop and tries again next tick).
    """
    if not webhook_url:
        discord_logger.warning("No trips webhook configured; skipping message")
        return False

    # flags 1<<2 is SUPPRESS_EMBEDS: the trip link would otherwise unfurl into
    # a link preview underneath, which says less than the card already attached.
    payload = {
        "content": content,
        "allowed_mentions": {"parse": []},
        "flags": 4,
    }
    if username:
        payload["username"] = username
    if avatar_url:
        payload["avatar_url"] = avatar_url

    if file:
        # An attachment has to go as multipart, with the rest of the message
        # riding along in payload_json.
        kwargs = {
            "data": {"payload_json": json.dumps(payload)},
            "files": {"files[0]": (file[0], file[1], "image/png")},
        }
    else:
        kwargs = {"json": payload}

    try:
        # wait=true makes Discord return the created message instead of 204,
        # which is the only way to learn its id.
        response = requests.post(
            webhook_url, params={"wait": "true"}, timeout=20, **kwargs
        )
        if response.status_code in (200, 201):
            return response.json().get("id")
        discord_logger.warning(
            "Discord webhook message failed: %s %s",
            response.status_code, response.text,
        )
        return False
    except requests.RequestException as e:
        discord_logger.warning("Discord API error while posting via webhook: %s", e)
    return None


def delete_webhook_message(webhook_url: str, message_id: str) -> bool:
    """Delete a message this webhook posted.

    A webhook may delete its own messages with nothing but its URL, which is
    what lets a trip announcement be taken down without a bot token or any
    channel permission. A message that is already gone counts as deleted: what
    matters is that it is not in the channel, not who removed it.

    Never raises. Returns False whenever the message may still be up, so the
    caller can keep its record of it and let the user try again.
    """
    if not webhook_url:
        discord_logger.warning(
            "No trips webhook configured; cannot delete message %s", message_id
        )
        return False

    try:
        # A webhook url aimed at a thread ends in ?thread_id=..., which has to
        # stay after the path, and is needed to delete a message inside it.
        base, _, query = webhook_url.partition("?")
        response = requests.delete(
            f"{base}/messages/{message_id}" + (f"?{query}" if query else ""),
            timeout=20,
        )
        if response.status_code in (204, 404):
            return True
        discord_logger.warning(
            "Discord webhook message delete failed: %s %s",
            response.status_code, response.text,
        )
    except requests.RequestException as e:
        discord_logger.warning("Discord API error while deleting webhook message: %s", e)
    return False
