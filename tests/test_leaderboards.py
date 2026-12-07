"""The countries leaderboard."""

import json
import unittest
from datetime import datetime

from src.pg import pg_session
from src.users import Friendship, authDb
from tests.harness import app, login, make_trip, make_user, uid


def travel(username, trip_type, countries):
    trip_id = make_trip(username, trip_type=trip_type)
    with pg_session() as pg:
        pg.execute(
            "UPDATE trips SET countries = :c WHERE trip_id = :t", {"c": json.dumps(countries), "t": trip_id}
        )


class Countries(unittest.TestCase):
    def test_flights_only_break_ties(self):
        name = make_user(leaderboard=True)
        travel(name, "train", {"FR": {"elec": 300, "nonelec": 100}, "BE": 50})
        travel(name, "air", {"AE": 5000, "FR": 100})
        travel(name, "air", {"JP": 9000, "UN": 20})
        data = login(name).get("/getLeaderboardUsers/country_count").get_json()["leaderboard_data"]
        row = next(u for u in data if u["username"] == name)
        self.assertEqual(row["countries_visited"], ["FR", "BE", "JP", "AE"])
        self.assertEqual(row["country_count"], 4)


class Squares(unittest.TestCase):
    def test_only_those_who_share_them(self):
        shown = [make_user(leaderboard=True, share_level=2),
                 make_user(leaderboard=True, share_level=0, leaderboard_squares=True)]
        hidden = [make_user(leaderboard=True, share_level=1), make_user(leaderboard=False, share_level=2),
                  make_user(leaderboard=False, share_level=0, leaderboard_squares=True)]
        client = login(make_user())
        shared = client.get("/getLeaderboardUsers/world_squares").get_json()["squares_shared"]
        for name in shown:
            make_trip(name)
            self.assertIn(name, shared)
            self.assertTrue(client.get(f"/leaderboard/squares/{name}").get_json()["ground"])
        for name in hidden:
            self.assertNotIn(name, shared)
            self.assertEqual(client.get(f"/leaderboard/squares/{name}").status_code, 404)

    def test_own_and_friends(self):
        name, friend, pending = (make_user(leaderboard=True) for _ in range(3))
        make_trip(name)
        # Before the session is used: uid() ends with it, dropping what isn't committed
        name_id, friend_id, pending_id = uid(name), uid(friend), uid(pending)
        with app.app_context():
            authDb.session.add(Friendship(user_id=name_id, friend_id=friend_id, accepted=datetime.now()))
            authDb.session.add(Friendship(user_id=pending_id, friend_id=name_id))
            authDb.session.commit()
        for viewer, status in ((name, 200), (friend, 200), (pending, 404), (make_user(), 404)):
            client = login(viewer)
            self.assertEqual(client.get(f"/leaderboard/squares/{name}").status_code, status)
            shared = client.get("/getLeaderboardUsers/world_squares").get_json()["squares_shared"]
            self.assertEqual(name in shared, status == 200)
        self.assertEqual(app.test_client().get(f"/leaderboard/squares/{name}").status_code, 404)

    def test_only_public_trips_are_shown(self):
        name = make_user(leaderboard=True, share_level=2)
        make_trip(name, visibility="private")
        make_trip(name, visibility="friends")
        client = login(name)
        self.assertEqual(client.get(f"/leaderboard/squares/{name}").get_json(), {"ground": [], "air": []})
        make_trip(name, visibility="public")
        self.assertTrue(client.get(f"/leaderboard/squares/{name}").get_json()["ground"])

    def test_worked_out_again_when_trips_change(self):
        name = make_user(leaderboard=True, share_level=2)
        trip_id = make_trip(name)
        client = login(name)
        first = client.get(f"/leaderboard/squares/{name}").get_json()
        self.assertTrue(first["ground"])
        self.assertEqual(client.get(f"/leaderboard/squares/{name}").get_json(), first)
        with pg_session() as pg:
            pg.execute("DELETE FROM trips WHERE trip_id = :t", {"t": trip_id})
        self.assertEqual(client.get(f"/leaderboard/squares/{name}").get_json(), {"ground": [], "air": []})


if __name__ == "__main__":
    unittest.main()
