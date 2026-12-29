"""Service-day windowing, last-of-day detection, and train-bus connection matching."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import unicodedata
from typing import Any
from zoneinfo import ZoneInfo


def normalize_text(value: str | None) -> str:
    """Normalize text for accent- and case-insensitive matching."""
    text = str(value or "")
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return text


def direction_key(line_code: str | None, destination: str | None) -> str:
    """Build a canonical key for line + destination."""
    return f"{normalize_text(line_code)}::{normalize_text(destination)}"


def get_service_day_window(
    now: datetime,
    tz_name: str = "Europe/Paris",
    cutoff_hour: int = 4,
) -> tuple[datetime, datetime, str]:
    """Return (start_dt, end_dt, service_date_key) for the French transit service day (04:00->04:00)."""
    tz = ZoneInfo(tz_name)
    local_now = now.astimezone(tz)
    service_date = local_now.date()
    if local_now.hour < cutoff_hour:
        service_date = service_date - timedelta(days=1)

    start = datetime(
        service_date.year, service_date.month, service_date.day, cutoff_hour, 0, 0, tzinfo=tz
    )
    next_day = service_date + timedelta(days=1)
    end = datetime(
        next_day.year, next_day.month, next_day.day, cutoff_hour, 0, 0, tzinfo=tz
    )
    return start, end, service_date.isoformat()


def parse_navitia_datetime(value: str | None, tz_name: str = "Europe/Paris") -> datetime | None:
    """Parse Navitia YYYYMMDDTHHMMSS local timestamp into an aware datetime."""
    if not value:
        return None
    raw = str(value).strip()
    match = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})$", raw)
    if match:
        y, mo, d, h, mi, s = (int(g) for g in match.groups())
        return datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo(tz_name))
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return dt
    except ValueError:
        return None


def format_navitia_datetime(dt: datetime, tz_name: str = "Europe/Paris") -> str:
    """Format an aware datetime as Navitia YYYYMMDDTHHMMSS in local timezone."""
    local = dt.astimezone(ZoneInfo(tz_name))
    return local.strftime("%Y%m%dT%H%M%S")


def is_ter_train(dep: dict[str, Any]) -> bool:
    """Return True if a departure is a TER train."""
    if not dep or dep.get("status") == "cancelled":
        return False
    code = str(dep.get("lineCode") or "").strip().upper()
    mode = str(dep.get("commercialMode") or "").strip().upper()
    return code == "TER" or "TER" in mode


def annotate_last_departures(
    departures: list[dict[str, Any]],
    schedule_last_map: dict[str, datetime] | None,
    now: datetime,
    tz_name: str = "Europe/Paris",
    cutoff_hour: int = 4,
    tolerance_minutes: int = 15,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Annotate each departure with isLastOfDay and return (departures, warnings)."""
    _, service_end, _ = get_service_day_window(now, tz_name, cutoff_hour)
    tolerance = timedelta(minutes=tolerance_minutes)
    schedule_map = schedule_last_map or {}

    grouped_times: dict[str, list[datetime]] = {}
    for dep in departures:
        if dep.get("status") == "cancelled":
            continue
        dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"), tz_name)
        if not dt or dt >= service_end:
            continue
        key = direction_key(dep.get("lineCode"), dep.get("destination"))
        grouped_times.setdefault(key, []).append(dt)

    annotated: list[dict[str, Any]] = []
    for dep in departures:
        dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"), tz_name)
        if dep.get("status") == "cancelled" or not dt:
            annotated.append({**dep, "isLastOfDay": False, "lastOfDayTime": None})
            continue

        key = direction_key(dep.get("lineCode"), dep.get("destination"))
        wild_key = direction_key(dep.get("lineCode"), "*")
        has_later_live = any(t > dt + timedelta(minutes=1) for t in grouped_times.get(key, []))
        sched_last = schedule_map.get(key) or schedule_map.get(wild_key)

        if sched_last is not None:
            is_last = (not has_later_live) and (dt >= sched_last - tolerance) and (dt <= service_end)
            annotated.append(
                {**dep, "isLastOfDay": is_last, "lastOfDayTime": sched_last.isoformat()}
            )
        else:
            annotated.append({**dep, "isLastOfDay": False, "lastOfDayTime": None})

    seen_first: set[str] = set()
    warnings: list[dict[str, Any]] = []
    for dep in annotated:
        if dep.get("status") == "cancelled":
            continue
        key = direction_key(dep.get("lineCode"), dep.get("destination"))
        if key not in seen_first:
            seen_first.add(key)
            if dep.get("isLastOfDay"):
                warnings.append(
                    {
                        "lineCode": dep.get("lineCode"),
                        "destination": dep.get("destination"),
                        "expectedTime": dep.get("expectedTime") or dep.get("scheduledTime"),
                    }
                )

    return annotated, warnings


def _sort_connections(conn: dict[str, Any]) -> tuple[int, int]:
    is_ter_rank = 0 if conn.get("isTer") else 1
    return (is_ter_rank, int(conn.get("transferMinutes", 999)))


def annotate_outbound_connections(
    bus_stops: list[dict[str, Any]],
    train_station: dict[str, Any] | None,
    min_transfer_minutes: int = 3,
    max_transfer_minutes: int = 15,
    default_ride_minutes: int = 10,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Match outbound buses with all upcoming trains departing within [min, max] after bus arrival."""
    train_deps = list((train_station or {}).get("departures") or [])
    active_trains = []
    for t in train_deps:
        if t.get("status") == "cancelled":
            continue
        dt = parse_navitia_datetime(t.get("expectedTime") or t.get("scheduledTime"))
        if dt:
            active_trains.append((t, is_ter_train(t), dt))
    active_trains.sort(key=lambda item: item[2])

    matched_train_buses: dict[str, list[dict[str, Any]]] = {}
    updated_stops: list[dict[str, Any]] = []

    for stop in bus_stops:
        ride_min = stop.get("rideMinutesToStation")
        if not isinstance(ride_min, (int, float)) or ride_min < 0:
            ride_min = default_ride_minutes
        ride_min = int(round(ride_min))

        updated_deps: list[dict[str, Any]] = []
        for dep in stop.get("departures") or []:
            bus_dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"))
            if dep.get("status") == "cancelled" or not bus_dt:
                updated_deps.append({**dep, "terConnection": None, "trainConnections": []})
                continue

            est_arr = bus_dt + timedelta(minutes=ride_min)
            matches: list[dict[str, Any]] = []
            for tr_dep, tr_is_ter, tr_dt in active_trains:
                transfer_min = (tr_dt - est_arr).total_seconds() / 60.0
                if min_transfer_minutes <= transfer_min <= max_transfer_minutes:
                    rounded = int(round(transfer_min))
                    matches.append(
                        {
                            "trainId": tr_dep["id"],
                            "trainLineCode": tr_dep.get("lineCode"),
                            "trainLineColor": tr_dep.get("lineColor"),
                            "trainLineTextColor": tr_dep.get("lineTextColor"),
                            "isTer": tr_is_ter,
                            "trainTime": tr_dep.get("expectedTime") or tr_dep.get("scheduledTime"),
                            "trainDestination": tr_dep.get("destination"),
                            "estimatedBusArrival": est_arr.isoformat(),
                            "rideMinutes": ride_min,
                            "transferMinutes": rounded,
                            "tight": transfer_min < 5.0,
                        }
                    )
                    matched_train_buses.setdefault(tr_dep["id"], []).append(
                        {
                            "stopId": stop.get("id"),
                            "stopName": stop.get("name"),
                            "lineCode": dep.get("lineCode"),
                            "expectedTime": dep.get("expectedTime") or dep.get("scheduledTime"),
                            "estimatedBusArrival": est_arr.isoformat(),
                            "transferMinutes": rounded,
                            "tight": transfer_min < 5.0,
                        }
                    )

            matches.sort(key=_sort_connections)
            ter_match = next((m for m in matches if m["isTer"]), None)
            updated_deps.append(
                {
                    **dep,
                    "arrivalTime": dep.get("arrivalTime") or est_arr.isoformat(),
                    "durationMinutes": dep.get("durationMinutes") or ride_min,
                    "terConnection": ter_match,
                    "trainConnections": matches,
                }
            )

        stop_train_conns = [
            {
                "lineCode": d.get("lineCode"),
                "expectedTime": d.get("expectedTime") or d.get("scheduledTime"),
                "arrivalTime": d.get("arrivalTime"),
                "isLastOfDay": bool(d.get("isLastOfDay")),
                "trains": d["trainConnections"],
            }
            for d in updated_deps
            if d.get("trainConnections")
        ]
        next_ter = next(
            (b for b in stop_train_conns if any(c.get("isTer") for c in b["trains"])),
            None,
        )
        updated_stops.append(
            {
                **stop,
                "rideMinutesToStation": ride_min,
                "departures": updated_deps,
                "trainConnections": stop_train_conns,
                "nextTrainConnection": stop_train_conns[0] if stop_train_conns else None,
                "nextTerConnection": next_ter,
            }
        )

    updated_train = train_station
    if train_station is not None:
        updated_train_deps = []
        for dep in train_deps:
            buses = matched_train_buses.get(dep.get("id", ""), [])
            updated_train_deps.append(
                {**dep, "connectedBusCount": len(buses), "busConnections": buses}
            )
        station_bus_conns = [
            {
                "lineCode": d.get("lineCode"),
                "expectedTime": d.get("expectedTime") or d.get("scheduledTime"),
                "arrivalTime": d.get("arrivalTime"),
                "isLastOfDay": bool(d.get("isLastOfDay")),
                "buses": d["busConnections"],
            }
            for d in updated_train_deps
            if d.get("busConnections")
        ]
        updated_train = {
            **train_station,
            "departures": updated_train_deps,
            "busConnections": station_bus_conns,
            "nextBusConnection": station_bus_conns[0] if station_bus_conns else None,
        }

    return updated_stops, updated_train


def annotate_return_connections(
    train_station: dict[str, Any] | None,
    bus_stops: list[dict[str, Any]],
    min_transfer_minutes: int = 3,
    max_transfer_minutes: int = 15,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Match arriving return trains with buses departing within [min, max] after train arrival."""
    train_deps = list((train_station or {}).get("departures") or [])
    arriving_trains = []
    for t in train_deps:
        if t.get("status") == "cancelled" or not t.get("arrivalTime"):
            continue
        arr_dt = parse_navitia_datetime(t.get("arrivalTime"))
        if arr_dt:
            arriving_trains.append((t, is_ter_train(t), arr_dt))
    arriving_trains.sort(key=lambda item: item[2])

    matched_train_buses: dict[str, list[dict[str, Any]]] = {}
    updated_stops: list[dict[str, Any]] = []

    for stop in bus_stops:
        updated_deps: list[dict[str, Any]] = []
        for dep in stop.get("departures") or []:
            bus_dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"))
            if dep.get("status") == "cancelled" or not bus_dt:
                updated_deps.append({**dep, "trainConnection": None, "trainConnections": []})
                continue

            matches: list[dict[str, Any]] = []
            for tr_dep, tr_is_ter, arr_dt in arriving_trains:
                transfer_min = (bus_dt - arr_dt).total_seconds() / 60.0
                if min_transfer_minutes <= transfer_min <= max_transfer_minutes:
                    rounded = int(round(transfer_min))
                    matches.append(
                        {
                            "trainId": tr_dep["id"],
                            "trainLineCode": tr_dep.get("lineCode"),
                            "trainLineColor": tr_dep.get("lineColor"),
                            "trainLineTextColor": tr_dep.get("lineTextColor"),
                            "isTer": tr_is_ter,
                            "trainDepartureTime": tr_dep.get("expectedTime") or tr_dep.get("scheduledTime"),
                            "trainArrivalTime": tr_dep.get("arrivalTime"),
                            "transferMinutes": rounded,
                            "tight": transfer_min < 5.0,
                        }
                    )
                    matched_train_buses.setdefault(tr_dep["id"], []).append(
                        {
                            "stopId": stop.get("id"),
                            "stopName": stop.get("name"),
                            "lineCode": dep.get("lineCode"),
                            "expectedTime": dep.get("expectedTime") or dep.get("scheduledTime"),
                            "arrivalTime": dep.get("arrivalTime"),
                            "transferMinutes": rounded,
                            "tight": transfer_min < 5.0,
                        }
                    )

            matches.sort(key=_sort_connections)
            updated_deps.append(
                {
                    **dep,
                    "trainConnection": matches[0] if matches else None,
                    "trainConnections": matches,
                }
            )

        stop_train_conns = [
            {
                "lineCode": d.get("lineCode"),
                "expectedTime": d.get("expectedTime") or d.get("scheduledTime"),
                "arrivalTime": d.get("arrivalTime"),
                "isLastOfDay": bool(d.get("isLastOfDay")),
                "trains": d["trainConnections"],
            }
            for d in updated_deps
            if d.get("trainConnections")
        ]
        updated_stops.append(
            {
                **stop,
                "departures": updated_deps,
                "trainConnections": stop_train_conns,
                "nextTrainConnection": stop_train_conns[0] if stop_train_conns else None,
            }
        )

    updated_train = train_station
    if train_station is not None:
        updated_train_deps = []
        for dep in train_deps:
            buses = matched_train_buses.get(dep.get("id", ""), [])
            updated_train_deps.append(
                {**dep, "connectedBusCount": len(buses), "busConnections": buses}
            )
        station_bus_conns = [
            {
                "lineCode": d.get("lineCode"),
                "expectedTime": d.get("expectedTime") or d.get("scheduledTime"),
                "arrivalTime": d.get("arrivalTime"),
                "isLastOfDay": bool(d.get("isLastOfDay")),
                "buses": d["busConnections"],
            }
            for d in updated_train_deps
            if d.get("busConnections")
        ]
        updated_train = {
            **train_station,
            "departures": updated_train_deps,
            "busConnections": station_bus_conns,
            "nextBusConnection": station_bus_conns[0] if station_bus_conns else None,
        }

    return updated_train, updated_stops
