<div align="center">
  <img src="assets/icon.svg" alt="IDFM Commute Icon" width="110" height="110" />
  <h1>IDFM Commute</h1>
  <p><strong>Native Home Assistant integration (HACS) &amp; Lovelace card for Île-de-France Mobilités bus + train commutes</strong></p>
  <p>
    <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge" alt="HACS Custom" /></a>
    <a href="https://github.com/robindel/ha-idfm-commute/releases"><img src="https://img.shields.io/github/v/release/robindel/ha-idfm-commute?style=for-the-badge&color=00b092" alt="Release" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge" alt="MIT License" /></a>
  </p>
</div>

---

## Dashboard Previews

### Outbound (`direction: outbound`) — Buses → Local Station → Destination
![Outbound Commute Preview](assets/preview-outbound.svg)

### Return (`direction: return`) — Destination Trains → Return Buses Home
![Return Commute Preview](assets/preview-return.svg)

---

## Features

- **Home-aware 3-step Config Flow** (English & French): uses your Home Assistant `zone.home` coordinates to discover nearby bus stops and rail stations via IDFM Open Data (**0 PRIM quota used**).
- **Many-to-many Train ↔ Bus connection highlighting**: badges dynamically tinted with each train line's official IDFM hex color, amber text for tight transfers (`< 5m`), and interactive hover highlighting across cards.
- **Walk times & door-to-door timing**: computes street walking duration once at setup via OSRM (`leaveHomeAt` + dims unreachable buses on outbound; `homeArrivalTime` on return).
- **Last departure of the day (`DERNIER`)**: respects the French `04:00` service-day boundary in `Europe/Paris`.
- **Opt-in Home Assistant Zones**: optionally creates `Arrêt <name>` and `Gare de <name>` zones for location-based automations.
- **Quota-safe by design**: stays well under IDFM PRIM's 1,000/day SIRI Lite & 1,000/day Navitia quotas 24/7 (6h `stop_schedules` cache for buses, 2m SIRI Lite + 15m overnight backoff + `429` fallback for trains, plus an **IDFM PRIM Quota** diagnostic sensor).
- **Auto-registered Lovelace card**: automatically serves and registers `/idfm_commute/idfm-commute-card.js` in Home Assistant's frontend & Lovelace resources — no manual Dashboard Resource setup needed.

## Installation (HACS)

1. In Home Assistant, open **HACS → ⋮ (top right) → Custom repositories**.
2. Add `https://github.com/robindel/ha-idfm-commute` with category **Integration**, then click **Download**.
3. **Restart Home Assistant**.
4. Go to **Settings → Devices & services → Add integration → IDFM Commute** and follow the 3-step wizard (you only need a free API key from [PRIM Île-de-France Mobilités](https://prim.iledefrance-mobilites.fr)).
5. Add the auto-registered **IDFM Commute** card from the visual card picker (includes a **visual editor** to choose **Aller / Retour**, toggle individual **bus & train lines**, and filter to **connecting trips only**), or via YAML:
```yaml
type: custom:idfm-commute-card
direction: outbound      # or "return"
only_connecting: false   # optional: true to only show connecting trips
# lines:                 # optional: omit to show all lines
#   - "204"
#   - "F"
```

## Exposed Sensors & Attributes

| Entity | State | Key Attributes |
| --- | --- | --- |
| `Aller · Bus <Stop>` | Next departure (`HH:MM`) | `departures`, `trainConnections`, `nextTrainConnection`, `nextTerConnection`, `walk_minutes`, `latitude`, `longitude`, `lastDepartureWarnings` |
| `Aller · Train <Station> → <Dest>` | Next train (`F 20:19`) | `departures`, `busConnections`, `nextBusConnection`, `latitude`, `longitude`, `lastDepartureWarnings` |
| `Retour · Train <Dest> → <Station>` | Next return train | `departures`, `busConnections`, `nextBusConnection`, `lastDepartureWarnings` |
| `Retour · Bus <Stop>` | Next return bus (`HH:MM`) | `departures`, `trainConnections`, `nextTrainConnection`, `walk_minutes`, `latitude`, `longitude`, `lastDepartureWarnings` |
| `IDFM PRIM Quota` *(diagnostic)* | Navitia calls remaining | `siri_remaining`, `navitia_remaining`, `updated_at` |

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```
