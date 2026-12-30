"""Config flow for IDFM Commute (uses Home Assistant home coordinates for stop discovery)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import IdfmApiClient, IdfmApiError, IdfmAuthError
from .const import (
    CONF_API_KEY,
    CONF_BUS_STOPS,
    CONF_CREATE_ZONES,
    CONF_DESTINATION_STATION,
    CONF_ENABLE_RETURN,
    CONF_MAX_TRANSFER,
    CONF_MIN_TRANSFER,
    CONF_RAIL_STATION,
    CONF_SEARCH_RADIUS,
    CONF_ZONE_RADIUS,
    DEFAULT_MAX_TRANSFER,
    DEFAULT_MIN_TRANSFER,
    DEFAULT_RAIL_SEARCH_RADIUS,
    DEFAULT_RIDE_MINUTES,
    DEFAULT_SEARCH_RADIUS,
    DEFAULT_ZONE_RADIUS,
    DOMAIN,
)


class IdfmCommuteConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Guided 3-step config flow using HA's home lat/lon."""

    VERSION = 1

    def __init__(self) -> None:
        self._api_key: str = ""
        self._radius_m: int = DEFAULT_SEARCH_RADIUS
        self._dest_query: str = ""
        self._nearby_buses: list[dict[str, Any]] = []
        self._nearby_rails: list[dict[str, Any]] = []
        self._dest_candidates: list[dict[str, str]] = []
        self._selected_buses: list[dict[str, Any]] = []
        self._selected_rail: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Step 1: PRIM API key + search radius around HA home + destination station search."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._api_key = user_input[CONF_API_KEY].strip()
            self._radius_m = int(user_input[CONF_SEARCH_RADIUS])
            self._dest_query = user_input.get("destination_query", "").strip()

            session = async_get_clientsession(self.hass)
            client = IdfmApiClient(session, self._api_key)
            lat = self.hass.config.latitude
            lon = self.hass.config.longitude

            try:
                await client.async_validate_api_key()
                self._nearby_buses = await client.async_find_nearby_bus_stops(lat, lon, self._radius_m)
                self._nearby_rails = await client.async_find_nearby_rail_stations(
                    lat, lon, max(DEFAULT_RAIL_SEARCH_RADIUS, self._radius_m * 3)
                )
                self._dest_candidates = (
                    await client.async_search_navitia_stop_areas(self._dest_query)
                    if self._dest_query
                    else []
                )
            except IdfmAuthError:
                errors["base"] = "invalid_auth"
            except IdfmApiError:
                errors["base"] = "cannot_connect"
            except Exception:
                errors["base"] = "unknown"
            else:
                if not self._nearby_buses and not self._nearby_rails:
                    errors["base"] = "no_stops_found"
                else:
                    return await self.async_step_stops()

        schema = vol.Schema(
            {
                vol.Required(CONF_API_KEY): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_SEARCH_RADIUS, default=DEFAULT_SEARCH_RADIUS): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=200, max=3000, step=100, unit_of_measurement="m", mode=selector.NumberSelectorMode.SLIDER
                    )
                ),
                vol.Optional("destination_query", default=""): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_stops(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Step 2: Select nearby bus stops and local rail station."""
        if user_input is not None:
            bus_ids = set(user_input.get(CONF_BUS_STOPS) or [])
            self._selected_buses = [b for b in self._nearby_buses if b["id"] in bus_ids]
            rail_id = user_input.get(CONF_RAIL_STATION)
            self._selected_rail = next(
                (r for r in self._nearby_rails if r["zda_id"] == rail_id),
                self._nearby_rails[0] if self._nearby_rails else {},
            )
            return await self.async_step_destination()

        bus_options = [
            selector.SelectOptionDict(
                value=b["id"],
                label=f"{b['name']} ({b['distance_m']}m · {', '.join(b['lines'][:4]) or 'Bus'})",
            )
            for b in self._nearby_buses[:25]
        ]
        rail_options = [
            selector.SelectOptionDict(
                value=r["zda_id"],
                label=f"{r['name']} ({r['commune']} · {r['distance_m']}m)",
            )
            for r in self._nearby_rails[:10]
        ]

        schema_dict: dict[Any, Any] = {}
        if bus_options:
            schema_dict[vol.Optional(CONF_BUS_STOPS, default=[bus_options[0]["value"]])] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=bus_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            )
        if rail_options:
            schema_dict[vol.Required(CONF_RAIL_STATION, default=rail_options[0]["value"])] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=rail_options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            )

        return self.async_show_form(step_id="stops", data_schema=vol.Schema(schema_dict))

    async def async_step_destination(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Step 3: Pick destination station, transfer window, and return-trip toggle."""
        if user_input is not None:
            dest_id = user_input.get(CONF_DESTINATION_STATION, "")
            dest_obj = next(
                (d for d in self._dest_candidates if d["id"] == dest_id),
                {"id": dest_id, "name": self._dest_query},
            )

            # Resolve local rail station's Navitia stop_area ID & estimate bus ride times once
            session = async_get_clientsession(self.hass)
            client = IdfmApiClient(session, self._api_key)
            rail_name = self._selected_rail.get("commune") or self._selected_rail.get("name") or ""
            rail_areas = await client.async_search_navitia_stop_areas(rail_name) if rail_name else []
            navitia_rail_id = rail_areas[0]["id"] if rail_areas else ""
            rail_entry = {**self._selected_rail, "navitia_stop_area_id": navitia_rail_id}

            home_lat = self.hass.config.latitude
            home_lon = self.hass.config.longitude
            enriched_buses = []
            for b in self._selected_buses:
                ride = (
                    await client.async_estimate_ride_minutes(
                        f"stop_point:IDFM:{b['id']}",
                        navitia_rail_id,
                        DEFAULT_RIDE_MINUTES,
                        pole_ids=b.get("pole_ids"),
                    )
                    if navitia_rail_id
                    else DEFAULT_RIDE_MINUTES
                )
                walk = await client.async_estimate_walk_minutes(
                    home_lat, home_lon, b.get("lat", 0.0), b.get("lon", 0.0)
                )
                enriched_buses.append({**b, "ride_minutes": ride, "walk_minutes": walk})

            title = f"{rail_entry.get('name', 'IDFM')} ↔ {dest_obj.get('name', 'Paris')}"
            return self.async_create_entry(
                title=title,
                data={
                    CONF_API_KEY: self._api_key,
                    CONF_SEARCH_RADIUS: self._radius_m,
                    CONF_BUS_STOPS: enriched_buses,
                    CONF_RAIL_STATION: rail_entry,
                    CONF_DESTINATION_STATION: dest_obj,
                    CONF_ENABLE_RETURN: bool(user_input.get(CONF_ENABLE_RETURN, True)),
                    CONF_MIN_TRANSFER: int(user_input.get(CONF_MIN_TRANSFER, DEFAULT_MIN_TRANSFER)),
                    CONF_MAX_TRANSFER: int(user_input.get(CONF_MAX_TRANSFER, DEFAULT_MAX_TRANSFER)),
                    CONF_CREATE_ZONES: bool(user_input.get(CONF_CREATE_ZONES, False)),
                    CONF_ZONE_RADIUS: int(user_input.get(CONF_ZONE_RADIUS, DEFAULT_ZONE_RADIUS)),
                },
            )

        dest_options = [
            selector.SelectOptionDict(value=d["id"], label=d["name"])
            for d in self._dest_candidates
        ]
        schema_dict: dict[Any, Any] = {}
        if dest_options:
            schema_dict[vol.Required(CONF_DESTINATION_STATION, default=dest_options[0]["value"])] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=dest_options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                )
            )
        schema_dict[vol.Optional(CONF_ENABLE_RETURN, default=True)] = bool
        schema_dict[vol.Optional(CONF_CREATE_ZONES, default=False)] = bool
        schema_dict[vol.Optional(CONF_ZONE_RADIUS, default=DEFAULT_ZONE_RADIUS)] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=25, max=250, step=5, unit_of_measurement="m")
        )
        schema_dict[vol.Optional(CONF_MIN_TRANSFER, default=DEFAULT_MIN_TRANSFER)] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=1, max=15, step=1, unit_of_measurement="min")
        )
        schema_dict[vol.Optional(CONF_MAX_TRANSFER, default=DEFAULT_MAX_TRANSFER)] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=5, max=45, step=1, unit_of_measurement="min")
        )
        return self.async_show_form(step_id="destination", data_schema=vol.Schema(schema_dict))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> IdfmCommuteOptionsFlow:
        return IdfmCommuteOptionsFlow(config_entry)


class IdfmCommuteOptionsFlow(config_entries.OptionsFlow):
    """Options flow to adjust transfer window and return trips."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = {**self._entry.data, **self._entry.options}
        schema = vol.Schema(
            {
                vol.Optional(CONF_ENABLE_RETURN, default=opts.get(CONF_ENABLE_RETURN, True)): bool,
                vol.Optional(CONF_MIN_TRANSFER, default=opts.get(CONF_MIN_TRANSFER, DEFAULT_MIN_TRANSFER)): int,
                vol.Optional(CONF_MAX_TRANSFER, default=opts.get(CONF_MAX_TRANSFER, DEFAULT_MAX_TRANSFER)): int,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
