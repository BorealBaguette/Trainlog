"""A trip exported to CSV and imported back keeps its flight timeline and GPS track."""

import csv
import io
import json
import unittest
import zipfile
from urllib.parse import quote

from src.pg import pg_session
from tests.harness import login, make_trip, make_user, uid


def add_timeline_and_track(trip_id):
    with pg_session() as pg:
        pg.execute(
            """
            INSERT INTO flight_timelines (trip_id, schedule_source, flight, codeshares,
                                          dep_gate, arr_terminal, actual_off, actual_on)
            VALUES (:t, 'user', 'AF7000', '["DL1234"]', 'A12', '2E',
                    '2025-05-01 10:12:00', '2025-05-01 11:48:00')
            """,
            {"t": trip_id},
        )
        pg.execute(
            """
            UPDATE paths SET altitude = '[100, 9000]', timestamps = '[1746094320, 1746100080]',
                             raw_geom = ST_GeomFromEWKT('SRID=4326;LINESTRING(2.37 48.84, 3.5 47.2, 4.86 45.76)')
            WHERE trip_id = :t
            """,
            {"t": trip_id},
        )


def stored(trip_id):
    with pg_session() as pg:
        timeline = pg.execute(
            "SELECT schedule_source, flight, codeshares, dep_gate, arr_terminal, actual_off, actual_on"
            " FROM flight_timelines WHERE trip_id = :t",
            {"t": trip_id},
        ).fetchone()
        path = pg.execute(
            "SELECT altitude, timestamps, ST_NPoints(raw_geom) AS raw_points FROM paths WHERE trip_id = :t",
            {"t": trip_id},
        ).fetchone()
    return (timeline and tuple(timeline)), (path and tuple(path))


def latest_trip(username):
    with pg_session() as pg:
        return pg.execute(
            "SELECT max(trip_id) FROM trips WHERE user_id = :u", {"u": uid(username)}
        ).scalar()


def import_csv(client, username, text):
    # As the import page sends it: one row with its header, URI-encoded as the form body
    return client.post(
        f"/u/{username}/import",
        data=quote(text),
        content_type="application/x-www-form-urlencoded",
    )


class ExportImport(unittest.TestCase):
    def test_export_carries_timeline(self):
        name = make_user()
        trip_id = make_trip(name, trip_type="air")
        add_timeline_and_track(trip_id)
        text = login(name).get(f"/u/{name}/export").get_data(as_text=True)
        row = next(csv.DictReader(io.StringIO(text)))
        self.assertEqual(
            json.loads(row["flight_timeline"]),
            {"schedule_source": "user", "flight": "AF7000", "codeshares": ["DL1234"],
             "dep_gate": "A12", "arr_terminal": "2E",
             "actual_off": "2025-05-01T10:12:00", "actual_on": "2025-05-01T11:48:00"},
        )

    def test_full_export_round_trip(self):
        name = make_user()
        trip_id = make_trip(name, trip_type="air")
        add_timeline_and_track(trip_id)
        client = login(name)
        archive = zipfile.ZipFile(io.BytesIO(client.get(f"/u/{name}/export_all").data))
        response = import_csv(client, name, archive.read("trips.csv").decode())
        self.assertEqual(response.status_code, 200, response.data)
        new_id = latest_trip(name)
        self.assertNotEqual(new_id, trip_id)
        self.assertEqual(stored(new_id), stored(trip_id))
        self.assertIsNotNone(stored(new_id)[0])

    def test_trip_without_timeline(self):
        name = make_user()
        make_trip(name)
        client = login(name)
        response = import_csv(client, name, client.get(f"/u/{name}/export").get_data(as_text=True))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(stored(latest_trip(name))[0], None)

    def test_malformed_timeline_refused(self):
        name = make_user()
        make_trip(name)
        client = login(name)
        rows = list(csv.DictReader(io.StringIO(client.get(f"/u/{name}/export").get_data(as_text=True))))
        rows[0]["flight_timeline"] = "[1, 2]"
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        before = latest_trip(name)
        self.assertEqual(import_csv(client, name, out.getvalue()).status_code, 422)
        self.assertEqual(latest_trip(name), before)


if __name__ == "__main__":
    unittest.main()
