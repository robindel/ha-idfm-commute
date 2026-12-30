"""Constants for the IDFM Commute integration."""

from __future__ import annotations

DOMAIN = "idfm_commute"
VERSION = "0.2.1"
PLATFORMS = ["sensor"]

# Endpoints
IDFM_OPENDATA_BASE = "https://data.iledefrance-mobilites.fr/api/explore/v2.1/catalog/datasets"
IDFM_PRIM_BASE = "https://prim.iledefrance-mobilites.fr/marketplace"

# Config keys
CONF_API_KEY = "api_key"
CONF_SEARCH_RADIUS = "search_radius_m"
CONF_BUS_STOPS = "bus_stops"
CONF_RAIL_STATION = "rail_station"
CONF_DESTINATION_STATION = "destination_station"
CONF_ENABLE_RETURN = "enable_return"
CONF_MIN_TRANSFER = "min_transfer_minutes"
CONF_MAX_TRANSFER = "max_transfer_minutes"
CONF_DEFAULT_RIDE_MINUTES = "default_ride_minutes"
CONF_CREATE_ZONES = "create_zones"
CONF_ZONE_RADIUS = "zone_radius_m"
DEFAULT_ZONE_RADIUS = 60

# Defaults (tuned for IDFM PRIM's 1,000/day SIRI & 1,000/day Navitia quotas)
DEFAULT_SEARCH_RADIUS = 800
DEFAULT_RAIL_SEARCH_RADIUS = 5000
DEFAULT_MIN_TRANSFER = 3
DEFAULT_MAX_TRANSFER = 15
DEFAULT_RIDE_MINUTES = 10
DEFAULT_TIMEZONE = "Europe/Paris"
DEFAULT_SERVICE_DAY_CUTOFF_HOUR = 4

# Cache TTLs (seconds)
TRAIN_SIRI_TTL_SECONDS = 120          # 2 min (~590 SIRI calls/day max)
BUS_SCHEDULE_TTL_SECONDS = 21600      # 6 h (single stop_schedules call powers departures + DERNIER)
TRAIN_JOURNEY_TTL_SECONDS = 7200      # 2 h (outbound train durations)
ROUTE_DISCOVERY_TTL_SECONDS = 86400   # 24 h (fallback direct bus route discovery)
RETURN_TRAIN_TTL_SECONDS = 900        # 15 min (~76 Navitia calls/day max)
OVERNIGHT_MIN_TTL_SECONDS = 900       # 15 min between 00:30 and 05:30 Paris time
COORDINATOR_UPDATE_SECONDS = 120      # Coordinator tick every 2 min

CARD_URL_PATH = f"/{DOMAIN}/idfm-commute-card.js"
