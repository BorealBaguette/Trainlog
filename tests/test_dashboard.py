"""The dashboard's year summary."""

import unittest

from src.pg import pg_session
from tests.harness import login, make_trip, make_user


def priced_trip(username, price, currency):
    trip_id = make_trip(username)
    with pg_session() as pg:
        pg.execute(
            "UPDATE trips SET price = :p, currency = :c WHERE trip_id = :t",
            {"p": price, "c": currency, "t": trip_id},
        )


class YearCurrency(unittest.TestCase):
    def year(self, query=""):
        name = make_user(user_currency="EUR")
        priced_trip(name, 100, "EUR")
        return login(name).get(f"/u/{name}/dashboard_year?year=2025{query}").get_json()

    def test_account_currency_by_default(self):
        money = self.year()["money_ytd"]
        self.assertEqual(money["currency"], "EUR")
        self.assertEqual(money["total"], 100)

    def test_asked_currency(self):
        self.assertEqual(self.year("&currency=chf")["money_ytd"]["currency"], "CHF")

    def test_unknown_currency_keeps_the_account_one(self):
        money = self.year("&currency=XYZ")["money_ytd"]
        self.assertEqual(money["currency"], "EUR")
        self.assertEqual(money["total"], 100)


if __name__ == "__main__":
    unittest.main()
