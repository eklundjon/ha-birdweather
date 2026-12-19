# Architecture

How the integration is put together: what each module does, how data moves through it, what's kept where, and what runs when.

For what the integration asks BirdWeather for, see [api.md](api.md). For what the sensors show, see [sensors.md](sensors.md).

## Component map

```mermaid
graph TB
    subgraph Setup
        ConfigFlow["config_flow.py<br/>discovery + validation + reconfigure + options"]
    end
    subgraph Bootstrap
        InitMod["__init__.py<br/>setup_entry / unload / remove<br/>card JS registration"]
    end
    subgraph Runtime
        Coord["coordinator.py<br/>BirdWeatherCoordinator (orchestration)"]
        Client["client.py<br/>BirdWeatherSource + BirdWeatherClient"]
        Realtime["realtime.py<br/>live-detection WebSocket"]
        RestClient["rest_client.py<br/>BirdWeatherRestClient (station-token REST)"]
        Normalize["normalize.py<br/>parse / score / link helpers"]
        Stats["statistics.py<br/>long-term-statistics backfill"]
        Const["const.py<br/>conf keys + tuning constants"]
    end
    subgraph User-facing
        Sensors["sensor.py + binary_sensor.py<br/>15 sensors (+4 bat) + PUC hardware + 1 binary sensor<br/>(entity.py: shared device-info base)"]
        Cards["www/*.js<br/>bird-card + bird-list-card"]
        Diag["diagnostics.py<br/>redacted bundle"]
        Triggers["device_trigger.py<br/>5 device triggers"]
    end
    subgraph External
        API["app.birdweather.com/graphql"]
        Cable["cable.birdweather.com/cable<br/>(ActionCable WebSocket)"]
        RestAPI["app.birdweather.com/api/v1"]
        HAStore["HA .storage/<br/>8 JSON files"]
    end

    ConfigFlow -- "validates station (client.py)" --> API
    InitMod -- "registers" --> Cards
    InitMod -- "constructs" --> Coord
    Coord -- "fetches via" --> Client
    Coord -- "starts and stops" --> Realtime
    Realtime -- "pushed detections" --> Coord
    Realtime -- "newDetection subscription" --> Cable
    Coord -- "REST when GraphQL can't see the station" --> RestClient
    Coord -- "transforms with" --> Normalize
    Coord -- "backfills via" --> Stats
    Coord -- "reads constants" --> Const
    Coord -- "persists + rehydrates" --> HAStore
    Client -- "POST query" --> API
    RestClient -- "GET /stations/{token}/..." --> RestAPI
    RestClient -- "allSpecies(ids:) for species details" --> API
    Stats -- "GraphQL daily history" --> API
    Sensors -- "read coordinator.data" --> Coord
    Cards -- "read state + attrs" --> Sensors
    Diag -- "snapshots" --> Coord
    Triggers -- "filter birdweather_event" --> Coord
```

## File layout

```text
custom_components/birdweather/
├── __init__.py           # setup and teardown; serves and registers the cards; options reload
├── binary_sensor.py      # the extended-silence problem sensor
├── card_resources.py     # keeps a Lovelace resource per card, for pages loaded during startup
├── client.py             # BirdWeatherSource and BirdWeatherClient: every GraphQL query (discovery, polling, history, species lookup)
├── config_flow.py        # setup (finding the station or adding a station token, bat support), reconfigure, re-authentication, options
├── const.py              # domain, config keys, defaults, event and trigger names
├── coordinator.py        # BirdWeatherCoordinator: runs each poll
├── device_trigger.py     # new_species, unusual_visitor, watched_species, first_of_day and bat_activity triggers
├── diagnostics.py        # the diagnostics download, with the station and its token removed
├── entity.py             # BirdWeatherEntity: shared device info for the platforms
├── legacy_card_loader.py # removes the /local card loader that 0.6.0 and 0.7.0 installed
├── manifest.json         # the integration's manifest; its version is bumped by hand to release
├── normalize.py          # parsing, rarity and notability scoring, link URLs (no HA state)
├── realtime.py           # BirdWeatherRealtime: the live-detection WebSocket (no HA state)
├── rest_client.py        # BirdWeatherRestClient: the station-token REST API, in the GraphQL client's shapes
├── statistics.py         # loads the daily history into HA's long-term statistics
├── sensor.py             # the sensors, plus the PUC hardware sensors when the station has them
├── strings.json          # display names and UI text
├── translations/
│   └── en.json
├── brand/                # icon
└── www/
    ├── birdweather-bird-card.js     # single-bird card
    └── birdweather-details-card.js  # the ranked list card (birdweather-bird-list-card)
```

## The coordinator runs the poll; the other modules do the work

[`coordinator.py`](../custom_components/birdweather/coordinator.py) runs each poll in order, holds the data in memory and on disk, and builds the result the sensors read. The parts it uses are separate modules:

- **`client.py`**: `BirdWeatherSource` is the shared interface both clients implement. `BirdWeatherClient` holds every GraphQL query (discovery, the poll queries, the daily-history query, and `allSpecies(ids:)` for species details), so that network access is in one place, and it's tested against a fake session.
- **`rest_client.py`**: `BirdWeatherRestClient` also subclasses `BirdWeatherSource` (it does not subclass the GraphQL client) and reads a station the public API can't see, through its station token, with the same methods and return shapes. It holds a `BirdWeatherClient` and fills species codes, photo credit and reference links from `allSpecies(ids:)`. The coordinator chooses the client in `_async_setup`, once at the start of the first refresh, including after a reload. With no token it stays on GraphQL. With a token it asks `get_station`, keeps GraphQL when that returns a station, and switches to REST when GraphQL returns nothing. A failed check also polls through REST but leaves the choice open: each poll asks `get_station` again (`_async_recheck_client`) until GraphQL answers, then settles on REST or switches back to GraphQL. A stored token on a public station is used only if a later reload finds the station invisible. REST raises `BirdWeatherAuthError` for HTTP 401 and 403. HTTP 404 is an ordinary `BirdWeatherError` and does not start re-authentication. The coordinator turns `BirdWeatherAuthError` into `ConfigEntryAuthFailed`. The token stays out of every error message and log line. See [private-stations.md](private-stations.md) and [api.md](api.md).
- **`normalize.py`**: plain functions for parsing times, the confidence band, time-window filters, turning detections into one record per species, scoring rank, rarity and notability, and building the reference links. Nothing here touches the coordinator or Home Assistant.
- **`realtime.py`**: the WebSocket client for pushed detections. It speaks ActionCable, filters to the station, reconnects with backoff, and hands each detection to a callback. It never touches Home Assistant, and it is run as a background task of the config entry by the coordinator. See [api.md](api.md#live-detections-websocket).
- **`statistics.py`**: loads the daily history into long-term statistics. It imports the recorder only when it runs. The coordinator calls it through a small wrapper.

The sensors only read `self.coordinator.data`. They never call the API or keep their own state, and both platforms share their device info through `entity.py`. The config flow checks a station and saves it; it never talks to the coordinator.

### Inside `_async_update_data`

The saved files are loaded once, earlier, in `_async_setup` (the coordinator's setup hook, which runs once before the first refresh), so the poll itself never has to check whether they've loaded.

The poll runs one step at a time (no `asyncio.gather`), which keeps the order of dependencies obvious:

- the rarity baseline (refreshed once a day) has to exist before anything is scored for rarity
- on a fresh install, the 24-hour list and then the station's full species history fill in `seen_species` before the recent window is checked for new species. The history comes from one `get_known_species` request, made until `history_seeded` is saved in `species_meta` (and retried on the next poll if it fails, even across a restart), so a bird the station heard last month isn't announced as new the first time it turns up after setup
- `first_of_day` is evaluated after the other events, from the 24-hour list, against the station's local date, using the station time zone the coordinator has already resolved (`station_tzinfo`)
- notability is scored last, so its recency part sees the whole 24-hour list

### Live detections and the poll

Pushed detections don't take a second path through the code. A push is converted to the same raw shape the poll produces (`raw_detection_from_node` in `client.py`), de-duplicated by detection ID against `_known_ids`, merged straight into the coordinator's in-memory 24-hour window (`_detection_window` for birds, `_bat_window` for bats, with unconfirmed IDs tracked in `_pushed_ids`), and a short-debounced refresh is requested (`LIVE_REFRESH_COOLDOWN`, 3 s).

Inside `_async_update_data`, API calls are gated on the age of the last poll attempt (`_last_poll_at` vs. `update_interval`, or a longer `Retry-After` from a failed poll) and `_catchup_pending`. The attempt is recorded when the poll starts, so a failed poll is rate-limited the same way as a successful one. Within a scan interval, a push-triggered refresh makes zero API calls and rebuilds through the exact same pipeline from the cached windows, overview and hardware sensors. Once the last attempt reaches the scan interval (or after a reconnect catch-up), the refresh polls the API, reconciles any unconfirmed pushes (`_reconcile_window`), and updates the cached feeds.

### Why everything funnels through one dict

The coordinator returns one `dict[str, Any]` per poll, and most keys match sensor IDs. The exceptions are on purpose: single records (`last_detection`, `notable_detection`, `new_detection`) next to their lists, `recent_events` (the list of individual detections behind `last_detection`), and `lifetime_species_count` (a number on `new_species`). These keys are the agreement between the coordinator and the sensors, so adding a sensor means adding one key and one sensor class that use the same name.

## State and persistence

The coordinator keeps three kinds of state.

### 1. Rebuilt every poll
The 1-hour recent list, the 24-hour list, the notability ranking and today's top species, all worked out again from the current detection feed and overview.

### 2. Kept in memory for the day
The rarity baseline (`topSpecies`), the time-of-day activity, and the date statistics were last imported, plus the station's time zone. Each of the first three is refreshed once per calendar day (a day in the station's own time zone, see [api.md](api.md#day-boundaries-and-time-zones)) and kept between polls. The time zone is looked up once per start-up, and again once per local day while the station has no usable zone.

### 3. Saved to disk (`.storage/`, eight files per station)

| Store | Rehydrated by | Contents |
|---|---|---|
| `birdweather.<id>.seen_species` | `_async_setup` | when each species was first heard, for the life of the station (the one you'd least want to lose). Species the station had already heard before the integration was installed are listed with an empty time, because BirdWeather doesn't say when a species was first heard |
| `birdweather.<id>.last_seen` | `_async_setup` | species → when it was last heard (busy; written most polls) |
| `birdweather.<id>.yearly` | `_async_setup` | the rarity baseline ranks |
| `birdweather.<id>.seven_day` | `_async_setup` | each day's records for the 7-day `rarest_species` list (busy) |
| `birdweather.<id>.recent_events` | `_async_setup` | the last 50 detections, behind `last_detection` (busy) |
| `birdweather.<id>.species_meta` | `_async_setup` | the per-species details that rarely change (codes, scientific names, photo URLs, photo credits, reference links), plus `bats`: each bat seen, by name, with its photo and links (bats have no eBird code to look the other details up by) |
| `birdweather.<id>.last_by_class` | `_async_setup` | the newest bird and newest bat detection, kept apart from the event buffer so a night of bats can't push out the last bird |
| `birdweather.<id>.seen_today` | `_async_setup` | the local date and the species already announced by `first_of_day` that day, so a restart mid-day doesn't repeat them (small; written when a species is added or the day rolls over) |

The station's history is folded into `seen_species` until `history_seeded` is saved as true in `species_meta`. A store saved before the flag existed has no `history_seeded` and is seeded once too, even if it already has a long `seen_species` log; otherwise every species the station heard before the integration was set up would fire `new_species` the first time it returned. Folding the history in only adds species that aren't in the log yet, with no date, so first-heard dates already recorded stay as they are.

The log can also lose species. Each poll, `_reconcile_species_log` drops birds that BirdWeather no longer lists and that were first heard at least two days ago, usually misidentifications the station's owner deleted. It leaves the log alone if a large share would go at once, since that's more likely a deleted history. See [api.md](api.md#species-birdweather-no-longer-lists).

Each file is only written when its data changes, tracked with a dirty flag. The split is on purpose. Home Assistant's `Store` rewrites the whole file on any change, so the busy files (`last_seen`, `seven_day`, `recent_events`) and the irreplaceable `seen_species` are kept apart from the per-species details, which only change when a species is heard for the first time. Those details share one file, `species_meta`, so a new species costs one write instead of five.

There's no photo or audio cache on disk. Bird photos are BirdWeather CDN URLs that the cards load directly, and audio streams the soundscape clip in the browser.

### Migrating saved files
On the first load after an upgrade, `_load_stores` moves the five older per-detail files into `species_meta` (and then deletes them), and deletes the old `.sticky` file, which the saved detection list and the live notable sensor replaced. When an entry is removed, `async_remove_entry` deletes all of that station's files, old and current.

## Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant HA as Home Assistant
    participant Init as __init__.py
    participant CF as config_flow.py
    participant Coord as BirdWeatherCoordinator
    participant Sensor as sensor.py

    Note over HA: HA starts up
    HA->>Init: async_setup
    Init->>HA: register /birdweather/*.js static paths, Lovelace resources + add_extra_js_url

    Note over HA: User adds the integration
    HA->>CF: async_step_user (find and check the station), then async_step_bats
    CF->>HA: create entry {station_id, station_name, bat_support[, station_token]}

    HA->>Init: async_setup_entry(entry)
    Init->>Coord: construct(hass, entry)  # poll interval from options
    Init->>Coord: async_config_entry_first_refresh()
    Coord->>Coord: _async_setup (load 8 stores, choose GraphQL or REST) + first poll
    Init->>HA: entry.add_update_listener(_async_options_updated)
    Init->>HA: forward to sensor + binary_sensor platforms
    Init->>Coord: async_start_realtime()  # background task, if live detections are on

    loop Every poll interval (API) and on pushed detections (cache rebuild, 3 s debounce)
        HA->>Coord: _async_update_data()
        Coord->>Sensor: data dict ready
    end

    Note over HA: Options changed
    HA->>Init: options updated -> async_reload(entry)

    Note over HA: Integration removed
    HA->>Init: async_unload_entry (the coordinator's shutdown also stops the live socket)
    HA->>Init: async_remove_entry (delete .storage)
```

### Minimum HA version

`hacs.json` sets the minimum to Home Assistant 2025.4. The reason is the recorder statistics API used by [`statistics.py`](../custom_components/birdweather/statistics.py): `StatisticMeanType` and the `mean_type` field on `StatisticMetaData` arrived in 2025.4.0, and on older versions the import fails. The code also passes `unit_class=None`, which only became a real `StatisticMetaData` field in 2025.11. Older versions ignore it.

Some newer APIs are used where they exist, with a fallback for older versions. Each fallback only runs on an older Home Assistant, so test those changes on the minimum too (see [contributing.md](contributing.md#setup)):

| API | Since | Used for | Fallback |
|---|---|---|---|
| `UpdateFailed(retry_after=...)` | 2025.12 | Honoring `Retry-After` when the detection feed fails | A plain `UpdateFailed` |
| `DeviceEntry.config_entry_id` | 2026.8 | `device_trigger` checking for bat support; `config_entries` is deprecated from 2026.10 | `config_entries` |
| `async_get_device_by_identifier` | 2026.8 | Finding the device for `birdweather_event` and the old serial-number cleanup; `async_get_device` is deprecated from 2026.9 | `async_get_device` |
| `UnitOfRatio.PARTS_PER_MILLION` | absent in 2026.2, present by 2026.8 | The VOC sensor's unit; `CONCENTRATION_PARTS_PER_MILLION` is deprecated and removed in 2027.8 | `CONCENTRATION_PARTS_PER_MILLION` |

Reconfigure finishes with `async_update_entry` and then `async_abort`, rather than `async_update_and_abort`, because `ConfigFlow` doesn't have that helper on 2025.4. The entry's update listener does the single reload.

## Custom cards

The two cards in `www/` are registered in `async_setup`:

- `birdweather-bird-card`: one bird, with an ⓘ button that pops up the details view.
- `birdweather-bird-list-card`: a ranked list whose rows expand, with confidence labels, Wikipedia descriptions, a daily activity chart, reference-link buttons, and an optional play button.

They read sensor state over Home Assistant's WebSocket and know nothing about the coordinator. Their URLs carry `?v=<version>`, so browsers fetch the new code after an upgrade.

`add_extra_js_url` only reaches pages rendered after `async_setup` has run, and Home Assistant serves pages from bootstrap stage 0, well before custom integrations load. The frontend reloads itself when it reconnects to a new backend version, so after a Home Assistant update every open dashboard reloads in that gap, and a kiosk would show "Custom element doesn't exist" until someone refreshed it. [`card_resources.py`](../custom_components/birdweather/card_resources.py) closes most of that gap:

- **Lovelace resources.** It keeps one storage-mode `module` resource per card, at the same `?v=` URL as the extra-JS entry. The resource list is Home Assistant's own storage, so a page loaded during startup still asks for the cards.
- **The browser cache.** Our static path isn't registered yet when that page asks, but the card files are served with Home Assistant's static `max-age` of 31 days, so a browser that has shown the cards before loads them from its cache. Lovelace's error card waits on `whenDefined` and rebuilds once the element exists.
- **Same URL, one module.** A page that has both the resource and the extra-JS entry runs each module once. Setup updates the resources before calling `add_extra_js_url`, so no page gets a new extra-JS URL alongside an old resource URL.
- **What it doesn't cover.** A browser that has never loaded the cards, resources kept in YAML (`resource_mode: yaml`, or `mode: yaml` before HA 2026.12), which are read-only to an integration, and the first restart after an integration upgrade, when the page runs the previous release's cards from cache (see "A card looks out of date right after updating the integration" in [troubleshooting.md](troubleshooting.md)).
- **Writes.** Setup changes the resources only on a new install, on an upgrade, or to clean up a duplicate or a hand-added entry of the wrong type. Removing the last station deletes them.

0.6.0 and 0.7.0 covered the gap with a loader copied into `config/www`, but an integration shouldn't write there, so `legacy_card_loader.py` now deletes it and its dashboard resource on every setup. The Haikubox integration's [architecture notes](https://github.com/eklundjon/ha-haikubox/blob/main/docs/architecture.md#how-the-cards-get-onto-the-page) have the longer history.

Home Assistant's app bundle installs a scoped custom element registry polyfill that replaces `window.customElements`, and Lovelace looks cards up in the new registry. A card module that ran first has its elements on the native registry, where Lovelace can't see them. `_defineElement` in each card waits until `<home-assistant>` is defined (the polyfill is installed by then) and, if the registry has changed, defines the same class again on the new one. See the Haikubox integration's [architecture notes](https://github.com/eklundjon/ha-haikubox/blob/main/docs/architecture.md#how-the-cards-get-onto-the-page) for the details.

The cards are generated from the Haikubox integration's cards by `scripts/sync-cards.sh`, which swaps the brand names and flips a few feature switches, and the BirdWeather reference link is added back by hand. See [cards.md](cards.md).

## Automation events

The coordinator fires one event, `birdweather_event`, for detections worth knowing about, with a `type` field saying which kind: `new_species`, `unusual_visitor`, `watched_species`, `first_of_day` or `bat_activity`. That's the one-event, many-types pattern Home Assistant uses for `deconz_event` and `bthome_ble_event`. [`device_trigger.py`](../custom_components/birdweather/device_trigger.py) offers each type as a device trigger by handing off to the core event trigger, filtered to this device's events of that type. `bat_activity` is only offered with bat support on. The five blueprints under `blueprints/automation/birdweather/` are examples; see [automations.md](automations.md).

## Design choices worth knowing

- **One coordinator for everything.** Every sensor and the binary sensor share one `DataUpdateCoordinator`, so updating any one of them refreshes them all. The custom-schedule recipe in [advanced.md](advanced.md) relies on that.
- **`_unrecorded_attributes = {"detections"}` on every sensor.** The lists can be 50 or more records with details, and recording them on every state change would bloat the recorder database. They stay on the live state for the cards.
- **`last_detection` is saved; `notable_species` empties out.** `last_detection` comes from a saved list of recent detections, so it survives restarts and outages. `notable_species` only covers the live 24 hours and goes to `unknown` when nothing is heard, which makes it a deliberate sign that the station has gone quiet.
- **Real counts, not the feed.** The volume, diversity and new-species sensors use BirdWeather's own totals for each period. The detection feed is a sample ordered by time, and counting from it would skew the numbers.
- **Push is an accelerator, not a second source of truth.** A pushed detection folds into the in-memory window and rebuilds sensors from cached feeds without making extra API calls. The regular poll still supplies counts, history and everything else, so the socket going down, or being left off, changes how fast data arrives and nothing else.
- **Options reload the entry, not just refresh it.** Some settings (the poll interval) are read once when the coordinator is created, so a refresh alone wouldn't pick them up.
- **Cards read state, not the coordinator.** A card's YAML works on any Home Assistant instance that has the sensors.
