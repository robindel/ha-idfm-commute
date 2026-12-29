"""The IDFM Commute integration."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CARD_URL_PATH,
    CONF_BUS_STOPS,
    CONF_CREATE_ZONES,
    CONF_RAIL_STATION,
    CONF_ZONE_RADIUS,
    DEFAULT_ZONE_RADIUS,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import IdfmCommuteCoordinator
from .zones import async_ensure_stop_zones


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up IDFM Commute from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Serve the bundled Lovelace card JS once
    if not hass.data[DOMAIN].get("_card_registered"):
        card_path = Path(__file__).parent / "frontend" / "idfm-commute-card.js"
        if card_path.exists():
            await hass.http.async_register_static_paths(
                [StaticPathConfig(CARD_URL_PATH, str(card_path), cache_headers=True)]
            )
            hass.data[DOMAIN]["_card_registered"] = True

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
