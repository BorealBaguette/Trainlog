import logging
import json

from flask import Blueprint, abort, jsonify

from src.api.aircraft import aircraft_leaderboard
from src.pg import pg_session
from src.sql import leaderboards as lb_sql
from src.trip_types import TRIP_TYPES
from src.users import Friendship, User
from src.utils import get_user_id, getUser
from src.visited_squares import flown_percents, stored_squares

logger = logging.getLogger(__name__)


leaderboards_blueprint = Blueprint("leaderboards", __name__)


@leaderboards_blueprint.route("/leaderboard/squares/<username>")
def leaderboard_squares(username):
    """Where someone on the world squares leaderboard has been, if the viewer may see it."""
    user = User.query.filter_by(username=username, leaderboard=True).first()
    if user is None or not _squares_visible([user]):
        abort(404)
    return jsonify(stored_squares(user.uid, user.username))


def _squares_visible(users):
    """Those whose squares the viewer may see: their own, their friends', who see these trips
    anyway, and those of whoever shares them."""
    viewer = get_user_id(getUser())
    close = {viewer}
    if viewer is not None:
        for f in Friendship.query.filter(
            (Friendship.user_id == viewer) | (Friendship.friend_id == viewer),
            Friendship.accepted.isnot(None),
        ):
            close |= {f.user_id, f.friend_id}
    return [user for user in users if user.uid in close or user.shares_squares()]


def _shared_squares(users):
    sharing = _squares_visible(users)
    return {"squares_shared": [user.username for user in sharing], "flown": flown_percents(sharing)}


def leaderboard_modes(strings):
    """(code, icon, label) of the trip types to rank: not the places, which have no distance,
    nor "other", which can be anything."""
    return [(t, d["icon"], strings[t]) for t, d in TRIP_TYPES.items() if d["group"] < 3 and t != "other"]


def _getLeaderboardUsers(type, User):
    # Filter users with "leaderboard" set to True
    leaderboard_users = User.query.filter_by(leaderboard=True).all()
    user_list = [user.uid for user in leaderboard_users]
    # The frontend (generateLink) compares against usernames, so this must be a list
    # of usernames — not uids, which never matched and made every name clickable.
    non_public_users = [
        user.username for user in leaderboard_users if not user.is_public()
    ]
    
    if type == "aircraft":
        return {
            "leaderboard_data": aircraft_leaderboard(leaderboard_users),
            "non_public_users": non_public_users,
        }

    if type == "carbon":
        # Create a dictionary of leaderboard users with default values
        user_dict = {user.uid: {
            "username": user.username,
            "total_carbon": 0,
            "carbon_per_km": 0,
            "total_distance": 0,
            "trips": 0,
            "last_modified": None
        } for user in leaderboard_users}
        
        # Update the users with carbon data from the trips table
        with pg_session() as pg:
            result = pg.execute(
                lb_sql.carbon_leaderboard(),
                {"user_ids": user_list}
            ).fetchall()
            
            for row in result:
                user_id = row[0]
                total_carbon = row[1]
                total_distance = row[2]
                trips = row[3]
                last_modified = row[4].replace(day=1).date() if row[4] else None
                
                if user_id in user_dict:
                    user_dict[user_id]["total_carbon"] = float(total_carbon) if total_carbon else 0
                    user_dict[user_id]["total_distance"] = float(total_distance) if total_distance else 0
                    user_dict[user_id]["trips"] = trips
                    if last_modified is not None:
                        user_dict[user_id]["last_modified"] = last_modified
                    
                    # Calculate carbon per km (avoid division by zero)
                    if user_dict[user_id]["total_distance"] > 0:
                        user_dict[user_id]["carbon_per_km"] = (
                            user_dict[user_id]["total_carbon"] / (user_dict[user_id]["total_distance"] / 1000)
                        )
        
        # Sort by total carbon (default view)
        leaderboard_data = sorted(
            user_dict.values(), 
            key=lambda x: x["total_carbon"], 
            reverse=True
        )
        
        return {
            "leaderboard_data": leaderboard_data,
            "non_public_users": non_public_users,
        }
    
    if type in ("train_countries", "world_squares"):
        countries = {}
        with pg_session() as pg:
            for row in pg.execute(
                lb_sql.get_leaderboard_countries_query(
                    equals="=" if type == "world_squares" else "!="
                ),
                {"usernames": [user.username for user in leaderboard_users]},
            ).fetchall():
                percents = countries.setdefault(row["cc"], {})
                percents.setdefault(row["percent"], []).append(row["username"])
        return {
            "leaderboard_data": [
                {
                    "cc": cc,
                    "data": [
                        {"percent": percent, "usernames": usernames}
                        for percent, usernames in percents.items()
                    ],
                }
                for cc, percents in countries.items()
            ],
            "non_public_users": non_public_users,
            **(_shared_squares(leaderboard_users) if type == "world_squares" else {}),
        }

    if type != "country_count":
        # Create a dictionary of leaderboard users with minimal data
        user_dict = {user.uid: {
            "username": user.username,
            "trips": 0,
            "length": 0,
            "last_modified": None
        } for user in leaderboard_users}
        
        # Update the users with data from the leaderboard stats query
        with pg_session() as pg:
            result = pg.execute(lb_sql.leaderboard_stats()).fetchall()
            for row in result:
                user_id = row[0]
                trip_type = row[1]
                trips = row[2]
                length = row[3]
                last_modified = row[4].replace(day=1).date() if row[4] else None
               
                if type == "all" and user_id in user_dict and trip_type != "all":
                    user_dict[user_id].setdefault("modes", {})[trip_type] = {
                        "trips": trips,
                        "length": length,
                    }
                if user_id in user_dict and type == trip_type:
                    user_dict[user_id]["trips"] = trips
                    user_dict[user_id]["length"] = length
                    if last_modified is not None:
                        user_dict[user_id]["last_modified"] = last_modified
       
        return {
            "leaderboard_data": list(user_dict.values()),
            "non_public_users": non_public_users,
        }
   
    else:
        # Create a dictionary of leaderboard users with minimal data
        user_dict = {user.uid: {
            "username": user.username,
            "country_count": 0,
            "countries_visited": {}
        } for user in leaderboard_users}
        # Per user, per country: [km on the ground, km flown]. Flights split their
        # distance between the departure and arrival countries, so they are kept
        # apart and only used to break ties.
        country_km = {uid: {} for uid in user_dict}
        
        # Update the users with data from the trips table
        with pg_session() as pg:
            result = pg.execute(
                lb_sql.countries_leaderboard(),
                {"user_ids": user_list}
            ).fetchall()
           
            for row in result:
                user_id = row[0]
                countries = row[1]
               
                if user_id in user_dict and countries:
                    trip_countries = json.loads(countries) if isinstance(countries, str) else countries
                    slot = 1 if row[2] in ("air", "helicopter") else 0
                    
                    # Process countries data - handle both formats
                    for country_code, value in trip_countries.items():
                        if country_code == "UN":
                            continue
                        km = sum(value.values()) if isinstance(value, dict) else value
                        totals = country_km[user_id].setdefault(country_code, [0, 0])
                        totals[slot] += km or 0
        
        for user_id, user in user_dict.items():
            user["countries_visited"] = [
                country
                for country, km in sorted(
                    country_km[user_id].items(), key=lambda x: x[1], reverse=True
                )
                if sum(km) > 0
            ]
            user["country_count"] = len(user["countries_visited"])
        
        leaderboard_data = sorted(
            user_dict.values(), key=lambda x: x["country_count"], reverse=True
        )
        return {
            "leaderboard_data": leaderboard_data,
            "non_public_users": non_public_users,
        }
