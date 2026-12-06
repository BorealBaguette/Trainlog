"""Someone's own coverage page."""

import unittest

from src.api.coverage import _places
from src.pg import pg_session
from src.users import User
from tests.harness import app, befriend, login, make_trip, make_user


def cover(username, **percents):
    with pg_session() as pg:
        for cc, percent in percents.items():
            pg.execute(
                "INSERT INTO percents (username, cc, percent) VALUES (:u, :cc, :p)",
                {"u": username, "cc": cc.replace("_", "-"), "p": percent},
            )


def places(username, own=True):
    with app.app_context():
        return {p["cc"]: p for p in _places(User.query.filter_by(username=username).first(), own)}


class Coverage(unittest.TestCase):
    def test_places(self):
        name = make_user()
        cover(name, DK=100, CH_VD=40)
        found = places(name)
        self.assertEqual(found["DK"], {"cc": "DK", "percent": 100, "rank": None, "todo": False})
        self.assertEqual(found["CH-VD"]["percent"], 40)
        # The country it is in, and its other regions
        self.assertIsNone(found["CH"]["percent"])
        self.assertIsNone(found["CH-ZH"]["percent"])
        self.assertNotIn("LI", found)

    def test_travelled_but_not_worked_out(self):
        name = make_user()
        make_trip(name, trip_type="bus")
        self.assertEqual(places(name), {})
        make_trip(name)
        self.assertTrue(places(name)["FR"]["todo"])
        self.assertEqual(places(name, own=False), {})
        cover(name, FR=0)
        self.assertFalse(places(name)["FR"]["todo"])

    def test_rank_only_on_the_leaderboard(self):
        first, second, hidden = make_user(leaderboard=True), make_user(leaderboard=True), make_user()
        # Higher than anything another test leaves there
        cover(first, EH=1000)
        cover(second, EH=999)
        cover(hidden, EH=2000)
        self.assertEqual([places(n)["EH"]["rank"] for n in (first, second, hidden)], [1, 2, None])

    def test_access(self):
        private, public, friend, stranger = make_user(), make_user(share_level=2), make_user(), make_user()
        befriend(private, friend)
        self.assertEqual(login(private).get(f"/u/{private}/coverage").status_code, 200)
        self.assertEqual(login(stranger).get(f"/u/{private}/coverage").status_code, 401)
        self.assertEqual(login(stranger).get(f"/public/{private}/coverage").status_code, 401)
        self.assertEqual(login(friend).get(f"/public/{private}/coverage").status_code, 200)
        self.assertEqual(app.test_client().get(f"/public/{public}/coverage").status_code, 200)


if __name__ == "__main__":
    unittest.main()
