# BirdWeather API interactions

This page lists every request the integration makes to BirdWeather: which GraphQL queries it sends, when, with what variables, and what it does with the answers. It should be useful when debugging API behavior, estimating request volume, or working out what happens when BirdWeather is unreachable.

The integration reads BirdWeather's public GraphQL API, by polling, and listens to BirdWeather's real-time feed for new detections (see [Live detections](#live-detections-websocket)). It never writes anything back. An entry may also store a station token. On setup and on every reload, if a token is stored, the coordinator asks GraphQL whether it can see the station. A station GraphQL returns stays on the public API. A station GraphQL can't see is read through the station-token REST API, described in [Station-token REST API](#station-token-rest-api) below. Everything before that section is about the GraphQL path.

## The endpoint

A single GraphQL endpoint serves the public path:

```
POST https://app.birdweather.com/graphql
```

Every GraphQL request is anonymous: there's no API token or account. Requests go through Home Assistant's shared `aiohttp` session (`async_get_clientsession(hass)`) with a `User-Agent: ha-birdweather` header. The station ID is a query variable, not a credential. A stored station token does not by itself leave this endpoint. The coordinator stays here while GraphQL can see the station, and uses the REST API below when it can't.

The integration itself never downloads photos or audio. Bird photos are BirdWeather CDN URLs that the cards load directly, with no local copy, and "play the call" streams the soundscape clip in the browser.

**Code:** every GraphQL query lives in [`client.py`](../custom_components/birdweather/client.py) (`BirdWeatherClient` and the discovery helpers); the REST requests live in [`rest_client.py`](../custom_components/birdweather/rest_client.py). [`coordinator.py`](../custom_components/birdweather/coordinator.py) runs them on each poll, [`config_flow.py`](../custom_components/birdweather/config_flow.py) uses the discovery queries during setup, and [`statistics.py`](../custom_components/birdweather/statistics.py) uses the daily-history query to fill in long-term statistics.

## Queries at a glance

| Client method | GraphQL | When | Returns |
|---|---|---|---|
| `search_stations` / `get_station` / `nearby_stations` | `stations` / `station` | Setup (finding and checking a station) | station list and details |
| `get_station_timezone` | `station.timezone` | once per start-up, then once per local day while the station has no usable zone | the station's IANA time zone, for day boundaries |
| `get_raw_detections` | `station.detections(first:, after:, period:)`, one page per 100 detections | every poll (the whole 24-hour window on the first poll, then only pages newer than the cached window) | every bird detection of the last 24 hours, newest first |
| `get_baseline_count` | `station.topSpecies(period:)` | once a day | `[{bird, count}]`, the rarity baseline |
| `get_overview` | `station { today, baseline, todayTop, life, recent, hist, earliestDetectionAt }` | every poll | BirdWeather's own totals for each period |
| `get_known_species` | top-level `topSpecies(period: all time, limit: 2000)`, birds only | once, on a fresh install (retried each poll until it succeeds) | the name of every bird species the station has ever recorded |
| `get_species_by_ids` | `allSpecies(ids:)` | when a REST poll sees species ids it hasn't cached yet | species codes, photo credit and reference links, keyed by id |
| `get_time_of_day` | `timeOfDayDetectionCounts(period:)` | once a day | activity by hour of day (24 values) |
| `get_sensors` | `station.sensors` | every poll | PUC hardware readings (or nulls) |
| `get_daily_history` | `dailyDetectionCounts(period:)` | once a day (statistics) | totals and species counts for each day |
| `BirdWeatherRealtime` (WebSocket) | `subscription newDetection(stationIds:)` | continuously, while live detections are on | each new detection as it happens |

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

`search_stations`, `get_station` and `nearby_stations` query the public `stations` and `station` fields. The setup dialog lists stations near Home Assistant's configured location (a bounding box, then sorted by great-circle distance), searches by name, and accepts a pasted station ID.

`get_station` checks the chosen ID. A station node means it's valid. `None` becomes the `invalid_station` error, and a network failure becomes `cannot_connect`. `get_station` returns `None` both for a null `station` node and for HTTP 404, which is how the API answers any `station(id:)` query for an ID it doesn't return (with an HTML page, not GraphQL). See [troubleshooting.md](troubleshooting.md).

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
- the overview's from/to windows (the new-species window and lifetime comparison) are sent with that `timezone`, so BirdWeather reads the dates as days of that zone. Note that with a `timezone`, BirdWeather's `to` also takes in the following day (`from: D, to: D` covers D and D+1; without one it covers D only). A `to` of today just runs into the future, and `hist` is set up so the new-species window has no gap whether or not that changes.

The zone falls back in this order: the station's own zone, Home Assistant's configured time zone, then UTC. On the REST path `get_station_timezone` returns null, so Home Assistant's zone (then UTC) applies for as long as the entry stays on REST. A zone BirdWeather reports that Python can't resolve is logged once and skipped. If the lookup itself fails (a network blip), the poll carries on with the fallback and tries again on the next poll; a reply with no usable zone (missing, empty or invalid) is asked for again once per local day, so a zone BirdWeather fixes later is picked up without a reload. The zone in use is in the diagnostics as `station_timezone` (`null` means the fallback).

Rolling windows (the last 24 hours, the last hour, a trailing 30 days) are instants rather than calendar days, so the time zone doesn't change them. Stored timestamps stay timezone-aware. Before this, "today" always rolled over at UTC midnight, which for a station in US Pacific time is mid-afternoon and for one in New Zealand is around midday.

The long-term statistics backfill still places each day at midnight of Home Assistant's own time zone, and reads the day totals BirdWeather already assigned to the station.

## Species history (fresh install)

On the GraphQL path, `get_known_species` is one all-time `topSpecies` request for the station's birds (`classifications: ["avian"]`, from 2015-01-01 to today, `limit: 2000`). On the REST path it reads the all-time species list cached for that calendar day (see [Station-token REST API](#station-token-rest-api)) and returns the same kind of name list. It returns names only: BirdWeather doesn't expose when a species was first heard. The coordinator makes it until `history_seeded` is saved as true in `species_meta`, so it is retried on the next poll if it fails, even across a restart. A store saved before the flag existed is seeded once as well, whatever its log already holds. `topSpecies` takes a limit rather than a cursor, and the limit is far above any station's life list, so there is nothing to page through.

The names go into `seen_species` after the last 24 hours have been recorded with their real first-heard times. Names in the current poll's recent window (birds and bats) are skipped when the history is folded in, so if a species turns up in that window after an earlier history request failed, the live check still handles it and fires `new_species`. A species that only appears in the history is stored with an empty time. It counts as known, so it can't fire `new_species`, and it counts toward `lifetime_species_count` and the watch-list picker, but it isn't listed on `new_species`, which only shows first-time species with a date.

## Species BirdWeather no longer lists

Station owners delete misidentified detections, and BirdWeather's lists then forget the species. To keep the log from holding on to them, every poll compares it with the overview's `known_species`: the union of the `recent` and `hist` names on the GraphQL path (they meet without a gap, see [Day boundaries and time zones](#day-boundaries-and-time-zones)), and the cached all-time list on the REST path. Neither costs an extra request. A bird missing from that list is dropped from `seen_species` once it was first heard at least `SPECIES_LOG_GRACE_HOURS` (48) ago, which gives BirdWeather's lists, and the REST client's once-a-day cache, time to catch up with a new species. An undated entry came from BirdWeather's history, so it's always old enough. Bats are never dropped, since the lists are birds only.

`known_species` is null when the overview failed, or when a list came back full (1,000 `recent` or 2,000 `hist` names on GraphQL, 1,000 on REST) and may have been cut short. Nothing is dropped then.

If more than a quarter of the log (`SPECIES_LOG_PURGE_SHARE`), and at least 5 species (`SPECIES_LOG_PURGE_MIN`), would go at once, that looks like a deleted history rather than a few misidentifications. The log stays as it is, and a warning, logged once until the two agree again, points at [troubleshooting.md](troubleshooting.md#new-species-misses-a-species-after-the-stations-history-was-deleted).

## Live detections (WebSocket)

Polling alone means a detection can take a whole poll interval to show up. BirdWeather's own web app doesn't wait: it receives new detections over a WebSocket, and the integration does the same. [`realtime.py`](../custom_components/birdweather/realtime.py) holds that connection; it uses only the `aiohttp` session Home Assistant already shares, so there are no extra dependencies.

The feed lives on a separate host from the GraphQL endpoint (`app.birdweather.com/cable` doesn't exist; it returns 404). It's a Rails ActionCable server:

```
wss://cable.birdweather.com/cable
```

It accepts anonymous connections, like the GraphQL API. The connection is made with the `actioncable-v1-json` subprotocol and the same `User-Agent: ha-birdweather` header the GraphQL client sends.

### The conversation

1. The server sends `{"type": "welcome"}`.
2. The client subscribes to the GraphQL channel: `{"command": "subscribe", "identifier": "{\"channel\":\"GraphqlChannel\",\"channelId\":\"1\"}"}`. The server answers `confirm_subscription` (or `reject_subscription`).
3. On confirmation the client starts the subscription with the channel's `execute` action:

   ```graphql
   subscription {
     newDetection(stationIds: ["<station id>"]) {
       detection { id timestamp confidence ...same fields as the poll... station { id } }
     }
   }
   ```

4. Every new detection arrives as a message whose `result.data.newDetection.detection` holds the detection. The selected fields are the same ones the poll asks for ([`DETECTION_FIELDS` in `client.py`](../custom_components/birdweather/client.py)), so a pushed detection is converted by the same function as a polled one.
5. The server sends a `ping` frame about every 3 seconds. The client doesn't need to answer, but treats 30 seconds of silence as a dead connection and reconnects.

`stationIds` is applied by the server: a connection subscribed to one station only receives that station's detections. The client still checks each detection's station and drops any that don't match.

### What happens to a pushed detection

[`coordinator.py`](../custom_components/birdweather/coordinator.py) handles each one:

1. **De-duplicate.** A detection whose ID the poll (or an earlier push) already delivered is ignored. Bats are ignored too when bat support is off, because the poll wouldn't fetch them either.
2. **Fold into the window.** The detection is converted to the raw shape the poll produces and merged straight into the coordinator's in-memory 24-hour bird window (or bat window), with its ID tracked as unconfirmed until a poll lists it.
3. **Rebuild from cache.** A refresh is requested through a short debouncer (`LIVE_REFRESH_COOLDOWN`, 3 s): the first push rebuilds immediately and a burst is batched. Because the last poll attempt is more recent than the scan interval, `_async_update_data` makes **no API calls** and rebuilds sensors, notability, the new-species log and automation events through the same single pipeline from the cached feeds and aggregates.
4. **Reconcile on the next poll.** Once the last poll attempt is as old as the scan interval (or after a reconnect catch-up), the refresh polls BirdWeather as usual. The age counts from the last attempt, successful or not, so while the API is failing, pushes keep rebuilding from the cache instead of retrying it; if a failed poll got a `Retry-After` longer than the scan interval, the next attempt waits that long. Incremental paging stops only at IDs already confirmed by a prior poll (never on an unconfirmed push), and any unconfirmed push is confirmed once the poll lists it, or dropped once the feed moves past it without it or after 24 hours.

The poll is still the source of truth. Counts, diversity, activity and hardware sensors refresh on the regular poll interval, and live detections add zero extra API requests during normal operation.

### Failure and reconnecting

| Situation | What happens |
|---|---|
| The socket can't connect, or the subscription is rejected | One warning is logged. The integration keeps polling as before and retries the socket with exponential backoff: 5 s, 10 s, 20 s and so on up to 5 minutes, each with up to 20% random jitter. Further failures are logged at debug level only. |
| The server disconnects, the connection errors, or 30 s pass in silence | Same: reconnect with backoff. A connection that stayed up for at least a minute starts the backoff over. |
| The socket reconnects after a gap | One catch-up poll runs straight away, because the feed only delivers new detections and anything heard while disconnected would otherwise wait for the next poll. |
| The feed is slow or the API lags behind it | The merge step shows the pushed detection immediately; the poll confirms it later. |
| The option is turned off | No connection is made. The integration behaves as it did before live detections. |

Entities are only marked unavailable when the poll fails, never because of the socket. The socket is stopped when the integration is unloaded, reloaded or removed, and when Home Assistant shuts down.

The diagnostics download shows whether live detections are on and whether the socket is connected right now.

## Native aggregates (overview)

`get_overview` is one request that returns BirdWeather's real totals for each period, rather than anything worked out from the detection feed (which is a sample):

- today's detection total and species count
- a total over the baseline period, for `activity_level`'s typical day
- the lifetime species count
- the species that are new within the new-species window: heard since the cutoff date (`recent`) and never before it (`hist`, which ends the day before the cutoff)
- every bird species BirdWeather still lists for the station (`recent` plus `hist`), for keeping the species log in step (see [Species BirdWeather no longer lists](#species-birdweather-no-longer-lists))
- the day's top species, with photos
- `earliestDetectionAt`

The bird figures use the top-level `counts` and `topSpecies` queries with `classifications: ["avian"]`, since the per-station versions can't filter by class. The same request returns today's bat total and bat species list (`["bat"]`) for the bat sensors. Together these feed `daily_count`, `daily_top_species`, `species_diversity`, `activity_level`, `new_species_window`, `lifetime_species` and `history_start`.

## Rarity baseline and time of day (daily)

`get_baseline_count` returns `topSpecies` over the rarity window (12 months by default; see [advanced.md](advanced.md)) as `[{bird, count}]`, which becomes the `{species → rank}` map that rarity scoring divides by. It's birds only (`classifications: ["avian"]`), and so are the time-of-day curves and the statistics history below, which drop any rows BirdWeather classifies as bats.

`get_time_of_day` adds up the last 7 days' half-hour counts into 24 hourly values for `peak_activity_hour`. Both refresh once per calendar day and are kept between polls.

## Statistics backfill (daily)

When Home Assistant's recorder is running, `get_daily_history` fetches each day's totals and species count from the station's first recorded day to today. [`statistics.py`](../custom_components/birdweather/statistics.py) imports them into Home Assistant's long-term statistics, as a running `sum` of detections and a daily `mean` of species. It runs once per calendar day, and running it again changes nothing. See [architecture.md](architecture.md) for why this sets the 2025.4 minimum.

## Station-token REST API

A stored station token (see [station-token.md](station-token.md)) is checked in `_async_setup`, on setup and on every reload. When `get_station` returns a station, the coordinator keeps `BirdWeatherClient`. When it returns nothing, or the check itself fails, the coordinator builds a `BirdWeatherRestClient` ([`rest_client.py`](../custom_components/birdweather/rest_client.py)) for that run. Both clients subclass `BirdWeatherSource` and return the same shapes, so the poll, the sensors and the events don't change. A failed visibility check uses the token so a station the public API doesn't return still polls, and the choice stays open: each poll asks `get_station` again before it fetches anything. A station GraphQL returns switches the entry back to GraphQL on that poll, and the time zone, hourly activity and history backfill (which REST answered with empty defaults) are fetched again from GraphQL. A reply with no station settles the entry on REST until the next reload. Staying on GraphQL after a failed check would be simpler, but a station the public API doesn't return would then fail every poll with no rarity baseline.

REST requests go to BirdWeather's [REST API v1](https://app.birdweather.com/api/v1/index.html), through the same shared `aiohttp` session and `User-Agent`:

```
GET https://app.birdweather.com/api/v1/stations/{token}/<endpoint>
```

The token is the station's authentication token, sent as the path segment that API requires. An unknown token comes back as HTTP 403 (`{"success": false, "message": "Access denied"}`). HTTP 401 and 403 raise `BirdWeatherAuthError`. HTTP 404 raises `BirdWeatherError` (`transport error: HTTP 404`), so a transient 404 does not start re-authentication.

| Client method | REST request | Notes |
|---|---|---|
| `get_raw_detections` | `detections?limit=&cursor=&from=&to=&classification=` | Newest first, up to 100 per request. The cursor is the ID of the last detection seen. `period` becomes `from` / `to` (a count and unit is a trailing window; `from` / `to` are passed through). Paging stops when a page contains an id in `stop_at_ids` (that page is kept, `overlapped` is true). A full page that hits `first` sets `truncated`. Bats come from `classification=bat`. |
| `get_baseline_count` | `species?since=&classification=avian&limit=&page=` | Up to 100 species per page; the count is each species' `detections.total`. `since` is the rarity window, in calendar months. |
| `get_overview` | `stats` (24 hours, baseline days, all time, bats) and `species` (24 hours, since the new-species cutoff, bats) | Run together. "Today" is the trailing 24 hours (`timezone` is accepted and unused; REST windows are absolute). A species counts as new when its count since the cutoff equals its all-time count. The all-time species list is paged at most once per calendar day and reused by later polls that day, including `get_known_species`. Bat species are only listed when bats were heard. `history_earliest` is always null, so the statistics backfill is skipped. |
| `get_known_species` | the cached all-time `species?period=all&classification=avian` list | The same daily cache as `get_overview`. Returns each bird's common name. |
| `station_has_bats` | `stats?since=&classification=bat` | The one-time bat-support decision. |
| `get_sensors` | none | Returns null, so no PUC entities are created. |
| `get_time_of_day` | none | Returns `{by_species: {}, station: []}`, so peak hour and the hourly chart stay unknown. |
| `get_daily_history` | none | Returns `[]`, so there is nothing to import. |
| `get_station_timezone` | none | Returns null, so day boundaries use Home Assistant's time zone. |

Setup, **Reconfigure** and re-authentication also call `stats` and `detections?limit=1`: the first checks the token, the second reads the station's ID from its newest detection (a token alone doesn't name its station). Before either call, the flow rejects a token that can't stand as one path segment (blank, `.`, `..`, or containing whitespace; `..` would otherwise reach `/api/v1/stats`) and a station ID that isn't all digits, since the ID ends up in `.storage` file names. A non-numeric `stationId` in the reply is refused the same way.

REST detection and species rows omit the eBird and alpha codes, photo credit and reference links. Before detections are mapped with `raw_detection_from_node`, and before the overview's top lists are built, the REST client asks the public `allSpecies(ids:)` query for ids it hasn't cached yet and merges those fields in. A failed lookup is logged at debug level and skipped. The missed ids are not cached, so the next poll tries them again. The two REST behavior keys (`behavior_key`, `behavior_confidence`) are renamed to the GraphQL names before that same mapper runs.

**Keeping the token out of logs.** The token is in every REST URL, so the client never repeats a URL: an HTTP failure becomes `transport error: HTTP <status>`, any other transport error has the token replaced with `***` (raw, URL-encoded, and the whole `/stations/<token>` path segment, since aiohttp re-encodes the URL and the token may not appear in either form), and errors are raised without their chained cause. The diagnostics download redacts it too.

## Polling cadence

| Constant | Value | Source |
|---|---|---|
| `DEFAULT_SCAN_INTERVAL` | 600 s (10 min); adjustable from 5 to 60 min | [`const.py`](../custom_components/birdweather/const.py) |
| `RECENT_WINDOW_HOURS` | 1 h; cut out of the feed locally, adjustable from 1 to 24 h | [`const.py`](../custom_components/birdweather/const.py) |
| `DAILY_WINDOW_HOURS` | 24 h | [`const.py`](../custom_components/birdweather/const.py) |
| `DETECTION_SAFETY_LIMIT` | 2,000 events/poll, a ceiling only | [`const.py`](../custom_components/birdweather/const.py) |

Live detections are off by default. When turned on, pushed detections rebuild from the cached feeds (debounced by `LIVE_REFRESH_COOLDOWN`, 3 s, in [`const.py`](../custom_components/birdweather/const.py)) and do **not** make extra API requests; the API is only queried once the last poll attempt is as old as the poll interval (or as a longer `Retry-After`) or once after a socket reconnect.

At the default interval that's a handful of requests every 10 minutes (the detections, overview and sensors on every poll, plus the baseline, time of day and history once a day), which is well within any reasonable limit. The poll interval and the windows are in the options flow's **Advanced** section (see [advanced.md](advanced.md)).

## Failure handling

| Failure | What happens |
|---|---|
| The detection feed fails (a network or GraphQL error) | `_async_update_data` raises `UpdateFailed`, and the entities are unavailable until the next good poll |
| The detection feed fails with a `Retry-After` header (usually a `429`) | Same, and on Home Assistant 2025.12 and later the next poll waits as long as the header asks, capped at an hour. A delay shorter than the poll interval is ignored, since Home Assistant would otherwise poll sooner than usual. |
| The station time zone query fails | Logged at debug level and retried next poll. Day boundaries use Home Assistant's time zone (then UTC) meanwhile. The poll still completes. |
| The public API doesn't return the station: HTTP 404, or a null `station` node, on the rarity baseline or the bird detection feed | `BirdWeatherNotFoundError` becomes `UpdateFailed` with the `station_not_found` message, so the entities are unavailable and the entry says why, instead of reporting a transport error. The next poll tries again. |
| The rarity baseline query fails | Logged, and the saved baseline is kept. On the very first poll, with no saved baseline, it raises `UpdateFailed` instead, so rarity isn't scored against nothing. |
| The species history query fails on a fresh install | Logged. The 24-hour seed stands, so nothing fires wrongly during that poll, and the history is requested again on the next one. Whether the history has been folded in is saved as `history_seeded` in `species_meta`, so if Home Assistant restarts before it succeeds, the history is requested again on the next poll. |
| The live socket can't connect or drops | Not a failure for the entities. Logged once, retried with backoff, and polling continues unchanged (see [Live detections](#live-detections-websocket)). |
| BirdWeather rejects the station token (REST only: HTTP 401 or 403) on the rarity baseline, the bird detection feed, or the bat feed | `ConfigEntryAuthFailed`: Home Assistant starts re-authentication, and the entities are unavailable until a working token is entered. The same happens on the first poll. HTTP 404 is an ordinary `BirdWeatherError` on those requests, so a transient 404 does not start re-authentication. |
| The public `allSpecies(ids:)` lookup fails during a REST poll | Logged at debug level. The poll keeps the REST fields, and the missed species ids are tried again next poll. |
| The overview, sensors, time-of-day or history query fails | Logged, and the affected sensors keep their previous value (or `unknown`). The rest of the poll still completes. |

Failed requests aren't retried within a poll. The next poll tries again. `BirdWeatherError` covers network errors (timeouts included), replies that aren't a JSON object, and GraphQL `errors`, on both clients, so callers only handle one kind of exception. Two subclasses carry a specific cause: `BirdWeatherAuthError` (the REST client's rejected token) and `BirdWeatherNotFoundError` (the GraphQL client's missing station).

## Diagnostics

The diagnostics download ([`diagnostics.py`](../custom_components/birdweather/diagnostics.py)) includes the latest poll's data and a coordinator summary, with the station ID, name and station token removed. It's safe to attach to a bug report.
