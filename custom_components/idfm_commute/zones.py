"""Optional Home Assistant Zone creation for configured IDFM stops."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_ensure_stop_zones(
    hass: HomeAssistant,
    bus_stops: list[dict[str, Any]],
    rail_station: dict[str, Any] | None,
    bus_radius_m: int = 60,
    rail_radius_m: int = 100,
) -> int:
    """Create HA storage zones for selected stops if they don't already exist.

    Returns the number of newly created zones. Never raises if HA's zone
    storage collection is unavailable (e.g. YAML-only zone setup).
    """
    zone_data = hass.data.get("zone")
    collection = getattr(zone_data, "storage_collection", None) or (
        zone_data.get("storage_collection") if isinstance(zone_data, dict) else None
    )
    if collection is None or not hasattr(collection, "async_create_item"):
        _LOGGER.debug("HA zone storage collection unavailable; skipping automatic zone creation")
        return 0

    existing_names = {
        str(item.get("name", "")).strip().lower()
        for item in (collection.async_items() if hasattr(collection, "async_items") else [])
    }

    targets: list[dict[str, Any]] = []
    for stop in bus_stops:
        lat, lon = stop.get("lat"), stop.get("lon")
        if lat and lon:
            targets.append(
                {
                    "name": f"Arrêt {stop.get('name', stop.get('id'))}",
                    "latitude": float(lat),
                    "longitude": float(lon),
                    "radius": float(bus_radius_m),
                    "icon": "mdi:bus-stop",
                    "passive": False,
                }
            )

    if rail_station and rail_station.get("lat") and rail_station.get("lon"):
        rail_name = str(rail_station.get("name") or "Gare")
        if not rail_name.lower().startswith("gare"):
            rail_name = f"Gare de {rail_name}"
        targets.append(
            {
                "name": rail_name,
                "latitude": float(rail_station["lat"]),
                "longitude": float(rail_station["lon"]),
                "radius": float(rail_radius_m),
                "icon": "mdi:train",
                "passive": False,
            }
        )

    created = 0
    for item in targets:
        if item["name"].strip().lower() in existing_names:
            continue
        try:
            await collection.async_create_item(item)
            existing_names.add(item["name"].strip().lower())
            created += 1
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not create HA zone '%s': %s", item["name"], err)

    return created
