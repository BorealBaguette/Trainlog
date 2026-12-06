"""The countries leaderboard."""

import json
import unittest

from src.pg import pg_session
from tests.harness import login, make_trip, make_user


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


if __name__ == "__main__":
    unittest.main()
