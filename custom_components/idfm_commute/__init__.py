"""The IDFM Commute integration."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import IdfmApiClient
from .connections import merge_logical_bus_stops
from .const import (
    CARD_URL_PATH,
    CONF_API_KEY,
    CONF_BUS_STOPS,
    CONF_CREATE_ZONES,
    CONF_RAIL_STATION,
    CONF_ZONE_RADIUS,
    DEFAULT_ZONE_RADIUS,
    DOMAIN,
    PLATFORMS,
    VERSION,
)
from .coordinator import IdfmCommuteCoordinator
from .zones import async_ensure_stop_zones

_LOGGER = logging.getLogger(__name__)


def _get_lovelace_data(hass: HomeAssistant) -> Any:
    """Retrieve LovelaceData from hass.data across HassKey and legacy string keys."""
    try:
        from homeassistant.components.lovelace import LOVELACE_DATA

        data = hass.data.get(LOVELACE_DATA)
        if data is not None:
            return data
    except ImportError:
        pass

    data = hass.data.get("lovelace")
    if data is not None:
        return data

    for key, val in hass.data.items():
        if getattr(key, "value", None) == "lovelace" or str(key) == "lovelace":
            return val
    return None


async def _async_sync_lovelace_resource(hass: HomeAssistant, versioned_url: str) -> None:
    """Automatically register or update the bundled card in Lovelace storage resources."""
    lovelace_data = _get_lovelace_data(hass)
    if lovelace_data is None:
        return
    resources = getattr(lovelace_data, "resources", None)
    if resources is None or not hasattr(resources, "async_create_item"):
        return
    try:
        if hasattr(resources, "async_get_info"):
            await resources.async_get_info()
        items = list(resources.async_items() or [])
        matching = [
            item
            for item in items
            if str(item.get("url") or "").split("?")[0] == CARD_URL_PATH
        ]
        if not matching:
            await resources.async_create_item({"res_type": "module", "url": versioned_url})
            _LOGGER.info("Registered IDFM Commute Lovelace card resource: %s", versioned_url)
        else:
            primary = matching[0]
            if primary.get("url") != versioned_url and hasattr(resources, "async_update_item"):
                await resources.async_update_item(
                    primary["id"], {"res_type": "module", "url": versioned_url}
                )
                _LOGGER.info("Updated IDFM Commute Lovelace card resource to %s", versioned_url)
            if len(matching) > 1 and hasattr(resources, "async_delete_item"):
                for dup in matching[1:]:
                    if dup.get("id"):
                        await resources.async_delete_item(dup["id"])
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Could not auto-register Lovelace storage resource: %s", err)


async def _async_register_frontend_card(hass: HomeAssistant) -> None:
    """Serve and automatically register the bundled Lovelace custom card JS module."""
    versioned_url = f"{CARD_URL_PATH}?v={VERSION}"
    if not hass.data[DOMAIN].get("_card_registered"):
        card_path = Path(__file__).parent / "frontend" / "idfm-commute-card.js"
        if not card_path.exists():
            return
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL_PATH, str(card_path), cache_headers=False)]
        )
        add_extra_js_url(hass, versioned_url)
        hass.data[DOMAIN]["_card_registered"] = True

    if _get_lovelace_data(hass) is not None:
        await _async_sync_lovelace_resource(hass, versioned_url)
    elif not hass.is_running:
        async def _on_started(_event: Event) -> None:
            await _async_sync_lovelace_resource(hass, versioned_url)

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up IDFM Commute from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    await _async_register_frontend_card(hass)

    # Automatically merge opposite-side street poles and migrate pre-v0.2.2 car-speed walk_minutes
    raw_buses = entry.data.get(CONF_BUS_STOPS) or []
    merged_buses = merge_logical_bus_stops(raw_buses)
    home_lat = float(hass.config.latitude or 0.0)
    home_lon = float(hass.config.longitude or 0.0)
    home_tag = f"{home_lat:.5f},{home_lon:.5f}"

    if home_lat and home_lon and any(b.get("walk_home_coord") != home_tag for b in merged_buses):
        client = IdfmApiClient(async_get_clientsession(hass), entry.data.get(CONF_API_KEY, ""))
        recomputed = []
        for b in merged_buses:
            if b.get("walk_home_coord") == home_tag and isinstance(b.get("walk_minutes"), int):
                recomputed.append(b)
                continue
            walk = await client.async_estimate_walk_minutes(
                home_lat, home_lon, float(b.get("lat") or 0.0), float(b.get("lon") or 0.0)
            )
            recomputed.append({**b, "walk_minutes": walk, "walk_home_coord": home_tag})
        merged_buses = recomputed

    if merged_buses != raw_buses:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BUS_STOPS: merged_buses},
        )

    if entry.data.get(CONF_CREATE_ZONES):
        await async_ensure_stop_zones(
            hass,
            entry.data.get(CONF_BUS_STOPS) or [],
            entry.data.get(CONF_RAIL_STATION),
            bus_radius_m=int(entry.data.get(CONF_ZONE_RADIUS, DEFAULT_ZONE_RADIUS)),
        )

    coordinator = IdfmCommuteCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
