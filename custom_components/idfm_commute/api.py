"""Async client for IDFM Open Data (discovery) and IDFM PRIM (schedules & live data)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import math
import re
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

from .connections import (
    direction_key,
    format_navitia_datetime,
    get_service_day_window,
    is_ter_train,
    merge_logical_bus_stops,
    normalize_text,
    parse_navitia_datetime,
)
from .const import (
    BUS_SCHEDULE_TTL_SECONDS,
    DEFAULT_SERVICE_DAY_CUTOFF_HOUR,
    DEFAULT_TIMEZONE,
    IDFM_OPENDATA_BASE,
    IDFM_PRIM_BASE,
    OVERNIGHT_MIN_TTL_SECONDS,
    RETURN_TRAIN_TTL_SECONDS,
    ROUTE_DISCOVERY_TTL_SECONDS,
    TRAIN_JOURNEY_TTL_SECONDS,
    TRAIN_SIRI_TTL_SECONDS,
)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Return distance in meters between two WGS84 coordinates."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))))


MAX_REALISTIC_WALK_MPS = 1.6   # 5.76 km/h ceiling (guards against car/bike router profiles)
DEFAULT_WALK_MPS = 1.3         # ~4.68 km/h (78 m/min) pedestrian street pace


def estimate_walk_minutes_fallback(distance_m: int) -> int:
    """Estimate street walking minutes from straight-line distance (~4.68 km/h with 1.3x street factor)."""
    if distance_m <= 0:
        return 1
    return max(1, int(round((distance_m * 1.3) / (DEFAULT_WALK_MPS * 60.0))))


def compute_walk_minutes_from_route(
    route_distance_m: float | None,
    route_duration_s: float | None,
    straight_distance_m: int,
) -> int:
    """Convert a routed footpath distance/duration into realistic pedestrian minutes."""
    fallback = estimate_walk_minutes_fallback(straight_distance_m)
    dist_m = float(route_distance_m or 0.0)
    dur_s = float(route_duration_s or 0.0)
    if dist_m <= 0 and dur_s <= 0:
        return fallback

    effective_dist = max(dist_m, float(straight_distance_m))
    # Guard against car-profile servers (like router.project-osrm.org) returning driving speeds
    if dur_s <= 0 or (effective_dist > 0 and (effective_dist / dur_s) > MAX_REALISTIC_WALK_MPS):
        dur_s = effective_dist / DEFAULT_WALK_MPS

    return max(1, int(round(dur_s / 60.0)))


def _siri_text(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict) and item.get("value"):
                return str(item["value"]).strip()
        return ""
    if isinstance(value, dict) and value.get("value"):
        return str(value["value"]).strip()
    return str(value).strip()


def extract_line_id(line_ref: str | None) -> str:
    match = re.search(r"(C\d{5})", str(line_ref or ""), re.IGNORECASE)
    return match.group(1).upper() if match else str(line_ref or "")


def extract_numeric_stop_id(ref: str | None) -> str:
    raw = str(ref or "")
    match = re.search(r":(\d+):?$", raw)
    if match:
        return match.group(1)
    return re.sub(r"[^0-9]", "", raw)


DEFAULT_LINE_META: dict[str, dict[str, str]] = {}


def parse_line_metadata_records(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Parse IDFM Open Data referentiel-des-lignes records into line_id -> color/name map."""
    out: dict[str, dict[str, str]] = {}
    for row in payload.get("results") or []:
        line_id = str(row.get("id_line") or "").strip().upper()
        if not line_id:
            continue
        bg = str(row.get("colourweb_hexa") or "0055c8").strip().lstrip("#")
        fg = str(row.get("textcolourweb_hexa") or "ffffff").strip().lstrip("#")
        out[line_id] = {
            "shortName": str(row.get("shortname_line") or row.get("name_line") or line_id).strip(),
            "color": f"#{bg}",
            "textColor": f"#{fg}",
        }
    return out


def parse_siri_stop_monitoring(
    payload: dict[str, Any],
    line_meta: dict[str, dict[str, str]] | None = None,
    mode: str = "train",
) -> list[dict[str, Any]]:
    """Parse IDFM SIRI Lite stop-monitoring JSON into normalized departure dicts."""
    meta_lookup = {**DEFAULT_LINE_META, **(line_meta or {})}
    deliveries = (
        payload.get("Siri", {})
        .get("ServiceDelivery", {})
        .get("StopMonitoringDelivery", [])
    )
    if not isinstance(deliveries, list):
        return []

    visits: list[dict[str, Any]] = []
    for delivery in deliveries:
        for visit in delivery.get("MonitoredStopVisit") or []:
            journey = visit.get("MonitoredVehicleJourney") or {}
            call = journey.get("MonitoredCall") or {}
            line_id = extract_line_id(_siri_text(journey.get("LineRef")))
            meta = meta_lookup.get(line_id, {})

            line_code = _siri_text(journey.get("PublishedLineName")) or meta.get("shortName") or line_id or ("Train" if mode == "train" else "Bus")
            destination = (
                _siri_text(journey.get("DestinationName"))
                or _siri_text(call.get("DestinationDisplay"))
                or _siri_text(journey.get("DirectionName"))
                or "Destination inconnue"
            )
            scheduled = call.get("AimedDepartureTime") or call.get("AimedArrivalTime")
            expected = call.get("ExpectedDepartureTime") or call.get("ExpectedArrivalTime") or scheduled
            if not expected:
                continue

            dep_status = str(call.get("DepartureStatus") or call.get("ArrivalStatus") or "").lower()
            delay_min = 0
            if scheduled and expected:
                s_dt = parse_navitia_datetime(scheduled)
                e_dt = parse_navitia_datetime(expected)
                if s_dt and e_dt:
                    delay_min = max(0, int(round((e_dt - s_dt).total_seconds() / 60.0)))

            if "cancel" in dep_status:
                status = "cancelled"
            elif "delay" in dep_status or delay_min >= 2:
                status = "delayed"
            else:
                status = "on_time"

            headsign = (
                _siri_text(journey.get("VehicleJourneyName")) or _siri_text(journey.get("JourneyNote")) or None
                if mode == "train"
                else None
            )

            visits.append(
                {
                    "id": visit.get("ItemIdentifier") or f"{line_id}-{expected}-{destination}",
                    "mode": mode,
                    "headsign": headsign,
                    "lineId": line_id,
                    "lineCode": line_code,
                    "lineColor": meta.get("color", "#0055c8"),
                    "lineTextColor": meta.get("textColor", "#ffffff"),
                    "destination": destination,
                    "scheduledTime": scheduled,
                    "expectedTime": expected,
                    "status": status,
                    "delayMinutes": delay_min,
                    "vehicleAtStop": bool(call.get("VehicleAtStop")),
                    "platform": _siri_text(call.get("DeparturePlatformName")) or _siri_text(call.get("ArrivalPlatformName")) or None,
                }
            )

    visits.sort(key=lambda d: d["expectedTime"])
    return visits


def _detect_schedule_mode(sched: dict[str, Any], default_mode: str) -> str:
    """Detect whether a Navitia stop_schedule row is 'bus', 'train', or unknown."""
    info = sched.get("display_informations") or {}
    raw = f"{info.get('physical_mode') or ''} {info.get('commercial_mode') or ''}".lower()
    link_ids = " ".join(str(lk.get("id") or "") for lk in (sched.get("links") or []) if isinstance(lk, dict)).lower()
    combined = f"{raw} {link_ids}"
    if "bus" in combined or "coach" in combined:
        return "bus"
    if any(k in combined for k in ("train", "ter", "rer", "transilien", "rail", "rapidtransit")):
        return "train"
    if any(k in combined for k in ("metro", "tram")):
        return "other"
    return default_mode


def parse_navitia_schedule_bundle(
    payload: dict[str, Any],
    tz_name: str = DEFAULT_TIMEZONE,
    mode: str = "bus",
    pole_id_hint: str | None = None,
) -> tuple[dict[str, datetime], list[dict[str, Any]]]:
    """Parse Navitia stop_schedules into (last_departure_map, full_day_departures)."""
    last_map: dict[str, datetime] = {}
    departures: list[dict[str, Any]] = []
    schedules = payload.get("stop_schedules")
    if not isinstance(schedules, list):
        return last_map, departures

    for sched in schedules:
        sched_mode = _detect_schedule_mode(sched, mode)
        if mode in ("bus", "train") and sched_mode != mode:
            continue

        info = sched.get("display_informations") or {}
        route_obj = sched.get("route") or {}
        route_id = route_obj.get("id")
        route_dir = route_obj.get("direction") or {}
        route_dest_area_id = (route_dir.get("stop_area") or {}).get("id") or (
            route_dir.get("id") if str(route_dir.get("id") or "").startswith("stop_area:") else None
        )
        sp_obj = sched.get("stop_point") or {}
        pole_id = extract_numeric_stop_id(sp_obj.get("id")) or pole_id_hint
        stop_area_id = (sp_obj.get("stop_area") or {}).get("id")

        line_code = info.get("code") or info.get("label") or info.get("name") or ""
        destination = (
            info.get("direction")
            or route_dir.get("name")
            or "Destination inconnue"
        )
        date_times = sched.get("date_times") or []
        if not line_code or not date_times:
            continue

        color_raw = str(info.get("color") or "0055c8").lstrip("#")
        text_raw = str(info.get("text_color") or "ffffff").lstrip("#")
        latest: datetime | None = None

        for entry in date_times:
            exp_dt = parse_navitia_datetime(entry.get("date_time") or entry.get("base_date_time"), tz_name)
            base_dt = parse_navitia_datetime(entry.get("base_date_time") or entry.get("date_time"), tz_name)
            if not exp_dt:
                continue
            if latest is None or exp_dt > latest:
                latest = exp_dt

            vj_id = None
            for lk in entry.get("links") or []:
                if isinstance(lk, dict) and lk.get("type") == "vehicle_journey":
                    vj_id = lk.get("id") or lk.get("value")
                    break

            delay_min = max(0, int(round((exp_dt - (base_dt or exp_dt)).total_seconds() / 60.0)))
            departures.append(
                {
                    "id": vj_id or f"sched-{line_code}-{exp_dt.isoformat()}-{destination}",
                    "vjId": vj_id,
                    "routeId": route_id,
                    "routeDestAreaId": route_dest_area_id,
                    "stopAreaId": stop_area_id,
                    "poleId": pole_id,
                    "mode": sched_mode,
                    "commercialMode": info.get("commercial_mode"),
                    "headsign": info.get("headsign") if sched_mode == "train" else None,
                    "lineCode": line_code,
                    "lineColor": f"#{color_raw}",
                    "lineTextColor": f"#{text_raw}",
                    "destination": destination,
                    "scheduledTime": (base_dt or exp_dt).isoformat(),
                    "expectedTime": exp_dt.isoformat(),
                    "status": "delayed" if delay_min >= 2 else "on_time",
                    "delayMinutes": delay_min,
                    "vehicleAtStop": False,
                    "platform": None,
                }
            )

        if latest is not None:
            exact_k = direction_key(line_code, destination)
            wild_k = direction_key(line_code, "*")
            if exact_k not in last_map or latest > last_map[exact_k]:
                last_map[exact_k] = latest
            if wild_k not in last_map or latest > last_map[wild_k]:
                last_map[wild_k] = latest

    departures.sort(key=lambda d: d["expectedTime"])
    return last_map, departures


def parse_navitia_direct_journeys(
    payload: dict[str, Any],
    tz_name: str = DEFAULT_TIMEZONE,
    mode: str = "train",
) -> list[dict[str, Any]]:
    """Parse direct public_transport journeys from Navitia /journeys."""
    trips: list[dict[str, Any]] = []
    seen: set[str] = set()

    for jr in payload.get("journeys") or []:
        pt_sections = [s for s in (jr.get("sections") or []) if s.get("type") == "public_transport"]
        if len(pt_sections) != 1:
            continue
        sec = pt_sections[0]
        info = sec.get("display_informations") or {}
        dep_dt = parse_navitia_datetime(sec.get("departure_date_time"), tz_name)
        arr_dt = parse_navitia_datetime(sec.get("arrival_date_time"), tz_name)
        if not dep_dt or not arr_dt or arr_dt <= dep_dt:
            continue

        line_code = info.get("code") or info.get("commercial_mode") or ("Train" if mode == "train" else "Bus")
        dedup_key = f"{line_code}|{dep_dt.isoformat()}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        commercial_mode = info.get("commercial_mode") or ""
        ter = str(line_code).upper() == "TER" or "TER" in commercial_mode.upper()
        default_color = "0088ce" if ter else "00b092"
        color = str(info.get("color") or default_color).lstrip("#")
        text_color = str(info.get("text_color") or "ffffff").lstrip("#")

        trips.append(
            {
                "id": f"jrn-{line_code}-{dep_dt.isoformat()}",
                "mode": mode,
                "commercialMode": commercial_mode or ("TER" if ter else "Transilien"),
                "headsign": info.get("headsign"),
                "lineCode": line_code,
                "lineColor": f"#{color}",
                "lineTextColor": f"#{text_color}",
                "destination": info.get("direction") or (sec.get("to") or {}).get("name") or "Destination inconnue",
                "scheduledTime": dep_dt.isoformat(),
                "expectedTime": dep_dt.isoformat(),
                "arrivalTime": arr_dt.isoformat(),
                "durationMinutes": int(round((arr_dt - dep_dt).total_seconds() / 60.0)),
                "status": "on_time",
                "delayMinutes": 0,
                "platform": None,
            }
        )

    trips.sort(key=lambda d: d["expectedTime"])
    return trips


class IdfmApiError(Exception):
    """Raised on IDFM API errors."""


class IdfmAuthError(IdfmApiError):
    """Raised on invalid IDFM API key."""


class IdfmApiClient:
    """Async IDFM OpenData + PRIM client with quota-safe caching and request coalescing."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        tz_name: str = DEFAULT_TIMEZONE,
    ) -> None:
        self._session = session
        self._api_key = api_key.strip()
        self._tz_name = tz_name
        self._line_meta: dict[str, dict[str, str]] = dict(DEFAULT_LINE_META)
        self._line_meta_fetched_at: float = 0.0
        self._siri_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._raw_schedule_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._journey_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._route_discovery_cache: dict[str, tuple[float, set[str]]] = {}
        self._opendata_poles_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._in_flight: dict[str, asyncio.Future[Any]] = {}
        self.rate_limits: dict[str, Any] = {
            "siri_remaining": None,
            "siri_blocked_until": None,
            "navitia_remaining": None,
            "navitia_blocked_until": None,
        }

    def _now_ts(self) -> float:
        return datetime.now(timezone.utc).timestamp()

    def _effective_ttl(self, base_seconds: int) -> int:
        local = datetime.now(ZoneInfo(self._tz_name))
        overnight = (
            (local.hour == 0 and local.minute >= 30)
            or (1 <= local.hour < 5)
            or (local.hour == 5 and local.minute < 30)
        )
        return max(base_seconds, OVERNIGHT_MIN_TTL_SECONDS) if overnight else base_seconds

    def _record_rate_limit(self, bucket: str, res: aiohttp.ClientResponse) -> None:
        rem = res.headers.get("x-ratelimit-remaining-day") or res.headers.get("ratelimit-remaining")
        if rem is not None:
            try:
                self.rate_limits[f"{bucket}_remaining"] = int(rem)
            except ValueError:
                pass
        if res.status == 429:
            retry_raw = res.headers.get("retry-after") or res.headers.get("ratelimit-reset") or "300"
            try:
                retry_sec = max(60, min(int(retry_raw), 21600))
            except ValueError:
                retry_sec = 300
            self.rate_limits[f"{bucket}_remaining"] = 0
            self.rate_limits[f"{bucket}_blocked_until"] = self._now_ts() + retry_sec

    def _is_blocked(self, bucket: str) -> bool:
        until = self.rate_limits.get(f"{bucket}_blocked_until")
        return bool(until and self._now_ts() < until)

    async def _coalesce(self, key: str, coro_factory: Any) -> Any:
        existing = self._in_flight.get(key)
        if existing is not None:
            return await existing
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._in_flight[key] = fut
        try:
            result = await coro_factory()
            fut.set_result(result)
            return result
        except Exception as err:
            fut.set_exception(err)
            raise
        finally:
            self._in_flight.pop(key, None)

    # ------------------------------------------------------------------
    # IDFM Open Data (free, no API key, 0 PRIM quota)
    # ------------------------------------------------------------------

    async def async_find_nearby_bus_stops(
        self, lat: float, lon: float, radius_m: int = 800
    ) -> list[dict[str, Any]]:
        """Find nearby bus stop points around (lat, lon) via IDFM Open Data."""
        where = f'within_distance(pointgeo, geom\'POINT({lon} {lat})\', {int(radius_m)}m) AND mode="Bus"'
        url = f"{IDFM_OPENDATA_BASE}/arrets-lignes/records?where={quote(where)}&limit=100"
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as res:
            if res.status != 200:
                raise IdfmApiError(f"IDFM OpenData HTTP {res.status}")
            data = await res.json()

        grouped: dict[str, dict[str, Any]] = {}
        for row in data.get("results") or []:
            stop_id = str(row.get("stop_id") or "")
            num_id = extract_numeric_stop_id(stop_id)
            if not num_id:
                continue
            stop_lat = float(row.get("stop_lat") or 0)
            stop_lon = float(row.get("stop_lon") or 0)
            dist = haversine_m(lat, lon, stop_lat, stop_lon) if stop_lat and stop_lon else 0
            line_name = str(row.get("shortname") or row.get("route_long_name") or "").strip()

            if num_id not in grouped:
                grouped[num_id] = {
                    "id": num_id,
                    "name": row.get("stop_name") or f"Stop {num_id}",
                    "commune": row.get("nom_commune") or "",
                    "monitoring_ref": f"STIF:StopPoint:Q:{num_id}:",
                    "lat": stop_lat,
                    "lon": stop_lon,
                    "distance_m": dist,
                    "lines": [],
                }
            if line_name and line_name not in grouped[num_id]["lines"]:
                grouped[num_id]["lines"].append(line_name)

        ordered_poles = sorted(grouped.values(), key=lambda s: (s["distance_m"], s["name"]))
        return merge_logical_bus_stops(ordered_poles)

    async def async_ensure_line_metadata(self, line_ids: list[str]) -> dict[str, dict[str, str]]:
        """Fetch official line names & hex colors from IDFM Open Data (free, 0 PRIM quota)."""
        missing = sorted({lid.upper() for lid in line_ids if lid and lid.upper() not in self._line_meta})
        if not missing:
            return self._line_meta
        where = " OR ".join(f'id_line="{lid}"' for lid in missing[:30])
        url = f"{IDFM_OPENDATA_BASE}/referentiel-des-lignes/records?where={quote(where)}&limit=50"
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as res:
                if res.status == 200:
                    payload = await res.json()
                    self._line_meta.update(parse_line_metadata_records(payload))
                    self._line_meta_fetched_at = self._now_ts()
        except Exception:
            pass
        return self._line_meta

    async def _async_query_nearby_bus_arrets(
        self, lat: float, lon: float, radius_m: int = 350
    ) -> list[dict[str, Any]]:
        """Query IDFM Open Data 'arrets' for bus poles near (lat, lon) (0 PRIM quota, 24h cache)."""
        if not (lat and lon):
            return []
        cache_key = f"odarrets::{lat:.5f}::{lon:.5f}::{int(radius_m)}"
        cached = self._opendata_poles_cache.get(cache_key)
        if cached and (self._now_ts() - cached[0]) < ROUTE_DISCOVERY_TTL_SECONDS:
            return cached[1]

        where = f'within_distance(arrgeopoint, geom\'POINT({lon} {lat})\', {int(radius_m)}m) AND arrtype="bus"'
        url = f"{IDFM_OPENDATA_BASE}/arrets/records?where={quote(where)}&limit=50"
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as res:
                if res.status != 200:
                    return cached[1] if cached else []
                data = await res.json()
            rows = list(data.get("results") or [])
            self._opendata_poles_cache[cache_key] = (self._now_ts(), rows)
            return rows
        except Exception:
            return cached[1] if cached else []

    async def async_enrich_bus_stop_poles(
        self, bus_cfgs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Ensure each logical bus stop includes all opposite-side physical poles from IDFM Open Data."""
        enriched: list[dict[str, Any]] = []
        for cfg in bus_cfgs or []:
            lat = float(cfg.get("lat") or 0.0)
            lon = float(cfg.get("lon") or 0.0)
            target_norm = normalize_text(cfg.get("name"))
            poles = list(dict.fromkeys([str(p) for p in (cfg.get("pole_ids") or [cfg["id"]]) if p]))
            zda_id = cfg.get("zda_id")

            if lat and lon and target_norm:
                rows = await self._async_query_nearby_bus_arrets(lat, lon, 350)
                for row in rows:
                    if normalize_text(row.get("arrname")) != target_norm:
                        continue
                    arrid = extract_numeric_stop_id(str(row.get("arrid") or ""))
                    if arrid and arrid not in poles:
                        poles.append(arrid)
                    if not zda_id and row.get("zdaid"):
                        zda_id = str(row["zdaid"]).strip()

            updated = {**cfg, "pole_ids": poles}
            if zda_id:
                updated["zda_id"] = zda_id
            enriched.append(updated)
        return enriched

    async def async_get_station_bus_schedules(
        self, rail_cfg: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Fetch full-day bus schedules serving the rail station and its adjacent 'Gare ...' bus terminals."""
        rail_navitia_area = str(rail_cfg.get("navitia_stop_area_id") or "")
        rail_lat = float(rail_cfg.get("lat") or 0.0)
        rail_lon = float(rail_cfg.get("lon") or 0.0)

        combined: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        def _ingest(items: list[dict[str, Any]], allowed_poles: set[str] | None = None) -> None:
            for d in items:
                if allowed_poles and d.get("poleId") and str(d["poleId"]) not in allowed_poles:
                    continue
                k = f"{d.get('vjId') or d.get('id')}|{d.get('poleId') or ''}|{d.get('expectedTime')}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    combined.append(d)

        if rail_navitia_area:
            _, area_bus_deps = await self.async_get_schedule_bundle(
                rail_navitia_area, is_area=True, mode="bus"
            )
            _ingest(area_bus_deps)

        # Discover adjacent 'Gare ...' bus terminal poles (e.g. 'Gare Routiere') via free Open Data
        station_bus_poles: set[str] = set()
        if rail_lat and rail_lon:
            rows = await self._async_query_nearby_bus_arrets(rail_lat, rail_lon, 400)
            gare_poles: set[str] = set()
            very_close_poles: set[str] = set()
            for row in rows:
                arrid = extract_numeric_stop_id(str(row.get("arrid") or ""))
                if not arrid:
                    continue
                name_words = set(normalize_text(row.get("arrname")).split())
                geo = row.get("arrgeopoint") or {}
                rlat = float(geo.get("lat") or 0.0)
                rlon = float(geo.get("lon") or 0.0)
                dist = haversine_m(rail_lat, rail_lon, rlat, rlon) if (rlat and rlon) else 999
                if "gare" in name_words:
                    gare_poles.add(arrid)
                elif dist <= 180:
                    very_close_poles.add(arrid)
            station_bus_poles = gare_poles or very_close_poles

        covered_poles = {str(d.get("poleId")) for d in combined if d.get("poleId")}
        missing_poles = station_bus_poles - covered_poles

        if rail_lat and rail_lon and (not combined or missing_poles):
            _, coord_deps = await self.async_get_coord_schedule_bundle(
                rail_lat, rail_lon, distance_m=400, mode="bus"
            )
            _ingest(coord_deps, allowed_poles=station_bus_poles or None)

        combined.sort(key=lambda d: d["expectedTime"])
        return combined

    async def async_get_coord_schedule_bundle(
        self,
        lat: float,
        lon: float,
        distance_m: int = 400,
        mode: str = "bus",
    ) -> tuple[dict[str, datetime], list[dict[str, Any]]]:
        """Fetch full-day stop_schedules around coordinates in 1 single 6h-cached Navitia call."""
        now = datetime.now(timezone.utc)
        _, service_end, service_date_key = get_service_day_window(
            now, self._tz_name, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        raw_key = f"sched_coord::{lat:.5f}::{lon:.5f}::{int(distance_m)}::{service_date_key}"
        cached_raw = self._raw_schedule_cache.get(raw_key)
        if cached_raw and (self._now_ts() - cached_raw[0]) < BUS_SCHEDULE_TTL_SECONDS:
            return parse_navitia_schedule_bundle(cached_raw[1], self._tz_name, mode)

        if self._is_blocked("navitia"):
            if cached_raw:
                return parse_navitia_schedule_bundle(cached_raw[1], self._tz_name, mode)
            return ({}, [])

        async def _fetch_raw() -> dict[str, Any] | None:
            from_dt = format_navitia_datetime(now, self._tz_name)
            duration_sec = max(3600, int((service_end - now).total_seconds()))
            coord_str = f"{lon};{lat}"
            url = (
                f"{IDFM_PRIM_BASE}/v2/navitia/coords/{quote(coord_str)}/stop_schedules"
                f"?distance={int(distance_m)}&from_datetime={from_dt}&duration={duration_sec}&items_per_schedule=200"
            )
            headers = {"apikey": self._api_key, "Accept": "application/json"}
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=14)) as res:
                    self._record_rate_limit("navitia", res)
                    if res.status != 200:
                        return cached_raw[1] if cached_raw else None
                    payload = await res.json()
                self._raw_schedule_cache[raw_key] = (self._now_ts(), payload)
                return payload
            except Exception:
                return cached_raw[1] if cached_raw else None

        payload = await self._coalesce(raw_key, _fetch_raw)
        if not payload:
            return ({}, [])
        return parse_navitia_schedule_bundle(payload, self._tz_name, mode)

    async def async_find_nearby_rail_stations(
        self, lat: float, lon: float, radius_m: int = 5000
    ) -> list[dict[str, Any]]:
        """Find nearby rail stations around (lat, lon) via IDFM Open Data."""
        where = f'within_distance(arrgeopoint, geom\'POINT({lon} {lat})\', {int(radius_m)}m) AND arrtype="rail"'
        url = f"{IDFM_OPENDATA_BASE}/arrets/records?where={quote(where)}&limit=50"
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as res:
            if res.status != 200:
                raise IdfmApiError(f"IDFM OpenData HTTP {res.status}")
            data = await res.json()

        by_zda: dict[str, dict[str, Any]] = {}
        for row in data.get("results") or []:
            zda = str(row.get("zdaid") or "").strip()
            if not zda:
                continue
            geo = row.get("arrgeopoint") or {}
            s_lat = float(geo.get("lat") or 0)
            s_lon = float(geo.get("lon") or 0)
            dist = haversine_m(lat, lon, s_lat, s_lon) if s_lat and s_lon else 0
            if zda not in by_zda or dist < by_zda[zda]["distance_m"]:
                by_zda[zda] = {
                    "zda_id": zda,
                    "name": row.get("arrname") or row.get("arrtown") or f"Gare {zda}",
                    "commune": row.get("arrtown") or "",
                    "monitoring_ref": f"STIF:StopArea:SP:{zda}:",
                    "lat": s_lat,
                    "lon": s_lon,
                    "distance_m": dist,
                }

        return sorted(by_zda.values(), key=lambda s: s["distance_m"])

    # ------------------------------------------------------------------
    # IDFM PRIM (uses API key)
    # ------------------------------------------------------------------

    async def async_validate_api_key(self) -> bool:
        """Validate the PRIM API key with a single lightweight Navitia places query."""
        url = f"{IDFM_PRIM_BASE}/v2/navitia/places?q=Gare&type[]=stop_area"
        headers = {"apikey": self._api_key, "Accept": "application/json"}
        async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as res:
            self._record_rate_limit("navitia", res)
            if res.status in (401, 403):
                raise IdfmAuthError("Invalid IDFM PRIM API key")
            if res.status == 429:
                # Key is valid, just rate-limited today
                return True
            if res.status >= 400:
                raise IdfmApiError(f"IDFM PRIM HTTP {res.status}")
            return True

    async def async_search_navitia_stop_areas(self, query: str) -> list[dict[str, str]]:
        """Search PRIM Navitia stop_areas by name (used during config flow)."""
        url = f"{IDFM_PRIM_BASE}/v2/navitia/places?q={quote(query)}&type[]=stop_area"
        headers = {"apikey": self._api_key, "Accept": "application/json"}
        async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as res:
            self._record_rate_limit("navitia", res)
            if res.status != 200:
                return []
            data = await res.json()
        out: list[dict[str, str]] = []
        for place in (data.get("places") or [])[:10]:
            sa = place.get("stop_area") or {}
            if sa.get("id") and sa.get("name"):
                label = place.get("name") or sa["name"]
                out.append({"id": sa["id"], "name": label})
        return out

    async def async_estimate_walk_minutes(
        self, home_lat: float, home_lon: float, stop_lat: float, stop_lon: float
    ) -> int:
        """Estimate pedestrian walking minutes via OpenStreetMap FOSSGIS foot router (0 PRIM quota)."""
        dist = haversine_m(home_lat, home_lon, stop_lat, stop_lon)
        fallback = estimate_walk_minutes_fallback(dist)
        if not (home_lat and home_lon and stop_lat and stop_lon):
            return fallback
        # FOSSGIS 'routed-foot' uses an actual pedestrian footpath graph (~4.5 km/h),
        # unlike router.project-osrm.org which runs a car profile even on /route/v1/foot/.
        url = (
            f"https://routing.openstreetmap.de/routed-foot/route/v1/driving/"
            f"{home_lon},{home_lat};{stop_lon},{stop_lat}?overview=false"
        )
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as res:
                if res.status != 200:
                    return fallback
                data = await res.json()
            routes = data.get("routes") or []
            if routes:
                return compute_walk_minutes_from_route(
                    routes[0].get("distance"),
                    routes[0].get("duration"),
                    dist,
                )
        except Exception:
            pass
        return fallback

    async def async_estimate_ride_minutes(
        self,
        from_stop_point_id: str,
        to_stop_area_id: str,
        fallback: int = 10,
        pole_ids: list[str] | None = None,
    ) -> int:
        """Estimate direct bus ride duration once during config flow across a stop's poles."""
        candidates = [f"stop_point:IDFM:{pid}" for pid in (pole_ids or []) if pid] or [from_stop_point_id]
        headers = {"apikey": self._api_key, "Accept": "application/json"}
        best_min: int | None = None
        for sp_uri in candidates[:3]:
            url = (
                f"{IDFM_PRIM_BASE}/v2/navitia/journeys"
                f"?from={quote(sp_uri)}&to={quote(to_stop_area_id)}"
                f"&direct_path=none&max_nb_transfers=0&count=3"
            )
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as res:
                    self._record_rate_limit("navitia", res)
                    if res.status != 200:
                        continue
                    data = await res.json()
                for jr in data.get("journeys") or []:
                    pt_secs = [s for s in (jr.get("sections") or []) if s.get("type") == "public_transport"]
                    if len(pt_secs) == 1 and pt_secs[0].get("duration"):
                        mins = max(1, int(round(pt_secs[0]["duration"] / 60.0)))
                        if best_min is None or mins < best_min:
                            best_min = mins
            except Exception:
                continue
        return best_min if best_min is not None else fallback

    async def async_discover_direct_bus_routes(self, from_uri: str, to_uri: str) -> set[str]:
        """Fallback 24h-cached direct bus route discovery via Navitia /journeys."""
        if not from_uri or not to_uri:
            return set()
        cache_key = f"rdisc::{from_uri}::{to_uri}"
        cached = self._route_discovery_cache.get(cache_key)
        if cached and (self._now_ts() - cached[0]) < ROUTE_DISCOVERY_TTL_SECONDS:
            return cached[1]
        if self._is_blocked("navitia"):
            return cached[1] if cached else set()

        async def _fetch() -> set[str]:
            now = datetime.now(timezone.utc)
            service_start, _, _ = get_service_day_window(
                now, self._tz_name, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
            )
            # Query at 08:00 service-day morning if overnight so daytime bus routes are always found
            query_dt = max(now, service_start + timedelta(hours=4))
            dt_str = format_navitia_datetime(query_dt, self._tz_name)
            url = (
                f"{IDFM_PRIM_BASE}/v2/navitia/journeys"
                f"?from={quote(from_uri)}&to={quote(to_uri)}&datetime={dt_str}"
                f"&direct_path=none&max_nb_transfers=0&max_walking_duration_to_pt=240&count=12"
            )
            headers = {"apikey": self._api_key, "Accept": "application/json"}
            found: set[str] = set()
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as res:
                    self._record_rate_limit("navitia", res)
                    if res.status != 200:
                        return cached[1] if cached else set()
                    data = await res.json()
                for jr in data.get("journeys") or []:
                    pt_secs = [s for s in (jr.get("sections") or []) if s.get("type") == "public_transport"]
                    if len(pt_secs) != 1:
                        continue
                    sec = pt_secs[0]
                    info = sec.get("display_informations") or {}
                    code = info.get("code") or info.get("label")
                    direction = info.get("direction")
                    if code and direction:
                        found.add(direction_key(code, direction))
                    for lk in sec.get("links") or []:
                        if isinstance(lk, dict) and lk.get("type") == "route" and lk.get("id"):
                            found.add(str(lk["id"]))
                self._route_discovery_cache[cache_key] = (self._now_ts(), found)
                return found
            except Exception:
                return cached[1] if cached else set()

        return await self._coalesce(cache_key, _fetch)

    async def async_get_schedule_bundle(
        self,
        stop_id: str,
        is_area: bool = False,
        mode: str = "bus",
        pole_id_hint: str | None = None,
    ) -> tuple[dict[str, datetime], list[dict[str, Any]]]:
        """Fetch full-day stop_schedules (6h shared raw cache) returning (last_map, all_departures)."""
        now = datetime.now(timezone.utc)
        _, service_end, service_date_key = get_service_day_window(
            now, self._tz_name, DEFAULT_SERVICE_DAY_CUTOFF_HOUR
        )
        raw_key = f"sched_raw::{stop_id}::{service_date_key}"
        hint = pole_id_hint or (None if (is_area or stop_id.startswith("stop_area:")) else extract_numeric_stop_id(stop_id))
        cached_raw = self._raw_schedule_cache.get(raw_key)
        if cached_raw and (self._now_ts() - cached_raw[0]) < BUS_SCHEDULE_TTL_SECONDS:
            return parse_navitia_schedule_bundle(cached_raw[1], self._tz_name, mode, hint)

        if self._is_blocked("navitia"):
            if cached_raw:
                return parse_navitia_schedule_bundle(cached_raw[1], self._tz_name, mode, hint)
            return ({}, [])

        async def _fetch_raw() -> dict[str, Any] | None:
            from_dt = format_navitia_datetime(now, self._tz_name)
            duration_sec = max(3600, int((service_end - now).total_seconds()))
            resource = (
                f"stop_areas/{quote(stop_id)}"
                if is_area or stop_id.startswith("stop_area:")
                else f"stop_points/{quote(stop_id)}"
            )
            url = (
                f"{IDFM_PRIM_BASE}/v2/navitia/{resource}/stop_schedules"
                f"?from_datetime={from_dt}&duration={duration_sec}&items_per_schedule=200"
            )
            headers = {"apikey": self._api_key, "Accept": "application/json"}
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as res:
                    self._record_rate_limit("navitia", res)
                    if res.status != 200:
                        return cached_raw[1] if cached_raw else None
                    payload = await res.json()
                self._raw_schedule_cache[raw_key] = (self._now_ts(), payload)
                return payload
            except Exception:
                return cached_raw[1] if cached_raw else None

        payload = await self._coalesce(raw_key, _fetch_raw)
        if not payload:
            return ({}, [])
        return parse_navitia_schedule_bundle(payload, self._tz_name, mode, hint)

    async def async_get_siri_departures(
        self,
        monitoring_ref: str,
        mode: str = "train",
        fallback_from_area: str | None = None,
        fallback_to_area: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch live SIRI Lite departures (2m cache, 15m overnight, Navitia fallback on 429)."""
        cache_key = f"siri::{mode}::{monitoring_ref}"
        ttl = self._effective_ttl(TRAIN_SIRI_TTL_SECONDS)
        cached = self._siri_cache.get(cache_key)
        if cached and (self._now_ts() - cached[0]) < ttl:
            return cached[1]

        if self._is_blocked("siri"):
            if cached:
                return cached[1]
            if fallback_from_area and fallback_to_area:
                return await self.async_get_direct_journeys(
                    fallback_from_area, fallback_to_area, RETURN_TRAIN_TTL_SECONDS
                )
            return []

        async def _fetch() -> list[dict[str, Any]]:
            url = f"{IDFM_PRIM_BASE}/stop-monitoring?MonitoringRef={quote(monitoring_ref)}"
            headers = {"apikey": self._api_key, "Accept": "application/json"}
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as res:
                    self._record_rate_limit("siri", res)
                    if res.status == 429:
                        if cached:
                            return cached[1]
                        if fallback_from_area and fallback_to_area:
                            return await self.async_get_direct_journeys(
                                fallback_from_area, fallback_to_area, RETURN_TRAIN_TTL_SECONDS
                            )
                        return []
                    if res.status != 200:
                        return cached[1] if cached else []
                    payload = await res.json()
                visits = parse_siri_stop_monitoring(payload, self._line_meta, mode)
                missing_ids = [v["lineId"] for v in visits if v.get("lineId") and v["lineId"] not in self._line_meta]
                if missing_ids:
                    await self.async_ensure_line_metadata(missing_ids)
                    visits = parse_siri_stop_monitoring(payload, self._line_meta, mode)
                self._siri_cache[cache_key] = (self._now_ts(), visits)
                return visits
            except Exception:
                return cached[1] if cached else []

        return await self._coalesce(cache_key, _fetch)

    async def async_get_direct_journeys(
        self,
        from_area_id: str,
        to_area_id: str,
        base_ttl_seconds: int = RETURN_TRAIN_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        """Fetch direct train journeys between two stop_areas (cached + coalesced)."""
        cache_key = f"jrn::{from_area_id}::{to_area_id}"
        ttl = self._effective_ttl(base_ttl_seconds)
        cached = self._journey_cache.get(cache_key)
        if cached and (self._now_ts() - cached[0]) < ttl:
            return cached[1]

        if self._is_blocked("navitia"):
            return cached[1] if cached else []

        async def _fetch() -> list[dict[str, Any]]:
            now = datetime.now(timezone.utc)
            from_dt = format_navitia_datetime(now, self._tz_name)
            url = (
                f"{IDFM_PRIM_BASE}/v2/navitia/journeys"
                f"?from={quote(from_area_id)}&to={quote(to_area_id)}&datetime={from_dt}&count=12"
            )
            headers = {"apikey": self._api_key, "Accept": "application/json"}
            try:
                async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as res:
                    self._record_rate_limit("navitia", res)
                    if res.status != 200:
                        return cached[1] if cached else []
                    payload = await res.json()
                trips = parse_navitia_direct_journeys(payload, self._tz_name, mode="train")
                self._journey_cache[cache_key] = (self._now_ts(), trips)
                return trips
            except Exception:
                return cached[1] if cached else []

        return await self._coalesce(cache_key, _fetch)
