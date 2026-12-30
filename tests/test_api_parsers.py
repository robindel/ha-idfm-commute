"""Unit tests for IDFM SIRI Lite & Navitia parsers (no network required)."""

import sys
from pathlib import Path
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components"))
if "aiohttp" not in sys.modules:
    aiohttp_stub = types.ModuleType("aiohttp")
    aiohttp_stub.ClientSession = object
    aiohttp_stub.ClientResponse = object
    aiohttp_stub.ClientTimeout = lambda **kw: kw
    sys.modules["aiohttp"] = aiohttp_stub

pkg = types.ModuleType("idfm_commute")
pkg.__path__ = [str(ROOT / "custom_components" / "idfm_commute")]
sys.modules["idfm_commute"] = pkg

from idfm_commute import api  # noqa: E402


class TestApiParsers(unittest.TestCase):
    def test_haversine_distance_and_walk_fallback(self) -> None:
        # Paris Hôtel de Ville -> Gare de Lyon (~2.1 km)
        d = api.haversine_m(48.8566, 2.3522, 48.8443, 2.3744)
        self.assertTrue(1900 <= d <= 2300)
        # 400m straight line * 1.3 / 78 m/min ≈ 7 min
        self.assertEqual(api.estimate_walk_minutes_fallback(400), 7)
        self.assertEqual(api.estimate_walk_minutes_fallback(0), 1)
        # Real pedestrian router: 857.7m in 686.3s (~4.5 km/h) -> 11 min
        self.assertEqual(api.compute_walk_minutes_from_route(857.7, 686.3, 560), 11)
        # Guard against car-speed OSRM demo responses (911.4m in 150.6s = 21.8 km/h -> recomputes at ~4.68 km/h = 12 min)
        self.assertEqual(api.compute_walk_minutes_from_route(911.4, 150.6, 560), 12)

    def test_parse_siri_stop_monitoring_train(self) -> None:
        payload = {
            "Siri": {
                "ServiceDelivery": {
                    "StopMonitoringDelivery": [
                        {
                            "MonitoredStopVisit": [
                                {
                                    "ItemIdentifier": "t1",
                                    "MonitoredVehicleJourney": {
                                        "LineRef": {"value": "STIF:Line::C00042:"},
                                        "VehicleJourneyName": [{"value": "ABCD"}],
                                        "DestinationName": [{"value": "Gare Principale"}],
                                        "MonitoredCall": {
                                            "AimedDepartureTime": "2026-12-29T18:00:00Z",
                                            "ExpectedDepartureTime": "2026-12-29T18:04:00Z",
                                            "DepartureStatus": "onTime",
                                            "DeparturePlatformName": {"value": "A"},
                                        },
                                    },
                                }
                            ]
                        }
                    ]
                }
            }
        }
        meta = api.parse_line_metadata_records(
            {"results": [{"id_line": "C00042", "shortname_line": "F", "colourweb_hexa": "7c3aed", "textcolourweb_hexa": "ffffff"}]}
        )
        self.assertEqual(meta["C00042"]["color"], "#7c3aed")
        visits = api.parse_siri_stop_monitoring(payload, line_meta=meta, mode="train")
        self.assertEqual(len(visits), 1)
        self.assertEqual(visits[0]["lineCode"], "F")
        self.assertEqual(visits[0]["headsign"], "ABCD")
        self.assertEqual(visits[0]["delayMinutes"], 4)
        self.assertEqual(visits[0]["status"], "delayed")
        self.assertEqual(visits[0]["platform"], "A")

    def test_parse_navitia_schedule_bundle(self) -> None:
        payload = {
            "stop_schedules": [
                {
                    "display_informations": {"code": "101", "direction": "Lycée Nord (Example)", "color": "ff5a00", "text_color": "000000"},
                    "date_times": [
                        {"date_time": "20261229T190600"},
                        {"date_time": "20261229T203500"},
                    ],
                }
            ]
        }
        last_map, deps = api.parse_navitia_schedule_bundle(payload)
        self.assertEqual(len(deps), 2)
        self.assertIn("101::lycee nord", last_map)

    def test_parse_navitia_direct_journeys(self) -> None:
        payload = {
            "journeys": [
                {
                    "sections": [
                        {
                            "type": "public_transport",
                            "display_informations": {"code": "S", "commercial_mode": "Train", "direction": "Terminus Sud"},
                            "departure_date_time": "20261229T210500",
                            "arrival_date_time": "20261229T213700",
                        }
                    ]
                }
            ]
        }
        trips = api.parse_navitia_direct_journeys(payload)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["lineCode"], "S")
        self.assertEqual(trips[0]["durationMinutes"], 32)


    def test_multimodal_schedule_bundle_separates_bus_and_train(self) -> None:
        payload = {
            "stop_schedules": [
                {
                    "display_informations": {"code": "204", "commercial_mode": "Bus", "direction": "Gare Centrale"},
                    "route": {"id": "route:bus:204", "direction": {"stop_area": {"id": "stop_area:IDFM:99999"}}},
                    "date_times": [
                        {
                            "date_time": "20261230T080600",
                            "links": [{"type": "vehicle_journey", "id": "vj:bus:1"}],
                        }
                    ],
                },
                {
                    "display_informations": {"code": "F", "commercial_mode": "Train", "direction": "Gare Principale"},
                    "route": {"id": "route:train:F"},
                    "date_times": [
                        {
                            "date_time": "20261230T082100",
                            "links": [{"type": "vehicle_journey", "id": "vj:train:1"}],
                        }
                    ],
                },
            ]
        }
        _, bus_deps = api.parse_navitia_schedule_bundle(payload, mode="bus", pole_id_hint="1001")
        _, train_deps = api.parse_navitia_schedule_bundle(payload, mode="train")
        self.assertEqual(len(bus_deps), 1)
        self.assertEqual(bus_deps[0]["lineCode"], "204")
        self.assertEqual(bus_deps[0]["vjId"], "vj:bus:1")
        self.assertEqual(bus_deps[0]["poleId"], "1001")
        self.assertEqual(bus_deps[0]["routeDestAreaId"], "stop_area:IDFM:99999")
        self.assertEqual(len(train_deps), 1)
        self.assertEqual(train_deps[0]["lineCode"], "F")


if __name__ == "__main__":
    unittest.main()
