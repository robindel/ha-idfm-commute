"""DataUpdateCoordinator for IDFM Commute."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import IdfmApiClient
from .connections import (
    annotate_last_departures,
    annotate_outbound_connections,
    annotate_return_connections,
    get_service_day_window,
    normalize_text,
    parse_navitia_datetime,
)
from .const import (
    CONF_API_KEY,
    CONF_BUS_STOPS,
    CONF_DEFAULT_RIDE_MINUTES,
    CONF_DESTINATION_STATION,
    CONF_ENABLE_RETURN,
    CONF_MAX_TRANSFER,
    CONF_MIN_TRANSFER,
    CONF_RAIL_STATION,
    COORDINATOR_UPDATE_SECONDS,
    DEFAULT_MAX_TRANSFER,
    DEFAULT_MIN_TRANSFER,
    DEFAULT_RIDE_MINUTES,
    DEFAULT_SERVICE_DAY_CUTOFF_HOUR,
    DEFAULT_TIMEZONE,
    DOMAIN,
    RETURN_TRAIN_TTL_SECONDS,
    TRAIN_JOURNEY_TTL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


def _matches_filter(text: str, includes: list[str], excludes: list[str]) -> bool:
    hay = normalize_text(text)
    for ex in excludes:
        needle = normalize_text(ex)
        if needle and needle in hay:
            return False
    if includes:
        return any(normalize_text(inc) in hay for inc in includes if normalize_text(inc))
    return True


class IdfmCommuteCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinates quota-safe IDFM PRIM updates for outbound and return trips."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        session = async_get_clientsession(hass)
        self.client = IdfmApiClient(session, entry.data[CONF_API_KEY], DEFAULT_TIMEZONE)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=COORDINATOR_UPDATE_SECONDS),
        )

    def _opt(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    async def _async_fetch_bus_stop(
        self, stop_cfg: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        stop_point_id = f"stop_point:IDFM:{stop_cfg['id']}"
        last_map, all_deps = await self.client.async_get_schedule_bundle(
            stop_point_id, is_area=False, mode="bus"
        )
        cutoff = now - timedelta(seconds=60)
        includes = stop_cfg.get("include_destinations") or []
        excludes = stop_cfg.get("exclude_destinations") or []
        lines_filter = stop_cfg.get("lines_filter") or []

        upcoming = []
        for dep in all_deps:
            dt = parse_navitia_datetime(dep.get("expectedTime"))
            if not dt or dt < cutoff:
                continue
            if lines_filter and dep.get("lineCode") not in lines_filter:
                continue
            if not _matches_filter(dep.get("destination", ""), includes, excludes):
                continue
            upcoming.append(dep)

        annotated, warnings = annotate_last_departures(
            upcoming, last_map, now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        walk_min = stop_cfg.get("walk_minutes")
        enriched_deps = []
        for dep in annotated[:6]:
            if isinstance(walk_min, (int, float)) and walk_min > 0:
                dep_dt = parse_navitia_datetime(dep.get("expectedTime"))
                if dep_dt:
                    leave_dt = dep_dt - timedelta(minutes=int(round(walk_min)))
                    dep = {
                        **dep,
                        "leaveHomeAt": leave_dt.isoformat(),
                        "reachableOnFoot": leave_dt >= now - timedelta(seconds=30),
                    }
            enriched_deps.append(dep)
        return {
            "id": stop_cfg["id"],
            "name": stop_cfg["name"],
            "mode": "bus",
            "lat": stop_cfg.get("lat"),
            "lon": stop_cfg.get("lon"),
            "walkMinutes": walk_min,
            "rideMinutesToStation": stop_cfg.get("ride_minutes", DEFAULT_RIDE_MINUTES),
            "departures": enriched_deps,
            "lastDepartureWarnings": warnings,
        }

    async def _async_update_data(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        _, service_end, _ = get_service_day_window(
            now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        cutoff = now - timedelta(seconds=60)

        min_tr = int(self._opt(CONF_MIN_TRANSFER, DEFAULT_MIN_TRANSFER))
        max_tr = int(self._opt(CONF_MAX_TRANSFER, DEFAULT_MAX_TRANSFER))
        default_ride = int(self._opt(CONF_DEFAULT_RIDE_MINUTES, DEFAULT_RIDE_MINUTES))
        enable_return = bool(self._opt(CONF_ENABLE_RETURN, True))

        rail_cfg: dict[str, Any] = self.entry.data.get(CONF_RAIL_STATION) or {}
        dest_cfg: dict[str, Any] = self.entry.data.get(CONF_DESTINATION_STATION) or {}
        bus_cfgs: list[dict[str, Any]] = self.entry.data.get(CONF_BUS_STOPS) or []

        # 1. Outbound bus stops (from 6h-cached stop_schedules)
        outbound_buses = [await self._async_fetch_bus_stop(cfg, now) for cfg in bus_cfgs]

        # 2. Outbound trains (2m SIRI Lite + 2h Navitia journey durations + 6h stop_schedules)
        rail_monitoring = rail_cfg.get("monitoring_ref", "")
        rail_navitia_area = rail_cfg.get("navitia_stop_area_id", "")
        dest_navitia_area = dest_cfg.get("id", "")
        dest_name = dest_cfg.get("name", "")
        dest_filter = [dest_name.split("(")[0].strip().split()[0]] if dest_name else []

        raw_trains = await self.client.async_get_siri_departures(
            rail_monitoring,
            mode="train",
            fallback_from_area=rail_navitia_area or None,
            fallback_to_area=dest_navitia_area or None,
        )
        train_last_map, _ = (
            await self.client.async_get_schedule_bundle(rail_navitia_area, is_area=True, mode="train")
            if rail_navitia_area
            else ({}, [])
        )
        journey_ref = (
            await self.client.async_get_direct_journeys(
                rail_navitia_area, dest_navitia_area, TRAIN_JOURNEY_TTL_SECONDS
            )
            if rail_navitia_area and dest_navitia_area
            else []
        )

        upcoming_trains = []
        for dep in raw_trains:
            dt = parse_navitia_datetime(dep.get("expectedTime"))
            if not dt or dt < cutoff or dt >= service_end:
                continue
            if dest_filter and not _matches_filter(dep.get("destination", ""), dest_filter, []):
                continue
            # Enrich arrivalTime from Navitia journeys if not already set
            if not dep.get("arrivalTime") and journey_ref:
                code = str(dep.get("lineCode") or "").upper()
                sched_dt = parse_navitia_datetime(dep.get("scheduledTime") or dep.get("expectedTime"))
                match = next(
                    (
                        j
                        for j in journey_ref
                        if str(j.get("lineCode") or "").upper() == code
                        and sched_dt
                        and abs((parse_navitia_datetime(j["expectedTime"]) - sched_dt).total_seconds()) <= 180
                    ),
                    None,
                ) or next((j for j in journey_ref if str(j.get("lineCode") or "").upper() == code), None)
                if match and match.get("durationMinutes"):
                    dep = {
                        **dep,
                        "arrivalTime": (dt + timedelta(minutes=int(match["durationMinutes"]))).isoformat(),
                        "durationMinutes": int(match["durationMinutes"]),
                    }
            upcoming_trains.append(dep)

        annotated_trains, train_warnings = annotate_last_departures(
            upcoming_trains, train_last_map, now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        outbound_train = {
            "id": rail_cfg.get("zda_id", "rail"),
            "name": rail_cfg.get("name", "Gare"),
            "mode": "train",
            "lat": rail_cfg.get("lat"),
            "lon": rail_cfg.get("lon"),
            "destination": dest_name,
            "departures": annotated_trains[:6],
            "lastDepartureWarnings": train_warnings,
        }

        outbound_buses, outbound_train = annotate_outbound_connections(
            outbound_buses,
            outbound_train,
            min_transfer_minutes=min_tr,
            max_transfer_minutes=max_tr,
            default_ride_minutes=default_ride,
        )

        result: dict[str, Any] = {
            "updated_at": now.isoformat(),
            "outbound": {
                "bus_stops": outbound_buses,
                "train_station": outbound_train,
            },
            "return": None,
            "rate_limits": dict(self.client.rate_limits),
        }

        # 3. Return trips (if enabled & both stop_areas known)
        if enable_return and dest_navitia_area and rail_navitia_area:
            ret_journeys = await self.client.async_get_direct_journeys(
                dest_navitia_area, rail_navitia_area, RETURN_TRAIN_TTL_SECONDS
            )
            ret_upcoming = [
                t
                for t in ret_journeys
                if (dt := parse_navitia_datetime(t.get("expectedTime")))
                and cutoff <= dt < service_end
            ]
            return_train = {
                "id": f"return-{dest_navitia_area}",
                "name": dest_name or "Paris",
                "mode": "train",
                "destination": rail_cfg.get("name", "Gare"),
                "departures": ret_upcoming[:6],
                "lastDepartureWarnings": [],
            }
            # Return buses share the station's stop_area schedule (0 extra poles needed!)
            station_last_map, station_all_deps = await self.client.async_get_schedule_bundle(
                rail_navitia_area, is_area=True, mode="bus"
            )
            return_buses = []
            for cfg in bus_cfgs:
                stop_lines = cfg.get("lines") or []
                stop_upcoming = []
                for dep in station_all_deps:
                    dt = parse_navitia_datetime(dep.get("expectedTime"))
                    if not dt or dt < cutoff:
                        continue
                    if stop_lines and dep.get("lineCode") not in stop_lines:
                        continue
                    ride_min = int(cfg.get("ride_minutes", default_ride))
                    walk_min = cfg.get("walk_minutes")
                    arr_dt = dt + timedelta(minutes=ride_min)
                    item = {
                        **dep,
                        "arrivalTime": arr_dt.isoformat(),
                        "durationMinutes": ride_min,
                    }
                    if isinstance(walk_min, (int, float)) and walk_min > 0:
                        item["homeArrivalTime"] = (arr_dt + timedelta(minutes=int(round(walk_min)))).isoformat()
                    stop_upcoming.append(item)
                ann_ret, warn_ret = annotate_last_departures(
                    stop_upcoming, station_last_map, now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
                )
                return_buses.append(
                    {
                        "id": f"return-{cfg['id']}",
                        "name": cfg["name"],
                        "mode": "bus",
                        "lat": cfg.get("lat"),
                        "lon": cfg.get("lon"),
                        "walkMinutes": cfg.get("walk_minutes"),
                        "departures": ann_ret[:6],
                        "lastDepartureWarnings": warn_ret,
                    }
                )

            return_train, return_buses = annotate_return_connections(
                return_train,
                return_buses,
                min_transfer_minutes=min_tr,
                max_transfer_minutes=max_tr,
            )
            result["return"] = {
                "train_station": return_train,
                "bus_stops": return_buses,
            }

        return result
