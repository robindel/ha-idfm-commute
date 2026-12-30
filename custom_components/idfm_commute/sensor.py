"""Sensor platform for IDFM Commute."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .connections import merge_logical_bus_stops, parse_navitia_datetime
from .const import (
    CONF_BUS_STOPS,
    CONF_DESTINATION_STATION,
    CONF_ENABLE_RETURN,
    CONF_RAIL_STATION,
    DEFAULT_TIMEZONE,
    DOMAIN,
)
from .coordinator import IdfmCommuteCoordinator


def _fmt_hhmm(iso_str: str | None) -> str:
    dt = parse_navitia_datetime(iso_str, DEFAULT_TIMEZONE)
    if not dt:
        return "Aucun"
    return dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%H:%M")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up IDFM Commute sensors from a config entry."""
    coordinator: IdfmCommuteCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []

    bus_cfgs = merge_logical_bus_stops(entry.data.get(CONF_BUS_STOPS) or [])
    rail_cfg = entry.data.get(CONF_RAIL_STATION) or {}
    dest_cfg = entry.data.get(CONF_DESTINATION_STATION) or {}
    enable_return = entry.options.get(CONF_ENABLE_RETURN, entry.data.get(CONF_ENABLE_RETURN, True))

    for cfg in bus_cfgs:
        entities.append(IdfmBusSensor(coordinator, entry.entry_id, cfg["id"], cfg["name"], direction="outbound"))

    entities.append(
        IdfmTrainSensor(
            coordinator,
            entry.entry_id,
            f"Aller · Train {rail_cfg.get('name', 'Gare')} → {dest_cfg.get('name', 'Paris')}",
            direction="outbound",
        )
    )

    if enable_return:
        entities.append(
            IdfmTrainSensor(
                coordinator,
                entry.entry_id,
                f"Retour · Train {dest_cfg.get('name', 'Paris')} → {rail_cfg.get('name', 'Gare')}",
                direction="return",
            )
        )
        for cfg in bus_cfgs:
            entities.append(
                IdfmBusSensor(
                    coordinator, entry.entry_id, f"return-{cfg['id']}", cfg["name"], direction="return"
                )
            )

    entities.append(IdfmQuotaSensor(coordinator, entry.entry_id))

    # Remove orphaned duplicate-pole entities from earlier unmerged setups
    active_unique_ids = {e.unique_id for e in entities if e.unique_id}
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg_entry.unique_id not in active_unique_ids:
            registry.async_remove(reg_entry.entity_id)

    async_add_entities(entities)


class IdfmBusSensor(CoordinatorEntity[IdfmCommuteCoordinator], SensorEntity):
    """Represents upcoming departures & trainConnections for one bus stop."""

    _attr_icon = "mdi:bus"

    def __init__(
        self,
        coordinator: IdfmCommuteCoordinator,
        entry_id: str,
        stop_id: str,
        stop_name: str,
        direction: str,
    ) -> None:
        super().__init__(coordinator)
        self._stop_id = stop_id
        self._direction = direction
        prefix = "Aller" if direction == "outbound" else "Retour"
        self._attr_name = f"{prefix} · Bus {stop_name}"
        self._attr_unique_id = f"{entry_id}_{direction}_bus_{stop_id}"

    def _get_stop_data(self) -> dict[str, Any]:
        section = (self.coordinator.data or {}).get(self._direction) or {}
        for stop in section.get("bus_stops") or []:
            if stop.get("id") == self._stop_id:
                return stop
        return {}

    @property
    def native_value(self) -> str:
        deps = self._get_stop_data().get("departures") or []
        return _fmt_hhmm(deps[0].get("expectedTime")) if deps else "Aucun"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        stop = self._get_stop_data()
        attrs: dict[str, Any] = {
            "integration": DOMAIN,
            "mode": "bus",
            "direction": self._direction,
            "lines": stop.get("lines") or [],
            "available_lines": stop.get("availableLines") or [],
            "walk_minutes": stop.get("walkMinutes"),
            "latitude": stop.get("lat"),
            "longitude": stop.get("lon"),
            "departures": stop.get("departures") or [],
            "trainConnections": stop.get("trainConnections") or [],
            "nextTrainConnection": stop.get("nextTrainConnection"),
            "lastDepartureWarnings": stop.get("lastDepartureWarnings") or [],
        }
        if self._direction == "outbound":
            attrs["nextTerConnection"] = stop.get("nextTerConnection")
        return attrs


class IdfmTrainSensor(CoordinatorEntity[IdfmCommuteCoordinator], SensorEntity):
    """Represents upcoming train departures & busConnections."""

    _attr_icon = "mdi:train"

    def __init__(
        self,
        coordinator: IdfmCommuteCoordinator,
        entry_id: str,
        name: str,
        direction: str,
    ) -> None:
        super().__init__(coordinator)
        self._direction = direction
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{direction}_train"

    def _get_station_data(self) -> dict[str, Any]:
        section = (self.coordinator.data or {}).get(self._direction) or {}
        return section.get("train_station") or {}

    @property
    def native_value(self) -> str:
        deps = self._get_station_data().get("departures") or []
        if not deps:
            return "Aucun"
        return f"{deps[0].get('lineCode', '')} {_fmt_hhmm(deps[0].get('expectedTime'))}".strip()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._get_station_data()
        return {
            "integration": DOMAIN,
            "mode": "train",
            "direction": self._direction,
            "lines": st.get("lines") or [],
            "available_lines": st.get("availableLines") or [],
            "latitude": st.get("lat"),
            "longitude": st.get("lon"),
            "departures": st.get("departures") or [],
            "busConnections": st.get("busConnections") or [],
            "nextBusConnection": st.get("nextBusConnection"),
            "lastDepartureWarnings": st.get("lastDepartureWarnings") or [],
        }


class IdfmQuotaSensor(CoordinatorEntity[IdfmCommuteCoordinator], SensorEntity):
    """Diagnostic sensor exposing remaining daily IDFM PRIM quotas."""

    _attr_icon = "mdi:gauge"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: IdfmCommuteCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_name = "IDFM PRIM Quota"
        self._attr_unique_id = f"{entry_id}_quota"

    @property
    def native_value(self) -> int | None:
        rl = (self.coordinator.data or {}).get("rate_limits") or {}
        return rl.get("navitia_remaining")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rl = (self.coordinator.data or {}).get("rate_limits") or {}
        return {
            "siri_remaining": rl.get("siri_remaining"),
            "navitia_remaining": rl.get("navitia_remaining"),
            "updated_at": (self.coordinator.data or {}).get("updated_at"),
        }
