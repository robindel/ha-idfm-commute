"""Unit tests for service-day windowing, last-of-day, and train-bus matching."""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import unittest

MOD_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "idfm_commute" / "connections.py"
SPEC = importlib.util.spec_from_file_location("idfm_connections", MOD_PATH)
connections = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(connections)


class TestConnections(unittest.TestCase):
    def test_service_day_window_before_and_after_midnight(self) -> None:
        evening = datetime(2026, 1, 15, 21, 30, tzinfo=timezone.utc)
        _, end1, key1 = connections.get_service_day_window(evening)
        self.assertEqual(key1, "2026-01-15")
        self.assertEqual(connections.format_navitia_datetime(end1), "20260116T040000")

        after_midnight = datetime(2026, 1, 16, 0, 15, tzinfo=timezone.utc)
        _, end2, key2 = connections.get_service_day_window(after_midnight)
        self.assertEqual(key2, "2026-01-15")
        self.assertEqual(connections.format_navitia_datetime(end2), "20260116T040000")

    def test_annotate_last_departures(self) -> None:
        now = datetime(2026, 1, 15, 21, 30, tzinfo=timezone.utc)
        last_dt = connections.parse_navitia_datetime("20260115T224500")
        sched_map = {connections.direction_key("101", "Gare Centrale"): last_dt}
        deps, warns = connections.annotate_last_departures(
            [{"id": "1", "lineCode": "101", "destination": "Gare Centrale (Example)", "expectedTime": last_dt.isoformat(), "status": "on_time"}],
            sched_map,
            now,
        )
        self.assertTrue(deps[0]["isLastOfDay"])
        self.assertEqual(len(warns), 1)

    def test_outbound_many_to_many_connections(self) -> None:
        bus_stops = [
            {
                "id": "10001",
                "name": "Stop Alpha",
                "rideMinutesToStation": 9,
                "departures": [
                    {"id": "b1", "lineCode": "101", "expectedTime": "2026-12-29T18:06:00+00:00", "status": "on_time"},
                ],
            }
        ]
        train_station = {
            "id": "90001",
            "name": "Gare Centrale",
            "departures": [
                {"id": "t-ter", "lineCode": "TER", "destination": "Gare Principale", "expectedTime": "2026-12-29T18:21:00+00:00", "status": "on_time"},
                {"id": "t-f", "lineCode": "F", "destination": "Gare Principale", "expectedTime": "2026-12-29T18:23:00+00:00", "status": "on_time"},
            ],
        }
        buses, train = connections.annotate_outbound_connections(bus_stops, train_station, 3, 15, 10)
        conns = buses[0]["departures"][0]["trainConnections"]
        self.assertEqual(len(conns), 2)
        self.assertEqual(conns[0]["trainId"], "t-ter")
        self.assertEqual(conns[1]["trainId"], "t-f")
        self.assertEqual(len(buses[0]["trainConnections"]), 1)
        self.assertEqual(buses[0]["nextTerConnection"]["lineCode"], "101")
        self.assertEqual(len(train["busConnections"]), 2)
        self.assertEqual(train["departures"][0]["busConnections"][0]["stopName"], "Stop Alpha")

    def test_return_many_to_many_connections(self) -> None:
        train_station = {
            "id": "ret-main",
            "name": "Gare Principale",
            "departures": [
                {"id": "ret-f", "lineCode": "F", "expectedTime": "2026-12-29T19:35:00+00:00", "arrivalTime": "2026-12-29T20:38:00+00:00", "status": "on_time"},
                {"id": "ret-ter", "lineCode": "TER", "expectedTime": "2026-12-29T20:05:00+00:00", "arrivalTime": "2026-12-29T20:36:00+00:00", "status": "on_time"},
            ],
        }
        bus_stops = [
            {
                "id": "ret-beta",
                "name": "Stop Beta",
                "departures": [
                    {"id": "rb1", "lineCode": "102", "expectedTime": "2026-12-29T20:44:00+00:00", "status": "on_time"},
                ],
            }
        ]
        train, buses = connections.annotate_return_connections(train_station, bus_stops, 3, 15)
        conns = buses[0]["departures"][0]["trainConnections"]
        self.assertEqual(len(conns), 2)
        self.assertEqual(conns[0]["trainId"], "ret-ter")
        self.assertEqual(conns[1]["trainId"], "ret-f")
        self.assertEqual(len(train["busConnections"]), 2)


if __name__ == "__main__":
    unittest.main()
