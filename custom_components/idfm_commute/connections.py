"""Service-day windowing, pole merging, direction filtering, last-of-day, and train-bus matching."""

from __future__ import annotations

from datetime import datetime, timedelta
import math
import re
from statistics import median
import unicodedata
from typing import Any
from zoneinfo import ZoneInfo


def normalize_text(value: str | None) -> str:
    """Normalize text for accent- and case-insensitive matching (stripping trailing commune parens)."""
    text = str(value or "")
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return text


def direction_key(line_code: str | None, destination: str | None) -> str:
    """Build a canonical key for line + destination."""
    return f"{normalize_text(line_code)}::{normalize_text(destination)}"


def _approx_distance_m(lat1: float | None, lon1: float | None, lat2: float | None, lon2: float | None) -> float:
    if not (lat1 and lon1 and lat2 and lon2):
        return 0.0
    r = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def merge_logical_bus_stops(bus_stops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge opposite-side physical StopPoint poles with the same stop name into one logical stop."""
    merged: list[dict[str, Any]] = []

    for raw in bus_stops or []:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        stop_id = str(raw["id"]).strip()
        raw_poles = [str(p).strip() for p in (raw.get("pole_ids") or []) if str(p).strip()]
        pole_ids = list(dict.fromkeys([stop_id, *raw_poles]))
        norm_name = normalize_text(raw.get("name"))
        norm_commune = normalize_text(raw.get("commune"))

        target: dict[str, Any] | None = None
        for existing in merged:
            if normalize_text(existing.get("name")) != norm_name:
                continue
            ex_commune = normalize_text(existing.get("commune"))
            same_commune = (not norm_commune or not ex_commune or norm_commune == ex_commune)
            close_by = _approx_distance_m(
                existing.get("lat"), existing.get("lon"), raw.get("lat"), raw.get("lon")
            ) <= 350.0
            if same_commune and close_by:
                target = existing
                break

        if target is None:
            entry = {
                **raw,
                "id": stop_id,
                "pole_ids": pole_ids,
                "lines": list(dict.fromkeys(raw.get("lines") or [])),
            }
            merged.append(entry)
        else:
            for pid in pole_ids:
                if pid not in target["pole_ids"]:
                    target["pole_ids"].append(pid)
            for line in raw.get("lines") or []:
                if line and line not in target["lines"]:
                    target["lines"].append(line)
            raw_dist = raw.get("distance_m")
            tgt_dist = target.get("distance_m")
            if isinstance(raw_dist, (int, float)) and (
                not isinstance(tgt_dist, (int, float)) or raw_dist < tgt_dist
            ):
                target["distance_m"] = raw_dist
                if raw.get("lat") and raw.get("lon"):
                    target["lat"] = raw["lat"]
                    target["lon"] = raw["lon"]
            for opt_key in ("walk_minutes", "ride_minutes"):
                if isinstance(raw.get(opt_key), (int, float)) and not isinstance(
                    target.get(opt_key), (int, float)
                ):
                    target[opt_key] = raw[opt_key]

    return merged


def build_last_departure_map(
    departures: list[dict[str, Any]],
    tz_name: str = "Europe/Paris",
) -> dict[str, datetime]:
    """Compute last scheduled departure map (per line+direction and line wildcard) from departures."""
    last_map: dict[str, datetime] = {}
    for dep in departures:
        if dep.get("status") == "cancelled":
            continue
        dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"), tz_name)
        if not dt or not dep.get("lineCode"):
            continue
        exact_k = direction_key(dep.get("lineCode"), dep.get("destination"))
        wild_k = direction_key(dep.get("lineCode"), "*")
        if exact_k not in last_map or dt > last_map[exact_k]:
            last_map[exact_k] = dt
        if wild_k not in last_map or dt > last_map[wild_k]:
            last_map[wild_k] = dt
    return last_map


def _station_tokens(rail_name: str | None, rail_commune: str | None) -> set[str]:
    stop_words = {"gare", "rer", "sncf", "train", "station", "saint", "sainte", "sur", "les", "des", "aux"}
    raw = f"{normalize_text(rail_name)} {normalize_text(rail_commune)}".split()
    return {tok for tok in raw if len(tok) >= 3 and tok not in stop_words}


def _is_station_terminus(
    dep: dict[str, Any],
    rail_navitia_area: str,
    rail_tokens: set[str],
    station_line_codes: set[str],
) -> bool:
    """Return True when a bus route's final terminus is the selected rail station."""
    if rail_navitia_area and dep.get("routeDestAreaId") == rail_navitia_area:
        return True
    dest_norm = normalize_text(dep.get("destination"))
    words = set(dest_norm.split())
    if "gare" in words:
        if not rail_tokens or any(tok in dest_norm for tok in rail_tokens):
            return True
        if str(dep.get("lineCode") or "").upper() in station_line_codes:
            return True
    return False


def classify_bus_stop_directions(
    stop_cfg: dict[str, Any],
    pole_departures: list[dict[str, Any]],
    station_bus_departures: list[dict[str, Any]],
    rail_cfg: dict[str, Any],
    default_ride_minutes: int = 10,
    confirmed_outbound_keys: set[str] | None = None,
    confirmed_return_keys: set[str] | None = None,
    tz_name: str = "Europe/Paris",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter full-day departures into (outbound_to_station, return_from_station) for one logical stop.

    Uses 2-tier topological matching (0 hardcoded names):
      1. Exact vehicle_journey timestamp ordering between stop poles and station bus schedules:
         - t_pole < t_station -> outbound (Stop -> Station), with exact arrivalTime = t_station
         - t_station < t_pole -> return (Station -> Stop), rejected from outbound and matched to return
      2. Terminus matching (routeDestAreaId / destination name / optional Navitia journey route keys)
         for routes that terminate at the station (outbound) or terminate at the home stop (return).
    """
    rail_navitia_area = str(rail_cfg.get("navitia_stop_area_id") or "")
    rail_tokens = _station_tokens(rail_cfg.get("name"), rail_cfg.get("commune"))

    station_vj_times: dict[str, list[datetime]] = {}
    station_line_codes: set[str] = set()
    for sdep in station_bus_departures or []:
        if sdep.get("lineCode"):
            station_line_codes.add(str(sdep["lineCode"]).upper())
        vj = sdep.get("vjId")
        dt = parse_navitia_datetime(sdep.get("expectedTime") or sdep.get("scheduledTime"), tz_name)
        if vj and dt:
            station_vj_times.setdefault(vj, []).append(dt)

    stop_area_ids = {
        str(d["stopAreaId"])
        for d in pole_departures or []
        if d.get("stopAreaId")
    }
    if stop_cfg.get("stop_area_id"):
        stop_area_ids.add(str(stop_cfg["stop_area_id"]))
    stop_norm_name = normalize_text(stop_cfg.get("name"))

    def _sig(dep: dict[str, Any]) -> str:
        pole = str(dep.get("poleId") or "")
        rk = str(dep.get("routeId") or direction_key(dep.get("lineCode"), dep.get("destination")))
        return f"{pole}|{rk}"

    def _rkey(dep: dict[str, Any]) -> str:
        return str(dep.get("routeId") or direction_key(dep.get("lineCode"), dep.get("destination")))

    outbound_sigs: set[str] = set()
    away_sigs: set[str] = set()
    outbound_route_keys: set[str] = set()
    return_route_keys: set[str] = set()
    ride_samples_by_sig: dict[str, list[int]] = {}
    return_ride_samples_by_rkey: dict[str, list[int]] = {}
    outbound_vj_arrival: dict[str, datetime] = {}
    return_vj_arrival: dict[str, datetime] = {}

    max_leg = timedelta(minutes=90)

    # Pass 1: exact vehicle_journey timestamp comparison
    for dep in pole_departures or []:
        dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"), tz_name)
        vj = dep.get("vjId")
        if not dt or not vj or vj not in station_vj_times:
            continue
        sig = _sig(dep)
        rk = _rkey(dep)
        dk = direction_key(dep.get("lineCode"), dep.get("destination"))
        st_times = station_vj_times[vj]
        later = [t for t in st_times if dt < t <= dt + max_leg]
        earlier = [t for t in st_times if dt - max_leg <= t < dt]

        if later and (not earlier or (min(later) - dt) <= (dt - max(earlier))):
            arr_dt = min(later)
            outbound_sigs.add(sig)
            outbound_route_keys.update({rk, dk})
            outbound_vj_arrival[f"{sig}|{vj}"] = arr_dt
            ride_samples_by_sig.setdefault(sig, []).append(
                max(1, int(round((arr_dt - dt).total_seconds() / 60.0)))
            )
        elif earlier:
            dep_st_dt = max(earlier)
            away_sigs.add(sig)
            return_route_keys.update({rk, dk})
            return_vj_arrival[vj] = dt
            return_ride_samples_by_rkey.setdefault(rk, []).append(
                max(1, int(round((dt - dep_st_dt).total_seconds() / 60.0)))
            )
            return_ride_samples_by_rkey.setdefault(dk, []).append(
                max(1, int(round((dt - dep_st_dt).total_seconds() / 60.0)))
            )

    # Pass 2: terminus / journey-discovery matching for routes not already classified as away
    out_hints = confirmed_outbound_keys or set()
    for dep in pole_departures or []:
        sig = _sig(dep)
        if sig in away_sigs or sig in outbound_sigs:
            continue
        rk = _rkey(dep)
        dk = direction_key(dep.get("lineCode"), dep.get("destination"))
        if (
            _is_station_terminus(dep, rail_navitia_area, rail_tokens, station_line_codes)
            or rk in out_hints
            or dk in out_hints
        ):
            outbound_sigs.add(sig)

    base_ride = int(stop_cfg.get("ride_minutes") or default_ride_minutes)
    median_ride_by_sig = {
        s: int(round(median(vals))) for s, vals in ride_samples_by_sig.items() if vals
    }

    # Build deduplicated outbound full-day list
    outbound_full: list[dict[str, Any]] = []
    seen_out: set[str] = set()
    for dep in pole_departures or []:
        sig = _sig(dep)
        if sig not in outbound_sigs or sig in away_sigs:
            continue
        dt = parse_navitia_datetime(dep.get("expectedTime") or dep.get("scheduledTime"), tz_name)
        if not dt:
            continue
        vj = dep.get("vjId")
        dedup_k = vj or f"{dep.get('lineCode')}|{dt.isoformat()}|{normalize_text(dep.get('destination'))}"
        if dedup_k in seen_out:
            continue
        seen_out.add(dedup_k)

        exact_arr = outbound_vj_arrival.get(f"{sig}|{vj}") if vj else None
        if exact_arr is not None:
            ride_min = max(1, int(round((exact_arr - dt).total_seconds() / 60.0)))
            arr_iso = exact_arr.isoformat()
        else:
            ride_min = median_ride_by_sig.get(sig, base_ride)
            arr_iso = (dt + timedelta(minutes=ride_min)).isoformat()

        outbound_full.append(
            {
                **dep,
                "arrivalTime": arr_iso,
                "durationMinutes": ride_min,
            }
        )
    outbound_full.sort(key=lambda d: d["expectedTime"])

    # Build deduplicated return full-day list from station_bus_departures
    ret_hints = confirmed_return_keys or set()
    stop_lines = {str(x).upper() for x in (stop_cfg.get("lines") or []) if x}
    pole_lines = {str(d.get("lineCode") or "").upper() for d in (pole_departures or []) if d.get("lineCode")}
    allowed_lines = stop_lines | pole_lines

    median_ret_ride = {
        k: int(round(median(vals))) for k, vals in return_ride_samples_by_rkey.items() if vals
    }

    return_full: list[dict[str, Any]] = []
    seen_ret: set[str] = set()
    for sdep in station_bus_departures or []:
        dt = parse_navitia_datetime(sdep.get("expectedTime") or sdep.get("scheduledTime"), tz_name)
        if not dt:
            continue
        line_up = str(sdep.get("lineCode") or "").upper()
        if allowed_lines and line_up not in allowed_lines:
            continue

        rk = _rkey(sdep)
        dk = direction_key(sdep.get("lineCode"), sdep.get("destination"))
        vj = sdep.get("vjId")

        is_return = False
        if vj and vj in return_vj_arrival:
            is_return = True
        elif rk in return_route_keys or dk in return_route_keys:
            is_return = True
        elif rk in ret_hints or dk in ret_hints:
            is_return = True
        elif rk not in outbound_route_keys and dk not in outbound_route_keys:
            # Check if this station bus terminates at the home stop
            dest_area = str(sdep.get("routeDestAreaId") or "")
            dest_norm = normalize_text(sdep.get("destination"))
            if (dest_area and dest_area in stop_area_ids) or (
                stop_norm_name and len(stop_norm_name) >= 3 and stop_norm_name in dest_norm
            ):
                is_return = True

        if not is_return:
            continue

        dedup_k = vj or f"{sdep.get('lineCode')}|{dt.isoformat()}|{normalize_text(sdep.get('destination'))}"
        if dedup_k in seen_ret:
            continue
        seen_ret.add(dedup_k)

        exact_home_stop_arr = return_vj_arrival.get(vj) if vj else None
        if exact_home_stop_arr is not None:
            ride_min = max(1, int(round((exact_home_stop_arr - dt).total_seconds() / 60.0)))
            arr_dt = exact_home_stop_arr
        else:
            ride_min = median_ret_ride.get(rk) or median_ret_ride.get(dk) or base_ride
            arr_dt = dt + timedelta(minutes=ride_min)

        return_full.append(
            {
                **sdep,
                "arrivalTime": arr_dt.isoformat(),
                "durationMinutes": ride_min,
            }
        )
    return_full.sort(key=lambda d: d["expectedTime"])

    return outbound_full, return_full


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

            exact_arr_dt = parse_navitia_datetime(dep.get("arrivalTime"))
            est_arr = exact_arr_dt or (bus_dt + timedelta(minutes=ride_min))
            eff_ride_min = int(dep.get("durationMinutes") or max(1, round((est_arr - bus_dt).total_seconds() / 60.0)))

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
                            "rideMinutes": eff_ride_min,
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
                    "arrivalTime": est_arr.isoformat(),
                    "durationMinutes": eff_ride_min,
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
