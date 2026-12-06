"""The aircraft types page and its leaderboard."""

import unittest
from datetime import datetime, timedelta

from src import airframes
from src.api.aircraft import aircraft_families, by_manufacturer
from src.pg import pg_session
from tests.harness import app, login, make_trip, make_user, uid


def fly(username, code, variant=None, start=None):
    trip_id = make_trip(username, trip_type="air", start=start)
    with pg_session() as pg:
        pg.execute(
            "UPDATE trips SET material_type = :c, material_type_advanced = :v WHERE trip_id = :t",
            {"c": code, "v": variant, "t": trip_id},
        )


class AircraftTypes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = make_user(leaderboard=True)
        # Two codes of the A330-300, two 737 NG, a type without a family, an unspecific
        # code, and one drawn two ways
        for code in ("A330", "A333", "B738", "B738", "B739", "CONC", "B777"):
            fly(cls.name, code)
        fly(cls.name, "DC10")
        fly(cls.name, "DC10", "f")
        fly(cls.name, "B744", start=datetime.now().replace(hour=1) + timedelta(days=30))
        make_trip(cls.name)

    def test_families(self):
        with app.app_context():
            families = {f["name"]: f for f in aircraft_families(uid(self.name), {})}
        flown = {
            name: (f["flights"], [(m["name"], m["flights"]) for m in f["models"] if m["flights"]])
            for name, f in families.items() if f["flights"]
        }
        self.assertEqual(flown, {
            "Boeing 737 NG": (3, [("Boeing 737-800", 2), ("Boeing 737-900", 1)]),
            "Airbus A330": (2, [("Airbus A330-300", 2)]),
            "McDonnell Douglas DC-10 / MD-10": (2, [("McDonnell Douglas DC-10", 2)]),
            "Aérospatiale/BAC Concorde": (1, [("Aérospatiale/BAC Concorde", 1)]),
            # Logged as a 777 without saying which
            "Boeing 777": (1, []),
        })
        self.assertTrue(all(f["models"] for f in families.values()))
        self.assertEqual(families["Boeing 747"]["flights"], 0)

    @unittest.skipUnless(airframes.variants("DC10"), "drawings not installed")
    def test_drawing_variants(self):
        # One DC-10 flight says freighter, the other nothing: only the first is credited
        with app.app_context():
            families = {f["name"]: f for f in aircraft_families(uid(self.name), {})}
        dc10 = next(m for m in families["McDonnell Douglas DC-10 / MD-10"]["models"] if m["codes"] == ["DC10"])
        self.assertEqual([d["flights"] for d in dc10["gallery"]], [0, 1])
        self.assertEqual(dc10["drawings"], dc10["gallery"][1:])

    def test_model_order(self):
        with app.app_context():
            families = {f["name"]: [m["name"] for m in f["models"]] for f in aircraft_families(uid(self.name), {})}
        self.assertEqual(families["Boeing 747"][3:5], ["Boeing 747-400", "Boeing 747-8"])
        # E175 is a 175 of either wing, not a third one
        self.assertEqual(families["Embraer E-Jet"], [
            "Embraer E170", "Embraer E175 (Long Wing)", "Embraer E175 (Short Wing)", "Embraer E190", "Embraer E195"])
        self.assertEqual(families["Boeing 787"], ["Boeing 787-8", "Boeing 787-9", "Boeing 787-10"])

    def test_vague_type(self):
        # A 737 of some sort: shown to who flew it, counted nowhere
        name = make_user(leaderboard=True)
        with app.app_context():
            self.assertNotIn("Boeing 737", [f["name"] for f in aircraft_families(uid(name), {})])
        fly(name, "B73X")
        fly(name, "B738")
        with app.app_context():
            families = {f["name"]: f for f in aircraft_families(uid(name), {})}
        self.assertEqual([n for n, f in families.items() if not f["counted"]], ["Boeing 737"])
        self.assertEqual(families["Boeing 737"]["flights"], 1)
        client = login(name)
        self.assertEqual(client.get(f"/u/{name}/aircraft").status_code, 200)
        data = client.get("/getLeaderboardUsers/aircraft").get_json()["leaderboard_data"]
        mine = next(u for u in data if u["username"] == name)
        self.assertEqual((mine["models"], mine["families"]), (1, 1))
        self.assertEqual({k: f["name"] for k, f in mine["favourites"].items()},
                         {"models": "Boeing 737-800", "families": "Boeing 737 NG"})

    def test_manufacturers_by_use(self):
        with app.app_context():
            names = [s["name"] for s in by_manufacturer(aircraft_families(uid(self.name), {}))]
        self.assertEqual(names[0], "Boeing")
        self.assertLess(names.index("McDonnell Douglas"), names.index("Cessna"))

    def test_pages(self):
        client = login(self.name)
        page = client.get(f"/u/{self.name}/aircraft")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<div class="ac-name">737 NG', page.get_data(as_text=True))
        self.assertNotIn('<details class="ac-section" open>', page.get_data(as_text=True))
        client.set_cookie("aircraftOpenAll", "true", domain="localhost")
        page = client.get(f"/u/{self.name}/aircraft")
        self.assertIn('<details class="ac-section" open>', page.get_data(as_text=True))
        self.assertEqual(client.get("/leaderboard/aircraft").status_code, 200)
        self.assertEqual(login(make_user()).get(f"/u/{self.name}/aircraft").status_code, 401)

    def test_empty(self):
        name = make_user()
        self.assertEqual(login(name).get(f"/u/{name}/aircraft").status_code, 200)

    def test_leaderboard(self):
        data = login(self.name).get("/getLeaderboardUsers/aircraft").get_json()["leaderboard_data"]
        mine = next(u for u in data if u["username"] == self.name)
        self.assertEqual((mine["models"], mine["families"]), (5, 5))
        # Three models flown twice: the first by name
        self.assertEqual({k: (f["name"], f["flights"]) for k, f in mine["favourites"].items()},
                         {"models": ("Airbus A330-300", 2), "families": ("Boeing 737 NG", 3)})


if __name__ == "__main__":
    unittest.main()
