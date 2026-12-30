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


    def test_merge_logical_bus_stops_combines_opposite_poles(self) -> None:
        poles = [
            {"id": "1001", "name": "Arrêt Alpha", "commune": "VilleTest", "lat": 48.7001, "lon": 2.1001, "distance_m": 150, "lines": ["204"]},
            {"id": "1002", "name": "Arrêt Alpha", "commune": "VilleTest", "lat": 48.7002, "lon": 2.1002, "distance_m": 135, "lines": ["204", "Soir"]},
            {"id": "2001", "name": "Arrêt Beta", "commune": "VilleTest", "lat": 48.7050, "lon": 2.1080, "distance_m": 320, "lines": ["312"]},
        ]
        merged = connections.merge_logical_bus_stops(poles)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["id"], "1001")
        self.assertEqual(merged[0]["pole_ids"], ["1001", "1002"])
        self.assertEqual(merged[0]["distance_m"], 135)
        self.assertEqual(merged[0]["lines"], ["204", "Soir"])

    def test_classify_bus_stop_directions_filters_through_and_terminus_poles(self) -> None:
        stop_cfg = {"id": "1001", "pole_ids": ["1001", "1002"], "name": "Arrêt Alpha", "lines": ["204", "312"], "ride_minutes": 10}
        rail_cfg = {"name": "Gare Centrale", "commune": "VilleTest", "navitia_stop_area_id": "stop_area:IDFM:99999"}
        # Pole 1001: Line 204 going toward station (vj-out reaches station 9 min later) + Line 312 terminating at Gare Centrale
        # Pole 1002: Line 204 going away from station (vj-ret left station 8 min earlier) + tangent Line 999 never visiting station
        pole_deps = [
            {"id": "p1", "vjId": "vj-out", "poleId": "1001", "routeId": "r-204-to-north", "lineCode": "204", "destination": "Lycée Nord (VilleTest)", "expectedTime": "2026-12-30T08:06:00+01:00"},
            {"id": "p2", "vjId": "vj-term", "poleId": "1001", "routeId": "r-312-to-gare", "routeDestAreaId": "stop_area:IDFM:99999", "lineCode": "312", "destination": "Gare Centrale - Sud (VilleTest)", "expectedTime": "2026-12-30T08:12:00+01:00"},
            {"id": "p3", "vjId": "vj-ret", "poleId": "1002", "routeId": "r-204-to-west", "lineCode": "204", "destination": "Quartier Ouest (VilleTest)", "expectedTime": "2026-12-30T08:18:00+01:00"},
            {"id": "p4", "vjId": "vj-tang", "poleId": "1002", "routeId": "r-999", "lineCode": "999", "destination": "Autre Ville", "expectedTime": "2026-12-30T08:20:00+01:00"},
        ]
        station_bus_deps = [
            {"id": "s1", "vjId": "vj-out", "routeId": "r-204-to-north", "lineCode": "204", "destination": "Lycée Nord (VilleTest)", "expectedTime": "2026-12-30T08:15:00+01:00"},
            {"id": "s2", "vjId": "vj-ret", "routeId": "r-204-to-west", "lineCode": "204", "destination": "Quartier Ouest (VilleTest)", "expectedTime": "2026-12-30T08:10:00+01:00"},
        ]
        outbound, ret = connections.classify_bus_stop_directions(stop_cfg, pole_deps, station_bus_deps, rail_cfg)
        self.assertEqual([d["vjId"] for d in outbound], ["vj-out", "vj-term"])
        self.assertEqual(outbound[0]["durationMinutes"], 9)
        self.assertEqual([d["vjId"] for d in ret], ["vj-ret"])
        self.assertEqual(ret[0]["durationMinutes"], 8)


if __name__ == "__main__":
    unittest.main()
