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
    build_last_departure_map,
    classify_bus_stop_directions,
    get_service_day_window,
    merge_logical_bus_stops,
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

    async def _async_fetch_logical_bus_stop(
        self,
        stop_cfg: dict[str, Any],
        station_bus_deps: list[dict[str, Any]],
        rail_cfg: dict[str, Any],
        now: datetime,
        default_ride: int,
        enable_return: bool,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Fetch all poles of a logical bus stop and separate station-bound (Aller) vs home-bound (Retour)."""
        pole_ids = [str(p) for p in (stop_cfg.get("pole_ids") or [stop_cfg["id"]]) if p]
        pole_departures: list[dict[str, Any]] = []
        for pid in pole_ids:
            _, deps = await self.client.async_get_schedule_bundle(
                f"stop_point:IDFM:{pid}",
                is_area=False,
                mode="bus",
                pole_id_hint=pid,
            )
            pole_departures.extend(deps)

        rail_navitia_area = str(rail_cfg.get("navitia_stop_area_id") or "")
        outbound_full, return_full = classify_bus_stop_directions(
            stop_cfg,
            pole_departures,
            station_bus_deps,
            rail_cfg,
            default_ride_minutes=default_ride,
            tz_name=DEFAULT_TIMEZONE,
        )

        # Rare fallback: detached station bus terminal without 'Gare' in headsign
        stop_lon = stop_cfg.get("lon")
        stop_lat = stop_cfg.get("lat")
        coord_uri = f"{stop_lon};{stop_lat}" if (stop_lat and stop_lon) else f"stop_point:IDFM:{pole_ids[0]}"
        out_hints: set[str] | None = None
        ret_hints: set[str] | None = None

        if not outbound_full and pole_departures and rail_navitia_area:
            out_hints = await self.client.async_discover_direct_bus_routes(coord_uri, rail_navitia_area)
        if enable_return and not return_full and station_bus_deps and rail_navitia_area:
            ret_hints = await self.client.async_discover_direct_bus_routes(rail_navitia_area, coord_uri)

        if out_hints or ret_hints:
            outbound_full, return_full = classify_bus_stop_directions(
                stop_cfg,
                pole_departures,
                station_bus_deps,
                rail_cfg,
                default_ride_minutes=default_ride,
                confirmed_outbound_keys=out_hints,
                confirmed_return_keys=ret_hints,
                tz_name=DEFAULT_TIMEZONE,
            )

        # Graceful offline/unconfigured-station fallback
        if not outbound_full and pole_departures and not station_bus_deps and not rail_navitia_area:
            outbound_full = pole_departures

        cutoff = now - timedelta(seconds=60)
        includes = stop_cfg.get("include_destinations") or []
        excludes = stop_cfg.get("exclude_destinations") or []
        lines_filter = stop_cfg.get("lines_filter") or []

        def _filter_upcoming(items: list[dict[str, Any]], apply_dest_filter: bool = True) -> list[dict[str, Any]]:
            out = []
            for dep in items:
                dt = parse_navitia_datetime(dep.get("expectedTime"))
                if not dt or dt < cutoff:
                    continue
                if lines_filter and dep.get("lineCode") not in lines_filter:
                    continue
                if apply_dest_filter and not _matches_filter(dep.get("destination", ""), includes, excludes):
                    continue
                out.append(dep)
            return out

        out_last_map = build_last_departure_map(outbound_full, DEFAULT_TIMEZONE)
        out_upcoming = _filter_upcoming(outbound_full, apply_dest_filter=True)
        out_annotated, out_warnings = annotate_last_departures(
            out_upcoming, out_last_map, now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )

        walk_min = stop_cfg.get("walk_minutes")
        out_enriched: list[dict[str, Any]] = []
        for dep in out_annotated[:6]:
            if isinstance(walk_min, (int, float)) and walk_min > 0:
                dep_dt = parse_navitia_datetime(dep.get("expectedTime"))
                if dep_dt:
                    leave_dt = dep_dt - timedelta(minutes=int(round(walk_min)))
                    dep = {
                        **dep,
                        "leaveHomeAt": leave_dt.isoformat(),
                        "reachableOnFoot": leave_dt >= now - timedelta(seconds=30),
                    }
            out_enriched.append(dep)

        out_line_map: dict[str, dict[str, str]] = {}
        for d in outbound_full:
            lc = str(d.get("lineCode") or "").strip()
            if lc and lc.upper() not in out_line_map:
                out_line_map[lc.upper()] = {
                    "code": lc,
                    "color": d.get("lineColor") or "#0055c8",
                    "textColor": d.get("lineTextColor") or "#ffffff",
                }
        for lc in stop_cfg.get("lines") or []:
            lc_s = str(lc).strip()
            if lc_s and lc_s.upper() not in out_line_map and not outbound_full:
                out_line_map[lc_s.upper()] = {"code": lc_s, "color": "#0055c8", "textColor": "#ffffff"}

        outbound_stop = {
            "id": stop_cfg["id"],
            "poleIds": pole_ids,
            "name": stop_cfg["name"],
            "mode": "bus",
            "lat": stop_cfg.get("lat"),
            "lon": stop_cfg.get("lon"),
            "lines": [v["code"] for v in out_line_map.values()],
            "availableLines": list(out_line_map.values()),
            "walkMinutes": walk_min,
            "rideMinutesToStation": stop_cfg.get("ride_minutes", default_ride),
            "departures": out_enriched,
            "lastDepartureWarnings": out_warnings,
        }

        ret_last_map = build_last_departure_map(return_full, DEFAULT_TIMEZONE)
        ret_upcoming = _filter_upcoming(return_full, apply_dest_filter=False)
        ret_annotated, ret_warnings = annotate_last_departures(
            ret_upcoming, ret_last_map, now, DEFAULT_TIMEZONE, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        ret_enriched: list[dict[str, Any]] = []
        for dep in ret_annotated[:6]:
            arr_dt = parse_navitia_datetime(dep.get("arrivalTime"))
            if arr_dt and isinstance(walk_min, (int, float)) and walk_min > 0:
                dep = {
                    **dep,
                    "homeArrivalTime": (arr_dt + timedelta(minutes=int(round(walk_min)))).isoformat(),
                }
            ret_enriched.append(dep)

        ret_line_map: dict[str, dict[str, str]] = {}
        for d in return_full:
            lc = str(d.get("lineCode") or "").strip()
            if lc and lc.upper() not in ret_line_map:
                ret_line_map[lc.upper()] = {
                    "code": lc,
                    "color": d.get("lineColor") or "#0055c8",
                    "textColor": d.get("lineTextColor") or "#ffffff",
                }

        return_stop = {
            "id": f"return-{stop_cfg['id']}",
            "poleIds": pole_ids,
            "name": stop_cfg["name"],
            "mode": "bus",
            "lat": stop_cfg.get("lat"),
            "lon": stop_cfg.get("lon"),
            "walkMinutes": walk_min,
            "departures": ret_enriched,
            "lines": [v["code"] for v in ret_line_map.values()],
            "availableLines": list(ret_line_map.values()),
            "lastDepartureWarnings": ret_warnings,
        }

        return outbound_stop, return_stop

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

        rail_cfg: dict[str, Any] = dict(self.entry.data.get(CONF_RAIL_STATION) or {})
        dest_cfg: dict[str, Any] = dict(self.entry.data.get(CONF_DESTINATION_STATION) or {})
        bus_cfgs: list[dict[str, Any]] = await self.client.async_enrich_bus_stop_poles(
            merge_logical_bus_stops(self.entry.data.get(CONF_BUS_STOPS) or [])
        )

        # Lazily self-heal Navitia stop_area IDs if initial config flow ran during a 429 rate limit
        if not rail_cfg.get("navitia_stop_area_id"):
            q_rail = rail_cfg.get("commune") or rail_cfg.get("name") or ""
            if q_rail:
                areas = await self.client.async_search_navitia_stop_areas(q_rail)
                if areas:
                    rail_cfg["navitia_stop_area_id"] = areas[0]["id"]
        if not dest_cfg.get("id") and dest_cfg.get("name"):
            areas = await self.client.async_search_navitia_stop_areas(dest_cfg["name"])
            if areas:
                dest_cfg["id"] = areas[0]["id"]

        rail_monitoring = rail_cfg.get("monitoring_ref", "")
        rail_navitia_area = rail_cfg.get("navitia_stop_area_id", "")
        dest_navitia_area = dest_cfg.get("id", "")
        dest_name = dest_cfg.get("name", "")
        dest_filter = [dest_name.split("(")[0].strip().split()[0]] if dest_name else []

        # 1. Station train schedules + station & adjacent 'Gare ...' bus terminal schedules (6h cached)
        train_last_map, station_train_sched_deps = (
            await self.client.async_get_schedule_bundle(rail_navitia_area, is_area=True, mode="train")
            if rail_navitia_area
            else ({}, [])
        )
        station_bus_deps = await self.client.async_get_station_bus_schedules(rail_cfg)

        # 2. Logical bus stops (outbound station-bound + return home-bound)
        outbound_buses: list[dict[str, Any]] = []
        return_buses: list[dict[str, Any]] = []
        for cfg in bus_cfgs:
            out_b, ret_b = await self._async_fetch_logical_bus_stop(
                cfg, station_bus_deps, rail_cfg, now, default_ride, enable_return
            )
            outbound_buses.append(out_b)
            return_buses.append(ret_b)

        # 3. Outbound trains (2m SIRI Lite + 2h Navitia journey durations)
        raw_trains = await self.client.async_get_siri_departures(
            rail_monitoring,
            mode="train",
            fallback_from_area=rail_navitia_area or None,
            fallback_to_area=dest_navitia_area or None,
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
        out_train_lines: dict[str, dict[str, str]] = {}
        for d in [*annotated_trains, *journey_ref, *station_train_sched_deps]:
            if dest_filter and d in station_train_sched_deps and not _matches_filter(d.get("destination", ""), dest_filter, []):
                continue
            lc = str(d.get("lineCode") or "").strip()
            if lc and lc.upper() not in out_train_lines:
                out_train_lines[lc.upper()] = {
                    "code": lc,
                    "color": d.get("lineColor") or "#0055c8",
                    "textColor": d.get("lineTextColor") or "#ffffff",
                }

        outbound_train = {
            "id": rail_cfg.get("zda_id", "rail"),
            "name": rail_cfg.get("name", "Gare"),
            "mode": "train",
            "lat": rail_cfg.get("lat"),
            "lon": rail_cfg.get("lon"),
            "lines": [v["code"] for v in out_train_lines.values()],
            "availableLines": list(out_train_lines.values()),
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

        # 4. Return trains + bus connection matching
        if enable_return:
            ret_journeys = (
                await self.client.async_get_direct_journeys(
                    dest_navitia_area, rail_navitia_area, RETURN_TRAIN_TTL_SECONDS
                )
                if (dest_navitia_area and rail_navitia_area)
                else []
            )
            ret_upcoming = [
                t
                for t in ret_journeys
                if (dt := parse_navitia_datetime(t.get("expectedTime")))
                and cutoff <= dt < service_end
            ]
            ret_train_lines: dict[str, dict[str, str]] = {}
            for d in ret_journeys:
                lc = str(d.get("lineCode") or "").strip()
                if lc and lc.upper() not in ret_train_lines:
                    ret_train_lines[lc.upper()] = {
                        "code": lc,
                        "color": d.get("lineColor") or "#0055c8",
                        "textColor": d.get("lineTextColor") or "#ffffff",
                    }

            return_train = {
                "id": f"return-{dest_navitia_area or 'dest'}",
                "name": dest_name or "Gare",
                "mode": "train",
                "lines": [v["code"] for v in ret_train_lines.values()],
                "availableLines": list(ret_train_lines.values()),
                "destination": rail_cfg.get("name", "Gare"),
                "departures": ret_upcoming[:6],
                "lastDepartureWarnings": [],
            }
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
