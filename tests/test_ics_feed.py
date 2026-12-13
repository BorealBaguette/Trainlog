"""The ICS calendar feed: private token feed, public feed, 404s and ETag
revalidation, plus pure build_ics logic.

Two surfaces:
* Route tests hit the live feed over https via the harness client, asserting the
  visibility gating, the opt-in switches, token handling and cache headers.
* Pure tests call ``src.ics_feed.build_ics`` directly with plain dict rows, so
  they don't touch Postgres.
"""

import unittest
from datetime import datetime
from unittest.mock import patch

from src.ics_feed import PUBLIC_SHARE_FIELDS, build_ics
from tests.harness import app, make_trip, make_user

TOKEN = "test-ics-token-123"


def opted_in_user(name=None, public_feed=False, share_level=0, token=TOKEN):
    """A user with the calendar feature enabled (master switch + token)."""
    return make_user(
        name=name,
        share_level=share_level,
        ics_feed_enabled=True,
        ics_token=token,
        ics_public_feed=public_feed,
    )


class TokenFeed(unittest.TestCase):
    def setUp(self):
        self.user = opted_in_user()
        self.token_feed = f"/u/{self.user}/trips.ics?token={TOKEN}"

    def test_token_feed_serves_all_visibilities(self):
        public = make_trip(self.user, visibility="public")
        friends = make_trip(self.user, visibility="friends")
        private = make_trip(self.user, visibility="private")
        response = app.test_client().get(self.token_feed)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/calendar")
        for trip in (public, friends, private):
            with self.subTest(trip=trip):
                self.assertIn(
                    f"trip-{trip}@trainlog.me", response.get_data(as_text=True)
                )

    def test_token_feed_has_etag_and_no_cache(self):
        response = app.test_client().get(self.token_feed)
        self.assertEqual(response.status_code, 200)
        self.assertIn("ETag", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_token_feed_304_on_etag(self):
        client = app.test_client()
        first = client.get(self.token_feed)
        etag = first.headers["ETag"]
        second = client.get(self.token_feed, headers={"If-None-Match": etag})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.get_data(), b"")

    def test_wrong_token_404(self):
        self.assertEqual(
            app.test_client().get(f"/u/{self.user}/trips.ics?token=wrong").status_code,
            404,
        )

    def test_non_ascii_token_404(self):
        self.assertEqual(
            app.test_client().get(f"/u/{self.user}/trips.ics?token=é").status_code, 404
        )

    def test_feed_disabled_404_even_with_valid_token(self):
        user = make_user(ics_feed_enabled=False, ics_token=TOKEN)
        self.assertEqual(
            app.test_client().get(f"/u/{user}/trips.ics?token={TOKEN}").status_code,
            404,
        )

    def test_unknown_user_404(self):
        self.assertEqual(
            app.test_client().get("/u/nobody-at-all/trips.ics?token=x").status_code,
            404,
        )

    def test_no_token_is_not_private_feed(self):
        # Without the token the route falls through to the public-feed gate, so
        # an opted-in-but-not-public-profile user gets a 404, not their feed.
        response = app.test_client().get(f"/u/{self.user}/trips.ics")
        self.assertEqual(response.status_code, 404)


class PublicFeed(unittest.TestCase):
    def test_public_feed_serves_only_public_trips(self):
        user = opted_in_user(public_feed=True, share_level=2)
        public = make_trip(user, visibility="public")
        friends = make_trip(user, visibility="friends")
        private = make_trip(user, visibility="private")
        response = app.test_client().get(f"/u/{user}/trips.ics")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(f"trip-{public}@trainlog.me", body)
        self.assertNotIn(f"trip-{friends}@trainlog.me", body)
        self.assertNotIn(f"trip-{private}@trainlog.me", body)

    def test_public_feed_has_etag(self):
        user = opted_in_user(public_feed=True, share_level=2)
        make_trip(user, visibility="public")
        response = app.test_client().get(f"/u/{user}/trips.ics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ETag", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_public_feed_off_404(self):
        # Master switch on, public profile on, but public feed opt-in off.
        user = opted_in_user(public_feed=False, share_level=2)
        self.assertEqual(app.test_client().get(f"/u/{user}/trips.ics").status_code, 404)

    def test_public_feed_requires_public_profile(self):
        # share_level=1 (restricted): is_public() is False, so no broadcast.
        user = opted_in_user(public_feed=True, share_level=1)
        self.assertEqual(app.test_client().get(f"/u/{user}/trips.ics").status_code, 404)


class BuildIcs(unittest.TestCase):
    def _feed(self, row, fields=None):
        return build_ics([row], "Name's Trips", "https://example.com", fields)

    def test_all_day_event_for_date_only_trip(self):
        row = {
            "trip_id": 1,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "Lyon",
            "start_datetime": datetime(2025, 5, 1, 0, 0, 1),
            "end_datetime": None,
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "last_modified": datetime(2025, 5, 1, 0, 0, 1),
        }
        body = self._feed(row)
        self.assertIn("DTSTART;VALUE=DATE:20250501", body)
        self.assertIn("DTEND;VALUE=DATE:20250502", body)

    def test_precise_trip_with_utc_but_null_local_rendered(self):
        row = {
            "trip_id": 2,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "Lyon",
            "start_datetime": None,
            "end_datetime": None,
            "utc_start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_end_datetime": datetime(2025, 5, 1, 12, 0),
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        body = self._feed(row)
        self.assertIn("UID:trip-2@trainlog.me", body)

    def test_summary_omits_arrow_with_empty_destination(self):
        row = {
            "trip_id": 3,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "",
            "start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        body = self._feed(row)
        self.assertIn("SUMMARY:🚆 Paris", body)
        self.assertNotIn("→", body)

    def test_summary_omits_arrow_with_empty_origin(self):
        row = {
            "trip_id": 4,
            "trip_type": "train",
            "origin_station": "",
            "destination_station": "Lyon",
            "start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        body = self._feed(row)
        self.assertIn("SUMMARY:🚆 Lyon", body)
        self.assertNotIn("→", body)

    def test_price_without_currency(self):
        row = {
            "trip_id": 5,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "Lyon",
            "start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "price": 49.99,
            "currency": None,
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        body = self._feed(row)
        self.assertIn("49.99", body)
        self.assertNotIn("49.99 None", body)

    def test_stable_uid(self):
        row = {
            "trip_id": 7,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "Lyon",
            "start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        body = self._feed(row)
        self.assertIn("UID:trip-7@trainlog.me", body)

    def test_fields_filtering(self):
        row = {
            "trip_id": 8,
            "trip_type": "train",
            "origin_station": "Paris",
            "destination_station": "Lyon",
            "start_datetime": datetime(2025, 5, 1, 10, 0),
            "utc_start_datetime": None,
            "utc_end_datetime": None,
            "notes": "my notes",
            "operator": "SNCF",
            "seat": "42A",
            "reg": "ABC123",
            "price": 49.99,
            "currency": "EUR",
            "last_modified": datetime(2025, 5, 1, 10, 0),
        }
        public = self._feed(row, fields=PUBLIC_SHARE_FIELDS)
        self.assertIn("SNCF", public)
        self.assertIn("ABC123", public)
        self.assertNotIn("my notes", public)
        self.assertNotIn("42A", public)

        all_fields = self._feed(row, fields=None)
        self.assertIn("my notes", all_fields)
        self.assertIn("42A", all_fields)

    def test_xinjiang_override_uses_utc8(self):
        # Asia/Urumqi is treated as fixed UTC+8 (get_zone_timezone), matching the
        # stored utc_start. A 10:00 local departure has utc 02:00Z; the feed must
        # emit it under +08:00, not the IANA zone's +06:00 (which would be 04:00Z).
        row = {
            "trip_id": 9,
            "trip_type": "train",
            "origin_station": "Urumqi",
            "destination_station": "Kashgar",
            "start_datetime": datetime(2026, 6, 1, 10, 0),
            "end_datetime": datetime(2026, 6, 1, 12, 0),
            "utc_start_datetime": datetime(2026, 6, 1, 2, 0),
            "utc_end_datetime": datetime(2026, 6, 1, 4, 0),
            "last_modified": datetime(2026, 6, 1, 2, 0),
            "route_start_lat": 43.8,
            "route_start_lng": 87.6,
            "route_end_lat": 39.47,
            "route_end_lng": 76.0,
        }
        with patch("src.ics_feed._timezone_for", return_value="Asia/Urumqi"):
            body = self._feed(row)
        self.assertIn("TZID:Asia/Urumqi", body)
        self.assertIn("TZOFFSETTO:+0800", body)
        self.assertIn("TZOFFSETFROM:+0800", body)
        self.assertNotIn("+0600", body)
        self.assertIn("DTSTART;TZID=Asia/Urumqi:20260601T100000", body)
        self.assertIn("DTEND;TZID=Asia/Urumqi:20260601T120000", body)


if __name__ == "__main__":
    unittest.main()
