# BirdWeather API interactions

This page lists every request the integration makes to BirdWeather: which GraphQL queries it sends, when, with what variables, and what it does with the answers. It should be useful when debugging API behavior, estimating request volume, or working out what happens when BirdWeather is unreachable.

The integration only reads from BirdWeather's public GraphQL API, by polling. It never writes anything back.

## The endpoint

A single GraphQL endpoint serves everything:

```
POST https://app.birdweather.com/graphql
```

Every request is anonymous: there's no API token or account. Requests go through Home Assistant's shared `aiohttp` session (`async_get_clientsession(hass)`) with a `User-Agent: ha-birdweather` header. The station ID is a query variable, not a credential.

The integration itself never downloads photos or audio. Bird photos are BirdWeather CDN URLs that the cards load directly, with no local copy, and "play the call" streams the soundscape clip in the browser.

**Code:** every query lives in [`client.py`](../custom_components/birdweather/client.py) (`BirdWeatherClient` and the discovery helpers). [`coordinator.py`](../custom_components/birdweather/coordinator.py) runs them on each poll, [`config_flow.py`](../custom_components/birdweather/config_flow.py) uses the discovery queries during setup, and [`statistics.py`](../custom_components/birdweather/statistics.py) uses the daily-history query to fill in long-term statistics.

## Queries at a glance

| Client method | GraphQL | When | Returns |
|---|---|---|---|
| `search_stations` / `get_station` / `nearby_stations` | `stations` / `station` | Setup (finding and checking a station) | public stations |
| `get_station_timezone` | `station.timezone` | once per start-up, then once per local day while the station has no usable zone | the station's IANA time zone, for day boundaries |
| `get_raw_detections` | `station.detections(first:, after:, period:)`, one page per 100 detections | every poll (the whole 24-hour window on the first poll, then only pages newer than the cached window) | every bird detection of the last 24 hours, newest first |
| `get_baseline_count` | `station.topSpecies(period:)` | once a day | `[{bird, count}]`, the rarity baseline |
| `get_overview` | `station { today, baseline, todayTop, life, recent, hist, earliestDetectionAt }` | every poll | BirdWeather's own totals for each period |
| `get_known_species` | top-level `topSpecies(period: all time, limit: 2000)`, birds only | once, on a fresh install (retried each poll until it succeeds) | the name of every bird species the station has ever recorded |
| `get_time_of_day` | `timeOfDayDetectionCounts(period:)` | once a day | activity by hour of day (24 values) |
| `get_sensors` | `station.sensors` | every poll | PUC hardware readings (or nulls) |
| `get_daily_history` | `dailyDetectionCounts(period:)` | once a day (statistics) | totals and species counts for each day |

## One poll cycle

```mermaid
sequenceDiagram
    autonumber
    participant HA as Home Assistant scheduler
    participant Coord as BirdWeatherCoordinator
    participant API as app.birdweather.com/graphql
    participant Store as HA .storage JSON
    participant Sensors as Sensor entities

    Note over Coord,Store: _async_setup (once, before the first poll):<br/>load the 7 .storage files
    HA->>Coord: _async_update_data() - every 10 min

    opt once per calendar day
        Coord->>API: topSpecies (rarity baseline)
        Coord->>API: timeOfDayDetectionCounts (diel histogram)
    end

    opt until the station's time zone is known (once per local day while it has none)
        Coord->>API: station.timezone
    end

    loop pages of 100 until a page overlaps the cached window, the 24h window ends, or the safety limit
        Coord->>API: station.detections(first: 100, after: cursor, period: 24h)
    end
    API-->>Coord: the last 24h of events (newest first)
    Note right of Coord: filter by dt > now - 24h, then > now - 1h<br/>for the daily / recent windows

    opt fresh install only, until it succeeds
        Coord->>API: topSpecies (every species ever recorded)
    end
    Coord->>API: overview (today / baseline / life / recent / hist)
    Coord->>API: station.sensors (PUC hardware)

    opt once per calendar day, if a recorder is present
        Coord->>API: dailyDetectionCounts (history backfill -> statistics)
    end

    Coord->>Store: persist any changed store (dirty-gated)
    Coord-->>Sensors: data dict for all entities
    Sensors->>HA: state and attributes updated
```

The requests run one after another; each `await` waits for the one before. The rarity baseline, the time-of-day activity and the statistics history only run once per calendar day, and are kept in memory between polls. The detection feed, the overview and the hardware sensors run on every poll.

## Discovery (config flow)

`search_stations`, `get_station` and `nearby_stations` query the public `stations` and `station` fields. The setup dialog lists public stations near Home Assistant's configured location (a bounding box, then sorted by great-circle distance), searches by name, and accepts a pasted station ID.

`get_station` checks the chosen ID. A station node means it's valid. `None`, where the API answered but found nothing, becomes the `invalid_station` error, and a network failure becomes `cannot_connect`. See [troubleshooting.md](troubleshooting.md).

## The detection feed

`get_raw_detections(station_id, first=DETECTION_SAFETY_LIMIT, classifications=["avian"], period={"count": 24, "unit": "hour"})` fetches every detection in the trailing 24 hours, newest first, and converts them to the shape the rest of the pipeline expects (`cn`, `sn`, `spCode`, `dt`, `image`, `audio`, `confidence`, plus the detection `id`, the reference links and alpha codes).

The bird feed asks BirdWeather for its `avian` class only (`detections(classifications: ["avian"])`). With bat support on, a second feed asks for `["bat"]`, up to `BAT_FETCH_LIMIT` (100) detections in one page, so bats can't push birds out of the bird feed. Bat records also carry `classification` and the reported `behavior`, `behavior_code` and `behavior_confidence`. See [bats.md](bats.md).

The query is bounded by time, not by count: `period` is BirdWeather's `InputDuration`, here a trailing 24 hours (`DAILY_WINDOW_HOURS`). The 1-hour recent window (adjustable up to 24 hours) is then cut out of this one response by timestamp, and the timestamps are checked again client-side. So a single fetch feeds `recent_detections`, `last_detection`, new-species tracking and the 7-day rarity list, however many detections the station heard.

The API returns at most 100 detections per request, whatever `first` asks for, so the client fetches pages of 100 using the cursor (`pageInfo { hasNextPage endCursor }`, then `after:`) until BirdWeather says there are no more. To avoid fetching the whole window on every poll, the coordinator keeps the raw 24-hour window in memory between polls, before the confidence filter, so changing that option never needs a refetch. The first poll after start-up fetches the whole window. Each later poll pages newest-first only until a page contains a detection ID already held, merges the new detections in (dropping duplicates by ID), and then drops detections older than 24 hours. If no overlap turns up, for example because the station was quiet for more than a day, the pages already fetched are the whole window, up to the safety limit, and replace the cache. A steady-state poll therefore needs one request, and a poll after a failed one keeps paging until it overlaps the cached window. The loop stops early when a page is empty, adds nothing new, or comes back without a usable cursor, and it drops duplicate detection IDs if pages overlap.

`DETECTION_SAFETY_LIMIT` (2,000 detections, so at most 20 requests) is only a ceiling, so an unusually busy station or a misbehaving API can't turn a poll into an endless loop. If a station really does have more than that in 24 hours, the newest 2,000 are kept and the oldest detections of the window are left out. The result carries `truncated: true`, the coordinator logs one warning, and `detections_truncated` is `true` in the coordinator data (visible in the diagnostics) until a later full fetch fits, or until the detections that were left out are older than 24 hours. The bat feed is a single page and isn't time-bounded.

## Day boundaries and time zones

BirdWeather stores every station's time zone (`station.timezone`, an IANA name such as `America/Los_Angeles`). The coordinator asks for it in its own small query so a problem with that field can never break station lookups, and anchors every calendar-day boundary to it:

- the once-a-day refreshes (rarity baseline, time of day, statistics backfill) run when the station's date changes, not when the UTC date changes
- the 7-day `rarest_species` list is keyed by the station's dates, so a late-evening detection stays in the day it was heard
- the overview's from/to windows (the new-species window and lifetime comparison) are sent with that `timezone`, so BirdWeather reads the dates as days of that zone

The zone falls back in this order: the station's own zone, Home Assistant's configured time zone, then UTC. A zone BirdWeather reports that Python can't resolve is logged once and skipped. If the lookup itself fails (a network blip), the poll carries on with the fallback and tries again on the next poll; a reply with no usable zone (missing, empty or invalid) is asked for again once per local day, so a zone BirdWeather fixes later is picked up without a reload. The zone in use is in the diagnostics as `station_timezone` (`null` means the fallback).

Rolling windows (the last 24 hours, the last hour, a trailing 30 days) are instants rather than calendar days, so the time zone doesn't change them. Stored timestamps stay timezone-aware. Before this, "today" always rolled over at UTC midnight, which for a station in US Pacific time is mid-afternoon and for one in New Zealand is around midday.

The long-term statistics backfill still places each day at midnight of Home Assistant's own time zone, and reads the day totals BirdWeather already assigned to the station.

## Species history (fresh install)

`get_known_species` is one all-time `topSpecies` request for the station's birds (`classifications: ["avian"]`, from 2015-01-01 to today, `limit: 2000`). It returns names only: BirdWeather doesn't expose when a species was first heard. The coordinator makes it until `history_seeded` is saved as true in `species_meta`, so it is retried on the next poll if it fails, even across a restart. An existing install with a saved `seen_species` log and no `history_seeded` flag counts as already seeded, so it is not seeded again. `topSpecies` takes a limit rather than a cursor, and the limit is far above any station's life list, so there is nothing to page through.

The names go into `seen_species` after the last 24 hours have been recorded with their real first-heard times. Names in the current poll's recent window (birds and bats) are skipped when the history is folded in, so if a species turns up in that window after an earlier history request failed, the live check still handles it and fires `new_species`. A species that only appears in the history is stored with an empty time. It counts as known, so it can't fire `new_species`, and it counts toward `lifetime_species_count` and the watch-list picker, but it isn't listed on `new_species`, which only shows first-time species with a date.

## Native aggregates (overview)

`get_overview` is one request that returns BirdWeather's real totals for each period, rather than anything worked out from the detection feed (which is a sample):

- today's detection total and species count
- a total over the baseline period, for `activity_level`'s typical day
- the lifetime species count
- the species that are new within the new-species window
- the day's top species, with photos
- `earliestDetectionAt`

The bird figures use the top-level `counts` and `topSpecies` queries with `classifications: ["avian"]`, since the per-station versions can't filter by class. The same request returns today's bat total and bat species list (`["bat"]`) for the bat sensors. Together these feed `daily_count`, `daily_top_species`, `species_diversity`, `activity_level`, `new_species_window`, `lifetime_species` and `history_start`.

## Rarity baseline and time of day (daily)

`get_baseline_count` returns `topSpecies` over the rarity window (1 month by default; see [advanced.md](advanced.md)) as `[{bird, count}]`, which becomes the `{species → rank}` map that rarity scoring divides by. It's birds only (`classifications: ["avian"]`), and so are the time-of-day curves and the statistics history below, which drop any rows BirdWeather classifies as bats.

`get_time_of_day` adds up the last 7 days' half-hour counts into 24 hourly values for `peak_activity_hour`. Both refresh once per calendar day and are kept between polls.

## Statistics backfill (daily)

When Home Assistant's recorder is running, `get_daily_history` fetches each day's totals and species count from the station's first recorded day to today. [`statistics.py`](../custom_components/birdweather/statistics.py) imports them into Home Assistant's long-term statistics, as a running `sum` of detections and a daily `mean` of species. It runs once per calendar day, and running it again changes nothing. See [architecture.md](architecture.md) for why this sets the 2025.4 minimum.

## Polling cadence

| Constant | Value | Source |
|---|---|---|
| `DEFAULT_SCAN_INTERVAL` | 600 s (10 min); adjustable from 5 to 60 min | [`const.py`](../custom_components/birdweather/const.py) |
| `RECENT_WINDOW_HOURS` | 1 h; cut out of the feed locally, adjustable from 1 to 24 h | [`const.py`](../custom_components/birdweather/const.py) |
| `DAILY_WINDOW_HOURS` | 24 h | [`const.py`](../custom_components/birdweather/const.py) |
| `DETECTION_SAFETY_LIMIT` | 2,000 events/poll, a ceiling only | [`const.py`](../custom_components/birdweather/const.py) |

At the default interval that's a handful of requests every 10 minutes (the detections, overview and sensors on every poll, plus the baseline, time of day and history once a day), which is well within any reasonable limit. The poll interval and the windows are in the options flow's **Advanced** section (see [advanced.md](advanced.md)).

## Failure handling

| Failure | What happens |
|---|---|
| The detection feed fails (a network or GraphQL error) | `_async_update_data` raises `UpdateFailed`, and the entities are unavailable until the next good poll |
| The detection feed fails with a `Retry-After` header (usually a `429`) | Same, and on Home Assistant 2025.12 and later the next poll waits as long as the header asks, capped at an hour. A delay shorter than the poll interval is ignored, since Home Assistant would otherwise poll sooner than usual. |
| The station time zone query fails | Logged at debug level and retried next poll. Day boundaries use Home Assistant's time zone (then UTC) meanwhile. The poll still completes. |
| The rarity baseline query fails | Logged, and the saved baseline is kept. On the very first poll, with no saved baseline, it raises `UpdateFailed` instead, so rarity isn't scored against nothing. |
| The species history query fails on a fresh install | Logged. The 24-hour seed stands, so nothing fires wrongly during that poll, and the history is requested again on the next one. Whether the history has been folded in is saved as `history_seeded` in `species_meta`, so if Home Assistant restarts before it succeeds, the history is requested again on the next poll. |
| The overview, sensors, time-of-day or history query fails | Logged, and the affected sensors keep their previous value (or `unknown`). The rest of the poll still completes. |

Failed requests aren't retried within a poll. The next poll tries again. `BirdWeatherError` covers both network errors and GraphQL `errors`, so callers only handle one kind of exception.

## Diagnostics

The diagnostics download ([`diagnostics.py`](../custom_components/birdweather/diagnostics.py)) includes the latest poll's data and a coordinator summary, with the station ID and name removed. It's safe to attach to a bug report.
